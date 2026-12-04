#!/usr/bin/env python3
"""Stage-2 nightly LESSONS.md reviewer & self-evolution runner for GitHub Actions."""

from __future__ import annotations

import argparse
import difflib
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
from dataclasses import dataclass, field, replace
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
        "tests/test_promoted_lints.py",
    }
)

PROTECTED_TEST_PATHS: frozenset[str] = frozenset(
    {
        "tests/lib/protected_paths_gate.py",
        "tests/test_protected_paths_gate.py",
        "tests/test_static_contracts.py",
        "tests/test_nightly_lessons.py",
        "tests/test_pr_review_agent.py",
    }
)

SECRET_ENV_KEYS: tuple[str, ...] = (
    "LLM_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)

ALL_SCRUB_ENV_KEYS: tuple[str, ...] = (*SECRET_ENV_KEYS, "GH_TOKEN", "GITHUB_TOKEN")

PREFERRED_AUTO_MODELS: tuple[str, ...] = (
    "gpt-6-luna",
    "gemini-4-argon",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "gpt-5.6-luna",
    "gpt-5.4",
    "grok-4.7",
    "kimi-k3.1-pro",
    "qwen4-max",
    "glm-5.3",
    "deepseek-v4-pro",
    "qwen3.8-max",
    "mimo-v2.6-pro",
    "minimax-m3",
    "kimi-k3",
    "qwen3.7-plus",
    "glm-5.2",
    "glm-5.1",
    "kimi-k2.7-code",
    "kimi-k2.5",
    "claude-haiku-5-5",
    "deepseek-chat",
    "gpt-4.1",
    "deepseek-v4.1-flash",
    "glm-5.3-flash",
    "qwen3.8-flash",
    "mimo-v2.6-flash",
    "minimax-m3.1-flash",
)

_NON_CHAT_MODEL_RE = re.compile(r"(embedding|rerank|moderation|-decision(?=$|[-_/]))")
_LIGHTWEIGHT_MODEL_RE = re.compile(
    r"(?:^|[-_/])(flash|mini|lite|nano|free)(?:$|[-_/])"
)
_FLAGSHIP_HINT_RE = re.compile(r"(opus|pro|sonnet|max|gpt-5|gpt-6|gemini-4|claude|code|luna|argon)")


def _rank_candidate_models(model_ids: list[str]) -> list[str]:
    """Filter non-chat utility models and rank frontier/flagship models ahead of flash."""
    chat_ids = [mid for mid in model_ids if not _NON_CHAT_MODEL_RE.search(mid.lower())]
    pool = chat_ids or list(model_ids)
    if not pool:
        raise RuntimeError(
            "No models returned from /models; please set LLM_MODEL explicitly."
        )

    preferred_non_light: list[str] = []
    preferred_light: list[str] = []
    for candidate in PREFERRED_AUTO_MODELS:
        matched: str | None = None
        if candidate in pool:
            matched = candidate
        else:
            for mid in pool:
                if mid.split("/")[-1] == candidate:
                    matched = mid
                    break
        if matched is None:
            continue
        if _LIGHTWEIGHT_MODEL_RE.search(matched.lower()):
            if matched not in preferred_light:
                preferred_light.append(matched)
        elif matched not in preferred_non_light:
            preferred_non_light.append(matched)

    seen = set(preferred_non_light) | set(preferred_light)
    remaining_non_light = [
        mid
        for mid in pool
        if mid not in seen and not _LIGHTWEIGHT_MODEL_RE.search(mid.lower())
    ]
    hinted_non_light = [
        mid for mid in remaining_non_light if _FLAGSHIP_HINT_RE.search(mid.lower())
    ]
    other_non_light = [
        mid for mid in remaining_non_light if mid not in set(hinted_non_light)
    ]
    remaining_light = [
        mid
        for mid in pool
        if mid not in seen and _LIGHTWEIGHT_MODEL_RE.search(mid.lower())
    ]

    return [
        *preferred_non_light,
        *hinted_non_light,
        *other_non_light,
        *preferred_light,
        *remaining_light,
    ]


def _select_preferred_model(model_ids: list[str]) -> str:
    """Select the top-ranked chat model from model_ids."""
    return _rank_candidate_models(model_ids)[0]


@dataclass(frozen=True)
class LLMConfig:
    """Resolved LLM provider configuration."""

    provider: str
    api_key: str
    base_url: str
    model: str
    source_env: str
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    candidate_models: tuple[str, ...] = ()


def _coerce_usage_int(value: Any) -> int:
    """Safely coerce a provider token count value into a non-negative integer."""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def normalize_token_usage(
    raw_usage: Mapping[str, Any] | None, provider: str = "openai"
) -> dict[str, int] | None:
    """Normalize OpenAI/Anthropic token usage payloads into canonical integer counters."""
    if not isinstance(raw_usage, Mapping) or not raw_usage:
        return None
    norm_provider = str(provider or "openai").strip().lower()
    if norm_provider == "anthropic":
        uncached_in = _coerce_usage_int(raw_usage.get("input_tokens"))
        cache_read = _coerce_usage_int(raw_usage.get("cache_read_input_tokens"))
        cache_write = _coerce_usage_int(raw_usage.get("cache_creation_input_tokens"))
        prompt_tokens = uncached_in + cache_read + cache_write
        cached_tokens = cache_read
        completion_tokens = _coerce_usage_int(raw_usage.get("output_tokens"))
        reasoning_tokens = 0
        total_tokens = _coerce_usage_int(raw_usage.get("total_tokens")) or (
            prompt_tokens + completion_tokens
        )
    else:
        prompt_details = (
            raw_usage.get("prompt_tokens_details")
            if isinstance(raw_usage.get("prompt_tokens_details"), Mapping)
            else {}
        )
        comp_details = (
            raw_usage.get("completion_tokens_details")
            if isinstance(raw_usage.get("completion_tokens_details"), Mapping)
            else {}
        )
        prompt_tokens = _coerce_usage_int(
            raw_usage.get("prompt_tokens")
        ) or _coerce_usage_int(raw_usage.get("input_tokens"))
        cached_tokens = (
            _coerce_usage_int(prompt_details.get("cached_tokens"))
            or _coerce_usage_int(raw_usage.get("prompt_cache_hit_tokens"))
            or _coerce_usage_int(raw_usage.get("cache_read_input_tokens"))
        )
        completion_tokens = _coerce_usage_int(
            raw_usage.get("completion_tokens")
        ) or _coerce_usage_int(raw_usage.get("output_tokens"))
        reasoning_tokens = _coerce_usage_int(comp_details.get("reasoning_tokens"))
        total_tokens = _coerce_usage_int(raw_usage.get("total_tokens")) or (
            prompt_tokens + completion_tokens
        )
    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }


