"""Pipeline 单步骤重跑后的状态同步与并发冲突保护。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.db.models import Pipeline, Project, Task, User
from app.pipeline import executor
from app.tasks import router
from app.tasks.router import TaskSubmit


def _add_project_and_pipeline(db, pipeline_id, *, params, status="failed"):
    db.add(User(
        id=1,
        username="tester",
        password_hash="not-used",
        role="admin",
    ))
    db.add(Project(id=1, name="demo", user_id=1))
    pipeline = Pipeline(
        id=pipeline_id,
        project_id=1,
        user_id=1,
        params=params,
        status=status,
        current_step="reduce",
        error_step="reduce",
        error_msg="previous failure",
    )
    db.add(pipeline)
    return pipeline


@pytest.mark.asyncio
async def test_rerun_reduce_reexecutes_completed_downstream(sqlite_session, monkeypatch):
    db = sqlite_session()
    pipeline_id = "11111111-1111-1111-1111-111111111111"
    pipeline = _add_project_and_pipeline(db, pipeline_id, params={}, status="failed")
    base_time = datetime.utcnow()
    tasks = {}
    for index, step in enumerate(("reduce", "cluster", "annotate")):
        task = Task(
            id=f"22222222-2222-2222-2222-22222222220{index}",
            project_id=1,
            user_id=1,
            step=step,
            status="completed",
            params={},
            pipeline_id=pipeline_id,
            created_at=base_time + timedelta(seconds=index),
        )
        db.add(task)
        tasks[step] = task
    db.commit()

    scheduled = []

    async def fake_run_steps(received_pipeline_id, steps, received_db, received_pipeline):
        scheduled.append((received_pipeline_id, list(steps)))
        return True

    monkeypatch.setattr(executor, "_run_steps", fake_run_steps)

    await router._sync_pipeline_after_rerun(db, tasks["reduce"])

    assert scheduled == [(pipeline_id, ["cluster", "annotate"])]
    db.refresh(pipeline)
    assert pipeline.status == "paused"
    assert pipeline.current_step is None
    assert db.get(Project, 1).has_analyzed is True
    db.close()


@pytest.mark.asyncio
async def test_rerun_phase2_step_reexecutes_completed_downstream(sqlite_session, monkeypatch):
    db = sqlite_session()
    pipeline_id = "33333333-3333-3333-3333-333333333333"
    pipeline = _add_project_and_pipeline(
        db,
        pipeline_id,
        params={"enabled_steps": ["markers", "enrich", "cellchat"]},
        status="failed",
    )
    base_time = datetime.utcnow()
    tasks = {}
    for index, step in enumerate(("markers", "enrich", "cellchat")):
        task = Task(
            id=f"44444444-4444-4444-4444-44444444440{index}",
            project_id=1,
            user_id=1,
            step=step,
            status="completed",
            params={},
            pipeline_id=pipeline_id,
            created_at=base_time + timedelta(seconds=index),
        )
        db.add(task)
        tasks[step] = task
    db.commit()

    scheduled = []

    async def fake_run_steps(received_pipeline_id, steps, received_db, received_pipeline):
        scheduled.append((received_pipeline_id, list(steps)))
        return True

    monkeypatch.setattr(executor, "_run_steps", fake_run_steps)

    await router._sync_pipeline_after_rerun(db, tasks["markers"])

    assert scheduled == [(pipeline_id, ["enrich", "cellchat"])]
    db.refresh(pipeline)
    assert pipeline.status == "completed"
    assert pipeline.current_step is None
    assert pipeline.completed_at is not None
    db.close()


@pytest.mark.asyncio
async def test_rerun_conflict_does_not_mutate_current_pipeline(sqlite_session):
    db = sqlite_session()
    current_pipeline = _add_project_and_pipeline(
        db,
        "55555555-5555-5555-5555-555555555555",
        params={},
        status="failed",
    )
    other_pipeline_id = "66666666-6666-6666-6666-666666666666"
    db.add(Pipeline(
        id=other_pipeline_id,
        project_id=1,
        user_id=1,
        params={},
        status="running",
        current_step="reduce",
    ))
    running_task = Task(
        id="77777777-7777-7777-7777-777777777777",
        project_id=1,
        user_id=1,
        step="reduce",
        status="running",
        params={},
        pipeline_id=other_pipeline_id,
    )
    db.add(running_task)
    db.commit()

    user = SimpleNamespace(id=1, role="admin")
    with pytest.raises(HTTPException) as exc_info:
        await router.submit_task(
            TaskSubmit(
                project_id=1,
                pipeline_id=current_pipeline.id,
                step="reduce",
                params={},
            ),
            BackgroundTasks(),
            user,
            db,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "该步骤正在另一 Pipeline 中运行"
    db.refresh(current_pipeline)
    db.refresh(running_task)
    assert current_pipeline.status == "failed"
    assert current_pipeline.current_step == "reduce"
    assert running_task.pipeline_id == other_pipeline_id
    db.close()


@pytest.mark.asyncio
async def test_sync_does_not_overwrite_cancelled_pipeline_on_failure(sqlite_session):
    db = sqlite_session()
    pipeline_id = "88888888-8888-8888-8888-888888888888"
    pipeline = _add_project_and_pipeline(db, pipeline_id, params={}, status="cancelled")
    failed_task = Task(
        id="99999999-9999-9999-9999-999999999999",
        project_id=1,
        user_id=1,
        step="reduce",
        status="failed",
        params={},
        error_msg="worker killed after cancellation",
        pipeline_id=pipeline_id,
    )
    db.add(failed_task)
    db.commit()

    await router._sync_pipeline_after_rerun(db, failed_task)

    db.refresh(pipeline)
    assert pipeline.status == "cancelled"
    assert pipeline.error_step == "reduce"
    assert pipeline.error_msg == "previous failure"
    db.close()


@pytest.mark.asyncio
async def test_cancel_during_rerun_is_not_overwritten(sqlite_session, monkeypatch):
    db = sqlite_session()
    pipeline_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    pipeline = _add_project_and_pipeline(db, pipeline_id, params={}, status="running")
    reduce_task = Task(
        id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        project_id=1,
        user_id=1,
        step="reduce",
        status="completed",
        params={},
        pipeline_id=pipeline_id,
    )
    db.add(reduce_task)
    db.commit()

    async def cancel_during_run(received_pipeline_id, steps, received_db, received_pipeline):
        received_pipeline.status = "cancelled"
        received_db.commit()
        return True

    monkeypatch.setattr(executor, "_run_steps", cancel_during_run)

    await router._sync_pipeline_after_rerun(db, reduce_task)

    db.refresh(pipeline)
    assert pipeline.status == "cancelled"
    db.close()
