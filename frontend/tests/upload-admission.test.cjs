// Manual browser regression (not part of frontend CI); install .github/ui-preview dependencies first.
// BASE_URL=http://127.0.0.1:3107 node --test frontend/tests/upload-admission.test.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const { resolve } = require('node:path');
const { chromium } = createRequire(resolve(__dirname, '../../.github/ui-preview/package.json'))('playwright');
const message = '数据过大：全流程 normalize 步骤预计需 ~190GB, 超过单任务内存上限 96GB。请拆分数据或联系管理员调大上限。';

async function open(t, delayFirst = false) {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined });
  t.after(() => browser.close());
  const page = await browser.newPage({ baseURL: process.env.BASE_URL || 'http://127.0.0.1:3107' });
  page.setDefaultTimeout(15000);
  const project = { id: 1, name: 'Input replacement', species: 'human', created_at: '2026-12-23T00:00:00Z' };
  const large = { name: 'large.rds', path: '/data/_uploaded/large.rds', n_cells: 500000, n_genes: 20000,
    samples: [{ name: 'Large', cell_count: 500000 }] };
  const small = { filename: 'small.rds', path: '/data/_uploaded/small.rds', n_cells: 3000, n_genes: 20000,
    n_rows: 3000, n_cols: 20000, genes: ['ACTB'], gene_ids: ['N/A'], samples: [{ name: 'Small', cell_count: 3000 }] };
  const payloads = [];
  let releaseOld;
  const release = new Promise(resolve => { releaseOld = resolve; });
  let oldCompleted;
  const oldDone = new Promise(resolve => { oldCompleted = resolve; });
  await page.route('**/api/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === '/api/pipeline' && req.method() === 'POST') {
      const body = req.postDataJSON();
      payloads.push(body);
      if (body.total_cells > 3000) {
        if (delayFirst) await release;
        try { await route.fulfill({ status: 400, json: { detail: message } }); }
        catch (e) { if (!delayFirst) throw e; }
        finally { oldCompleted(); }
      } else await route.fulfill({ status: 400, json: { detail: 'Validated new input' } });
      return;
    }
    const replies = {
      '/api/auth/me': { username: 'test', role: 'admin', is_guest: false, max_projects: 99 },
      '/api/projects': { projects: [project], total: 1 },
      '/api/projects/1/files': { files: [{ filename: small.filename, path: small.path, size_mb: 1 }] },
      '/api/upload/inspect-path': small,
    };
    return route.fulfill({ json: replies[path] ?? {} });
  });
  await page.addInitScript(({ project, large }) => {
    localStorage.setItem('access_token', 'test-only');
    sessionStorage.setItem('sccloud_analysis_state', JSON.stringify({ project, uploadedFiles: [large] }));
  }, { project, large });
  await page.goto('/dashboard/analysis');
  const start = page.getByRole('button', { name: '开始全流程分析', exact: true });
  const remove = async () => {
    await page.locator('tr').filter({ has: page.getByText('large.rds', { exact: true }) }).getByRole('button').click();
    await page.getByText('large.rds', { exact: true }).waitFor({ state: 'hidden' });
  };
  const addSmall = async () => {
    await page.getByText('添加样本', { exact: true }).click();
    await page.getByRole('button', { name: '从项目文件选择', exact: true }).click();
    await page.getByText('small.rds', { exact: true }).click();
    await page.getByRole('button', { name: '确认添加', exact: true }).click();
    await page.locator('tr').filter({ has: page.getByText('small.rds', { exact: true }) }).waitFor();
  };
  return { page, start, remove, addSmall, payloads, releaseOld, oldDone };
}

test('rejected large input is removable and a smaller input is resubmitted with fresh counts', async t => {
  const { page, start, remove, addSmall, payloads } = await open(t);
  await start.click();
  await page.getByText(message, { exact: true }).waitFor();
  await remove();
  assert.equal(await page.getByText(message, { exact: true }).count(), 0);
  await addSmall();
  assert(await start.isEnabled());
  await start.click();
  await page.getByText('Validated new input', { exact: true }).waitFor();
  assert.equal(payloads.length, 2);
  assert.equal(payloads[1].project_id, payloads[0].project_id);
  assert.equal(payloads[1].total_cells, 3000);
  assert.equal(payloads[1].params.qc.rds_file_path, '/data/_uploaded/small.rds');
  assert.equal(payloads[1].params.qc.rds_file_paths, undefined);
});

test('late rejection of removed data cannot overwrite the new submission state', async t => {
  const { page, start, remove, addSmall, payloads, releaseOld, oldDone } = await open(t, true);
  const first = page.waitForRequest(r => new URL(r.url()).pathname === '/api/pipeline' && r.method() === 'POST');
  await start.click();
  await first;
  await remove();
  await addSmall();
  assert(await start.isEnabled());
  await start.click();
  await page.getByText('Validated new input', { exact: true }).waitFor();
  releaseOld();
  await oldDone;
  assert.equal(await page.getByText(message, { exact: true }).count(), 0);
  assert.equal(await page.getByText('Validated new input', { exact: true }).count(), 1);
  assert.equal(payloads.at(-1).total_cells, 3000);
  assert(await start.isEnabled());
});
