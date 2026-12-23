"""
scCloud v2 — 分片上传路由
支持大文件 (>1GB RDS/H5AD) 的断点续传。

流程:
  1. POST /api/upload/init → 获取 upload_id
  2. POST /api/upload/chunk → 逐片上传 (每片 5MB)
  3. POST /api/upload/complete → 合并所有分片

前端使用 File.slice() 分割文件，并行/顺序上传每一片。
"""

import asyncio
import json
import logging
import os
import re
import shutil
import uuid

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from app.auth.deps import get_current_user
from app.config import get_settings
from app.db.models import User
from app.utils.storage_paths import (
    ensure_dir_mode,
    ensure_user_root,
    is_path_within,
    user_uploads_dir,
)

router = APIRouter(prefix="/api/upload", tags=["文件上传"])

_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _get_chunk_root() -> str:
    """分片临时存储根目录（放在 projects_root/_tmp/chunks，避免 128MB /tmp tmpfs 满盘）。"""
    root = get_settings().upload_chunk_dir
    os.makedirs(root, exist_ok=True)
    return root


def _chunk_dir_for(upload_id: str) -> str:
    if not _UPLOAD_ID_RE.match(upload_id or ""):
        raise HTTPException(status_code=400, detail="无效的 Upload ID")
    return os.path.join(_get_chunk_root(), upload_id)


CHUNK_SIZE = 5 * 1024 * 1024
logger = logging.getLogger(__name__)


def _upload_meta(directory: str, user_id: int) -> tuple[str, int]:
    try:
        with open(os.path.join(directory, "_meta.txt"), encoding="utf-8") as f:
            name, size, owner = f.read().splitlines()
        if owner != str(user_id):
            raise HTTPException(status_code=403, detail="无权访问此上传")
        return name, int(size)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="上传元数据丢失或无效") from exc


def _merge_chunks(directory: str, path: str, size: int) -> int:
    files = sorted(f for f in os.listdir(directory) if f.startswith("chunk_"))
    if not files or size <= 0 or any(f != f"chunk_{i:06d}" for i, f in enumerate(files)):
        raise HTTPException(status_code=400, detail="上传分片不完整，请重新上传")
    # 兼容使用较小分片的客户端。除末片外分片长度必须一致。
    width = os.path.getsize(os.path.join(directory, files[0]))
    if not width or len(files) != (size + width - 1) // width:
        raise HTTPException(status_code=400, detail="分片数量或文件大小不匹配，请重新上传")
    partial = f"{path}.{uuid.uuid4().hex}.part"
    try:
        with open(partial, "xb") as out:
            for index, name in enumerate(files):
                with open(os.path.join(directory, name), "rb") as src:
                    if os.fstat(src.fileno()).st_size != min(width, size - index * width):
                        raise HTTPException(status_code=400, detail="分片长度错误，请重新上传")
                    shutil.copyfileobj(src, out, length=1024 * 1024)
        if os.path.getsize(partial) != size:
            raise HTTPException(status_code=400, detail="文件大小与原文件不一致，请重新上传")
        os.replace(partial, path)
    finally:
        if os.path.exists(partial):
            os.unlink(partial)
    return len(files)


class InitUploadResponse(BaseModel):
    upload_id: str
    chunk_size: int


class ChunkResponse(BaseModel):
    upload_id: str
    chunk_index: int
    received: int


class CompleteUploadResponse(BaseModel):
    status: str
    path: str
    filename: str
    size_mb: float
    total_chunks: int


@router.post("/init", response_model=InitUploadResponse)
async def init_upload(
    filename: str = Form(...),
    file_size: int = Form(...),
    current_user: User = Depends(get_current_user),
):
    """
    初始化分片上传 — 返回 upload_id 用于后续分片标识。
    默认分片大小 5MB，前端据此切分文件。
    """
    # 配额检查（仅 super/admin）
    if current_user.total_quota and current_user.used_quota >= current_user.total_quota:
        raise HTTPException(
            status_code=403,
            detail="操作配额使用结束，无法继续进行。",
        )

    if file_size <= 0:
        raise HTTPException(status_code=400, detail="不能上传空文件")
    if filename != os.path.basename(filename) or filename.splitlines() != [filename] or any(
        c in filename for c in ("\r", "\n", "\x00", "\\")
    ):
        raise HTTPException(status_code=400, detail="文件名无效")

    # 验证文件类型
    allowed_ext = {".rds", ".h5seurat", ".h5ad", ".h5", ".rdata", ".loom"}
    ext = os.path.splitext(filename)[1].lower()
    if ext not in allowed_ext:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件类型: {ext}，支持: {', '.join(allowed_ext)}",
        )

    # 检查大小限制 (默认 30GB)
    settings = get_settings()
    max_bytes = settings.max_upload_size_gb * 1024 * 1024 * 1024
    if file_size > max_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"文件过大 ({file_size / 1e9:.1f}GB)，"
                   f"上限 {settings.max_upload_size_gb}GB",
        )

    upload_id = uuid.uuid4().hex
    chunk_dir = _chunk_dir_for(upload_id)
    os.makedirs(chunk_dir, exist_ok=True)

    # 保存元数据
    meta_path = os.path.join(chunk_dir, "_meta.txt")
    with open(meta_path, "w") as f:
        f.write(f"{filename}\n{file_size}\n{current_user.id}\n")

    return InitUploadResponse(upload_id=upload_id, chunk_size=CHUNK_SIZE)


