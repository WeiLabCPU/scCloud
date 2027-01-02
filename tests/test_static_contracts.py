"""Zero-dependency static contract tests and self-explanatory linters for scCloud."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

GOVERNANCE_DOCS: tuple[str, ...] = (
    "CLAUDE.md",
    "AGENTS.md",
    "LESSONS.md",
    "docs/code-standards.md",
    "docs/contributors.md",
    "docs/subsystems/README.md",
    "docs/MAINTAINERS.md",
)

AUTH_KEYS_PATTERN = re.compile(
    r"""\b(?:localStorage|sessionStorage)\.(?:getItem|setItem|removeItem)\(\s*["'`](?:access_token|refresh_token|is_guest|role|username)["'`]"""
)
RAW_API_FETCH_PATTERN = re.compile(r"""\bfetch\(\s*["'`]/api/""")
LEGACY_RAW_FETCH_ALLOWLIST: frozenset[str] = frozenset(
    {
        "frontend/src/app/components/AuthModal.tsx",
        "frontend/src/app/components/AnnotateResult.tsx",
    }
)

TEMPFILE_FUNCS: frozenset[str] = frozenset(
    {"NamedTemporaryFile", "TemporaryDirectory", "mkdtemp", "mkstemp"}
)
DISALLOWED_LINT_NET_MODULES: frozenset[str] = frozenset(
    {"urllib.request", "http.client", "socket", "requests", "httpx", "aiohttp"}
)
LESSONS_CURSOR_RE = re.compile(
    r"^<!-- reviewed-through: [0-9a-f]{7,40} \(\d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{4}\) -->$"
)
SEEN_RE = re.compile(r"-\s+Seen\s+(\d+)×\s+\(\d{4}-\d{2}-\d{2}[^)]*\)")
FENCE_RE = re.compile(r"(```|~~~)[\s\S]*?\1", re.MULTILINE)
MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def strip_ts_comments(source: str) -> str:
    """Strip // and /* */ TypeScript comments while preserving line count and string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    state = "code"
    quote = ""
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if state == "code":
            if ch in ("'", '"', "`"):
                state = "string"
                quote = ch
                out.append(ch)
                i += 1
            elif ch == "/" and nxt == "/":
                state = "line_comment"
                out.append("  ")
                i += 2
            elif ch == "/" and nxt == "*":
                state = "block_comment"
                out.append("  ")
                i += 2
            else:
                out.append(ch)
                i += 1
        elif state == "string":
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
            elif ch == quote:
                state = "code"
                i += 1
            else:
                i += 1
        elif state == "line_comment":
            if ch == "\n":
                state = "code"
                out.append("\n")
            else:
                out.append(" ")
            i += 1
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                out.append("  ")
                i += 2
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
    return "".join(out)


def check_governance_links(doc_path: Path, repo_root: Path = REPO_ROOT) -> list[str]:
    """Validate that all relative Markdown links inside a governance doc resolve on disk."""
    raw = doc_path.read_text(encoding="utf-8")
    stripped = FENCE_RE.sub("", raw)
    errors: list[str] = []
    for match in MD_LINK_RE.finditer(stripped):
        target = match.group(1)
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        file_part = target.split("#", 1)[0].split("?", 1)[0]
        if not file_part:
            continue
        resolved = (doc_path.parent / file_part).resolve()
        try:
            resolved.relative_to(repo_root.resolve())
        except ValueError:
            errors.append(
                f"{doc_path.relative_to(repo_root)}: link target '{target}' escapes repository root."
            )
            continue
        if not resolved.exists():
            errors.append(
                f"{doc_path.relative_to(repo_root)}: dead link '{target}' (missing {resolved.relative_to(repo_root)})."
            )
    return errors


def check_lessons_text(text: str) -> list[str]:
    """Validate LESSONS.md header cursor, section headings, Seen N× rules, and Seen>=3× promotion invariant."""
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or not LESSONS_CURSOR_RE.match(lines[0].strip()):
        errors.append(
            "LESSONS.md line 1 must match "
            "'<!-- reviewed-through: <short_sha> (YYYY-MM-DD HH:mm +0800) -->'."
        )

    active_hdr = "## 活跃观察教训（Active Lessons）"
    archived_hdr = "## 已晋升至代码标准（Moved to the code standards）"
    if active_hdr not in text:
        errors.append(f"LESSONS.md missing required section heading: '{active_hdr}'.")
    if archived_hdr not in text:
        errors.append(f"LESSONS.md missing required section heading: '{archived_hdr}'.")
    if errors:
        return errors

    active_part = text.split(active_hdr, 1)[1].split(archived_hdr, 1)[0].strip()
    archived_part = text.split(archived_hdr, 1)[1].strip()

    active_lines = [
        ln for ln in active_part.splitlines() if ln.strip() and ln.strip() != "---"
    ]
    if active_lines and active_lines[0].strip() == "- 暂无活跃观察项。":
        if not archived_part or archived_part == "- 暂无。":
            errors.append(
                "LESSONS.md has no active lessons; archived section must contain promoted items."
            )
        return errors

    entries: list[str] = []
    current: list[str] = []
    for ln in active_lines:
        if re.match(r"^(?:\d+\.\s+\*\*|-\s+\*\*)", ln):
            if current:
                entries.append("\n".join(current))
            current = [ln]
        elif current:
            current.append(ln)
    if current:
        entries.append("\n".join(current))

    if not entries:
        errors.append(
            "LESSONS.md Active Lessons section must either state '- 暂无活跃观察项。' or contain valid entries with '- Seen N× (YYYY-MM-DD)'."
        )
        return errors

    for idx, entry in enumerate(entries, start=1):
        match = SEEN_RE.search(entry)
        if not match:
            errors.append(
                f"LESSONS.md active entry #{idx} is missing '- Seen N× (YYYY-MM-DD)' counter."
            )
            continue
        seen_count = int(match.group(1))
        if seen_count >= 3:
            errors.append(
                f"LESSONS.md active entry #{idx} has Seen {seen_count}× (>= 3): "
                "promote it into docs/code-standards.md + static/unit guard and move the entry to the archived section."
            )
        elif seen_count < 1:
            errors.append(f"LESSONS.md active entry #{idx} has invalid Seen count {seen_count}.")
    return errors


def check_workflow_pull_request_target(rel_path: str, yaml_text: str) -> list[str]:
    """Ensure pull_request_target workflows never check out untrusted PR head/merge refs."""
    non_comment_lines = [ln.split("#", 1)[0] for ln in yaml_text.splitlines()]
    joined = "\n".join(non_comment_lines)
    if not re.search(r"\bpull_request_target\b", joined):
        return []

    errors: list[str] = []
    for lineno, line in enumerate(non_comment_lines, start=1):
        if re.search(r"\bref:\s*.*(?:refs/pull/|github\.event\.pull_request\.head)", line):
            errors.append(
                f"{rel_path}:{lineno}: unsafe checkout under pull_request_target ('{line.strip()}'). "
                "Use `ref: ${{ github.event.pull_request.base.sha }}` with `persist-credentials: false` instead."
            )
    return errors


def scan_frontend_source(rel_path: str, ts_source: str) -> list[str]:
    """Scan one frontend TS/TSX file for auth-storage boundary and raw /api/ fetch violations."""
    errors: list[str] = []
    stripped = strip_ts_comments(ts_source)
    norm_path = rel_path.replace("\\", "/")

    for lineno, line in enumerate(stripped.splitlines(), start=1):
        if norm_path != "frontend/src/app/lib/api.ts":
            if AUTH_KEYS_PATTERN.search(line):
                errors.append(
                    f"{norm_path}:{lineno}: direct auth storage access outside frontend/src/app/lib/api.ts. "
                    "Use `getAuthItem`, `saveAuthData`, `moveGuestToUser`, or `logout` from `frontend/src/app/lib/api.ts`."
                )
        if not norm_path.startswith("frontend/src/app/lib/") and norm_path not in LEGACY_RAW_FETCH_ALLOWLIST:
            if RAW_API_FETCH_PATTERN.search(line):
                errors.append(
                    f"{norm_path}:{lineno}: raw `fetch(\"/api/...\")` outside `frontend/src/app/lib/`. "
                    "Use `apiFetch` (or `api.ts` helpers) in `frontend/src/app/lib/api.ts` so JWT/refresh lock applies."
                )
    return errors


def scan_backend_tmp_ast(rel_path: str, py_source: str) -> list[str]:
    """AST-scan backend Python file for tempfile calls without explicit off-/tmp dir=."""
    tree = ast.parse(py_source, filename=rel_path)
    tempfile_aliases: set[str] = set()
    direct_funcs: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "tempfile":
                    tempfile_aliases.add(alias.asname or "tempfile")
        elif isinstance(node, ast.ImportFrom) and node.module == "tempfile":
            for alias in node.names:
                if alias.name in TEMPFILE_FUNCS:
                    direct_funcs.add(alias.asname or alias.name)

    if not tempfile_aliases and not direct_funcs:
        return []

    errors: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        matched_func = False
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            if node.func.value.id in tempfile_aliases and node.func.attr in TEMPFILE_FUNCS:
                matched_func = True
        elif isinstance(node.func, ast.Name) and node.func.id in direct_funcs:
            matched_func = True
        if not matched_func:
            continue

        dir_kw = next((kw for kw in node.keywords if kw.arg == "dir"), None)
        bad_reason = None
        if dir_kw is None:
            bad_reason = "missing explicit `dir=` argument (defaults to 128MB `/tmp` tmpfs)"
        elif isinstance(dir_kw.value, ast.Constant):
            if dir_kw.value.value is None or (
                isinstance(dir_kw.value.value, str)
                and (dir_kw.value.value == "/tmp" or dir_kw.value.value.startswith("/tmp/"))
            ):
                bad_reason = f"uses disallowed `/tmp` path ({dir_kw.value.value!r})"

        if bad_reason:
            errors.append(
                f"{rel_path}:{node.lineno}: tempfile call {bad_reason}. "
                "Pass `dir=get_settings().tmp_root` (`export_tmp_dir` / `upload_chunk_dir` / `inspect_tmp_dir`) from `backend/app/config.py`."
            )
    return errors


def _is_disallowed_net_module(mod_name: str | None) -> bool:
    """Return True if mod_name matches any disallowed external network module."""
    if not mod_name:
        return False
    return any(
        mod_name == blocked or mod_name.startswith(f"{blocked}.")
        for blocked in DISALLOWED_LINT_NET_MODULES
    )


def check_promoted_lints_source(rel_path: str, py_source: str) -> list[str]:
    """Validate structure and zero-network contract of tests/test_promoted_lints.py."""
    try:
        tree = ast.parse(py_source, filename=rel_path)
    except SyntaxError as exc:
        return [
            f"{rel_path}:{exc.lineno or 1}: syntax error in promoted lint module: {exc.msg}."
        ]

    errors: list[str] = []
    has_promoted_class = False
    has_test_method = False

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "PromotedLintsTest":
            has_promoted_class = True
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    has_test_method = True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_disallowed_net_module(alias.name):
                    errors.append(
                        f"{rel_path}:{node.lineno}: disallowed network import '{alias.name}' in promoted lints. "
                        "Use stdlib AST/regex scans on local files instead."
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imports_urllib_request = mod == "urllib" and any(
                alias.name == "request" for alias in node.names
            )
            if _is_disallowed_net_module(mod) or imports_urllib_request:
                errors.append(
                    f"{rel_path}:{node.lineno}: disallowed network import from '{mod}' in promoted lints. "
                    "Use stdlib AST/regex scans on local files instead."
                )

    if not has_promoted_class:
        errors.append(
            f"{rel_path}:1: missing required `class PromotedLintsTest(unittest.TestCase)`."
        )
    elif not has_test_method:
        errors.append(
            f"{rel_path}:1: `PromotedLintsTest` must define at least one `test_*` method."
        )
    return errors


def check_ci_workflow_split(ci_wf_text: str) -> list[str]:
    """Ensure ci.yml runs protected_paths_gate and static-contracts in independent jobs."""
    errors: list[str] = []
    jobs_match = re.search(r"^jobs:\s*$", ci_wf_text, re.MULTILINE)
    if not jobs_match:
        return [".github/workflows/ci.yml missing top-level jobs: section."]
    jobs_body = ci_wf_text[jobs_match.end() :]
    job_blocks: dict[str, str] = {}
    current_job: str | None = None
    buf: list[str] = []
    for line in jobs_body.splitlines():
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            if current_job is not None:
                job_blocks[current_job] = "\n".join(buf)
            current_job = m.group(1)
            buf = []
        elif current_job is not None:
            buf.append(line)
    if current_job is not None:
        job_blocks[current_job] = "\n".join(buf)

    gate_jobs = [name for name, body in job_blocks.items() if "protected_paths_gate.py" in body]
    contract_jobs = [
        name for name, body in job_blocks.items() if "unittest discover -s tests" in body
    ]
    if "governance" not in gate_jobs:
        errors.append(".github/workflows/ci.yml must keep the 'governance' job running protected_paths_gate.py.")
    if not contract_jobs:
        errors.append(".github/workflows/ci.yml must run static-contracts unit tests.")
    overlap = set(gate_jobs) & set(contract_jobs)
    if overlap:
        errors.append(
            f".github/workflows/ci.yml couples protected_paths_gate.py and static-contracts tests in the same job ({sorted(overlap)}); "
            "split them into independent parallel jobs so missing maintainer-approved never skips static contract checks."
        )
    for name in contract_jobs:
        if re.search(r"^\s*needs:\s*.*governance\b", job_blocks[name], re.MULTILINE):
            errors.append(
                f".github/workflows/ci.yml job '{name}' must not depend on 'governance' via needs:."
            )
    return errors


def check_r_engine_layered_build(
    dockerfile_text: str,
    dockerignore_text: str,
    publish_wf_text: str,
    r_ci_wf_text: str,
) -> list[str]:
    """Validate layered r-engine cloud build invariants against drift or layer accumulation."""
    errors: list[str] = []
    base_arg_re = re.compile(
        r"^ARG\s+R_BASE_IMAGE=\S+@sha256:[0-9a-f]{64}\s*$", re.MULTILINE
    )
    if not base_arg_re.search(dockerfile_text):
        errors.append(
            "r-engine/Dockerfile must pin ARG R_BASE_IMAGE to an immutable @sha256:<64-hex> digest "
            "(never float :latest as FROM base, which would stack layers on every publish)."
        )
    if re.search(r"^\s*FROM\s+\S*:latest\b", dockerfile_text, re.MULTILINE):
        errors.append("r-engine/Dockerfile must not FROM a floating :latest tag.")
    if re.search(r"^\s*COPY\b.*\br-library\b", dockerfile_text, re.MULTILINE):
        errors.append(
            "r-engine/Dockerfile must not COPY r-library/ (keep full rebuild recipe in r-engine/Dockerfile.base)."
        )
    if not re.search(r"^\s*USER\s+rengine\s*$", dockerfile_text, re.MULTILINE):
        errors.append("r-engine/Dockerfile must drop privileges back to USER rengine.")
    if re.search(r"rm\s+-rf\s+/app/data\b", dockerfile_text):
        errors.append(
            "r-engine/Dockerfile must not rm -rf /app/data (preserves prebuilt /app/data/ref inside base image)."
        )

    ignore_lines = {line.strip() for line in dockerignore_text.splitlines()}
    if "data/cistarget/*" not in ignore_lines:
        errors.append("r-engine/.dockerignore must exclude data/cistarget/*.")
    if "r-library/" not in ignore_lines:
        errors.append("r-engine/.dockerignore must exclude r-library/ from layered build context.")

    if "r-engine/**" not in publish_wf_text or "sccloud-r-engine" not in publish_wf_text:
        errors.append(
            ".github/workflows/docker-publish.yml must trigger on r-engine/** and publish sccloud-r-engine."
        )
    if "tests/test_scenic_outputs.R" not in r_ci_wf_text or "tests/r/test_*.R" not in r_ci_wf_text:
        errors.append(
            ".github/workflows/r-engine-ci.yml must run tests/test_scenic_outputs.R and discover tests/r/test_*.R."
        )
    if "/health" not in r_ci_wf_text or "BRPOP scc:heavyqueue" not in r_ci_wf_text:
        errors.append(
            ".github/workflows/r-engine-ci.yml must smoke-test Plumber /health and worker BRPOP scc:heavyqueue readiness."
        )
    return errors


def check_compose_r_engine_data_mounts(compose_text: str) -> list[str]:
    """Ensure docker-compose.yml does not shadow /app/data/ref with a whole ./r-engine/data mount."""
    errors: list[str] = []
    if re.search(r"^\s*-\s+\./r-engine/data:/app/data(?::[^\s#]+)?\s*(?:#.*)?$", compose_text, re.MULTILINE):
        errors.append(
            "docker-compose.yml must not mount './r-engine/data:/app/data' directly "
            "(it shadows image-baked /app/data/ref used by SingleR and inferCNV). "
            "Mount subdirectories (cistarget, datasets, examples) individually instead."
        )
    for subdir in ("cistarget", "datasets", "examples"):
        expected = f"./r-engine/data/{subdir}:/app/data/{subdir}:ro"
        if compose_text.count(expected) < 2:
            errors.append(
                f"docker-compose.yml must mount '{expected}' on both r-engine and r-engine-worker."
            )
    return errors


def check_nginx_and_r_cache_contracts(
    nginx_main_text: str,
    compose_text: str,
    server_compose_text: str,
    publish_wf_text: str,
    r_dockerfile_text: str,
) -> list[str]:
    """Ensure Nginx caps worker_processes + stop_grace_period and r-engine uses GHCR registry cache."""
    errors: list[str] = []
    m_workers = re.search(r"^\s*worker_processes\s+([0-9]+|auto)\s*;", nginx_main_text, re.MULTILINE)
    if not m_workers or m_workers.group(1) == "auto" or int(m_workers.group(1)) > 16:
        errors.append(
            "nginx/nginx.main.conf must set an explicit small numeric `worker_processes` (<= 16, not `auto`) "
            "so high-core hosts do not hit pids_limit: 128 or stall nginx shutdown."
        )
    for fname, body in (
        ("docker-compose.yml", compose_text),
        ("docker-compose.server.yml", server_compose_text),
    ):
        if "./nginx/nginx.main.conf:/etc/nginx/nginx.conf:ro" not in body:
            errors.append(
                f"{fname} must mount './nginx/nginx.main.conf:/etc/nginx/nginx.conf:ro' on the nginx/web service."
            )
        if not re.search(r"^\s*stop_grace_period:\s*\S+", body, re.MULTILINE):
            errors.append(
                f"{fname} must set `stop_grace_period:` on the nginx/web service to cap upgrade downtime."
            )
    if "cache_mode: registry" not in publish_wf_text or "type=registry,ref=${BASE}:buildcache" not in publish_wf_text:
        errors.append(
            ".github/workflows/docker-publish.yml must enable GHCR registry cache (`cache_mode: registry` + `type=registry,ref=${BASE}:buildcache`) for r-engine."
        )
    data_pos = r_dockerfile_text.find("COPY --chown=rengine:rengine data/ /app/data/")
    r_code_pos = r_dockerfile_text.find("COPY --chown=rengine:rengine R/ /app/R/")
    if data_pos == -1 or r_code_pos == -1 or data_pos > r_code_pos:
        errors.append(
            "r-engine/Dockerfile must place `COPY --chown=rengine:rengine data/ /app/data/` before `COPY --chown=rengine:rengine R/ /app/R/` "
            "so editing R scripts preserves the data layer cache."
        )
    return errors


class StaticContractsTest(unittest.TestCase):
    def test_governance_routing_and_links(self) -> None:
        claude_text = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertEqual([ln.strip() for ln in claude_text.splitlines() if ln.strip()], ["@AGENTS.md", "@LESSONS.md"])

        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        agent_lines = agents_text.splitlines()
        self.assertGreaterEqual(len(agent_lines), 25, "AGENTS.md must be at least 25 lines.")
        self.assertLessEqual(len(agent_lines), 35, "AGENTS.md thin router must stay <= 35 lines.")
        for required_ref in (
            "docs/subsystems/README.md",
            "docs/code-standards.md",
            "docs/contributors.md",
            "LESSONS.md",
            "sh ./scripts/run-checks.sh",
        ):
            self.assertIn(required_ref, agents_text)

        dead_links: list[str] = []
        for rel in GOVERNANCE_DOCS:
            doc = REPO_ROOT / rel
            self.assertTrue(doc.is_file(), f"Missing governance doc: {rel}")
            dead_links.extend(check_governance_links(doc, REPO_ROOT))
        self.assertEqual(dead_links, [], "\n".join(dead_links))

    def test_lessons_structure_and_promotion_invariant(self) -> None:
        lessons_text = (REPO_ROOT / "LESSONS.md").read_text(encoding="utf-8")
        self.assertEqual(check_lessons_text(lessons_text), [])

    def test_workflow_pull_request_target_safety(self) -> None:
        violations: list[str] = []
        workflows_dir = REPO_ROOT / ".github" / "workflows"
        for wf in sorted(workflows_dir.glob("*.y*ml")):
            rel = wf.relative_to(REPO_ROOT).as_posix()
            violations.extend(check_workflow_pull_request_target(rel, wf.read_text(encoding="utf-8")))
        self.assertEqual(violations, [], "\n".join(violations))

    def test_frontend_auth_storage_and_api_layering(self) -> None:
        violations: list[str] = []
        fe_src = REPO_ROOT / "frontend" / "src"
        for path in sorted(list(fe_src.rglob("*.ts")) + list(fe_src.rglob("*.tsx"))):
            rel = path.relative_to(REPO_ROOT).as_posix()
            violations.extend(scan_frontend_source(rel, path.read_text(encoding="utf-8")))
        self.assertEqual(violations, [], "\n".join(violations))

    def test_backend_tmp_storage_ast_guard(self) -> None:
        violations: list[str] = []
        be_app = REPO_ROOT / "backend" / "app"
        for path in sorted(be_app.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            violations.extend(scan_backend_tmp_ast(rel, path.read_text(encoding="utf-8")))
        self.assertEqual(violations, [], "\n".join(violations))

    def test_linter_positive_and_negative_self_checks(self) -> None:
        # 1. LESSONS Seen >= 3x caught cleanly
        bad_lessons = (
            "<!-- reviewed-through: c4be212 (2026-11-30 15:10 +0800) -->\n"
            "## 活跃观察教训（Active Lessons）\n\n"
            "1. **重复踩坑条目**\n"
            "   - Seen 3× (2026-11-30)\n\n"
            "## 已晋升至代码标准（Moved to the code standards）\n"
            "- 历史已晋升规则\n"
        )
        errs = check_lessons_text(bad_lessons)
        self.assertTrue(any("docs/code-standards.md" in e and "Seen 3×" in e for e in errs))

        # 2. pull_request_target unsafe checkout caught cleanly
        bad_wf = (
            "on:\n  pull_request_target:\n    types: [opened]\n"
            "jobs:\n  r:\n    steps:\n      - uses: actions/checkout@v4\n"
            "        with:\n          ref: refs/pull/${{ github.event.pull_request.number }}/merge\n"
        )
        wf_errs = check_workflow_pull_request_target(".github/workflows/bad.yml", bad_wf)
        self.assertTrue(any("base.sha" in e for e in wf_errs))

        # 3. Frontend auth storage & raw fetch violations vs comment exclusion
        bad_ts = 'const tok = localStorage.getItem("access_token");\nawait fetch("/api/projects");\n'
        fe_errs = scan_frontend_source("frontend/src/app/components/Demo.tsx", bad_ts)
        self.assertEqual(len(fe_errs), 2)
        self.assertTrue(all("frontend/src/app/lib/api.ts" in e for e in fe_errs))

        commented_ts = '// localStorage.getItem("access_token")\n/* fetch("/api/projects") */\n'
        self.assertEqual(scan_frontend_source("frontend/src/app/components/Demo.tsx", commented_ts), [])

        # 4. Backend tempfile AST guard negative vs positive
        bad_py = "import tempfile\n\ndef f():\n    return tempfile.mkdtemp()\n"
        py_errs = scan_backend_tmp_ast("backend/app/demo.py", bad_py)
        self.assertTrue(any("get_settings().tmp_root" in e for e in py_errs))

        good_py = (
            "import tempfile\nfrom app.config import get_settings\n\n"
            "def f():\n    return tempfile.mkdtemp(dir=get_settings().tmp_root)\n"
        )
        self.assertEqual(scan_backend_tmp_ast("backend/app/demo.py", good_py), [])

        # 5. Promoted lints integrity guard positive & negative checks
        missing_cls = "import unittest\nclass Other(unittest.TestCase):\n    def test_x(self): pass\n"
        self.assertTrue(
            any("PromotedLintsTest" in e for e in check_promoted_lints_source("tests/test_promoted_lints.py", missing_cls))
        )
        net_imp = (
            "import unittest\nimport urllib.request\n"
            "class PromotedLintsTest(unittest.TestCase):\n    def test_x(self): pass\n"
        )
        self.assertTrue(
            any("urllib.request" in e for e in check_promoted_lints_source("tests/test_promoted_lints.py", net_imp))
        )
        good_lint = (
            "import unittest\n"
            "class PromotedLintsTest(unittest.TestCase):\n    def test_x(self): pass\n"
        )
        self.assertEqual(
            check_promoted_lints_source("tests/test_promoted_lints.py", good_lint), []
        )

        # 6. ci.yml job split positive & negative checks
        coupled_ci = (
            "jobs:\n"
            "  governance:\n"
            "    steps:\n"
            "      - run: python3 tests/lib/protected_paths_gate.py\n"
            "      - run: python3 -m unittest discover -s tests -p 'test_*.py' -v\n"
        )
        self.assertTrue(any("split them" in e for e in check_ci_workflow_split(coupled_ci)))

        dependent_ci = (
            "jobs:\n"
            "  governance:\n"
            "    steps:\n"
            "      - run: python3 tests/lib/protected_paths_gate.py\n"
            "  static-contracts:\n"
            "    needs: governance\n"
            "    steps:\n"
            "      - run: python3 -m unittest discover -s tests -p 'test_*.py' -v\n"
        )
        self.assertTrue(any("must not depend" in e for e in check_ci_workflow_split(dependent_ci)))

        good_ci = (
            "jobs:\n"
            "  governance:\n"
            "    steps:\n"
            "      - run: python3 tests/lib/protected_paths_gate.py\n"
            "  static-contracts:\n"
            "    steps:\n"
            "      - run: python3 -m unittest discover -s tests -p 'test_*.py' -v\n"
        )
        self.assertEqual(check_ci_workflow_split(good_ci), [])

        # 7. Layered r-engine build contract negative & positive checks
        good_r_df = (
            "ARG R_BASE_IMAGE=ghcr.io/weilabcpu/sccloud-r-engine@sha256:" + "a" * 64 + "\n"
            "FROM ${R_BASE_IMAGE}\n"
            "COPY --chown=rengine:rengine R/ /app/R/\n"
            "USER rengine\n"
        )
        good_r_ign = "data/cistarget/*\n!data/cistarget/README.md\nr-library/\n"
        good_pub = 'paths:\n  - "r-engine/**"\nimage: sccloud-r-engine\n'
        good_rci = (
            "Rscript tests/test_scenic_outputs.R\n"
            "for f in tests/r/test_*.R; do echo $f; done\n"
            "curl http://127.0.0.1:18787/health\n"
            "grep -q 'BRPOP scc:heavyqueue'\n"
        )
        self.assertEqual(
            check_r_engine_layered_build(good_r_df, good_r_ign, good_pub, good_rci), []
        )
        bad_r_df = "FROM ghcr.io/weilabcpu/sccloud-r-engine:latest\nCOPY r-library/ /lib/\nRUN rm -rf /app/data\n"
        r_errs = check_r_engine_layered_build(bad_r_df, "", "", "")
        self.assertTrue(any("@sha256" in e for e in r_errs))
        self.assertTrue(any("r-library" in e for e in r_errs))
        self.assertTrue(any("USER rengine" in e for e in r_errs))
        self.assertTrue(any("/app/data" in e for e in r_errs))
        self.assertTrue(any("docker-publish.yml" in e for e in r_errs))
        self.assertTrue(any("r-engine-ci.yml" in e for e in r_errs))

        # 8. Nginx worker cap & r-engine registry cache positive & negative checks
        good_nginx = "user nginx;\nworker_processes 4;\n"
        good_comp = "volumes:\n  - ./nginx/nginx.main.conf:/etc/nginx/nginx.conf:ro\nstop_grace_period: 5s\n"
        good_pub_cache = "cache_mode: registry\ntype=registry,ref=${BASE}:buildcache\n"
        good_df_order = "COPY --chown=rengine:rengine data/ /app/data/\nCOPY --chown=rengine:rengine R/ /app/R/\n"
        self.assertEqual(
            check_nginx_and_r_cache_contracts(
                good_nginx, good_comp, good_comp, good_pub_cache, good_df_order
            ),
            [],
        )
        bad_opt_errs = check_nginx_and_r_cache_contracts(
            "worker_processes auto;\n",
            "volumes:\n  - ./nginx/nginx.bridge.conf:/etc/nginx/conf.d/default.conf:ro\n",
            "volumes:\n  - ./nginx/nginx.conf:/etc/nginx/conf.d/default.conf:ro\n",
            "use_gha_cache: false\n",
            "COPY --chown=rengine:rengine R/ /app/R/\nCOPY --chown=rengine:rengine data/ /app/data/\n",
        )
        self.assertTrue(any("worker_processes" in e for e in bad_opt_errs))
        self.assertTrue(any("docker-compose.yml" in e for e in bad_opt_errs))
        self.assertTrue(any("docker-compose.server.yml" in e for e in bad_opt_errs))
        self.assertTrue(any("buildcache" in e for e in bad_opt_errs))
        self.assertTrue(any("r-engine/Dockerfile" in e for e in bad_opt_errs))

    def test_ci_workflow_separates_gate_and_static_contracts(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual(check_ci_workflow_split(ci_text), [])

    def test_r_engine_layered_build_contract(self) -> None:
        errors = check_r_engine_layered_build(
            dockerfile_text=(REPO_ROOT / "r-engine" / "Dockerfile").read_text(encoding="utf-8"),
            dockerignore_text=(REPO_ROOT / "r-engine" / ".dockerignore").read_text(encoding="utf-8"),
            publish_wf_text=(REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8"),
            r_ci_wf_text=(REPO_ROOT / ".github" / "workflows" / "r-engine-ci.yml").read_text(encoding="utf-8"),
        )
        self.assertEqual(errors, [], "\n".join(errors))

    def test_compose_preserves_r_engine_data_ref(self) -> None:
        compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertEqual(check_compose_r_engine_data_mounts(compose_text), [])
        bad_compose = "services:\n  r-engine:\n    volumes:\n      - ./r-engine/data:/app/data:ro\n"
        bad_errs = check_compose_r_engine_data_mounts(bad_compose)
        self.assertTrue(any("/app/data/ref" in e for e in bad_errs))
        self.assertTrue(any("cistarget" in e for e in bad_errs))

    def test_nginx_and_r_engine_cache_contracts(self) -> None:
        errors = check_nginx_and_r_cache_contracts(
            nginx_main_text=(REPO_ROOT / "nginx" / "nginx.main.conf").read_text(encoding="utf-8"),
            compose_text=(REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"),
            server_compose_text=(REPO_ROOT / "docker-compose.server.yml").read_text(encoding="utf-8"),
            publish_wf_text=(REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8"),
            r_dockerfile_text=(REPO_ROOT / "r-engine" / "Dockerfile").read_text(encoding="utf-8"),
        )
        self.assertEqual(errors, [], "\n".join(errors))

    def test_promoted_lints_module_integrity(self) -> None:
        lint_path = REPO_ROOT / "tests" / "test_promoted_lints.py"
        self.assertTrue(lint_path.is_file(), "Missing tests/test_promoted_lints.py")
        errors = check_promoted_lints_source(
            "tests/test_promoted_lints.py", lint_path.read_text(encoding="utf-8")
        )
        self.assertEqual(errors, [], "\n".join(errors))


if __name__ == "__main__":
    unittest.main()
