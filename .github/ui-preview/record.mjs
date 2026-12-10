// Records a PR's UI changes in the real 7-container scCloud stack:
// reads PR diff + changed frontend source context + live DOM outlines, asks
// the configured LLM (LLM_BASE_URL + LLM_API_KEY) to plan targeted review
// scenes, executes them in 2x Chromium with cursor overlays, guards against
// secret leaks, and outputs PNG shots + MP4/WebP video + manifest.json.
import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const VIEW = { width: 1280, height: 800 };
const LOCALE = process.env.UI_LOCALE || "zh-CN";
const DEFAULT_BASE_URL = "https://opencode.ai/zen/go/v1";
const PREFERRED_MODELS = [
  "gpt-5.6-luna",
  "gpt-6-luna",
  "deepseek-v4.1-flash",
  "glm-5.1",
  "kimi-k2.5",
  "qwen3.6-plus",
  "minimax-m2.7",
  "deepseek-chat",
];

const VIEWS = {
  analysis: "/dashboard/analysis",
  "analysis-form": "/dashboard/analysis",
  convert: "/dashboard/convert",
  datasets: "/dashboard/datasets",
  settings: "/dashboard/settings",
  admin: "/dashboard/admin",
  landing: "/?guest=1",
};

const FORBIDDEN = /退出|退出登录|登出|quit|删除|delete|remove|移除|清空|卸载|uninstall|注销/i;
const log = (...a) => console.log("[ui-preview:record]", ...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function isAllowedBrowserUrl(rawUrl) {
  try {
    const u = new URL(String(rawUrl || ""));
    if (["about:", "data:", "blob:"].includes(u.protocol)) {
      return true;
    }
    if (["http:", "https:", "ws:", "wss:"].includes(u.protocol)) {
      return u.hostname === "127.0.0.1" || u.hostname === "localhost";
    }
    return false;
  } catch {
    return false;
  }
}

export function ensureSafeOutDir(outDir) {
  const resolved = path.resolve(outDir || "ui-preview-out");
  for (const keep of [process.cwd(), os.homedir(), path.parse(resolved).root]) {
    const rel = path.relative(resolved, keep);
    if (rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel))) {
      throw new Error(`OUT_DIR ${resolved} overlaps protected directory ${keep}; use a dedicated subdirectory`);
    }
  }
  return resolved;
}

export function buildSecretNeedles({ secretsEnv = "", apiKey = "", auth = null } = {}) {
  const rawValues = [];
  const trimmed = (secretsEnv || "").trim();
  if (trimmed.startsWith("{")) {
    try {
      const obj = JSON.parse(trimmed);
      for (const v of Object.values(obj)) {
        if (typeof v === "string") rawValues.push(v);
      }
    } catch {
      rawValues.push(...trimmed.split("\n"));
    }
  } else if (trimmed) {
    rawValues.push(...trimmed.split("\n"));
  }
  if (apiKey) rawValues.push(apiKey);
  if (auth?.access_token) rawValues.push(auth.access_token);
  if (auth?.refresh_token) rawValues.push(auth.refresh_token);

  const needles = new Set();
  for (const val of rawValues) {
    const s = String(val || "").trim();
    if (s.length < 8) continue;
    needles.add(s);
    const mid = s.slice(4, -4);
    if (mid.length >= 12) needles.add(mid);
    if (s.length >= 16) {
      needles.add(s.slice(0, 12));
      needles.add(s.slice(-12));
    }
    const b64 = Buffer.from(s, "utf8").toString("base64");
    if (b64.length >= 12) needles.add(b64);
  }
  return [...needles];
}

export function scanTextForSecrets(text, needles) {
  const hay = String(text || "");
  if (!hay || !Array.isArray(needles)) return [];
  return needles.filter((n) => n && hay.includes(n));
}

export function resolveLlmConfig(env = process.env) {
  const apiKey = (env.LLM_API_KEY || env.DEEPSEEK_API_KEY || "").trim();
  const rawBase = (env.LLM_BASE_URL || DEFAULT_BASE_URL).trim();
  const baseUrl = rawBase.replace(/\/+$/, "");
  const model = (env.LLM_MODEL || env.PLAN_MODEL || "").trim();
  return { apiKey, baseUrl, model };
}

export function extractJsonFromText(text) {
  const raw = String(text || "").trim();
  if (!raw) throw new Error("empty LLM response");
  const stripped = raw
    .replace(/^```(?:json)?\s*/i, "")
    .replace(/\s*```$/i, "")
    .trim();
  try {
    return JSON.parse(stripped);
  } catch {
    const first = stripped.indexOf("{");
    const last = stripped.lastIndexOf("}");
    if (first >= 0 && last > first) {
      return JSON.parse(stripped.slice(first, last + 1));
    }
    throw new Error(`reply not JSON: ${stripped.slice(0, 180)}`);
  }
}

export function normalizeTokenUsage(rawUsage) {
  if (!rawUsage || typeof rawUsage !== "object" || !Object.keys(rawUsage).length) {
    return null;
  }
  const toInt = (v) => {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? Math.trunc(n) : 0;
  };
  const promptDetails =
    rawUsage.prompt_tokens_details && typeof rawUsage.prompt_tokens_details === "object"
      ? rawUsage.prompt_tokens_details
      : {};
  const compDetails =
    rawUsage.completion_tokens_details && typeof rawUsage.completion_tokens_details === "object"
      ? rawUsage.completion_tokens_details
      : {};
  const promptTokens = toInt(rawUsage.prompt_tokens ?? rawUsage.input_tokens);
  const cachedTokens =
    toInt(promptDetails.cached_tokens) ||
    toInt(rawUsage.prompt_cache_hit_tokens) ||
    toInt(rawUsage.cache_read_input_tokens);
  const completionTokens = toInt(rawUsage.completion_tokens ?? rawUsage.output_tokens);
  const reasoningTokens = toInt(compDetails.reasoning_tokens);
  const totalTokens = toInt(rawUsage.total_tokens) || promptTokens + completionTokens;
  return {
    prompt_tokens: promptTokens,
    cached_tokens: cachedTokens,
    completion_tokens: completionTokens,
    reasoning_tokens: reasoningTokens,
    total_tokens: totalTokens,
  };
}

export function formatTokenUsageMarkdown(tokenUsage) {
  if (!tokenUsage || typeof tokenUsage !== "object") return "";
  const calls = Number(tokenUsage.calls || 0);
  const reported = Number(tokenUsage.reported_calls || 0);
  const fmt = (n) => Number(n || 0).toLocaleString("en-US");
  if (calls === 0) return "- No LLM requests executed.";
  if (reported === 0) {
    return `- **LLM Calls**: \`${calls}\` *(gateway did not return \`usage\` token counts)*`;
  }
  const partial = reported < calls ? ` *(${reported}/${calls} calls reported)*` : "";
  const lines = [
    "| Calls | Input (Prompt) | Cache Read | Output (Completion) | Reasoning | Total Tokens |",
    "|---:|---:|---:|---:|---:|---:|",
    `| ${calls}${partial} | ${fmt(tokenUsage.prompt_tokens)} | ${fmt(tokenUsage.cached_tokens)} | ${fmt(tokenUsage.completion_tokens)} | ${fmt(tokenUsage.reasoning_tokens)} | ${fmt(tokenUsage.total_tokens)} |`,
  ];
  const turns = Array.isArray(tokenUsage.turns) ? tokenUsage.turns : [];
  if (turns.length) {
    lines.push(
      "",
      `<details><summary>Per-call breakdown (${turns.length})</summary>`,
      "",
      "| Call | Model | Input | Cache Read | Output | Reasoning | Total |",
      "|---|---|---:|---:|---:|---:|---:|"
    );
    for (const t of turns) {
      const lbl = String(t.label || "").replace(/\|/g, "/");
      const mdl = String(t.model || "").replace(/\|/g, "/");
      if (t.has_usage) {
        lines.push(
          `| \`${lbl}\` | \`${mdl}\` | ${fmt(t.prompt_tokens)} | ${fmt(t.cached_tokens)} | ${fmt(t.completion_tokens)} | ${fmt(t.reasoning_tokens)} | ${fmt(t.total_tokens)} |`
        );
      } else {
        lines.push(`| \`${lbl}\` | \`${mdl}\` | n/a | n/a | n/a | n/a | n/a |`);
      }
    }
    lines.push("", "</details>");
  }
  return lines.join("\n");
}

export function createTokenUsageTracker() {
  const state = {
    calls: 0,
    reported_calls: 0,
    prompt_tokens: 0,
    cached_tokens: 0,
    completion_tokens: 0,
    reasoning_tokens: 0,
    total_tokens: 0,
    turns: [],
  };
  return {
    record({ model = "", label = "llm", usage = null } = {}) {
      state.calls += 1;
      const norm = normalizeTokenUsage(usage);
      if (norm) {
        state.reported_calls += 1;
        state.prompt_tokens += norm.prompt_tokens;
        state.cached_tokens += norm.cached_tokens;
        state.completion_tokens += norm.completion_tokens;
        state.reasoning_tokens += norm.reasoning_tokens;
        state.total_tokens += norm.total_tokens;
        const entry = { label: String(label), model: String(model), ...norm, has_usage: true };
        state.turns.push(entry);
        log(
          `llm-usage label=${entry.label} model=${entry.model} prompt=${norm.prompt_tokens} ` +
            `cached=${norm.cached_tokens} completion=${norm.completion_tokens} ` +
            `reasoning=${norm.reasoning_tokens} total=${norm.total_tokens}`
        );
        return entry;
      }
      const entry = {
        label: String(label),
        model: String(model),
        prompt_tokens: 0,
        cached_tokens: 0,
        completion_tokens: 0,
        reasoning_tokens: 0,
        total_tokens: 0,
        has_usage: false,
      };
      state.turns.push(entry);
      return entry;
    },
    summary() {
      return { ...state, turns: state.turns.map((t) => ({ ...t })) };
    },
    formatMarkdown() {
      return formatTokenUsageMarkdown(state);
    },
  };
}