@router.post("/chunk", response_model=ChunkResponse)
async def upload_chunk(
    upload_id: str = Form(...),
    chunk_index: int = Form(...),
    chunk: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """
    上传单个分片。
    前端使用 File.slice(start, end) 切片后逐个上传。
    """
    chunk_dir = _chunk_dir_for(upload_id)
    if not os.path.exists(chunk_dir):
        raise HTTPException(status_code=404, detail="Upload ID 不存在")

    _upload_meta(chunk_dir, current_user.id)
    if chunk_index < 0:
        raise HTTPException(status_code=400, detail="分片序号无效")
    # 保存分片
    chunk_path = os.path.join(chunk_dir, f"chunk_{chunk_index:06d}")
    content = await chunk.read(CHUNK_SIZE + 1)
    if not content or len(content) > CHUNK_SIZE:
        raise HTTPException(status_code=400, detail="分片大小无效")

    with open(chunk_path, "wb") as f:
        f.write(content)

    return ChunkResponse(
        upload_id=upload_id,
        chunk_index=chunk_index,
        received=len(content),
    )


@router.post("/complete", response_model=CompleteUploadResponse)
async def complete_upload(
    upload_id: str = Form(...),
    project_id: int = Form(None),
    sample_groups: str = Form(None),
    current_user: User = Depends(get_current_user),
):
    """
    合并所有分片为完整文件。
    合并后清理临时分片目录。
    """
    from app.db.models import Project, SessionLocal

    settings = get_settings()

    # 配额检查（仅 super/admin）
    if current_user.total_quota and current_user.used_quota >= current_user.total_quota:
        raise HTTPException(
            status_code=403,
            detail="操作配额使用结束，无法继续进行。",
        )

    chunk_dir = _chunk_dir_for(upload_id)

    if not os.path.exists(chunk_dir):
        raise HTTPException(status_code=404, detail="Upload ID 不存在")

    # 分析后禁止上传（非 admin）
    if current_user.role != "admin":
        from app.db.models import Project
        db_check = SessionLocal()
        try:
            user_projects = db_check.query(Project).filter(
                Project.user_id == current_user.id
            ).order_by(Project.created_at.desc()).all()
            if user_projects and user_projects[0].has_analyzed:
                raise HTTPException(
                    status_code=403,
                    detail="分析已开始，当前账户类型无法继续上传新文件。",
                )
        finally:
            db_check.close()

    original_filename, total_size = _upload_meta(chunk_dir, current_user.id)

    # 确定最终存储路径 — 使用项目的 storage_path 保持一致
    if project_id:
        db = SessionLocal()
        try:
            project = (
                db.query(Project)
                .filter(
                    Project.id == project_id,
                    Project.user_id == current_user.id,
                )
                .first()
            )
            if not project:
                raise HTTPException(status_code=404, detail="项目不存在")
            dest_dir = os.path.join(project.storage_path, "_uploaded")
        finally:
            db.close()
    else:
        ensure_user_root(settings.projects_root, current_user.id, current_user.username)
        dest_dir = user_uploads_dir(
            settings.projects_root,
            current_user.id,
            current_user.username,
        )
    ensure_dir_mode(dest_dir, 0o777)

    # 生成唯一文件名
    ext = os.path.splitext(original_filename)[1].lower()

    # 每次上传独立落盘，避免同名重传破坏已有样本或正在运行的任务。
    safe_name = f"{uuid.uuid4().hex[:8]}_{original_filename}"
    final_path = os.path.join(dest_dir, safe_name)
    count = await asyncio.to_thread(_merge_chunks, chunk_dir, final_path, total_size)
    if ext in {".h5seurat", ".h5", ".rdata", ".loom"}:
        try:
            converted_path = await _auto_convert_to_rds(final_path, ext, original_filename)
            if not os.path.isfile(converted_path) or not os.path.getsize(converted_path):
                raise RuntimeError("未生成有效的 RDS 文件")
        except Exception as exc:
            logger.exception("上传格式转换失败 %s", ext)
            detail = "格式转换超时，请稍后重试" if isinstance(exc, httpx.TimeoutException) else (
                f"{ext} 文件格式转换失败，请检查文件内容或联系管理员"
            )
            raise HTTPException(status_code=400, detail=detail) from exc
        finally:
            os.unlink(final_path)
        final_path = converted_path
    shutil.rmtree(chunk_dir, ignore_errors=True)

    if sample_groups:
        try:
            groups_data = json.loads(sample_groups)
            if isinstance(groups_data, dict) and groups_data:
                with open(f"{final_path}_groups.json", "w", encoding="utf-8") as gf:
                    json.dump(groups_data, gf, ensure_ascii=False)
        except (ValueError, OSError):
            logger.warning("无法保存上传样本分组", exc_info=True)

    # 递增上传配额（仅 super/admin）
    db2 = SessionLocal()
    try:
        user = db2.query(User).filter(User.id == current_user.id).first()
        if user:
            user.used_quota = (user.used_quota or 0) + 1
            db2.commit()
    except Exception:
        db2.rollback()
        logger.exception("登记上传配额失败")
    finally:
        db2.close()

    return CompleteUploadResponse(
        status="completed",
        path=final_path,
        filename=original_filename,
        size_mb=total_size / 1024 / 1024,
        total_chunks=count,
    )


class SampleInfo(BaseModel):
    """样本信息"""
    name: str
    cell_count: int


class InspectResponse(BaseModel):
    """文件解析结果"""
    filename: str
    n_cells: int  # 细胞数
    n_genes: int  # 基因数
    n_rows: int  # 兼容旧字段, 现统一 = 细胞数
    n_cols: int  # 兼容旧字段, 现统一 = 基因数
    genes: list[str]  # 基因名列表
    gene_ids: list[str]  # Ensemble ID 列表
    file_size_mb: float
    metadata_columns: list[str] = []  # 元数据列名（Sample, Group, CellType 等）
    samples: list[SampleInfo] = []  # 样本列表（从 Sample 列检测）
    ensembl_version: str = "unknown"  # Ensembl 版本推断


@router.post("/inspect", response_model=InspectResponse)
async def inspect_file(
    upload_id: str = Form(...),
    current_user: User = Depends(get_current_user),
):
    """
    解析已上传的文件，返回维度信息和基因名。
    通过 R 引擎 /inspect 端点解析，支持 .rds, .h5ad, .h5seurat 格式。
    """

    chunk_dir = _chunk_dir_for(upload_id)
    if not os.path.exists(chunk_dir):
        raise HTTPException(status_code=404, detail="Upload ID 不存在")

    original_filename, size = _upload_meta(chunk_dir, current_user.id)
    # 创建临时文件（放在共享卷 _tmp/inspect 中，R 引擎容器也能访问）
    settings = get_settings()
    tmp_dir = settings.inspect_tmp_dir
    ensure_dir_mode(settings.tmp_root, 0o777)
    ensure_dir_mode(tmp_dir, 0o777)

    ext = os.path.splitext(original_filename)[1].lower()
    tmp_path = os.path.join(tmp_dir, f"{uuid.uuid4().hex}{ext}")
    await asyncio.to_thread(_merge_chunks, chunk_dir, tmp_path, size)
    try:
        return await _inspect_response(tmp_path, original_filename, cache_count=False)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


async def _auto_convert_to_rds(input_path: str, ext: str, original_filename: str) -> str:
    """
    上传完成后自动将非 RDS 格式转换为 RDS。
    返回转换后的 RDS 文件路径。失败时抛出异常。
    """
    settings = get_settings()

    # 确定输入格式
    ext_to_format = {
        ".h5ad": "h5ad",
        ".h5seurat": "h5seurat",
        ".h5": "h5",
        ".rdata": "rdata",
        ".loom": "loom",
        ".csv": "csv",
        ".tsv": "tsv",
        ".txt": "tsv",
    }
    input_format = ext_to_format.get(ext)
    if not input_format:
        raise ValueError(f"不支持自动转换的格式: {ext}")

    # 输出路径：同目录下替换扩展名为 .rds
    output_path = os.path.splitext(input_path)[0] + ".rds"

    payload = {
        "direction": "import",
        "input_path": input_path,
        "input_format": input_format,
        "output_path": output_path,
    }

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0)
    ) as client:
        resp = await client.post(
            f"{settings.r_engine_url}/convert",
            json=payload,
        )

    if resp.status_code != 200:
        detail = resp.json().get("error", resp.text) if resp.headers.get("content-type", "").startswith("application/json") else resp.text
        raise RuntimeError(f"R 引擎转换失败: {detail}")

    return output_path


