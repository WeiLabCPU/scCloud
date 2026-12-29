// Use the existing .github/ui-preview Playwright install and a running frontend:
// BASE_URL=http://127.0.0.1:3000 node --test frontend/tests/wgcna-result.test.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { createRequire } = require("node:module");
const { resolve } = require("node:path");
const { chromium } = createRequire(resolve(__dirname, "../../.github/ui-preview/package.json"))("playwright");

const project = { id: 1, created_at: "2026-12-22T00:00:00Z", name: "WGCNA", species: "human" };
const task = { id: "analysis", created_at: "2026-12-22T00:00:00Z", project_id: 1, step: "wgcna", status: "completed", params: {} };
const pipeline = { id: "history", created_at: "2026-12-22T00:00:00Z", project_id: 1, status: "completed", tasks: [task],
  params: { enabled_steps: ["wgcna"] } };
const stats = { soft_power: 6, n_modules: 1, n_hub_genes: 10 };
const plot = "test_wgcna_20261222144403_B_cells_modules_MEs.png";

async function openResult(t, result) {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ baseURL: process.env.BASE_URL || "http://127.0.0.1:3000" });
  page.setDefaultTimeout(10000);
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/tasks/analysis/plot") {
      return route.fulfill({ contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600"><circle r="20"/></svg>' });
    }
    const replies = {
      "/api/auth/me": { username: "viewer", role: "user", is_guest: false },
      "/api/projects": { projects: [project], total: 1 },
      "/api/pipeline/history": pipeline,
      "/api/tasks/analysis/result": result,
    };
    return route.fulfill({ json: replies[path] ?? {} });
  });
  await page.addInitScript(({ project, pipeline }) => {
    localStorage.setItem("access_token", "test-only");
    localStorage.setItem("username", "viewer");
    sessionStorage.setItem("sccloud_analysis_state", JSON.stringify({ project, activePipelineId: pipeline.id }));
  }, { project, pipeline });
  await page.goto("/dashboard/analysis");
  await page.getByRole("button", { name: /WGCNA分析/ }).first().click();
  await page.getByRole("button", { name: /图表 \(/ }).waitFor();
  return page;
}

test("部分失败时保留成功模块、失败原因和可下载文件", async t => {
  const page = await openResult(t, { status: "partial", failures: { Monocytes: "没有匹配的细胞" },
    stats: { "B cells": stats, "T cells": { ...stats, n_modules: 3 } },
    plot_paths: {}, data_paths: { "modules.csv": ["modules.csv"] } });
  const warning = await page.getByRole("status").filter({ hasText: "WGCNA 部分完成" }).innerText();
  assert.match(warning, /Monocytes.*没有匹配的细胞/);
  const notice = page.getByText(/仅识别出 1 个有效模块/);
  assert.equal(await notice.count(), 1);
  assert.match(await notice.innerText(), /B cells.*已完成评分.*未生成相关性热图/);
  await page.getByText("暂无图表输出").waitFor();
  await page.getByRole("button", { name: "数据文件 (1)" }).click();
  await page.getByText("modules.csv").waitFor();
  assert.equal(await page.getByText("暂无图表输出").count(), 0);
});

test("旧版单模块统计及空图表、空文件在切换后正确显示", async t => {
  const page = await openResult(t, { stats: { ...stats, cell_type: "B cells" },
    plot_paths: [], data_paths: {} });
  await page.getByText(/B cells 仅识别出 1 个有效模块/).waitFor();
  await page.getByText("暂无图表输出").waitFor();
  await page.getByRole("button", { name: "数据文件 (0)" }).click();
  await page.getByText("暂无数据文件").waitFor();
  await page.getByRole("button", { name: "图表 (0)" }).click();
  await page.getByText("暂无图表输出").waitFor();
  assert.equal(await page.getByText("暂无数据文件").count(), 0);
});

test("多模块图沿用两列并可放大，空文件页不显示失败或单模块提示", async t => {
  const page = await openResult(t, { stats: { "B cells": { ...stats, n_modules: 5 } },
    plot_paths: { [plot]: plot, "B_cells_SoftPower.png": "power.png" } });
  assert.doesNotMatch(await page.locator("body").innerText(), /仅识别出|部分完成|暂无图表输出/);
  const feature = page.getByAltText(plot);
  const softPower = page.getByAltText("B_cells_SoftPower.png");
  await feature.waitFor();
  await softPower.waitFor();
  const left = await feature.boundingBox();
  const right = await softPower.boundingBox();
  assert.equal(left.width, right.width);
  assert.equal(left.y, right.y);
  assert.ok(left.x < right.x);
  await feature.click();
  await page.getByRole("dialog", { name: plot }).waitFor();
  await page.keyboard.press("Escape");
  await page.getByRole("dialog", { name: plot }).waitFor({ state: "hidden" });
  await page.setViewportSize({ width: 390, height: 840 });
  assert.equal((await feature.boundingBox()).x, (await softPower.boundingBox()).x);
  assert.ok((await feature.boundingBox()).y < (await softPower.boundingBox()).y);
  await page.getByRole("button", { name: "数据文件 (0)" }).click();
  await page.getByText("暂无数据文件").waitFor();
});
