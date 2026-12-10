"""目录公开访问、下载鉴权及路径边界回归测试。"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth.deps import get_current_user
from app.config import get_settings
from app.datasets import router as datasets
from app.db import models
from app.db.models import get_db


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(datasets, "_data_root", lambda: tmp_path / "datasets")
    monkeypatch.setattr(datasets, "_PUBLIC_DATA_ROOT", tmp_path / "public")
    app = FastAPI()
    app.include_router(datasets.router)
    with TestClient(app) as client:
        yield client


def login(client, *, guest=False):
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(is_guest=guest)


@pytest.fixture
def dataset_api(tmp_path, monkeypatch, sqlite_session):
    data_root = tmp_path / "datasets"
    public_root = tmp_path / "public"
    data_root.mkdir()
    public_root.mkdir()
    monkeypatch.setattr(datasets, "_data_root", lambda: data_root)
    monkeypatch.setattr(datasets, "_PUBLIC_DATA_ROOT", public_root)
    monkeypatch.setenv("PROJECTS_ROOT", str(tmp_path / "projects"))
    get_settings.cache_clear()

    db = sqlite_session()
    app = FastAPI()
    app.include_router(datasets.router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            db=db,
            data_root=data_root,
            tmp_path=tmp_path,
        )
    db.close()
    get_settings.cache_clear()


def create_user(db, user_id: int, username: str) -> models.User:
    user = models.User(
        id=user_id,
        username=username,
        email=f"{username}@example.com",
        password_hash="not-a-real-hash",
        role="super",
        is_guest=False,
        is_active=True,
        max_projects=10,
        projects_created=0,
        total_quota=100,
        used_quota=0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def login_user(api, user: models.User) -> None:
    api.app.dependency_overrides[get_current_user] = lambda: user


def write_dataset_file(api, dataset_id: str, content: bytes = b"RDS") -> None:
    dataset = datasets._get_dataset(dataset_id)
    entry = next(item for item in dataset["files"] if item["kind"] == "rds")
    target = api.data_root / dataset_id / entry["name"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def test_catalog_public_and_unknown_dataset(client, tmp_path):
    dataset_dir = tmp_path / "datasets"
    pbmc = dataset_dir / "pbmc3k" / "pbmc3k.rds"
    pbmc.parent.mkdir(parents=True, exist_ok=True)
    pbmc.write_bytes(b"RDS")
    response = client.get("/api/datasets")
    assert response.status_code == 200
    assert response.json()["total"] == len(response.json()["datasets"])
    assert client.get("/api/datasets/pbmc3k").status_code == 200
    assert client.get("/api/datasets/bcell").status_code == 404
    assert client.get("/api/datasets/unknown").status_code == 404


def test_catalog_hides_local_datasets_without_rds(client, tmp_path):
    dataset_dir = tmp_path / "datasets"
    pbmc = dataset_dir / "pbmc3k" / "pbmc3k.rds"
    pbmc.parent.mkdir(parents=True, exist_ok=True)
    pbmc.write_bytes(b"RDS")
    # 空文件不能被当作可分析数据集
    empty = dataset_dir / "bcell" / "pan-cancer-b.rds"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_bytes(b"")

    listed = {item["id"] for item in client.get("/api/datasets").json()["datasets"]}
    assert "pbmc3k" in listed
    assert "bcell" not in listed
    assert client.get("/api/datasets/bcell").status_code == 404


def test_download_requires_registered_user(client, tmp_path):
    url = "/api/datasets/pbmc3k/files/README.md"
    assert client.get(url).status_code == 401
    login(client, guest=True)
    assert client.get(url).status_code == 403
    login(client)
    assert client.get(url).status_code == 404
    directory = tmp_path / "datasets" / "pbmc3k"
    directory.mkdir(parents=True)
    (directory / "README.md").write_text("PBMC sample")
    response = client.get(url)
    assert response.status_code == 200
    assert response.text == "PBMC sample"
    assert "README.md" in response.headers["content-disposition"]
    assert client.get("/api/datasets/pbmc3k/files/private.txt").status_code == 404
    assert client.get("/api/datasets/bcell/files/README.md").status_code == 404


def test_download_blocks_sibling_prefix_symlink(client, tmp_path):
    login(client)
    sibling = tmp_path / "datasets2"
    sibling.mkdir()
    secret = sibling / "secret.md"
    secret.write_text("private")
    directory = tmp_path / "datasets" / "pbmc3k"
    directory.mkdir(parents=True)
    (directory / "README.md").symlink_to(secret)
    assert client.get("/api/datasets/pbmc3k/files/README.md").status_code == 404


def test_scenic_references_ignore_partial_and_wrong_database(client, tmp_path):
    url = "/api/datasets/scenic/references"
    assert client.get(url).json() == {"references": []}
    directory = tmp_path / "cistarget"
    directory.mkdir()
    for filename in (
        "hg38__test.mc9nr.genes_vs_motifs.rankings.feather",
        "mm10__test.mc9nr.genes_vs_motifs.rankings.feather.part",
        "hg19__test.mc_v10_clust.genes_vs_motifs.rankings.feather",
        # motif 排名与 scores 文件不能被当作基因排名数据库加载
        "mm9__test.mc9nr.motifs_vs_genes.rankings.feather",
        "hg19__test.mc9nr.genes_vs_motifs.scores.feather",
    ):
        (directory / filename).write_bytes(b"test")
    # 旧版数据库使用 *.mc9nr.feather 命名，也必须能识别
    (directory / "mm9__legacy.mc9nr.feather").write_bytes(b"test")
    assert client.get(url).json() == {"references": ["hg38", "mm9"]}


def test_bundled_catalog_entries_are_analyzable():
    for ds in datasets._load_catalog()["datasets"]:
        if ds["mode"] == "local":
            assert ds.get("files"), f"{ds['id']} 未登记文件"
            assert any(item.get("kind") == "rds" for item in ds["files"]), ds["id"]


def test_catalog_lists_exactly_resolvable_local_assets():
    """列表中的 local 数据集必须与真实目录中可解析的 RDS 集合完全一致。"""
    catalog = datasets._load_catalog()["datasets"]
    expected = set()
    for ds in catalog:
        if ds["mode"] != "local":
            continue
        try:
            datasets._dataset_rds(ds["id"], ds)
        except HTTPException:
            continue
        expected.add(ds["id"])

    app = FastAPI()
    app.include_router(datasets.router)
    with TestClient(app) as real_client:
        payload = real_client.get("/api/datasets").json()
    listed = {item["id"] for item in payload["datasets"] if item["mode"] == "local"}
    assert listed == expected


def test_bundled_catalog_local_rds_assets_are_real():
    """目录中可展示的内置数据集必须指向真实、非空的 RDS，缺失的不得对外展示。"""
    missing = []
    for ds in datasets._load_catalog()["datasets"]:
        if ds["mode"] != "local":
            continue
        try:
            entry, path = datasets._dataset_rds(ds["id"], ds)
        except HTTPException:
            missing.append(ds["id"])
            continue
        assert entry["kind"] == "rds"
        assert path.is_file(), f"{ds['id']} 的 RDS 文件不存在: {path}"
        assert path.stat().st_size > 0, f"{ds['id']} 的 RDS 文件为空: {path}"

    # 仓库内随代码提供的样例必须真实可用，避免 CI 在空目录上误判通过
    assert "pbmc3k" not in missing
    assert "demo-test-subset" not in missing


def test_create_project_from_dataset_requires_login_or_non_guest(dataset_api):
    response = dataset_api.client.post("/api/datasets/bcell/create-project", json={})
    assert response.status_code == 401

    dataset_api.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(is_guest=True)
    response = dataset_api.client.post("/api/datasets/bcell/create-project", json={})
    assert response.status_code == 403
    response = dataset_api.client.post(
        "/api/datasets/bcell/import-to-project",
        json={"project_id": 1},
    )
    assert response.status_code == 403


def test_create_project_from_dataset_copies_rds(dataset_api):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")

    response = dataset_api.client.post("/api/datasets/bcell/create-project", json={})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["uploaded_file"]["dataset_id"] == "bcell"

    project = dataset_api.db.query(models.Project).filter_by(id=payload["project"]["id"]).one()
    uploaded = dataset_api.tmp_path / "projects" / "users" / "alice_u1" / project.name / "_uploaded"
    assert payload["uploaded_file"]["path"].startswith(str(uploaded))
    assert Path(payload["uploaded_file"]["path"]).read_bytes() == b"dataset-rds"
    assert user.projects_created == 1


@pytest.mark.parametrize(
    ("dataset_id", "expected_species"),
    [
        ("bcell", "human"),
        ("cortex-zeisel", "mouse"),
        ("pancreas-baron", "human"),
    ],
)
def test_create_project_uses_dataset_species(dataset_api, dataset_id, expected_species):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, dataset_id, b"dataset-rds")

    response = dataset_api.client.post(
        f"/api/datasets/{dataset_id}/create-project",
        json={"name": f"species-{dataset_id}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["project"]["species"] == expected_species


def test_create_project_offloads_copy_to_threadpool(dataset_api, monkeypatch):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")
    calls = []

    async def fake_run_in_threadpool(func, *args, **kwargs):
        calls.append(func)
        return func(*args, **kwargs)

    monkeypatch.setattr(datasets, "run_in_threadpool", fake_run_in_threadpool)
    response = dataset_api.client.post(
        "/api/datasets/bcell/create-project",
        json={"name": "threadpool"},
    )
    assert response.status_code == 200, response.text
    assert calls == [datasets._copy_dataset_to_project]


def test_create_project_rolls_back_when_copy_fails(dataset_api, monkeypatch):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")
    project_dir = dataset_api.tmp_path / "projects" / "users" / "alice_u1" / "rollback"

    def fail_copy(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(datasets, "_copy_dataset_to_project", fail_copy)
    with pytest.raises(OSError, match="disk full"):
        dataset_api.client.post(
            "/api/datasets/bcell/create-project",
            json={"name": "rollback"},
        )

    dataset_api.db.expire_all()
    assert dataset_api.db.query(models.Project).count() == 0
    dataset_api.db.refresh(user)
    assert user.projects_created == 0
    assert not project_dir.exists()


def test_create_project_rollback_preserves_concurrent_quota(dataset_api, monkeypatch):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")

    def fail_after_concurrent_create(*args, **kwargs):
        other = models.SessionLocal()
        try:
            other.query(models.User).filter_by(id=user.id).update(
                {models.User.projects_created: 2}
            )
            other.commit()
        finally:
            other.close()
        raise OSError("disk full")

    monkeypatch.setattr(datasets, "_copy_dataset_to_project", fail_after_concurrent_create)
    with pytest.raises(OSError, match="disk full"):
        dataset_api.client.post(
            "/api/datasets/bcell/create-project",
            json={"name": "concurrent"},
        )

    dataset_api.db.expire_all()
    refreshed = dataset_api.db.query(models.User).filter_by(id=user.id).one()
    assert refreshed.projects_created == 1
    assert dataset_api.db.query(models.Project).count() == 0


def test_import_dataset_removes_partial_file_on_copy_error(dataset_api, monkeypatch):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")
    project = dataset_api.client.post(
        "/api/datasets/bcell/create-project",
        json={"name": "partial-import"},
    ).json()["project"]
    uploaded_dir = Path(project["storage_path"]) / "_uploaded"
    before = {path.name for path in uploaded_dir.iterdir()}

    def fail_copy(source, target):
        target.write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(datasets, "_clone_or_copy", fail_copy)
    response = dataset_api.client.post(
        "/api/datasets/bcell/import-to-project",
        json={"project_id": project["id"]},
    )
    assert response.status_code == 500
    assert {path.name for path in uploaded_dir.iterdir()} == before


def test_import_dataset_to_project_copies_and_checks_ownership(dataset_api):
    alice = create_user(dataset_api.db, 1, "alice")
    bob = create_user(dataset_api.db, 2, "bob")
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")

    login_user(dataset_api, alice)
    alice_project = dataset_api.client.post("/api/datasets/bcell/create-project", json={}).json()["project"]
    imported = dataset_api.client.post(
        "/api/datasets/bcell/import-to-project",
        json={"project_id": alice_project["id"]},
    )
    assert imported.status_code == 200, imported.text
    imported_payload = imported.json()
    assert imported_payload["status"] == "ready"
    assert imported_payload["project_id"] == alice_project["id"]
    assert Path(imported_payload["uploaded_file"]["path"]).read_bytes() == b"dataset-rds"

    login_user(dataset_api, bob)
    bob_project = dataset_api.client.post("/api/datasets/bcell/create-project", json={}).json()["project"]
    login_user(dataset_api, alice)
    forbidden = dataset_api.client.post(
        "/api/datasets/bcell/import-to-project",
        json={"project_id": bob_project["id"]},
    )
    assert forbidden.status_code == 404

    bob_row = dataset_api.db.query(models.Project).filter_by(id=bob_project["id"]).one()
    bob_row.has_analyzed = True
    dataset_api.db.commit()
    login_user(dataset_api, bob)
    analyzed = dataset_api.client.post(
        "/api/datasets/bcell/import-to-project",
        json={"project_id": bob_project["id"]},
    )
    assert analyzed.status_code == 403


def test_import_dataset_rejects_missing_source(dataset_api):
    user = create_user(dataset_api.db, 1, "alice")
    login_user(dataset_api, user)
    write_dataset_file(dataset_api, "bcell", b"dataset-rds")
    project = dataset_api.client.post("/api/datasets/bcell/create-project", json={}).json()["project"]

    dataset = datasets._get_dataset("bcell")
    entry = next(item for item in dataset["files"] if item["kind"] == "rds")
    (dataset_api.data_root / "bcell" / entry["name"]).unlink()
    response = dataset_api.client.post(
        "/api/datasets/bcell/import-to-project",
        json={"project_id": project["id"]},
    )
    assert response.status_code == 404


def test_public_dataset_fallback_and_symlink_escape(client, tmp_path, monkeypatch):
    public_root = tmp_path / "public"
    public_root.mkdir()
    dataset_file = public_root / "pan-cancer-b.rds"
    dataset_file.write_bytes(b"RDS")
    assert datasets._resolve_local_file("bcell", "pan-cancer-b.rds") == dataset_file.resolve()

    sibling = tmp_path / "public2"
    sibling.mkdir()
    secret = sibling / "secret.rds"
    secret.write_bytes(b"secret")
    (public_root / "escape.rds").symlink_to(secret)
    assert datasets._resolve_local_file("bcell", "escape.rds") is None
