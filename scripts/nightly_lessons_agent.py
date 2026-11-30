#!/usr/bin/env python3
"""Stage-2 nightly LESSONS.md reviewer & self-evolution runner for GitHub Actions."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

try:
    from check_lessons_delta import CURSOR_RE, compute_delta, parse_cursor_sha
except ImportError:  # pragma: no cover - package-style import
    from scripts.check_lessons_delta import CURSOR_RE, compute_delta, parse_cursor_sha

CST = timezone(timedelta(hours=8))

EXACT_ALLOWED_PATHS: frozenset[str] = frozenset(
    {
        "LESSONS.md",
        "docs/code-standards.md",
        "docs/subsystems/README.md",
        "docs/contributors.md",
    }
)

PROTECTED_TEST_PATHS: frozenset[str] = frozenset(
    {
        "tests/lib/protected_paths_gate.py",
        "tests/test_protected_paths_gate.py",
        "tests/test_static_contracts.py",
        "tests/test_nightly_lessons.py",
    }
)

SECRET_ENV_KEYS: tuple[str, ...] = (
    "LLM_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)

PREFERRED_AUTO_MODELS: tuple[str, ...] = (
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-opus-4-5",
    "claude-sonnet-4-5",
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5.2",
    "gemini-3.1-pro",
    "gemini-2.5-pro",
    "deepseek-v4-pro",
    "deepseek-v4.1",
    "deepseek-r1",
    "kimi-k3.1-pro",
    "kimi-k3-pro",
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-k2.5",
    "glm-5.3",
    "glm-5.2",
    "glm-5.1",
    "glm-5",
    "mimo-v2.6-pro",
    "mimo-v2.5-pro",
    "qwen3-coder-plus",
    "qwen3-max",
    "minimax-m2.7",
    "minimax-m2.5",
    "deepseek-chat",
    "gpt-4.1",
    "deepseek-v4.1-flash",
    "deepseek-v4-flash",
    "glm-5.3-flash",
    "mimo-v2.6-flash",
)

_LIGHTWEIGHT_MODEL_RE = re.compile(
    r"(?:^|[-_/])(flash|mini|lite|nano|free)(?:$|[-_/])"
)
_FLAGSHIP_HINT_RE = re.compile(r"(opus|pro|sonnet|max|gpt-5|claude|code)")


def _select_preferred_model(model_ids: list[str]) -> str:
    """Rank flagship/pro models strictly ahead of lightweight flash models."""
    if not model_ids:
        raise RuntimeError(
            "No models returned from /models; please set LLM_MODEL explicitly."
        )

    for candidate in PREFERRED_AUTO_MODELS:
        if candidate in model_ids:
            return candidate
        for mid in model_ids:
            if mid.split("/")[-1] == candidate:
                return mid

    non_lightweight = [
        mid for mid in model_ids if not _LIGHTWEIGHT_MODEL_RE.search(mid.lower())
    ]
    if non_lightweight:
        for mid in non_lightweight:
            if _FLAGSHIP_HINT_RE.search(mid.lower()):
                return mid
        return non_lightweight[0]
    return model_ids[0]


@dataclass(frozen=True)
class LLMConfig:
    """Resolved LLM provider configuration."""

    provider: str
    api_key: str
    base_url: str
    model: str
    source_env: str
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))


def _session_headers(session_id: str) -> dict[str, str]:
    """Build standard client and sticky-session routing headers."""
    return {
        "User-Agent": "scCloud-Nightly-Lessons/1.0",
        "x-session-id": session_id,
        "x-opencode-session": session_id,
    }


def _emit_github_masks(env: Mapping[str, str]) -> None:
    """Register secret values as GitHub Actions log masks before any I/O."""
    if env.get("GITHUB_ACTIONS", "").lower() != "true":
        return
    for key in SECRET_ENV_KEYS:
        val = env.get(key, "").strip()
        if val:
            for line in val.splitlines():
                if line:
                    print(f"::add-mask::{line}", flush=True)


def _scrub_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    """Remove any configured API key values from diagnostic text."""
    env = os.environ if env is None else env
    cleaned = text
    for key in SECRET_ENV_KEYS:
        val = env.get(key, "").strip()
        if val and len(val) >= 6:
            cleaned = cleaned.replace(val, "***")
    return cleaned


def _infer_provider(base_url: str, override: str) -> str:
    """Infer wire protocol ('openai' or 'anthropic') from override or base_url."""
    norm = override.strip().lower()
    if norm in ("openai", "anthropic"):
        return norm
    lower_url = base_url.strip().lower()
    if "anthropic" in lower_url or lower_url.endswith("/messages"):
        return "anthropic"
    return "openai"


def _resolve_openai_url(base_url: str, endpoint: str) -> str:
    """Build a versioned OpenAI-compatible URL such as .../v1/chat/completions or .../models."""
    clean = base_url.strip().rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if clean.endswith(suffix):
            clean = clean[: -len(suffix)]
            break
    if re.search(r"/v\d+$", clean):
        return f"{clean}{endpoint}"
    return f"{clean}/v1{endpoint}"


def _http_json(
    url: str,
    headers: dict[str, str],
    env: Mapping[str, str],
    *,
    payload: dict[str, Any] | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    """Send an HTTP GET/POST JSON request and decode response with scrubbed error details."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    parsed = urllib.parse.urlparse(url)
    safe_target = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:600]
        safe_body = _scrub_secrets(err_body, env)
        raise RuntimeError(
            f"LLM HTTP {exc.code} from {safe_target}: {safe_body}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"LLM network error calling {safe_target}: {exc.reason}"
        ) from exc


