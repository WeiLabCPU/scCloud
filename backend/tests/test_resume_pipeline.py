"""Phase 2 恢复入口：取消后的 Pipeline 应能重新配置并继续分析。"""
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.db.models import Pipeline
from app.pipeline import executor
from app.pipeline.router import resume_pipeline_endpoint


def _mk_pipeline(SessionLocal, status):
    db = SessionLocal()
    pipeline = Pipeline(
        id="11111111-1111-1111-1111-111111111111",
        project_id=1,
        user_id=1,
        params={"wgcna": {"min_fraction": 0.1}},
        status=status,
        current_step="wgcna",
        error_step="wgcna",
        error_msg="previous failure",
    )
    db.add(pipeline)
    db.commit()
    db.close()


@pytest.mark.asyncio
async def test_resume_cancelled_pipeline(sqlite_session, monkeypatch):
    _mk_pipeline(sqlite_session, "cancelled")
    scheduled = []

    async def fake_resume(pipeline_id, enabled_steps):
        scheduled.append((pipeline_id, enabled_steps))

    monkeypatch.setattr(executor, "resume_pipeline", fake_resume)

    db = sqlite_session()
    user = SimpleNamespace(role="admin", total_quota=0, used_quota=0)
    background_tasks = BackgroundTasks()
    result = await resume_pipeline_endpoint(
        pipeline_id="11111111-1111-1111-1111-111111111111",
        data={"params": {"wgcna": {"min_fraction": 0.2}}, "enabled_steps": ["wgcna"]},
        background_tasks=background_tasks,
        db=db,
        user=user,
    )

    pipeline = db.query(Pipeline).filter(Pipeline.id == result["pipeline_id"]).first()
    assert result["status"] == "running"
    assert pipeline.current_step is None
    assert pipeline.error_step is None
    assert pipeline.error_msg is None
    assert pipeline.params["enabled_steps"] == ["wgcna"]
    assert pipeline.params["wgcna"]["min_fraction"] == 0.2
    assert background_tasks.tasks[0].args == (
        "11111111-1111-1111-1111-111111111111",
        ["wgcna"],
    )
    db.close()


@pytest.mark.asyncio
async def test_resume_without_body_persists_cleared_error_state(sqlite_session, monkeypatch):
    _mk_pipeline(sqlite_session, "cancelled")
    scheduled = []

    async def fake_resume(pipeline_id):
        scheduled.append(pipeline_id)

    monkeypatch.setattr(executor, "resume_pipeline", fake_resume)

    db = sqlite_session()
    user = SimpleNamespace(role="admin", total_quota=0, used_quota=0)
    background_tasks = BackgroundTasks()
    result = await resume_pipeline_endpoint(
        pipeline_id="11111111-1111-1111-1111-111111111111",
        data=None,
        background_tasks=background_tasks,
        db=db,
        user=user,
    )
    await background_tasks()
    db.close()

    persisted = sqlite_session().query(Pipeline).filter(
        Pipeline.id == result["pipeline_id"]
    ).first()
    assert persisted.current_step is None
    assert persisted.error_step is None
    assert persisted.error_msg is None
    assert scheduled == ["11111111-1111-1111-1111-111111111111"]
    assert background_tasks.tasks[0].args == ("11111111-1111-1111-1111-111111111111",)


@pytest.mark.asyncio
async def test_resume_still_rejects_running_pipeline(sqlite_session):
    _mk_pipeline(sqlite_session, "running")

    db = sqlite_session()
    user = SimpleNamespace(role="admin", total_quota=0, used_quota=0)
    with pytest.raises(HTTPException) as exc_info:
        await resume_pipeline_endpoint(
            pipeline_id="11111111-1111-1111-1111-111111111111",
            data=None,
            background_tasks=BackgroundTasks(),
            db=db,
            user=user,
        )

    assert exc_info.value.status_code == 400
    db.close()


@pytest.mark.asyncio
async def test_resume_deduplicates_cell_types_before_persisting(sqlite_session):
    _mk_pipeline(sqlite_session, "paused")
    ref = {"cellType": "B-cells", "refType": "reference"}
    query = {"cellType": "QA_C1", "refType": "query"}
    params = {
        "infercnv": {"infer_df": [ref, query, query]},
        "wgcna": {"interest_types": ["Neurons", "QA_C1", "QA_C1"]},
    }
    with sqlite_session() as db:
        await resume_pipeline_endpoint(
            pipeline_id="11111111-1111-1111-1111-111111111111",
            data={"params": params, "enabled_steps": list(params)},
            background_tasks=BackgroundTasks(), db=db,
            user=SimpleNamespace(role="admin", total_quota=0, used_quota=0),
        )
        saved = db.query(Pipeline).one().params
        assert saved["infercnv"]["infer_df"] == [ref, query]
        assert saved["wgcna"]["interest_types"] == ["Neurons", "QA_C1"]


@pytest.mark.asyncio
async def test_resume_rejects_conflicting_infercnv_roles(sqlite_session):
    _mk_pipeline(sqlite_session, "paused")
    tasks = BackgroundTasks()
    rows = [{"cellType": "QA_C1", "refType": role} for role in ("reference", "query")]
    with sqlite_session() as db:
        with pytest.raises(HTTPException) as exc:
            await resume_pipeline_endpoint(
                pipeline_id="11111111-1111-1111-1111-111111111111",
                data={"params": {"infercnv": {"infer_df": rows}}, "enabled_steps": ["infercnv"]},
                background_tasks=tasks, db=db,
                user=SimpleNamespace(role="admin", total_quota=0, used_quota=0),
            )
        assert exc.value.status_code == 400
        assert "QA_C1" in exc.value.detail
        assert not tasks.tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("step, key, item", [
    ("infercnv", "infer_df", {"cellType": "B-cells", "refType": "reference"}),
    ("wgcna", "interest_types", "Neurons"),
])
async def test_replayed_groups_are_unique_before_queue(sqlite_session, monkeypatch, step, key, item):
    from app.db.models import Task
    from app.utils import r_bridge

    queued = []

    async def capture(endpoint, payload, task, db, settings):
        queued.append(payload["params"])
        return {"status": "success"}

    monkeypatch.setattr(r_bridge, "_run_via_queue", capture)
    with sqlite_session() as db:
        task = Task(id="22222222-2222-2222-2222-222222222222", project_id=1,
                    user_id=1, step=step, status="pending", progress=0)
        db.add(task)
        db.commit()
        params = {key: [item, item], "task_id": task.id}
        await r_bridge.call_r_engine(step, {"params": params}, task, db)
        assert queued == [{key: [item], "task_id": task.id}]
        assert params[key] == [item, item]
