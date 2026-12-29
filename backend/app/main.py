import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.db.models import Base, engine
from app.utils.progress_syncer import ProgressSyncer
from app.utils.data_cleanup import DataCleanup

# 全局清理服务实例（供 admin API 调用）
data_cleanup = DataCleanup()
logger = logging.getLogger(__name__)


def _build_alembic_config(connection=None):
    """构造指向仓库/容器内 alembic.ini 的配置，且不覆盖宿主日志器。"""
    from alembic.config import Config

    alembic_ini = Path(__file__).resolve().parents[1] / "alembic.ini"
    alembic_cfg = Config(str(alembic_ini))
    alembic_cfg.set_main_option("script_location", str(alembic_ini.parent / "alembic"))
    alembic_cfg.attributes["configure_logger"] = False
    if connection is not None:
        alembic_cfg.attributes["connection"] = connection
    return alembic_cfg


def _init_database_schema(target_engine=None) -> str:
    """单次初始化或升级数据库表结构；任何迁移失败直接抛错中止启动。

    - 全新空库（尚无任何已知业务表与 alembic_version）：先建全量表再 stamp 到 head。
    - 存量库（已有业务表或 alembic_version）：先严格执行 Alembic upgrade head，再补建新增模型表。
    """
    from alembic import command
    from sqlalchemy import inspect

    db_engine = target_engine or engine
    existing_tables = set(inspect(db_engine).get_table_names())
    known_tables = set(Base.metadata.tables.keys()) | {"alembic_version"}

    if not (existing_tables & known_tables):
        Base.metadata.create_all(bind=db_engine)
        try:
            with db_engine.begin() as conn:
                alembic_cfg = _build_alembic_config(connection=conn)
                command.stamp(alembic_cfg, "head")
        except Exception:
            logger.exception("[alembic] fresh database stamp failed; aborting startup")
            raise
        logger.info("[alembic] fresh database initialized and stamped to head")
        return "stamped"

    try:
        with db_engine.begin() as conn:
            alembic_cfg = _build_alembic_config(connection=conn)
            command.upgrade(alembic_cfg, "head")
    except Exception:
        logger.exception("[alembic] migration failed; aborting startup")
        raise

    Base.metadata.create_all(bind=db_engine)
    logger.info("[alembic] migrations upgraded to head")
    return "upgraded"


def _cleanup_stale_tasks():
    """启动时将卡在 pending/running 的任务标记为 failed（后端重启会丢失后台任务）。"""
    from app.db.models import SessionLocal, Task
    db = SessionLocal()
    try:
        count = (
            db.query(Task)
            .filter(Task.status.in_(["pending", "running"]))
            .update({"status": "failed", "error_msg": "后端重启，任务被自动清理"})
        )
        if count:
            db.commit()
            logger.info(f"[startup] 清理了 {count} 个卡住的任务")
    except Exception as e:
        logger.warning(f"[startup] 清理卡住任务失败: {e}")
        db.rollback()
    finally:
        db.close()


def _bootstrap_admin_if_empty():
    """users 表为空时创建管理员（一键部署开箱账号）。"""
    from app.auth.service import hash_password
    from app.db.models import SessionLocal, User

    settings = get_settings()
    username = (settings.bootstrap_admin_user or "").strip()
    password = settings.bootstrap_admin_password or ""
    if not username or not password:
        return

    db = SessionLocal()
    try:
        if db.query(User).count() > 0:
            return
        user = User(
            username=username,
            email=None,
            password_hash=hash_password(password),
            role="admin",
            is_guest=False,
            is_active=True,
            max_projects=100,
            total_quota=1000,
        )
        db.add(user)
        db.commit()
        logger.info("[startup] bootstrap admin created: %s", username)
    except Exception as e:
        logger.warning("[startup] bootstrap admin failed: %s", e)
        db.rollback()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期 — 启动时执行迁移、创建数据库表并启动后台服务。"""
    _init_database_schema()
    _bootstrap_admin_if_empty()
    _cleanup_stale_tasks()
    try:
        tmp_res = data_cleanup.cleanup_stale_tmp()
        if tmp_res["removed"] > 0:
            logger.info(
                "[startup] 清理过期临时文件 %d 个，释放 %.1f MB",
                tmp_res["removed"],
                tmp_res["freed_mb"],
            )
    except Exception as e:
        logger.warning("[startup] 清理临时文件失败: %s", e)
    # 重任务改走 Redis 队列 + worker(#42 Phase2)，无需再初始化引擎池。
    # 启动 Redis → DB 进度同步器 (后台协程)
    syncer = ProgressSyncer()
    syncer_task = asyncio.create_task(syncer.run())
    # 启动数据清理服务 (后台协程)
    cleanup_task = asyncio.create_task(data_cleanup.run())
    # 启动内存预约回收器 (#42 admission): 回收后端崩溃泄漏的预约
    reaper_task = asyncio.create_task(_reservation_reaper())
    yield
    syncer_task.cancel()
    cleanup_task.cancel()
    reaper_task.cancel()


async def _reservation_reaper():
    """每 60s 回收存活键已过期的内存预约(防后端崩溃后预算永久漏占)。"""
    import redis.asyncio as aioredis
    from app.utils import admission
    s = get_settings()
    while True:
        try:
            await asyncio.sleep(60)
            r = aioredis.from_url(s.redis_url, socket_timeout=None)
            try:
                n = await admission.reap_stale(r)
                if n:
                    logger.info(f"[admission] reaper 回收 {n} 个泄漏预约")
            finally:
                await r.aclose()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"[admission] reaper 异常: {e}")


# ===== 创建应用 =====

settings = get_settings()

app = FastAPI(
    title="scCloud v2 API",
    description="单细胞 RNA-seq 分析平台 API",
    version="2.0.0",
    lifespan=lifespan,
)

# ===== CORS 配置 =====

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",  # Next.js 开发服务器
        "http://frontend:3000",  # Docker 内部
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ===== 全局异常捕获：把未处理异常转成 JSON，避免前端收到 HTML "Internal Server Error" =====

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {str(exc)[:500]}"},
    )

# ===== 挂载路由 =====

from app.auth.router import router as auth_router  # noqa: E402
from app.projects.router import router as projects_router  # noqa: E402
from app.tasks.router import router as tasks_router  # noqa: E402
from app.convert.router import router as convert_router  # noqa: E402
from app.upload.router import router as upload_router  # noqa: E402
from app.ws.router import router as ws_router  # noqa: E402
from app.pipeline.router import router as pipeline_router  # noqa: E402
from app.admin.router import router as admin_router
from app.datasets.router import router as datasets_router

app.include_router(auth_router)
app.include_router(projects_router)
app.include_router(tasks_router)
app.include_router(pipeline_router)
app.include_router(admin_router)
app.include_router(convert_router)
app.include_router(upload_router)
app.include_router(ws_router)
app.include_router(datasets_router)


# ===== 健康检查 =====

@app.get("/api/health", tags=["系统"])
async def health_check():
    """健康检查端点 — Docker/Nginx 用于探活。"""
    import redis as redis_lib

    health = {"status": "ok", "version": "2.0.0"}

    # 检查数据库
    try:
        from sqlalchemy import text
        from app.db.models import SessionLocal
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        db.close()
        health["db"] = "connected"
    except Exception as e:
        health["db"] = f"error: {e}"
        health["status"] = "degraded"

    # 检查 Redis
    try:
        r = redis_lib.from_url(settings.redis_url)
        r.ping()
        health["redis"] = "connected"
    except Exception as e:
        health["redis"] = f"error: {e}"
        health["status"] = "degraded"

    return health
