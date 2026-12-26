"""Installed metadata and CLI are the standalone package's public boundary."""
from importlib import metadata
from itertools import product
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


COMMANDS = ("jirawarrior", "jw")


class DistributionTests(unittest.TestCase):
    def test_standalone_metadata_exposes_only_the_new_commands(self):
        distribution = metadata.distribution("jirawarrior-tui")
        self.assertEqual(distribution.version, "0.2.0")
        self.assertEqual(distribution.metadata["License-Expression"], "MIT")
        self.assertEqual(
            sorted((entry.name, entry.value) for entry in distribution.entry_points
                   if entry.group == "console_scripts"),
            [(name, "jira_overview.__main__:main") for name in COMMANDS],
        )

    def test_palette_licenses_are_included_in_the_distribution(self):
        distribution = metadata.distribution("jirawarrior-tui")
        files = distribution.files
        assert files is not None
        notices = [path for path in files
                   if str(path).endswith(".dist-info/licenses/THIRD_PARTY_NOTICES.md")]
        self.assertEqual(len(notices), 1)
        content = distribution.locate_file(notices[0]).read_text()
        for attribution in ("Copyright (c) mvllow", "Copyright (c) 2019 sainnhe",
                            "Copyright (c) 2021 Tommaso Laurenzi", "Author: morhetz",
                            "Copyright (c) 2016 GitHub Inc.", "Copyright (c) 2011 Ethan Schoonover",
                            "Copyright (c) Konstantin Pschera", "Copyright (c) 2018 Sarah Drasner",
                            "Copyright (c) 2020 Primer", "Copyright (c) 2021 Catppuccin",
                            "Copyright (c) 2022 Tinted Theming"):
            self.assertIn(attribution, content)
        self.assertIn("Permission is hereby granted", content)

    def test_removed_command_is_not_installed(self):
        self.assertFalse(os.path.lexists(Path(sys.executable).parent / "jira-overview"))

    def test_installed_commands_run_from_an_unrelated_directory(self):
        for name in COMMANDS:
            command = Path(sys.executable).parent / name
            with self.subTest(command=name), tempfile.TemporaryDirectory(prefix="jira-cli-") as directory:
                env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
                result = subprocess.run(
                    [str(command), "--help"], cwd=directory, env=env,
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"usage: {name} ", result.stdout)
                self.assertIn("--check", result.stdout)
                self.assertIn("--config", result.stdout)

    def test_legacy_config_paths_and_failed_check_preserve_state(self):
        for name, xdg in product(COMMANDS, (False, True)):
            command = Path(sys.executable).parent / name
            with self.subTest(command=name, xdg=xdg), tempfile.TemporaryDirectory(prefix="jira-cli-") as directory:
                root = Path(directory)
                config_home = root / ("xdg config" if xdg else ".config")
                config = config_home / "jira-overview/config.toml"
                config.parent.mkdir(parents=True)
                config.write_text('url = "https://jira.example.invalid/jira"\n'
                                  'token_env = "SYNTHETIC_ABSENT_PAT"\n')
                state = root / "state/jira-overview/legacy.json"
                state.parent.mkdir(parents=True)
                state.write_text('{"version":1,"baseline":true,"issues":{}}')
                before = state.read_bytes()
                env = {"PATH": os.environ["PATH"], "HOME": str(root),
                       "XDG_STATE_HOME": str(root / "state")}
                if xdg:
                    env["XDG_CONFIG_HOME"] = str(config_home)
                result = subprocess.run(
                    [str(command), "--check"], cwd=root, env=env,
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("Переменная окружения с токеном", result.stderr)
                self.assertEqual(state.read_bytes(), before)
                self.assertEqual(list(state.parent.iterdir()), [state])


class WheelDistributionTests(unittest.TestCase):
    def test_built_wheel_works_without_the_checkout(self):
        tests = Path(__file__).resolve()
        checkout = tests.parents[1]
        with tempfile.TemporaryDirectory(prefix="jira-wheel-") as directory:
            root = Path(directory)
            target = root / "venv"
            python = target / "bin/python"
            wheels = root / "wheels"
            env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root),
                   "PYTHONDONTWRITEBYTECODE": "1"}
            build_env = {key: value for key, value in os.environ.items()
                         if not key.startswith("PYTHON")}
            build_env.update(TMPDIR=str(root), UV_PROJECT_ENVIRONMENT=str(target))

            def run(command, environment, timeout=60):
                result = subprocess.run(
                    command, cwd=root, env=environment, capture_output=True,
                    text=True, timeout=timeout,
                )
                self.assertEqual(
                    result.returncode, 0,
                    f"{command!r}\n{result.stdout}\n{result.stderr}",
                )

            uv = ["uv", "--offline"]
            run([*uv, "build", "--wheel", "--no-python-downloads",
                 "--python", sys.executable, "--out-dir", str(wheels), str(checkout)],
                build_env, timeout=120)
            built = list(wheels.glob("*.whl"))
            self.assertEqual(len(built), 1, built)
            # Seed locked dependencies only: syncing the project would mask an incomplete wheel.
            run([*uv, "sync", "--project", str(checkout), "--frozen", "--no-dev",
                 "--no-install-project", "--no-python-downloads", "--python", sys.executable],
                build_env, timeout=120)
            run([*uv, "pip", "install", "--no-deps", "--no-python-downloads", "--python", str(python),
                 str(built[0])], build_env)

            run([str(python), "-I", "-B", str(tests), "-v", "DistributionTests"], env)
            run([str(python), "-I", "-B", str(checkout / "scripts/check_tool_snapshot.py")], env)


if __name__ == "__main__":
    unittest.main()
