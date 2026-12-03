"""Pipeline 响应应携带各任务参数，供前端“重新运行”复用。"""
from app.db.models import Pipeline, Task
from app.pipeline.router import PipelineResponse


def test_pipeline_response_includes_task_params(sqlite_session):
    db = sqlite_session()
    pipeline_id = "33333333-3333-3333-3333-333333333333"
    params = {
        "interest_types": ["CD4+ T cells"],
        "min_fraction": 0.06,
        "plot_format": "png",
    }
    db.add(Pipeline(
        id=pipeline_id,
        project_id=1,
        user_id=1,
        params={"wgcna": params, "enabled_steps": ["wgcna"]},
        status="failed",
        error_step="wgcna",
        error_msg="cannot open the connection",
    ))
    db.add(Task(
        id="44444444-4444-4444-4444-444444444444",
        project_id=1,
        user_id=1,
        step="wgcna",
        status="failed",
        progress=95,
        params=params,
        pipeline_id=pipeline_id,
    ))
    db.commit()

    response = PipelineResponse(db.get(Pipeline, pipeline_id)).dict()
    task = next(item for item in response["tasks"] if item["step"] == "wgcna")
    assert task["params"] == params
    db.close()
