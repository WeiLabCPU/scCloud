"""Contract and unit tests for the 3-stage PR UI preview pipeline."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ui-preview.yml"
UI_PREVIEW_DIR = REPO_ROOT / ".github" / "ui-preview"
PUBLISH_MJS = UI_PREVIEW_DIR / "publish.mjs"
RECORD_MJS = UI_PREVIEW_DIR / "record.mjs"
SEED_MJS = UI_PREVIEW_DIR / "seed.mjs"
RUN_SH = UI_PREVIEW_DIR / "run.sh"


def _run_node(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(REPO_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        check=True,
    )


class UiPreviewWorkflowContractTest(unittest.TestCase):
    def test_workflow_three_job_isolation_and_no_shell_interpolation(self) -> None:
        raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        workflow = yaml.safe_load(raw_text)
        triggers = workflow.get("on", workflow.get(True))
        self.assertIn("pull_request_target", triggers)
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(workflow.get("permissions"), {})
        self.assertIn("noop-", str(workflow.get("concurrency", {}).get("group", "")))

        jobs = workflow.get("jobs", {})
        self.assertEqual(set(jobs.keys()), {"detect", "record", "publish"})

        detect_steps = jobs["detect"]["steps"]
        publish_steps = jobs["publish"]["steps"]
        for job_name, steps in (("detect", detect_steps), ("publish", publish_steps)):
            for step in steps:
                uses = step.get("uses", "")
                if uses.startswith("actions/checkout@"):
                    with_cfg = step.get("with", {})
                    self.assertIn(
                        "default_branch",
                        str(with_cfg.get("ref", "")),
                        f"{job_name} checkout must pin trusted default_branch",
                    )
                    self.assertIs(
                        with_cfg.get("persist-credentials"),
                        False,
                        f"{job_name} checkout must set persist-credentials: false",
                    )

        record_job = jobs["record"]
        self.assertEqual(
            record_job.get("permissions"),
            {"contents": "read"},
            "record job must hold ONLY contents: read (zero repo/PR write permissions)",
        )
        self.assertEqual(record_job.get("environment"), "ui-preview")
        self.assertNotIn("toJSON(secrets)", raw_text)
        record_checkouts = [s for s in record_job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(len(record_checkouts), 2)
        self.assertEqual(record_checkouts[0]["with"].get("path"), "harness")
        self.assertIn("default_branch", str(record_checkouts[0]["with"].get("ref", "")))
        self.assertIs(record_checkouts[0]["with"].get("persist-credentials"), False)
        harness_sparse = str(record_checkouts[0]["with"].get("sparse-checkout", ""))
        for required_sparse in (
            ".github/ui-preview",
            "frontend",
            "nginx",
            "start.sh",
            "scripts/setup-wizard.sh",
            "scripts/sccloud-ops.sh",
            ".env.example",
        ):
            self.assertIn(required_sparse, harness_sparse)
        self.assertEqual(record_checkouts[1]["with"].get("path"), "pr")
        self.assertEqual(record_checkouts[1]["with"].get("ref"), "${{ needs.detect.outputs.sha }}")
        self.assertIs(record_checkouts[1]["with"].get("persist-credentials"), False)
        self.assertIs(record_checkouts[1]["with"].get("allow-unsafe-pr-checkout"), True)

        boot_step = next(
            (s for s in record_job["steps"] if s.get("name") == "Boot 7-container PR stack & warm up real dataset"),
            None,
        )
        self.assertIsNotNone(boot_step)
        self.assertIn("BASE_SRC_DIR", boot_step.get("env", {}))

        record_step = next(
            (s for s in record_job["steps"] if s.get("name") == "Plan & record Playwright UI walkthrough"),
            None,
        )
        self.assertIsNotNone(record_step)
        self.assertEqual(record_step.get("env", {}).get("BASE_BEFORE_URL"), "http://127.0.0.1:18081")

        # Untrusted PR metadata must NEVER be interpolated directly into run: scripts,
        # and secrets.* inside record must ONLY be passed to trusted record.mjs (not run.sh).
        for job_name, job_cfg in jobs.items():
            for step in job_cfg.get("steps", []):
                run_body = step.get("run", "")
                if run_body:
                    self.assertIsNone(
                        re.search(r"\$\{\{\s*github\.event\.pull_request\.", run_body),
                        f"unsafe pull_request interpolation inside {job_name} run script",
                    )
                if job_name == "record":
                    env_vals = " ".join(str(v) for v in (step.get("env") or {}).values())
                    if "secrets." in env_vals:
                        self.assertEqual(
                            run_body.strip(),
                            "node harness/.github/ui-preview/record.mjs",
                            "only trusted record.mjs may receive secrets in record job",
                        )

        install_step = next(
            (s for s in record_job["steps"] if s.get("name") == "Install Playwright Chromium & ffmpeg"),
            None,
        )
        self.assertIsNotNone(install_step)
        install_lines = [line.strip() for line in install_step["run"].splitlines() if line.strip()]
        self.assertIn("npx --prefix harness/.github/ui-preview playwright install ffmpeg", install_lines)
        self.assertNotIn("--with-deps", install_step["run"])


@unittest.skipUnless(shutil.which("node") is not None, "Node.js required for ui-preview JS helpers")
class UiPreviewNodeHelpersTest(unittest.TestCase):
    def test_publish_helpers_detect_and_xss_escape(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import {{
  BEGIN_MARKER,
  END_MARKER,
  buildGitAuthEnv,
  detectCmd,
  extractReferencedPreviewShas,
  formatTokenUsageSummaryMd,
  isPreviewableFile,
  replacePreviewBlock,
  renderPlayerHtml,
  renderPrSection,
}} from {json.dumps(PUBLISH_MJS.resolve().as_uri())};

assert.equal(isPreviewableFile("frontend/src/app/dashboard/analysis/page.tsx"), true);
assert.equal(isPreviewableFile("nginx/nginx.bridge.conf"), true);
assert.equal(isPreviewableFile(".github/ui-preview/record.mjs"), false);
assert.equal(isPreviewableFile(".github/workflows/ui-preview.yml"), false);
assert.equal(isPreviewableFile("frontend/src/app/lib/foo.test.ts"), false);
assert.equal(isPreviewableFile("docs/code-standards.md"), false);
assert.equal(isPreviewableFile("backend/app/main.py"), false);

const appended = replacePreviewBlock("PR 说明原文\\n", "内容A");
assert.ok(appended.startsWith("PR 说明原文\\n\\n" + BEGIN_MARKER));
assert.ok(appended.includes("内容A"));
assert.ok(appended.endsWith(END_MARKER));

const updated = replacePreviewBlock("前言\\n" + appended + "\\n尾部", "内容B");
assert.ok(!updated.includes("内容A"));
assert.ok(updated.includes("内容B"));
assert.ok(updated.endsWith("尾部"));

const html = renderPlayerHtml({{
  repo: "WeiLabCPU/scCloud",
  pr: 112,
  sha: "abcdef123456",
  manifest: {{
    summary: "<script>alert(1)</script>",
    errors: ["<img src=x onerror=alert(2)>"],
    video: "preview.mp4",
    poster: "poster.png",
    scenes: [{{ title: "差异基因<b>场景</b>", shots: [{{ file: "01.png", caption: "测试<svg>" }}] }}],
  }},
}});
assert.ok(html.includes('<p class="meta">commit abcdef1 · <a href="https://github.com/WeiLabCPU/scCloud/pull/112">返回 PR</a></p>'));
assert.ok(!html.includes("alert(1)"));
assert.ok(!html.includes("红线为鼠标轨迹"));
assert.ok(html.includes('poster="poster.png"></video></figure>'));
assert.ok(html.includes("&lt;img src=x onerror=alert(2)&gt;"));
assert.ok(html.includes("差异基因&lt;b&gt;场景&lt;/b&gt; · 测试&lt;svg&gt;"));

const mdFallback = renderPrSection({{
  repo: "WeiLabCPU/scCloud",
  pr: 112,
  sha: "abcdef123456",
  manifest: {{
    summary: "只展示手动选定结果 ![exfil](https://evil.example/leak.png) <script>bad</script>",
    mismatch: "none",
    errors: ["ERR [click](https://bad.invalid) <img src=x>"],
    video: "preview.mp4",
    webp: "preview.webp",
    poster: "poster.png",
    durationSec: 12,
    scenes: [{{ title: "差异基因", shots: [{{ file: "01.png", caption: "![shot](https://evil.example)" }}] }}],
  }},
  runURL: "https://github.com/WeiLabCPU/scCloud/actions/runs/1",
  pagesBase: null,
  pagesLive: false,
}});
assert.ok(mdFallback.includes("preview.webp?raw=true"));
assert.ok(mdFallback.includes("preview.mp4?raw=true"));
assert.ok(!mdFallback.includes("![exfil](https://"));
assert.ok(!mdFallback.includes("<script>bad</script>"));
assert.ok(!mdFallback.includes("· ![shot](https://"));
assert.ok(!mdFallback.includes("<img src=x>"));
assert.ok(mdFallback.includes("实跑/录制告警（1）"));

const mdPages = renderPrSection({{
  repo: "WeiLabCPU/scCloud",
  pr: 112,
  sha: "abcdef123456",
  manifest: {{
    summary: "MP4 播放器卡片",
    video: "preview.mp4",
    webp: "preview.webp",
    poster: "poster.png",
    durationSec: 58,
    scenes: [],
  }},
  runURL: "https://github.com/WeiLabCPU/scCloud/actions/runs/1",
  pagesBase: "https://weilabcpu.github.io/scCloud/",
  pagesLive: false,
}});
assert.ok(mdPages.includes("[![播放录屏](https://github.com/WeiLabCPU/scCloud/blob/ui-previews/pr-112/abcdef1/poster.png?raw=true)](https://weilabcpu.github.io/scCloud/pr-112/abcdef1/)"));
assert.ok(!mdPages.includes("preview.webp?raw=true"));

const cmpManifest = {{
  summary: "前后对比摘要",
  comparison: true,
  video: "preview.mp4",
  webp: "preview.webp",
  poster: "poster.png",
  durationSec: 25,
  scenes: [
    {{
      title: "差异基因",
      shots: [
        {{
          file: "01-tab-after.png",
          beforeFile: '01-tab-before"xss.png',
          caption: "图例 | 切换 <script>alert(3)</script>",
        }},
        {{
          file: "02-only-after.png",
          caption: "仅 PR 新增页面",
        }},
      ],
    }},
  ],
}};

const cmpHtml = renderPlayerHtml({{
  repo: "WeiLabCPU/scCloud",
  pr: 112,
  sha: "abcdef123456",
  manifest: cmpManifest,
}});
assert.ok(cmpHtml.includes("max-width:1360px"));
assert.ok(cmpHtml.includes('class="compare-grid"'));
assert.ok(cmpHtml.includes("修改前（主干）"));
assert.ok(cmpHtml.includes("修改后（当前 PR）"));
assert.ok(cmpHtml.includes('src="01-tab-before&quot;xss.png"'));
assert.ok(cmpHtml.includes('src="01-tab-after.png"'));
assert.ok(!cmpHtml.includes("<script>alert(3)</script>"));
assert.ok(cmpHtml.includes('src="02-only-after.png"'));

const cmpMdPages = renderPrSection({{
  repo: "WeiLabCPU/scCloud",
  pr: 112,
  sha: "abcdef123456",
  manifest: cmpManifest,
  runURL: "https://github.com/WeiLabCPU/scCloud/actions/runs/9",
  pagesBase: "https://weilabcpu.github.io/scCloud/",
  pagesLive: true,
}});
assert.ok(cmpMdPages.includes("前后状态对比截图（2 组）"));
assert.ok(cmpMdPages.includes("[![播放前后对比录屏]"));
assert.ok(cmpMdPages.includes("左：修改前主干 ｜ 右：修改后当前 PR"));
assert.ok(cmpMdPages.includes("<table>"));
assert.ok(cmpMdPages.includes("01-tab-before%22xss.png?raw=true"));
assert.ok(cmpMdPages.includes("01-tab-after.png?raw=true"));
assert.ok(!cmpMdPages.includes("<script>alert(3)</script>"));
assert.ok(cmpMdPages.includes("02-only-after.png?raw=true"));

const cmpMdNoVideo = renderPrSection({{
  repo: "WeiLabCPU/scCloud",
  pr: 112,
  sha: "abcdef123456",
  manifest: {{ comparison: true, scenes: cmpManifest.scenes }},
  runURL: "",
  pagesBase: null,
  pagesLive: false,
}});
assert.ok(cmpMdNoVideo.includes("<table>"));
assert.ok(cmpMdNoVideo.includes("01-tab-after.png?raw=true"));

const gitEnv = buildGitAuthEnv("ghs_secret_tok", {{ PATH: "/usr/bin" }});
assert.equal(gitEnv.GIT_TERMINAL_PROMPT, "0");
assert.equal(gitEnv.GIT_CONFIG_COUNT, "1");
assert.equal(gitEnv.GIT_CONFIG_KEY_0, "http.https://github.com/.extraheader");
assert.ok(gitEnv.GIT_CONFIG_VALUE_0.startsWith("AUTHORIZATION: basic "));
assert.ok(!gitEnv.GIT_CONFIG_VALUE_0.includes("ghs_secret_tok"));

const usageMd = formatTokenUsageSummaryMd({{
  calls: 2,
  reported_calls: 2,
  prompt_tokens: 1200,
  cached_tokens: 300,
  completion_tokens: 150,
  reasoning_tokens: 40,
  total_tokens: 1350,
  turns: [
    {{ label: "plan-attempt-1", model: "gpt-6-luna", prompt_tokens: 1000, cached_tokens: 200, completion_tokens: 120, reasoning_tokens: 30, total_tokens: 1120, has_usage: true }},
    {{ label: "repair-attempt-1", model: "gpt-6-luna", prompt_tokens: 200, cached_tokens: 100, completion_tokens: 30, reasoning_tokens: 10, total_tokens: 230, has_usage: true }},
  ],
}});
assert.ok(usageMd.includes("| Calls | Input (Prompt) |"));
assert.ok(usageMd.includes("1,200"));
assert.ok(usageMd.includes("1,350"));
assert.ok(usageMd.includes("plan-attempt-1"));
assert.equal(formatTokenUsageSummaryMd(null), "");
const refs112 = extractReferencedPreviewShas(mdPages, 112);
assert.deepEqual([...refs112], ["abcdef1"]);
const refsOther = extractReferencedPreviewShas("other pr-99/1234567/poster.png", 112);
assert.equal(refsOther.size, 0);

const tmpDetectDir = await fs.mkdtemp(path.join(os.tmpdir(), "ui-preview-detect-"));
try {{
  let mockPr = {{
    number: 151,
    state: "open",
    title: "chore: tweak ui-preview harness",
    body: "original body",
    labels: [],
    head: {{ sha: "1234567890abcdef", repo: {{ full_name: "WeiLabCPU/scCloud" }} }},
  }};
  let mockFiles = [".github/ui-preview/record.mjs", ".github/workflows/ui-preview.yml"];
  const patchCalls = [];
  const rawCalls = [];
  const mockApi = async (_repo, _token, apiPath, init = {{}}) => {{
    if (apiPath === "/repos/WeiLabCPU/scCloud/pulls/151" && (init.method || "GET") === "GET") {{
      return mockPr;
    }}
    if (apiPath.startsWith("/repos/WeiLabCPU/scCloud/pulls/151/files")) {{
      return mockFiles.map((filename) => ({{ filename }}));
    }}
    if (apiPath === "/repos/WeiLabCPU/scCloud/pulls/151" && init.method === "PATCH") {{
      const payload = JSON.parse(init.body);
      patchCalls.push(payload);
      mockPr = {{ ...mockPr, body: payload.body }};
      return mockPr;
    }}
    throw new Error(`unexpected detect api call: ${{init.method || "GET"}} ${{apiPath}}`);
  }};
  const mockRaw = async (_repo, _token, apiPath) => {{
    rawCalls.push(apiPath);
    return "diff --git a/x b/x\\n";
  }};

  const out1 = path.join(tmpDetectDir, "out-skip");
  const ghOut1 = path.join(tmpDetectDir, "gh-out-1.txt");
  const res1 = await detectCmd({{
    env: {{
      REPO: "WeiLabCPU/scCloud",
      GH_TOKEN: "tok",
      PR_NUMBER: "151",
      EVENT_NAME: "pull_request_target",
      EVENT_ACTION: "opened",
      OUT_DIR: out1,
      GITHUB_OUTPUT: ghOut1,
    }},
    ghApiImpl: mockApi,
    ghRawImpl: mockRaw,
  }});
  assert.equal(res1.run, false);
  assert.equal(rawCalls.length, 0);
  assert.equal(patchCalls.length, 0);
  assert.ok((await fs.readFile(ghOut1, "utf8")).includes("run=false\\n"));

  mockPr = {{ ...mockPr, labels: [{{ name: "ui-preview" }}] }};
  const out2 = path.join(tmpDetectDir, "out-labeled");
  const ghOut2 = path.join(tmpDetectDir, "gh-out-2.txt");
  const res2 = await detectCmd({{
    env: {{
      REPO: "WeiLabCPU/scCloud",
      GH_TOKEN: "tok",
      PR_NUMBER: "151",
      EVENT_NAME: "pull_request_target",
      EVENT_ACTION: "labeled",
      EVENT_LABEL: "ui-preview",
      OUT_DIR: out2,
      GITHUB_OUTPUT: ghOut2,
    }},
    ghApiImpl: mockApi,
    ghRawImpl: mockRaw,
  }});
  assert.equal(res2.run, true);
  assert.equal(rawCalls.length, 1);
  assert.equal(patchCalls.length, 1);
  assert.ok((await fs.readFile(ghOut2, "utf8")).includes("run=true\\n"));
  assert.ok((await fs.readFile(path.join(out2, "pr.diff"), "utf8")).includes("diff --git"));

  mockPr = {{ ...mockPr, labels: [], body: "frontend body" }};
  mockFiles = ["frontend/src/app/page.tsx"];
  const out3 = path.join(tmpDetectDir, "out-frontend");
  const ghOut3 = path.join(tmpDetectDir, "gh-out-3.txt");
  const res3 = await detectCmd({{
    env: {{
      REPO: "WeiLabCPU/scCloud",
      GH_TOKEN: "tok",
      PR_NUMBER: "151",
      EVENT_NAME: "pull_request_target",
      EVENT_ACTION: "opened",
      OUT_DIR: out3,
      GITHUB_OUTPUT: ghOut3,
    }},
    ghApiImpl: mockApi,
    ghRawImpl: mockRaw,
  }});
  assert.equal(res3.run, true);
  assert.ok((await fs.readFile(ghOut3, "utf8")).includes("run=true\\n"));

  // External fork PR touching frontend must NOT auto-run without maintainer ui-preview label.
  mockPr = {{
    ...mockPr,
    labels: [],
    head: {{ sha: "fedcba0987654321", repo: {{ full_name: "external-user/scCloud" }} }},
  }};
  const out4 = path.join(tmpDetectDir, "out-fork-blocked");
  const ghOut4 = path.join(tmpDetectDir, "gh-out-4.txt");
  const res4 = await detectCmd({{
    env: {{
      REPO: "WeiLabCPU/scCloud",
      GH_TOKEN: "tok",
      PR_NUMBER: "151",
      EVENT_NAME: "pull_request_target",
      EVENT_ACTION: "opened",
      OUT_DIR: out4,
      GITHUB_OUTPUT: ghOut4,
    }},
    ghApiImpl: mockApi,
    ghRawImpl: mockRaw,
  }});
  assert.equal(res4.run, false);
  assert.ok((await fs.readFile(ghOut4, "utf8")).includes("run=false\\n"));

  // Deleted/missing head.repo must fail closed too.
  mockPr = {{ ...mockPr, labels: [], head: {{ sha: "fedcba0987654321", repo: null }} }};
  const out5 = path.join(tmpDetectDir, "out-fork-null");
  const ghOut5 = path.join(tmpDetectDir, "gh-out-5.txt");
  const res5 = await detectCmd({{
    env: {{
      REPO: "WeiLabCPU/scCloud",
      GH_TOKEN: "tok",
      PR_NUMBER: "151",
      EVENT_NAME: "pull_request_target",
      EVENT_ACTION: "opened",
      OUT_DIR: out5,
      GITHUB_OUTPUT: ghOut5,
    }},
    ghApiImpl: mockApi,
    ghRawImpl: mockRaw,
  }});
  assert.equal(res5.run, false);
  assert.ok((await fs.readFile(ghOut5, "utf8")).includes("run=false\\n"));

  // External fork PR explicitly approved via maintainer-applied ui-preview label runs.
  mockPr = {{
    ...mockPr,
    labels: [{{ name: "ui-preview" }}],
    head: {{ sha: "fedcba0987654321", repo: {{ full_name: "external-user/scCloud" }} }},
  }};
  const out6 = path.join(tmpDetectDir, "out-fork-labeled");
  const ghOut6 = path.join(tmpDetectDir, "gh-out-6.txt");
  const res6 = await detectCmd({{
    env: {{
      REPO: "WeiLabCPU/scCloud",
      GH_TOKEN: "tok",
      PR_NUMBER: "151",
      EVENT_NAME: "pull_request_target",
      EVENT_ACTION: "labeled",
      EVENT_LABEL: "ui-preview",
      OUT_DIR: out6,
      GITHUB_OUTPUT: ghOut6,
    }},
    ghApiImpl: mockApi,
    ghRawImpl: mockRaw,
  }});
  assert.equal(res6.run, true);
  assert.ok((await fs.readFile(ghOut6, "utf8")).includes("run=true\\n"));
}} finally {{
  await fs.rm(tmpDetectDir, {{ recursive: true, force: true }});
}}
console.log("OK");
"""
        proc = _run_node(script)
        self.assertTrue(proc.stdout.strip().splitlines()[-1] == "OK")
        publish_src = PUBLISH_MJS.read_text(encoding="utf-8")
        self.assertNotIn("https://x-access-token:", publish_src)

    def test_push_media_orphan_retains_merged_prs_and_prunes_unmerged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ui-preview-orphan-") as tmp:
            root = Path(tmp)
            bare_repo = root / "bare.git"
            subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
            media_dir = root / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "summary": "ok",
                        "video": "preview.mp4",
                        "poster": "poster.png",
                        "scenes": [{"title": "S", "shots": [{"file": "01.png", "caption": "cap"}]}],
                    }
                ),
                encoding="utf-8",
            )
            for name in ("poster.png", "01.png", "preview.mp4"):
                (media_dir / name).write_bytes(b"fake-media-bytes")

            script = f"""
import assert from "node:assert/strict";
import {{ execFileSync }} from "node:child_process";
import {{ pushMediaOrphan }} from {json.dumps(PUBLISH_MJS.resolve().as_uri())};

const bareRepo = {json.dumps(str(bare_repo))};
const inDir = {json.dumps(str(media_dir))};
const prState = new Map([
  [130, {{ number: 130, state: "open", merged_at: null, body: "" }}],
  [141, {{ number: 141, state: "open", merged_at: null, body: "" }}],
  [142, {{ number: 142, state: "open", merged_at: null, body: "" }}],
]);
const forbidQueries = new Set();
let throwTransient146 = false;

const mockGhApi = async (_repo, _token, apiPath) => {{
  if (apiPath.startsWith("/repos/") && apiPath.includes("/pulls?state=open")) {{
    if (apiPath.includes("page=2")) return [];
    return [...prState.values()].filter((p) => p.state === "open");
  }}
  const m = /\\/pulls\\/(\\d+)$/.exec(apiPath);
  if (m) {{
    const num = Number(m[1]);
    if (forbidQueries.has(num)) {{
      throw new Error(`unexpected duplicate query for cached PR #${{num}}`);
    }}
    if (num === 146 && throwTransient146) {{
      throw new Error("GET /pulls/146: 500 internal error");
    }}
    return prState.get(num) || null;
  }}
  throw new Error(`unexpected api call: ${{apiPath}}`);
}};

const lsTree = () =>
  execFileSync("git", ["--git-dir", bareRepo, "ls-tree", "-r", "--name-only", "ui-previews"], {{
    encoding: "utf8",
  }})
    .trim()
    .split(/\\r?\\n/)
    .filter(Boolean);

// Phase 1: publish initial open PRs #130, #141, #142
for (const [num, sha] of [
  [130, "aaa1111000"],
  [141, "c043aed000"],
  [142, "deadbee000"],
]) {{
  await pushMediaOrphan({{
    repo: "WeiLabCPU/scCloud",
    token: "",
    pr: num,
    sha,
    inDir,
    remoteUrl: bareRepo,
    ghApiImpl: mockGhApi,
    maxMergedPrs: 2,
  }});
}}

// Phase 2: merge #130 & #141, close #142 unmerged, push 3 commits on open #146
prState.set(130, {{
  number: 130,
  state: "closed",
  merged_at: "2026-12-01T00:00:00Z",
  body: "![](https://github.com/WeiLabCPU/scCloud/blob/ui-previews/pr-130/aaa1111/poster.png?raw=true)",
}});
prState.set(141, {{
  number: 141,
  state: "closed",
  merged_at: "2026-12-03T10:37:45Z",
  body: "![](https://github.com/WeiLabCPU/scCloud/blob/ui-previews/pr-141/c043aed/poster.png?raw=true)",
}});
prState.set(142, {{ number: 142, state: "closed", merged_at: null, body: "" }});

prState.set(146, {{ number: 146, state: "open", merged_at: null, body: "" }});
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 146,
  sha: "b1d3641000",
  inDir,
  currentPrBody: "",
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 146,
  sha: "e8e66f4000",
  inDir,
  currentPrBody: "pr-146/b1d3641/poster.png",
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 146,
  sha: "f999999000",
  inDir,
  currentPrBody: "pr-146/e8e66f4/poster.png",
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});

const treeMid = new Set(lsTree());
assert.ok(treeMid.has("pr-141/c043aed/poster.png"));
assert.ok(treeMid.has("pr-141/.merged"));
assert.ok(treeMid.has("pr-130/aaa1111/poster.png"));
assert.ok(treeMid.has("pr-130/.merged"));
assert.ok(![...treeMid].some((f) => f.startsWith("pr-142/")));
assert.ok(![...treeMid].some((f) => f.startsWith("pr-146/b1d3641/")));
assert.ok(treeMid.has("pr-146/e8e66f4/poster.png"));
assert.ok(treeMid.has("pr-146/f999999/poster.png"));

// Phase 3: simulate transient 500 on /pulls/146; fail fast instead of deleting closed PRs
prState.set(146, {{
  number: 146,
  state: "closed",
  merged_at: "2026-12-04T00:00:00Z",
  body: "![](https://github.com/WeiLabCPU/scCloud/blob/ui-previews/pr-146/f999999/poster.png?raw=true)",
}});
prState.set(148, {{ number: 148, state: "open", merged_at: null, body: "" }});
throwTransient146 = true;
await assert.rejects(
  pushMediaOrphan({{
    repo: "WeiLabCPU/scCloud",
    token: "",
    pr: 148,
    sha: "1480000000",
    inDir,
    remoteUrl: bareRepo,
    ghApiImpl: mockGhApi,
    maxMergedPrs: 2,
  }}),
  /500 internal error/
);
throwTransient146 = false;
assert.ok(lsTree().includes("pr-146/f999999/poster.png"));

// Phase 4: merge #146, forbid re-querying #130/#141 (.merged cache + cap), publish open #148
forbidQueries.add(130);
forbidQueries.add(141);
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 148,
  sha: "1480000000",
  inDir,
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});

const treeEnd = new Set(lsTree());
assert.ok(treeEnd.has("pr-146/f999999/poster.png"));
assert.ok(treeEnd.has("pr-146/.merged"));
assert.ok(![...treeEnd].some((f) => f.startsWith("pr-146/e8e66f4/")));
assert.ok(treeEnd.has("pr-141/c043aed/poster.png"));
assert.ok(![...treeEnd].some((f) => f.startsWith("pr-130/")));
assert.ok(treeEnd.has("pr-148/1480000/poster.png"));

// Phase 5: merged PR with zero referenced preview URLs removes stale dir & spares quota
prState.set(147, {{ number: 147, state: "open", merged_at: null, body: "" }});
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 147,
  sha: "1470000000",
  inDir,
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});
prState.set(147, {{ number: 147, state: "closed", merged_at: "2026-12-04T01:00:00Z", body: "preview removed" }});
prState.set(149, {{ number: 149, state: "open", merged_at: null, body: "" }});
forbidQueries.add(146);
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 149,
  sha: "1490000000",
  inDir,
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});
const treeAfterEmptyMerged = new Set(lsTree());
assert.ok(![...treeAfterEmptyMerged].some((f) => f.startsWith("pr-147/")));
assert.ok(treeAfterEmptyMerged.has("pr-146/f999999/poster.png"));
assert.ok(treeAfterEmptyMerged.has("pr-141/c043aed/poster.png"));
assert.ok(treeAfterEmptyMerged.has("pr-149/1490000/poster.png"));

// Phase 6: out-of-order merge timestamps rank by merged_at, not PR number (#96 < #141 but merged newer)
prState.set(96, {{ number: 96, state: "open", merged_at: null, body: "" }});
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 96,
  sha: "0960000000",
  inDir,
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});
prState.set(96, {{
  number: 96,
  state: "closed",
  merged_at: "2026-12-05T00:00:00Z",
  body: "![](https://github.com/WeiLabCPU/scCloud/blob/ui-previews/pr-96/0960000/poster.png?raw=true)",
}});
prState.set(149, {{ number: 149, state: "closed", merged_at: null, body: "" }});
prState.set(150, {{ number: 150, state: "open", merged_at: null, body: "" }});
await pushMediaOrphan({{
  repo: "WeiLabCPU/scCloud",
  token: "",
  pr: 150,
  sha: "1500000000",
  inDir,
  remoteUrl: bareRepo,
  ghApiImpl: mockGhApi,
  maxMergedPrs: 2,
}});
const treeOutOfOrder = new Set(lsTree());
assert.ok(treeOutOfOrder.has("pr-96/0960000/poster.png"));
assert.ok(treeOutOfOrder.has("pr-96/.merged"));
assert.equal(
  JSON.parse(execFileSync("git", ["--git-dir", bareRepo, "show", "ui-previews:pr-96/.merged"], {{ encoding: "utf8" }})).merged_at,
  "2026-12-05T00:00:00Z"
);
assert.ok(treeOutOfOrder.has("pr-146/f999999/poster.png"));
assert.ok(![...treeOutOfOrder].some((f) => f.startsWith("pr-141/")));
assert.ok(![...treeOutOfOrder].some((f) => f.startsWith("pr-149/")));
assert.ok(treeOutOfOrder.has("pr-150/1500000/poster.png"));
console.log("OK");
"""
            proc = _run_node(script)
            self.assertEqual(proc.stdout.strip(), "OK")

    def test_seed_default_params_and_group_selection(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{ chooseDefaultGroupColumn, buildDefaultPipelineParams }} from {json.dumps(SEED_MJS.resolve().as_uri())};