async def _call_r_engine_inspect(file_path: str, filename: str) -> dict:
    """调用 R 引擎 /inspect 端点解析文件"""
    settings = get_settings()
    r_engine_url = settings.r_engine_url

    async with httpx.AsyncClient(timeout=600.0) as client:
        resp = await client.post(
            f"{r_engine_url}/inspect",
            json={"file_path": file_path, "filename": filename},
        )
        if resp.status_code != 200:
            detail = resp.json().get("error", resp.text)
            raise Exception(f"R 引擎解析失败: {detail}")
        return resp.json()


@router.get("/status/{upload_id}")
async def upload_status(
    upload_id: str,
    current_user: User = Depends(get_current_user),
):
    """查询上传进度 — 返回已接收的分片数量。"""
    chunk_dir = _chunk_dir_for(upload_id)
    if not os.path.exists(chunk_dir):
        raise HTTPException(status_code=404, detail="Upload ID 不存在")

    _upload_meta(chunk_dir, current_user.id)
    chunk_files = [f for f in os.listdir(chunk_dir) if f.startswith("chunk_")]

    return {
        "upload_id": upload_id,
        "received_chunks": len(chunk_files),
    }


@router.post("/inspect-path", response_model=InspectResponse)
async def inspect_file_by_path(
    file_path: str = Form(...),
    current_user: User = Depends(get_current_user),
):
    """
    按文件路径解析文件（用于已存在于项目目录中的文件）。
    安全检查：路径必须在当前用户的某个项目 storage_path 下。
    """
    from app.db.models import Project, SessionLocal

    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="文件不存在")

    # 安全检查：验证路径属于当前用户的某个项目
    db = SessionLocal()
    try:
        user_projects = (
            db.query(Project)
            .filter(Project.user_id == current_user.id)
            .all()
        )
        allowed = any(
            is_path_within(file_path, p.storage_path) for p in user_projects if p.storage_path
        )
        if not allowed:
            raise HTTPException(status_code=403, detail="无权访问该文件路径")
    finally:
        db.close()

    filename = re.sub(r"^[0-9a-f]{8}_", "", os.path.basename(file_path))
    return await _inspect_response(file_path, filename)