export async function parseChatCompletionResponse(res, onUsage) {
  const contentType = (res.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("text/event-stream")) {
    const raw = await res.text();
    let combined = "";
    let latestUsage = null;
    for (const line of raw.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed.startsWith("data:")) continue;
      const payload = trimmed.slice(5).trim();
      if (!payload || payload === "[DONE]") continue;
      try {
        const evt = JSON.parse(payload);
        if (evt?.usage && typeof evt.usage === "object") {
          latestUsage = evt.usage;
        }
        const choice = evt.choices?.[0];
        if (choice?.delta?.content) combined += choice.delta.content;
        else if (choice?.message?.content) combined += choice.message.content;
      } catch {
        // Skip partial/heartbeat SSE lines.
      }
    }
    if (latestUsage && typeof onUsage === "function") {
      onUsage(latestUsage);
    }
    return combined;
  }
  const j = await res.json();
  if (j?.usage && typeof j.usage === "object" && typeof onUsage === "function") {
    onUsage(j.usage);
  }
  return j.choices?.[0]?.message?.content ?? "";
}

export async function discoverModel({ baseUrl, headers, fetchImpl = fetch }) {
  try {
    const res = await fetchImpl(`${baseUrl}/models`, {
      headers,
      signal: AbortSignal.timeout(20000),
    });
    if (!res.ok) return PREFERRED_MODELS[0];
    const data = await res.json();
    const ids = (data.data || []).map((m) => m.id).filter(Boolean);
    for (const candidate of PREFERRED_MODELS) {
      if (ids.includes(candidate)) return candidate;
    }
    return ids[0] || PREFERRED_MODELS[0];
  } catch {
    return PREFERRED_MODELS[0];
  }
}

export async function callLlmJson(messages, options = {}) {
  const config = options.config || resolveLlmConfig(options.env || process.env);
  if (!config.apiKey) {
    throw new Error("LLM_API_KEY is missing");
  }
  const fetchImpl = options.fetchImpl || fetch;
  const sessionId = options.sessionId || crypto.randomUUID();
  const headers = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${config.apiKey}`,
    "x-opencode-session": sessionId,
    "x-session-id": sessionId,
  };
  const model =
    config.model ||
    (await discoverModel({ baseUrl: config.baseUrl, headers, fetchImpl }));

  let useJsonMode = config.baseUrl.includes("api.deepseek.com");
  let useStreamUsage = true;
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const payload = {
        model,
        messages,
        stream: true,
        max_tokens: 8000,
      };
      if (useStreamUsage) {
        payload.stream_options = { include_usage: true };
      }
      if (useJsonMode) {
        payload.response_format = { type: "json_object" };
      }
      const res = await fetchImpl(`${config.baseUrl}/chat/completions`, {
        method: "POST",
        headers,
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(240000),
      });
      if (!res.ok) {
        const body = (await res.text()).slice(0, 300);
        if ((res.status === 400 || res.status === 422) && useStreamUsage && /stream_options|include_usage|unknown|unrecognized|extra/i.test(body)) {
          useStreamUsage = false;
        } else if (res.status === 400 && useJsonMode) {
          useJsonMode = false;
        }
        throw new Error(`LLM HTTP ${res.status}: ${body}`);
      }
      let callUsage = null;
      const content = await parseChatCompletionResponse(res, (u) => {
        callUsage = u;
      });
      options.usageTracker?.record({
        model,
        label: options.label || "llm",
        usage: callUsage,
      });
      return extractJsonFromText(content);
    } catch (err) {
      lastErr = err;
      log(`LLM attempt ${attempt + 1} failed: ${err.message}`);
    }
  }
  throw lastErr;
}

// Compact DOM outline generator injected inside page.evaluate().
// Keep helpers inline because Playwright serializes only this function body.
export function outlineInPage() {
  const lines = [];
  const MAX = 420;
  const own = (e) =>
    [...e.childNodes]
      .filter((n) => n.nodeType === 3)
      .map((n) => n.textContent)
      .join("")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 70);
  const shown = (e) => {
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height) return false;
    const s = window.getComputedStyle(e);
    return s.visibility !== "hidden" && s.display !== "none" && Number(s.opacity) !== 0;
  };
  const walk = (e, depth, fold) => {
    if (lines.length >= MAX || e.hasAttribute?.("data-ui-preview")) return;
    const tag = e.tagName.toLowerCase();
    if (["script", "style", "svg", "link", "meta", "noscript", "template"].includes(tag) || !shown(e)) return;
    const PRIORITY_CLASSES = new Set(["cursor-pointer", "card"]);
    const safeClasses = [...e.classList].filter((c) => /^[A-Za-z_-][A-Za-z0-9_-]*$/.test(c) && c.length < 32);
    safeClasses.sort((a, b) => (PRIORITY_CLASSES.has(a) ? 0 : 1) - (PRIORITY_CLASSES.has(b) ? 0 : 1));
    const cls = safeClasses
      .slice(0, 4)
      .map((c) => "." + c)
      .join("");
    const data = [...e.attributes]
      .filter((a) => a.name.startsWith("data-") && a.value.length < 40)
      .slice(0, 3)
      .map((a) => `[${a.name}="${a.value}"]`)
      .join("");
    const aria = ["role", "aria-label", "title", "placeholder", "type", "href"]
      .map((k) => (e.getAttribute(k) ? `${k}="${e.getAttribute(k).slice(0, 40)}"` : ""))
      .filter(Boolean)
      .join(" ");
    const text = own(e);
    const r = e.getBoundingClientRect();
    const away = r.top >= fold ? " (below the fold)" : "";
    const s = window.getComputedStyle(e);
    const inOp = e.style?.opacity ?? "";
    const isDis =
      Boolean(e.disabled) ||
      e.getAttribute("aria-disabled") === "true" ||
      s.pointerEvents === "none" ||
      (tag === "button" &&
        e.style?.cursor === "default" &&
        inOp !== "" &&
        Number.isFinite(Number(inOp)) &&
        Number(inOp) <= 0.5);
    const disTag = isDis ? " [disabled]" : "";
    const interesting = cls || data || e.id || text || aria || /^(button|a|input|select|textarea|label|h\d|table)$/.test(tag);
    if (interesting) {
      lines.push(
        `${"  ".repeat(Math.min(depth, 10))}${tag}${e.id ? "#" + e.id : ""}${cls}${data}${aria ? " " + aria : ""}${disTag}${text ? ` "${text}"` : ""}${away}`
      );
    }
    const scrolls = /auto|scroll|overlay/.test(s.overflowY) && e.scrollHeight > e.clientHeight + 1;
    for (const c of e.children) walk(c, interesting ? depth + 1 : depth, scrolls ? Math.min(fold, r.bottom) : fold);
  };
  walk(document.body, 0, window.innerHeight);
  if (lines.length >= MAX) lines.push("… (cut)");
  return lines.join("\n");
}

const FRONTEND_SRC_RE = /^frontend\/src\/.+$/;
const FRONTEND_TEST_RE = /\.(test|spec)\.[jt]sx?$/;
const CODE_CTX_BUDGET = 28000;
const HUNK_CTX_BEFORE = 45;
const HUNK_CTX_AFTER = 55;
const ANCHOR_LOOKBACK = 220;
const MAX_IMPORTED_LINES = 140;
const DECL_ANCHOR_RE =
  /^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+\w+|^(?:export\s+)?const\s+\w+\s*[:=]\s*(?:\(|React\.FC|memo\b)/;
const UI_ANCHOR_RE = /activeTab\s*===|setActiveTab|role=["']tab["']|<Tabs|TabsTrigger|<h[2-4]\b/;
const IMPORT_LINE_RE =
  /^\s*import\s+(?!type\b)(?:(\w+)(?:\s*,\s*\{([^}]+)\})?|\{([^}]+)\})\s+from\s+["']([^"']+)["']/gm;
const BUSY_TEXT_RE = /计算中|对比计算中|生成中|正在加载|加载 Pipeline 状态中/;

/** Parse unified diff hunks for non-test files under `frontend/src/`. */
function parseFrontendDiffHunks(diff) {
  const files = new Map();
  let current = null;
  for (const line of diff.split("\n")) {
    const fileMatch = /^\+\+\+ b\/([^\t\r\n]+)/.exec(line);
    if (fileMatch) {
      const rel = fileMatch[1];
      current = FRONTEND_SRC_RE.test(rel) && !FRONTEND_TEST_RE.test(rel) ? rel : null;
      if (current && !files.has(current)) files.set(current, []);
      continue;
    }
    if (!current) continue;
    const hunkMatch = /^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@/.exec(line);
    if (hunkMatch) {
      files.get(current).push({
        start: Number(hunkMatch[1]),
        count: hunkMatch[2] !== undefined ? Number(hunkMatch[2]) : 1,
      });
    }
  }
  return files;
}

/** Merge overlapping or near-adjacent `[start, end)` line windows in sorted order. */
function mergeRanges(ranges) {
  const sorted = [...ranges].sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const merged = [];
  for (const [s, e] of sorted) {
    if (!merged.length || s > merged[merged.length - 1][1] + 4) {
      merged.push([s, e]);
    } else {
      merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], e);
    }
  }
  return merged;
}

/**
 * Extract hunk-centered source snippets plus enclosing component declarations
 * and tab/heading landmark lines within 220 lines above each hunk.
 */
function extractHunkRegions(content, hunks) {
  const lines = content.split("\n");
  if (!hunks.length) {
    return lines.slice(0, 120).join("\n");
  }
  const windows = mergeRanges(
    hunks.map(({ start, count }) => [
      Math.max(0, start - 1 - HUNK_CTX_BEFORE),
      Math.min(lines.length, start - 1 + Math.max(count, 1) + HUNK_CTX_AFTER),
    ])
  );
  const inWindow = (idx) => windows.some(([s, e]) => idx >= s && idx < e);
  const chunks = [];
  for (const [winStart, winEnd] of windows) {
    const lookFrom = Math.max(0, winStart - ANCHOR_LOOKBACK);
    let lastDecl = -1;
    const tabAnchors = [];
    for (let i = lookFrom; i < winStart; i++) {
      if (inWindow(i)) continue;
      const trimmed = lines[i].trim();
      if (DECL_ANCHOR_RE.test(trimmed)) lastDecl = i;
      else if (UI_ANCHOR_RE.test(trimmed)) tabAnchors.push(i);
    }
    const anchorIndices = [];
    if (lastDecl >= 0) anchorIndices.push(lastDecl);
    for (const idx of tabAnchors.slice(-4)) {
      if (!anchorIndices.includes(idx)) anchorIndices.push(idx);
    }
    anchorIndices.sort((a, b) => a - b);
    const anchorBlock = anchorIndices.map((idx) => `// L${idx + 1}: ${lines[idx].trim()}`).join("\n");
    const body = `// lines ${winStart + 1}-${winEnd}\n` + lines.slice(winStart, winEnd).join("\n");
    chunks.push(anchorBlock ? `${anchorBlock}\n${body}` : body);
  }
  return chunks.join("\n...\n");
}

