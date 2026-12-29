"""
scCloud v2 — 任务管理路由
所有分析步骤通过此模块提交、查询、取消。
替代旧系统中 app-new.R 的 observeEvent(input$button1~8)。
"""

import asyncio
import logging
import os
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth.deps import get_current_user
from app.db.models import Pipeline, Project, Task, User, get_db
from app.utils.r_bridge import call_r_engine, create_task

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/tasks", tags=["任务管理"])


# ===== Schemas =====

class TaskSubmit(BaseModel):
    """提交分析任务。"""
    project_id: int
    pipeline_id: str | None = None
    step: str = Field(
        ...,
        pattern=r"^(qc|normalize|reduce|cluster|markers|enrich|annotate|convert|markers_pairwise|plot_markers|subset_cluster|marker_expr|merge_celltypes|monocle|cellchat|cellchat_pathway|infercnv|wgcna|scenic|scenic_regulon)$",
    )
    params: dict = Field(default_factory=dict)


class TaskResponse(BaseModel):
    id: str
    project_id: int
    step: str
    status: str
    progress: int
    progress_message: str | None
    params: dict | None
    result_path: str | None
    error_msg: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class TaskListResponse(BaseModel):
    total: int
    tasks: list[TaskResponse]


@router.get("/{task_id}/meta_csv")
async def download_meta_csv(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载聚类后的meta.data CSV"""
    from app.utils.r_bridge import call_r_engine
    # 仅按 task_id 查(与 /plot、/result 等兄弟端点一致): 游客 token 续期会换 user_id,
    # 跨会话查看同一项目时 current_user.id 可能 != task.user_id, 若再按 user_id 过滤会误 404。
    # 访问控制沿用全站既有模型(凭不可猜的 task UUID + 登录态), 此处不再额外按 user 过滤。
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    project_id = task.project_id
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    import httpx
    import os as _os
    from app.config import get_settings as _get_settings
    from fastapi.responses import FileResponse as _FileResponse

    settings = _get_settings()
    # 30s 对大数据集(整读上 G 的 seurat_clustered.rds 取 meta.data)太紧 → 冷读/负载下超时报错。
    # read 放宽到 300s(R 端已加缓存, 重复下载不再重读); connect 仍短, 避免 r-engine 不可达时干等 5 分钟。
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
    ) as client:
        resp = await client.post(
            f"{settings.r_engine_url}/meta_csv",
            json={"project_path": project.storage_path},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=500, detail="生成CSV失败")

    result = resp.json()
    csv_path = result.get("csv_path")
    # r-engine 经 jsonlite 序列化, 标量被包成单元素数组 → 解包, 否则 os.path.exists(list) 报
    # "stat: path should be string... not list" → 500, 下载失败。
    if isinstance(csv_path, list):
        csv_path = csv_path[0] if csv_path else None
    if not csv_path or not _os.path.exists(csv_path):
        raise HTTPException(status_code=500, detail="CSV文件未生成")

    return _FileResponse(csv_path, media_type="text/csv", filename="meta_data.csv")


# ===== 后台任务执行函数 =====

# 长耗时步骤的超时覆盖 (秒)
STEP_TIMEOUT_OVERRIDES = {
    "infercnv": 86400,  # 24 小时
    "cellchat": 14400,  # 4 小时
    "monocle": 21600,   # 6 小时
    "wgcna": 21600,     # 6 小时
    "scenic": 43200,    # 12 小时（Genie3 阶段极慢）
}


def _latest_pipeline_task_statuses(db: Session, pipeline_id: str) -> dict[str, str]:
    tasks = (
        db.query(Task)
        .filter(Task.pipeline_id == pipeline_id)
        .order_by(Task.created_at.asc())
        .all()
    )
    statuses: dict[str, str] = {}
    for task in tasks:
        statuses[task.step] = task.status
    return statuses


async def _sync_pipeline_after_rerun(db: Session, task: Task) -> None:
    """单步重跑完成后清除失败状态，并自动继续执行 Pipeline 剩余步骤。"""
    if not task.pipeline_id:
        return
    pipeline = (
        db.query(Pipeline)
        .filter(Pipeline.id == task.pipeline_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not pipeline or pipeline.status == "cancelled":
        return
    if task.status == "failed":
        pipeline.status = "failed"
        pipeline.current_step = task.step
        pipeline.error_step = task.step
        pipeline.error_msg = task.error_msg
        db.commit()
        return
    if task.status != "completed":
        return

    from app.pipeline.executor import PIPELINE_PHASE1, PIPELINE_PHASE2_ALL, _run_steps

    latest = _latest_pipeline_task_statuses(db, pipeline.id)
    remaining: list[str] = []
    is_phase1 = True

    if task.step in PIPELINE_PHASE1 or task.step == "cluster":
        if task.step == "reduce":
            # R 的 reduce 任务本身不包含聚类，重跑成功后需继续跑 cluster
            remaining = ["cluster", "annotate"]
        elif task.step == "cluster":
            remaining = ["annotate"]
        else:
            idx = PIPELINE_PHASE1.index(task.step)
            remaining = PIPELINE_PHASE1[idx + 1 :]
    elif task.step in PIPELINE_PHASE2_ALL:
        is_phase1 = False
        enabled = pipeline.params.get("enabled_steps") if pipeline.params else None
        order = [step for step in PIPELINE_PHASE2_ALL if step in (enabled or [])]
        if not order:
            order = ["markers"]
        if task.step not in order:
            order = PIPELINE_PHASE2_ALL
        idx = order.index(task.step)
        remaining = order[idx + 1 :]
    else:
        pipeline.status = "paused"
        pipeline.current_step = None
        pipeline.error_step = None
        pipeline.error_msg = None
        db.commit()
        return

    if not remaining:
        if is_phase1:
            pipeline.status = "paused"
            pipeline.current_step = None
            if latest.get("annotate") == "completed":
                from app.db.models import Project
                project = db.query(Project).filter(Project.id == pipeline.project_id).first()
                if project:
                    project.has_analyzed = True
        else:
            pipeline.status = "completed"
            pipeline.completed_at = datetime.utcnow()
            pipeline.current_step = None
        pipeline.error_step = None
        pipeline.error_msg = None
        db.commit()
        return

    pipeline.status = "running"
    pipeline.current_step = None
    pipeline.error_step = None
    pipeline.error_msg = None
    db.commit()

    ok = await _run_steps(pipeline.id, remaining, db, pipeline)
    if not ok:
        return
    pipeline = (
        db.query(Pipeline)
        .filter(Pipeline.id == task.pipeline_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not pipeline or pipeline.status == "cancelled":
        return

    if is_phase1:
        pipeline.status = "paused"
        pipeline.current_step = None
        pipeline.error_step = None
        pipeline.error_msg = None
        if _latest_pipeline_task_statuses(db, pipeline.id).get("annotate") == "completed":
            from app.db.models import Project
            project = db.query(Project).filter(Project.id == pipeline.project_id).first()
            if project:
                project.has_analyzed = True
    else:
        pipeline.status = "completed"
        pipeline.completed_at = datetime.utcnow()
        pipeline.current_step = None
        pipeline.error_step = None
        pipeline.error_msg = None
    db.commit()


async def _run_task_background(task_id: str, step: str, payload: dict):
    """
    后台执行分析任务。
    使用独立的数据库 session，避免请求 session 过早关闭。
    """
    from app.db.models import SessionLocal

    db = SessionLocal()
    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        if not task:
            return

        try:
            await call_r_engine(
                endpoint=step,
                payload=payload,
                task=task,
                db=db,
                timeout=STEP_TIMEOUT_OVERRIDES.get(step),
            )
            db.refresh(task)
        except Exception as e:
            # 使用新事务读取已由桥接层写入的终态，保留成功或主动取消。
            db.rollback()
            task = db.query(Task).filter(Task.id == task_id).first()
            if task and task.status not in ("completed", "failed", "cancelled"):
                task.status = "failed"
                task.error_msg = str(e)[:1000]
                db.commit()
        # 同步可能已经启动下游任务；放在执行异常处理之外，只调用一次。
        if task:
            pipeline_id, finished_step = task.pipeline_id, task.step
            try:
                await _sync_pipeline_after_rerun(db, task)
            except Exception as e:
                db.rollback()
                pipeline = (
                    db.query(Pipeline)
                    .filter(Pipeline.id == pipeline_id)
                    .populate_existing()
                    .with_for_update()
                    .first()
                )
                if pipeline and pipeline.status == "running":
                    active = db.query(Task.id).filter(
                        Task.pipeline_id == pipeline_id,
                        Task.id != task_id,
                        Task.status.in_(["pending", "running"]),
                    ).first()
                    if not active:
                        pipeline.status = "failed"
                        pipeline.current_step = finished_step
                        pipeline.error_step = finished_step
                        pipeline.error_msg = f"流程收尾失败（原任务状态已保留）: {e}"[:1000]
                        db.commit()
                # 保留活动下游、已完成/取消的流程和计算结果；异常仍可观测。
                raise
    finally:
        db.close()


# ===== 路由 =====

@router.post("", response_model=TaskResponse, status_code=201)
async def submit_task(
    req: TaskSubmit,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    提交分析任务。

    与旧系统的区别:
    - 旧: 点击 button1~8 → 同步执行 → UI 完全阻塞 (BUG-T3)
    - 新: 提交任务 → 立刻返回 task_id → 后台异步执行
           → 前端通过 WebSocket 实时接收进度 (BUG-T1 修复)
           → 任务状态持久化到 tasks 表 (BUG-T2 修复)
    """
    # 验证项目归属
    project = (
        db.query(Project)
        .filter(
            Project.id == req.project_id,
            Project.user_id == current_user.id,
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    pipeline = None
    if req.pipeline_id:
        pipeline = (
            db.query(Pipeline)
            .filter(
                Pipeline.id == req.pipeline_id,
                Pipeline.project_id == req.project_id,
                Pipeline.user_id == current_user.id,
            )
            .first()
        )
        if not pipeline:
            raise HTTPException(status_code=400, detail="Pipeline 不存在或不属于当前项目")

    # 内存准入预检(#42): 预算满 → 503「资源紧张请稍后重试」; 数据过大超单任务上限 → 400。
    # 权威预约在 call_r_engine 执行时做; 这里只为提交即时反馈弹窗。
    from app.utils import admission
    from app.config import get_settings as _get_settings
    try:
        _inputs = admission.input_paths_from_params(req.params) if req.step == "qc" else None
        if _inputs is not None:
            admission.validate_input_paths(project.storage_path, _inputs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if current_user.role != "admin":
        _ok, _code, _msg = await admission.precheck(req.step, project.storage_path, _get_settings(), input_paths=_inputs)
        if not _ok:
            raise HTTPException(status_code=_code, detail=_msg)

    # 检查是否有同步骤的进行中任务
    # plot_markers / cellchat_pathway / scenic_regulon 是只读可视化，允许多参数并发；其他步骤保持互斥
    if req.step in ("plot_markers", "cellchat_pathway", "scenic_regulon"):
        existing = (
            db.query(Task)
            .filter(
                Task.project_id == req.project_id,
                Task.step == req.step,
                Task.status.in_(["pending", "running"]),
                Task.params == req.params,
            )
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"相同参数的 plot_markers 任务已在运行中 (ID: {existing.id})",
            )
    else:
        existing = (
            db.query(Task)
            .filter(
                Task.project_id == req.project_id,
                Task.step == req.step,
                Task.status.in_(["pending", "running"]),
            )
            .first()
        )
        if existing:
            if pipeline is not None:
                if existing.pipeline_id not in (None, pipeline.id):
                    raise HTTPException(
                        status_code=409,
                        detail="该步骤正在另一 Pipeline 中运行",
                    )
                if not existing.pipeline_id:
                    existing.pipeline_id = pipeline.id
                pipeline.status = "running"
                pipeline.current_step = req.step
                pipeline.error_step = None
                pipeline.error_msg = None
                db.commit()
            raise HTTPException(
                status_code=409,
                detail=f"该步骤已有任务在运行中 (ID: {existing.id})",
            )

    # 创建任务记录
    task = create_task(
        db=db,
        project_id=req.project_id,
        user_id=current_user.id,
        step=req.step,
        params=req.params,
        pipeline_id=req.pipeline_id,
    )
    if pipeline is not None:
        pipeline.status = "running"
        pipeline.current_step = req.step
        pipeline.error_step = None
        pipeline.error_msg = None
        db.commit()

    # ── 自动清理：每步骤只保留最近 20 条已完成/失败/取消的任务 ──
    MAX_HISTORY = 20
    old_tasks = (
        db.query(Task)
        .filter(
            Task.project_id == req.project_id,
            Task.step == req.step,
            Task.status.in_(["completed", "failed", "cancelled"]),
        )
        .order_by(Task.created_at.desc())
        .all()
    )
    if len(old_tasks) >= MAX_HISTORY:
        # 删除超出上限的最旧记录（保留 MAX_HISTORY - 1 条，给新任务留位置）
        to_delete = old_tasks[MAX_HISTORY - 1 :]
        for t in to_delete:
            db.delete(t)
        db.commit()

    # 构造 R 引擎调用参数
    # 确保项目目录可写: 后端容器 root 经 NFS root_squash 落地为 nobody, R 引擎为 uid 1000,
    # 目录归 nobody:nobody 只能靠 o+w 让 R 引擎可写(完整说明见 projects/router create_project)。
    if project.storage_path and os.path.isdir(project.storage_path):
        os.chmod(project.storage_path, 0o777)

    payload = {
        "project_path": project.storage_path,
        "params": {
            **(req.params or {}),
            "task_id": task.id,
        },
    }

    # 后台异步执行 — 不阻塞请求响应
    background_tasks.add_task(
        _run_task_background,
        task_id=task.id,
        step=req.step,
        payload=payload,
    )

    return task


@router.get("", response_model=TaskListResponse)
async def list_tasks(
    project_id: int | None = None,
    status: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    查询任务列表。
    支持按 project_id 和 status 筛选。
    刷新页面后调用此接口恢复状态 (BUG-T2 修复核心)。
    """
    query = db.query(Task).filter(Task.user_id == current_user.id)

    if project_id is not None:
        query = query.filter(Task.project_id == project_id)
    if status is not None:
        query = query.filter(Task.status == status)

    tasks = query.order_by(Task.created_at.desc()).all()
    return TaskListResponse(total=len(tasks), tasks=tasks)


@router.get("/example-rds")
async def download_example_rds():
    """Download example RDS file for testing (no auth required)."""
    import os
    from fastapi.responses import FileResponse

    example_path = "/app/data/examples/example.Samples.rds"
    if not os.path.exists(example_path):
        alt_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            "..", "r-engine", "data", "examples", "example.Samples.rds"
        )
        example_path = alt_path if os.path.exists(alt_path) else example_path

    if not os.path.exists(example_path):
        raise HTTPException(status_code=404, detail="Example file not found")

    return FileResponse(
        example_path,
        media_type="application/octet-stream",
        filename="example.Samples.rds",
    )


@router.get("/example-marker")
async def download_example_marker():
    """下载示例 Marker 基因文件（公开访问，无需认证）。"""
    import os
    from fastapi.responses import FileResponse

    # 示例文件存放在 r-engine data 卷中
    example_path = "/app/data/examples/example.marker.txt"
    if not os.path.exists(example_path):
        # 兼容开发环境
        alt_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            "..", "r-engine", "data", "examples", "example.marker.txt"
        )
        example_path = alt_path if os.path.exists(alt_path) else example_path

    if not os.path.exists(example_path):
        raise HTTPException(status_code=404, detail="示例文件不存在")

    return FileResponse(
        example_path,
        media_type="text/plain",
        filename="example.marker.txt",
    )


@router.get("/example-cell-anno")
async def download_example_cell_anno():
    """下载示例细胞注释文件（Cluster, CellType, Markers）。"""
    import os
    from fastapi.responses import FileResponse

    example_path = "/app/data/examples/example.cellAnno.txt"
    if not os.path.exists(example_path):
        alt_path = os.path.join(os.path.dirname(__file__), "..", "data", "examples", "example.cellAnno.txt")
        example_path = os.path.normpath(alt_path) if os.path.exists(os.path.normpath(alt_path)) else example_path

    if not os.path.exists(example_path):
        raise HTTPException(status_code=404, detail="示例文件不存在")

    return FileResponse(
        example_path,
        media_type="text/plain",
        filename="example.cellAnno.txt",
    )


@router.get("/example-sample-rds")
async def download_example_sample_rds():
    """下载示例数据文件（Samples.filter.rds）。"""
    import os
    from fastapi.responses import FileResponse

    example_path = "/app/data/examples/Samples.filter.rds"
    if not os.path.exists(example_path):
        alt_path = os.path.join(os.path.dirname(__file__), "..", "data", "examples", "Samples.filter.rds")
        example_path = os.path.normpath(alt_path) if os.path.exists(os.path.normpath(alt_path)) else example_path

    if not os.path.exists(example_path):
        raise HTTPException(status_code=404, detail="示例文件不存在")

    return FileResponse(
        example_path,
        media_type="application/octet-stream",
        filename="Samples.filter.rds",
    )


@router.post("/marker-file")
async def upload_marker_file(
    project_id: int,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    上传 Marker 基因列表文件到项目目录。
    文件格式: TSV（制表符分隔），包含 CellType 和 Markers 列。
    """
    import os

    project = (
        db.query(Project)
        .filter(Project.id == project_id, Project.user_id == current_user.id)
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    # 保存到项目目录
    save_path = os.path.join(project.storage_path, "marker_genes.txt")
    content = await file.read()
    with open(save_path, "wb") as f:
        f.write(content)

    return {"path": save_path, "filename": file.filename}


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取单个任务详情。"""
    # 不检查 user_id 所有权 — task_id 是 UUID（不可猜测），guest token 续期会换用户
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task



def _unbox_r_scalars(obj):
    """R jsonlite wraps every scalar in a single-element list. Recursively unwrap."""
    if isinstance(obj, list):
        if len(obj) == 1:
            return _unbox_r_scalars(obj[0])
        return [_unbox_r_scalars(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _unbox_r_scalars(v) for k, v in obj.items()}
    return obj
@router.get("/{task_id}/result")
async def get_task_result(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    获取任务的详细分析结果数据 (JSON)。
    R 引擎完成后，结果保存在 {project_path}/{step}_result.json。
    """
    import json
    import os

    # 不检查 user_id 所有权 — task_id 是 UUID（不可猜测），guest token 续期会换用户
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != "completed":
        raise HTTPException(status_code=400, detail="任务尚未完成")

    # 获取项目路径
    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    result_file = os.path.join(project.storage_path, f"{task.step}_result.json")
    if not os.path.exists(result_file):
        raise HTTPException(status_code=404, detail="结果文件不存在")

    with open(result_file, "r") as f:
        result = json.load(f)

    # 回填 original_celltype：旧数据可能没有此字段
    if task.step == "annotate" and "marker_table" in result:
        needs_backfill = any("original_celltype" not in row for row in result["marker_table"])
        if needs_backfill:
            singler_labels = result.get("singler_labels", {})
            for row in result["marker_table"]:
                if "original_celltype" not in row:
                    cid = row.get("cluster_id", "")
                    orig = singler_labels.get(cid, row.get("celltype", ""))
                    # R 引擎返回的 singler_labels 值可能是列表
                    if isinstance(orig, list):
                        orig = orig[0] if orig else row.get("celltype", "")
                    row["original_celltype"] = orig

    return _unbox_r_scalars(result)


@router.put("/{task_id}/result")
async def update_task_result(
    task_id: str,
    body: dict,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    更新任务结果数据（用于保存注释编辑等前端修改）。
    将前端传入的字段合并写入 {step}_result.json。
    """
    import json
    import os

    # 不检查 user_id 所有权 — task_id 是 UUID（不可猜测），guest token 续期会换用户
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != "completed":
        raise HTTPException(status_code=400, detail="任务尚未完成")

    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    result_file = os.path.join(project.storage_path, f"{task.step}_result.json")
    if not os.path.exists(result_file):
        raise HTTPException(status_code=404, detail="结果文件不存在")

    # 读取现有数据，合并更新
    with open(result_file, "r") as f:
        existing = json.load(f)

    existing.update(body)

    with open(result_file, "w") as f:
        json.dump(existing, f, ensure_ascii=False)

    # 注释结果被修改后，自动重新运行已完成的 Phase 2 步骤
    if task.step == "annotate" and task.pipeline_id:
        from app.db.models import Pipeline
        from app.pipeline.executor import PIPELINE_PHASE2_ALL, resume_pipeline
        phase2_tasks = (
            db.query(Task)
            .filter(
                Task.pipeline_id == task.pipeline_id,
                Task.step.in_(PIPELINE_PHASE2_ALL),
                Task.status.in_(["completed", "pending", "failed"]),
            )
            .all()
        )
        if phase2_tasks:
            enabled_steps = list(set(t.step for t in phase2_tasks))
            for t in phase2_tasks:
                t.status = "pending"
                t.result_path = None
                t.error_msg = None
            pipeline = db.query(Pipeline).filter(Pipeline.id == task.pipeline_id).first()
            if pipeline:
                pipeline.status = "running"
            db.commit()
            background_tasks.add_task(resume_pipeline, task.pipeline_id, enabled_steps)

    return {"status": "success"}


@router.get("/{task_id}/plot")
async def get_task_plot(
    task_id: str,
    name: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    提供任务输出文件（PNG 图 / CSV 表）。
    R 引擎生成的 ggplot2 图片通过此端点直接返回给前端展示。

    参数:
        name: 文件名（如 plot_enrich_GO_Up.png / enrich_GO_Up.csv）
    """
    import os
    from fastapi.responses import FileResponse

    # 不检查 user_id 所有权 — task_id 是 UUID（不可猜测），guest token 续期会换用户
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    # 安全检查：只允许 plot_*.png 和 *.csv 文件，防止目录穿越
    safe_extensions = {".png", ".csv", ".pdf", ".rds", ".txt", ".svg", ".tiff", ".tif"}
    ext = os.path.splitext(name)[1].lower()
    if ext not in safe_extensions or ".." in name or "/" in name:
        raise HTTPException(status_code=400, detail="不支持的文件类型或路径")

    file_path = os.path.join(project.storage_path, name)
    if not os.path.exists(file_path):
        # 递归查找（最多3层子目录），支持 WGCNA 多细胞类型嵌套目录
        found = False
        for root, dirs, files in os.walk(project.storage_path):
            depth = root.replace(project.storage_path, '').count(os.sep)
            if depth > 3:
                dirs.clear()
                continue
            if name in files:
                file_path = os.path.join(root, name)
                found = True
                break
        if not found:
            raise HTTPException(status_code=404, detail=f"文件 {name} 不存在")

    if ext == ".png": media_type = "image/png"
    elif ext == ".csv": media_type = "text/csv"
    elif ext == ".pdf": media_type = "application/pdf"
    elif ext == ".svg": media_type = "image/svg+xml"
    elif ext in (".tiff", ".tif"): media_type = "image/tiff"
    elif ext == ".rds": media_type = "application/octet-stream"
    else: media_type = "application/octet-stream"
    return FileResponse(file_path, media_type=media_type, filename=name)



@router.post("/{task_id}/cancel", response_model=TaskResponse)
async def cancel_task(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取消任务 (pending/running 均可取消; running 重任务通过 Redis 信号让 worker kill 子进程)。"""
    # 不检查 user_id 所有权 — task_id 是 UUID（不可猜测），guest token 续期会换用户
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    if task.status not in ("pending", "running"):
        raise HTTPException(
            status_code=400,
            detail=f"当前状态 '{task.status}' 不可取消",
        )

    task.status = "cancelled"
    db.commit()

    # 取消全链路 (#42 M3)：发 Redis kill 信号 → worker kill -9 run_job 子进程，立刻中止当前步。
    try:
        import redis.asyncio as aioredis
        from app.config import get_settings
        settings = get_settings()
        r = aioredis.from_url(settings.redis_url)
        await r.set(f"scc:cancel:{task.id}", "1", ex=600)  # worker 每秒轮询, 10min 足够; 别留 2h (bot #64)
        await r.aclose()
    except Exception as e:
        # Redis 不可用不阻塞取消(DB 已置 cancelled, 退化为步骤间停), 但别静默吞——留日志便于排查 (bot #64)
        logger.warning(f"[cancel] 发送 Redis 取消信号失败 task={task.id}: {e}")

    db.refresh(task)
    return task
