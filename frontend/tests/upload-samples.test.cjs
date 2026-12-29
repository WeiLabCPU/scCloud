// BASE_URL=http://127.0.0.1:3107 node --test frontend/tests/upload-samples.test.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const { resolve } = require('node:path');
const { chromium } = createRequire(resolve(__dirname, '../../.github/ui-preview/package.json'))('playwright');

test('sample groups survive adding and removing a file, and match the QC payload', async t => {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined });
  t.after(() => browser.close());
  const page = await browser.newPage({ baseURL: process.env.BASE_URL || 'http://127.0.0.1:3107' });
  page.setDefaultTimeout(15000);
  const project = { id: 1, name: 'Upload sample QA', species: 'human', created_at: '2026-12-23T00:00:00Z' };
  const a = { name: 'donorA.rds', path: '/samples/12345678_donorA.rds', n_cells: 4, n_genes: 3,
    file_size_mb: 1, samples: [{ name: 'sample1', cell_count: 4 }] };
  const b = { name: 'donorB.h5ad', path: '/samples/abcdef12_donorB.h5ad', n_cells: 4, n_genes: 3,
    file_size_mb: 1, samples: [{ name: 'sample1', cell_count: 4 }] };
  await page.route('**/api/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === '/api/pipeline' && req.method() === 'POST') {
      return route.fulfill({ status: 400, json: { detail: 'Test captured submission' } });
    }
    const replies = {
      '/api/auth/me': { username: 'test', role: 'admin', is_guest: false, max_projects: 99 },
      '/api/projects': { projects: [project], total: 1 },
      '/api/projects/1/files': { files: [{ filename: b.name, path: b.path, size_mb: 1 }] },
      '/api/upload/inspect-path': { ...b, filename: b.name, n_rows: 4, n_cols: 3,
        genes: ['ACTB', 'CD3D', 'MS4A1'], gene_ids: ['N/A', 'N/A', 'N/A'], metadata_columns: ['Sample'] },
    };
    return route.fulfill({ json: replies[path] ?? {} });
  });
  await page.addInitScript(({ project, a }) => {
    localStorage.setItem('access_token', 'test-only');
    sessionStorage.setItem('sccloud_analysis_state', JSON.stringify({ project, uploadedFiles: [a], sampleGroups: { sample1: 'Control' } }));
  }, { project, a });
  await page.goto('/dashboard/analysis');
  const row = name => page.locator('tr').filter({ has: page.getByText(name, { exact: true }) });
  await row(a.name).waitFor();
  assert.equal(await row(a.name).locator('select').inputValue(), 'Control');
  await page.getByText('添加样本', { exact: true }).click();
  await page.getByRole('button', { name: '从项目文件选择', exact: true }).click();
  await page.getByText(b.name, { exact: true }).click();
  await page.getByRole('button', { name: '确认添加', exact: true }).click();
  await row(b.name).waitFor();
  await row(a.name).getByText('donorA', { exact: true }).waitFor();
  await row(b.name).getByText('donorB', { exact: true }).waitFor();
  assert.equal(await row(a.name).locator('select').inputValue(), 'Control');
  assert.equal(await row(b.name).locator('select').inputValue(), '');
  await row(b.name).locator('select').selectOption('Case');
  const request = page.waitForRequest(r => new URL(r.url()).pathname === '/api/pipeline' && r.method() === 'POST');
  await page.getByRole('button', { name: '开始全流程分析', exact: true }).click();
  const payload = (await request).postDataJSON();
  assert.deepEqual(payload.sample_groups, { donorA: 'Control', donorB: 'Case' });
  assert.deepEqual(payload.params.qc.single_sample_names, { [a.path]: 'donorA', [b.path]: 'donorB' });
  assert.deepEqual(payload.params.qc.rds_file_paths, [a.path, b.path]);
  assert.equal(payload.total_cells, 8);
  await page.getByText('Test captured submission', { exact: true }).waitFor();
  await row(b.name).getByRole('button').click();
  await row(b.name).waitFor({ state: 'hidden' });
  await row(a.name).getByText('sample1', { exact: true }).waitFor();
  assert.equal(await row(a.name).locator('select').inputValue(), 'Control');
});
