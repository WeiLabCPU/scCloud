"""
scCloud v2 — 数据集目录路由

两类数据集：
  - mode=local   ：内置小样本，文件存放在挂载目录 datasets/<id>/ 下，登录后由后端流式下载；
  - mode=external：公开外链索引（GEO / GSA / 论文 / 交互浏览器），页面跳转，不在平台内分发。

鉴权分层：
  - 列表 GET /api/datasets、详情 GET /api/datasets/{id}：游客可浏览；
  - 本地文件下载 GET /api/datasets/{id}/files/{filename}：必须登录（401 由前端跳转登录页）。
"""

import json
import os
import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth.deps import get_current_user
from app.config import get_settings
from app.db.models import Project, User, get_db
from app.projects.router import ProjectCreate, ProjectResponse, create_project
from app.utils.storage_paths import cleanup_empty_user_dir

router = APIRouter(prefix="/api/datasets", tags=["数据集目录"])

# 清单文件（随代码走，容器内位于 /app/app/datasets/catalog.json）
CATALOG_PATH = Path(__file__).with_name("catalog.json")

# 本地数据集文件根目录：
#   容器内：/app/r-engine-data/datasets（由 ./r-engine/data 只读挂载）
#   开发兜底：仓库内 r-engine/data/datasets
_CONTAINER_DATA_ROOT = Path("/app/r-engine-data/datasets")
_DEV_DATA_ROOT = Path(__file__).resolve().parents[3] / "r-engine" / "data" / "datasets"
_PUBLIC_DATA_ROOT = Path(os.environ.get("PUBLIC_DATASETS_ROOT", "/data/projects/_public"))


def _data_root() -> Path:
    if _CONTAINER_DATA_ROOT.exists():
        return _CONTAINER_DATA_ROOT
    return _DEV_DATA_ROOT


def _load_catalog() -> dict:
    if not CATALOG_PATH.exists():
        raise HTTPException(status_code=500, detail="数据集清单未找到")
    with open(CATALOG_PATH, encoding="utf-8") as f:
        return json.load(f)


def _get_dataset(dataset_id: str) -> dict:
    catalog = _load_catalog()
    for ds in catalog["datasets"]:
        if ds["id"] == dataset_id:
            return ds
    raise HTTPException(status_code=404, detail="数据集不存在")


def _resolve_local_file(dataset_id: str, filename: str) -> Path | None:
    """查找内置数据集文件：优先 datasets/<id>/，再兼容 _public 已整理 RDS。"""
    safe_name = os.path.basename(filename)
    if safe_name != filename:
        return None
    candidates = [
        (_data_root(), _data_root() / dataset_id / safe_name),
        (_PUBLIC_DATA_ROOT, _PUBLIC_DATA_ROOT / safe_name),
    ]
    for root, candidate in candidates:
        try:
            real_root = root.resolve()
            resolved = candidate.resolve()
        except OSError:
            continue
        if (
            resolved.is_relative_to(real_root)
            and resolved.is_file()
            and resolved.stat().st_size > 0
        ):
            return resolved
    return None


def _dataset_rds(dataset_id: str, ds: dict) -> tuple[dict, Path]:
    rds_files = [f for f in ds.get("files", []) if f.get("kind") == "rds"]
    if not rds_files:
        raise HTTPException(status_code=400, detail="该数据集没有可分析的 RDS 文件")
    for entry in rds_files:
        path = _resolve_local_file(dataset_id, entry["name"])
        if path is not None:
            return entry, path
    raise HTTPException(status_code=404, detail="数据集文件不存在")


def _dataset_species(ds: dict) -> str:
    """把目录中的 organism 映射为项目接口支持的 human/mouse。"""
    organism = str(ds.get("organism") or "").strip().lower()
    if organism.startswith(("h.", "human")) or "homo sapiens" in organism:
        return "human"
    if organism.startswith(("m.", "mouse")) or "mus musculus" in organism:
        return "mouse"
    return "human"


def _local_dataset_available(dataset_id: str, ds: dict) -> bool:
    """内置数据集只有 RDS 实际存在时才对外展示，避免列表可点但导入 404。"""
    if ds.get("mode") != "local":
        return True
    try:
        _dataset_rds(dataset_id, ds)
        return True
    except HTTPException:
        return False


def _r_engine_visible_path(dataset_id: str, source: Path) -> str:
    """把后端文件路径转换成 R 引擎容器可访问的路径。"""
    data_root = _data_root().resolve()
    try:
        rel = source.relative_to(data_root)
    except ValueError:
        return str(source)
    return str(Path("/app/data/datasets") / rel)


