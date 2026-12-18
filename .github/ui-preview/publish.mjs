// Trusted PR UI preview coordinator & publisher (runs ONLY default branch code).
//
//   node publish.mjs detect   — inspects changed paths/labels, sets workflow outputs,
//                               writes placeholder block, and saves pr.diff/body.txt.
//   node publish.mjs publish  — orphan-pushes media + player index.html to ui-previews
//                               and updates the bottom marker block in PR description.
import { execFileSync } from "node:child_process";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { formatTokenUsageMarkdown } from "./record.mjs";

export const BEGIN_MARKER = "<!-- sccloud-ui-preview:begin -->";
export const END_MARKER = "<!-- sccloud-ui-preview:end -->";
export const PREVIEW_BRANCH = "ui-previews";
export const MAX_RETAINED_MERGED_PRS = 80;

export function extractReferencedPreviewShas(body, pr) {
  const refs = new Set();
  const prNum = Number(pr);
  if (!Number.isInteger(prNum) || prNum <= 0) return refs;
  const re = new RegExp(`pr-${prNum}/([0-9a-f]{7,40})(?=[/?#"')\\s]|$)`, "gi");
  for (const m of String(body || "").matchAll(re)) {
    refs.add(m[1].toLowerCase());
  }
  return refs;
}

