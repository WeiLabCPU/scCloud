#!/usr/bin/env python3
"""Deterministic Stage-1 delta detector for nightly LESSONS.md reviews."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

CURSOR_RE = re.compile(
    r"^<!--\s*reviewed-through:\s*([0-9a-f]{7,40})\s+\(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+[+-]\d{4}\)\s*-->$"
)
IGNORED_COMMIT_RE = r"^(docs|chore)\(lessons\):|^chore\(main\): release"


def parse_cursor_sha(lessons_text: str) -> str:
    """Extract the reviewed-through commit SHA from line 1 of LESSONS.md."""
    lines = lessons_text.splitlines()
    if not lines:
        raise ValueError("LESSONS.md is empty; expected reviewed-through cursor on line 1.")
    match = CURSOR_RE.match(lines[0].strip())
    if not match:
        raise ValueError(
            "LESSONS.md line 1 must match "
            "'<!-- reviewed-through: <short_sha> (YYYY-MM-DD HH:mm +0800) -->'."
        )
    return match.group(1)


def _run_git(repo_root: Path, *args: str) -> str:
    """Execute a git command inside repo_root without path octalescape quoting."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {detail}")
    return proc.stdout


def compute_delta(repo_root: Path, last_sha: str, head: str = "HEAD") -> dict[str, Any]:
    """Compute whether substantive non-LESSONS commits merged between last_sha and head."""
    repo_root = Path(repo_root).resolve()
    last_full = _run_git(repo_root, "rev-parse", "--verify", f"{last_sha}^{{commit}}").strip()
    new_full = _run_git(repo_root, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    new_sha = _run_git(repo_root, "rev-parse", "--short=7", head).strip()

    if last_full == new_full:
        return {
            "has_delta": False,
            "last_sha": last_sha,
            "new_sha": new_sha,
            "commit_count": 0,
            "commits": [],
            "changed_files": [],
        }

    rev_range = f"{last_sha}..{head}"
    diff_out = _run_git(
        repo_root, "diff", "--name-only", rev_range, "--", ".", ":!LESSONS.md"
    )
    changed_files = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]

    log_out = _run_git(
        repo_root,
        "log",
        "--no-merges",
        "--oneline",
        rev_range,
        "--invert-grep",
        "--extended-regexp",
        f"--grep={IGNORED_COMMIT_RE}",
        "--",
        ".",
        ":!LESSONS.md",
    )
    commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()]

    has_delta = bool(commits) and bool(changed_files)
    return {
        "has_delta": has_delta,
        "last_sha": last_sha,
        "new_sha": new_sha,
        "commit_count": len(commits) if has_delta else 0,
        "commits": commits,
        "changed_files": changed_files,
    }


def _format_step_summary(delta: dict[str, Any]) -> str:
    """Build a concise Markdown summary block for GitHub Actions step summaries."""
    status = "YES (trigger Stage 2)" if delta["has_delta"] else "NO (skip Stage 2)"
    lines = [
        "### Nightly LESSONS Delta Check",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| `has_delta` | `{str(delta['has_delta']).lower()}` ({status}) |",
        f"| `last_sha` | `{delta['last_sha']}` |",
        f"| `new_sha` | `{delta['new_sha']}` |",
        f"| `commit_count` | `{delta['commit_count']}` |",
        f"| `changed_files` | `{len(delta['changed_files'])}` |",
        "",
    ]
    if delta["commits"]:
        lines.append("**Substantive commits in window:**")
        for line in delta["commits"][:20]:
            lines.append(f"- `{line}`")
        if len(delta["commits"]) > 20:
            lines.append(f"- ... ({len(delta['commits']) - 20} more)")
        lines.append("")
    if delta["changed_files"]:
        lines.append("**Changed files (excluding `LESSONS.md`):**")
        for path in delta["changed_files"][:30]:
            lines.append(f"- `{path}`")
        if len(delta["changed_files"]) > 30:
            lines.append(f"- ... ({len(delta['changed_files']) - 30} more)")
        lines.append("")
    return "\n".join(lines)


def write_github_outputs(
    delta: dict[str, Any],
    github_output: str | None = None,
    github_step_summary: str | None = None,
) -> None:
    """Write Stage-1 outputs to GITHUB_OUTPUT and append summary to GITHUB_STEP_SUMMARY."""
    if github_output:
        lines = [
            f"has_delta={str(delta['has_delta']).lower()}",
            f"last_sha={delta['last_sha']}",
            f"new_sha={delta['new_sha']}",
            f"commit_count={delta['commit_count']}",
        ]
        with Path(github_output).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    if github_step_summary:
        summary = _format_step_summary(delta)
        with Path(github_step_summary).open("a", encoding="utf-8") as fh:
            fh.write(summary + "\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Stage-1 delta detection."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".", help="Path to git repository root.")
    parser.add_argument("--lessons-file", default="LESSONS.md", help="Relative path to LESSONS.md.")
    parser.add_argument("--head", default="HEAD", help="Target git revision to inspect.")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    lessons_path = Path(args.lessons_file)
    if not lessons_path.is_absolute():
        lessons_path = repo_root / lessons_path

    lessons_text = lessons_path.read_text(encoding="utf-8")
    last_sha = parse_cursor_sha(lessons_text)
    delta = compute_delta(repo_root, last_sha=last_sha, head=args.head)

    write_github_outputs(
        delta,
        github_output=os.environ.get("GITHUB_OUTPUT"),
        github_step_summary=os.environ.get("GITHUB_STEP_SUMMARY"),
    )
    print(json.dumps(delta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