@dataclass
class TokenUsageTracker:
    """Accumulates per-call and total LLM token usage counts for CI reporting."""

    calls: int = 0
    reported_calls: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    turns: list[dict[str, Any]] = field(default_factory=list)

    def record(
        self, *, provider: str, model: str, label: str, raw_usage: Any
    ) -> dict[str, Any]:
        """Record one LLM HTTP turn's token usage and log normalized counts."""
        self.calls += 1
        norm = normalize_token_usage(
            raw_usage if isinstance(raw_usage, Mapping) else None, provider=provider
        )
        if norm is not None:
            self.reported_calls += 1
            self.prompt_tokens += norm["prompt_tokens"]
            self.cached_tokens += norm["cached_tokens"]
            self.completion_tokens += norm["completion_tokens"]
            self.reasoning_tokens += norm["reasoning_tokens"]
            self.total_tokens += norm["total_tokens"]
            entry: dict[str, Any] = {
                "label": label,
                "model": model,
                **norm,
                "has_usage": True,
            }
            print(
                f"[llm-usage] label={label} model={model} "
                f"prompt={norm['prompt_tokens']} cached={norm['cached_tokens']} "
                f"completion={norm['completion_tokens']} reasoning={norm['reasoning_tokens']} "
                f"total={norm['total_tokens']}",
                flush=True,
            )
        else:
            entry = {
                "label": label,
                "model": model,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "has_usage": False,
            }
        self.turns.append(entry)
        return entry

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of accumulated token usage."""
        return {
            "calls": self.calls,
            "reported_calls": self.reported_calls,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "turns": [dict(t) for t in self.turns],
        }


def format_token_usage_markdown(
    usage: TokenUsageTracker | Mapping[str, Any] | None,
) -> str:
    """Format token usage counters into a GitHub Actions step summary section."""
    data = usage.to_dict() if isinstance(usage, TokenUsageTracker) else dict(usage or {})
    calls = int(data.get("calls") or 0)
    reported = int(data.get("reported_calls") or 0)
    lines = ["#### LLM Token Usage", ""]
    if calls == 0:
        lines.append("- No LLM requests executed.")
        return "\n".join(lines)
    if reported == 0:
        lines.append(
            f"- **LLM Calls**: `{calls}` *(gateway did not return `usage` token counts)*"
        )
        return "\n".join(lines)

    partial_note = (
        f" *({reported}/{calls} calls reported)*" if reported < calls else ""
    )
    lines.extend(
        [
            f"| Calls | Input (Prompt) | Cache Read | Output (Completion) | Reasoning | Total Tokens |",
            "|---:|---:|---:|---:|---:|---:|",
            (
                f"| {calls}{partial_note} "
                f"| {int(data.get('prompt_tokens') or 0):,} "
                f"| {int(data.get('cached_tokens') or 0):,} "
                f"| {int(data.get('completion_tokens') or 0):,} "
                f"| {int(data.get('reasoning_tokens') or 0):,} "
                f"| {int(data.get('total_tokens') or 0):,} |"
            ),
        ]
    )
    turns = data.get("turns") or []
    if turns:
        lines.extend(
            [
                "",
                f"<details><summary>Per-call breakdown ({len(turns)})</summary>",
                "",
                "| Turn | Model | Input | Cache Read | Output | Reasoning | Total |",
                "|---|---|---:|---:|---:|---:|---:|",
            ]
        )
        for t in turns:
            lbl = str(t.get("label") or "").replace("|", "/")
            mdl = str(t.get("model") or "").replace("|", "/")
            if t.get("has_usage"):
                lines.append(
                    f"| `{lbl}` | `{mdl}` "
                    f"| {int(t.get('prompt_tokens') or 0):,} "
                    f"| {int(t.get('cached_tokens') or 0):,} "
                    f"| {int(t.get('completion_tokens') or 0):,} "
                    f"| {int(t.get('reasoning_tokens') or 0):,} "
                    f"| {int(t.get('total_tokens') or 0):,} |"
                )
            else:
                lines.append(f"| `{lbl}` | `{mdl}` | n/a | n/a | n/a | n/a | n/a |")
        lines.extend(["", "</details>"])
    return "\n".join(lines)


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
    for key in ALL_SCRUB_ENV_KEYS:
        val = env.get(key, "").strip()
        if val:
            for line in val.splitlines():
                if line:
                    print(f"::add-mask::{line}", flush=True)


def _scrub_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    """Remove any configured API key or GitHub token values from diagnostic text."""
    env = os.environ if env is None else env
    cleaned = text
    for key in ALL_SCRUB_ENV_KEYS:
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


def _safe_url_target(url: str) -> str:
    """Return scheme://netloc/path without query parameters for safe diagnostics."""
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _wrap_request_error(
    exc: Exception, safe_target: str, timeout: int, env: Mapping[str, str]
) -> RuntimeError:
    """Translate urllib/socket exceptions into scrubbed RuntimeError diagnostics."""
    if isinstance(exc, urllib.error.HTTPError):
        err_body = exc.read().decode("utf-8", errors="replace")[:600]
        return RuntimeError(
            f"LLM HTTP {exc.code} from {safe_target}: {_scrub_secrets(err_body, env)}"
        )
    if isinstance(exc, TimeoutError):
        return RuntimeError(f"LLM timeout calling {safe_target} after {timeout}s")
    if isinstance(exc, urllib.error.URLError):
        return RuntimeError(f"LLM network error calling {safe_target}: {exc.reason}")
    return RuntimeError(f"LLM request error calling {safe_target}: {exc}")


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
    safe_target = _safe_url_target(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        raise _wrap_request_error(exc, safe_target, timeout, env) from exc


def _discover_ranked_models(
    base_url: str,
    api_key: str,
    env: Mapping[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> list[str]:
    """Query {base_url}/models and return ranked candidate chat model IDs."""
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

    ranked = _rank_candidate_models(model_ids)
    print(
        f"[nightly-agent] available_models={json.dumps(model_ids)} "
        f"top_candidates={json.dumps(ranked[:4])} selected_model={ranked[0]}",
        flush=True,
    )
    return ranked


def discover_openai_model(
    base_url: str,
    api_key: str,
    env: Mapping[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> str:
    """Query {base_url}/models on an OpenAI-compatible gateway and pick a preferred model."""
    return _discover_ranked_models(base_url, api_key, env, session_id=session_id)[0]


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
    candidate_models: tuple[str, ...]
    if not model:
        if provider == "openai":
            ranked = _discover_ranked_models(
                base_url, api_key, env_map, session_id=session_id
            )
            model = ranked[0]
            candidate_models = tuple(ranked[:4])
        else:
            raise RuntimeError(
                "Missing LLM_MODEL: set LLM_MODEL when using an Anthropic-protocol endpoint."
            )
    else:
        candidate_models = (model,)

    return LLMConfig(
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        source_env=source_env,
        session_id=session_id,
        candidate_models=candidate_models,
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

    pr_notes = _collect_merged_pr_details(repo_root, rev_range)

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
        "promoted_lints": _read_truncated("tests/test_promoted_lints.py", 6000),
        "commit_log": commit_log or "(no commits)",
        "diff_stat": diff_stat or "(no diff)",
        "diff_patch": diff_patch or "(no diff)",
        "pr_notes": pr_notes,
    }


_PR_NUM_RE = re.compile(r"(?:Merge pull request #(\d+)\b|\(#(\d+)\))")


def _extract_pr_numbers_from_log(log_text: str) -> list[int]:
    """Extract unique positive PR numbers from merge commits and squash titles in order."""
    numbers: list[int] = []
    seen: set[int] = set()
    for match in _PR_NUM_RE.finditer(log_text):
        raw = match.group(1) or match.group(2)
        if not raw:
            continue
        num = int(raw)
        if num > 0 and num not in seen:
            seen.add(num)
            numbers.append(num)
    return numbers


def _extract_login(item: Mapping[str, Any], key: str) -> str:
    """Safely extract GitHub login string from nested actor dict `item[key]`."""
    actor = item.get(key)
    return str(actor.get("login") or "") if isinstance(actor, Mapping) else ""


def _summarize_merged_pr(
    pr_obj: Mapping[str, Any],
    inline_comments: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract compact, bounded fields from a PR view payload and inline diff comments."""
    reviews_out: list[dict[str, str]] = []
    for rev in pr_obj.get("reviews") or []:
        if not isinstance(rev, Mapping):
            continue
        rev_body = str(rev.get("body") or "").strip()
        rev_state = str(rev.get("state") or "").strip()
        if not rev_body and rev_state not in {
            "APPROVED",
            "CHANGES_REQUESTED",
            "DISMISSED",
        }:
            continue
        reviews_out.append(
            {
                "author": _extract_login(rev, "author"),
                "state": rev_state,
                "body": rev_body[:500],
            }
        )
        if len(reviews_out) >= 10:
            break

    inline_out: list[dict[str, Any]] = []
    for item in inline_comments or []:
        if not isinstance(item, Mapping):
            continue
        item_body = str(item.get("body") or "").strip()
        if not item_body:
            continue
        inline_out.append(
            {
                "path": str(item.get("path") or ""),
                "line": item.get("line") or item.get("original_line"),
                "author": _extract_login(item, "user"),
                "body": item_body[:400],
            }
        )
        if len(inline_out) >= 15:
            break

    issue_out: list[dict[str, str]] = []
    for cmt in pr_obj.get("comments") or []:
        if not isinstance(cmt, Mapping):
            continue
        cmt_body = str(cmt.get("body") or "").strip()
        if not cmt_body:
            continue
        issue_out.append(
            {
                "author": _extract_login(cmt, "author"),
                "body": cmt_body[:400],
            }
        )
        if len(issue_out) >= 10:
            break

    return {
        "number": pr_obj.get("number"),
        "title": str(pr_obj.get("title") or ""),
        "author": _extract_login(pr_obj, "author"),
        "mergedAt": pr_obj.get("mergedAt"),
        "reviewDecision": pr_obj.get("reviewDecision"),
        "url": str(pr_obj.get("url") or ""),
        "body": str(pr_obj.get("body") or "").strip()[:1500],
        "reviews": reviews_out,
        "inline_comments": inline_out,
        "issue_comments": issue_out,
    }


def _run_gh_json(repo_root: Path, args: list[str]) -> Any | None:
    """Execute a gh CLI command and parse stdout JSON cleanly without stderr mixing."""
    proc = subprocess.run(
        ["gh", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def _collect_merged_pr_details(repo_root: Path, rev_range: str) -> str:
    """Collect detailed PR bodies, reviews, and inline comments for PRs merged in rev_range."""
    _, full_log = _run_cmd(
        repo_root,
        ["git", "-c", "core.quotepath=false", "log", "--format=%h %s%n%b", rev_range],
        max_chars=24000,
    )
    pr_numbers = _extract_pr_numbers_from_log(full_log)[:8]

    if not shutil.which("gh") or not (
        os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    ):
        return f"(gh unavailable; detected PR numbers from git log: {pr_numbers})"

    if not pr_numbers:
        _, sha_out = _run_cmd(
            repo_root,
            ["git", "log", "--no-merges", "--format=%H", rev_range],
            max_chars=4000,
        )
        seen = set(pr_numbers)
        for sha in [s.strip() for s in sha_out.splitlines() if s.strip()][:5]:
            pulls_data = _run_gh_json(
                repo_root, ["api", f"repos/{{owner}}/{{repo}}/commits/{sha}/pulls"]
            )
            if isinstance(pulls_data, list):
                for item in pulls_data:
                    if isinstance(item, Mapping):
                        num = item.get("number")
                        if isinstance(num, int) and num > 0 and num not in seen:
                            seen.add(num)
                            pr_numbers.append(num)
            if len(pr_numbers) >= 8:
                break

    summaries: list[dict[str, Any]] = []
    for pr_num in pr_numbers[:8]:
        pr_data = _run_gh_json(
            repo_root,
            [
                "pr",
                "view",
                str(pr_num),
                "--json",
                "number,title,author,mergedAt,reviewDecision,url,body,reviews,comments",
            ],
        )
        if not isinstance(pr_data, Mapping):
            continue
        inline_raw = _run_gh_json(
            repo_root, ["api", f"repos/{{owner}}/{{repo}}/pulls/{pr_num}/comments"]
        )
        inline_list = (
            [c for c in inline_raw if isinstance(c, Mapping)]
            if isinstance(inline_raw, list)
            else None
        )
        summaries.append(_summarize_merged_pr(pr_data, inline_list))

    if summaries:
        return json.dumps(summaries, ensure_ascii=False, indent=2)[:12000]

    fallback = _run_gh_json(
        repo_root,
        [
            "pr",
            "list",
            "--state",
            "merged",
            "--limit",
            "5",
            "--json",
            "number,title,mergedAt,reviewDecision,url",
        ],
    )
    if fallback is not None:
        return json.dumps(fallback, ensure_ascii=False, indent=2)[:12000]
    return "(gh unavailable or no recent PR review notes)"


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
                "Write full contents to an allowlisted governance/lesson/lint/test file "
                "(LESSONS.md, docs/code-standards.md, docs/subsystems/README.md, "
                "docs/contributors.md, tests/test_promoted_lints.py for Level 2 promoted static lints, "
                "or a new/existing non-protected tests/*.py or backend/tests/*.py)."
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

READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset({"read_file", "search_code"})

READ_ONLY_OPENAI_TOOLS: list[dict[str, Any]] = [
    item for item in OPENAI_TOOLS if item["function"]["name"] in READ_ONLY_TOOL_NAMES
]

READ_ONLY_ANTHROPIC_TOOLS: list[dict[str, Any]] = [
    item for item in ANTHROPIC_TOOLS if item["name"] in READ_ONLY_TOOL_NAMES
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
                "tests/test_promoted_lints.py, or non-protected tests/*.py / backend/tests/*.py)."
            )
        target = self.repo_root.joinpath(*_split_clean_rel_path(rel))  # type: ignore[arg-type]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if rel not in self.written_files:
            self.written_files.append(rel)
        mode = "DRY-RUN workspace write" if self.dry_run else "wrote"
        return f"OK: {mode} {rel} ({len(content)} chars)."


def _consume_openai_sse(resp: Any, env: Mapping[str, str]) -> dict[str, Any]:
    """Accumulate OpenAI SSE stream chunks into a standard chat completion response."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_slots: dict[int, dict[str, Any]] = {}
    usage_data: dict[str, Any] | None = None

    for raw_line in resp:
        line = (
            raw_line.decode("utf-8", errors="replace")
            if isinstance(raw_line, (bytes, bytearray))
            else str(raw_line)
        ).rstrip("\r\n")
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if isinstance(chunk, dict) and chunk.get("error"):
            err_msg = _scrub_secrets(json.dumps(chunk["error"], ensure_ascii=False), env)
            raise RuntimeError(f"LLM stream error: {err_msg}")
        # Capture final stream_options usage chunk before choices check, since OpenAI emits choices: [].
        if isinstance(chunk, dict) and isinstance(chunk.get("usage"), Mapping):
            usage_data = dict(chunk["usage"])
        choices = chunk.get("choices") if isinstance(chunk, dict) else None
        if not choices or not isinstance(choices[0], dict):
            continue
        delta = choices[0].get("delta") or choices[0].get("message") or {}
        if not isinstance(delta, dict):
            continue
        if isinstance(delta.get("content"), str):
            content_parts.append(delta["content"])
        if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
            reasoning_parts.append(delta["reasoning_content"])
        for tc_delta in delta.get("tool_calls") or []:
            if not isinstance(tc_delta, dict):
                continue
            idx = int(tc_delta.get("index", 0))
            slot = tool_slots.setdefault(
                idx,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if tc_delta.get("id"):
                slot["id"] = str(tc_delta["id"])
            if tc_delta.get("type"):
                slot["type"] = str(tc_delta["type"])
            fn_delta = tc_delta.get("function") or {}
            if isinstance(fn_delta, dict):
                if fn_delta.get("name"):
                    slot["function"]["name"] += str(fn_delta["name"])
                if isinstance(fn_delta.get("arguments"), str):
                    slot["function"]["arguments"] += fn_delta["arguments"]

    assembled_msg: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        assembled_msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_slots:
        assembled_msg["tool_calls"] = [tool_slots[idx] for idx in sorted(tool_slots)]
    result: dict[str, Any] = {"choices": [{"message": assembled_msg}]}
    if usage_data is not None:
        result["usage"] = usage_data
    return result


def _http_post_openai_chat(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    env: Mapping[str, str],
    *,
    timeout: int = 240,
) -> dict[str, Any]:
    """POST to an OpenAI chat endpoint, supporting SSE streams, JSON bodies, and stream_options fallback."""
    safe_target = _safe_url_target(url)

    def _send_once(req_payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(req_payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = getattr(resp, "headers", None)
            content_type = (
                (resp_headers.get("Content-Type") or "").lower()
                if resp_headers is not None
                else ""
            )
            if "text/event-stream" in content_type:
                return _consume_openai_sse(resp, env)
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)

    try:
        return _send_once(payload)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:600]
        if (
            exc.code in (400, 422)
            and payload.get("stream")
            and "stream_options" in payload
            and re.search(
                r"stream_options|include_usage|unknown|extra_forbidden|unrecognized",
                err_body,
                re.I,
            )
        ):
            fallback_payload = {
                k: v for k, v in payload.items() if k != "stream_options"
            }
            try:
                return _send_once(fallback_payload)
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as retry_exc:
                raise _wrap_request_error(retry_exc, safe_target, timeout, env) from retry_exc
        raise RuntimeError(
            f"LLM HTTP {exc.code} from {safe_target}: {_scrub_secrets(err_body, env)}"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise _wrap_request_error(exc, safe_target, timeout, env) from exc


def _http_post_json(
    url: str, headers: dict[str, str], payload: dict[str, Any], env: Mapping[str, str]
) -> dict[str, Any]:
    """POST JSON payload and return decoded JSON body or raise detailed RuntimeError."""
    return _http_json(url, headers, env, payload=payload, timeout=240)


def _call_llm_turn(
    cfg: LLMConfig,
    system_prompt: str,
    messages: list[dict[str, Any]],
    *,
    use_tools: bool,
    env: Mapping[str, str],
    openai_tools: list[dict[str, Any]] | None = None,
    anthropic_tools: list[dict[str, Any]] | None = None,
    force_text: bool = False,
    usage_sink: TokenUsageTracker | None = None,
    turn_label: str = "turn",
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
            payload["tools"] = ANTHROPIC_TOOLS if anthropic_tools is None else anthropic_tools
            if force_text:
                payload["tool_choice"] = {"type": "none"}
        data = _http_post_json(url, headers, payload, env)
        if usage_sink is not None:
            usage_sink.record(
                provider=cfg.provider,
                model=cfg.model,
                label=turn_label,
                raw_usage=data.get("usage"),
            )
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
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if use_tools:
        payload["tools"] = OPENAI_TOOLS if openai_tools is None else openai_tools
        payload["tool_choice"] = "none" if force_text else "auto"
    data = _http_post_openai_chat(url, headers, payload, env)
    if usage_sink is not None:
        usage_sink.record(
            provider=cfg.provider,
            model=cfg.model,
            label=turn_label,
            raw_usage=data.get("usage"),
        )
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
        "1. 重点结合 `last_sha..new_sha` 区间内已合并 PR 的正文（`Not run`、`Break it on purpose` 说明）、"
        "Review 意见、行内评论以及 git commit/diff，审查是否存在"
        "【二次返工】、【带病合入与跨端 Grep 盲区】、【验证过薄】或【规范违背】。\n"
        "2. 严格遵守 LESSONS.md 结构契约（`tests/test_static_contracts.py` 会机器校验）：\n"
        "   - 保持首行 `<!-- reviewed-through: ... -->` 与两个章节标题不变；\n"
        "   - 活跃条目计数格式必须为 `- Seen N× (YYYY-MM-DD)`（注意是 `×`）；\n"
        "   - **按不同自然日累加**：若新命中已有活跃条目且最后日期不是今天，才 `Seen N×` +1 并更新日期；同一天 (`"
        + today_cst
        + "`) 已计过则不重复加 1；\n"
        "   - 若本次新增提交平稳规范、无新教训且无需更新已有计数，不要强行凑条目，保持活跃条目原样即可。\n"
        "3. **`Seen 3×` 晋升按四级防呆硬化阶梯分流（并非所有规则都能写成 Lint，严禁凑假测试）**：\n"
        "   - 禁止在 `活跃观察教训` 留下 `Seen 3×`：任一条目一旦达到 `Seen 3×`，必须将原条目移至 `已晋升至代码标准` 归档区，"
        "将核心规则写入 `docs/code-standards.md`（同步更新第 8 节映射表），并按实际可落地到的最高层级分流处理：\n"
        "     a) **Level 2 静态 Lint**（适用于可静态判定的代码/配置禁忌，如危险 API 调用、配置遗漏、越层引用）："
        "保留 `tests/test_promoted_lints.py` 中已有测试，在 `PromotedLintsTest` 类内新增直接扫描仓库真实源码的 AST/正则守卫"
        "（报错须指明 `file:line` 与修复方法，严禁外网请求），并在映射表登记 `tests/test_promoted_lints.py`；\n"
        "     b) **Level 3 行为单测**（适用于静态扫不出、但可给定输入测运行行为边界的规则）："
        "在非受保护的 `tests/test_*.py` 或 `backend/tests/test_*.py` 补充零外网依赖的行为单测；\n"
        "     c) **Level 4 文字规范**（适用于协作流程、Git/PR 操作纪律或跨端主观语义判断，"
        "确实无法通过代码结构或单测机器判定的规则）：仅写入 `docs/code-standards.md`（或 `docs/contributors.md`）"
        "并在映射表标注 `Level 4 文字规范`，**严禁为凑数编写扫描文档关键字或恒真断言的假 Lint**。\n"
        "4. 修改任意文件后，在结束前务必调用 `run_checks` 验证 `exit_code=0`；若工具不可用，仅输出单个 ```json 块："
        "`{\"edits\": [{\"path\": ..., \"content\": ...}], \"summary\": \"...\"}`（若无需修改，`edits` 为 `[]`）。"
    )
    user_prompt = (
        f"请复盘 `main` 分支从 `{last_sha}` 到 `{new_sha}` 的增量提交与合并 PR。\n\n"
        f"## 当前 LESSONS.md\n```markdown\n{ctx['lessons']}\n```\n\n"
        f"## 当前 docs/code-standards.md\n```markdown\n{ctx['code_standards']}\n```\n\n"
        f"## 当前 tests/test_promoted_lints.py\n```python\n{ctx.get('promoted_lints', '(missing)')}\n```\n\n"
        f"## 新增非 lessons/release 提交日志\n```\n{ctx['commit_log']}\n```\n\n"
        f"## 变更统计 (diff --stat)\n```\n{ctx['diff_stat']}\n```\n\n"
        f"## 关键变更补丁 (截断展示)\n```diff\n{ctx['diff_patch']}\n```\n\n"
        f"## 本次区间合并 PR 详情与评审记录\n```json\n{ctx['pr_notes']}\n```\n"
    )
    return system_prompt, user_prompt


def _build_lessons_diff(
    before_text: str, after_text: str, *, max_chars: int = 12000
) -> str:
    """Build a bounded unified diff between before and after LESSONS.md contents."""
    if before_text == after_text:
        return ""
    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(),
            after_text.splitlines(),
            fromfile="a/LESSONS.md",
            tofile="b/LESSONS.md",
            lineterm="",
        )
    )
    if not diff_lines:
        return ""
    diff_text = "\n".join(diff_lines)
    if len(diff_text) > max_chars:
        return diff_text[:max_chars].rstrip("\n") + "\n... [truncated]"
    return diff_text


def _fenced_code_block(content: str, lang: str = "") -> str:
    """Wrap content in a backtick code fence longer than any internal backtick run."""
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{content}\n{fence}"


def _format_review_step_summary(
    *,
    resolved_last: str,
    target_sha: str,
    provider: str,
    model: str,
    source_env: str,
    written_files: list[str],
    dry_run: bool,
    final_summary: str,
    before_lessons: str,
    after_lessons: str,
    token_usage: TokenUsageTracker | Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Render the scrubbed Markdown GitHub Actions step summary with LESSONS.md diff."""
    lessons_diff = _build_lessons_diff(before_lessons, after_lessons)
    diff_section = (
        _fenced_code_block(lessons_diff, "diff")
        if lessons_diff
        else "(no changes to `LESSONS.md`)"
    )
    other_written = [f for f in written_files if f != "LESSONS.md"]
    if "LESSONS.md" in written_files:
        modified_display = list(written_files)
    elif other_written:
        modified_display = [*other_written, "LESSONS.md (cursor only)"]
    else:
        modified_display = ["LESSONS.md (cursor only)"]

    report_parts = [
        "### Nightly LESSONS Review Result",
        "",
        f"- **Range**: `{resolved_last}..{target_sha}`",
        f"- **Provider / Model**: `{provider}` / `{model}` (`{source_env}`)",
        f"- **Files Modified by Agent**: `{modified_display}`",
        f"- **Dry Run**: `{dry_run}`",
    ]
    if token_usage is not None:
        report_parts.extend(["", format_token_usage_markdown(token_usage)])
    report_parts.extend(
        [
            "",
            "#### `LESSONS.md` Changes",
            "",
            diff_section,
            "",
            "#### Review Summary",
            final_summary or "(no narrative returned)",
            "",
        ]
    )
    report = "\n".join(report_parts)
    return _scrub_secrets(report, env)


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
    usage_tracker = TokenUsageTracker()

    messages: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
    active_cfg = cfg
    use_tools = True
    final_summary = ""

    def _invoke_with_tool_fallback(
        target_cfg: LLMConfig, allow_tools: bool, turn_idx: int
    ) -> tuple[str, list[dict[str, Any]], Any, bool]:
        try:
            t, c, r = _call_llm_turn(
                target_cfg,
                system_prompt,
                messages,
                use_tools=allow_tools,
                env=os.environ,
                usage_sink=usage_tracker,
                turn_label=f"turn-{turn_idx}",
            )
            return t, c, r, allow_tools
        except RuntimeError as exc:
            msg_lower = str(exc).lower()
            if allow_tools and any(
                tok in msg_lower
                for tok in ("tool", "function", "422", "not support", "unsupported")
            ):
                print(
                    f"[nightly-agent] tools unsupported by {target_cfg.model} on turn {turn_idx}; falling back to JSON mode.",
                    flush=True,
                )
                t, c, r = _call_llm_turn(
                    target_cfg,
                    system_prompt,
                    messages,
                    use_tools=False,
                    env=os.environ,
                    usage_sink=usage_tracker,
                    turn_label=f"turn-{turn_idx}-fallback",
                )
                return t, c, r, False
            raise

    for turn in range(1, max_turns + 1):
        print(
            f"[nightly-agent] turn={turn}/{max_turns} model={active_cfg.model}",
            flush=True,
        )
        try:
            text, tool_calls, raw_msg, use_tools = _invoke_with_tool_fallback(
                active_cfg, use_tools, turn
            )
        except RuntimeError as exc:
            if turn != 1 or len(cfg.candidate_models) <= 1:
                raise
            last_exc: RuntimeError = exc
            for fallback_model in cfg.candidate_models[1:]:
                print(
                    f"[nightly-agent] model={active_cfg.model} failed on turn 1 ({last_exc}); "
                    f"failing over to {fallback_model}",
                    flush=True,
                )
                active_cfg = replace(cfg, model=fallback_model)
                use_tools = True
                try:
                    text, tool_calls, raw_msg, use_tools = _invoke_with_tool_fallback(
                        active_cfg, True, turn
                    )
                    break
                except RuntimeError as inner_exc:
                    last_exc = inner_exc
            else:
                raise last_exc

        if not tool_calls:
            parsed_summary = _apply_json_fallback(text, executor)
            final_summary = parsed_summary or text
            break

        print(
            f"[nightly-agent] turn={turn} tools={[c['name'] for c in tool_calls]}",
            flush=True,
        )
        if active_cfg.provider == "anthropic":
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
        summary_md = _format_review_step_summary(
            resolved_last=resolved_last,
            target_sha=target_sha,
            provider=active_cfg.provider,
            model=active_cfg.model,
            source_env=active_cfg.source_env,
            written_files=executor.written_files,
            dry_run=dry_run,
            final_summary=final_summary,
            before_lessons=lessons_text,
            after_lessons=updated_lessons,
            token_usage=usage_tracker,
            env=os.environ,
        )
        if not summary_md.endswith("\n"):
            summary_md += "\n"
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write(summary_md)

    return {
        "last_sha": resolved_last,
        "new_sha": target_sha,
        "provider": active_cfg.provider,
        "model": active_cfg.model,
        "written_files": executor.written_files,
        "check_returncode": check_rc,
        "token_usage": usage_tracker.to_dict(),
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