def discover_openai_model(
    base_url: str,
    api_key: str,
    env: Mapping[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> str:
    """Query {base_url}/models on an OpenAI-compatible gateway and pick a preferred model."""
    env_map = os.environ if env is None else env
    sid = session_id or str(uuid.uuid4())
    url = _resolve_openai_url(base_url, "/models")
    headers = {
        "Authorization": f"Bearer {api_key}",
        **_session_headers(sid),
    }
    data = _http_json(url, headers, env_map, payload=None, timeout=30)
    model_ids = [
        str(item["id"]).strip()
        for item in (data.get("data") or [])
        if isinstance(item, dict) and item.get("id")
    ]
    if not model_ids:
        raise RuntimeError("No models returned from /models; please set LLM_MODEL explicitly.")

    chosen = _select_preferred_model(model_ids)
    print(
        f"[nightly-agent] available_models={json.dumps(model_ids)} selected_model={chosen}",
        flush=True,
    )
    return chosen


def resolve_llm_config(
    env: Mapping[str, str] | None = None,
    *,
    base_url_arg: str | None = None,
    model_arg: str | None = None,
    provider_arg: str | None = None,
) -> LLMConfig:
    """Resolve generic LLM_BASE_URL + LLM_API_KEY (+ optional LLM_MODEL / LLM_PROVIDER) config."""
    env_map = os.environ if env is None else env
    _emit_github_masks(env_map)

    api_key = ""
    source_env = ""
    for env_key in SECRET_ENV_KEYS:
        val = env_map.get(env_key, "").strip()
        if val:
            api_key = val
            source_env = env_key
            break
    if not api_key:
        raise RuntimeError(
            "Missing LLM API key: set LLM_API_KEY (recommended) in GitHub Organization/Repository Secrets."
        )

    base_url = (base_url_arg or env_map.get("LLM_BASE_URL", "")).strip()
    if not base_url:
        if source_env == "OPENAI_API_KEY":
            base_url = env_map.get("OPENAI_BASE_URL", "").strip() or "https://api.openai.com/v1"
        elif source_env == "ANTHROPIC_API_KEY":
            base_url = env_map.get("ANTHROPIC_BASE_URL", "").strip() or "https://api.anthropic.com"
        else:
            raise RuntimeError(
                "Missing LLM_BASE_URL: set LLM_BASE_URL alongside LLM_API_KEY "
                "(e.g. https://opencode.ai/zen/go/v1)."
            )
    base_url = base_url.rstrip("/")

    provider = _infer_provider(base_url, provider_arg or env_map.get("LLM_PROVIDER", ""))
    session_id = str(uuid.uuid4())
    model = (model_arg or env_map.get("LLM_MODEL", "")).strip()
    if not model:
        if provider == "openai":
            model = discover_openai_model(
                base_url, api_key, env_map, session_id=session_id
            )
        else:
            raise RuntimeError(
                "Missing LLM_MODEL: set LLM_MODEL when using an Anthropic-protocol endpoint."
            )

    return LLMConfig(
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        source_env=source_env,
        session_id=session_id,
    )


def _split_clean_rel_path(rel_path: str | Path) -> list[str] | None:
    """Validate and split a repo-relative POSIX path without traversal or control chars."""
    raw = str(rel_path).strip()
    if not raw or "\n" in raw or "\r" in raw or "\\" in raw or ":" in raw:
        return None
    if raw.startswith("/"):
        return None
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw == ".":
        return None
    parts = raw.split("/")
    for part in parts:
        if part in ("", ".", "..", "__pycache__", ".git"):
            return None
    return parts


def _stays_inside_root(repo_root: Path, parts: list[str]) -> bool:
    """Ensure neither the target path nor any existing symlink ancestor escapes repo_root."""
    root_resolved = repo_root.resolve()
    candidate = root_resolved.joinpath(*parts)
    probe = candidate
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        probe.resolve().relative_to(root_resolved)
        if candidate.exists() or candidate.is_symlink():
            candidate.resolve().relative_to(root_resolved)
    except ValueError:
        return False
    return True


def is_allowed_write_path(rel_path: str | Path, repo_root: Path | None = None) -> bool:
    """Return True iff rel_path is inside the nightly lessons self-evolution allowlist."""
    parts = _split_clean_rel_path(rel_path)
    if parts is None:
        return False
    norm = "/".join(parts)

    if repo_root is not None and not _stays_inside_root(repo_root, parts):
        return False

    if norm in EXACT_ALLOWED_PATHS:
        return True
    if norm in PROTECTED_TEST_PATHS:
        return False
    if norm.endswith(".py") and (
        norm.startswith("tests/") or norm.startswith("backend/tests/")
    ):
        return True
    return False


def update_lessons_cursor(
    lessons_text: str, new_sha: str, now: datetime | None = None
) -> str:
    """Update line 1 of LESSONS.md to the verified reviewed-through cursor in +0800."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", new_sha.strip()):
        raise ValueError(f"Invalid git short SHA for cursor update: {new_sha!r}")
    dt = (now or datetime.now(CST)).astimezone(CST)
    new_line = f"<!-- reviewed-through: {new_sha.strip()} ({dt.strftime('%Y-%m-%d %H:%M')} +0800) -->"
    had_trailing_nl = lessons_text.endswith("\n")
    lines = lessons_text.splitlines()
    if lines and CURSOR_RE.match(lines[0].strip()):
        lines[0] = new_line
    else:
        lines.insert(0, new_line)
    updated = "\n".join(lines)
    return updated + "\n" if had_trailing_nl else updated


def _run_cmd(
    repo_root: Path, cmd: list[str], max_chars: int = 12000
) -> tuple[int, str]:
    """Run a command inside repo_root and return (returncode, combined_output)."""
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    if len(out) > max_chars:
        out = out[-max_chars:]
    return proc.returncode, out.strip()


def _safe_endpoint_url(base_url: str, suffix: str) -> str:
    """Join provider base_url with API path suffix cleanly without duplicating /v1."""
    clean = base_url.rstrip("/")
    if clean.endswith(suffix):
        return clean
    if suffix.startswith("/v1/") and clean.endswith("/v1"):
        return clean + suffix[len("/v1") :]
    return clean + suffix


def _build_review_context(
    repo_root: Path, last_sha: str, new_sha: str
) -> dict[str, str]:
    """Collect bounded commit logs, non-LESSONS diff, governance docs, and recent PRs."""
    rev_range = f"{last_sha}..{new_sha}"
    _, commit_log = _run_cmd(
        repo_root,
        [
            "git",
            "-c",
            "core.quotepath=false",
            "log",
            "--no-merges",
            "--format=--- %h (%ad) %an ---%n%s%n%b",
            "--date=short",
            rev_range,
            "--",
            ".",
            ":!LESSONS.md",
        ],
        max_chars=7000,
    )
    _, diff_stat = _run_cmd(
        repo_root,
        [
            "git",
            "-c",
            "core.quotepath=false",
            "diff",
            "--stat",
            rev_range,
            "--",
            ".",
            ":!LESSONS.md",
        ],
        max_chars=5000,
    )
    _, diff_patch = _run_cmd(
        repo_root,
        [
            "git",
            "-c",
            "core.quotepath=false",
            "diff",
            "--unified=3",
            rev_range,
            "--",
            ".",
            ":!LESSONS.md",
        ],
        max_chars=24000,
    )

    pr_notes = "(gh unavailable or no recent PR review notes)"
    if shutil.which("gh") and (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        rc, pr_json = _run_cmd(
            repo_root,
            [
                "gh",
                "pr",
                "list",
                "--state",
                "all",
                "--limit",
                "10",
                "--json",
                "number,title,state,mergedAt,reviewDecision,url",
            ],
            max_chars=5000,
        )
        if rc == 0 and pr_json:
            pr_notes = pr_json

    def _read_truncated(rel: str, limit: int = 8000) -> str:
        path = repo_root / rel
        if not path.is_file():
            return "(missing)"
        text = path.read_text(encoding="utf-8")
        return text if len(text) <= limit else text[:limit] + "\n... [truncated]"

    return {
        "lessons": _read_truncated("LESSONS.md", 12000),
        "code_standards": _read_truncated("docs/code-standards.md", 12000),
        "contributors": _read_truncated("docs/contributors.md", 5000),
        "subsystems": _read_truncated("docs/subsystems/README.md", 6000),
        "commit_log": commit_log or "(no commits)",
        "diff_stat": diff_stat or "(no diff)",
        "diff_patch": diff_patch or "(no diff)",
        "pr_notes": pr_notes,
    }


OPENAI_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a repository file by relative POSIX path and optional 1-based line range.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Search tracked files in the repository with git grep -n -E.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_allowed_file",
            "description": (
                "Write full contents to an allowlisted governance/lesson/test file "
                "(LESSONS.md, docs/code-standards.md, docs/subsystems/README.md, "
                "docs/contributors.md, or a new/existing non-protected tests/*.py or backend/tests/*.py)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_checks",
            "description": "Execute sh ./scripts/run-checks.sh and return exit code and output tail.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

ANTHROPIC_TOOLS: list[dict[str, Any]] = [
    {
        "name": item["function"]["name"],
        "description": item["function"]["description"],
        "input_schema": item["function"]["parameters"],
    }
    for item in OPENAI_TOOLS
]


class ToolExecutor:
    """Scoped tool dispatcher enforcing path safety for the LLM loop."""

    def __init__(self, repo_root: Path, dry_run: bool = False) -> None:
        self.repo_root = repo_root.resolve()
        self.dry_run = dry_run
        self.written_files: list[str] = []

    def execute(self, name: str, args: dict[str, Any]) -> str:
        """Execute one tool call and return plain-text tool output."""
        if name == "read_file":
            return self._read_file(args)
        if name == "search_code":
            return self._search_code(args)
        if name == "write_allowed_file":
            return self._write_allowed_file(args)
        if name == "run_checks":
            rc, out = _run_cmd(self.repo_root, ["sh", "./scripts/run-checks.sh"], max_chars=8000)
            return f"exit_code={rc}\n{out}"
        return f"Unknown tool: {name}"

    def _read_file(self, args: dict[str, Any]) -> str:
        parts = _split_clean_rel_path(str(args.get("path", "")))
        if parts is None or not _stays_inside_root(self.repo_root, parts):
            return "ERROR: invalid or out-of-repo path."
        target = self.repo_root.joinpath(*parts)
        if not target.is_file():
            return f"ERROR: file not found: {'/'.join(parts)}"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(args.get("start_line") or 1))
        end = min(len(lines), int(args.get("end_line") or (start + 199)))
        if end < start:
            return "(empty range)"
        numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        text = "\n".join(numbered)
        return text[:10000]

    def _search_code(self, args: dict[str, Any]) -> str:
        pattern = str(args.get("pattern", "")).strip()
        if not pattern:
            return "ERROR: pattern is required."
        subpath = str(args.get("path", ".") or ".").strip()
        if subpath != ".":
            parts = _split_clean_rel_path(subpath)
            if parts is None or not _stays_inside_root(self.repo_root, parts):
                return "ERROR: invalid search path."
            subpath = "/".join(parts)
        rc, out = _run_cmd(
            self.repo_root,
            ["git", "grep", "-n", "-E", pattern, "--", subpath],
            max_chars=6000,
        )
        if rc == 1:
            return "(no matches)"
        lines = out.splitlines()[:80]
        return "\n".join(lines)

    def _write_allowed_file(self, args: dict[str, Any]) -> str:
        rel = str(args.get("path", "")).strip()
        content = args.get("content")
        if not isinstance(content, str):
            return "ERROR: 'content' must be a string."
        if not is_allowed_write_path(rel, self.repo_root):
            return (
                f"ERROR: path '{rel}' is not in the nightly agent allowlist "
                "(LESSONS.md, docs/{code-standards,contributors}.md, docs/subsystems/README.md, "
                "or non-protected tests/*.py / backend/tests/*.py)."
            )
        target = self.repo_root.joinpath(*_split_clean_rel_path(rel))  # type: ignore[arg-type]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if rel not in self.written_files:
            self.written_files.append(rel)
        mode = "DRY-RUN workspace write" if self.dry_run else "wrote"
        return f"OK: {mode} {rel} ({len(content)} chars)."


def _http_post_json(
    url: str, headers: dict[str, str], payload: dict[str, Any], env: Mapping[str, str]
) -> dict[str, Any]:
    """POST JSON payload and return decoded JSON body or raise detailed RuntimeError."""
    return _http_json(url, headers, env, payload=payload, timeout=120)


def _call_llm_turn(
    cfg: LLMConfig,
    system_prompt: str,
    messages: list[dict[str, Any]],
    *,
    use_tools: bool,
    env: Mapping[str, str],
) -> tuple[str, list[dict[str, Any]], Any]:
    """Call OpenAI or Anthropic endpoint cleanly and return (text, tool_calls, raw_msg)."""
    if cfg.provider == "anthropic":
        url = _safe_endpoint_url(cfg.base_url, "/v1/messages")
        headers = {
            "Content-Type": "application/json",
            "x-api-key": cfg.api_key,
            "anthropic-version": "2023-06-01",
            **_session_headers(cfg.session_id),
        }
        payload: dict[str, Any] = {
            "model": cfg.model,
            "max_tokens": 4096,
            "system": system_prompt,
            "messages": messages,
        }
        if use_tools:
            payload["tools"] = ANTHROPIC_TOOLS
        data = _http_post_json(url, headers, payload, env)
        blocks = data.get("content") or []
        texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        calls = [
            {
                "id": b.get("id", ""),
                "name": b.get("name", ""),
                "arguments": b.get("input") or {},
            }
            for b in blocks
            if b.get("type") == "tool_use"
        ]
        return "\n".join(texts).strip(), calls, blocks

    url = _resolve_openai_url(cfg.base_url, "/chat/completions")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.api_key}",
        **_session_headers(cfg.session_id),
    }
    oai_messages = [{"role": "system", "content": system_prompt}, *messages]
    payload = {
        "model": cfg.model,
        "messages": oai_messages,
        "temperature": 0.1,
    }
    if use_tools:
        payload["tools"] = OPENAI_TOOLS
        payload["tool_choice"] = "auto"
    data = _http_post_json(url, headers, payload, env)
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    text = (msg.get("content") or "").strip()
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError:
            parsed_args = {}
        calls.append({"id": tc.get("id", ""), "name": fn.get("name", ""), "arguments": parsed_args})
    msg_for_history: dict[str, Any] = {
        "role": "assistant",
        "content": msg.get("content") or "",
    }
    if msg.get("reasoning_content") is not None:
        msg_for_history["reasoning_content"] = msg["reasoning_content"]
    if msg.get("tool_calls"):
        msg_for_history["tool_calls"] = msg["tool_calls"]
    return text, calls, msg_for_history


def _apply_json_fallback(text: str, executor: ToolExecutor) -> str | None:
    """Parse optional JSON fallback response `{edits: [...], summary: ...}` cleanly."""
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidate = match.group(1) if match else text.strip()
    if not candidate.startswith("{"):
        return None
    try:
        obj = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    for edit in obj.get("edits") or []:
        if isinstance(edit, dict) and "path" in edit and "content" in edit:
            res = executor._write_allowed_file(edit)
            print(f"[json-fallback] {res}")
    return str(obj.get("summary") or "").strip() or None


def _build_prompts(last_sha: str, new_sha: str, ctx: dict[str, str]) -> tuple[str, str]:
    """Construct concise system and user prompts for the nightly LESSONS review."""
    today_cst = datetime.now(CST).strftime("%Y-%m-%d")
    system_prompt = (
        "你是 scCloud 仓库的每晚提交复盘与规则自演进 Agent。\n"
        f"当前东八区日期：{today_cst}。\n"
        "职责：\n"
        "1. 审查给定 commit 窗口内是否存在【二次返工】、【带病合入】、【验证过薄】或【规范违背】。\n"
        "2. 严格遵守 LESSONS.md 结构契约（`tests/test_static_contracts.py` 会机器校验）：\n"
        "   - 保持首行 `<!-- reviewed-through: ... -->` 与两个章节标题不变；\n"
        "   - 活跃条目计数格式必须为 `- Seen N× (YYYY-MM-DD)`（注意是 `×`）；\n"
        "   - **按不同自然日累加**：若新命中已有活跃条目且最后日期不是今天，才 `Seen N×` +1 并更新日期；同一天 (`"
        + today_cst
        + "`) 已计过则不重复加 1；\n"
        "   - **禁止在 `活跃观察教训` 留下 `Seen 3×`**：任一条目一旦达到 `Seen 3×`，必须同步将其核心规则写入 `docs/code-standards.md`（并更新末尾映射表）、必要时补充单测（`tests/*.py` 或 `backend/tests/*.py`），并将原条目移至 `已晋升至代码标准` 归档区；\n"
        "   - 若本次新增提交平稳规范、无新教训且无需更新已有计数，不要强行凑条目，保持活跃条目原样即可。\n"
        "3. 如需改文件，请调用 `write_allowed_file`；若工具不可用，仅输出单个 ```json 块：`{\"edits\": [{\"path\": ..., \"content\": ...}], \"summary\": \"...\"}`（若无需修改，`edits` 为 `[]`）。"
    )
    user_prompt = (
        f"请复盘 `main` 分支从 `{last_sha}` 到 `{new_sha}` 的增量提交。\n\n"
        f"## 当前 LESSONS.md\n```markdown\n{ctx['lessons']}\n```\n\n"
        f"## 当前 docs/code-standards.md\n```markdown\n{ctx['code_standards']}\n```\n\n"
        f"## 新增非 lessons/release 提交日志\n```\n{ctx['commit_log']}\n```\n\n"
        f"## 变更统计 (diff --stat)\n```\n{ctx['diff_stat']}\n```\n\n"
        f"## 关键变更补丁 (截断展示)\n```diff\n{ctx['diff_patch']}\n```\n\n"
        f"## 近期 PR 状态参考\n```json\n{ctx['pr_notes']}\n```\n"
    )
    return system_prompt, user_prompt


def run_agent(
    repo_root: Path,
    *,
    last_sha: str | None = None,
    new_sha: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    dry_run: bool = False,
    skip_checks: bool = False,
    max_turns: int = 8,
) -> dict[str, Any]:
    """Run Stage-2 LLM review, update LESSONS cursor, and run full verification gate."""
    repo_root = Path(repo_root).resolve()
    lessons_path = repo_root / "LESSONS.md"
    lessons_text = lessons_path.read_text(encoding="utf-8")
    resolved_last = last_sha or parse_cursor_sha(lessons_text)
    delta = compute_delta(repo_root, last_sha=resolved_last, head=new_sha or "HEAD")
    target_sha = delta["new_sha"]

    cfg = resolve_llm_config(
        base_url_arg=base_url, model_arg=model, provider_arg=provider
    )
    print(
        f"[nightly-agent] provider={cfg.provider} model={cfg.model} "
        f"key_source={cfg.source_env} range={resolved_last}..{target_sha} dry_run={dry_run}"
    )

    ctx = _build_review_context(repo_root, resolved_last, target_sha)
    system_prompt, user_prompt = _build_prompts(resolved_last, target_sha, ctx)
    executor = ToolExecutor(repo_root, dry_run=dry_run)

    messages: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
    use_tools = True
    final_summary = ""

    for turn in range(1, max_turns + 1):
        try:
            text, tool_calls, raw_msg = _call_llm_turn(
                cfg, system_prompt, messages, use_tools=use_tools, env=os.environ
            )
        except RuntimeError as exc:
            msg_lower = str(exc).lower()
            if use_tools and any(
                tok in msg_lower
                for tok in ("tool", "function", "422", "not support", "unsupported")
            ):
                print(f"[nightly-agent] tools unsupported by endpoint on turn {turn}; falling back to JSON mode.")
                use_tools = False
                text, tool_calls, raw_msg = _call_llm_turn(
                    cfg, system_prompt, messages, use_tools=False, env=os.environ
                )
            else:
                raise

        if not tool_calls:
            parsed_summary = _apply_json_fallback(text, executor)
            final_summary = parsed_summary or text
            break

        if cfg.provider == "anthropic":
            messages.append({"role": "assistant", "content": raw_msg})
            tool_results = []
            for call in tool_calls:
                result = executor.execute(call["name"], call["arguments"])
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": call["id"], "content": result}
                )
            messages.append({"role": "user", "content": tool_results})
        else:
            messages.append(raw_msg)
            for call in tool_calls:
                result = executor.execute(call["name"], call["arguments"])
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": result}
                )
    else:
        final_summary = final_summary or f"Completed max {max_turns} review turns."

    updated_lessons = update_lessons_cursor(
        lessons_path.read_text(encoding="utf-8"), target_sha
    )
    lessons_path.write_text(updated_lessons, encoding="utf-8")

    check_rc = 0
    check_out = "skipped (--skip-checks)"
    if not skip_checks:
        check_rc, check_out = _run_cmd(
            repo_root, ["sh", "./scripts/run-checks.sh"], max_chars=16000
        )
        print(check_out)
        if check_rc != 0:
            raise RuntimeError(
                f"sh ./scripts/run-checks.sh failed with exit code {check_rc}"
            )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        report = [
            "### Nightly LESSONS Review Result",
            "",
            f"- **Range**: `{resolved_last}..{target_sha}`",
            f"- **Provider / Model**: `{cfg.provider}` / `{cfg.model}` (`{cfg.source_env}`)",
            f"- **Files Modified by Agent**: `{executor.written_files or ['LESSONS.md (cursor only)']}`",
            f"- **Dry Run**: `{dry_run}`",
            "",
            "#### Review Summary",
            final_summary or "(no narrative returned)",
            "",
        ]
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(report))

    return {
        "last_sha": resolved_last,
        "new_sha": target_sha,
        "provider": cfg.provider,
        "model": cfg.model,
        "written_files": executor.written_files,
        "check_returncode": check_rc,
        "summary": final_summary,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Stage-2 nightly LESSONS review agent."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".", help="Path to repository root.")
    parser.add_argument("--last-sha", default=None, help="Override starting cursor SHA.")
    parser.add_argument("--new-sha", default=None, help="Override target HEAD SHA.")
    parser.add_argument("--base-url", default=None, help="Override LLM_BASE_URL.")
    parser.add_argument("--model", default=None, help="Override LLM_MODEL.")
    parser.add_argument("--provider", default=None, help="Override LLM_PROVIDER (openai|anthropic).")
    parser.add_argument("--dry-run", action="store_true", help="Do not mark as live commit run.")
    parser.add_argument("--skip-checks", action="store_true", help="Skip run-checks.sh (testing only).")
    args = parser.parse_args(argv)

    result = run_agent(
        Path(args.repo_root),
        last_sha=args.last_sha,
        new_sha=args.new_sha,
        base_url=args.base_url,
        model=args.model,
        provider=args.provider,
        dry_run=args.dry_run,
        skip_checks=args.skip_checks,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
