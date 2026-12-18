#!/usr/bin/env python3
"""Read-only evidence collector for scCloud's automation-audit skill.

Collects objective local metrics (LOC, workflow hygiene, shellcheck coverage,
recent git churn) and optional GitHub Actions / PR review churn via `gh` CLI.
Zero third-party dependencies; never mutates repository state.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCOPES: dict[str, dict[str, list[str]]] = {
    "review": {
        "workflows": [".github/workflows/pr-review.yml"],
        "code": [".github/prompts/pr-review.md", "scripts/pr_review_agent.py"],
        "tests": ["tests/test_pr_review_agent.py"],
    },
    "preview": {
        "workflows": [".github/workflows/ui-preview.yml"],
        "code": [
            ".github/ui-preview/publish.mjs",
            ".github/ui-preview/record.mjs",
            ".github/ui-preview/seed.mjs",
            ".github/ui-preview/run.sh",
        ],
        "tests": [
            "tests/test_ui_preview.py",
            "tests/test_ui_preview_run_behavior.py",
        ],
    },
    "nightly": {
        "workflows": [".github/workflows/nightly-lessons-review.yml"],
        "code": [
            "scripts/check_lessons_delta.py",
            "scripts/nightly_lessons_agent.py",
            "LESSONS.md",
        ],
        "tests": ["tests/test_nightly_lessons.py"],
    },
    "governance": {
        "workflows": [
            ".github/workflows/ci.yml",
            ".github/workflows/backend-tests.yml",
            ".github/workflows/frontend-ci.yml",
            ".github/workflows/r-engine-ci.yml",
        ],
        "code": [
            "tests/lib/protected_paths_gate.py",
            "scripts/run-checks.sh",
            "AGENTS.md",
            "docs/code-standards.md",
            "docs/contributors.md",
            "docs/subsystems/README.md",
        ],
        "tests": [
            "tests/test_static_contracts.py",
            "tests/test_protected_paths_gate.py",
            "tests/test_promoted_lints.py",
        ],
    },
    "deploy": {
        "workflows": [
            ".github/workflows/docker-publish.yml",
            ".github/workflows/release-please.yml",
            ".github/workflows/deploy-scripts-test.yml",
        ],
        "code": [
            "start.sh",
            "scripts/setup-wizard.sh",
            "scripts/sccloud-ops.sh",
            "scripts/smoke-test-stack.sh",
            "scripts/publish-r-engine-version.sh",
            "scripts/r_mem_monitor.py",
            "scripts/query_mem.sh",
            "backend/scripts/docker-entrypoint.sh",
        ],
        "tests": ["tests/test_start_sh.sh", "tests/test_api.sh"],
    },
}


def find_repo_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return Path(__file__).resolve().parents[4]


def count_lines(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        return len(path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return None


def strip_yaml_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def inspect_workflow(repo_root: Path, rel_path: str) -> dict[str, Any]:
    full = repo_root / rel_path
    if not full.is_file():
        return {"path": rel_path, "missing": True}
    raw = full.read_text(encoding="utf-8", errors="replace")
    clean = strip_yaml_comments(raw)
    name_m = re.search(r"^name:\s*(.+)$", clean, re.MULTILINE)
    return {
        "path": rel_path,
        "name": name_m.group(1).strip().strip("\"'") if name_m else Path(rel_path).stem,
        "lines": len(raw.splitlines()),
        "has_permissions": bool(re.search(r"^\s*permissions\s*:", clean, re.MULTILINE)),
        "has_timeout": bool(re.search(r"^\s*timeout-minutes\s*:", clean, re.MULTILINE)),
        "has_concurrency": bool(re.search(r"^\s*concurrency\s*:", clean, re.MULTILINE)),
        "has_workflow_dispatch": bool(re.search(r"\bworkflow_dispatch\b", clean)),
        "uses_pull_request_target": bool(re.search(r"\bpull_request_target\b", clean)),
        "uses_continue_on_error": bool(re.search(r"continue-on-error\s*:\s*true", clean)),
        "pushes_to_main": bool(re.search(r"git\s+push\b[^\n]*\bmain\b", clean)),
    }


def collect_shell_coverage(repo_root: Path) -> dict[str, Any]:
    """Compare tracked shell scripts against shellcheck/dash checks in workflows."""
    candidates: list[str] = []
    for pattern in (
        "start.sh",
        "scripts/*.sh",
        ".github/ui-preview/*.sh",
        "backend/scripts/*.sh",
        "tests/*.sh",
    ):
        for p in sorted(repo_root.glob(pattern)):
            if p.is_file():
                candidates.append(p.relative_to(repo_root).as_posix())

    wf_files = [
        ".github/workflows/ci.yml",
        ".github/workflows/deploy-scripts-test.yml",
    ]
    wf_texts: dict[str, str] = {}
    for wf in wf_files:
        p = repo_root / wf
        if p.is_file():
            wf_texts[wf] = strip_yaml_comments(p.read_text(encoding="utf-8", errors="replace"))

    covered_by: dict[str, list[str]] = {}
    for script in candidates:
        hits = []
        for wf, text in wf_texts.items():
            # Match script path on a shellcheck/dash/bash line
            for line in text.splitlines():
                if re.search(r"\b(?:shellcheck|dash|bash)\b", line) and script in line:
                    hits.append(Path(wf).name)
                    break
        covered_by[script] = hits

    uncovered = [s for s, wfs in covered_by.items() if not wfs]
    duplicated = {s: wfs for s, wfs in covered_by.items() if len(wfs) > 1}
    return {
        "scripts": covered_by,
        "uncovered": uncovered,
        "duplicated": duplicated,
    }


def collect_git_churn(repo_root: Path, rel_paths: list[str], days: int) -> list[dict[str, Any]]:
    existing = [p for p in rel_paths if (repo_root / p).is_file()]
    if not existing:
        return []
    cmd = [
        "git",
        "-C",
        str(repo_root),
        "log",
        f"--since={days} days ago",
        "--numstat",
        "--format=COMMIT:%H",
        "--",
        *existing,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return []

    per_file: dict[str, dict[str, int]] = {}
    seen_commit_file: set[tuple[str, str]] = set()
    cur_commit = ""
    for line in proc.stdout.splitlines():
        if line.startswith("COMMIT:"):
            cur_commit = line.split(":", 1)[1]
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        add_s, del_s, path = parts
        added = int(add_s) if add_s.isdigit() else 0
        deleted = int(del_s) if del_s.isdigit() else 0
        rec = per_file.setdefault(path, {"commits": 0, "added": 0, "deleted": 0})
        if (cur_commit, path) not in seen_commit_file:
            rec["commits"] += 1
            seen_commit_file.add((cur_commit, path))
        rec["added"] += added
        rec["deleted"] += deleted

    ranked = [
        {"path": p, **stats, "churn": stats["added"] + stats["deleted"]}
        for p, stats in per_file.items()
    ]
    ranked.sort(key=lambda x: (x["commits"], x["churn"]), reverse=True)
    return ranked


def run_gh_json(args: list[str], cwd: Path, timeout: int = 10) -> tuple[Any | None, str | None]:
    if not shutil.which("gh"):
        return None, "gh CLI not installed"
    try:
        proc = subprocess.run(
            ["gh", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"gh timed out after {timeout}s"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        return None, err[0] if err else f"gh exited {proc.returncode}"
    try:
        return json.loads(proc.stdout), None
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from gh: {exc}"


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def collect_gh_signals(repo_root: Path, selected_wf_names: set[str]) -> dict[str, Any]:
    runs, err = run_gh_json(
        [
            "run",
            "list",
            "--limit",
            "60",
            "--json",
            "workflowName,status,conclusion,createdAt,updatedAt,event",
        ],
        cwd=repo_root,
    )
    if err is not None or not isinstance(runs, list):
        return {"available": False, "reason": err or "unknown error"}

    by_wf: dict[str, dict[str, Any]] = {}
    for run in runs:
        wf = str(run.get("workflowName") or "unknown")
        if selected_wf_names and wf not in selected_wf_names:
            continue
        bucket = by_wf.setdefault(
            wf,
            {"total": 0, "success": 0, "failure": 0, "cancelled": 0, "other": 0, "durations_s": []},
        )
        bucket["total"] += 1
        concl = str(run.get("conclusion") or run.get("status") or "").lower()
        if concl == "success":
            bucket["success"] += 1
        elif concl in ("failure", "timed_out"):
            bucket["failure"] += 1
        elif concl == "cancelled":
            bucket["cancelled"] += 1
        else:
            bucket["other"] += 1

        t0 = parse_iso(run.get("createdAt"))
        t1 = parse_iso(run.get("updatedAt"))
        if t0 and t1 and t1 >= t0:
            bucket["durations_s"].append(int((t1 - t0).total_seconds()))

    wf_summary = []
    for wf, st in sorted(by_wf.items()):
        med = int(statistics.median(st["durations_s"])) if st["durations_s"] else None
        wf_summary.append(
            {
                "workflow": wf,
                "total": st["total"],
                "success": st["success"],
                "failure": st["failure"],
                "cancelled": st["cancelled"],
                "other": st["other"],
                "median_duration_s": med,
            }
        )

    prs, pr_err = run_gh_json(
        [
            "pr",
            "list",
            "--state",
            "all",
            "--limit",
            "15",
            "--json",
            "number,title,state,reviews,commits",
        ],
        cwd=repo_root,
    )
    pr_churn: list[dict[str, Any]] = []
    if pr_err is None and isinstance(prs, list):
        for pr in prs:
            reviews = pr.get("reviews") or []
            bot_reviews = [
                r
                for r in reviews
                if "bot" in str((r.get("author") or {}).get("login") or "").lower()
                or str((r.get("author") or {}).get("login") or "").lower() == "github-actions"
            ]
            pr_churn.append(
                {
                    "number": pr.get("number"),
                    "state": pr.get("state"),
                    "commits": len(pr.get("commits") or []),
                    "total_reviews": len(reviews),
                    "bot_reviews": len(bot_reviews),
                    "title": str(pr.get("title") or "")[:60],
                }
            )
        pr_churn.sort(key=lambda x: (x["bot_reviews"], x["commits"]), reverse=True)

    return {
        "available": True,
        "workflows": wf_summary,
        "recent_pr_churn": pr_churn[:8],
        "pr_error": pr_err,
    }


def collect_report(repo_root: Path, scope: str, days: int, use_gh: bool) -> dict[str, Any]:
    selected_scopes = list(SCOPES.keys()) if scope == "all" else [scope]

    layers: list[dict[str, Any]] = []
    all_workflows: list[str] = []
    all_tracked_paths: list[str] = []

    for sc in selected_scopes:
        spec = SCOPES[sc]
        wf_items = []
        code_items = []
        test_items = []
        for p in spec["workflows"]:
            all_workflows.append(p)
            all_tracked_paths.append(p)
            wf_items.append({"path": p, "lines": count_lines(repo_root / p)})
        for p in spec["code"]:
            all_tracked_paths.append(p)
            code_items.append({"path": p, "lines": count_lines(repo_root / p)})
        for p in spec["tests"]:
            all_tracked_paths.append(p)
            test_items.append({"path": p, "lines": count_lines(repo_root / p)})

        wf_loc = sum(x["lines"] or 0 for x in wf_items)
        code_loc = sum(x["lines"] or 0 for x in code_items)
        test_loc = sum(x["lines"] or 0 for x in test_items)
        layers.append(
            {
                "scope": sc,
                "workflow_loc": wf_loc,
                "code_loc": code_loc,
                "test_loc": test_loc,
                "total_loc": wf_loc + code_loc + test_loc,
                "files": wf_items + code_items + test_items,
            }
        )

    # Also include any untracked-in-inventory .github/workflows/*.yml when scope == all
    if scope == "all":
        wf_dir = repo_root / ".github" / "workflows"
        if wf_dir.is_dir():
            for p in sorted(wf_dir.glob("*.y*ml")):
                rel = p.relative_to(repo_root).as_posix()
                if rel not in all_workflows:
                    all_workflows.append(rel)
                    all_tracked_paths.append(rel)

    workflow_hygiene = [inspect_workflow(repo_root, p) for p in all_workflows]
    selected_wf_names = {
        w["name"] for w in workflow_hygiene if not w.get("missing") and w.get("name")
    }
    shell_cov = collect_shell_coverage(repo_root) if scope in ("all", "governance", "deploy", "preview") else None
    git_churn = collect_git_churn(repo_root, sorted(set(all_tracked_paths)), days=days)
    gh_signals = (
        collect_gh_signals(repo_root, selected_wf_names if scope != "all" else set())
        if use_gh
        else {"available": False, "reason": "skipped via --no-gh"}
    )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo_root": str(repo_root),
        "scope": scope,
        "days": days,
        "layers": layers,
        "workflow_hygiene": workflow_hygiene,
        "shell_coverage": shell_cov,
        "git_churn_top12": git_churn[:12],
        "gh_signals": gh_signals,
    }


def render_markdown(data: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"# Automation Health Snapshot (scope={data['scope']}, days={data['days']})")
    lines.append(f"- Repo: `{data['repo_root']}`")
    lines.append(f"- Collected at (UTC): `{data['generated_at']}`")
    lines.append("")

    lines.append("## 1. Automation Footprint (LOC)")
    lines.append("| Layer | Workflows | Code/Docs | Tests | Total |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for layer in data["layers"]:
        lines.append(
            f"| `{layer['scope']}` | {layer['workflow_loc']} | {layer['code_loc']} | "
            f"{layer['test_loc']} | {layer['total_loc']} |"
        )
    lines.append("")

    lines.append("## 2. Workflow Hygiene Matrix")
    lines.append(
        "| Workflow | LOC | permissions | timeout | concurrency | dispatch | pr_target | continue-on-error | push main |"
    )
    lines.append("| --- | ---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    yn = lambda v: "yes" if v else "NO"
    flag = lambda v: "YES" if v else "-"
    for w in data["workflow_hygiene"]:
        if w.get("missing"):
            lines.append(f"| `{w['path']}` | MISSING | - | - | - | - | - | - | - |")
            continue
        lines.append(
            f"| `{Path(w['path']).name}` | {w['lines']} | {yn(w['has_permissions'])} | "
            f"{yn(w['has_timeout'])} | {yn(w['has_concurrency'])} | "
            f"{yn(w['has_workflow_dispatch'])} | {flag(w['uses_pull_request_target'])} | "
            f"{flag(w['uses_continue_on_error'])} | {flag(w['pushes_to_main'])} |"
        )
    lines.append("")

    if data["shell_coverage"] is not None:
        sc = data["shell_coverage"]
        lines.append("## 3. ShellCheck / Syntax Coverage")
        lines.append(f"- Uncovered shell scripts: `{sc['uncovered'] or 'none'}`")
        lines.append(f"- Checked in multiple workflows: `{sc['duplicated'] or 'none'}`")
        lines.append("")

    lines.append(f"## 4. Top Git Churn (last {data['days']} days)")
    if data["git_churn_top12"]:
        lines.append("| File | Commits | +Lines | -Lines | Total Churn |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for item in data["git_churn_top12"]:
            lines.append(
                f"| `{item['path']}` | {item['commits']} | +{item['added']} | "
                f"-{item['deleted']} | {item['churn']} |"
            )
    else:
        lines.append("- No automation file commits in window.")
    lines.append("")

    gh = data["gh_signals"]
    lines.append("## 5. GitHub Actions & PR Bot Churn")
    if not gh.get("available"):
        lines.append(f"- Not run: {gh.get('reason')}")
    else:
        if gh["workflows"]:
            lines.append("| Workflow | Runs | Success | Fail | Cancel | Median Dur(s) |")
            lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
            for wf in gh["workflows"]:
                dur = wf["median_duration_s"] if wf["median_duration_s"] is not None else "-"
                lines.append(
                    f"| {wf['workflow']} | {wf['total']} | {wf['success']} | "
                    f"{wf['failure']} | {wf['cancelled']} | {dur} |"
                )
            lines.append("")
        if gh["recent_pr_churn"]:
            lines.append("| PR | State | Commits | Total Reviews | Bot Reviews | Title |")
            lines.append("| --- | --- | ---: | ---: | ---: | --- |")
            for pr in gh["recent_pr_churn"]:
                lines.append(
                    f"| #{pr['number']} | {pr['state']} | {pr['commits']} | "
                    f"{pr['total_reviews']} | {pr['bot_reviews']} | {pr['title']} |"
                )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect read-only automation health metrics for scCloud.")
    parser.add_argument(
        "--scope",
        choices=["all", *SCOPES.keys()],
        default="all",
        help="Automation layer to inspect (default: all).",
    )
    parser.add_argument("--days", type=int, default=30, help="Git churn lookback window in days.")
    parser.add_argument("--repo", default=None, help="Explicit path to repository root.")
    parser.add_argument("--no-gh", action="store_true", help="Skip GitHub CLI remote queries.")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of Markdown.")
    args = parser.parse_args(argv)

    repo_root = find_repo_root(args.repo)
    report = collect_report(repo_root=repo_root, scope=args.scope, days=args.days, use_gh=not args.no_gh)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