def _clone_or_copy(source: Path, target: Path) -> None:
    """同文件系统优先 reflink，失败时回退普通复制。"""
    import fcntl

    FICLONE = 0x40049409
    with open(source, "rb") as src, open(target, "wb") as dst:
        try:
            fcntl.ioctl(dst.fileno(), FICLONE, src.fileno())
            return
        except OSError:
            dst.seek(0)
            dst.truncate()
            shutil.copyfileobj(src, dst, length=8 * 1024 * 1024)


class DatasetCreateProjectRequest(BaseModel):
    name: str | None = Field(default=None, max_length=255)


class DatasetImportToProjectRequest(BaseModel):
    project_id: int


def _copy_dataset_to_project(
    storage_path: str,
    dataset_id: str,
    ds: dict,
    file_entry: dict,
    source: Path,
) -> dict:
    dest_dir = Path(storage_path) / "_uploaded"
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest_dir, 0o777)
    except OSError:
        pass

    filename = f"{uuid.uuid4().hex[:8]}_{file_entry['name']}"
    target = dest_dir / filename
    try:
        _clone_or_copy(source, target)
        os.chmod(target, 0o666)
    except OSError as exc:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"写入项目数据失败: {exc}") from exc

    cells = ds.get("cells_num")
    genes = ds.get("genes_num")
    return {
        "dataset_id": dataset_id,
        "name": file_entry["name"],
        "path": str(target),
        "n_cells": cells,
        "n_genes": genes,
        "n_rows": cells,
        "n_cols": genes,
        "file_size_mb": round(target.stat().st_size / (1024 * 1024), 2),
        "metadata_columns": ["Sample"],
        "samples": [],
    }


def _public_summary(ds: dict) -> dict:
    """列表用精简视图：不暴露服务器路径，只保留前端展示字段。"""
    return {
        "id": ds["id"],
        "mode": ds["mode"],
        "name": ds["name"],
        "en": ds["en"],
        "cells": ds.get("cells"),
        "cells_num": ds.get("cells_num"),
        "quality": ds.get("quality", False),
        "tissue": ds.get("tissue"),
        "disease": ds.get("disease"),
        "disease_group": ds.get("disease_group"),
        "cell": ds.get("cell"),
        "organism": ds.get("organism"),
        "year": ds.get("year"),
        "journal": ds.get("journal"),
        "platform": ds.get("platform"),
        "samples": ds.get("samples"),
        "n_files": len(ds.get("files", [])),
        "n_links": len(ds.get("links", [])),
    }


@router.get("")
async def list_datasets():
    """数据集目录（公开浏览）。"""
    catalog = _load_catalog()
    available = [
        ds for ds in catalog["datasets"]
        if _local_dataset_available(ds["id"], ds)
    ]
    return {
        "total": len(available),
        "datasets": [_public_summary(ds) for ds in available],
    }


@router.get("/scenic/references")
async def scenic_references():
    """只开放 R 引擎实际可读的 v9 gene-ranking 数据库（含 old/ 目录）。"""
    db_root = Path(os.environ.get("SCENIC_DB_ROOT", str(_data_root().parent / "cistarget")))
    db_dirs = (db_root, db_root / "old")
    references = [
        ref for ref in ("hg38", "hg19", "mm10", "mm9")
        if any(
            p.is_file()
            and p.stat().st_size > 0
            and p.name.endswith((".mc9nr.feather", "genes_vs_motifs.rankings.feather"))
            for db_dir in db_dirs
            for p in db_dir.glob(f"{ref}*mc9nr*.feather")
        )
    ]
    return {"references": references}


@router.get("/{dataset_id}")
async def get_dataset(dataset_id: str):
    """数据集详情（公开浏览）。"""
    ds = _get_dataset(dataset_id)
    if not _local_dataset_available(dataset_id, ds):
        raise HTTPException(status_code=404, detail="数据集文件尚未部署")
    return ds


