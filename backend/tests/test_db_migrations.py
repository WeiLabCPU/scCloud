"""数据库迁移单次强失败与日志保留行为测试。"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from app.main import _build_alembic_config, _init_database_schema


def _latest_alembic_head() -> str:
    cfg = _build_alembic_config()
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    return heads[0]


def test_fresh_empty_db_initializes_tables_and_stamps_head(tmp_path):
    """全新空库应一次建全量表并持久化 stamp 到 Alembic head（跨新连接可见）。"""
    db_file = tmp_path / "fresh.db"
    eng = create_engine(f"sqlite:///{db_file}")
    try:
        mode = _init_database_schema(target_engine=eng)
        assert mode == "stamped"
    finally:
        eng.dispose()

    # 用全新 engine 重新打开，确认事务已提交而非回滚
    verify_eng = create_engine(f"sqlite:///{db_file}")
    try:
        tables = set(inspect(verify_eng).get_table_names())
        assert {"users", "projects", "pipelines", "tasks", "alembic_version"} <= tables
        with verify_eng.connect() as conn:
            ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert ver == _latest_alembic_head()
    finally:
        verify_eng.dispose()


def test_existing_db_upgrades_idempotently_and_preserves_rows(tmp_path):
    """存量已初始化库再次启动时走 upgrade 路径，保留既有数据且不破坏表结构。"""
    db_file = tmp_path / "existing.db"
    eng = create_engine(f"sqlite:///{db_file}")
    try:
        assert _init_database_schema(target_engine=eng) == "stamped"
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (username, password_hash, role, is_guest, is_active, "
                    "max_projects, projects_created, total_quota, used_quota) "
                    "VALUES ('alice', 'hash', 'admin', 0, 1, 100, 0, 1000, 0)"
                )
            )
        assert _init_database_schema(target_engine=eng) == "upgraded"
        with eng.connect() as conn:
            cnt = conn.execute(text("SELECT COUNT(*) FROM users WHERE username='alice'")).scalar_one()
        assert cnt == 1
    finally:
        eng.dispose()


def test_existing_db_migration_failure_raises_instead_of_swallowing(tmp_path, monkeypatch):
    """存量库迁移失败时必须直接抛错中止启动，绝不静默吞错放行。"""
    db_file = tmp_path / "broken.db"
    eng = create_engine(f"sqlite:///{db_file}")
    try:
        assert _init_database_schema(target_engine=eng) == "stamped"

        def boom(*_args, **_kwargs):
            raise RuntimeError("simulated DDL failure")

        monkeypatch.setattr(command, "upgrade", boom)
        with pytest.raises(RuntimeError, match="simulated DDL failure"):
            _init_database_schema(target_engine=eng)
    finally:
        eng.dispose()


def test_alembic_init_preserves_existing_app_and_uvicorn_loggers(tmp_path):
    """程序内调用 Alembic 不得关闭 uvicorn/app 日志器或将 root level 重置为 WARN。"""
    db_file = tmp_path / "logging.db"
    eng = create_engine(f"sqlite:///{db_file}")

    root_logger = logging.getLogger()
    orig_root_level = root_logger.level
    app_logger = logging.getLogger("app.test_preserve_info")
    uvicorn_logger = logging.getLogger("uvicorn.error")
    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _ListHandler()
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    app_logger.disabled = False
    uvicorn_logger.disabled = False
    root_logger.setLevel(logging.INFO)

    try:
        _init_database_schema(target_engine=eng)
        _init_database_schema(target_engine=eng)

        assert app_logger.disabled is False
        assert uvicorn_logger.disabled is False
        assert root_logger.level == logging.INFO

        app_logger.info("post-migration-info-visible")
        assert "post-migration-info-visible" in records
    finally:
        app_logger.removeHandler(handler)
        root_logger.setLevel(orig_root_level)
        eng.dispose()


def test_dockerfile_and_alembic_env_single_fail_fast_contract():
    """静态回归守卫：Dockerfile 不得重复跑 alembic || true，env.py 须保留已有日志器。"""
    backend_root = Path(__file__).resolve().parents[1]
    dockerfile = (backend_root / "Dockerfile").read_text(encoding="utf-8")
    env_py = (backend_root / "alembic" / "env.py").read_text(encoding="utf-8")

    assert "alembic upgrade head || true" not in dockerfile
    assert "disable_existing_loggers=False" in env_py
    assert 'config.attributes.get("configure_logger", True)' in env_py
