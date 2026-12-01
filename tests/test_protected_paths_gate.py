"""Unit tests for tests/lib/protected_paths_gate.py."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))

from lib.protected_paths_gate import evaluate_gate, is_protected_path  # noqa: E402


class ProtectedPathsGateTest(unittest.TestCase):
    def test_protected_path_classification(self) -> None:
        protected = [
            ".github/workflows/ci.yml",
            ".github/prompts/mimo-pr-review.md",
            "CLAUDE.md",
            "AGENTS.md",
            "LESSONS.md",
            "docs/code-standards.md",
            "docs/contributors.md",
            "docs/subsystems/README.md",
            "docs/安全规则说明.md",
            "docker-compose.yml",
            "docker-compose.server.yml",
            "start.sh",
            ".env.example",
            "scripts/setup-wizard.sh",
            "nginx/nginx.bridge.conf",
            "backend/Dockerfile.local",
            "frontend/Dockerfile",
            "r-engine/Dockerfile",
            "r-engine/reap.c",
            "backend/app/auth/deps.py",
            "backend/app/admin/router.py",
            "backend/app/config.py",
            "backend/alembic/versions/001.py",
            "tests/lib/protected_paths_gate.py",
            "tests/test_protected_paths_gate.py",
            "tests/test_static_contracts.py",
            "tests/test_nightly_lessons.py",
            "tests/test_promoted_lints.py",
            "tests/test_pr_review_agent.py",
        ]
        for path in protected:
            with self.subTest(path=path):
                self.assertTrue(is_protected_path(path))

        unprotected = [
            "frontend/src/app/components/ResultViewer.tsx",
            "backend/app/tasks/router.py",
            "backend/app/datasets/router.py",
            "r-engine/R/scenic.R",
            "README.md",
            "tests/test_start_sh.sh",
        ]
        for path in unprotected:
            with self.subTest(path=path):
                self.assertFalse(is_protected_path(path))

    def test_non_maintainer_blocked_without_label(self) -> None:
        allowed, matched, message = evaluate_gate(
            pr_author="xiwenjing8776",
            labels_json="[]",
            changed_files=[
                "frontend/src/app/components/ResultViewer.tsx",
                "docker-compose.yml",
                "docs/安全规则说明.md",
            ],
            repo_owner="WeiLabCPU",
        )
        self.assertFalse(allowed)
        self.assertEqual(matched, ["docker-compose.yml", "docs/安全规则说明.md"])
        self.assertIn("maintainer-approved", message)
        self.assertIn("docker-compose.yml", message)

    def test_non_maintainer_allowed_on_regular_files(self) -> None:
        allowed, matched, _message = evaluate_gate(
            pr_author="xiwenjing8776",
            labels_json="[]",
            changed_files=[
                "frontend/src/app/components/ResultViewer.tsx",
                "r-engine/R/scenic.R",
            ],
            repo_owner="WeiLabCPU",
        )
        self.assertTrue(allowed)
        self.assertEqual(matched, [])

    def test_non_maintainer_allowed_with_label_formats(self) -> None:
        for labels_json in (
            '["enhancement", "maintainer-approved"]',
            '[{"name": "maintainer-approved"}]',
        ):
            with self.subTest(labels_json=labels_json):
                allowed, matched, _message = evaluate_gate(
                    pr_author="Linlibobor",
                    labels_json=labels_json,
                    changed_files=[".github/workflows/ci.yml", "AGENTS.md"],
                    repo_owner="WeiLabCPU",
                )
                self.assertTrue(allowed)
                self.assertEqual(matched, [".github/workflows/ci.yml", "AGENTS.md"])

    def test_maintainers_bypass_label_requirement(self) -> None:
        for author in ("cangiolo", "xiaoqiangq", "WeiLabCPU"):
            with self.subTest(author=author):
                allowed, _matched, _message = evaluate_gate(
                    pr_author=author,
                    labels_json="[]",
                    changed_files=[".github/workflows/ci.yml", "backend/app/auth/deps.py"],
                    repo_owner="WeiLabCPU",
                )
                self.assertTrue(allowed)


if __name__ == "__main__":
    unittest.main()
