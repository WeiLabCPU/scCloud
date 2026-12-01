"""Level 2 static lints promoted from LESSONS.md (Seen >= 3x).

Rules for every check added to this module:
- Scan real repository files under REPO_ROOT (never tautological doc strings or mock-only inputs).
- Emit actionable errors formatted as `<rel_path>:<line>: <violation>. <remediation>`.
- Use zero external network imports or calls.
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class PromotedLintsTest(unittest.TestCase):
    """Static codebase lints promoted from recurring LESSONS.md findings."""

    def test_promoted_lints_harness_ready(self) -> None:
        self.assertTrue((REPO_ROOT / "LESSONS.md").is_file())
        self.assertTrue((REPO_ROOT / "docs" / "code-standards.md").is_file())


if __name__ == "__main__":
    unittest.main()
