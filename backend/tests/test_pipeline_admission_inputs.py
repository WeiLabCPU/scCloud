"""更换输入后，预检和实际入队不能复用旧文件或旧分析的规模。"""
import json
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.db.models import Pipeline, Project, Task, User
from app.pipeline.router import create_pipeline
from app.tasks.router import TaskSubmit, submit_task
from app.upload.router import inspect_file_by_path
from app.utils import admission, r_bridge


def inputs(tmp_path):
    project = tmp_path / 'project'
    uploaded = project / '_uploaded'
    uploaded.mkdir(parents=True)
    large, small = uploaded / 'old.rds', uploaded / 'new.rds'
    for path, size in ((large, 500_000_000), (small, 1_000_000)):
        with path.open('wb') as f:
            f.truncate(size)
    (uploaded / '.scc_cell_count.json').write_text(json.dumps({'n_obs': 500000}))
    (project / 'qc_result.json').write_text(json.dumps({'stats': {'total_cells_after': [500000]}}))
    admission.cache_input_cell_count(str(large), 500000)
    admission.cache_input_cell_count(str(small), 3000)
    return project, large, small


def test_selected_file_replaces_old_results_and_project_cache(tmp_path):
    project, large, small = inputs(tmp_path)
    assert admission.estimate_weight_gb('normalize', str(project), input_paths=[str(large)]) > 96
    assert admission.estimate_weight_gb('normalize', str(project), n_cells=3000,
                                        input_paths=[str(small)]) < 96
    assert admission.estimate_weight_gb('normalize', str(project), n_cells=500000,
                                        input_paths=[str(small)]) < 96
    assert admission.estimate_weight_gb('normalize', str(project), n_cells=3000,
                                        input_paths=[str(large)]) > 96
    assert admission._n_cells_from_input(str(project), [str(small)]) == 3000
    # Existing-task estimates still use their completed QC result.
    assert admission.estimate_weight_gb('normalize', str(project)) > 96
    assert large.exists()


def test_file_size_fallback_counts_only_selected_files_and_sums_all_inputs(tmp_path):
    project, large, small = inputs(tmp_path)
    (small.parent / (small.name + '.scc_cell_count.json')).unlink()
    assert admission._input_mb(str(project), [str(small)]) == 1
    assert admission._input_mb(str(project), [str(large), str(small)]) == 501
    assert admission.estimate_weight_gb('normalize', str(project), input_paths=[str(small)]) < 96
    assert admission._n_cells_from_input(str(project), [str(large), str(small)]) is None
    admission.cache_input_cell_count(str(small), 3000)
    assert admission._n_cells_from_input(str(project), [str(large), str(small)]) == 503000


def test_replaced_file_invalidates_cached_cells(tmp_path):
    project, _, small = inputs(tmp_path)
    small.write_bytes(b'new version')
    assert admission._n_cells_from_input(str(project), [str(small)]) is None
    admission.cache_input_cell_count(str(small), 2000)
    assert admission._n_cells_from_input(str(project), [str(small)]) == 2000


@pytest.mark.asyncio
async def test_inspect_records_count_for_the_file_version(tmp_path, sqlite_session, monkeypatch):
    project, _, small = inputs(tmp_path)
    db = sqlite_session()
    db.add(User(id=1, username="tester", password_hash="not-used", role="user"))
    db.add(Project(id=1, name="inspect-project", user_id=1, storage_path=str(project)))
    db.commit()
    db.close()
    async def inspect(*args):
        return dict(filename='new.rds', n_rows=1200, n_cols=3, genes=['ACTB'], gene_ids=['N/A'], file_size_mb=1)
    monkeypatch.setattr('app.upload.router._call_r_engine_inspect', inspect)
    result = await inspect_file_by_path(str(small), User(id=1))
    assert result.n_cells == 1200
    assert admission._n_cells_from_input(str(project), [str(small)]) == 1200


@pytest.mark.asyncio
async def test_rejected_pipeline_can_start_with_smaller_input_in_the_same_project(tmp_path, sqlite_session, monkeypatch):
    project_dir, large, small = inputs(tmp_path)
    db = sqlite_session()
    user = User(id=1, username='tester', password_hash='not-used', role='user', used_quota=0)
    db.add(user)
    db.add(Project(id=1, name='same-project', user_id=1, storage_path=str(project_dir)))
    db.commit()
    monkeypatch.setattr('app.config.get_settings', lambda: SimpleNamespace(worker_mem_cap_gb=96))
    def request(path, cells):
        return {'project_id': 1, 'params': {'qc': {'rds_file_path': str(path)}}, 'total_cells': cells}
    background = BackgroundTasks()
    with pytest.raises(HTTPException) as err:
        await create_pipeline(request(large, 500000), background, db, user)
    assert err.value.status_code == 400 and '数据过大' in err.value.detail
    assert db.query(Pipeline).count() == db.query(Task).count() == 0
    assert len(background.tasks) == 0 and user.used_quota == 0
    response = await create_pipeline(request(small, 3000), background, db, user)
    assert response['status'] == 'pending'
    pipeline = db.get(Pipeline, response['pipeline_id'])
    assert pipeline.params['qc']['rds_file_path'] == str(small)
    assert pipeline.error_msg is None and len(background.tasks) == 1
    assert large.exists()
    # Selecting the oversized input again must still be rejected.
    with pytest.raises(HTTPException) as err:
        await create_pipeline(request(large, 500000), BackgroundTasks(), db, user)
    assert err.value.status_code == 400
    assert db.query(Pipeline).count() == 1
    outside = tmp_path / 'other-project.rds'
    outside.write_bytes(b'outside')
    with pytest.raises(HTTPException) as err:
        await create_pipeline(request(outside, 1), BackgroundTasks(), db, user)
    assert err.value.status_code == 400
    db.close()


