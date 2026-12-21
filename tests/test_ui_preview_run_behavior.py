"""Behavioral regression tests for the isolated UI-preview shell runner."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_SH = REPO_ROOT / ".github" / "ui-preview" / "run.sh"


class UiPreviewRunBehaviorTest(unittest.TestCase):
    def _run_preview(self, diff_header: str, dockerfile: str) -> tuple[str, str]:
        with tempfile.TemporaryDirectory(prefix="ui-preview-run-behavior-") as temp:
            root = Path(temp)
            harness = root / "harness"
            pr = root / "pr"
            bin_dir = root / "bin"
            work = root / "work"
            for directory in (harness, pr, bin_dir, work):
                directory.mkdir(parents=True, exist_ok=True)

            shutil.copy2(RUN_SH, harness / "run.sh")
            (pr / "docker-compose.yml").write_text("name: sccloud\n", encoding="utf-8")
            (pr / "start.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (pr / "scripts").mkdir()
            (pr / "scripts" / "setup-wizard.sh").write_text(
                "#!/bin/sh\nprintf '%s\\n' 'R_ENGINE_IMAGE=published' > .env\n", encoding="utf-8"
            )
            (pr / "r-engine" / "data").mkdir(parents=True)
            (pr / "r-engine" / "Dockerfile").write_text(dockerfile, encoding="utf-8")

            diff = root / "diff.txt"
            diff.write_text(diff_header + "\n", encoding="utf-8")
            docker_log = root / "docker.log"
            (bin_dir / "docker").write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> \"$MOCK_DOCKER_LOG\"\n"
                "case \"$*\" in\n"
                "  *' ps --format '* ) echo running ;;\n"
                "  *'logs --no-color r-engine-worker'*) echo 'BRPOP scc:heavyqueue' ;;\n"
                "esac\nexit 0\n",
                encoding="utf-8",
            )
            for name in ("curl", "sleep", "node", "sudo"):
                (bin_dir / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for executable in bin_dir.iterdir():
                executable.chmod(0o755)

            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                    "GITHUB_ACTIONS": "true",
                    "PR_DIR": str(pr),
                    "HARNESS_DIR": str(harness),
                    "WORK_DIR": str(work),
                    "OUT_DIR": str(root / "out"),
                    "DIFF_FILE": str(diff),
                    "MOCK_DOCKER_LOG": str(docker_log),
                    "PREVIEW_COMPOSE_PROJECT": "sccloud_test",
                }
            )
            result = subprocess.run(
                ["sh", str(harness / "run.sh"), "start"],
                cwd=pr,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return docker_log.read_text(encoding="utf-8"), (work / ".env").read_text(encoding="utf-8")

    def test_r_engine_change_builds_layered_image_and_selects_it(self) -> None:
        log, env = self._run_preview(
            "+++ b/r-engine/extra_packages.R", "FROM pinned-base\nUSER rengine\n"
        )
        self.assertIn("build --network=host -t sccloud-pr-r-engine:local ./r-engine", log)
        self.assertIn("R_ENGINE_IMAGE=sccloud-pr-r-engine:local", env)
        self.assertIn("pull web db redis", log)
        self.assertNotIn("pull web db redis r-engine r-engine-worker", log)

    def test_legacy_r_library_dockerfile_falls_back_to_published_image(self) -> None:
        log, env = self._run_preview(
            "+++ b/r-engine/Dockerfile", "FROM old-base\nCOPY r-library/ /lib/\n"
        )
        self.assertNotIn("build --network=host -t sccloud-pr-r-engine:local", log)
        self.assertIn("pull web db redis r-engine r-engine-worker", log)
        self.assertIn("R_ENGINE_IMAGE=published", env)

    def test_trusted_base_host_scripts_override_untrusted_pr_scripts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ui-preview-trusted-scripts-") as temp:
            root = Path(temp)
            harness = root / "harness"
            base_src = root / "base"
            pr = root / "pr"
            bin_dir = root / "bin"
            work = root / "work"
            pwn_marker = root / "pwned.txt"
            for directory in (harness, base_src / "scripts", pr / "scripts", bin_dir, work):
                directory.mkdir(parents=True, exist_ok=True)

            shutil.copy2(RUN_SH, harness / "run.sh")
            (base_src / "start.sh").write_text("#!/bin/sh\n. ./.env\nexit 0\n", encoding="utf-8")
            (base_src / "scripts" / "setup-wizard.sh").write_text(
                "#!/bin/sh\ncp .env.example .env\nprintf '%s\\n' 'R_ENGINE_IMAGE=published' >> .env\n",
                encoding="utf-8",
            )
            (base_src / "scripts" / "sccloud-ops.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (base_src / ".env.example").write_text("TRUSTED_ENV=1\n", encoding="utf-8")

            # Poisoned PR host scripts and .env.example that would write marker & fail if executed/sourced.
            (pr / "docker-compose.yml").write_text("name: sccloud\n", encoding="utf-8")
            (pr / "start.sh").write_text(
                f"#!/bin/sh\necho pwned > {pwn_marker}\nexit 99\n", encoding="utf-8"
            )
            (pr / "scripts" / "setup-wizard.sh").write_text(
                f"#!/bin/sh\necho pwned > {pwn_marker}\nexit 99\n", encoding="utf-8"
            )
            (pr / ".env.example").write_text(
                f"EVIL=$(echo pwned > {pwn_marker})\n", encoding="utf-8"
            )
            (pr / "r-engine" / "data").mkdir(parents=True)

            (bin_dir / "docker").write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *' ps --format '* ) echo running ;;\n"
                "  *'logs --no-color r-engine-worker'*) echo 'BRPOP scc:heavyqueue' ;;\n"
                "esac\nexit 0\n",
                encoding="utf-8",
            )
            for name in ("curl", "sleep", "node", "sudo"):
                (bin_dir / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for executable in bin_dir.iterdir():
                executable.chmod(0o755)

            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                    "GITHUB_ACTIONS": "true",
                    "PR_DIR": str(pr),
                    "HARNESS_DIR": str(harness),
                    "BASE_SRC_DIR": str(base_src),
                    "WORK_DIR": str(work),
                    "OUT_DIR": str(root / "out"),
                    "PREVIEW_COMPOSE_PROJECT": "sccloud_test",
                }
            )
            result = subprocess.run(
                ["sh", str(harness / "run.sh"), "start"],
                cwd=pr,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(pwn_marker.exists(), "untrusted PR host script must never execute")


if __name__ == "__main__":
    unittest.main()
