#!/usr/bin/env python3
"""Unit tests for the generic LLM_BASE_URL + LLM_API_KEY PR review agent."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from nightly_lessons_agent import is_allowed_write_path  # noqa: E402
from pr_review_agent import (  # noqa: E402
    BOT_MARKER,
    ReadOnlyToolExecutor,
    _flatten_paginated_list,
    build_pr_review_prompts,
    ensure_bot_signature,
    has_blocking_findings,
    inspect_bot_reviews,
    main,
    run_pr_review,
)


class PRReviewAgentTests(unittest.TestCase):
    def test_pr_review_test_file_protected_from_nightly_writes(self) -> None:
        self.assertFalse(is_allowed_write_path("tests/test_pr_review_agent.py"))

    def test_inspect_bot_reviews_modes_and_filtering(self) -> None:
        human_comment_with_marker = {
            "id": 1,
            "commit_id": "abc1111",
            "submitted_at": "2026-12-01T01:00:00Z",
            "user": {"type": "User", "login": "contributor"},
            "body": f"Quoting {BOT_MARKER}",
        }
        res_initial = inspect_bot_reviews([human_comment_with_marker], "head222")
        self.assertFalse(res_initial["has_review_for_head"])
        self.assertFalse(res_initial["is_follow_up"])
        self.assertEqual(res_initial["latest_review_id"], "")

        old_bot_review = {
            "id": 10,
            "commit_id": "old0001",
            "submitted_at": "2026-12-01T02:00:00Z",
            "user": {"type": "Bot", "login": "github-actions[bot]"},
            "body": f"**Summary**\nReview mode: initial\n\n{BOT_MARKER}",
        }
        newer_bot_review = {
            "id": 20,
            "commit_id": "old0002",
            "submitted_at": "2026-12-01T03:00:00Z",
            "user": {"type": "User", "login": "custom-reviewer[bot]"},
            "body": f"**Summary**\nReview mode: follow-up\n\n{BOT_MARKER}",
        }
        res_followup = inspect_bot_reviews([old_bot_review, newer_bot_review], "head222")
        self.assertFalse(res_followup["has_review_for_head"])
        self.assertTrue(res_followup["is_follow_up"])
        self.assertEqual(res_followup["latest_review_id"], "20")
        self.assertIn("Review mode: follow-up", res_followup["latest_review_body"])

        res_same_head = inspect_bot_reviews([old_bot_review, newer_bot_review], "old0002")
        self.assertTrue(res_same_head["has_review_for_head"])

    def test_read_only_tool_executor_blocks_mutations_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 42\n", encoding="utf-8")
            (repo / ".env").write_text("SECRET=should_never_leak\n", encoding="utf-8")
            (repo / ".env.local").write_text("SECRET=local\n", encoding="utf-8")
            (repo / ".env.example").write_text("WEB_PORT=8080\n", encoding="utf-8")
            (repo / "secrets").mkdir()
            (repo / "secrets" / "db_password").write_text("pw123\n", encoding="utf-8")

            executor = ReadOnlyToolExecutor(repo, dry_run=True)
            self.assertIn("1: x = 42", executor.execute("read_file", {"path": "src/app.py"}))
            self.assertIn(
                "1: WEB_PORT=8080",
                executor.execute("read_file", {"path": ".env.example"}),
            )

            for blocked in (".env", ".env.local", "secrets/db_password", "../escape"):
                res = executor.execute("read_file", {"path": blocked})
                self.assertTrue(res.startswith("ERROR:"), f"Expected error for {blocked}, got {res}")

            for forbidden_tool in ("write_allowed_file", "run_checks"):
                res = executor.execute(forbidden_tool, {"path": "LESSONS.md", "content": "x"})
                self.assertIn("read-only review mode", res)

    def test_ensure_bot_signature_and_flatten_paginated_list(self) -> None:
        self.assertEqual(
            ensure_bot_signature("Review body\n"),
            f"Review body\n\n{BOT_MARKER}",
        )
        already = f"Review body\n\n{BOT_MARKER}"
        self.assertEqual(ensure_bot_signature(already), already)
        self.assertEqual(_flatten_paginated_list([[1, 2], [3]]), [1, 2, 3])
        self.assertEqual(_flatten_paginated_list([1, 2]), [1, 2])
        self.assertEqual(_flatten_paginated_list(None), [])

    def test_build_pr_review_prompts_includes_governance_and_context(self) -> None:
        sys_prompt, user_prompt = build_pr_review_prompts(
            ROOT,
            {
                "number": 99,
                "title": "fix(backend): guard tmp path",
                "user": {"login": "alice"},
                "base": {"ref": "main"},
                "head": {"ref": "fix/tmp"},
                "additions": 5,
                "deletions": 2,
                "changed_files": 1,
                "html_url": "https://github.com/WeiLabCPU/scCloud/pull/99",
                "body": "Use settings.tmp_root",
            },
            "diff --git a/backend/app/main.py b/backend/app/main.py\n+x = 1\n",
            review_mode="follow-up after new commits",
            head_sha="deadbeef1234",
            gate_message="protected-paths-gate: OK",
            previous_review_body="Earlier comment about /tmp",
        )
        self.assertIn("LESSONS.md", sys_prompt)
        self.assertIn("docs/code-standards.md", sys_prompt)
        self.assertIn("Review mode: follow-up after new commits", user_prompt)
        self.assertIn("Current HEAD SHA: deadbeef1234", user_prompt)
        self.assertIn("Earlier comment about /tmp", user_prompt)
        self.assertIn("protected-paths-gate: OK", user_prompt)
        self.assertTrue((ROOT / ".github" / "workflows" / "pr-review.yml").is_file())
        self.assertTrue((ROOT / ".github" / "prompts" / "pr-review.md").is_file())
        self.assertFalse((ROOT / ".github" / "workflows" / "mimo-pr-review.yml").exists())
        self.assertFalse((ROOT / ".github" / "prompts" / "mimo-pr-review.md").exists())
        self.assertIn("scCloud — PR Review Assistant", sys_prompt)

    def test_run_pr_review_multi_turn_readonly_and_stale_head_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github" / "prompts").mkdir(parents=True)
            (repo / "docs").mkdir()
            (repo / ".github" / "prompts" / "pr-review.md").write_text(
                "System review rules", encoding="utf-8"
            )
            (repo / "AGENTS.md").write_text("# agents", encoding="utf-8")
            (repo / "LESSONS.md").write_text("# lessons", encoding="utf-8")
            (repo / "docs" / "contributors.md").write_text("# contrib", encoding="utf-8")
            (repo / "docs" / "code-standards.md").write_text("# std", encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "helper.py").write_text("def ok():\n    return 1\n", encoding="utf-8")

            pr_meta = {
                "number": 126,
                "title": "feat: add helper",
                "user": {"login": "cangiolo"},
                "base": {"ref": "main"},
                "head": {"ref": "feat/helper", "sha": "head_sha_1"},
                "labels": [],
                "additions": 4,
                "deletions": 1,
                "changed_files": 1,
                "html_url": "https://github.com/WeiLabCPU/scCloud/pull/126",
                "body": "Summary body",
            }

            class _FakeResp(BytesIO):
                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *args: object) -> None:
                    self.close()

            turn_1_payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_content": "inspect helper first",
                                "tool_calls": [
                                    {
                                        "id": "call_read",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path": "src/helper.py"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            ).encode("utf-8")

            turn_2_payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "**Findings**\n- None.\n\n**Summary**\nReview mode: initial\nNo blocking issues.\n\n**Testing**\nNot run (automation)",
                            }
                        }
                    ]
                }
            ).encode("utf-8")

            captured_http: list[dict[str, object]] = []
            responses = [turn_1_payload, turn_2_payload]

            def _fake_urlopen(req: object, timeout: int = 240) -> _FakeResp:
                body = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
                headers = {k.lower(): v for k, v in req.header_items()}  # type: ignore[attr-defined]
                captured_http.append({"headers": headers, "body": body})
                return _FakeResp(responses.pop(0))

            posted_calls: list[tuple[list[str], str | None]] = []

            def _fake_gh_api(
                _root: Path, endpoint: str, *, paginate: bool = False, env: object = None
            ) -> object:
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126":
                    return pr_meta
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126/reviews":
                    return [[]]
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126/files":
                    return [[{"filename": "src/helper.py"}]]
                raise AssertionError(f"Unexpected endpoint: {endpoint}")

            def _fake_run_gh(
                _root: Path, args: list[str], *, stdin_text: str | None = None, env: object = None
            ) -> tuple[int, str, str]:
                if args[:2] == ["pr", "diff"]:
                    return 0, "diff --git a/src/helper.py b/src/helper.py\n+return 1\n", ""
                posted_calls.append((args, stdin_text))
                return 0, "{}", ""

            env_patch = {
                "LLM_API_KEY": "sk-test-secret",
                "LLM_BASE_URL": "https://opencode.ai/zen/go/v1",
                "LLM_MODEL": "gpt-6-luna",
                "GH_TOKEN": "ghs-test-token",
            }
            with (
                patch.dict("os.environ", env_patch, clear=False),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen),
                patch("pr_review_agent._gh_api_json", side_effect=_fake_gh_api),
                patch("pr_review_agent._run_gh", side_effect=_fake_run_gh),
            ):
                result = run_pr_review(
                    repo, repo="WeiLabCPU/scCloud", pr_number=126, dry_run=False
                )

            self.assertTrue(result["posted"])
            self.assertEqual(len(captured_http), 2)
            req1_headers = captured_http[0]["headers"]
            req2_headers = captured_http[1]["headers"]
            self.assertEqual(req1_headers["x-opencode-session"], req2_headers["x-opencode-session"])  # type: ignore[index]

            req1_tools = [t["function"]["name"] for t in captured_http[0]["body"]["tools"]]  # type: ignore[index]
            self.assertEqual(sorted(req1_tools), ["read_file", "search_code"])
            self.assertNotIn("write_allowed_file", req1_tools)
            self.assertNotIn("run_checks", req1_tools)

            req2_messages = captured_http[1]["body"]["messages"]  # type: ignore[index]
            self.assertEqual(req2_messages[-2]["reasoning_content"], "inspect helper first")
            self.assertIn("1: def ok():", req2_messages[-1]["content"])

            self.assertEqual(len(posted_calls), 1)
            posted_json = json.loads(posted_calls[0][1] or "{}")
            self.assertEqual(posted_json["event"], "COMMENT")
            self.assertEqual(posted_json["commit_id"], "head_sha_1")
            self.assertTrue(posted_json["body"].endswith(BOT_MARKER))

            # Verify stale-head check skips posting when live head moved during review
            responses.extend([turn_1_payload, turn_2_payload])
            posted_calls.clear()
            meta_calls = {"count": 0}

            def _stale_gh_api(
                _root: Path, endpoint: str, *, paginate: bool = False, env: object = None
            ) -> object:
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126":
                    meta_calls["count"] += 1
                    sha = "head_sha_1" if meta_calls["count"] == 1 else "head_sha_moved"
                    return {**pr_meta, "head": {"ref": "feat/helper", "sha": sha}}
                return _fake_gh_api(_root, endpoint, paginate=paginate, env=env)

            with (
                patch.dict("os.environ", env_patch, clear=False),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen),
                patch("pr_review_agent._gh_api_json", side_effect=_stale_gh_api),
                patch("pr_review_agent._run_gh", side_effect=_fake_run_gh),
            ):
                stale_res = run_pr_review(
                    repo, repo="WeiLabCPU/scCloud", pr_number=126, dry_run=False
                )
            self.assertFalse(stale_res["posted"])
            self.assertEqual(stale_res["reason"], "head_moved")
            self.assertEqual(posted_calls, [])

    def test_run_pr_review_synthesizes_final_comment_when_max_turns_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github" / "prompts").mkdir(parents=True)
            (repo / "docs").mkdir()
            (repo / ".github" / "prompts" / "pr-review.md").write_text(
                "System review rules", encoding="utf-8"
            )
            (repo / "AGENTS.md").write_text("# agents", encoding="utf-8")
            (repo / "LESSONS.md").write_text("# lessons", encoding="utf-8")
            (repo / "docs" / "contributors.md").write_text("# contrib", encoding="utf-8")
            (repo / "docs" / "code-standards.md").write_text("# std", encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "helper.py").write_text("def ok():\n    return 1\n", encoding="utf-8")

            pr_meta = {
                "number": 126,
                "title": "feat: add helper",
                "user": {"login": "cangiolo"},
                "base": {"ref": "main"},
                "head": {"ref": "feat/helper", "sha": "head_sha_synth"},
                "labels": [],
                "additions": 4,
                "deletions": 1,
                "changed_files": 1,
                "html_url": "https://github.com/WeiLabCPU/scCloud/pull/126",
                "body": "Summary body",
            }

            class _FakeResp(BytesIO):
                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *args: object) -> None:
                    self.close()

            def _tool_turn_payload(call_id: str) -> bytes:
                return json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": call_id,
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": "src/helper.py"}',
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                ).encode("utf-8")

            final_payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "**Findings**\n- None.\n\n**Summary**\nReview mode: initial\nSynthesized cleanly.\n\n**Testing**\nNot run (automation)",
                            }
                        }
                    ]
                }
            ).encode("utf-8")

            captured_bodies: list[dict[str, object]] = []
            responses = [
                _tool_turn_payload("call_1"),
                _tool_turn_payload("call_2"),
                final_payload,
            ]

            def _fake_urlopen(req: object, timeout: int = 240) -> _FakeResp:
                body = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
                captured_bodies.append(body)
                return _FakeResp(responses.pop(0))

            def _fake_gh_api(
                _root: Path, endpoint: str, *, paginate: bool = False, env: object = None
            ) -> object:
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126":
                    return pr_meta
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126/reviews":
                    return [[]]
                if endpoint == "repos/WeiLabCPU/scCloud/pulls/126/files":
                    return [[{"filename": "src/helper.py"}]]
                raise AssertionError(f"Unexpected endpoint: {endpoint}")

            def _fake_run_gh(
                _root: Path, args: list[str], *, stdin_text: str | None = None, env: object = None
            ) -> tuple[int, str, str]:
                if args[:2] == ["pr", "diff"]:
                    return 0, "diff --git a/src/helper.py b/src/helper.py\n+return 1\n", ""
                raise AssertionError(f"Did not expect dry-run gh call: {args}")

            env_patch = {
                "LLM_API_KEY": "sk-test-secret",
                "LLM_BASE_URL": "https://opencode.ai/zen/go/v1",
                "LLM_MODEL": "gpt-6-luna",
                "GH_TOKEN": "ghs-test-token",
            }
            with (
                patch.dict("os.environ", env_patch, clear=False),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen),
                patch("pr_review_agent._gh_api_json", side_effect=_fake_gh_api),
                patch("pr_review_agent._run_gh", side_effect=_fake_run_gh),
            ):
                result = run_pr_review(
                    repo,
                    repo="WeiLabCPU/scCloud",
                    pr_number=126,
                    dry_run=True,
                    max_turns=2,
                )

            self.assertEqual(len(captured_bodies), 3)
            req3 = captured_bodies[2]
            self.assertEqual(req3["tool_choice"], "none")
            req3_tools = [t["function"]["name"] for t in req3["tools"]]  # type: ignore[index]
            self.assertEqual(sorted(req3_tools), ["read_file", "search_code"])
            last_msg = req3["messages"][-1]  # type: ignore[index]
            self.assertEqual(last_msg["role"], "user")
            self.assertIn("Tool inspection budget reached", last_msg["content"])
            self.assertTrue(result["dry_run"])
            self.assertGreater(result["review_length"], 0)

    def test_blocking_findings_detection_and_main_exit_code(self) -> None:
        for sev in ("Major", "Critical", "Blocker"):
            self.assertTrue(
                has_blocking_findings(
                    f"**Findings**\n- [{sev}] GENIE3 crash — `scenic.R:28`\n\n**Summary**\nReview mode: initial\n{BOT_MARKER}"
                ),
                f"Expected {sev} finding to trigger blocking_findings",
            )
            self.assertTrue(
                has_blocking_findings(
                    f"### Findings\n* **[{sev}]** bug — `a.py:1`\n\n### Summary\nDone\n{BOT_MARKER}"
                )
            )

        self.assertFalse(
            has_blocking_findings(
                f"**Findings**\n- [Minor] minor hint — `a.py:1`\n- [Nit] style\n\n**Summary**\nReview mode: initial\n{BOT_MARKER}"
            )
        )
        self.assertFalse(
            has_blocking_findings(f"**Findings**\n- 无。\n\n**Summary**\nReview mode: initial\n{BOT_MARKER}")
        )
        # Follow-up summary or fenced snippet mentioning [Major] must NOT trigger false failure.
        followup = (
            "**Findings**\n"
            "- 未发现可确认的问题。\n"
            "  ```markdown\n"
            "  - [Major] quoted example only\n"
            "  ```\n\n"
            "**Summary**\n"
            "Review mode: follow-up after new commits\n"
            "- 此前 [Major] 问题已修复。\n\n"
            f"{BOT_MARKER}"
        )
        self.assertFalse(has_blocking_findings(followup))

        with patch("pr_review_agent.run_pr_review", return_value={"blocking_findings": True}):
            self.assertEqual(main(["--repo", "WeiLabCPU/scCloud", "--pr-number", "121", "--dry-run"]), 1)
        with patch("pr_review_agent.run_pr_review", return_value={"blocking_findings": False}):
            self.assertEqual(main(["--repo", "WeiLabCPU/scCloud", "--pr-number", "121", "--dry-run"]), 0)

        # Re-running against an already-reviewed head SHA must retain its blocking status.
        existing_reviews = [
            [
                {
                    "id": 88,
                    "commit_id": "head_sha_existing",
                    "submitted_at": "2026-12-02T01:00:00Z",
                    "user": {"type": "Bot", "login": "github-actions[bot]"},
                    "body": f"**Findings**\n- [Major] split length bug\n\n**Summary**\nReview mode: initial\n{BOT_MARKER}",
                }
            ]
        ]

        def _fake_gh(_root: Path, endpoint: str, *, paginate: bool = False, env: object = None) -> object:
            if endpoint == "repos/WeiLabCPU/scCloud/pulls/121":
                return {"head": {"sha": "head_sha_existing"}}
            if endpoint == "repos/WeiLabCPU/scCloud/pulls/121/reviews":
                return existing_reviews
            raise AssertionError(f"Unexpected endpoint: {endpoint}")

        with patch("pr_review_agent._gh_api_json", side_effect=_fake_gh):
            skipped_res = run_pr_review(ROOT, repo="WeiLabCPU/scCloud", pr_number=121, dry_run=False)
        self.assertTrue(skipped_res["skipped"])
        self.assertTrue(skipped_res["blocking_findings"])


if __name__ == "__main__":
    unittest.main()