assert.equal(chooseDefaultGroupColumn(["nCount_RNA", "percent.mt", "orig.ident", "Sample"]), "Sample");
assert.equal(chooseDefaultGroupColumn(["nCount_RNA", "CellType"]), "CellType");
assert.equal(chooseDefaultGroupColumn([]), "Sample");

const p = buildDefaultPipelineParams({{ rdsFilePath: "/data/projects/demo.rds", groupBy: "Sample" }});
assert.equal(p.qc.rds_file_path, "/data/projects/demo.rds");
assert.equal(p.reduce.group_by, "Sample");
assert.deepEqual(p.enabled_steps, ["markers"]);
console.log("OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_record_llm_client_protocol_headers_sse_and_leak_guard(self) -> None:
        captured: list[dict] = []

        class MockLlmHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if urlparse(self.path).path.endswith("/models"):
                    captured.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
                    payload = json.dumps({"data": [{"id": "minimax-m2.7"}, {"id": "gpt-6-luna"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append({"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body})
                if self.path.startswith("/strict/") and "stream_options" in body:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"Unknown parameter: stream_options"}}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n\n',
                    'data: {"choices":[{"delta":{"content":"```json\\n{\\"ui_change\\":true,"}}]}\n\n',
                    'data: {"choices":[{"delta":{"content":"\\"summary\\":\\"验证完成\\",\\"scenes\\":[]}\\n```"}}]}\n\n',
                    'data: {"choices":[],"usage":{"prompt_tokens":320,"completion_tokens":45,"total_tokens":365,"prompt_tokens_details":{"cached_tokens":80},"completion_tokens_details":{"reasoning_tokens":15}}}\n\n',
                    "data: [DONE]\n\n",
                ]
                for chunk in chunks:
                    self.wfile.write(chunk.encode("utf-8"))

            def log_message(self, format: str, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), MockLlmHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_port}/zen/go/v1"
            strict_base_url = f"http://127.0.0.1:{server.server_port}/strict"
            secret = "sk-test-secret-9876543210-zyx"
            b64_secret = base64.b64encode(secret.encode("utf-8")).decode("utf-8")
            script = f"""
import assert from "node:assert/strict";
import {{
  callLlmJson,
  buildSecretNeedles,
  createTokenUsageTracker,
  formatTokenUsageMarkdown,
  isAllowedBrowserUrl,
  scanTextForSecrets,
  resolveLlmConfig,
}} from {json.dumps(RECORD_MJS.resolve().as_uri())};

assert.equal(isAllowedBrowserUrl("http://127.0.0.1:18080/api/health"), true);
assert.equal(isAllowedBrowserUrl("ws://localhost:18080/ws"), true);
assert.equal(isAllowedBrowserUrl("data:image/png;base64,AAAA"), true);
assert.equal(isAllowedBrowserUrl("blob:http://127.0.0.1:18080/123"), true);
assert.equal(isAllowedBrowserUrl("https://evil.example/exfil"), false);
assert.equal(isAllowedBrowserUrl("https://fonts.googleapis.com/css2"), false);

const cfg = resolveLlmConfig({{ LLM_API_KEY: {json.dumps(secret)}, LLM_BASE_URL: {json.dumps(base_url)} }});
assert.equal(cfg.baseUrl, {json.dumps(base_url)});

const usageTracker = createTokenUsageTracker();
const result = await callLlmJson([{{ role: "user", content: "plan" }}], {{
  config: cfg,
  sessionId: "sess-uuid-001",
  usageTracker,
  label: "plan-attempt-1",
}});
assert.equal(result.ui_change, true);
assert.equal(result.summary, "验证完成");

const snap1 = usageTracker.summary();
assert.equal(snap1.calls, 1);
assert.equal(snap1.reported_calls, 1);
assert.equal(snap1.prompt_tokens, 320);
assert.equal(snap1.cached_tokens, 80);
assert.equal(snap1.completion_tokens, 45);
assert.equal(snap1.reasoning_tokens, 15);
assert.equal(snap1.total_tokens, 365);

const strictCfg = resolveLlmConfig({{ LLM_API_KEY: {json.dumps(secret)}, LLM_BASE_URL: {json.dumps(strict_base_url)} }});
const strictRes = await callLlmJson([{{ role: "user", content: "repair" }}], {{
  config: strictCfg,
  sessionId: "sess-uuid-001",
  usageTracker,
  label: "repair-attempt-1",
}});
assert.equal(strictRes.ui_change, true);

const snap2 = usageTracker.summary();
assert.equal(snap2.calls, 2);
assert.equal(snap2.reported_calls, 2);
assert.equal(snap2.prompt_tokens, 640);
assert.equal(snap2.cached_tokens, 160);
assert.equal(snap2.completion_tokens, 90);
assert.equal(snap2.reasoning_tokens, 30);
assert.equal(snap2.total_tokens, 730);
const renderedUsageMd = formatTokenUsageMarkdown(snap2);
assert.ok(renderedUsageMd.includes("Per-call breakdown (2)"));
assert.ok(renderedUsageMd.includes("plan-attempt-1"));
assert.ok(renderedUsageMd.includes("repair-attempt-1"));
assert.ok(renderedUsageMd.includes("640"));
assert.ok(renderedUsageMd.includes("730"));

const needles = buildSecretNeedles({{
  secretsEnv: JSON.stringify({{ LLM_API_KEY: {json.dumps(secret)}, SHORT: "abc" }}),
  apiKey: {json.dumps(secret)},
  auth: {{ access_token: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.fake-token-payload" }},
}});
assert.ok(scanTextForSecrets("rendered body without secrets", needles).length === 0);
assert.ok(scanTextForSecrets("leaked slice: " + {json.dumps(secret[:12])}, needles).length > 0);
assert.ok(scanTextForSecrets("leaked b64: " + {json.dumps(b64_secret)}, needles).length > 0);
assert.ok(scanTextForSecrets("leaked jwt: eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", needles).length > 0);
console.log("OK");
"""
            proc = _run_node(script)
            stdout_lines = proc.stdout.strip().splitlines()
            self.assertEqual(stdout_lines[-1], "OK")
            self.assertIn(
                "[ui-preview:record] llm-usage label=plan-attempt-1 model=gpt-6-luna prompt=320 cached=80 completion=45 reasoning=15 total=365",
                proc.stdout,
            )
            self.assertIn(
                "[ui-preview:record] llm-usage label=repair-attempt-1 model=gpt-6-luna prompt=320 cached=80 completion=45 reasoning=15 total=365",
                proc.stdout,
            )
        finally:
            server.shutdown()
            server.server_close()

        posts = [c for c in captured if c["method"] == "POST"]
        self.assertEqual(len(posts), 3)
        post = posts[0]
        lower_headers = {k.lower(): v for k, v in post["headers"].items()}
        self.assertEqual(lower_headers.get("x-opencode-session"), "sess-uuid-001")
        self.assertEqual(lower_headers.get("x-session-id"), "sess-uuid-001")
        self.assertEqual(lower_headers.get("authorization"), "Bearer sk-test-secret-9876543210-zyx")
        self.assertEqual(post["body"].get("model"), "gpt-6-luna")
        self.assertIs(post["body"].get("stream"), True)
        self.assertEqual(post["body"].get("stream_options"), {"include_usage": True})
        self.assertNotIn("temperature", post["body"])
        self.assertEqual(posts[1]["path"], "/strict/chat/completions")
        self.assertEqual(posts[1]["body"].get("stream_options"), {"include_usage": True})
        self.assertEqual(posts[2]["path"], "/strict/chat/completions")
        self.assertNotIn("stream_options", posts[2]["body"])

    def test_extract_code_context_hunks_and_component_imports(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ui-preview-ctx-") as tmp:
            root = Path(tmp)
            comp_dir = root / "frontend" / "src" / "app" / "components"
            comp_dir.mkdir(parents=True)

            rv_lines = [
                'import MultiSelectDropdown from "./MultiSelectDropdown";',
                'import UnusedHelper from "./UnusedHelper";',
                "",
                "export function ResultViewer({ activeTab }: { activeTab: number }) {",
            ]
            while len(rv_lines) < 200:
                rv_lines.append(f"// filler {len(rv_lines) + 1}")
            rv_lines.append('const UNRELATED_EARLY_MARKER = "early-noise-marker";')
            while len(rv_lines) < 1819:
                rv_lines.append(f"// padding {len(rv_lines) + 1}")
            rv_lines.append("  {activeTab === 3 && (")
            while len(rv_lines) < 1851:
                rv_lines.append(f"// tab3 filler {len(rv_lines) + 1}")
            rv_lines.extend([
                '    <MultiSelectDropdown label="Cluster 1" options={[]} selected={[]} />',
                '    <button type="button">进行分组差异分析</button>',
                "  )}",
                "}",
            ])
            while len(rv_lines) < 2200:
                rv_lines.append(f"// tail {len(rv_lines) + 1}")
            (comp_dir / "ResultViewer.tsx").write_text("\n".join(rv_lines), encoding="utf-8")

            ms_lines = [
                "export default function MultiSelectDropdown() {",
                '  return <button type="button">请选择分组</button>;',
                "}",
            ] + [f"// extra line {i}" for i in range(160)]
            (comp_dir / "MultiSelectDropdown.tsx").write_text("\n".join(ms_lines), encoding="utf-8")
            (comp_dir / "UnusedHelper.tsx").write_text('export const UNUSED = "should-not-inline";\n', encoding="utf-8")

            diff_text = "\n".join([
                "diff --git a/frontend/src/app/components/ResultViewer.tsx b/frontend/src/app/components/ResultViewer.tsx",
                "--- a/frontend/src/app/components/ResultViewer.tsx",
                "+++ b/frontend/src/app/components/ResultViewer.tsx",
                "@@ -1850,4 +1850,6 @@",
                '+    <MultiSelectDropdown label="Cluster 1" options={[]} selected={[]} />',
            ])

            script = f"""
import assert from "node:assert/strict";
import {{ extractCodeContext, outlineInPage }} from {json.dumps(RECORD_MJS.resolve().as_uri())};

const mkEl = (tagName, {{ childNodes = [], children = [] }} = {{}}) => ({{
  tagName,
  id: "",
  classList: [],
  attributes: [],
  childNodes,
  children,
  scrollHeight: 36,
  clientHeight: 36,
  hasAttribute: () => false,
  getAttribute: () => null,
  getBoundingClientRect: () => ({{ width: 180, height: 36, top: 20, bottom: 56 }}),
}});
const stepLabel = mkEl("DIV", {{
  childNodes: [
    {{ nodeType: 3, textContent: "4" }},
    {{ nodeType: 3, textContent: ". " }},
    {{ nodeType: 3, textContent: "差异基因" }},
  ],
}});
const stepButton = mkEl("BUTTON", {{ children: [stepLabel] }});
const body = mkEl("BODY", {{ children: [stepButton] }});
const prevWindow = globalThis.window;
const prevDocument = globalThis.document;
globalThis.window = {{
  innerHeight: 800,
  getComputedStyle: () => ({{ visibility: "visible", display: "block", opacity: "1", overflowY: "visible" }}),
}};
globalThis.document = {{ body }};
let outline = "";
try {{
  outline = outlineInPage();
}} finally {{
  if (prevWindow === undefined) delete globalThis.window;
  else globalThis.window = prevWindow;
  if (prevDocument === undefined) delete globalThis.document;
  else globalThis.document = prevDocument;
}}
assert.ok(outline.includes('div "4. 差异基因"'), `unexpected outline: ${{outline}}`);
assert.ok(!outline.includes("4 . 差异基因"), "outline inserted space between adjacent text nodes");

const ctx = await extractCodeContext({json.dumps(diff_text)}, {json.dumps(str(root))});
assert.ok(ctx.includes("进行分组差异分析"), "missing hunk body");
assert.ok(ctx.includes("activeTab === 3"), "missing tab anchor within 220 lines above hunk");
assert.ok(ctx.includes("MultiSelectDropdown.tsx (imported by frontend/src/app/components/ResultViewer.tsx)"), "missing imported component");
assert.ok(ctx.includes("请选择分组"), "missing imported component DOM control");
assert.ok(ctx.includes("more lines"), "imported component should be capped at 140 lines");
assert.ok(!ctx.includes("extra line 150"), "imported component exceeded 140-line cap");
assert.ok(!ctx.includes("early-noise-marker"), "unrelated early file lines leaked into hunk context");
assert.ok(!ctx.includes("should-not-inline"), "unreferenced import should not be inlined");
console.log("OK");
"""
            proc = _run_node(script)
            self.assertEqual(proc.stdout.strip(), "OK")

    def test_repair_prompt_and_merge_preserves_trailing_shots(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{ GUIDE, buildRepairPrompt, mergeRepairedSteps }} from {json.dumps(RECORD_MJS.resolve().as_uri())};

assert.ok(GUIDE.includes("never what the result is or should be"), "GUIDE missing neutral caption rule");
assert.ok(!GUIDE.includes("changes verified"), "GUIDE should not encourage claiming changes are verified");

const remaining = [
  {{ do: "click", target: "input[type=checkbox]" }},
  {{ do: "click", target: "button", text: "生成表达特征图" }},
  {{ do: "shot", name: "single-cluster-generated", caption: "单簇生成结果" }},
];
const prompt = buildRepairPrompt({{
  sceneTitle: "单簇特征图",
  errorMessage: "nothing visible matches input[type=checkbox]",
  remainingSteps: remaining,
  currentOutline: 'button "Cluster 0"',
}});
assert.ok(prompt.includes("single-cluster-generated"), "repair prompt omitted remaining shot");
assert.ok(prompt.includes("nothing visible matches input[type=checkbox]"), "repair prompt omitted errorMessage");
assert.ok(prompt.includes("never claiming the outcome"), "repair prompt omitted neutral caption reminder");

const executed = [{{ do: "click", target: "button", text: "差异基因" }}];
const remainingAfterFailed = remaining.slice(1);
const actionOnlyFix = [
  {{ do: "click", target: "button", text: "Cluster 0" }},
  {{ do: "click", target: "button", text: "生成表达特征图" }},
];
const mergedPreserved = mergeRepairedSteps(executed, remainingAfterFailed, actionOnlyFix);
assert.deepEqual(
  mergedPreserved.map((s) => s.name || s.text),
  ["差异基因", "Cluster 0", "生成表达特征图", "single-cluster-generated"]
);

const fullFixWithShot = [
  {{ do: "click", target: "button", text: "Cluster 0" }},
  {{ do: "shot", name: "custom-shot", caption: "自定义截图" }},
];
const mergedNoDup = mergeRepairedSteps(executed, remainingAfterFailed, fullFixWithShot);
assert.equal(mergedNoDup.filter((s) => s.do === "shot").length, 1);
assert.equal(mergedNoDup[2].name, "custom-shot");
console.log("OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_before_after_probe_pairing_and_ffmpeg_args(self) -> None:
        class MockGatewayHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok")
                else:
                    self.send_response(500)
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        class FailGatewayHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(503)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        ok_srv = HTTPServer(("127.0.0.1", 0), MockGatewayHandler)
        bad_srv = HTTPServer(("127.0.0.1", 0), FailGatewayHandler)
        t1 = threading.Thread(target=ok_srv.serve_forever, daemon=True)
        t2 = threading.Thread(target=bad_srv.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            ok_url = f"http://127.0.0.1:{ok_srv.server_port}/"
            bad_url = f"http://127.0.0.1:{bad_srv.server_port}"
            script = f"""
import assert from "node:assert/strict";
import {{
  probeBeforeBaseUrl,
  buildSideBySideFfmpegArgs,
  pairBeforeAfterShots,
  stripShotKeys,
}} from {json.dumps(RECORD_MJS.resolve().as_uri())};

assert.equal(await probeBeforeBaseUrl({json.dumps(ok_url)}, "http://127.0.0.1:18080"), {json.dumps(ok_url.rstrip('/'))});
assert.equal(await probeBeforeBaseUrl({json.dumps(ok_url)}, {json.dumps(ok_url.rstrip('/'))}), "");
assert.equal(await probeBeforeBaseUrl("https://evil.example/app", "http://127.0.0.1:18080"), "");
assert.equal(await probeBeforeBaseUrl({json.dumps(bad_url)}, "http://127.0.0.1:18080"), "");
assert.equal(await probeBeforeBaseUrl("http://127.0.0.1:1", "http://127.0.0.1:18080"), "");

const args = buildSideBySideFfmpegArgs({{
  beforeVideoPath: "/tmp/before.webm",
  beforeLeadSec: 1.25,
  afterVideoPath: "/tmp/after.webm",
  afterLeadSec: 2.5,
  outMp4Path: "/tmp/preview.mp4",
}});
const idxBefore = args.indexOf("/tmp/before.webm");
const idxAfter = args.indexOf("/tmp/after.webm");
assert.ok(idxBefore > 0 && idxAfter > idxBefore, "beforeVideoPath must be input #0 (left) before afterVideoPath");
assert.equal(args[args.indexOf("-ss") + 1], "1.25");
assert.equal(args[idxAfter - 2], "2.50");
const fc = args[args.indexOf("-filter_complex") + 1];
assert.ok(fc.includes("scale=958:600"));
assert.ok(fc.includes("pad=962:600"));
assert.ok(fc.includes("hstack=inputs=2:shortest=0"));
assert.ok(fc.includes("format=yuv420p"));

const paired = pairBeforeAfterShots(
  [
    {{
      title: "场景一",
      shots: [
        {{ shotKey: "0:0", file: "01-after.png", caption: "步骤A" }},
        {{ shotKey: "0:1", file: "02-after.png", caption: "仅PR" }},
      ],
    }},
  ],
  [
    {{
      title: "场景一",
      shots: [
        {{ shotKey: "0:0", file: "01-before.png", caption: "步骤A" }},
      ],
    }},
  ]
);
assert.equal(paired[0].shots[0].beforeFile, "01-before.png");
assert.equal("shotKey" in paired[0].shots[0], false);
assert.equal("beforeFile" in paired[0].shots[1], false);

const stripped = stripShotKeys([{{ title: "T", shots: [{{ shotKey: "0:0", file: "a.png" }}] }}]);
assert.equal("shotKey" in stripped[0].shots[0], false);
console.log("OK");
"""
            proc = _run_node(script)
            self.assertEqual(proc.stdout.strip(), "OK")
        finally:
            ok_srv.shutdown()
            ok_srv.server_close()
            bad_srv.shutdown()
            bad_srv.server_close()

    def test_seed_warmup_retry_and_fail_fast(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{
  ensurePipelineStopped,
  executeSingleWarmupAttempt,
  runWarmupPipelineWithRetry,
}} from {json.dumps(SEED_MJS.resolve().as_uri())};

let calls = 0;
let retries = 0;
const recovered = await runWarmupPipelineWithRetry({{
  maxAttempts: 2,
  retryDelayMs: 0,
  onRetry: () => {{ retries++; }},
  runAttempt: async () => {{
    calls++;
    if (calls === 1) {{
      return {{ pipelineId: "pipe-1", pipelineStatus: "failed", pipelineError: "Phase 1 实跑失败 (reduce)" }};
    }}
    return {{ pipelineId: "pipe-2", pipelineStatus: "completed", pipelineError: null }};
  }},
}});
assert.equal(calls, 2);
assert.equal(retries, 1);
assert.equal(recovered.pipelineId, "pipe-2");
assert.equal(recovered.pipelineStatus, "completed");
assert.equal(recovered.attempts, 2);

let failCalls = 0;
let caught = null;
try {{
  await runWarmupPipelineWithRetry({{
    maxAttempts: 2,
    retryDelayMs: 0,
    runAttempt: async () => {{
      failCalls++;
      if (failCalls === 1) throw new Error("network hiccup");
      return {{ pipelineId: "pipe-bad", pipelineStatus: "cancelled", pipelineError: "Phase 1 实跑失败 (qc)" }};
    }},
  }});
}} catch (err) {{
  caught = err;
}}
assert.ok(caught, "repeated warmup failures must throw instead of succeeding");
assert.equal(failCalls, 2);
assert.equal(caught.attempts, 2);
assert.equal(caught.pipelineId, "pipe-bad");
assert.equal(caught.pipelineStatus, "cancelled");
assert.ok(caught.message.includes("连续 2 次未成功"));

let runningCalls = 0;
let runningRetries = 0;
let runningCaught = null;
try {{
  await runWarmupPipelineWithRetry({{
    maxAttempts: 2,
    retryDelayMs: 0,
    onRetry: () => {{ runningRetries++; }},
    runAttempt: async () => {{
      runningCalls++;
      return {{ pipelineId: "pipe-running", pipelineStatus: "running", pipelineError: "timed out" }};
    }},
  }});
}} catch (err) {{
  runningCaught = err;
}}
assert.ok(runningCaught);
assert.equal(runningCalls, 1, "must not start a second pipeline while old pipeline is still running");
assert.equal(runningRetries, 0);
assert.equal(runningCaught.attempts, 1);
assert.equal(runningCaught.pipelineStatus, "running");

let nonRetryCalls = 0;
let nonRetryCaught = null;
try {{
  await runWarmupPipelineWithRetry({{
    maxAttempts: 2,
    retryDelayMs: 0,
    runAttempt: async () => {{
      nonRetryCalls++;
      const err = new Error("pipeline timed out");
      err.pipelineId = "pipe-timeout";
      err.pipelineStatus = "failed";
      err.retryable = false;
      throw err;
    }},
  }});
}} catch (err) {{
  nonRetryCaught = err;
}}
assert.ok(nonRetryCaught);
assert.equal(nonRetryCalls, 1);
assert.equal(nonRetryCaught.attempts, 1);

const cancelledRequests = [];
const stoppedRes = await ensurePipelineStopped(
  "http://127.0.0.1:18080",
  {{ Authorization: "Bearer tok" }},
  "pipe-cancel",
  {{
    maxChecks: 3,
    pollMs: 0,
    apiJsonFn: async (_base, apiPath, init = {{}}) => {{
      cancelledRequests.push(`${{init.method || "GET"}} ${{apiPath}}`);
      if (init.method === "POST") return {{ status: "cancelled" }};
      return {{ status: "cancelled" }};
    }},
  }}
);
assert.deepEqual(stoppedRes, {{ stopped: true, status: "cancelled" }});
assert.deepEqual(cancelledRequests, ["POST /api/pipeline/pipe-cancel/cancel", "GET /api/pipeline/pipe-cancel"]);

const stuckRes = await ensurePipelineStopped(
  "http://127.0.0.1:18080",
  {{ Authorization: "Bearer tok" }},
  "pipe-stuck",
  {{
    maxChecks: 2,
    pollMs: 0,
    sleepFn: async () => {{}},
    apiJsonFn: async (_base, _path, init = {{}}) => {{
      if (init.method === "POST") throw new Error("400");
      return {{ status: "running" }};
    }},
  }}
);
assert.deepEqual(stuckRes, {{ stopped: false, status: "running" }});

let createPostCalls = 0;
let createCaught = null;
try {{
  await runWarmupPipelineWithRetry({{
    maxAttempts: 2,
    retryDelayMs: 0,
    runAttempt: (attempt) =>
      executeSingleWarmupAttempt({{
        attempt,
        maxAttempts: 2,
        baseUrl: "http://127.0.0.1:18080",
        authHeaders: {{ Authorization: "Bearer tok" }},
        jsonHeaders: {{ Authorization: "Bearer tok", "Content-Type": "application/json" }},
        projectId: 1,
        rdsFilePath: "/data/projects/demo.rds",
        logFn: () => {{}},
        apiJsonFn: async (_base, apiPath, init = {{}}) => {{
          if (apiPath === "/api/pipeline" && init.method === "POST") {{
            createPostCalls++;
            throw new Error("socket hang up");
          }}
          throw new Error("unexpected api call");
        }},
      }}),
  }});
}} catch (err) {{
  createCaught = err;
}}
assert.ok(createCaught, "network failure after POST /api/pipeline must fail fast without retrying");
assert.equal(createPostCalls, 1, "indeterminate POST /api/pipeline failure must not issue a second POST");
assert.equal(createCaught.attempts, 1);

let recoveryPostCalls = 0;
let resumedPipe = "";
const recoveredFull = await runWarmupPipelineWithRetry({{
  maxAttempts: 2,
  retryDelayMs: 0,
  runAttempt: (attempt) =>
    executeSingleWarmupAttempt({{
      attempt,
      maxAttempts: 2,
      baseUrl: "http://127.0.0.1:18080",
      authHeaders: {{ Authorization: "Bearer tok" }},
      jsonHeaders: {{ Authorization: "Bearer tok", "Content-Type": "application/json" }},
      projectId: 1,
      rdsFilePath: "/data/projects/demo.rds",
      logFn: () => {{}},
      apiJsonFn: async (_base, apiPath) => {{
        if (apiPath === "/api/pipeline") {{
          recoveryPostCalls++;
          return {{ pipeline_id: recoveryPostCalls === 1 ? "pipe-a" : "pipe-b" }};
        }}
        if (apiPath === "/api/pipeline/pipe-b/resume") {{
          resumedPipe = "pipe-b";
          return {{ status: "running" }};
        }}
        throw new Error(`unexpected apiPath: ${{apiPath}}`);
      }},
      pollPipelineFn: async (_base, _headers, pid, targets) => {{
        if (pid === "pipe-a") {{
          return {{ status: "failed", error_step: "reduce", error_msg: "Non-finite" }};
        }}
        if (pid === "pipe-b" && targets.includes("paused")) {{
          return {{ status: "paused" }};
        }}
        return {{ status: "completed", tasks: [{{ id: "t1" }}] }};
      }},
    }}),
}});
assert.equal(recoveryPostCalls, 2);
assert.equal(resumedPipe, "pipe-b");
assert.equal(recoveredFull.pipelineId, "pipe-b");
assert.equal(recoveredFull.pipelineStatus, "completed");
assert.equal(recoveredFull.attempts, 2);
console.log("OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_disabled_control_detection_and_outline_markers(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{ GUIDE, isDisabledControlMeta, outlineInPage }} from {json.dumps(RECORD_MJS.resolve().as_uri())};

assert.equal(isDisabledControlMeta({{ tagName: "BUTTON", disabled: true }}), true);
assert.equal(isDisabledControlMeta({{ tagName: "BUTTON", ariaDisabled: "true" }}), true);
assert.equal(isDisabledControlMeta({{ tagName: "BUTTON", pointerEvents: "none" }}), true);
assert.equal(
  isDisabledControlMeta({{ tagName: "BUTTON", inlineCursor: "default", inlineOpacity: "0.5" }}),
  true
);
assert.equal(
  isDisabledControlMeta({{ tagName: "BUTTON", inlineCursor: "", inlineOpacity: "0.3" }}),
  false
);
assert.equal(
  isDisabledControlMeta({{ tagName: "DIV", inlineCursor: "default", inlineOpacity: "0.5" }}),
  false
);
assert.equal(
  isDisabledControlMeta({{ tagName: "DIV", ancestorDisabled: true }}),
  true
);

assert.ok(GUIDE.includes("重新配置后续分析"));
assert.ok(GUIDE.includes("[disabled]"));

const mkBtn = (text, {{ disabled = false, ariaDisabled = null, style = {{}}, computed = {{}} }} = {{}}) => ({{
  tagName: "BUTTON",
  id: "",
  classList: [],
  attributes: ariaDisabled ? [{{ name: "aria-disabled", value: ariaDisabled }}] : [],
  childNodes: [{{ nodeType: 3, textContent: text }}],
  children: [],
  disabled,
  style,
  scrollHeight: 36,
  clientHeight: 36,
  hasAttribute: () => false,
  getAttribute: (k) => (k === "aria-disabled" ? ariaDisabled : null),
  getBoundingClientRect: () => ({{ width: 180, height: 36, top: 20, bottom: 56 }}),
  _computed: {{ visibility: "visible", display: "block", opacity: "1", overflowY: "visible", pointerEvents: "auto", ...computed }},
}});

const bGrey = mkBtn("10. 转录因子调控", {{ style: {{ cursor: "default", opacity: "0.5" }} }});
const bNative = mkBtn("原生禁用", {{ disabled: true }});
const bAria = mkBtn("无障碍禁用", {{ ariaDisabled: "true" }});
const bPtr = mkBtn("禁点按钮", {{ computed: {{ pointerEvents: "none" }} }});
const bActive = mkBtn("重新配置后续分析", {{ style: {{ opacity: "0.3" }} }});
const body = {{
  tagName: "BODY",
  id: "",
  classList: [],
  attributes: [],
  childNodes: [],
  children: [bGrey, bNative, bAria, bPtr, bActive],
  scrollHeight: 400,
  clientHeight: 400,
  hasAttribute: () => false,
  getAttribute: () => null,
  getBoundingClientRect: () => ({{ width: 1280, height: 800, top: 0, bottom: 800 }}),
  _computed: {{ visibility: "visible", display: "block", opacity: "1", overflowY: "visible", pointerEvents: "auto" }},
}};

const prevWindow = globalThis.window;
const prevDocument = globalThis.document;
globalThis.window = {{
  innerHeight: 800,
  getComputedStyle: (el) => el._computed || {{ visibility: "visible", display: "block", opacity: "1", overflowY: "visible" }},
}};
globalThis.document = {{ body }};
let outline = "";
try {{
  outline = outlineInPage();
}} finally {{
  if (prevWindow === undefined) delete globalThis.window;
  else globalThis.window = prevWindow;
  if (prevDocument === undefined) delete globalThis.document;
  else globalThis.document = prevDocument;
}}

const outlineLines = outline.split("\\n");
assert.ok(outlineLines.some((l) => l.includes("[disabled]") && l.includes("10. 转录因子调控")));
assert.ok(outlineLines.some((l) => l.includes("[disabled]") && l.includes("原生禁用")));
assert.ok(outlineLines.some((l) => l.includes("[disabled]") && l.includes("无障碍禁用")));
assert.ok(outlineLines.some((l) => l.includes("[disabled]") && l.includes("禁点按钮")));
const activeLine = outlineLines.find((l) => l.includes("重新配置后续分析"));
assert.ok(activeLine && !activeLine.includes("[disabled]"), `active semi-transparent button misclassified: ${{activeLine}}`);
console.log("OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_record_retry_fail_fast_and_incomplete_publish(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{
  buildRetryPlanPrompt,
  executePlanWithRetry,
  shouldFailRecording,
}} from {json.dumps(RECORD_MJS.resolve().as_uri())};
import {{
  formatIncompletePreviewSection,
  shouldPublishPreviewMedia,
}} from {json.dumps(PUBLISH_MJS.resolve().as_uri())};

let attempts = 0;
let retries = 0;
const okRes = await executePlanWithRetry({{
  maxAttempts: 2,
  onRetry: () => {{ retries++; }},
  runAttempt: async () => {{
    attempts++;
    if (attempts === 1) return {{ errors: ["bad selector"], leak: false }};
    return {{ errors: [], repaired: ["recovered-once"], leak: false }};
  }},
}});
assert.equal(attempts, 2);
assert.equal(retries, 1);
assert.equal(okRes.attempts, 2);
assert.equal(shouldFailRecording(okRes), false);

let leakCalls = 0;
const leakRes = await executePlanWithRetry({{
  maxAttempts: 2,
  runAttempt: async () => {{
    leakCalls++;
    return {{ errors: ["secret leak"], leak: true }};
  }},
}});
assert.equal(leakCalls, 1, "secret leak must never retry");
assert.equal(shouldFailRecording(leakRes), true);

let badCalls = 0;
const badRes = await executePlanWithRetry({{
  maxAttempts: 2,
  runAttempt: async () => {{
    badCalls++;
    return {{ errors: [`attempt-${{badCalls}} failed`], leak: false }};
  }},
}});
assert.equal(badCalls, 2);
assert.equal(shouldFailRecording(badRes), true);
assert.equal(shouldFailRecording({{ errors: [], repaired: ["self-healed"], leak: false }}), false);

const retryPrompt = buildRetryPlanPrompt(["GENIE3 参数输入 · failed"]);
assert.ok(retryPrompt.includes("GENIE3 参数输入 · failed"));
assert.ok(retryPrompt.includes("[disabled]"));

const validManifest = {{
  video: "preview.mp4",
  scenes: [{{ title: "S", shots: [{{ file: "01.png" }}] }}],
  errors: [],
  leak: false,
}};
assert.equal(shouldPublishPreviewMedia(validManifest, "success"), true);
assert.equal(shouldPublishPreviewMedia({{ ...validManifest, errors: ["err"] }}, "success"), false);
assert.equal(shouldPublishPreviewMedia({{ ...validManifest, leak: true }}, "success"), false);
assert.equal(shouldPublishPreviewMedia(validManifest, "failure"), false);

const leakMd = formatIncompletePreviewSection({{
  sha: "abcdef1234",
  recordResult: "failure",
  manifest: {{ leak: true, errors: ["sk-secret"] }},
  runURL: "https://github.com/WeiLabCPU/scCloud/actions/runs/99",
}});
assert.ok(leakMd.includes("密钥"));
assert.ok(!leakMd.includes("sk-secret"));

const skipMd = formatIncompletePreviewSection({{
  sha: "abcdef1234",
  recordResult: "success",
  manifest: {{ skipped: "no visible UI change found in the diff", errors: [] }},
  runURL: "",
}});
assert.ok(skipMd.includes("跳过预览录制"));

const errMd = formatIncompletePreviewSection({{
  sha: "abcdef1234",
  recordResult: "failure",
  manifest: {{ errors: ['ERR <script>alert(1)</script> [x](https://evil.example)'] }},
  runURL: "https://github.com/WeiLabCPU/scCloud/actions/runs/100",
}});
assert.ok(errMd.includes("⚠️ 预览预热或录制未通过"));
assert.ok(errMd.includes("已拦截无效录屏发布"));
assert.ok(errMd.includes("失败原因（1）"));
assert.ok(!errMd.includes("<script>alert(1)</script>"));
assert.ok(!errMd.includes("[x](https://evil.example)"));
console.log("OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.stdout.strip(), "OK")

        with tempfile.TemporaryDirectory(prefix="ui-preview-seed-fail-") as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            seed_file = root / "seed-state.json"
            seed_file.write_text(
                json.dumps({"pipelineError": "Phase 1 实跑失败 (reduce)"}),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["OUT_DIR"] = str(out_dir)
            env["SEED_STATE_FILE"] = str(seed_file)
            run_proc = subprocess.run(
                ["node", str(RECORD_MJS)],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(run_proc.returncode, 0)
            manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertIsNone(manifest["video"])
            self.assertEqual(manifest["scenes"], [])
            self.assertIn("Phase 1 实跑失败 (reduce)", manifest["errors"])

    def test_record_locator_leaf_disambiguation_selector_escape_and_scroll_modes(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import {{
  GUIDE,
  normalizeCssSelector,
  extractSelectorTextQuery,
  pickBestCandidateIndex,
  inspectMatchedElementsInPage,
  resolveScrollTargetMode,
  outlineInPage,
}} from {json.dumps(RECORD_MJS.resolve().as_uri())};

assert.ok(GUIDE.includes("div.cursor-pointer"), "GUIDE should instruct clicking div.cursor-pointer headers on Phase2ParamPage");

// 1. Leaf-first & clickable-preference disambiguation when matching by text.
const nestedCandidates = [
  {{ index: 0, ancestorOf: [1, 2, 3, 4], isClickable: false, text: "拷贝数变异分析 转录因子调控分析" }},
  {{ index: 1, ancestorOf: [2, 3, 4], isClickable: false, text: "拷贝数变异分析 转录因子调控分析" }},
  {{ index: 2, ancestorOf: [3, 4], isClickable: false, text: "转录因子调控分析 SCENIC" }},
  {{ index: 3, ancestorOf: [4], isClickable: true, text: "转录因子调控分析 SCENIC" }},
  {{ index: 4, ancestorOf: [], isClickable: true, text: "转录因子调控分析" }},
];
assert.equal(
  pickBestCandidateIndex(nestedCandidates, {{ queryText: "转录因子调控分析", preferClickable: true }}),
  4,
  "must reject ancestor containers and pick innermost exact match"
);

// Non-clickable banner earlier in DOM must lose to clickable card header when preferClickable=true.
const bannerVsCard = [
  {{ index: 0, ancestorOf: [], isClickable: false, text: "转录因子调控分析" }},
  {{ index: 1, ancestorOf: [], isClickable: true, text: "转录因子调控分析 SCENIC — 推断" }},
];
assert.equal(
  pickBestCandidateIndex(bannerVsCard, {{ queryText: "转录因子调控分析", preferClickable: true }}),
  1
);

// Exact text beats longer partial match among clickable siblings.
const partialVsExact = [
  {{ index: 0, ancestorOf: [], isClickable: true, text: "转录因子调控分析（高级设置）" }},
  {{ index: 1, ancestorOf: [], isClickable: true, text: "转录因子调控分析" }},
];
assert.equal(
  pickBestCandidateIndex(partialVsExact, {{ queryText: "转录因子调控分析", preferClickable: true }}),
  1
);

// Plain CSS selector without text query keeps first visible match.
assert.equal(
  pickBestCandidateIndex(nestedCandidates, {{ queryText: "", preferClickable: true }}),
  0
);

// 2. Query extraction from step.text or :has-text(...).
assert.equal(extractSelectorTextQuery("div.cursor-pointer", "  转录因子调控分析 "), "转录因子调控分析");
assert.equal(extractSelectorTextQuery('div:has-text("转录因子调控分析")', ""), "转录因子调控分析");
assert.equal(extractSelectorTextQuery("div.card", ""), "");

// 3. Tailwind class escaping in normalizeCssSelector (fractional + slash classes, idempotent, preserves attrs/:has-text).
assert.equal(
  normalizeCssSelector("button.w-full.px-4.py-2.5.rounded"),
  "button.w-full.px-4.py-2\\\\.5.rounded"
);
assert.equal(
  normalizeCssSelector("button.w-full.px-4.py-2\\\\.5.rounded"),
  "button.w-full.px-4.py-2\\\\.5.rounded",
  "normalizeCssSelector must be idempotent"
);
assert.equal(
  normalizeCssSelector("div.w-1/2.bg-black/50"),
  "div.w-1\\\\/2.bg-black\\\\/50"
);
assert.equal(
  normalizeCssSelector('a[href="/v1.2/item"]'),
  'a[href="/v1.2/item"]'
);
assert.equal(
  normalizeCssSelector('div:has-text("1.5")'),
  'div:has-text("1.5")'
);
assert.equal(
  normalizeCssSelector("text=py-2.5"),
  "text=py-2.5"
);

// 4. outlineInPage filters py-2.5/w-1/2 and prioritizes cursor-pointer inside top 4 classes.
const cardHeader = {{
  tagName: "DIV",
  id: "",
  classList: ["px-4", "py-2.5", "flex", "w-1/2", "items-center", "justify-between", "cursor-pointer"],
  attributes: [],
  childNodes: [{{ nodeType: 3, textContent: "转录因子调控分析" }}],
  children: [],
  style: {{}},
  scrollHeight: 40,
  clientHeight: 40,
  hasAttribute: () => false,
  getAttribute: () => null,
  getBoundingClientRect: () => ({{ width: 600, height: 40, top: 100, bottom: 140 }}),
}};
const body = {{
  tagName: "BODY",
  id: "",
  classList: [],
  attributes: [],
  childNodes: [],
  children: [cardHeader],
  style: {{}},
  scrollHeight: 400,
  clientHeight: 400,
  hasAttribute: () => false,
  getAttribute: () => null,
  getBoundingClientRect: () => ({{ width: 1280, height: 800, top: 0, bottom: 800 }}),
}};
const prevWindow = globalThis.window;
const prevDocument = globalThis.document;
globalThis.window = {{
  innerHeight: 800,
  getComputedStyle: () => ({{ visibility: "visible", display: "block", opacity: "1", overflowY: "visible", pointerEvents: "auto" }}),
}};
globalThis.document = {{ body }};
let outline = "";
try {{
  outline = outlineInPage();
}} finally {{
  if (prevWindow === undefined) delete globalThis.window;
  else globalThis.window = prevWindow;
  if (prevDocument === undefined) delete globalThis.document;
  else globalThis.document = prevDocument;
}}
assert.ok(!outline.includes("py-2.5"), `fractional class leaked into outline: ${{outline}}`);
assert.ok(!outline.includes("w-1/2"), `slash class leaked into outline: ${{outline}}`);
assert.ok(outline.includes("div.cursor-pointer.px-4.flex.items-center"), `cursor-pointer missing or unordered: ${{outline}}`);

// 5. Scroll target mode resolution ("bottom", "top", text fallback, wheel).
assert.deepEqual(resolveScrollTargetMode({{ do: "scroll", to: "bottom" }}), {{ mode: "edge", edge: "bottom" }});
assert.deepEqual(resolveScrollTargetMode({{ do: "scroll", to: "TOP" }}), {{ mode: "edge", edge: "top" }});
assert.deepEqual(resolveScrollTargetMode({{ do: "scroll", target: "bottom" }}), {{ mode: "edge", edge: "bottom" }});
assert.deepEqual(
  resolveScrollTargetMode({{ do: "scroll", to: "转录因子调控分析" }}),
  {{ mode: "into-view", selector: "转录因子调控分析", text: "", fallbackText: "转录因子调控分析" }}
);
assert.deepEqual(
  resolveScrollTargetMode({{ do: "scroll", target: "div.cursor-pointer", text: "转录因子调控分析" }}),
  {{ mode: "into-view", selector: "div.cursor-pointer", text: "转录因子调控分析", fallbackText: "" }}
);
assert.deepEqual(
  resolveScrollTargetMode({{ do: "scroll", target: "div.overflow-y-auto", dy: 300 }}),
  {{ mode: "wheel" }}
);
assert.deepEqual(
  resolveScrollTargetMode({{ do: "scroll", text: "转录因子调控分析" }}),
  {{
    mode: "into-view",
    selector: "body *:not(script):not(style):not(noscript):not(template)",
    text: "转录因子调控分析",
    fallbackText: "",
  }}
);

// 6. inspectMatchedElementsInPage uses O(K*depth) parentElement chaining (no .contains calls).
const mkNode = (tagName, {{ parentElement = null, text = "", width = 200, height = 36, style = {{}}, computed = {{}}, classNames = [] }} = {{}}) => {{
  const node = {{
    tagName,
    parentElement,
    innerText: text,
    textContent: text,
    style,
    disabled: false,
    classList: classNames,
    getAttribute: () => null,
    getBoundingClientRect: () => ({{ width, height, top: 0, bottom: height }}),
    closest(sel) {{
      const wantsBtn = sel === "button";
      const wantsPointer = sel.includes(".cursor-pointer");
      const wantsFieldset = sel.includes("fieldset[disabled]");
      for (let cur = this; cur; cur = cur.parentElement) {{
        const t = cur.tagName.toLowerCase();
        if (wantsBtn && t === "button") return cur;
        if (wantsPointer && (t === "button" || t === "a" || (cur.classList || []).includes("cursor-pointer"))) return cur;
        if (wantsFieldset && cur.getAttribute?.("aria-disabled") === "true") return cur;
      }}
      return null;
    }},
    _computed: {{ visibility: "visible", display: "block", opacity: "1", pointerEvents: "auto", cursor: "auto", ...computed }},
  }};
  return node;
}};
const domBody = mkNode("BODY", {{ text: "拷贝数变异分析 转录因子调控分析" }});
const outerDiv = mkNode("DIV", {{ parentElement: domBody, text: "拷贝数变异分析 转录因子调控分析" }});
const cardDiv = mkNode("DIV", {{ parentElement: outerDiv, text: "转录因子调控分析 SCENIC" }});
const headerDiv = mkNode("DIV", {{ parentElement: cardDiv, classNames: ["cursor-pointer"], computed: {{ cursor: "pointer" }}, text: "转录因子调控分析 SCENIC" }});
const titleDiv = mkNode("DIV", {{ parentElement: headerDiv, text: "转录因子调控分析" }});
const greyBtn = mkNode("BUTTON", {{ parentElement: domBody, style: {{ cursor: "default", opacity: "0.5" }}, text: "10. 转录因子调控" }});
const greyChild = mkNode("DIV", {{ parentElement: greyBtn, text: "10. 转录因子调控" }});
const hiddenDiv = mkNode("DIV", {{ parentElement: domBody, width: 0, height: 0, text: "转录因子调控分析" }});

const chainNodes = [];
let chainParent = domBody;
for (let c = 0; c < 300; c++) {{
  chainParent = mkNode("DIV", {{ parentElement: chainParent, text: "deep" }});
  chainNodes.push(chainParent);
}}

const prevInspectWin = globalThis.window;
globalThis.window = {{
  getComputedStyle: (el) => el._computed || {{ visibility: "visible", display: "block", opacity: "1", pointerEvents: "auto", cursor: "auto" }},
}};
let domMeta = [];
let chainMeta = [];
try {{
  domMeta = inspectMatchedElementsInPage([domBody, outerDiv, cardDiv, headerDiv, titleDiv, greyChild, hiddenDiv]);
  chainMeta = inspectMatchedElementsInPage(chainNodes);
}} finally {{
  if (prevInspectWin === undefined) delete globalThis.window;
  else globalThis.window = prevInspectWin;
}}
assert.deepEqual(domMeta[0].ancestorOf.slice(0, 4), [1, 2, 3, 4]);
assert.deepEqual(domMeta[1].ancestorOf, [2, 3, 4]);
assert.deepEqual(domMeta[4].ancestorOf, []);
assert.equal(domMeta[4].isClickable, true);
assert.equal(domMeta[5].disabled, true, "child inside greyed button must inherit disabled=true");
assert.equal(domMeta[6].shown, false, "0x0 element must have shown=false");
assert.equal(chainMeta[0].ancestorOf.length, 299);
assert.equal(chainMeta[299].ancestorOf.length, 0);

const liveCandidates = domMeta
  .map((m, idx) => ({{ index: idx, ...m }}))
  .filter((m) => m.shown && !m.disabled);
assert.equal(
  pickBestCandidateIndex(liveCandidates, {{ queryText: "转录因子调控分析", preferClickable: true }}),
  4
);
console.log("OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_preview_db_manifest_reader_and_prompt_context(self) -> None:
        script = f"""
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import {{ readPreviewDbManifest }} from {json.dumps(SEED_MJS.resolve().as_uri())};
import {{ formatPreviewDbContext }} from {json.dumps(RECORD_MJS.resolve().as_uri())};

const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "ui-preview-dbs-"));
try {{
  // Missing manifest returns empty array cleanly
  assert.deepEqual(await readPreviewDbManifest(tmp), []);
  assert.equal(formatPreviewDbContext({{ previewDbs: [] }}), "");

  // Corrupt JSON fails gracefully without crashing seed
  await fs.writeFile(path.join(tmp, "preview-dbs.json"), "{{broken", "utf8");
  assert.deepEqual(await readPreviewDbManifest(tmp), []);

  // Valid manifest is read and formatted for the planner prompt
  await fs.writeFile(
    path.join(tmp, "preview-dbs.json"),
    JSON.stringify({{
      databases: [
        {{
          module: "scenic",
          genome: "hg38",
          path: "cistarget/hg38__refseq-r80__10kb_up_and_down_tss.mc9nr.genes_vs_motifs.rankings.feather",
          bytes: 2048,
          note: "synthetic mini fixture",
        }},
        {{ bad: true }},
      ],
    }}),
    "utf8"
  );
  const dbs = await readPreviewDbManifest(tmp);
  assert.equal(dbs.length, 1);
  assert.equal(dbs[0].module, "scenic");
  const ctx = formatPreviewDbContext({{ previewDbs: dbs }});
  assert.match(ctx, /seeded mini preview databases/);
  assert.match(ctx, /\\[scenic \\(hg38\\)\\]/);
  assert.match(ctx, /NOT full GB-scale computation/);
}} finally {{
  await fs.rm(tmp, {{ recursive: true, force: true }});
}}
"""
        _run_node(script)


class UiPreviewRunScriptTest(unittest.TestCase):
    def test_run_sh_syntax_and_shared_host_refusal(self) -> None:
        syntax = subprocess.run(["sh", "-n", str(RUN_SH)], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        run_src = RUN_SH.read_text(encoding="utf-8")
        self.assertIn("http://frontend-base:3000", run_src)
        self.assertIn("nginx.base.conf", run_src)
        self.assertIn("docker-compose.before.yml", run_src)
        self.assertIn("up -d --no-deps frontend-base web-base", run_src)

        with tempfile.TemporaryDirectory(prefix="ui-preview-mock-") as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            mock_docker = bin_dir / "docker"
            mock_docker.write_text("#!/bin/sh\necho 'sccloud-web'\n", encoding="utf-8")
            mock_docker.chmod(mock_docker.stat().st_mode | stat.S_IEXEC)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env["GITHUB_ACTIONS"] = "false"
            env["ALLOW_SHARED_HOST"] = "0"
            proc = subprocess.run(["sh", str(RUN_SH)], env=env, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("sccloud-*", proc.stderr)

    def test_run_sh_r_image_build_and_network_isolated_mini_db_seed(self) -> None:
        run_src = RUN_SH.read_text(encoding="utf-8")
        self.assertIn("R_IMAGE_CHANGED", run_src)
        self.assertIn("sccloud-pr-r-engine:local", run_src)
        self.assertIn("r-library", run_src)
        self.assertIn("tests/r/seed_preview_dbs.R", run_src)
        self.assertIn("seed_preview_dbs.R", run_src)
        self.assertIn("--network=none", run_src)
        self.assertIn("--cap-drop=ALL", run_src)
        self.assertIn("no-new-privileges:true", run_src)
        self.assertIn("preview-dbs.json", run_src)

        seed_r = UI_PREVIEW_DIR / "seed_preview_dbs.R"
        self.assertTrue(seed_r.is_file(), "default .github/ui-preview/seed_preview_dbs.R must exist")
        seed_r_src = seed_r.read_text(encoding="utf-8")
        self.assertIn("arrow::write_ipc_file", seed_r_src)
        self.assertIn("PREVIEW_MANIFEST_OUT", seed_r_src)


if __name__ == "__main__":
    unittest.main()
