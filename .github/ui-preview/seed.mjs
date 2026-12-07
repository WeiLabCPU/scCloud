// Seeds the isolated scCloud preview stack with realistic accounts, a real
// built-in Seurat dataset (demo_subset.rds), and a completed end-to-end
// Phase 1 + markers analysis pipeline so UI views render authentic data.
import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const log = (...a) => console.log("[ui-preview:seed]", ...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const METADATA_EXCLUDE = new Set([
  "nCount_RNA",
  "nFeature_RNA",
  "percent.mt",
  "n_genes",
  "n_counts",
  "barcode",
]);

export async function readPreviewDbManifest(workDir) {
  if (!workDir) return [];
  const manifestPath = path.join(workDir, "preview-dbs.json");
  try {
    const parsed = JSON.parse(await fs.readFile(manifestPath, "utf8"));
    if (Array.isArray(parsed?.databases)) {
      return parsed.databases.filter((entry) => entry && typeof entry === "object" && entry.path);
    }
  } catch {
    // Missing or unreadable optional preview DB manifest.
  }
  return [];
}

export function chooseDefaultGroupColumn(metadataColumns = []) {
  const candidates = metadataColumns.filter(
    (c) => !METADATA_EXCLUDE.has(c) && !c.startsWith("n_") && !c.startsWith("percent.")
  );
  if (candidates.includes("Sample")) return "Sample";
  return candidates[0] || "Sample";
}

export function buildDefaultPipelineParams({ rdsFilePath, groupBy = "Sample" }) {
  return {
    qc: {
      rds_file_path: rdsFilePath,
      max_mt_ratio: 20,
      min_features: 200,
      max_features: 5000,
      umi_min_pct: 0,
      umi_max_pct: 1,
      plot_format: "png",
    },
    normalize: { plot_format: "png" },
    reduce: { method: "umap", n_pcs: 30, group_by: groupBy, plot_format: "png" },
    cluster: { method: "harmony", resolution: 0.5, n_dims: 30, group_by: groupBy, plot_format: "png" },
    annotate: {
      anno_type: "自动注释",
      group_by: groupBy,
      species: "Human",
      tissue: "Blood",
      plot_format: "png",
    },
    markers: {
      cluster: "All",
      min_pct: 0.1,
      logfc_threshold: 0.25,
      p_val_adj: 0.05,
      test_use: "wilcox",
      only_pos: true,
      ntop: 5,
      plot_format: "png",
    },
    enabled_steps: ["markers"],
  };
}

async function apiJson(baseUrl, apiPath, init = {}) {
  const res = await fetch(`${baseUrl}${apiPath}`, init);
  const text = await res.text();
  let json = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = null;
  }
  if (!res.ok) {
    const err = new Error(`${init.method || "GET"} ${apiPath} -> ${res.status}: ${text.slice(0, 300)}`);
    err.status = res.status;
    throw err;
  }
  return json;
}

async function readBootstrapAdminPassword(workDir) {
  if (process.env.PREVIEW_ADMIN_PASSWORD) {
    return process.env.PREVIEW_ADMIN_PASSWORD;
  }
  const secretPath = path.join(workDir, "secrets", "bootstrap-admin-password");
  try {
    const val = (await fs.readFile(secretPath, "utf8")).trim();
    if (val) return val;
  } catch {
    // Fall back to default bootstrap password.
  }
  return "admin123";
}

async function pollPipeline(baseUrl, headers, pipelineId, targetStatuses, timeoutMs = 300000) {
  const deadline = Date.now() + timeoutMs;
  let lastStatus = "";
  let lastStep = "";
  while (Date.now() < deadline) {
    const p = await apiJson(baseUrl, `/api/pipeline/${pipelineId}`, { headers });
    if (p.status !== lastStatus || p.current_step !== lastStep) {
      log(`pipeline ${pipelineId}: status=${p.status} step=${p.current_step || "-"}`);
      lastStatus = p.status;
      lastStep = p.current_step;
    }
    if (targetStatuses.includes(p.status)) {
      return p;
    }
    if (p.status === "failed" || p.status === "cancelled") {
      return p;
    }
    await sleep(2000);
  }
  const err = new Error(`pipeline ${pipelineId} timed out waiting for ${targetStatuses.join("/")}`);
  err.pipelineId = pipelineId;
  err.pipelineStatus = lastStatus || "running";
  err.retryable = false;
  throw err;
}