/** Resolve relative (`./`, `../`) or `@/` import paths safely inside `srcDir`. */
async function resolveLocalImportPath(srcDir, fromRel, spec) {
  const rootAbs = path.resolve(srcDir);
  let baseAbs;
  if (spec.startsWith("@/")) {
    baseAbs = path.resolve(rootAbs, "frontend/src", spec.slice(2));
  } else if (spec.startsWith("./") || spec.startsWith("../")) {
    baseAbs = path.resolve(path.dirname(path.resolve(rootAbs, fromRel)), spec);
  } else {
    return null;
  }
  if (!baseAbs.startsWith(rootAbs + path.sep)) return null;
  const candidates = [
    baseAbs,
    `${baseAbs}.tsx`,
    `${baseAbs}.ts`,
    `${baseAbs}.jsx`,
    `${baseAbs}.js`,
    path.join(baseAbs, "index.tsx"),
    path.join(baseAbs, "index.ts"),
  ];
  for (const cand of candidates) {
    const stat = await fs.stat(cand).catch(() => null);
    if (stat?.isFile()) {
      return path.relative(rootAbs, cand).split(path.sep).join("/");
    }
  }
  return null;
}

/** Resolve local JSX/TS component imports referenced inside extracted `hunkText`. */
async function collectImportedComponentSnippets(content, srcDir, relFile, hunkText, seenRel) {
  const header = content.split("\n").slice(0, 160).join("\n");
  const imports = [];
  IMPORT_LINE_RE.lastIndex = 0;
  let m;
  while ((m = IMPORT_LINE_RE.exec(header)) !== null) {
    const names = [];
    if (m[1]) names.push(m[1]);
    const namedBlock = m[2] || m[3] || "";
    for (const part of namedBlock.split(",")) {
      const cleaned = part.trim().replace(/\s+as\s+\w+/, "").trim();
      const alias = /\s+as\s+(\w+)/.exec(part)?.[1] || cleaned;
      if (alias) names.push(alias);
    }
    imports.push({ spec: m[4], names });
  }
  const referenced = imports.filter((imp) =>
    imp.names.some((name) => new RegExp(`\\b${name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`).test(hunkText))
  );
  const snippets = [];
  for (const imp of referenced) {
    const resolvedRel = await resolveLocalImportPath(srcDir, relFile, imp.spec);
    if (!resolvedRel || seenRel.has(resolvedRel)) continue;
    if (!/\.[jt]sx?$/.test(resolvedRel) || FRONTEND_TEST_RE.test(resolvedRel)) continue;
    seenRel.add(resolvedRel);
    const full = path.join(srcDir, resolvedRel);
    const impContent = await fs.readFile(full, "utf8").catch(() => "");
    if (!impContent) continue;
    const impLines = impContent.split("\n");
    const head = impLines.slice(0, MAX_IMPORTED_LINES).join("\n");
    const note = impLines.length > MAX_IMPORTED_LINES ? `\n// ... (${impLines.length - MAX_IMPORTED_LINES} more lines)` : "";
    snippets.push(`=== ${resolvedRel} (imported by ${relFile}) ===\n${head}${note}\n`);
  }
  return snippets;
}

/**
 * Extract hunk-centered frontend source context plus referenced local component
 * files so large TSX files expose their actual DOM controls to the planner LLM.
 */
export async function extractCodeContext(diff, srcDir) {
  if (!srcDir || !diff) return "";
  const touched = parseFrontendDiffHunks(diff);
  if (!touched.size) return "";
  let out = "";
  const seenRel = new Set(touched.keys());
  const pendingImports = [];
  for (const [rel, hunks] of touched.entries()) {
    const full = path.join(srcDir, rel);
    const content = await fs.readFile(full, "utf8").catch(() => "");
    if (!content) continue;
    const regions = extractHunkRegions(content, hunks);
    const snippet = `=== ${rel} ===\n${regions}\n`;
    if (out.length + snippet.length > CODE_CTX_BUDGET) {
      out += "… (cut)\n";
      return out;
    }
    out += snippet;
    const imported = await collectImportedComponentSnippets(content, srcDir, rel, regions, seenRel);
    pendingImports.push(...imported);
  }
  for (const impSnippet of pendingImports) {
    if (out.length + impSnippet.length > CODE_CTX_BUDGET) {
      out += "… (cut)\n";
      break;
    }
    out += impSnippet;
  }
  return out;
}

/** Wait up to 45s while the page shows async R / API computation indicators. */
async function waitIdleAfterAction(page) {
  const deadline = Date.now() + 45000;
  let sawBusy = false;
  while (Date.now() < deadline) {
    const busy = await page
      .evaluate((src) => new RegExp(src).test(document.body?.innerText || ""), BUSY_TEXT_RE.source)
      .catch(() => false);
    if (busy) {
      sawBusy = true;
      await sleep(300);
      continue;
    }
    break;
  }
  if (sawBusy) await sleep(350);
}

/** Format repair context with remaining steps so repairs preserve end-of-scene shots. */
export function buildRepairPrompt({ sceneTitle, errorMessage, remainingSteps, currentOutline }) {
  return (
    `Failed step and remaining steps in "${sceneTitle}":\n${JSON.stringify(remainingSteps, null, 2)}\n\n` +
    `Error on first step above: ${errorMessage}\n` +
    `Current DOM outline:\n${currentOutline}\n` +
    `Reply with JSON {"steps": [...]} covering from this point to the end of the scene, ` +
    `fixing the failed step while preserving any remaining "shot" steps, keeping captions neutral (what is done or looked at, never claiming the outcome).`
  );
}

/**
 * Splice LLM replacement steps after the failed step and keep trailing `"shot"`
 * steps from `remainingAfterFailed` when the repair omitted verification shots.
 */
export function mergeRepairedSteps(executedSteps, remainingAfterFailed, replacementSteps) {
  const safeReplacement = Array.isArray(replacementSteps) ? replacementSteps.slice(0, 15) : [];
  const hasShotInReplacement = safeReplacement.some((st) => st?.do === "shot");
  let trailingShots = [];
  if (!hasShotInReplacement && Array.isArray(remainingAfterFailed)) {
    const tail = [...remainingAfterFailed];
    const nonShotFromEnd = tail.reverse().findIndex((st) => st?.do !== "shot");
    trailingShots =
      nonShotFromEnd === -1
        ? remainingAfterFailed
        : remainingAfterFailed.slice(remainingAfterFailed.length - nonShotFromEnd);
  }
  return [...executedSteps, ...safeReplacement, ...trailingShots];
}

export async function probeBeforeBaseUrl(rawBeforeUrl, baseUrl, fetchImpl = fetch) {
  const candidate = String(rawBeforeUrl || "").trim().replace(/\/+$/, "");
  const normalizedBase = String(baseUrl || "").trim().replace(/\/+$/, "");
  if (!candidate || candidate === normalizedBase || !isAllowedBrowserUrl(candidate)) {
    return "";
  }
  try {
    const res = await fetchImpl(`${candidate}/`, { signal: AbortSignal.timeout(5000) });
    return res.ok ? candidate : "";
  } catch {
    return "";
  }
}

export function buildSideBySideFfmpegArgs({
  beforeVideoPath,
  beforeLeadSec = 0,
  afterVideoPath,
  afterLeadSec = 0,
  outMp4Path,
}) {
  const bLead = Math.max(0, Number(beforeLeadSec) || 0).toFixed(2);
  const aLead = Math.max(0, Number(afterLeadSec) || 0).toFixed(2);
  const filterComplex =
    "[0:v]fps=30,scale=958:600:flags=lanczos,pad=962:600:0:0:color=0x1f1c18[left];" +
    "[1:v]fps=30,scale=958:600:flags=lanczos[right];" +
    "[left][right]hstack=inputs=2:shortest=0,format=yuv420p[v]";
  return [
    "-y",
    "-loglevel",
    "error",
    "-ss",
    bLead,
    "-i",
    beforeVideoPath,
    "-ss",
    aLead,
    "-i",
    afterVideoPath,
    "-filter_complex",
    filterComplex,
    "-map",
    "[v]",
    "-c:v",
    "libx264",
    "-preset",
    "medium",
    "-crf",
    "20",
    "-pix_fmt",
    "yuv420p",
    "-movflags",
    "+faststart",
    "-r",
    "30",
    outMp4Path,
  ];
}

