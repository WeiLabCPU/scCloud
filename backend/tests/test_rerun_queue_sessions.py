"""Exercise queue waits and rerun finalization with independent terminal writes.

Set SCCLOUD_TEST_DATABASE_URL to an isolated sccloud_test_* MariaDB database to
also exercise REPEATABLE READ. SQLite alone cannot reproduce stale snapshots.
"""
import json
import os
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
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
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "completed_after_cancel", "sync_retry"])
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
        scheduled.append((received_id, list(steps)))
        return True

    sync_pipeline = router._sync_pipeline_after_rerun
    sync_attempts = 0

    async def sync_with_transient_error(db, task):
        nonlocal sync_attempts
        sync_attempts += 1
        if outcome == "sync_retry" and sync_attempts == 1:
            raise RuntimeError("test finalization retry")
        await sync_pipeline(db, task)

    monkeypatch.setattr(router, "_sync_pipeline_after_rerun", sync_with_transient_error)
    monkeypatch.setattr(models, "SessionLocal", tracked_session)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *args, **kwargs: Queue())
    monkeypatch.setattr(admission, "estimate_weight_gb", lambda *args: 1)
    monkeypatch.setattr(admission, "release", AsyncMock())
    monkeypatch.setattr(admission, "try_reserve", AsyncMock(side_effect=[False, True]))
    monkeypatch.setattr(admission, "dynamic_budget_gb", AsyncMock(return_value=128))

    async def resource_wait(seconds):
        assert not sessions[0].in_transaction(), "Resource waits must release the DB connection"

    monkeypatch.setattr("asyncio.sleep", resource_wait)
    monkeypatch.setattr(executor, "_run_steps", run_steps)

    await router._run_task_background(task_id, "monocle", {"project_path": str(tmp_path), "params": {}})

    with factory() as db:
        task, pipeline = db.get(Task, task_id), db.get(Pipeline, pipeline_id)
        expected = {"completed_after_cancel": "cancelled", "sync_retry": "completed"}.get(outcome, outcome)
        assert task.status == expected
        assert pipeline.status == expected
        if expected == "completed":
            assert task.progress == 100
            assert pipeline.completed_at is not None
            assert pipeline.error_step is None and pipeline.error_msg is None
        elif expected == "failed":
            assert pipeline.error_step == "monocle"
            assert "test model error" in pipeline.error_msg
        if expected != "failed":
            assert pipeline.current_step is None
    assert scheduled == ([(pipeline_id, ["infercnv"])] if downstream and outcome in ("completed", "sync_retry") else [])
    assert waiting_transactions == [False], "Queue waits must not retain a DB transaction/connection"