export async function ensurePipelineStopped(
  baseUrl,
  headers,
  pipelineId,
  { apiJsonFn = apiJson, sleepFn = sleep, maxChecks = 5, pollMs = 1000 } = {}
) {
  if (!pipelineId) {
    return { stopped: true, status: "failed" };
  }
  await apiJsonFn(baseUrl, `/api/pipeline/${pipelineId}/cancel`, {
    method: "POST",
    headers,
  }).catch(() => null);
  let lastKnownStatus = "running";
  const checks = Math.max(1, maxChecks);
  for (let i = 0; i < checks; i++) {
    const p = await apiJsonFn(baseUrl, `/api/pipeline/${pipelineId}`, { headers }).catch(() => null);
    if (p?.status) {
      lastKnownStatus = p.status;
      if (!["running", "pending"].includes(p.status)) {
        return { stopped: true, status: p.status };
      }
    }
    if (i + 1 < checks && pollMs > 0) {
      await sleepFn(pollMs);
    }
  }
  return { stopped: false, status: lastKnownStatus };
}

export async function runWarmupPipelineWithRetry({
  runAttempt,
  maxAttempts = 2,
  retryDelayMs = 3000,
  sleepFn = sleep,
  onRetry = null,
}) {
  const total = Math.max(1, Number(maxAttempts) || 1);
  let lastPipelineId = null;
  let lastStatus = "failed";
  let lastError = "未知错误";
  let attemptsUsed = 0;
  let canRetry = true;

  for (let attempt = 1; attempt <= total; attempt++) {
    attemptsUsed = attempt;
    try {
      const res = await runAttempt(attempt);
      if (res?.pipelineId != null) {
        lastPipelineId = res.pipelineId;
      }
      if (res?.pipelineStatus === "completed" && !res?.pipelineError) {
        return {
          pipelineId: res.pipelineId ?? null,
          pipelineStatus: "completed",
          pipelineError: null,
          attempts: attempt,
        };
      }
      lastStatus = res?.pipelineStatus || "failed";
      lastError = res?.pipelineError || `pipeline ended with status=${lastStatus}`;
      canRetry = res?.retryable !== false && lastStatus !== "running" && lastStatus !== "pending";
    } catch (err) {
      if (err?.pipelineId != null) {
        lastPipelineId = err.pipelineId;
      }
      lastStatus = err?.pipelineStatus || "failed";
      lastError = err?.message || String(err);
      canRetry = err?.retryable !== false && lastStatus !== "running" && lastStatus !== "pending";
    }

    if (!canRetry) {
      break;
    }
    if (attempt < total) {
      await onRetry?.(attempt, total, lastError);
      if (retryDelayMs > 0) {
        await sleepFn(retryDelayMs);
      }
    }
  }

  const msg =
    !canRetry && attemptsUsed < total
      ? `端到端预热未成功（旧流水线仍在运行或不可重试，已停止重试）: ${lastError}`
      : `端到端预热连续 ${attemptsUsed} 次未成功: ${lastError}`;
  const finalErr = new Error(msg);
  finalErr.pipelineId = lastPipelineId;
  finalErr.pipelineStatus = lastStatus;
  finalErr.pipelineError = finalErr.message;
  finalErr.attempts = attemptsUsed;
  throw finalErr;
}