export function stripShotKeys(scenes = []) {
  return (scenes || []).map((sc) => ({
    title: sc?.title || "",
    shots: (sc?.shots || []).map(({ shotKey, ...rest }) => rest),
  }));
}

export function pairBeforeAfterShots(afterScenes = [], beforeScenes = []) {
  const beforeByKey = new Map();
  for (const sc of beforeScenes || []) {
    for (const sh of sc?.shots || []) {
      if (sh?.shotKey && sh?.file) {
        beforeByKey.set(sh.shotKey, sh.file);
      }
    }
  }
  return (afterScenes || []).map((sc, sIdx) => {
    const beforeSceneShots = beforeScenes?.[sIdx]?.shots || [];
    return {
      title: sc?.title || "",
      shots: (sc?.shots || []).map((sh, shIdx) => {
        const { shotKey, ...rest } = sh || {};
        const fallback = beforeSceneShots[shIdx];
        const fallbackFile =
          fallback?.file && (!shotKey || !fallback.shotKey || fallback.shotKey === shotKey)
            ? fallback.file
            : "";
        const matchedBefore = (shotKey && beforeByKey.get(shotKey)) || fallbackFile;
        return matchedBefore ? { ...rest, beforeFile: matchedBefore } : rest;
      }),
    };
  });
}

export function isDisabledControlMeta({
  tagName = "",
  disabled = false,
  ariaDisabled = "",
  pointerEvents = "",
  inlineCursor = "",
  inlineOpacity = "",
  ancestorDisabled = false,
} = {}) {
  if (ancestorDisabled || disabled || ariaDisabled === "true" || pointerEvents === "none") {
    return true;
  }
  if (
    String(tagName || "").toLowerCase() === "button" &&
    inlineCursor === "default" &&
    inlineOpacity !== "" &&
    inlineOpacity != null &&
    Number.isFinite(Number(inlineOpacity)) &&
    Number(inlineOpacity) <= 0.5
  ) {
    return true;
  }
  return false;
}

const PLAYWRIGHT_ENGINE_RE = /^(?:text|role|label|placeholder|alt|title|test-id|data-testid|xpath)=/i;

/** Escape Tailwind `.` and `/` class tokens (e.g. `py-2.5`, `w-1/2`) inside CSS selectors. */
export function normalizeCssSelector(rawSelector) {
  const s = String(rawSelector || "").trim();
  if (!s || PLAYWRIGHT_ENGINE_RE.test(s)) return s;
  let out = "";
  let quote = "";
  let attrDepth = 0;
  let inClass = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    const next = s[i + 1] || "";
    if (quote) {
      if (ch === "\\" && i + 1 < s.length) {
        out += ch + next;
        i++;
      } else {
        if (ch === quote) quote = "";
        out += ch;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      inClass = false;
      quote = ch;
      out += ch;
      continue;
    }
    if (ch === "[") {
      inClass = false;
      attrDepth++;
      out += ch;
      continue;
    }
    if (ch === "]" && attrDepth > 0) {
      attrDepth--;
      out += ch;
      continue;
    }
    if (attrDepth > 0) {
      out += ch;
      continue;
    }
    if (inClass) {
      if (ch === "\\" && i + 1 < s.length) {
        out += ch + next;
        i++;
        continue;
      }
      if (/[A-Za-z0-9_-]/.test(ch)) {
        out += ch;
        continue;
      }
      if (ch === "." && /[0-9]/.test(next)) {
        out += "\\.";
        continue;
      }
      if (ch === "/" && /[0-9A-Za-z_-]/.test(next)) {
        out += "\\/";
        continue;
      }
      if (ch === "." && /[A-Za-z_-]/.test(next)) {
        out += ".";
        continue;
      }
      inClass = false;
      out += ch;
      continue;
    }
    if (ch === "." && /[A-Za-z_-]/.test(next)) {
      inClass = true;
    }
    out += ch;
  }
  return out;
}