@pytest.mark.asyncio
async def test_skip_phase1_uses_completed_data_instead_of_old_input_paths(tmp_path, sqlite_session, monkeypatch):
    project_dir, _, small = inputs(tmp_path)
    (project_dir / 'qc_result.json').write_text(json.dumps({'stats': {'total_cells_after': [3000]}}))
    db = sqlite_session()
    user = User(id=1, username='tester', password_hash='not-used', role='user')
    db.add(user)
    db.add(Project(id=1, name='existing-results', user_id=1, storage_path=str(project_dir)))
    db.commit()
    monkeypatch.setattr('app.config.get_settings', lambda: SimpleNamespace(worker_mem_cap_gb=96))
    small.unlink()
    background = BackgroundTasks()
    response = await create_pipeline({'project_id': 1, 'skip_phase1': True,
        'params': {'qc': {'rds_file_path': str(small)}}}, background, db, user)
    assert response['status'] == 'paused'
    assert len(background.tasks) == 0
    db.close()


@pytest.mark.asyncio
async def test_qc_queue_estimate_uses_the_selected_input(tmp_path, sqlite_session, monkeypatch):
    project, _, small = inputs(tmp_path)
    db = sqlite_session()
    user = User(id=1, username='tester', password_hash='not-used', role='user')
    db.add(user)
    db.commit()
    task = Task(id='input-estimate', project_id=1, user_id=1, step='qc', status='pending')
    original = admission.estimate_weight_gb
    observed = []
    class EstimateCaptured(Exception):
        pass
    def capture(*args, **kwargs):
        observed.append(original(*args, **kwargs))
        assert kwargs['input_paths'] == [str(small)]
        raise EstimateCaptured
    monkeypatch.setattr(admission, 'estimate_weight_gb', capture)
    with pytest.raises(EstimateCaptured):
        await r_bridge._run_via_queue('qc', {'project_path': str(project),
            'params': {'rds_file_path': str(small)}}, task, db,
            SimpleNamespace(worker_mem_cap_gb=96))
    assert observed[0] < 96
    db.close()


@pytest.mark.asyncio
async def test_single_step_qc_rechecks_selected_inputs(tmp_path, sqlite_session, fake_redis, monkeypatch):
    project, large, small = inputs(tmp_path)
    admission.cache_input_cell_count(str(large), 2_000_000)
    db = sqlite_session()
    user = User(id=1, username='tester', password_hash='not-used', role='user')
    db.add(user)
    db.add(Project(id=1, name='single-qc', user_id=1, storage_path=str(project)))
    db.commit()
    monkeypatch.setattr('app.config.get_settings', lambda: SimpleNamespace(
        worker_mem_cap_gb=96, redis_url='redis://test-only'))
    monkeypatch.setattr('redis.asyncio.from_url', lambda *args, **kwargs: fake_redis)

    async def budget(*args):
        return 1000

    monkeypatch.setattr(admission, 'dynamic_budget_gb', budget)

    def request(path):
        return TaskSubmit(project_id=1, step='qc', params={'rds_file_path': str(path)})

    try:
        background = BackgroundTasks()
        with pytest.raises(HTTPException) as err:
            await submit_task(request(large), background, user, db)
        assert err.value.status_code == 400
        assert db.query(Task).count() == 0 and not background.tasks
        task = await submit_task(request(small), background, user, db)
        assert task.params['rds_file_path'] == str(small)
        assert len(background.tasks) == 1
        outside = tmp_path / 'outside.rds'
        outside.write_bytes(b'other-project')
        with pytest.raises(HTTPException) as err:
            await submit_task(request(outside), BackgroundTasks(), user, db)
        assert err.value.status_code == 400
        assert db.query(Task).count() == 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_inspect_does_not_cache_count_if_file_changes_during_parse(tmp_path, sqlite_session, monkeypatch):
    project, _, small = inputs(tmp_path)
    db = sqlite_session()
    db.add(User(id=1, username='tester', password_hash='not-used', role='user'))
    db.add(Project(id=1, name='replaced-input', user_id=1, storage_path=str(project)))
    db.commit()
    db.close()

    async def inspect(*args):
        small.write_bytes(b'replaced while parsing')
        return dict(filename='new.rds', n_rows=1200, n_cols=3,
                    genes=['ACTB'], gene_ids=['N/A'], file_size_mb=1)

    monkeypatch.setattr('app.upload.router._call_r_engine_inspect', inspect)
    await inspect_file_by_path(str(small), User(id=1))
    assert admission._n_cells_from_input(str(project), [str(small)]) is None