export async function executeSingleWarmupAttempt({
  attempt,
  maxAttempts,
  baseUrl,
  authHeaders,
  jsonHeaders,
  projectId,
  rdsFilePath,
  groupBy = "Sample",
  totalCells = 1000,
  apiJsonFn = apiJson,
  pollPipelineFn = pollPipeline,
  ensureStoppedFn = ensurePipelineStopped,
  logFn = log,
}) {
  let attemptPipelineId = null;
  let attemptStatus = "failed";
  let attemptError = null;
  let retryable = true;
  let pipelineCreateStarted = false;
  try {
    const params = buildDefaultPipelineParams({ rdsFilePath, groupBy });
    logFn(`starting real end-to-end Phase 1 + markers pipeline (attempt ${attempt}/${maxAttempts}, group_by=${groupBy}) ...`);
    pipelineCreateStarted = true;
    const created = await apiJsonFn(baseUrl, "/api/pipeline", {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({
        project_id: projectId,
        params,
        sample_groups: {},
        total_cells: totalCells,
      }),
    });
    if (!created?.pipeline_id) {
      const err = new Error("POST /api/pipeline missing pipeline_id");
      err.retryable = false;
      throw err;
    }
    attemptPipelineId = created.pipeline_id;

    let state = await pollPipelineFn(baseUrl, authHeaders, attemptPipelineId, ["paused", "completed"], 360000);
    if (state.status === "failed" || state.status === "cancelled") {
      attemptStatus = state.status;
      attemptError = `Phase 1 实跑失败 (${state.error_step || "unknown"}): ${state.error_msg || state.status}`;
      logFn(attemptError);
    } else if (state.status === "paused") {
      logFn(`Phase 1 complete; resuming Phase 2 (markers) on pipeline ${attemptPipelineId} ...`);
      await apiJsonFn(baseUrl, `/api/pipeline/${attemptPipelineId}/resume`, {
        method: "POST",
        headers: jsonHeaders,
        body: JSON.stringify({
          params: { markers: params.markers },
          enabled_steps: ["markers"],
        }),
      });
      state = await pollPipelineFn(baseUrl, authHeaders, attemptPipelineId, ["completed"], 300000);
      attemptStatus = state.status;
      if (state.status === "failed" || state.status === "cancelled") {
        attemptError = `Phase 2 实跑失败 (${state.error_step || "unknown"}): ${state.error_msg || state.status}`;
        logFn(attemptError);
      } else {
        logFn(`end-to-end pipeline ${attemptPipelineId} completed (${state.tasks?.length || 0} tasks)!`);
      }
    } else {
      attemptStatus = state.status;
    }
  } catch (err) {
    attemptError = `端到端分析预热异常: ${err.message}`;
    logFn(attemptError);
    if (attemptPipelineId) {
      const stopInfo = await ensureStoppedFn(baseUrl, authHeaders, attemptPipelineId);
      attemptStatus = stopInfo.status || err.pipelineStatus || "running";
      retryable = err.retryable !== false && stopInfo.stopped;
    } else {
      attemptStatus = err.pipelineStatus || "failed";
      retryable = !pipelineCreateStarted && err.retryable !== false;
    }
  }
  return {
    pipelineId: attemptPipelineId,
    pipelineStatus: attemptStatus,
    pipelineError: attemptError,
    retryable,
  };
}