/** Extract visible-text query from `step.text` or `:has-text(...)` inside `target`. */
export function extractSelectorTextQuery(target = "", stepText = "") {
  const direct = String(stepText || "").replace(/\s+/g, " ").trim();
  if (direct) return direct;
  const m = /:has-text\(\s*(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)'|([^)]+?))\s*\)/i.exec(String(target || ""));
  if (!m) return "";
  const raw = m[1] ?? m[2] ?? m[3] ?? "";
  return raw.replace(/\\(.)/g, "$1").replace(/\s+/g, " ").trim();
}

/** Pick the innermost (non-ancestor) clickable candidate when filtering by text. */
export function pickBestCandidateIndex(candidates = [], { queryText = "", preferClickable = false } = {}) {
  if (!Array.isArray(candidates) || candidates.length === 0) return -1;
  const normQuery = String(queryText || "").replace(/\s+/g, " ").trim();
  if (!normQuery) return candidates[0].index;

  const activeSet = new Set(candidates.map((c) => c.index));
  const filtered = candidates.filter((c) => !(c.ancestorOf || []).some((j) => j !== c.index && activeSet.has(j)));
  const leaves = filtered.length > 0 ? filtered : candidates;

  const ranked = [...leaves].sort((a, b) => {
    if (preferClickable) {
      const clickDiff = (a.isClickable ? 0 : 1) - (b.isClickable ? 0 : 1);
      if (clickDiff !== 0) return clickDiff;
    }
    const ta = String(a.text || "").replace(/\s+/g, " ").trim();
    const tb = String(b.text || "").replace(/\s+/g, " ").trim();
    const rankText = (t) => (t === normQuery ? 0 : t.startsWith(normQuery) ? 1 : t.includes(normQuery) ? 2 : 3);
    const exactDiff = rankText(ta) - rankText(tb);
    if (exactDiff !== 0) return exactDiff;
    const lenDiff = ta.length - tb.length;
    if (lenDiff !== 0) return lenDiff;
    return a.index - b.index;
  });
  return ranked[0].index;
}

const FALLBACK_BODY_TEXT_SELECTOR = "body *:not(script):not(style):not(noscript):not(template)";

/** Collect visibility, disabled state, parent-chain ancestry, and clickability for matched nodes. */
export function inspectMatchedElementsInPage(els = []) {
  const list = Array.isArray(els) ? els : [];
  const ancestorOfByIndex = list.map(() => []);
  const indexByElement = new Map(list.map((node, index) => [node, index]));
  list.forEach((node, childIndex) => {
    for (let parent = node?.parentElement; parent; parent = parent.parentElement) {
      const parentIndex = indexByElement.get(parent);
      if (parentIndex !== undefined) ancestorOfByIndex[parentIndex].push(childIndex);
    }
  });
  const isGreyButton = (btn) => {
    if (!btn || btn.tagName?.toLowerCase() !== "button") return false;
    const op = btn.style?.opacity ?? "";
    return btn.style?.cursor === "default" && op !== "" && Number.isFinite(Number(op)) && Number(op) <= 0.5;
  };
  const isElemDisabled = (el, s) => {
    if (Boolean(el.disabled) || el.getAttribute?.("aria-disabled") === "true" || s.pointerEvents === "none" || isGreyButton(el)) {
      return true;
    }
    const ancBtn = el.closest?.("button");
    if (ancBtn && (Boolean(ancBtn.disabled) || ancBtn.getAttribute?.("aria-disabled") === "true" || isGreyButton(ancBtn))) {
      return true;
    }
    return Boolean(el.closest?.("fieldset[disabled], [aria-disabled='true']"));
  };
  return list.map((el, idx) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    const shown = r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none" && Number(s.opacity) !== 0;
    const isClickable =
      s.cursor === "pointer" ||
      Boolean(
        el.closest?.(
          "button, a, label, summary, .cursor-pointer, [role='button'], [role='tab'], [role='switch'], [role='menuitem'], [role='option'], [role='checkbox'], [role='radio']"
        )
      );
    return {
      shown,
      disabled: isElemDisabled(el, s),
      ancestorOf: ancestorOfByIndex[idx],
      isClickable,
      text: (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim(),
    };
  });
}

/** Resolve whether a `scroll` step targets a viewport edge, DOM element, or wheel delta. */
export function resolveScrollTargetMode(step = {}) {
  const toVal = String(step?.to || "").trim();
  const targetVal = String(step?.target || "").trim();
  const textVal = String(step?.text || "").trim();
  const hasDy = step?.dy !== undefined && step?.dy !== null && step?.dy !== "";
  if (/^(top|bottom)$/i.test(toVal)) {
    return { mode: "edge", edge: toVal.toLowerCase() };
  }
  if (!toVal && !textVal && !hasDy && /^(top|bottom)$/i.test(targetVal)) {
    return { mode: "edge", edge: targetVal.toLowerCase() };
  }
  if (toVal) {
    return {
      mode: "into-view",
      selector: toVal,
      text: textVal,
      fallbackText: textVal ? "" : toVal,
    };
  }
  if (textVal && !hasDy) {
    return {
      mode: "into-view",
      selector: targetVal || FALLBACK_BODY_TEXT_SELECTOR,
      text: textVal,
      fallbackText: "",
    };
  }
  return { mode: "wheel" };
}

export function buildRetryPlanPrompt(previousErrors = []) {
  const errLines = (previousErrors || []).map((e) => `- ${e}`).join("\n");
  return (
    `Previous recording attempt ended with unrecovered errors:\n${errLines || "- unknown error"}\n\n` +
    `Re-plan a clean walkthrough JSON from scratch using ONLY visible, enabled controls from the live DOM outlines. ` +
    `Never target controls marked [disabled] or selectors that failed above.`
  );
}

export function formatPreviewDbContext(seedState) {
  const dbs = Array.isArray(seedState?.previewDbs) ? seedState.previewDbs : [];
  if (!dbs.length) return "";
  const lines = dbs.slice(0, 12).map((d) => {
    const mod = String(d.module || "unknown");
    const genome = d.genome ? ` (${d.genome})` : "";
    const rel = String(d.path || "");
    const note = d.note ? ` — ${String(d.note)}` : "";
    return `- [${mod}${genome}] ${rel}${note}`;
  });
  return (
    "=== seeded mini preview databases (for UI parameter/selector visibility; NOT full GB-scale computation) ===\n" +
    lines.join("\n")
  );
}

export function shouldFailRecording(manifest) {
  if (!manifest || manifest.leak) return true;
  if (Array.isArray(manifest.errors) && manifest.errors.length > 0) return true;
  return false;
}

export async function executePlanWithRetry({ runAttempt, maxAttempts = 2, onRetry = null }) {
  const total = Math.max(1, Number(maxAttempts) || 1);
  let lastRes = null;
  for (let attempt = 1; attempt <= total; attempt++) {
    const res = await runAttempt(attempt, lastRes);
    lastRes = res;
    if (res?.leak || !(Array.isArray(res?.errors) && res.errors.length > 0)) {
      return { ...res, attempts: attempt };
    }
    if (attempt < total) {
      await onRetry?.(attempt, total, res.errors);
    }
  }
  return { ...lastRes, attempts: total };
}

export const GUIDE = `You plan a concise screen recording of scCloud v2, a single-cell RNA-seq web platform rendered in Chromium at ${VIEW.width}x${VIEW.height}.
The app is running live inside a 7-container stack against real data seeded by seed.mjs:
- Logged in as admin ("PBMC 免疫亚群演示分析", built from r-engine/data/datasets/demo-test-subset/demo_subset.rds: 1,000 human PBMC cells across 2 samples).
- Real Phase 1 (QC -> Normalize -> Reduce -> Cluster -> Annotate) and Phase 2 (Differential Markers) finished on the live R engine, so UMAP plots, cluster tables, cell annotations, and markers charts are real computed outputs.
The UI language is ${LOCALE}.

Named places ("start" of a scene):
- analysis: /dashboard/analysis with the completed PBMC PipelineView open (sidebar steps 1 数据预处理与标准化, 2 降维与聚类, 3 细胞注释, 4 差异基因, ...).
- analysis-form: /dashboard/analysis with PipelineForm open and demo_subset.rds sample row loaded.
- datasets: /dashboard/datasets (built-in dataset catalog).
- convert: /dashboard/convert (multi-sample merge).
- settings: /dashboard/settings.
- admin: /dashboard/admin (user & quota management).
- landing: /?guest=1 (public login/landing page).

Rules:
1. Plan ONLY from the PR diff and live DOM outlines. If the PR title/body claims UI changes not present in the diff, note that in "mismatch".
2. Use CSS selectors matching the live outlines (or elements revealed after clicking a step/tab/button). Custom dropdowns (MultiSelectDropdown) render a trigger <button> and <button> option items when opened (never <input type="checkbox">). Never click anything matching /退出|登出|删除|清空|注销/.
3. Keep it focused: 1-3 scenes, <= 12 steps per scene. Take "shot" at key states before and after interactions; consecutive scenes with the same "start" stay in the live SPA page without reloading so in-memory React/session state persists.
4. For PipelineView changes: completed steps (1-4: 数据预处理与标准化, 降维与聚类, 细胞注释, 差异基因) can be clicked directly in the left sidebar. NEVER click inactive/greyed sidebar steps marked [disabled] (steps 5-10 when unexecuted). To inspect or configure Phase2ParamPage (enrich, cellchat, wgcna, monocle, infercnv, scenic), start at "analysis", click the top button "重新配置后续分析", and then click the module card header div.cursor-pointer matching the target label (not <button>), e.g. { "do": "click", "target": "div.cursor-pointer", "text": "转录因子调控分析" }. After expanding a module near the bottom of the page, scroll down slightly (e.g. { "do": "scroll", "dy": 260 }) before taking the shot so expanded parameter inputs are clearly visible.
5. Captions and scene titles say only what action is being taken or what area to look at (e.g. "首次打开「单簇特征分布图」标签页", "点击「生成表达特征图」后的结果区"), never what the result is or should be — the reviewer judges correctness from the picture, and the sandbox may differ from what you expect; never name anything the diff does not add.
6. Reply with JSON only:
{
  "ui_change": true,
  "summary": "1-2 Chinese sentences on what the diff changes in the UI (never claim it is verified)",
  "mismatch": "",
  "unseen": "",
  "scenes": [
    {
      "title": "short neutral Chinese scene title (where/action, never outcome)",
      "start": "analysis",
      "steps": [
        { "do": "click", "target": "button", "text": "差异基因", "caption": "切换到差异基因步骤" },
        { "do": "hover", "target": "...", "caption": "..." },
        { "do": "type", "target": "...", "value": "...", "caption": "..." },
        { "do": "select", "target": "select", "value": "...", "caption": "..." },
        { "do": "scroll", "to": "bottom", "caption": "... (or dy: 320, or CSS selector / visible text)" },
        { "do": "wait", "ms": 800 },
        { "do": "shot", "name": "kebab-case-name", "caption": "Chinese: what action was taken or what area to look at (never claim the expected outcome)", "target": "optional css selector" }
      ]
    }
  ]
}`;

export async function recordMain() {
  const OUT = ensureSafeOutDir(process.env.OUT_DIR || "ui-preview-out");
  const BASE = (process.env.BASE_URL || "http://127.0.0.1:18080").replace(/\/$/, "");
  const diff = await fs.readFile(process.env.DIFF_FILE || "/dev/null", "utf8").catch(() => "");
  const body = await fs.readFile(process.env.PR_BODY_FILE || "/dev/null", "utf8").catch(() => "");
  const seedState = process.env.SEED_STATE_FILE
    ? JSON.parse(await fs.readFile(process.env.SEED_STATE_FILE, "utf8").catch(() => "null"))
    : null;

  const manifest = {
    summary: "",
    mismatch: "",
    unseen: "",
    comparison: false,
    scenes: [],
    video: null,
    webp: null,
    poster: null,
    durationSec: 0,
    tokenUsage: null,
    repaired: [],
    errors: [],
    leak: false,
    skipped: null,
  };
  const usageTracker = createTokenUsageTracker();

  await fs.mkdir(OUT, { recursive: true });
  if (seedState?.pipelineError) {
    manifest.errors.push(seedState.pipelineError);
    await fs.writeFile(path.join(OUT, "manifest.json"), JSON.stringify(manifest, null, 2), "utf8");
    throw new Error(`seed warm-up failed: ${seedState.pipelineError}`);
  }

  const { chromium } = await import("playwright");

  const needles = buildSecretNeedles({
    secretsEnv: process.env.SECRETS || "",
    apiKey: resolveLlmConfig().apiKey,
    auth: seedState?.auth,
  });

  const beforeBaseUrl = await probeBeforeBaseUrl(process.env.BASE_BEFORE_URL || "", BASE);
  const compareMode = Boolean(beforeBaseUrl);
  if (compareMode) {
    log("before/after comparison enabled against base:", beforeBaseUrl);
  }

  const browser = await chromium.launch({ headless: true }).catch(() =>
    chromium.launch({ headless: true, channel: "chrome" })
  );

  const urlFor = (baseUrl, where) => {
    const rel = VIEWS[where] || VIEWS.analysis;
    return `${baseUrl}${rel}`;
  };

  async function installAuthInitScript(context, defaultAnalysisMode = "analysis") {
    await context.addInitScript(
      ({ auth, project, uploadedFile, pipelineId, mode }) => {
        if (window.location.search.includes("guest=1")) return;
        if (auth?.access_token) {
          localStorage.setItem("access_token", auth.access_token);
          localStorage.setItem("refresh_token", auth.refresh_token || "");
          localStorage.setItem("username", auth.username || "admin");
          localStorage.setItem("role", auth.role || "admin");
          localStorage.setItem("is_guest", "false");
        }
        if (project && !sessionStorage.getItem("sccloud_analysis_state")) {
          sessionStorage.setItem(
            "sccloud_analysis_state",
            JSON.stringify({
              project,
              uploadedFiles: uploadedFile ? [uploadedFile] : [],
              uploadedFile: uploadedFile || null,
              sampleGroups: {},
              activePipelineId: mode === "analysis-form" ? null : pipelineId || null,
            })
          );
        }
      },
      {
        auth: seedState?.auth || null,
        project: seedState?.project || null,
        uploadedFile: seedState?.uploadedFile || null,
        pipelineId: seedState?.pipelineId || null,
        mode: defaultAnalysisMode,
      }
    );
  }

  async function setAnalysisMode(page, mode) {
    if (!seedState?.project) return;
    await page.evaluate(
      ({ project, uploadedFile, pipelineId, modeName }) => {
        sessionStorage.setItem(
          "sccloud_analysis_state",
          JSON.stringify({
            project,
            uploadedFiles: uploadedFile ? [uploadedFile] : [],
            uploadedFile: uploadedFile || null,
            sampleGroups: {},
            activePipelineId: modeName === "analysis-form" ? null : pipelineId || null,
          })
        );
      },
      {
        project: seedState.project,
        uploadedFile: seedState.uploadedFile || null,
        pipelineId: seedState.pipelineId || null,
        modeName: mode,
      }
    ).catch(() => {});
  }

  async function settle(page) {
    await page.waitForLoadState("load").catch(() => {});
    await page
      .waitForFunction(
        () =>
          document.querySelector("main, header, h1, form") &&
          !/加载 Pipeline 状态中|加载中\.\.\./.test(document.body?.innerText || ""),
        null,
        { timeout: 12000 }
      )
      .catch(() => {});
    await sleep(900);
  }

  async function checkLeak(page, where) {
    if (!needles.length) return;
    const text = await page
      .evaluate(
        () =>
          (document.documentElement?.innerText || "") +
          "\n" +
          [...document.querySelectorAll("input, textarea")].map((e) => e.value).join("\n")
      )
      .catch(() => "");
    const hits = scanTextForSecrets(text, needles);
    if (hits.length) {
      manifest.leak = true;
      throw new Error(`secret detected on screen (${where}); aborting preview`);
    }
  }

  async function glide(page, mouseState, x, y) {
    const d = Math.hypot(x - mouseState.x, y - mouseState.y);
    const ms = Math.min(800, Math.max(220, d));
    const n = Math.max(8, Math.round(ms / 16));
    const from = { x: mouseState.x, y: mouseState.y };
    for (let i = 1; i <= n; i++) {
      const t = i / n;
      const e = t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2;
      const bend = Math.sin(Math.PI * t) * Math.min(36, d * 0.08);
      const nx = from.x + (x - from.x) * e - ((y - from.y) / (d || 1)) * bend;
      const ny = from.y + (y - from.y) * e + ((x - from.x) / (d || 1)) * bend;
      await page.mouse.move(nx, ny);
      await sleep(16);
    }
    mouseState.x = x;
    mouseState.y = y;
  }

  async function locate(page, step) {
    if (!step.target) throw new Error(`${step.do} needs a target`);
    const selector = normalizeCssSelector(step.target);
    let loc = page.locator(selector);
    if (step.text) loc = loc.filter({ hasText: step.text });
    const n = await loc.count();
    if (n === 0) {
      throw new Error(`nothing visible matches ${step.target}${step.text ? ` with "${step.text}"` : ""} (0 total)`);
    }
    const checkDisabled = ["click", "type", "select"].includes(step.do);
    const domMeta = await loc.evaluateAll(inspectMatchedElementsInPage).catch(() => null);

    let sawDisabled = false;
    if (Array.isArray(domMeta) && domMeta.length > 0) {
      const candidates = [];
      for (let i = 0; i < Math.min(n, domMeta.length); i++) {
        const meta = domMeta[i];
        if (!meta?.shown) continue;
        if (checkDisabled && meta.disabled) {
          sawDisabled = true;
          continue;
        }
        candidates.push({ index: i, ...meta });
      }
      const queryText = extractSelectorTextQuery(step.target, step.text);
      const remaining = [...candidates];
      while (remaining.length > 0) {
        const chosenIdx = pickBestCandidateIndex(remaining, { queryText, preferClickable: step.do === "click" });
        const one = loc.nth(chosenIdx);
        if (await one.isVisible().catch(() => false)) {
          return one;
        }
        const pos = remaining.findIndex((c) => c.index === chosenIdx);
        if (pos === -1) break;
        remaining.splice(pos, 1);
      }
    } else {
      for (let i = 0; i < n; i++) {
        const one = loc.nth(i);
        if (await one.isVisible().catch(() => false)) {
          return one;
        }
      }
    }
    if (sawDisabled) {
      throw new Error(
        `matching ${step.target}${step.text ? ` with "${step.text}"` : ""} is disabled/inactive; use an enabled control instead`
      );
    }
    throw new Error(`nothing visible matches ${step.target}${step.text ? ` with "${step.text}"` : ""} (${n} total)`);
  }

  async function pointAt(page, mouseState, loc) {
    await loc.scrollIntoViewIfNeeded().catch(() => {});
    await sleep(180);
    const b = await loc.boundingBox();
    if (!b) throw new Error("element has no bounding box");
    await glide(page, mouseState, b.x + Math.min(b.width / 2, 70), b.y + b.height / 2);
    return b;
  }

  const caption = (page, text) => page.evaluate((t) => window.__uiPreviewCaption?.(t), text || "").catch(() => {});
  let shotN = 0;

  async function runStep(page, mouseState, step, scene, opts = {}) {
    const { isBefore = false, fileSuffix = "", shotKey = "", shotSeq = 0 } = opts;
    if (step.caption) await caption(page, step.caption);
    let result = {};
    switch (step.do) {
      case "click": {
        const loc = await locate(page, step);
        const label =
          ((await loc.innerText().catch(() => "")) || "") +
          " " +
          ((await loc.getAttribute("title").catch(() => "")) || "");
        if (FORBIDDEN.test(label)) throw new Error(`refused dangerous click: "${label.trim().slice(0, 40)}"`);
        await pointAt(page, mouseState, loc);
        await sleep(160);
        await page.mouse.down();
        await sleep(90);
        await page.mouse.up();
        await sleep(750);
        await waitIdleAfterAction(page);
        break;
      }
      case "hover": {
        await pointAt(page, mouseState, await locate(page, step));
        await sleep(850);
        break;
      }
      case "type": {
        const loc = await locate(page, step);
        await pointAt(page, mouseState, loc);
        await page.mouse.down();
        await sleep(80);
        await page.mouse.up();
        await loc.fill("");
        await page.keyboard.type(String(step.value ?? ""), { delay: 65 });
        await sleep(600);
        break;
      }
      case "select": {
        const loc = await locate(page, step);
        await pointAt(page, mouseState, loc);
        await loc.selectOption(String(step.value ?? ""));
        await sleep(700);
        break;
      }
      case "press": {
        await page.keyboard.press(step.key || "Escape");
        await sleep(500);
        break;
      }
      case "scroll": {
        const scrollPlan = resolveScrollTargetMode(step);
        if (scrollPlan.mode === "edge") {
          await page.evaluate((edge) => {
            const toBottom = edge === "bottom";
            window.scrollTo({ top: toBottom ? document.documentElement.scrollHeight : 0, behavior: "instant" });
            for (const el of document.querySelectorAll("main, div, section")) {
              const s = window.getComputedStyle(el);
              if (/auto|scroll|overlay/.test(s.overflowY) && el.scrollHeight > el.clientHeight + 1) {
                el.scrollTop = toBottom ? el.scrollHeight : 0;
              }
            }
          }, scrollPlan.edge);
          await sleep(500);
          break;
        }
        if (scrollPlan.mode === "into-view") {
          let loc;
          try {
            loc = await locate(page, { ...step, do: "scroll", target: scrollPlan.selector, text: scrollPlan.text });
          } catch (err) {
            if (!scrollPlan.fallbackText) throw err;
            loc = await locate(page, { do: "scroll", target: FALLBACK_BODY_TEXT_SELECTOR, text: scrollPlan.fallbackText });
          }
          await loc.scrollIntoViewIfNeeded().catch(() => {});
          await sleep(450);
          break;
        }
        if (step.target) await pointAt(page, mouseState, await locate(page, step));
        await page.mouse.wheel(0, step.dy ?? 420);
        await sleep(650);
        break;
      }
      case "wait": {
        await sleep(Math.min(step.ms ?? 800, 4000));
        break;
      }
      case "shot": {
        const loc = step.target ? await locate(page, step).catch(() => null) : null;
        if (loc) await loc.scrollIntoViewIfNeeded().catch(() => {});
        await sleep(250);
        await checkLeak(page, `${isBefore ? "before-replay " : ""}before ${step.name}`);
        const seq = isBefore && shotSeq > 0 ? shotSeq : ++shotN;
        const slug = (step.name || "shot").replace(/[^a-z0-9-]/gi, "-").slice(0, 40);
        const file = `${String(seq).padStart(2, "0")}-${slug}${fileSuffix}.png`;
        await page.evaluate(() => document.querySelector("[data-ui-preview]")?.style.setProperty("visibility", "hidden"));
        let clip;
        try {
          if (loc) {
            const b = await loc.boundingBox();
            if (b) {
              const w = Math.min(VIEW.width, Math.max(600, b.width + 48));
              const h = Math.min(VIEW.height, Math.max(360, b.height + 48));
              const x = Math.min(VIEW.width - w, Math.max(0, b.x + b.width / 2 - w / 2));
              const y = Math.min(VIEW.height - h, Math.max(0, b.y + b.height / 2 - h / 2));
              clip = { x, y, width: w, height: h };
            }
          }
          if (!clip && isBefore && step.fallbackClip) {
            clip = step.fallbackClip;
          }
          await page.screenshot({ path: path.join(OUT, file), clip });
        } finally {
          await page.evaluate(() => document.querySelector("[data-ui-preview]")?.style.removeProperty("visibility"));
        }
        scene.shots.push({
          shotKey,
          file,
          caption: step.caption || step.name || "",
          width: 2 * (clip?.width ?? VIEW.width),
        });
        result = { clip, seq };
        break;
      }
      default:
        throw new Error(`unknown step action: ${step.do}`);
    }
    if (step.do !== "shot") await checkLeak(page, `${isBefore ? "before-replay " : ""}after ${step.do}`);
    return result;
  }

  async function go(page, baseUrl, mouseState, where, current) {
    if (current && current === where) {
      await page.evaluate(([x, y]) => window.__uiPreviewAt?.(x, y), [mouseState.x, mouseState.y]);
      return;
    }
    if (current && (where === "analysis" || where === "analysis-form")) {
      await setAnalysisMode(page, where);
    }
    if (current && current !== "landing" && where !== "landing" && where !== "analysis-form" && current !== "analysis-form") {
      const navText = { analysis: "分析流程", datasets: "数据集", convert: "多样本整合", settings: "设置", admin: "用户管理" }[where];
      if (navText) {
        const navLink = page.locator("header nav a").filter({ hasText: navText }).first();
        if (await navLink.isVisible().catch(() => false)) {
          await pointAt(page, mouseState, navLink);
          await page.mouse.down();
          await sleep(90);
          await page.mouse.up();
          await settle(page);
          return;
        }
      }
    }
    await page.goto(urlFor(baseUrl, where));
    await settle(page);
    await page.evaluate(([x, y]) => window.__uiPreviewAt?.(x, y), [mouseState.x, mouseState.y]);
  }

  async function installNetworkSandbox(context) {
    await context.route("**/*", (route) => {
      if (isAllowedBrowserUrl(route.request().url())) {
        return route.continue();
      }
      return route.abort("blockedbyclient");
    });
  }

  // Phase 1: collect live DOM outlines across views.
  const ctxOpts = { viewport: VIEW, deviceScaleFactor: 2, locale: LOCALE, colorScheme: "light" };
  const inspectCtx = await browser.newContext(ctxOpts);
  await installNetworkSandbox(inspectCtx);
  await installAuthInitScript(inspectCtx, "analysis");
  const lp = await inspectCtx.newPage();
  const outlines = {};
  const scanViews = ["analysis", "analysis-form", "datasets", "convert"];
  if (/src\/app\/(page|login|register|components\/AuthModal)/.test(diff)) scanViews.push("landing");
  if (/src\/app\/dashboard\/admin/.test(diff)) scanViews.push("admin");
  if (/src\/app\/dashboard\/settings/.test(diff)) scanViews.push("settings");

  for (const where of scanViews) {
    try {
      await setAnalysisMode(lp, where === "analysis-form" ? "analysis-form" : "analysis");
      await lp.goto(urlFor(BASE, where));
      await settle(lp);
      outlines[where] = await lp.evaluate(outlineInPage);
    } catch (err) {
      outlines[where] = `(failed to load: ${err.message})`;
    }
  }
  await inspectCtx.close();

  // Phase 2 & 3: plan walkthrough scenes + record PR ("after") walkthrough with retry on failure.
  const srcCtx = await extractCodeContext(diff, process.env.SRC_DIR);
  const previewDbCtx = formatPreviewDbContext(seedState);
  const ask = [
    { role: "system", content: GUIDE },
    {
      role: "user",
      content:
        `PR title: ${process.env.PR_TITLE || ""}\n\n` +
        `PR description:\n${body.slice(0, 6000)}\n\n` +
        `Diff${diff.length > 120000 ? " (truncated)" : ""}:\n${diff.slice(0, 120000)}\n\n` +
        Object.entries(outlines)
          .map(([k, v]) => `=== outline: ${k} ===\n${v}`)
          .join("\n\n") +
        (previewDbCtx ? `\n\n${previewDbCtx}` : "") +
        (srcCtx ? `\n\n=== changed frontend source ===\n${srcCtx}` : ""),
    },
  ];

  const cleanOutArtifacts = async () => {
    for (const f of await fs.readdir(OUT).catch(() => [])) {
      await fs.rm(path.join(OUT, f), { recursive: true, force: true });
    }
  };

  const maxRecordAttempts = process.env.PLAN_FILE
    ? 1
    : Math.max(1, Number(process.env.RECORD_MAX_ATTEMPTS || 2) || 2);

  const runRecordingAttempt = async (attempt, prevAttempt) => {
    await cleanOutArtifacts();
    shotN = 0;

    const attemptErrors = [];
    const attemptRepaired = [];
    const messages = [...ask];
    if (attempt > 1 && prevAttempt) {
      if (prevAttempt.plan) {
        messages.push({ role: "assistant", content: JSON.stringify(prevAttempt.plan) });
      }
      messages.push({ role: "user", content: buildRetryPlanPrompt(prevAttempt.errors) });
    }

    let plan = null;
    try {
      plan = process.env.PLAN_FILE
        ? JSON.parse(await fs.readFile(process.env.PLAN_FILE, "utf8"))
        : await callLlmJson(messages, { usageTracker, label: `plan-attempt-${attempt}` });
    } catch (err) {
      attemptErrors.push(`plan: ${err.message}`);
      plan = null;
    }

    let skippedReason = null;
    if (!plan) {
      skippedReason = "no plan";
    } else if (plan.ui_change === false || !plan.scenes?.length) {
      skippedReason = "no visible UI change found in the diff";
      plan.scenes = [];
    }

    const attemptSummary = plan?.summary || "";
    const attemptMismatch = plan?.mismatch || "";
    const attemptUnseen = plan?.unseen || "";
    log(`plan summary (attempt ${attempt}/${maxRecordAttempts}):`, attemptSummary || skippedReason || "(none)");

    const afterScenes = [];
    const replayScenes = [];
    let afterVideoPath = null;
    let interactive = false;
    let lead = 0;

    if (plan?.scenes?.length) {
      const rec = await browser.newContext({ ...ctxOpts, recordVideo: { dir: path.join(OUT, "raw"), size: VIEW } });
      try {
        await installNetworkSandbox(rec);
        await installAuthInitScript(rec, plan.scenes[0]?.start || "analysis");
        if (compareMode) {
          await rec.addInitScript((b) => {
            window.__UI_PREVIEW_BADGE = b;
          }, { text: "修改后 · 当前 PR", tone: "after" });
        }
        await rec.addInitScript({ path: path.join(here, "cursor.js") });
        const page = await rec.newPage();

        const afterMouse = { x: VIEW.width / 2, y: VIEW.height / 2 };
        const began = Date.now();
        let at = null;
        let totalRepairs = 0;

        const plannedScenes = plan.scenes.slice(0, 4);
        for (let sceneIdx = 0; sceneIdx < plannedScenes.length; sceneIdx++) {
          const s = plannedScenes[sceneIdx];
          const scene = { title: s.title || "", shots: [] };
          const replayScene = { title: s.title || "", start: s.start || "analysis", opened: false, executedSteps: [] };
          afterScenes.push(scene);
          replayScenes.push(replayScene);
          try {
            await caption(page, scene.title);
            await go(page, BASE, afterMouse, s.start || "analysis", at);
            if (!at) lead = Math.max(0, (Date.now() - began) / 1000 - 0.4);
            at = s.start || "analysis";
            replayScene.opened = true;
          } catch (err) {
            attemptErrors.push(`${scene.title}: open ${s.start}: ${err.message}`);
            if (manifest.leak) break;
            continue;
          }

          let steps = (s.steps || []).slice(0, 20);
          let sceneRepairs = 0;
          for (let i = 0; i < steps.length; i++) {
            const step = steps[i];
            if (["click", "hover", "type", "select", "press", "scroll"].includes(step.do)) interactive = true;
            const t0 = Date.now();
            const shotKey = step.do === "shot" ? `${sceneIdx}:${scene.shots.length}` : "";
            try {
              const res = await runStep(page, afterMouse, step, scene, {
                isBefore: false,
                fileSuffix: compareMode ? "-after" : "",
                shotKey,
              });
              replayScene.executedSteps.push({
                ...step,
                elapsedMs: Date.now() - t0,
                ...(step.do === "shot"
                  ? { shotKey, shotSeq: res.seq, fallbackClip: res.clip || null }
                  : {}),
              });
            } catch (err) {
              if (manifest.leak) break;
              const msg = err.message.split("\n")[0];
              const errLabel = `${scene.title} · ${step.do} ${step.target || step.name || ""}: ${msg}`;
              log("step failed:", msg);
              let repaired = false;
              if (sceneRepairs < 4 && totalRepairs < 10 && resolveLlmConfig().apiKey) {
                sceneRepairs++;
                totalRepairs++;
                try {
                  const currentOutline = await page.evaluate(outlineInPage);
                  const fix = await callLlmJson([
                    ...messages,
                    { role: "assistant", content: JSON.stringify(plan) },
                    {
                      role: "user",
                      content: buildRepairPrompt({
                        sceneTitle: scene.title,
                        errorMessage: msg,
                        remainingSteps: steps.slice(i),
                        currentOutline,
                      }),
                    },
                  ], {
                    usageTracker,
                    label: `repair-attempt-${attempt}-s${sceneIdx + 1}-r${sceneRepairs}`,
                  });
                  if (Array.isArray(fix.steps) && fix.steps.length > 0) {
                    steps = mergeRepairedSteps(steps.slice(0, i + 1), steps.slice(i + 1), fix.steps);
                    attemptRepaired.push(errLabel);
                    repaired = true;
                    log("repaired scene with", fix.steps.length, "replacement steps");
                  }
                } catch (err2) {
                  attemptErrors.push(`repair: ${err2.message}`);
                }
              }
              if (!repaired) {
                attemptErrors.push(errLabel);
                // Abort scene on unrecoverable interactive step so later shots never capture un-clicked views.
                if (step.do !== "shot") break;
              }
            }
          }
          if (manifest.leak) break;
          await caption(page, "");
          await sleep(500);
        }

        afterVideoPath = await page.video().path().catch(() => null);
      } finally {
        await rec.close().catch(() => {});
      }
    }

    return {
      plan,
      summary: attemptSummary,
      mismatch: attemptMismatch,
      unseen: attemptUnseen,
      skipped: skippedReason,
      afterScenes,
      replayScenes,
      repaired: attemptRepaired,
      errors: attemptErrors,
      leak: manifest.leak,
      afterVideoPath,
      interactive,
      lead,
    };
  };

  const finalAttempt = await executePlanWithRetry({
    runAttempt: runRecordingAttempt,
    maxAttempts: maxRecordAttempts,
    onRetry: (attempt, total, errs) =>
      log(`recording attempt ${attempt}/${total} ended with ${errs.length} error(s); retrying fresh walkthrough ...`),
  });

  manifest.summary = finalAttempt.summary;
  manifest.mismatch = finalAttempt.mismatch;
  manifest.unseen = finalAttempt.unseen;
  manifest.skipped = finalAttempt.skipped;
  manifest.repaired = finalAttempt.repaired;
  manifest.errors = finalAttempt.errors;
  manifest.leak = Boolean(finalAttempt.leak);

  const writeRecordingOutputs = async () => {
    manifest.tokenUsage = usageTracker.summary();
    await fs.writeFile(path.join(OUT, "manifest.json"), JSON.stringify(manifest, null, 2), "utf8");
    if (process.env.GITHUB_STEP_SUMMARY) {
      await fs
        .appendFile(
          process.env.GITHUB_STEP_SUMMARY,
          `### UI Preview Recorder Token Usage\n\n${usageTracker.formatMarkdown()}\n`,
          "utf8"
        )
        .catch(() => {});
    }
  };

  if (shouldFailRecording(manifest)) {
    await cleanOutArtifacts();
    manifest.comparison = false;
    manifest.scenes = [];
    manifest.video = null;
    manifest.webp = null;
    manifest.poster = null;
    manifest.durationSec = 0;
    await browser.close();
    await writeRecordingOutputs();
    log("done:", JSON.stringify({ comparison: false, shots: 0, video: null, leak: manifest.leak, errors: manifest.errors.length }));
    throw new Error(`UI preview failed: ${manifest.leak ? "secret leak detected" : manifest.errors.join("; ")}`);
  }

  // Phase 4: replay finalized walkthrough on base ("before") gateway and composite media.
  if (finalAttempt.plan?.scenes?.length) {
    const { afterScenes, replayScenes, afterVideoPath, interactive, lead } = finalAttempt;
    const hasRecordedContent = !manifest.leak && (interactive || finalAttempt.plan.scenes.length > 1 || afterScenes.some((sc) => sc.shots.length));
    const hasReplayWork = !manifest.leak && replayScenes.some((sc) => sc.opened && sc.executedSteps.length);
    const beforeScenes = [];
    let beforeVideoPath = null;
    let beforeLead = 0;

    if (compareMode && hasRecordedContent && hasReplayWork) {
      log("replaying finalized walkthrough on base (before) gateway:", beforeBaseUrl);
      const recBefore = await browser.newContext({ ...ctxOpts, recordVideo: { dir: path.join(OUT, "raw-before"), size: VIEW } });
      try {
        await installNetworkSandbox(recBefore);
        await installAuthInitScript(recBefore, replayScenes[0]?.start || "analysis");
        await recBefore.addInitScript((b) => {
          window.__UI_PREVIEW_BADGE = b;
        }, { text: "修改前 · 主干", tone: "before" });
        await recBefore.addInitScript({ path: path.join(here, "cursor.js") });
        const pageBefore = await recBefore.newPage();

        const beforeMouse = { x: VIEW.width / 2, y: VIEW.height / 2 };
        const beforeBegan = Date.now();
        let beforeAt = null;

        for (const rs of replayScenes) {
          const bScene = { title: rs.title, shots: [] };
          beforeScenes.push(bScene);
          if (!rs.opened || !rs.executedSteps.length) continue;
          try {
            await caption(pageBefore, bScene.title);
            await go(pageBefore, beforeBaseUrl, beforeMouse, rs.start || "analysis", beforeAt);
            if (!beforeAt) beforeLead = Math.max(0, (Date.now() - beforeBegan) / 1000 - 0.4);
            beforeAt = rs.start || "analysis";
          } catch (err) {
            if (manifest.leak) break;
            log("before replay open skipped:", err.message.split("\n")[0]);
            continue;
          }

          for (const step of rs.executedSteps) {
            const st0 = Date.now();
            try {
              await runStep(pageBefore, beforeMouse, step, bScene, {
                isBefore: true,
                fileSuffix: "-before",
                shotKey: step.shotKey || "",
                shotSeq: step.shotSeq || 0,
              });
            } catch (err) {
              if (manifest.leak) break;
              log("before replay step soft-skipped:", step.do, step.target || step.name || "", err.message.split("\n")[0]);
            }
            if (manifest.leak) break;
            const elapsed = Date.now() - st0;
            if (step.elapsedMs && elapsed < step.elapsedMs) {
              await sleep(Math.min(2200, step.elapsedMs - elapsed));
            }
          }
          if (manifest.leak) break;
          await caption(pageBefore, "");
          await sleep(500);
        }

        beforeVideoPath = await pageBefore.video().path().catch(() => null);
      } finally {
        await recBefore.close().catch(() => {});
      }
    }

    if (shouldFailRecording(manifest)) {
      await cleanOutArtifacts();
      manifest.comparison = false;
      manifest.scenes = [];
      manifest.video = null;
      manifest.webp = null;
      manifest.poster = null;
      manifest.durationSec = 0;
      await browser.close();
      await writeRecordingOutputs();
      log("done:", JSON.stringify({ comparison: false, shots: 0, video: null, leak: manifest.leak, errors: manifest.errors.length }));
      throw new Error(`UI preview failed: ${manifest.leak ? "secret leak detected" : manifest.errors.join("; ")}`);
    }

    manifest.scenes = compareMode ? pairBeforeAfterShots(afterScenes, beforeScenes) : stripShotKeys(afterScenes);

    const hasBeforeVideo =
      compareMode &&
      beforeVideoPath &&
      (await fs.stat(beforeVideoPath).then((st) => st.size > 0, () => false));
    const hasAfterVideo =
      afterVideoPath &&
      (await fs.stat(afterVideoPath).then((st) => st.size > 0, () => false));

    if (!manifest.leak && hasRecordedContent && hasAfterVideo) {
      const mp4Path = path.join(OUT, "preview.mp4");
      let usedComparisonVideo = false;
      if (hasBeforeVideo) {
        execFileSync(
          "ffmpeg",
          buildSideBySideFfmpegArgs({
            beforeVideoPath,
            beforeLeadSec: beforeLead,
            afterVideoPath,
            afterLeadSec: lead,
            outMp4Path: mp4Path,
          })
        );
        usedComparisonVideo = true;
      } else {
        execFileSync("ffmpeg", [
          "-y",
          "-loglevel",
          "error",
          "-ss",
          lead.toFixed(2),
          "-i",
          afterVideoPath,
          "-c:v",
          "libx264",
          "-preset",
          "medium",
          "-crf",
          "20",
          "-pix_fmt",
          "yuv420p",
          "-movflags",
          "+faststart",
          "-r",
          "30",
          mp4Path,
        ]);
      }
      manifest.comparison = usedComparisonVideo;
      manifest.video = "preview.mp4";
      try {
        const durRaw = execFileSync("ffprobe", [
          "-v",
          "error",
          "-show_entries",
          "format=duration",
          "-of",
          "csv=p=0",
          mp4Path,
        ])
          .toString()
          .trim();
        manifest.durationSec = Math.max(1, Math.round(parseFloat(durRaw) || 1));
      } catch {
        manifest.durationSec = 0;
      }

      // Generate lightweight animated WebP fallback for instant PR preview before Pages builds.
      try {
        const webpPath = path.join(OUT, "preview.webp");
        const webpVf = usedComparisonVideo ? "fps=10,scale=1280:-2:flags=lanczos" : "fps=10,scale=960:-1:flags=lanczos";
        execFileSync("ffmpeg", [
          "-y",
          "-loglevel",
          "error",
          "-i",
          mp4Path,
          "-vf",
          webpVf,
          "-loop",
          "0",
          "-q:v",
          "68",
          webpPath,
        ]);
        const stat = await fs.stat(webpPath);
        if (stat.size <= 8 * 1024 * 1024) {
          manifest.webp = "preview.webp";
        } else {
          await fs.rm(webpPath, { force: true });
        }
      } catch (err) {
        log("animated webp generation skipped:", err.message);
      }

      manifest.poster = await renderPoster(browser, OUT, manifest.durationSec, usedComparisonVideo);
    }
    await fs.rm(path.join(OUT, "raw"), { recursive: true, force: true });
    await fs.rm(path.join(OUT, "raw-before"), { recursive: true, force: true });
  }

  await browser.close();
  await writeRecordingOutputs();
  log("done:", JSON.stringify({ comparison: manifest.comparison, shots: manifest.scenes.reduce((n, s) => n + s.shots.length, 0), video: manifest.video, leak: manifest.leak, errors: manifest.errors.length }));
}

async function renderPoster(browser, outDir, durationSec, isComparison = false) {
  const framePath = path.join(outDir, "frame.png");
  const mp4Path = path.join(outDir, "preview.mp4");
  const seek = durationSec > 0 ? Math.min(durationSec / 3, 6) : 1;
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-ss", String(seek), "-i", mp4Path, "-frames:v", "1", framePath]);
  const b64 = (await fs.readFile(framePath)).toString("base64");
  const posterView = isComparison ? { width: 1440, height: 450 } : VIEW;
  const label = isComparison ? `播放前后对比录屏 · ${durationSec || 1} 秒` : `播放录屏 · ${durationSec || 1} 秒`;
  const p = await browser.newPage({ viewport: posterView, deviceScaleFactor: 1 });
  await p.setContent(
    `<body style="margin:0;background:url(data:image/png;base64,${b64}) center/cover;height:100vh;display:grid;place-items:center">
      <div style="position:absolute;inset:0;background:rgba(0,0,0,.26)"></div>
      <div style="position:relative;display:flex;align-items:center;gap:16px;padding:20px 32px 20px 24px;border-radius:999px;background:rgba(20,17,15,.82);color:#fff;font:600 28px -apple-system,'Segoe UI','Noto Sans CJK SC',sans-serif;box-shadow:0 12px 32px rgba(0,0,0,.4)">
        <svg width="42" height="42" viewBox="0 0 24 24"><circle cx="12" cy="12" r="12" fill="#fff"/><path d="M9.5 7.5v9l7-4.5z" fill="#111"/></svg>
        ${label}
      </div></body>`
  );
  await p.screenshot({ path: path.join(outDir, "poster.png") });
  await p.close();
  await fs.rm(framePath, { force: true });
  return "poster.png";
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  recordMain().catch((err) => {
    console.error("[ui-preview:record] fatal:", err);
    process.exit(1);
  });
}
