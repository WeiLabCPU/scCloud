#!/usr/bin/env python3
"""Protected-paths CI gate replacing paid GitHub CODEOWNERS."""

from __future__ import annotations

import json
import os
import posixpath
import subprocess
import sys
from fnmatch import fnmatchcase

DEFAULT_MAINTAINERS: tuple[str, ...] = ("cangiolo", "xiaoqiangq")
APPROVAL_LABEL = "maintainer-approved"

PROTECTED_EXACT: frozenset[str] = frozenset(
    {
        "CLAUDE.md",
        "AGENTS.md",
        "LESSONS.md",
        "docs/code-standards.md",
        "docs/contributors.md",
        "docker-compose.yml",
        "start.sh",
        ".env.example",
        "r-engine/reap.c",
        "backend/app/config.py",
        "tests/lib/protected_paths_gate.py",
        "tests/test_protected_paths_gate.py",
        "tests/test_static_contracts.py",
        "tests/test_nightly_lessons.py",
        "tests/test_promoted_lints.py",
        "tests/test_pr_review_agent.py",
        "tests/test_ui_preview.py",
    }
)

PROTECTED_PREFIXES: tuple[str, ...] = (
    ".github/",
    "docs/subsystems/",
    "scripts/",
    "nginx/",
    "backend/app/auth/",
    "backend/app/admin/",
    "backend/alembic/",
)

PROTECTED_GLOBS: tuple[str, ...] = (
    "docker-compose*.yml",
    "backend/Dockerfile*",
    "frontend/Dockerfile*",
    "r-engine/Dockerfile*",
)


def normalize_rel_path(path: str) -> str:
    """Normalize a repository-relative POSIX path without leading ./."""
    clean = path.strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return posixpath.normpath(clean) if clean else ""


def is_protected_path(path: str) -> bool:
    """Return True if path touches a maintainer-controlled file or subtree."""
    rel = normalize_rel_path(path)
    if not rel or rel == ".":
        return False
    if "安全规则" in rel:
        return True
    if rel in PROTECTED_EXACT:
        return True
    if any(rel.startswith(prefix) for prefix in PROTECTED_PREFIXES):
        return True
    if any(fnmatchcase(rel, pattern) for pattern in PROTECTED_GLOBS):
        return True
    return False


def parse_labels(labels_json: str | None) -> set[str]:
    """Parse PR_LABELS_JSON (list of strings or {name} objects) into lowercase names."""
    if not labels_json or not labels_json.strip():
        return set()
    try:
        parsed = json.loads(labels_json)
    except json.JSONDecodeError:
        return set()
    if not isinstance(parsed, list):
        return set()
    labels: set[str] = set()
    for item in parsed:
        if isinstance(item, str) and item.strip():
            labels.add(item.strip().lower())
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            name = item["name"].strip().lower()
            if name:
                labels.add(name)
    return labels


def get_maintainers(repo_owner: str = "", extra_env: str = "") -> set[str]:
    """Build normalized lowercase maintainer login set."""
    owners = {m.lower() for m in DEFAULT_MAINTAINERS}
    if repo_owner and repo_owner.strip():
        owners.add(repo_owner.strip().lower())
    for raw in (extra_env or "").split(","):
        login = raw.strip().lower()
        if login:
            owners.add(login)
    return owners


def get_changed_files(base_sha: str, head_sha: str, repo_dir: str = ".") -> list[str]:
    """List changed files between base_sha and head_sha with UTF-8 filenames intact."""
    if not base_sha or not head_sha:
        return []
    commands = [
        ["git", "-C", repo_dir, "-c", "core.quotepath=false", "diff", "--name-only", f"{base_sha}...{head_sha}"],
        ["git", "-C", repo_dir, "-c", "core.quotepath=false", "diff", "--name-only", base_sha, head_sha],
    ]
    for cmd in commands:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return [line for line in proc.stdout.splitlines() if line.strip()]
    raise RuntimeError(f"git diff failed for {base_sha}..{head_sha}: {proc.stderr.strip()}")


def evaluate_gate(
    pr_author: str,
    labels_json: str | None,
    changed_files: list[str],
    repo_owner: str = "",
    maintainer_logins_env: str = "",
) -> tuple[bool, list[str], str]:
    """Evaluate protected-paths policy and return (allowed, matched_files, message)."""
    author_norm = (pr_author or "").strip().lower()
    maintainers = get_maintainers(repo_owner=repo_owner, extra_env=maintainer_logins_env)
    matched = [normalize_rel_path(p) for p in changed_files if is_protected_path(p)]

    if not matched:
        return True, [], "protected-paths-gate: OK (no protected paths modified)."

    if author_norm in maintainers:
        return True, matched, f"protected-paths-gate: OK (maintainer '{pr_author}' authored PR)."

    labels = parse_labels(labels_json)
    if APPROVAL_LABEL in labels:
        return (
            True,
            matched,
            f"protected-paths-gate: OK ('{APPROVAL_LABEL}' label present for PR by '{pr_author}').",
        )

    listed = "\n  - ".join(matched)
    msg = (
        f"protected-paths-gate: BLOCKED — PR author '{pr_author or 'unknown'}' is not a repository maintainer "
        f"and modified protected paths without the '{APPROVAL_LABEL}' label:\n"
        f"  - {listed}\n"
        f"Remediation: a maintainer ({', '.join(sorted(maintainers))}) must review these protected changes "
        f"and add the '{APPROVAL_LABEL}' label on the PR before CI can pass (see docs/contributors.md)."
    )
    return False, matched, msg


def main() -> int:
    """CLI entrypoint reading PR metadata exclusively from environment variables."""
    pr_author = os.environ.get("PR_AUTHOR", "")
    labels_json = os.environ.get("PR_LABELS_JSON", "[]")
    base_sha = os.environ.get("BASE_SHA", "")
    head_sha = os.environ.get("HEAD_SHA", "")
    repo_owner = os.environ.get("REPO_OWNER", "")
    maintainer_logins = os.environ.get("MAINTAINER_LOGINS", "")

    changed = get_changed_files(base_sha, head_sha)
    allowed, _matched, message = evaluate_gate(
        pr_author=pr_author,
        labels_json=labels_json,
        changed_files=changed,
        repo_owner=repo_owner,
        maintainer_logins_env=maintainer_logins,
    )
    print(message, file=sys.stdout if allowed else sys.stderr)
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