export function isPreviewableFile(filename) {
  const f = String(filename || "").replace(/\\/g, "/");
  if (!f) return false;
  if (/^frontend\/(?:src|public)\//.test(f)) {
    if (/\.(?:test|spec)\.[jt]sx?$/.test(f) || /\.d\.ts$/.test(f)) return false;
    return true;
  }
  if (/^frontend\/(?:package\.json|next\.config\.ts|postcss\.config\.mjs|tsconfig\.json)$/.test(f)) {
    return true;
  }
  if (/^nginx\//.test(f)) return true;
  return false;
}

export function replacePreviewBlock(body, inner) {
  const cur = String(body || "");
  const wrapped = `${BEGIN_MARKER}\n${String(inner || "").trim()}\n${END_MARKER}`;
  const a = cur.indexOf(BEGIN_MARKER);
  const b = cur.indexOf(END_MARKER);
  if (a >= 0 && b > a) {
    return cur.slice(0, a) + wrapped + cur.slice(b + END_MARKER.length);
  }
  const base = cur.replace(/\s*$/, "");
  return base ? `${base}\n\n${wrapped}` : wrapped;
}

export const escapeHtml = (s) =>
  String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

export const sanitizeMarkdownText = (s) =>
  String(s ?? "")
    .replace(/[\r\n]+/g, " ")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/([\\`*_{}\[\]()#+.!|>~-])/g, "\\$1");

export function buildGitAuthEnv(token, baseEnv = process.env) {
  const basic = Buffer.from(`x-access-token:${String(token || "")}`, "utf8").toString("base64");
  return {
    ...baseEnv,
    GIT_TERMINAL_PROMPT: "0",
    GIT_CONFIG_COUNT: "1",
    GIT_CONFIG_KEY_0: "http.https://github.com/.extraheader",
    GIT_CONFIG_VALUE_0: `AUTHORIZATION: basic ${basic}`,
  };
}

export function renderPlayerHtml({ repo, pr, sha, manifest }) {
  const shortSha = String(sha || "").slice(0, 7);
  const shots = (manifest?.scenes || []).flatMap((s) =>
    (s.shots || []).map((x) => ({ ...x, scene: s.title || "" }))
  );
  const errors = manifest?.errors || [];
  const isCompare = Boolean(manifest?.comparison || shots.some((s) => s.beforeFile));
  const mainMaxWidth = isCompare ? "1360px" : "1040px";
  const compareCss = isCompare
    ? "\n  .compare-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.compare-col{min-width:0}.compare-tag{font-size:12px;font-weight:600;color:var(--muted);margin:0 0 6px;text-align:center}@media(max-width:760px){.compare-grid{grid-template-columns:1fr}}"
    : "";
  const renderShotFigure = (x) => {
    const captionText = `${x.scene} · ${x.caption}`;
    if (x.beforeFile) {
      return `<figure><div class="compare-grid"><div class="compare-col"><div class="compare-tag">修改前（主干）</div><img src="${escapeHtml(x.beforeFile)}" alt="修改前：${escapeHtml(x.caption)}"></div><div class="compare-col"><div class="compare-tag">修改后（当前 PR）</div><img src="${escapeHtml(x.file)}" alt="修改后：${escapeHtml(x.caption)}"></div></div><figcaption>${escapeHtml(captionText)}</figcaption></figure>`;
    }
    return `<figure><img src="${escapeHtml(x.file)}" alt="${escapeHtml(x.caption)}"><figcaption>${escapeHtml(captionText)}</figcaption></figure>`;
  };
  return `<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>#${escapeHtml(pr)} scCloud 界面预览 · ${escapeHtml(shortSha)}</title>
<style>
  :root{color-scheme:light dark;--bg:#faf7f2;--fg:#1f1c18;--muted:#6b6257;--card:#fff;--line:#e4ddd3;--accent:#c86019}
  @media(prefers-color-scheme:dark){:root{--bg:#15120f;--fg:#f4efe8;--muted:#a99f93;--card:#211c17;--line:#362e26;--accent:#e07828}}
  body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,"Segoe UI","PingFang SC","Noto Sans CJK SC",sans-serif}
  main{max-width:${mainMaxWidth};margin:0 auto;padding:28px 18px 64px}
  h1{font-size:22px;margin:0 0 6px}
  .meta{color:var(--muted);font-size:13px;margin:0 0 22px}
  a{color:var(--accent)}
  figure{margin:0 0 28px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;box-shadow:0 4px 16px rgba(0,0,0,.06)}
  video,img{display:block;width:100%;height:auto;border-radius:8px;background:#000}
  figcaption{color:var(--muted);font-size:13px;margin-top:10px;text-align:center}
  .warn{border-left:4px solid var(--accent);padding:10px 14px;background:var(--card);border-radius:8px;margin-bottom:20px;font-size:13px}${compareCss}
</style>
<main>
  <h1>#${escapeHtml(pr)} 界面与端到端流程预览</h1>
  <p class="meta">commit ${escapeHtml(shortSha)} · <a href="https://github.com/${escapeHtml(repo)}/pull/${escapeHtml(pr)}">返回 PR</a></p>
  ${errors.length ? `<div class="warn"><strong>录制/实跑告警：</strong><ul>${errors.map((e) => `<li>${escapeHtml(e)}</li>`).join("")}</ul></div>` : ""}
  ${manifest?.video ? `<figure><video src="${escapeHtml(manifest.video)}" controls autoplay muted playsinline poster="${escapeHtml(manifest.poster || "")}"></video></figure>` : ""}
  ${shots.map(renderShotFigure).join("\n  ")}
</main>
</html>
`;
}

export function renderPrSection({ repo, pr, sha, manifest, runURL, pagesBase }) {
  const shortSha = String(sha || "").slice(0, 7);
  const heading = "---\n### 🎬 界面预览\n";
  const rawBase = `https://github.com/${repo}/blob/${PREVIEW_BRANCH}/pr-${pr}/${shortSha}/`;
  const rawUrl = (f) => `${rawBase}${encodeURIComponent(f)}?raw=true`;
  const site = pagesBase ? `${pagesBase}pr-${pr}/${shortSha}/` : "";
  const shots = (manifest?.scenes || []).flatMap((s) =>
    (s.shots || []).map((x) => ({ ...x, scene: s.title || "" }))
  );
  const isCompareVideo = Boolean(manifest?.comparison);
  const hasCompareShots = shots.some((s) => s.beforeFile);

  let md = `${heading}\n`;
  if (manifest?.summary) {
    md += `${sanitizeMarkdownText(manifest.summary)}\n\n`;
  }
  if (manifest?.video) {
    const durPart = manifest.durationSec ? `（可暂停、拖动，${Number(manifest.durationSec)}秒）` : "";
    if (site && manifest.poster) {
      if (isCompareVideo) {
        const cmpDurPart = manifest.durationSec ? `，可暂停拖动，${Number(manifest.durationSec)}秒` : "";
        md += `[![播放前后对比录屏](${rawUrl(manifest.poster)})](${site})\n\n`;
        md += `<sub>▶️ 点图打开高清左右对比 MP4 录屏（左：修改前主干 ｜ 右：修改后当前 PR${cmpDurPart}） · [直接下载 MP4](${rawUrl(manifest.video)})${runURL ? ` · [运行记录](${runURL})` : ""}</sub>\n`;
      } else {
        md += `[![播放录屏](${rawUrl(manifest.poster)})](${site})\n\n`;
        md += `<sub>▶️ 点图打开高清 MP4 录屏${durPart} · [直接下载 MP4](${rawUrl(manifest.video)})${runURL ? ` · [运行记录](${runURL})` : ""}</sub>\n`;
      }
    } else {
      const imgWidth = isCompareVideo ? "840" : "720";
      const cmpPrefix = isCompareVideo ? "左：修改前主干 ｜ 右：修改后当前 PR · " : "";
      const meta = `<sub>${cmpPrefix}<code>${shortSha}</code>${manifest.durationSec ? ` · ${Number(manifest.durationSec)}秒` : ""} · [下载高清 MP4](${rawUrl(manifest.video)})${site ? ` · [网页播放器](${site})` : ""}${runURL ? ` · [运行记录](${runURL})` : ""}</sub>\n`;
      if (manifest.webp) {
        md += `<img src="${rawUrl(manifest.webp)}" width="${imgWidth}" alt="${isCompareVideo ? "界面前后对比预览动图" : "界面预览动图"}">\n\n${meta}`;
      } else if (manifest.poster) {
        md += `<img src="${rawUrl(manifest.poster)}" width="${imgWidth}" alt="${isCompareVideo ? "界面前后对比预览" : "界面预览"}">\n\n${meta}`;
      }
    }
  } else if (shots.length) {
    if (shots[0].beforeFile) {
      const heroAlt = escapeHtml(String(shots[0].caption || shots[0].file).replace(/[\r\n]+/g, " "));
      md += `<table>\n<thead><tr><th align="center">修改前（主干）</th><th align="center">修改后（当前 PR）</th></tr></thead>\n<tbody><tr>\n<td align="center"><img src="${escapeHtml(rawUrl(shots[0].beforeFile))}" width="410" alt="修改前：${heroAlt}"></td>\n<td align="center"><img src="${escapeHtml(rawUrl(shots[0].file))}" width="410" alt="修改后：${heroAlt}"></td>\n</tr></tbody>\n</table>\n\n<sub><code>${shortSha}</code>${runURL ? ` · [运行记录](${runURL})` : ""}</sub>\n`;
    } else {
      md += `<img src="${rawUrl(shots[0].file)}" width="720" alt="界面预览">\n\n<sub><code>${shortSha}</code>${runURL ? ` · [运行记录](${runURL})` : ""}</sub>\n`;
    }
  }

  if (shots.length) {
    const summaryTitle = hasCompareShots
      ? `前后状态对比截图（${shots.length} 组）`
      : `关键状态截图（${shots.length} 张）`;
    md += `\n<details>\n<summary>${summaryTitle}</summary>\n\n`;
    for (const shot of shots) {
      const label = sanitizeMarkdownText(`${shot.scene ? `${shot.scene} · ` : ""}${shot.caption || shot.file}`);
      const alt = escapeHtml(String(shot.caption || shot.file).replace(/[\r\n]+/g, " "));
      if (shot.beforeFile) {
        md += `**${label}**\n\n<table>\n<thead><tr><th align="center">修改前（主干）</th><th align="center">修改后（当前 PR）</th></tr></thead>\n<tbody><tr>\n<td align="center"><img src="${escapeHtml(rawUrl(shot.beforeFile))}" width="410" alt="修改前：${alt}"></td>\n<td align="center"><img src="${escapeHtml(rawUrl(shot.file))}" width="410" alt="修改后：${alt}"></td>\n</tr></tbody>\n</table>\n\n`;
      } else {
        md += `- **${label}**\n  <img src="${rawUrl(shot.file)}" width="640" alt="${alt}">\n`;
      }
    }
    md += "\n</details>\n";
  }

  if (manifest?.mismatch) {
    md += `\n> **描述与改动差异**：${sanitizeMarkdownText(manifest.mismatch)}\n`;
  }
  if (manifest?.unseen) {
    md += `\n> **沙箱未覆盖部分**：${sanitizeMarkdownText(manifest.unseen)}\n`;
  }
  if (manifest?.errors?.length) {
    const safeErrors = manifest.errors
      .slice(0, 6)
      .map((e) => `- ${sanitizeMarkdownText(e)}`)
      .join("\n");
    md += `\n<details>\n<summary>⚠️ 实跑/录制告警（${manifest.errors.length}）</summary>\n\n${safeErrors}\n\n</details>\n`;
  }
  return md;
}

async function ghApi(repo, token, apiPath, init = {}, allow404 = false) {
  const res = await fetch(`https://api.github.com${apiPath}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      ...init.headers,
    },
  });
  if (allow404 && res.status === 404) return null;
  if (!res.ok) {
    throw new Error(`${init.method || "GET"} ${apiPath}: ${res.status} ${(await res.text()).slice(0, 300)}`);
  }
  return res.status === 204 ? null : res.json();
}

async function ghRaw(repo, token, apiPath) {
  const res = await fetch(`https://api.github.com${apiPath}`, {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github.diff",
      "X-GitHub-Api-Version": "2022-11-28",
    },
  });
  if (!res.ok) throw new Error(`GET ${apiPath} diff: ${res.status}`);
  return res.text();
}

async function listPrFiles(repo, token, pr, ghApiImpl = ghApi) {
  const out = [];
  for (let page = 1; page <= 20; page++) {
    const batch = await ghApiImpl(repo, token, `/repos/${repo}/pulls/${pr}/files?per_page=100&page=${page}`);
    out.push(...batch.map((f) => f.filename));
    if (batch.length < 100) break;
  }
  return out;
}

async function patchPrBlock(repo, token, pr, inner, expectedSha = "", ghApiImpl = ghApi) {
  const cur = await ghApiImpl(repo, token, `/repos/${repo}/pulls/${pr}`);
  if (expectedSha && cur.head?.sha && cur.head.sha !== expectedSha) {
    console.log(`skipping stale PR #${pr} update (${expectedSha.slice(0, 7)} != ${cur.head.sha.slice(0, 7)})`);
    return;
  }
  const next = replacePreviewBlock(cur.body, inner);
  if (next !== (cur.body || "")) {
    await ghApiImpl(repo, token, `/repos/${repo}/pulls/${pr}`, {
      method: "PATCH",
      body: JSON.stringify({ body: next }),
    });
  }
}

function git(args, cwd, env = process.env) {
  return execFileSync("git", args, { cwd, env, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim();
}

async function listOpenPrNumbers(repo, token, ghApiImpl = ghApi) {
  const openPrs = new Set();
  for (let page = 1; page <= 10; page++) {
    const batch = await ghApiImpl(repo, token, `/repos/${repo}/pulls?state=open&per_page=100&page=${page}`);
    const list = Array.isArray(batch) ? batch : [];
    for (const item of list) {
      if (item && Number.isInteger(Number(item.number))) {
        openPrs.add(Number(item.number));
      }
    }
    if (list.length < 100) break;
  }
  return openPrs;
}

async function pruneUnreferencedShaDirs(prDir, keepShas) {
  if (!keepShas) return;
  for (const ent of await fs.readdir(prDir, { withFileTypes: true }).catch(() => [])) {
    if (!ent.isDirectory()) continue;
    const nameLower = ent.name.toLowerCase();
    const matched = keepShas.has(nameLower) || [...keepShas].some((ref) => ref.startsWith(nameLower));
    if (!matched) {
      await fs.rm(path.join(prDir, ent.name), { recursive: true, force: true });
    }
  }
}

export async function prunePreviewWorktree({
  work,
  currentPr,
  openPrs,
  fetchPrInfo,
  maxMergedPrs = MAX_RETAINED_MERGED_PRS,
}) {
  const closedPrs = [];
  for (const entry of await fs.readdir(work).catch(() => [])) {
    const m = /^pr-(\d+)$/.exec(entry);
    if (!m) continue;
    const num = Number(m[1]);
    if (num === currentPr || openPrs.has(num)) continue;
    closedPrs.push({ num, entry });
  }

  const mergedEntries = [];
  for (const { num, entry } of closedPrs) {
    const prDir = path.join(work, entry);
    const mergedMarkerPath = path.join(prDir, ".merged");
    const marker = await fs
      .readFile(mergedMarkerPath, "utf8")
      .then((text) => JSON.parse(text))
      .catch(() => null);
    if (marker?.merged_at) {
      mergedEntries.push({
        num,
        prDir,
        mergedAtMs: Date.parse(marker.merged_at) || 0,
      });
      continue;
    }
    const info = await fetchPrInfo(num);
    if (!info?.merged_at) {
      await fs.rm(prDir, { recursive: true, force: true });
      continue;
    }
    const refs = extractReferencedPreviewShas(info.body, num);
    if (refs.size === 0) {
      await fs.rm(prDir, { recursive: true, force: true });
      continue;
    }
    await pruneUnreferencedShaDirs(prDir, refs);
    await fs.writeFile(mergedMarkerPath, JSON.stringify({ merged_at: info.merged_at }) + "\n", "utf8");
    mergedEntries.push({
      num,
      prDir,
      mergedAtMs: Date.parse(info.merged_at) || 0,
    });
  }

  mergedEntries.sort((a, b) => b.mergedAtMs - a.mergedAtMs || b.num - a.num);
  for (let i = maxMergedPrs; i < mergedEntries.length; i++) {
    await fs.rm(mergedEntries[i].prDir, { recursive: true, force: true });
  }
}

export async function pushMediaOrphan({
  repo,
  token,
  pr,
  sha,
  inDir,
  currentPrBody = "",
  isMerged = false,
  mergedAt = "",
  remoteUrl = "",
  ghApiImpl = ghApi,
  maxMergedPrs = MAX_RETAINED_MERGED_PRS,
}) {
  const work = await fs.mkdtemp(path.join(os.tmpdir(), "sccloud-ui-previews-"));
  const remote = remoteUrl || `https://github.com/${repo}.git`;
  const authEnv = token ? buildGitAuthEnv(token) : process.env;
  git(["init", "-q"], work);
  git(["config", "user.name", "github-actions[bot]"], work);
  git(["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], work);

  const openPrs = await listOpenPrNumbers(repo, token, ghApiImpl);
  const prInfoCache = new Map();
  const fetchPrInfo = async (num) => {
    if (!prInfoCache.has(num)) {
      prInfoCache.set(num, await ghApiImpl(repo, token, `/repos/${repo}/pulls/${num}`, {}, true));
    }
    return prInfoCache.get(num);
  };
  const shortSha = sha.slice(0, 7);
  const manifest = JSON.parse(await fs.readFile(path.join(inDir, "manifest.json"), "utf8"));

  try {
    for (let attempt = 0; attempt < 6; attempt++) {
      let base = "";
      try {
        git(["fetch", "-q", "--depth=1", remote, PREVIEW_BRANCH], work, authEnv);
        base = git(["rev-parse", "FETCH_HEAD"], work);
        git(["checkout", "-q", "-f", "--detach", "FETCH_HEAD"], work);
        git(["clean", "-fdq"], work);
      } catch {
        // First orphan commit on ui-previews branch.
      }
      await prunePreviewWorktree({
        work,
        currentPr: pr,
        openPrs,
        fetchPrInfo,
        maxMergedPrs,
      });
      const prDir = path.join(work, `pr-${pr}`);
      const keepShas =
        isMerged || mergedAt
          ? new Set([shortSha.toLowerCase()])
          : extractReferencedPreviewShas(currentPrBody, pr);
      keepShas.add(shortSha.toLowerCase());
      await pruneUnreferencedShaDirs(prDir, keepShas);

      const dest = path.join(prDir, shortSha);
      await fs.rm(dest, { recursive: true, force: true });
      await fs.mkdir(dest, { recursive: true });
      for (const f of await fs.readdir(inDir)) {
        const srcPath = path.join(inDir, f);
        const st = await fs.stat(srcPath);
        if (st.isFile()) {
          await fs.copyFile(srcPath, path.join(dest, f));
        }
      }
      await fs.writeFile(path.join(dest, "index.html"), renderPlayerHtml({ repo, pr, sha, manifest }), "utf8");
      if (isMerged || mergedAt) {
        await fs.writeFile(
          path.join(prDir, ".merged"),
          JSON.stringify({ merged_at: mergedAt || new Date().toISOString() }) + "\n",
          "utf8"
        );
      }
      await fs.writeFile(path.join(work, ".nojekyll"), "", "utf8");
      await fs.writeFile(
        path.join(work, "index.html"),
        `<!doctype html><meta charset="utf-8"><title>scCloud UI Previews</title><p>Automated PR UI &amp; pipeline previews for <a href="https://github.com/${escapeHtml(repo)}/pulls">${escapeHtml(repo)}</a>.</p>`,
        "utf8"
      );

      git(["checkout", "-q", "--orphan", `tmp-${attempt}`], work);
      git(["add", "-A"], work);
      git(["commit", "-q", "-m", `ui preview for #${pr} at ${shortSha}`], work);
      try {
        git(["push", "-q", `--force-with-lease=${PREVIEW_BRANCH}:${base}`, remote, `HEAD:refs/heads/${PREVIEW_BRANCH}`], work, authEnv);
        return;
      } catch {
        console.log(`push race on attempt ${attempt + 1}; retrying...`);
        await new Promise((r) => setTimeout(r, 2000 + Math.random() * 3000));
      }
    }
    throw new Error("failed to push ui-previews after retries");
  } finally {
    await fs.rm(work, { recursive: true, force: true });
  }
}

async function resolvePagesStatus({ repo, token, pr, sha }) {
  let info = await ghApi(repo, token, `/repos/${repo}/pages`, {}, true).catch(() => null);
  if (!info?.html_url) {
    // Best-effort auto-enable on public repos if token holds Pages permission.
    await ghApi(
      repo,
      token,
      `/repos/${repo}/pages`,
      {
        method: "POST",
        body: JSON.stringify({ build_type: "legacy", source: { branch: PREVIEW_BRANCH, path: "/" } }),
      },
      true
    ).catch(() => null);
    info = await ghApi(repo, token, `/repos/${repo}/pages`, {}, true).catch(() => null);
  }
  const pagesBase = info?.html_url ? info.html_url.replace(/\/?$/, "/") : null;
  let pagesLive = false;
  if (pagesBase) {
    try {
      const check = await fetch(`${pagesBase}pr-${pr}/${sha.slice(0, 7)}/`, { signal: AbortSignal.timeout(5000) });
      pagesLive = check.ok;
    } catch {
      pagesLive = false;
    }
  }
  return { pagesBase, pagesLive };
}

export function isSameRepoPr(prPayload, repo) {
  const headRepo = String(prPayload?.head?.repo?.full_name || "").trim().toLowerCase();
  const baseRepo = String(repo || "").trim().toLowerCase();
  return Boolean(headRepo) && Boolean(baseRepo) && headRepo === baseRepo;
}

export async function detectCmd({ env = process.env, ghApiImpl = ghApi, ghRawImpl = ghRaw } = {}) {
  const repo = env.REPO || env.GITHUB_REPOSITORY;
  const token = env.GH_TOKEN || env.GITHUB_TOKEN;
  const pr = Number(env.PR_NUMBER);
  const eventName = env.EVENT_NAME || "";
  const eventAction = env.EVENT_ACTION || "";
  const eventLabel = env.EVENT_LABEL || "";
  const runURL = env.RUN_URL || "";
  const outDir = env.OUT_DIR || path.join(os.tmpdir(), "pr-info");

  if (!pr || (eventName === "pull_request_target" && eventAction === "labeled" && eventLabel !== "ui-preview")) {
    if (env.GITHUB_OUTPUT) await fs.appendFile(env.GITHUB_OUTPUT, "run=false\n");
    return { run: false, pr, sha: "" };
  }

  const p = await ghApiImpl(repo, token, `/repos/${repo}/pulls/${pr}`);
  const changed = await listPrFiles(repo, token, pr, ghApiImpl);
  const sameRepo = isSameRepoPr(p, repo);
  const forced = eventName === "workflow_dispatch" || (p.labels || []).some((l) => l.name === "ui-preview");
  // External fork PRs on a public repo must never auto-run record with secrets.LLM_API_KEY
  // until a maintainer inspects the diff and opts in via the `ui-preview` label or workflow_dispatch.
  const shouldRun = forced || (sameRepo && changed.some(isPreviewableFile));

  if (shouldRun) {
    const diff = await ghRawImpl(repo, token, `/repos/${repo}/pulls/${pr}`);
    await fs.mkdir(outDir, { recursive: true });
    await fs.writeFile(path.join(outDir, "pr.diff"), diff, "utf8");
    await fs.writeFile(path.join(outDir, "body.txt"), p.body || "", "utf8");
    if (p.state === "open") {
      await patchPrBlock(
        repo,
        token,
        pr,
        `---\n### 🎬 界面预览\n\n<sub>⏳ 正在基于真实单细胞样本搭建 7 容器并录制 <code>${p.head.sha.slice(0, 7)}</code>…${runURL ? ` · [运行记录](${runURL})` : ""}</sub>`,
        p.head.sha,
        ghApiImpl
      );
    }
  }

  if (env.GITHUB_OUTPUT) {
    const titleSafe = String(p.title || "").replace(/[\r\n]+/g, " ");
    await fs.appendFile(
      env.GITHUB_OUTPUT,
      `run=${shouldRun}\npr=${pr}\nsha=${p.head.sha}\ntitle=${titleSafe}\n`
    );
  }
  console.log(
    `detect pr=#${pr} run=${shouldRun} sameRepo=${sameRepo} forced=${forced} sha=${p.head.sha.slice(0, 7)} files=${changed.filter(isPreviewableFile).length}`
  );
  return { run: shouldRun, pr, sha: p.head.sha };
}

export function shouldPublishPreviewMedia(manifest, recordResult = "success") {
  if (recordResult !== "success" || !manifest || manifest.leak) {
    return false;
  }
  if (Array.isArray(manifest.errors) && manifest.errors.length > 0) {
    return false;
  }
  return Boolean(manifest.scenes?.some((s) => s.shots?.length) || manifest.video);
}

export function formatIncompletePreviewSection({ sha, recordResult = "failure", manifest = null, runURL = "" }) {
  const shortSha = escapeHtml(String(sha || "").slice(0, 7));
  const errors = Array.isArray(manifest?.errors) ? manifest.errors : [];
  const isCleanSkip =
    recordResult === "success" &&
    manifest?.skipped === "no visible UI change found in the diff" &&
    errors.length === 0;
  const safeStatus = sanitizeMarkdownText(recordResult || "failure");
  const why = manifest?.leak
    ? "录制时检测到屏幕疑似出现密钥，已自动熔断并清空预览产物"
    : isCleanSkip
    ? "未检测到可见界面变化，跳过预览录制"
    : `⚠️ 预览预热或录制未通过（状态：${safeStatus}，已拦截无效录屏发布）`;
  let md = `---\n### 🎬 界面预览\n\n<sub><code>${shortSha}</code> · ${why}${runURL ? ` · [运行记录](${runURL})` : ""}</sub>`;
  if (!manifest?.leak && errors.length > 0) {
    const safeErrors = errors
      .slice(0, 6)
      .map((e) => `- ${sanitizeMarkdownText(e)}`)
      .join("\n");
    md += `\n\n<details>\n<summary>失败原因（${errors.length}）</summary>\n\n${safeErrors}\n\n</details>`;
  }
  return md;
}

export function formatTokenUsageSummaryMd(tokenUsage) {
  return formatTokenUsageMarkdown(tokenUsage);
}

async function appendTokenUsageStepSummary(pr, sha, manifest) {
  const summaryPath = process.env.GITHUB_STEP_SUMMARY;
  if (!summaryPath || !manifest?.tokenUsage) return;
  const body = formatTokenUsageSummaryMd(manifest.tokenUsage);
  if (!body) return;
  await fs
    .appendFile(
      summaryPath,
      `### UI Preview LLM Token Usage (\`#${pr}\` @ \`${String(sha || "").slice(0, 7)}\`)\n\n${body}\n`,
      "utf8"
    )
    .catch(() => {});
}

async function publishCmd() {
  const repo = process.env.REPO || process.env.GITHUB_REPOSITORY;
  const token = process.env.GH_TOKEN || process.env.GITHUB_TOKEN;
  const pr = Number(process.env.PR_NUMBER);
  const runURL = process.env.RUN_URL || "";
  const inDir = process.env.IN_DIR || path.join(os.tmpdir(), "ui-preview-out");
  const recordResult = process.env.RECORD_RESULT || "success";
  const p = await ghApi(repo, token, `/repos/${repo}/pulls/${pr}`);
  const expectedSha = (process.env.HEAD_SHA || "").trim();
  const sha = expectedSha || p.head.sha;
  if (expectedSha && p.head?.sha && p.head.sha !== expectedSha) {
    console.log(`skipping stale publish for PR #${pr} (${expectedSha.slice(0, 7)} != ${p.head.sha.slice(0, 7)})`);
    return;
  }

  let manifest = null;
  try {
    manifest = JSON.parse(await fs.readFile(path.join(inDir, "manifest.json"), "utf8"));
  } catch {
    manifest = null;
  }

  if (recordResult === "cancelled" && !manifest) return;

  if (!shouldPublishPreviewMedia(manifest, recordResult)) {
    const md = formatIncompletePreviewSection({ sha, recordResult, manifest, runURL });
    await patchPrBlock(repo, token, pr, md, sha);
    await appendTokenUsageStepSummary(pr, sha, manifest);
    return;
  }

  await pushMediaOrphan({
    repo,
    token,
    pr,
    sha,
    inDir,
    currentPrBody: p.body || "",
    isMerged: Boolean(p.merged_at),
    mergedAt: p.merged_at || "",
  });
  const { pagesBase, pagesLive } = await resolvePagesStatus({ repo, token, pr, sha });
  const md = renderPrSection({ repo, pr, sha, manifest, runURL, pagesBase, pagesLive });
  await patchPrBlock(repo, token, pr, md, sha);
  await appendTokenUsageStepSummary(pr, sha, manifest);
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  const cmd = process.argv[2];
  const fn = cmd === "detect" ? detectCmd : cmd === "publish" ? publishCmd : null;
  if (!fn) {
    console.error("Usage: node publish.mjs <detect|publish>");
    process.exit(1);
  }
  fn().catch((err) => {
    console.error("[ui-preview:publish] fatal:", err);
    process.exit(1);
  });
}
