"""Exercise queue waits and rerun finalization with independent terminal writes.

Set SCCLOUD_TEST_DATABASE_URL to an isolated sccloud_test_* MariaDB database to
also exercise REPEATABLE READ. SQLite alone cannot reproduce stale snapshots.
"""
import json
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.db import models
from app.db.models import Pipeline, Project, Task, User
from app.pipeline import executor
from app.tasks import router
from app.utils import admission


@pytest.fixture(params=["sqlite"] + (["mariadb"] if os.getenv("SCCLOUD_TEST_DATABASE_URL") else []))
def rerun_sessions(request, sqlite_session, monkeypatch):
    engine = None
    factory = sqlite_session
    if request.param == "mariadb":
        url = make_url(os.environ["SCCLOUD_TEST_DATABASE_URL"])
        assert url.database.startswith("sccloud_test_"), "Use a disposable sccloud_test_* database"
        engine = create_engine(url, isolation_level="REPEATABLE READ")
        models.Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, autoflush=False)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT @@tx_isolation")).scalar() == "REPEATABLE-READ"
    monkeypatch.setattr(models, "SessionLocal", factory)
    yield factory
    if engine is not None:
        models.Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "super"])
@pytest.mark.parametrize("downstream", [False, True])
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "completed_after_cancel", "sync_before_effect", "sync_before_dispatch", "sync_after_effect", "sync_after_cancel"])
async def test_queue_rerun_reads_terminal_state_and_releases_connection(
    rerun_sessions, monkeypatch, tmp_path, downstream, outcome, role,
):
    factory = rerun_sessions
    pipeline_id, task_id = "queue-rerun-pipeline", "queue-rerun-task"
    with factory() as db:
        db.add(User(id=1, username="rerun-test", password_hash="unused", role=role))
        db.add(Project(id=1, name="rerun-test", user_id=1, storage_path=str(tmp_path)))
        db.add(Pipeline(
            id=pipeline_id, project_id=1, user_id=1, status="running", current_step="monocle",
            params={"enabled_steps": ["monocle", "infercnv"] if downstream else ["monocle"]},
        ))
        db.add(Task(
            id=task_id, project_id=1, user_id=1, pipeline_id=pipeline_id,
            step="monocle", status="pending", params={},
        ))
        db.commit()

    sessions, waiting_transactions, scheduled = [], [], []

    def tracked_session():
        session = factory()
        sessions.append(session)
        return session

    class Queue:
        delete = AsyncMock()
        lpush = AsyncMock()
        aclose = AsyncMock()
        exists = AsyncMock(return_value=False)

        async def brpop(self, key, timeout):
            assert key == f"scc:result:{task_id}"
            waiting_transactions.extend(session.in_transaction() for session in sessions)
            if outcome in ("cancelled", "completed_after_cancel"):
                with factory() as other:
                    task = other.get(Task, task_id)
                    task.status = "cancelled"
                    pipeline = other.get(Pipeline, pipeline_id)
                    pipeline.status = "cancelled"
                    pipeline.current_step = None
                    other.commit()
            result = {"status": "success"}
            if outcome == "failed":
                result = {"status": "error", "error": "test model error"}
            elif outcome == "cancelled":
                result = {"status": "cancelled"}
            return key, json.dumps(result).encode()

    async def run_steps(received_id, steps, db, pipeline):
        if outcome == "sync_before_dispatch":
            raise RuntimeError("test finalization before dispatch")
        scheduled.append((received_id, list(steps)))
        if outcome == "sync_after_effect":
            # The downstream launch is already durable before finalization fails.
            db.add(Task(id=str(uuid4()), project_id=1, user_id=1,
                        pipeline_id=pipeline_id, step="infercnv", status="running"))
            pipeline.current_step = "infercnv"
            db.commit()
            raise RuntimeError("test finalization after downstream launch")
        return True

    sync_pipeline = router._sync_pipeline_after_rerun
    sync_attempts = 0

    async def sync_with_transient_error(db, task):
        nonlocal sync_attempts
        sync_attempts += 1
        if outcome == "sync_before_effect":
            raise RuntimeError("test finalization before side effects")
        if outcome == "sync_after_cancel":
            with factory() as other:
                pipeline = other.get(Pipeline, pipeline_id)
                pipeline.status = "cancelled"
                pipeline.current_step = None
                other.commit()
        await sync_pipeline(db, task)
        if outcome == "sync_after_cancel":
            raise RuntimeError("test finalization after cancellation")
        if outcome == "sync_before_dispatch" and not downstream:
            raise RuntimeError("test finalization after completion")
        if outcome == "sync_after_effect" and not downstream:
            raise RuntimeError("test finalization after completion")

    monkeypatch.setattr(router, "_sync_pipeline_after_rerun", sync_with_transient_error)
    monkeypatch.setattr(models, "SessionLocal", tracked_session)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *args, **kwargs: Queue())
    monkeypatch.setattr(admission, "estimate_weight_gb", lambda *args, **kwargs: 1)
    monkeypatch.setattr(admission, "release", AsyncMock())
    monkeypatch.setattr(admission, "try_reserve", AsyncMock(side_effect=[False, True]))
    monkeypatch.setattr(admission, "dynamic_budget_gb", AsyncMock(return_value=128))

    async def resource_wait(seconds):
        assert not sessions[0].in_transaction(), "Resource waits must release the DB connection"

    monkeypatch.setattr("asyncio.sleep", resource_wait)
    monkeypatch.setattr(executor, "_run_steps", run_steps)

    if outcome == "sync_after_cancel":
        # MariaDB can report a snapshot write conflict before the injected error;
        # either error must remain observable while the committed cancel survives.
        with pytest.raises((RuntimeError, OperationalError)):
            await router._run_task_background(task_id, "monocle", {"project_path": str(tmp_path), "params": {}})
    elif outcome.startswith("sync_"):
        with pytest.raises(RuntimeError, match="test finalization"):
            await router._run_task_background(task_id, "monocle", {"project_path": str(tmp_path), "params": {}})
    else:
        await router._run_task_background(task_id, "monocle", {"project_path": str(tmp_path), "params": {}})

    with factory() as db:
        task, pipeline = db.get(Task, task_id), db.get(Pipeline, pipeline_id)
        expected = "completed" if outcome.startswith("sync_") else (
            "cancelled" if outcome == "completed_after_cancel" else outcome)
        assert task.status == expected
        if outcome == "sync_before_effect" or (outcome == "sync_before_dispatch" and downstream):
            pipeline_expected = "failed"
        elif outcome == "sync_after_effect" and downstream:
            pipeline_expected = "running"
        elif outcome == "sync_after_cancel":
            pipeline_expected = "cancelled"
        else:
            pipeline_expected = expected
        assert pipeline.status == pipeline_expected
        if expected == "completed":
            assert task.progress == 100
            if pipeline_expected != "failed":
                assert pipeline.error_step is None and pipeline.error_msg is None
        elif expected == "failed":
            assert pipeline.error_step == "monocle"
            assert "test model error" in pipeline.error_msg
        if pipeline_expected == "failed" and outcome.startswith("sync_"):
            assert pipeline.error_step == "monocle"
            assert "test finalization" in pipeline.error_msg
        if pipeline_expected == "completed":
            assert pipeline.completed_at is not None
        if pipeline_expected == "running":
            assert pipeline.current_step == ("infercnv" if downstream and outcome == "sync_after_effect" else "monocle")
        elif pipeline_expected != "failed":
            assert pipeline.current_step is None
        launched = db.query(Task).filter(Task.pipeline_id == pipeline_id, Task.step == "infercnv").count()
        assert launched == (1 if downstream and outcome == "sync_after_effect" else 0)
    assert scheduled == ([(pipeline_id, ["infercnv"])] if downstream and outcome in ("completed", "sync_after_effect") else [])
    assert sync_attempts == 1, "Pipeline synchronization must never be retried after side effects"
    assert waiting_transactions == [False], "Queue waits must not retain a DB transaction/connection"