async def _inspect_response(file_path: str, filename: str, cache_count: bool = True) -> InspectResponse:
    from app.utils import admission
    try:
        signature = admission._input_signature(file_path)
        data = await _call_r_engine_inspect(file_path, filename)

        def unwrap(val):
            if isinstance(val, list) and len(val) == 1:
                return val[0]
            return val

        raw_samples = data.get("samples", [])
        samples = [
            SampleInfo(
                name=unwrap(s.get("name", "")),
                cell_count=int(unwrap(s.get("cell_count", 0))),
            )
            for s in raw_samples
        ]

        result = InspectResponse(
            filename=unwrap(data["filename"]),
            # 滚动部署兜底: r-engine 未更新(响应无 n_cells/n_genes)时回退到旧字段, 避免 KeyError→500。
            # 过渡期注意: h5ad 旧 n_rows 恰=细胞数(正确), 但 RDS/Loom 旧 n_rows=基因数(仍贴反),
            # 待 r-engine 更新后自动修正。
            n_cells=int(unwrap(data.get("n_cells", data["n_rows"]))),
            n_genes=int(unwrap(data.get("n_genes", data["n_cols"]))),
            n_rows=int(unwrap(data["n_rows"])),
            n_cols=int(unwrap(data["n_cols"])),
            genes=data["genes"][:100],
            gene_ids=data["gene_ids"][:100],
            file_size_mb=os.path.getsize(file_path) / 1024 / 1024,
            metadata_columns=data.get("metadata_columns", []),
            samples=samples,
            ensembl_version=unwrap(data.get("ensembl_version", "unknown")),
        )
        if cache_count:
            admission.cache_input_cell_count(file_path, result.n_cells, signature)
        return result
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="解析超时，请稍后重试") from exc
    except Exception as exc:
        logger.exception("文件解析失败 %s", filename)
        raise HTTPException(status_code=422, detail="无法读取数据，请检查文件格式和表达矩阵") from exc