@router.get("/{dataset_id}/files/{filename}")
async def download_local_file(
    dataset_id: str,
    filename: str,
    current_user: User = Depends(get_current_user),
):
    """
    下载内置本地数据集文件（强制登录）。
    仅允许下载清单 files 中登记的文件名，禁止路径穿越。
    """
    ds = _get_dataset(dataset_id)

    # 游客临时账号不可下载内置样本，需注册/正式登录后获取
    if getattr(current_user, "is_guest", False):
        raise HTTPException(status_code=403, detail="请先注册或登录后下载数据集")

    if ds["mode"] != "local":
        raise HTTPException(status_code=400, detail="该数据集为外链索引，请通过详情页链接访问")

    allowed = {f["name"] for f in ds.get("files", [])}
    # 只取文件名，剥掉任何目录成分，防止 ../ 穿越
    safe_name = os.path.basename(filename)
    if safe_name != filename:
        raise HTTPException(status_code=404, detail="文件不存在")
    if safe_name not in allowed:
        raise HTTPException(status_code=404, detail="文件不存在或未开放下载")

    file_path = _resolve_local_file(dataset_id, safe_name)
    if file_path is None:
        raise HTTPException(status_code=404, detail="文件不存在")

    media_type = "text/markdown" if safe_name.lower().endswith(".md") else "application/octet-stream"
    return FileResponse(
        file_path,
        media_type=media_type,
        filename=safe_name,
    )


@router.post("/{dataset_id}/create-project")
async def create_project_from_dataset(
    dataset_id: str,
    req: DatasetCreateProjectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """使用内置数据集一键创建项目，并把 RDS 放入项目输入目录。"""
    ds = _get_dataset(dataset_id)
    if ds.get("mode") != "local":
        raise HTTPException(status_code=400, detail="该数据集不是内置可分析数据")
    if getattr(current_user, "is_guest", False):
        raise HTTPException(status_code=403, detail="请先注册或登录后使用内置数据")

    file_entry, source = _dataset_rds(dataset_id, ds)

    base_name = (req.name or ds["name"]).strip()[:220] or ds["id"]
    project_name = base_name
    for i in range(2, 1000):
        exists = (
            db.query(Project.id)
            .filter(Project.user_id == current_user.id, Project.name == project_name)
            .first()
        )
        if not exists:
            break
        project_name = f"{base_name} ({i})"
    else:
        raise HTTPException(status_code=409, detail="无法生成唯一项目名称")

    project = await create_project(
        ProjectCreate(
            name=project_name,
            description=f"由内置数据集 {ds['name']} 创建",
            species=_dataset_species(ds),
        ),
        current_user=current_user,
        db=db,
    )
    if not project.storage_path:
        raise HTTPException(status_code=500, detail="项目存储目录创建失败")

    try:
        uploaded_file = await run_in_threadpool(
            _copy_dataset_to_project,
            project.storage_path,
            dataset_id,
            ds,
            file_entry,
            source,
        )
    except Exception:
        # 复制失败时回滚刚创建的项目，避免占用项目额度或留下空项目。
        if project.storage_path:
            shutil.rmtree(project.storage_path, ignore_errors=True)
            cleanup_empty_user_dir(project.storage_path, get_settings().projects_root)
        db.delete(project)
        # 用 SQL 原子递减，避免并发的成功创建被当前请求持有的旧计数覆盖。
        db.execute(
            update(User)
            .where(
                User.id == current_user.id,
                func.coalesce(User.projects_created, 0) > 0,
            )
            .values(projects_created=func.coalesce(User.projects_created, 0) - 1)
        )
        db.commit()
        db.refresh(current_user)
        raise
    return {
        "status": "ready",
        "project": ProjectResponse.model_validate(project).model_dump(mode="json"),
        "uploaded_file": uploaded_file,
    }


@router.post("/{dataset_id}/import-to-project")
async def import_dataset_to_project(
    dataset_id: str,
    req: DatasetImportToProjectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """把内置数据集追加到已有项目的输入目录，供全流程分析表格直接使用。"""
    ds = _get_dataset(dataset_id)
    if ds.get("mode") != "local":
        raise HTTPException(status_code=400, detail="该数据集不是内置可分析数据")
    if getattr(current_user, "is_guest", False):
        raise HTTPException(status_code=403, detail="请先注册或登录后使用内置数据")

    project = (
        db.query(Project)
        .filter(Project.id == req.project_id, Project.user_id == current_user.id)
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在或无权访问")
    if project.has_analyzed:
        raise HTTPException(
            status_code=403,
            detail="该项目已完成分析，不能再追加内置数据集。如需重新分析请新建项目。",
        )
    if not project.storage_path:
        raise HTTPException(status_code=500, detail="项目存储目录不存在")

    file_entry, source = _dataset_rds(dataset_id, ds)
    uploaded_file = await run_in_threadpool(
        _copy_dataset_to_project,
        project.storage_path,
        dataset_id,
        ds,
        file_entry,
        source,
    )
    return {
        "status": "ready",
        "project_id": project.id,
        "uploaded_file": uploaded_file,
    }