export async function seedMain() {
  const baseUrl = (process.env.BASE_URL || "http://127.0.0.1:18080").replace(/\/$/, "");
  const workDir = process.env.WORK_DIR || process.cwd();
  const stateFile = path.resolve(process.env.SEED_STATE_FILE || path.join(workDir, "seed-state.json"));
  const adminUser = process.env.PREVIEW_ADMIN_USER || "admin";
  const adminPass = await readBootstrapAdminPassword(workDir);

  log(`logging in as ${adminUser} at ${baseUrl} ...`);
  const auth = await apiJson(baseUrl, "/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ username: adminUser, password: adminPass }),
  });

  const authHeaders = {
    Authorization: `Bearer ${auth.access_token}`,
  };
  const jsonHeaders = {
    ...authHeaders,
    "Content-Type": "application/json",
  };

  // Seed sample researcher accounts so admin tables look realistic.
  for (const username of ["researcher_li", "lab_zhang"]) {
    try {
      await apiJson(baseUrl, "/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password: "PreviewUser123!" }),
      });
    } catch (err) {
      if (err.status !== 409) {
        log(`optional user seed (${username}) skipped: ${err.message}`);
      }
    }
  }

  log("creating demo project ...");
  let project;
  const projectList = await apiJson(baseUrl, "/api/projects", { headers: authHeaders });
  project = (projectList.projects || []).find((p) => p.name === "PBMC 免疫亚群演示分析");
  if (!project) {
    project = await apiJson(baseUrl, "/api/projects", {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({
        name: "PBMC 免疫亚群演示分析",
        description: "内置人类 PBMC 子集 (1,000 cells) 全流程实跑验证",
        species: "human",
      }),
    });
  }

  const demoRdsPath = path.join(workDir, "r-engine", "data", "datasets", "demo-test-subset", "demo_subset.rds");
  const rdsBuf = await fs.readFile(demoRdsPath);
  log(`uploading demo_subset.rds (${(rdsBuf.length / (1024 * 1024)).toFixed(2)} MB) ...`);

  const initForm = new FormData();
  initForm.append("filename", "demo_subset.rds");
  initForm.append("file_size", String(rdsBuf.length));
  const initRes = await apiJson(baseUrl, "/api/upload/init", {
    method: "POST",
    headers: authHeaders,
    body: initForm,
  });

  const chunkSize = initRes.chunk_size || 5 * 1024 * 1024;
  let chunkIndex = 0;
  for (let offset = 0; offset < rdsBuf.length; offset += chunkSize) {
    const slice = rdsBuf.subarray(offset, Math.min(offset + chunkSize, rdsBuf.length));
    const chunkForm = new FormData();
    chunkForm.append("upload_id", initRes.upload_id);
    chunkForm.append("chunk_index", String(chunkIndex++));
    chunkForm.append("chunk", new Blob([slice]), "demo_subset.rds");
    await apiJson(baseUrl, "/api/upload/chunk", {
      method: "POST",
      headers: authHeaders,
      body: chunkForm,
    });
  }

  const inspectForm = new FormData();
  inspectForm.append("upload_id", initRes.upload_id);
  const inspected = await apiJson(baseUrl, "/api/upload/inspect", {
    method: "POST",
    headers: authHeaders,
    body: inspectForm,
  });
  log(`inspected demo_subset.rds: n_cells=${inspected.n_cells}, n_genes=${inspected.n_genes}`);

  const completeForm = new FormData();
  completeForm.append("upload_id", initRes.upload_id);
  completeForm.append("project_id", String(project.id));
  const completedUpload = await apiJson(baseUrl, "/api/upload/complete", {
    method: "POST",
    headers: authHeaders,
    body: completeForm,
  });

  const uploadedFile = {
    name: completedUpload.filename,
    path: completedUpload.path,
    metadata_columns: inspected.metadata_columns || [],
    n_cells: inspected.n_cells,
    n_genes: inspected.n_genes,
    n_rows: inspected.n_rows,
    n_cols: inspected.n_cols,
    file_size_mb: inspected.file_size_mb ?? completedUpload.size_mb,
    samples: inspected.samples || [],
    ensembl_version: inspected.ensembl_version || "unknown",
  };

  const maxAttempts = Math.max(1, Number(process.env.SEED_MAX_ATTEMPTS || 2) || 2);
  const groupBy = chooseDefaultGroupColumn(inspected.metadata_columns);

  let pipelineId = null;
  let pipelineStatus = null;
  let pipelineError = null;
  let warmupFailure = null;

  try {
    const res = await runWarmupPipelineWithRetry({
      runAttempt: (attempt) =>
        executeSingleWarmupAttempt({
          attempt,
          maxAttempts,
          baseUrl,
          authHeaders,
          jsonHeaders,
          projectId: project.id,
          rdsFilePath: completedUpload.path,
          groupBy,
          totalCells: inspected.n_cells || 1000,
        }),
      maxAttempts,
      onRetry: (attempt, total, errMsg) =>
        log(`warmup attempt ${attempt}/${total} failed (${errMsg}); retrying with a fresh pipeline ...`),
    });
    pipelineId = res.pipelineId;
    pipelineStatus = res.pipelineStatus;
    pipelineError = res.pipelineError;
  } catch (err) {
    warmupFailure = err;
    pipelineId = err.pipelineId ?? null;
    pipelineStatus = err.pipelineStatus || "failed";
    pipelineError = err.pipelineError || err.message;
  }

  const previewDbs = await readPreviewDbManifest(workDir);
  if (previewDbs.length) {
    log(`loaded ${previewDbs.length} seeded mini preview database fixture(s) from preview-dbs.json`);
  }

  const seedState = {
    auth: {
      access_token: auth.access_token,
      refresh_token: auth.refresh_token,
      username: auth.username || adminUser,
      role: auth.role || "admin",
      is_guest: "false",
    },
    project,
    uploadedFile,
    pipelineId,
    pipelineStatus,
    pipelineError,
    previewDbs,
  };

  await fs.mkdir(path.dirname(stateFile), { recursive: true });
  await fs.writeFile(stateFile, JSON.stringify(seedState, null, 2), "utf8");
  log(`wrote seed state to ${stateFile}`);
  if (warmupFailure) {
    throw warmupFailure;
  }
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  seedMain().catch((err) => {
    console.error("[ui-preview:seed] fatal:", err);
    process.exit(1);
  });
}
