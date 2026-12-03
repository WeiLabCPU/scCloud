#!/usr/bin/env python3
"""Unit tests for the two-stage GitHub Actions nightly LESSONS review pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "scripts", ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from check_lessons_delta import compute_delta, parse_cursor_sha, write_github_outputs  # noqa: E402
from nightly_lessons_agent import (  # noqa: E402
    _build_prompts,
    _call_llm_turn,
    _extract_pr_numbers_from_log,
    _rank_candidate_models,
    _resolve_openai_url,
    _select_preferred_model,
    _summarize_merged_pr,
    is_allowed_write_path,
    resolve_llm_config,
    update_lessons_cursor,
)
from test_static_contracts import check_lessons_text  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(tmp_dir: str) -> tuple[Path, str]:
    repo = Path(tmp_dir)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "LESSONS.md").write_text(
        "<!-- reviewed-through: 0000000 (2026-11-30 15:00 +0800) -->\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial baseline")
    base_sha = _git(repo, "rev-parse", "--short=7", "HEAD")
    return repo, base_sha


class NightlyLessonsTests(unittest.TestCase):
    def test_parse_cursor_sha_valid_and_invalid(self) -> None:
        valid = "<!-- reviewed-through: c4be212 (2026-11-30 15:10 +0800) -->\n# Title\n"
        self.assertEqual(parse_cursor_sha(valid), "c4be212")

        long_sha = "<!-- reviewed-through: 0123456789abcdef0123456789abcdef01234567 (2026-11-30 15:10 -0500) -->"
        self.assertEqual(
            parse_cursor_sha(long_sha), "0123456789abcdef0123456789abcdef01234567"
        )

        for bad in ("", "# No cursor\n", "<!-- reviewed-through: xyz (2026-11-30 15:10 +0800) -->"):
            with self.assertRaises(ValueError):
                parse_cursor_sha(bad)

    def test_compute_delta_skips_ignored_and_lessons_only_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_temp_repo(tmp)

            same_head = compute_delta(repo, last_sha=base_sha)
            self.assertFalse(same_head["has_delta"])
            self.assertEqual(same_head["commit_count"], 0)

            (repo / "LESSONS.md").write_text(
                f"<!-- reviewed-through: {base_sha} (2026-11-30 23:30 +0800) -->\n",
                encoding="utf-8",
            )
            _git(repo, "add", "LESSONS.md")
            _git(repo, "commit", "-m", f"docs(lessons): nightly review through {base_sha}")

            (repo / "CHANGELOG.md").write_text("## 1.0.0\n", encoding="utf-8")
            _git(repo, "add", "CHANGELOG.md")
            _git(repo, "commit", "-m", "chore(main): release 1.0.0")

            (repo / "docs").mkdir(exist_ok=True)
            (repo / "docs" / "code-standards.md").write_text("# rules\n", encoding="utf-8")
            _git(repo, "add", "docs/code-standards.md")
            _git(repo, "commit", "-m", "chore(lessons): promote static rule")

            delta = compute_delta(repo, last_sha=base_sha)
            self.assertFalse(delta["has_delta"])
            self.assertEqual(delta["commit_count"], 0)
            self.assertEqual(delta["commits"], [])

    def test_compute_delta_detects_substantive_feature_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_temp_repo(tmp)
            (repo / "backend").mkdir()
            (repo / "backend" / "api.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "backend/api.py")
            _git(repo, "commit", "-m", "feat(api): add health endpoint")
            head_sha = _git(repo, "rev-parse", "--short=7", "HEAD")

            delta = compute_delta(repo, last_sha=base_sha)
            self.assertTrue(delta["has_delta"])
            self.assertEqual(delta["last_sha"], base_sha)
            self.assertEqual(delta["new_sha"], head_sha)
            self.assertEqual(delta["commit_count"], 1)
            self.assertEqual(delta["changed_files"], ["backend/api.py"])
            self.assertTrue(delta["commits"][0].endswith("feat(api): add health endpoint"))

    def test_is_allowed_write_path_allowlist_and_denylist(self) -> None:
        allowed = (
            "LESSONS.md",
            "./LESSONS.md",
            "docs/code-standards.md",
            "docs/subsystems/README.md",
            "docs/contributors.md",
            "tests/test_promoted_lints.py",
            "tests/test_new_guard.py",
            "backend/tests/test_regression.py",
        )
        for path in allowed:
            self.assertTrue(is_allowed_write_path(path), f"Expected allowed: {path}")

        denied = (
            "",
            ".",
            "/etc/passwd",
            "../outside.py",
            "tests/../backend/app/config.py",
            "backend/app/config.py",
            "tests/lib/protected_paths_gate.py",
            "tests/test_protected_paths_gate.py",
            "tests/test_static_contracts.py",
            "tests/test_nightly_lessons.py",
            ".github/workflows/ci.yml",
            "scripts/run-checks.sh",
            "scripts/nightly_lessons_agent.py",
            "tests/test_start_sh.sh",
            "tests\\test_win.py",
        )
        for path in denied:
            self.assertFalse(is_allowed_write_path(path), f"Expected denied: {path}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            outside = Path(tmp).parent / "outside_target.py"
            symlink_path = root / "tests" / "test_escape.py"
            os.symlink(outside, symlink_path)
            self.assertFalse(is_allowed_write_path("tests/test_escape.py", repo_root=root))

    def test_update_lessons_cursor_preserves_static_contracts(self) -> None:
        original = (ROOT / "LESSONS.md").read_text(encoding="utf-8")
        fixed_now = datetime(2026, 11, 30, 23, 30, tzinfo=timezone(timedelta(hours=8)))
        updated = update_lessons_cursor(original, "abcdef1", now=fixed_now)
        self.assertTrue(
            updated.startswith("<!-- reviewed-through: abcdef1 (2026-11-30 23:30 +0800) -->\n")
        )
        self.assertEqual(check_lessons_text(updated), [])

    def test_write_github_outputs_writes_keys_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "github_output.txt"
            sum_file = Path(tmp) / "step_summary.md"
            delta = {
                "has_delta": True,
                "last_sha": "c4be212",
                "new_sha": "7203008",
                "commit_count": 1,
                "commits": ["31ad3b0 feat(governance): add guards"],
                "changed_files": ["scripts/run-checks.sh"],
            }
            write_github_outputs(delta, str(out_file), str(sum_file))
            out_text = out_file.read_text(encoding="utf-8")
            self.assertIn("has_delta=true\n", out_text)
            self.assertIn("last_sha=c4be212\n", out_text)
            self.assertIn("new_sha=7203008\n", out_text)
            self.assertIn("commit_count=1\n", out_text)
            self.assertIn("Nightly LESSONS Delta Check", sum_file.read_text(encoding="utf-8"))

    def test_resolve_openai_url_normalization(self) -> None:
        self.assertEqual(
            _resolve_openai_url("https://opencode.ai/zen/go/v1", "/chat/completions"),
            "https://opencode.ai/zen/go/v1/chat/completions",
        )
        self.assertEqual(
            _resolve_openai_url("https://opencode.ai/zen/go/v1/", "/models"),
            "https://opencode.ai/zen/go/v1/models",
        )
        self.assertEqual(
            _resolve_openai_url("https://api.deepseek.com", "/chat/completions"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            _resolve_openai_url("https://open.bigmodel.cn/api/paas/v4", "/chat/completions"),
            "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        )
        self.assertEqual(
            _resolve_openai_url("https://example.com/v1/chat/completions", "/models"),
            "https://example.com/v1/models",
        )

    def test_resolve_llm_config_generic_and_auto_model(self) -> None:
        with self.assertRaises(RuntimeError):
            resolve_llm_config({})
        with self.assertRaises(RuntimeError):
            resolve_llm_config({"MIMO_API_KEY": "stale-mimo-key"})
        with self.assertRaisesRegex(RuntimeError, "LLM_BASE_URL"):
            resolve_llm_config({"LLM_API_KEY": "sk-generic"})

        cfg_explicit = resolve_llm_config(
            {
                "LLM_API_KEY": "sk-generic",
                "LLM_BASE_URL": "https://opencode.ai/zen/go/v1",
                "LLM_MODEL": "glm-5.1",
            }
        )
        self.assertEqual(cfg_explicit.provider, "openai")
        self.assertEqual(cfg_explicit.base_url, "https://opencode.ai/zen/go/v1")
        self.assertEqual(cfg_explicit.model, "glm-5.1")
        self.assertEqual(cfg_explicit.source_env, "LLM_API_KEY")

        models_payload = json.dumps(
            {
                "data": [
                    {"id": "kimi-k2.5"},
                    {"id": "deepseek-v4.1-flash"},
                    {"id": "glm-5.1"},
                ]
            }
        ).encode("utf-8")

        class _FakeResp(BytesIO):
            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                self.close()

        captured_reqs: list[object] = []

        def _fake_urlopen(req: object, timeout: int = 30) -> _FakeResp:
            captured_reqs.append(req)
            return _FakeResp(models_payload)

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            cfg_auto = resolve_llm_config(
                {
                    "LLM_API_KEY": "sk-generic",
                    "LLM_BASE_URL": "https://opencode.ai/zen/go/v1",
                }
            )
        self.assertEqual(cfg_auto.provider, "openai")
        self.assertEqual(cfg_auto.model, "glm-5.1")
        self.assertEqual(
            getattr(captured_reqs[0], "full_url", ""),
            "https://opencode.ai/zen/go/v1/models",
        )

        self.assertEqual(
            _select_preferred_model(["deepseek-v4.1-flash", "glm-5.3", "deepseek-v4-pro"]),
            "glm-5.3",
        )
        self.assertEqual(
            _select_preferred_model(["brandnew-flash", "brandnew-pro"]),
            "brandnew-pro",
        )
        self.assertEqual(
            _select_preferred_model(["deepseek-v4.1-flash"]),
            "deepseek-v4.1-flash",
        )
        ranked = _rank_candidate_models(
            [
                "deepseek-v4.1-flash",
                "deepseek-v4-pro",
                "gpt-5.6-luna",
                "gpt-6-luna",
                "gemini-4-argon",
                "gpt-6-luna-decision",
                "text-embedding-3-small",
            ]
        )
        self.assertNotIn("gpt-6-luna-decision", ranked)
        self.assertNotIn("text-embedding-3-small", ranked)
        self.assertEqual(
            ranked[:4],
            ["gpt-6-luna", "gemini-4-argon", "gpt-5.6-luna", "deepseek-v4-pro"],
        )

        cfg_anthropic = resolve_llm_config(
            {
                "LLM_API_KEY": "sk-ant",
                "LLM_BASE_URL": "https://gateway.example.com/anthropic",
                "LLM_MODEL": "claude-sonnet-4-5",
            }
        )
        self.assertEqual(cfg_anthropic.provider, "anthropic")
        self.assertEqual(cfg_anthropic.model, "claude-sonnet-4-5")

    def test_call_llm_turn_sends_consistent_session_headers_and_preserves_reasoning(
        self,
    ) -> None:
        cfg = resolve_llm_config(
            {
                "LLM_API_KEY": "sk-generic",
                "LLM_BASE_URL": "https://opencode.ai/zen/go/v1",
                "LLM_MODEL": "deepseek-v4.1-flash",
            }
        )
        self.assertEqual(str(uuid.UUID(cfg.session_id)), cfg.session_id)

        class _FakeResp(BytesIO):
            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                self.close()

        completion_payload = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning_content": "step-1",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path": "LESSONS.md"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        ).encode("utf-8")

        captured_reqs: list[object] = []

        def _fake_urlopen(req: object, timeout: int = 120) -> _FakeResp:
            captured_reqs.append(req)
            return _FakeResp(completion_payload)

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            text, calls, raw_msg = _call_llm_turn(
                cfg,
                "system prompt",
                [{"role": "user", "content": "review"}],
                use_tools=True,
                env={},
            )

        self.assertEqual(text, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "read_file")
        self.assertEqual(raw_msg["reasoning_content"], "step-1")
        req_headers = {k.lower(): v for k, v in captured_reqs[0].header_items()}  # type: ignore[attr-defined]
        self.assertEqual(req_headers["x-opencode-session"], cfg.session_id)
        self.assertEqual(req_headers["x-session-id"], cfg.session_id)
        self.assertEqual(req_headers["user-agent"], "scCloud-Nightly-Lessons/1.0")

    def test_openai_sse_stream_assembly(self) -> None:
        cfg = resolve_llm_config(
            {
                "LLM_API_KEY": "sk-generic",
                "LLM_BASE_URL": "https://opencode.ai/zen/go/v1",
                "LLM_MODEL": "gpt-6-luna",
            }
        )

        sse_lines = [
            b'data: {"choices":[{"delta":{"role":"assistant","reasoning_content":"think-1 "}}]}\n',
            b"\n",
            b'data: {"choices":[{"delta":{"reasoning_content":"think-2","content":"Done: "}}]}\n',
            b'data: {"choices":[{"delta":{"content":"checked"}}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_sse","type":"function","function":{"name":"read_","arguments":"{\\"path\\": "}}]}}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"file","arguments":"\\"LESSONS.md\\"}"}}]}}]}\n',
            b"data: [DONE]\n",
        ]

        class _FakeSseResp(BytesIO):
            def __init__(self, raw_bytes: bytes) -> None:
                super().__init__(raw_bytes)
                self.headers = {"Content-Type": "text/event-stream; charset=utf-8"}

            def __enter__(self) -> "_FakeSseResp":
                return self

            def __exit__(self, *args: object) -> None:
                self.close()

        captured_reqs: list[object] = []

        def _fake_urlopen(req: object, timeout: int = 240) -> _FakeSseResp:
            captured_reqs.append(req)
            return _FakeSseResp(b"".join(sse_lines))

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            text, calls, raw_msg = _call_llm_turn(
                cfg,
                "system prompt",
                [{"role": "user", "content": "review"}],
                use_tools=True,
                env={},
            )

        self.assertEqual(text, "Done: checked")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["id"], "call_sse")
        self.assertEqual(calls[0]["name"], "read_file")
        self.assertEqual(calls[0]["arguments"], {"path": "LESSONS.md"})
        self.assertEqual(raw_msg["reasoning_content"], "think-1 think-2")
        sent_payload = json.loads(captured_reqs[0].data.decode("utf-8"))  # type: ignore[attr-defined]
        self.assertTrue(sent_payload["stream"])
        self.assertNotIn("temperature", sent_payload)

    def test_extract_pr_numbers_from_log(self) -> None:
        log_text = (
            "383cb47 Merge pull request #120 from WeiLabCPU/fix/frontier-models\n"
            "a421b48 Merge pull request #119 from WeiLabCPU/fix/smoke\n"
            "0f040a0 feat(ci): run smoke test (#118)\n"
            "e598c03 Merge pull request #120 from duplicate\n"
            "deadbee (#0) ignored invalid number\n"
        )
        self.assertEqual(_extract_pr_numbers_from_log(log_text), [120, 119, 118])
        self.assertEqual(_extract_pr_numbers_from_log("chore: plain commit"), [])

    def test_summarize_merged_pr_fields_and_truncation(self) -> None:
        pr_payload = {
            "number": 120,
            "title": "feat(ci): frontier ranking",
            "author": {"login": "cangiolo"},
            "mergedAt": "2026-11-30T13:36:14Z",
            "reviewDecision": "APPROVED",
            "url": "https://github.com/WeiLabCPU/scCloud/pull/120",
            "body": "B" * 2000,
            "reviews": [
                {"author": {"login": "rev1"}, "state": "COMMENTED", "body": ""},
                {"author": {"login": "rev2"}, "state": "APPROVED", "body": ""},
                {
                    "author": {"login": "rev3"},
                    "state": "CHANGES_REQUESTED",
                    "body": "Fix SSE timeout handling",
                },
            ],
            "comments": [
                {"author": {"login": "c1"}, "body": "   "},
                {"author": {"login": "c2"}, "body": "Checked on staging"},
            ],
        }
        inline_comments = [
            {"path": "a.py", "line": 42, "user": {"login": "u1"}, "body": "Add unit test"},
            {"path": "b.py", "original_line": 10, "user": {"login": "u2"}, "body": "  "},
            {"path": "c.py", "original_line": 18, "user": {"login": "u3"}, "body": "Null guard"},
        ]
        summary = _summarize_merged_pr(pr_payload, inline_comments)
        self.assertEqual(summary["number"], 120)
        self.assertEqual(summary["author"], "cangiolo")
        self.assertEqual(len(summary["body"]), 1500)
        self.assertEqual(
            summary["reviews"],
            [
                {"author": "rev2", "state": "APPROVED", "body": ""},
                {
                    "author": "rev3",
                    "state": "CHANGES_REQUESTED",
                    "body": "Fix SSE timeout handling",
                },
            ],
        )
        self.assertEqual(
            summary["inline_comments"],
            [
                {"path": "a.py", "line": 42, "author": "u1", "body": "Add unit test"},
                {"path": "c.py", "line": 18, "author": "u3", "body": "Null guard"},
            ],
        )
        self.assertEqual(
            summary["issue_comments"],
            [{"author": "c2", "body": "Checked on staging"}],
        )

    def test_build_prompts_includes_routing_and_pr_context(self) -> None:
        ctx = {
            "lessons": "<!-- reviewed-through: 50cfc14 (2026-12-01 00:00 +0800) -->",
            "code_standards": "# rules",
            "promoted_lints": "class PromotedLintsTest(unittest.TestCase): pass",
            "commit_log": "--- abc feat: test",
            "diff_stat": "1 file changed",
            "diff_patch": "+x = 1",
            "pr_notes": '[{"number": 120}]',
        }
        sys_prompt, usr_prompt = _build_prompts("50cfc14", "abcdef1", ctx)
        self.assertIn("tests/test_promoted_lints.py", sys_prompt)
        self.assertIn("Level 2 静态 Lint", sys_prompt)
        self.assertIn("Level 3 行为单测", sys_prompt)
        self.assertIn("Level 4 文字规范", sys_prompt)
        self.assertIn("严禁为凑数", sys_prompt)
        self.assertIn("PromotedLintsTest", usr_prompt)
        self.assertIn('[{"number": 120}]', usr_prompt)


if __name__ == "__main__":
    unittest.main()
