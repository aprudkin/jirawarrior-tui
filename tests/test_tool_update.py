"""Exact-SHA uv tool update flow; fake uv models mutation outcomes."""

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPDATER = ROOT / "scripts/update_uv_tool.py"
OLD = "1" * 40
NEW = "2" * 40
OTHER = "3" * 40


class ToolUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jw-update-")
        self.root = Path(self.temp.name)
        self.uv_log = self.root / "uv.jsonl"
        self.state = self.root / "state.json"
        self.state.write_text(json.dumps({"sha": OLD, "usable": True}))
        tool = (
            self.root
            / "tool/jirawarrior-tui/lib/python3.12/site-packages/jirawarrior_tui-0.2.0.dist-info"
        )
        tool.mkdir(parents=True)
        self.metadata = tool / "direct_url.json"
        self.metadata.write_text(
            json.dumps(
                {
                    "url": "https://github.com/aprudkin/jirawarrior-tui.git",
                    "vcs_info": {"vcs": "git", "commit_id": OLD},
                }
            )
        )
        self.installed_bin = self.root / "tool/bin"
        self.installed_bin.mkdir(parents=True)
        launchers = self.root / "tool/jirawarrior-tui/bin"
        launchers.mkdir()
        launcher_script = (
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "print(json.dumps([os.getcwd(), sys.argv[1:]]), file=open(os.environ['COMMAND_CWDS'], 'a'))\n"
            "if '--check' in sys.argv: print('Переменная окружения с токеном отсутствует', file=sys.stderr); raise SystemExit(1)\n"
            "print('usage: {name} [options]')\n"
        )
        for name in ("jirawarrior", "jw"):
            command = launchers / name
            command.write_text(launcher_script.format(name=name))
            command.chmod(0o755)
            (self.installed_bin / name).symlink_to(command)
        uv = self.root / "bin/uv"
        uv.parent.mkdir()
        uv.write_text("""#!/usr/bin/env python3
import json, os, pathlib, shutil, subprocess, sys
args = sys.argv[1:]
with open(os.environ["UV_LOG"], "a") as f: f.write(json.dumps(args) + "\\n")
if args[:2] == ["tool", "dir"]:
    if "--bin" in args:
        print(os.environ["UV_TOOL_BIN_DIR"])
    else:
        print(os.environ["UV_TOOL_DIR"])
    raise SystemExit()
if args[:2] == ["tool", "install"]:
    spec = args[-1]
    sha = spec.rsplit("@", 1)[-1]
    state = pathlib.Path(os.environ["STATE"])
    tool_dir = pathlib.Path(os.environ["UV_TOOL_DIR"])
    bindir = pathlib.Path(os.environ["UV_TOOL_BIN_DIR"])
    env_dir = tool_dir / "jirawarrior-tui"
    staged = tool_dir != state.parent / "tool"
    promoting = not staged and sha != os.environ["OLD_SHA"]
    if staged and os.environ.get("FAIL_STAGE"):
        raise SystemExit(17)
    if os.environ.get("FAIL_RECOVERY") and sha == os.environ["OLD_SHA"]:
        raise SystemExit(29)
    if promoting and os.environ.get("FAIL_PROMOTION_BEFORE"):
        if os.environ.get("BREAK_PREVIOUS"):
            (env_dir / "bin/jw").write_text("#!/usr/bin/env python3\\nraise SystemExit(1)\\n")
        raise SystemExit(23)
    if promoting and (remainder := os.environ.get("ERASE_PROMOTION")):
        shutil.rmtree(env_dir)
        for name in ("jirawarrior", "jw"):
            (bindir / name).unlink()
        if remainder == "dangling-env":
            env_dir.symlink_to(tool_dir / "missing", target_is_directory=True)
        elif remainder == "dangling-jw":
            (bindir / "jw").symlink_to(bindir / "missing")
        state.unlink()
        raise SystemExit(23)
    metadata = env_dir / "lib/python3.12/site-packages/jirawarrior_tui-0.2.0.dist-info"
    metadata.mkdir(parents=True, exist_ok=True)
    if promoting and os.environ.get("UNKNOWN_PROMOTION"):
        (metadata / "direct_url.json").unlink()
        raise SystemExit(23)
    (metadata / "direct_url.json").write_text(json.dumps({"url": "https://github.com/aprudkin/jirawarrior-tui.git", "vcs_info": {"vcs": "git", "commit_id": sha}}))
    subprocess.run([os.environ["TEST_PYTHON"], "-m", "venv", "--without-pip", str(env_dir)], check=True)
    python = env_dir / "bin/python"
    site = pathlib.Path(subprocess.check_output([str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
    (site / "test-dependencies.pth").write_text(os.environ["TEST_SITE"])
    package = site / "jira_overview"
    shutil.copytree(os.environ["TEST_SOURCE"], package, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    if (staged and os.environ.get("FAIL_SNAPSHOT")) or (promoting and os.environ.get("FAIL_INSTALLED_SNAPSHOT")):
        with (package / "core.py").open("a") as f:
            f.write("\\nasync def broken_snapshot(self):\\n    raise RuntimeError('synthetic broken snapshot')\\nJira.snapshot = broken_snapshot\\n")
    phase = "staged" if staged else "installed" if promoting else "recovery"
    fault_phase, _, fault = os.environ.get("SMOKE_FAULT", "").partition(":")
    step, _, action = fault.partition(":") if fault_phase == phase else ("", "", "")
    if action == "hang":
        effect = "import time; time.sleep(60)"
    elif action == "change-sha":
        effect = (
            f"import json; from pathlib import Path; path = Path({str(metadata / 'direct_url.json')!r}); "
            "data = json.loads(path.read_text()); "
            f"data['vcs_info']['commit_id'] = {os.environ['OTHER_SHA']!r}; "
            "path.write_text(json.dumps(data))"
        )
    elif action == "remove-link":
        effect = f"from pathlib import Path; Path({str(bindir / 'jw')!r}).unlink()"
    if step == "snapshot":
        with (package / "core.py").open("a") as f:
            f.write("\\n" + effect + "\\n")
    bindir.mkdir(parents=True, exist_ok=True)
    for name in ("jirawarrior", "jw"):
        p = env_dir / "bin" / name
        if ((os.environ.get("BAD_TARGET_HELP") and promoting)
                or (os.environ.get("BAD_RECOVERY_HELP") and "--no-cache" in args)):
            p.write_text("#!/usr/bin/env python3\\nprint('broken')\\n")
        else:
            launcher = os.environ["TEST_LAUNCHER"].format(name=name)
            if name == "jw" and step in ("help", "check"):
                header, body = launcher.split("\\n", 1)
                launcher = f"{header}\\nimport sys\\nif '--{step}' in sys.argv: {effect}\\n{body}"
            p.write_text(launcher)
        p.chmod(0o644 if promoting and os.environ.get("BAD_TARGET_LAUNCH") else 0o755)
        entrypoint = bindir / name
        entrypoint.unlink(missing_ok=True)
        entrypoint.symlink_to(p)
    if staged:
        raise SystemExit()
    if promoting and os.environ.get("FOREIGN_PROMOTION_ENTRYPOINT"):
        foreign = tool_dir / "other-tool/bin/jw"
        foreign.parent.mkdir(parents=True)
        shutil.copy2(env_dir / "bin/jw", foreign)
        (bindir / "jw").unlink()
        (bindir / "jw").symlink_to(foreign)
        raise SystemExit(23)
    if promoting and os.environ.get("PARTIAL_PROMOTION"):
        state.write_text(json.dumps({"sha": sha, "usable": False}))
        raise SystemExit(23)
    state.write_text(json.dumps({"sha": sha, "usable": True}))
    raise SystemExit()
raise SystemExit(99)
""")
        uv.chmod(0o755)
        self.env = os.environ.copy()
        self.env.update(
            {
                "TMPDIR": str(self.root),
                "PATH": f"{uv.parent}:{self.env['PATH']}",
                "UV_LOG": str(self.uv_log),
                "COMMAND_CWDS": str(self.root / "command-cwds.jsonl"),
                "UV_TOOL_DIR": str(self.root / "tool"),
                "UV_TOOL_BIN_DIR": str(self.installed_bin),
                "UV_CACHE_DIR": str(self.root / "cache"),
                "STATE": str(self.state),
                "OLD_SHA": OLD,
                "OTHER_SHA": OTHER,
                "TEST_PYTHON": sys.executable,
                "TEST_SITE": sysconfig.get_path("purelib"),
                "TEST_SOURCE": str(ROOT / "src/jira_overview"),
                "TEST_LAUNCHER": launcher_script,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )

    def tearDown(self):
        self.temp.cleanup()

    def run_update(self, *args, cwd=None, smoke_timeout=None, **extra):
        env = self.env.copy()
        env.update(extra)
        command = ["python3", str(UPDATER)]
        if smoke_timeout is not None:
            command = [
                "python3", "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import update_uv_tool as updater; updater.SMOKE_TIMEOUT = float(sys.argv[2]); "
                "raise SystemExit(updater.main(sys.argv[3:]))",
                str(UPDATER.parent), str(smoke_timeout),
            ]
        return subprocess.run(
            [*command, *args],
            check=False,
            cwd=cwd or self.root,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_preparation_failure_does_not_touch_existing_tool(self):
        result = self.run_update(NEW, OLD, FAIL_STAGE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            json.loads(self.state.read_text()), {"sha": OLD, "usable": True}
        )
        for name in ("jirawarrior", "jw"):
            command = self.root / "tool/bin" / name
            self.assertEqual(
                subprocess.run(
                    [str(command), "--help"],
                    check=False,
                    env=self.env,
                    capture_output=True,
                ).returncode,
                0,
            )

    def test_broken_staged_snapshot_is_rejected_before_promotion(self):
        result = self.run_update(NEW, OLD, FAIL_SNAPSHOT="1", cwd=ROOT)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("staged synthetic snapshot --check failed", result.stderr)
        self.assertEqual(json.loads(self.state.read_text()), {"sha": OLD, "usable": True})
        invocations = [json.loads(line) for line in self.uv_log.read_text().splitlines()]
        self.assertFalse(any("--force" in call for call in invocations))

    def test_staged_cli_smoke_timeout_does_not_promote(self):
        for step in ("help", "check"):
            with self.subTest(step=step):
                result = self.run_update(
                    NEW, OLD, smoke_timeout=2, SMOKE_FAULT=f"staged:{step}:hang",
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("smoke timed out after 2s", result.stderr)
                self.assertIn(f"jw --{step}", result.stderr)
                self.assertEqual(json.loads(self.metadata.read_text())["vcs_info"]["commit_id"], OLD)
                invocations = [json.loads(line) for line in self.uv_log.read_text().splitlines()]
                self.assertFalse(any("--force" in call for call in invocations))

    def test_snapshot_check_ignores_pythonpath_checkout_override(self):
        poison = self.root / "poison/jira_overview"
        poison.mkdir(parents=True)
        (poison / "__init__.py").write_text("raise RuntimeError('imported checkout override')\n")
        result = self.run_update(NEW, OLD, PYTHONPATH=str(poison.parent), cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Staged synthetic snapshot --check passed", result.stdout)

    def test_failed_recovery_never_reports_a_confirmed_update(self):
        result = self.run_update(NEW, OLD, PARTIAL_PROMOTION="1", FAIL_RECOVERY="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("recovery did not confirm PREVIOUS_SHA", result.stderr)
        self.assertNotIn("Installed and verified", result.stdout)

    def test_failed_promotion_keeps_a_usable_previous_install_without_reinstall(self):
        result = self.run_update(NEW, OLD, FAIL_PROMOTION_BEFORE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("previous exact-SHA installation remains usable", result.stderr)
        calls = [json.loads(line) for line in self.uv_log.read_text().splitlines()]
        self.assertFalse(any("--no-cache" in call for call in calls))

    def test_broken_previous_commands_are_restored_and_both_commands_rechecked(self):
        result = self.run_update(NEW, OLD, FAIL_PROMOTION_BEFORE="1", BREAK_PREVIOUS="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("previous command was unusable, restored and verified PREVIOUS_SHA", result.stderr)
        calls = [json.loads(line) for line in self.uv_log.read_text().splitlines()]
        recovery = next(call for call in calls if "--no-cache" in call)
        self.assertTrue(recovery[-1].endswith("@" + OLD))
        commands = [json.loads(line)[1] for line in
                    (self.root / "command-cwds.jsonl").read_text().splitlines()]
        self.assertEqual([args[0] for args in commands[-4:]], ["--help", "--check"] * 2)

    def test_unknown_partial_provenance_refuses_recovery(self):
        result = self.run_update(NEW, OLD, UNKNOWN_PROMOTION="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown provenance; refusing to overwrite", result.stderr)
        calls = [json.loads(line) for line in self.uv_log.read_text().splitlines()]
        self.assertFalse(any("--no-cache" in call for call in calls))

    def test_failed_promotion_recovers_when_entire_installation_disappears(self):
        result = self.run_update(NEW, OLD, ERASE_PROMOTION="all")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("observed installed provenance: absent", result.stderr)
        self.assertIn("recovered and verified the previous exact-SHA installation", result.stderr)
        self.assertEqual(json.loads(self.state.read_text()), {"sha": OLD, "usable": True})

    def test_dangling_environment_is_not_treated_as_an_absent_installation(self):
        result = self.run_update(NEW, OLD, ERASE_PROMOTION="dangling-env")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown provenance; refusing to overwrite", result.stderr)
        self.assertEqual(
            (self.root / "tool/jirawarrior-tui").readlink(), self.root / "tool/missing"
        )
        self.assertFalse(self.state.exists())

    def test_dangling_entrypoint_is_not_treated_as_an_absent_installation(self):
        result = self.run_update(NEW, OLD, ERASE_PROMOTION="dangling-jw")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown provenance; refusing to overwrite", result.stderr)
        self.assertEqual(
            (self.root / "tool/bin/jw").readlink(), self.root / "tool/bin/missing"
        )
        self.assertFalse(self.state.exists())

    def test_absence_at_start_does_not_authorize_recovery_from_unverified_sha(self):
        shutil.rmtree(self.root / "tool")
        result = self.run_update(NEW, OLD)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot confirm PREVIOUS_SHA", result.stderr)
        self.assertFalse((self.root / "tool").exists())

    def test_recovery_with_matching_sha_but_broken_commands_is_not_verified(self):
        result = self.run_update(NEW, OLD, PARTIAL_PROMOTION="1", BAD_RECOVERY_HELP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("installed command failed --help", result.stderr)
        self.assertNotIn("recovered and verified", result.stderr)
        self.assertNotIn("Installed and verified", result.stdout)

    def test_foreign_provenance_is_not_overwritten(self):
        metadata = (
            self.root
            / "tool/jirawarrior-tui/lib/python3.12/site-packages/jirawarrior_tui-0.2.0.dist-info/direct_url.json"
        )
        metadata.write_text(
            json.dumps(
                {
                    "url": "https://attacker.invalid/jirawarrior-tui.git",
                    "vcs_info": {"vcs": "git", "commit_id": OLD},
                }
            )
        )
        other_distribution = metadata.parents[1] / "other-1.0.dist-info"
        other_distribution.mkdir()
        (other_distribution / "direct_url.json").write_text(
            json.dumps(
                {
                    "url": "https://github.com/aprudkin/jirawarrior-tui.git",
                    "vcs_info": {"vcs": "git", "commit_id": OLD},
                }
            )
        )
        result = self.run_update(NEW, OLD)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("installed provenance is unknown", result.stderr)
        self.assertEqual(
            json.loads(self.state.read_text()), {"sha": OLD, "usable": True}
        )
        invocations = [
            json.loads(line) for line in self.uv_log.read_text().splitlines()
        ]
        self.assertFalse(any(call[:2] == ["tool", "install"] for call in invocations))

    def test_foreign_entrypoint_blocks_promotion_even_with_known_environment(self):
        command = self.installed_bin / "jw"
        foreign = self.root / "tool/other-tool/bin/jw"
        foreign.parent.mkdir(parents=True)
        shutil.copy2(command, foreign)
        command.unlink()
        command.symlink_to(foreign)

        result = self.run_update(NEW, OLD)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("installed provenance is unknown", result.stderr)
        self.assertEqual(command.readlink(), foreign)
        self.assertEqual(json.loads(self.state.read_text()), {"sha": OLD, "usable": True})

    def test_foreign_entrypoint_blocks_recovery_even_with_known_environment(self):
        result = self.run_update(NEW, OLD, FOREIGN_PROMOTION_ENTRYPOINT="1")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown provenance; refusing to overwrite", result.stderr)
        self.assertEqual(
            (self.installed_bin / "jw").readlink(), self.root / "tool/other-tool/bin/jw"
        )

    def test_another_dist_info_blocks_update_even_without_direct_url(self):
        stale = (
            self.root
            / "tool/jirawarrior-tui/lib/python3.11/site-packages/jirawarrior_tui-0.1.0.dist-info"
        )
        stale.mkdir(parents=True)

        result = self.run_update(NEW, OLD)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("installed provenance is unknown", result.stderr)
        self.assertEqual(json.loads(self.state.read_text()), {"sha": OLD, "usable": True})

    def test_partial_promotion_is_reconciled_then_recovered_from_exact_sha(self):
        result = self.run_update(NEW, OLD, PARTIAL_PROMOTION="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"observed installed provenance: {NEW}", result.stderr)
        self.assertEqual(
            json.loads(self.state.read_text()), {"sha": OLD, "usable": True}
        )
        invocations = [
            json.loads(line) for line in self.uv_log.read_text().splitlines()
        ]
        promoted = next(
            i
            for i, call in enumerate(invocations)
            if call[-1].endswith("@" + NEW) and "--force" in call
        )
        recovery = invocations[promoted + 1 :]
        self.assertTrue(any(call[-1].endswith("@" + OLD) for call in recovery))
        self.assertTrue(any(call[:2] == ["tool", "dir"] for call in invocations))

    def test_cli_invoked_from_checkout_runs_installed_commands_in_check_temp_dir(self):
        result = self.run_update(NEW, OLD, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        invocations = [
            json.loads(line)
            for line in (self.root / "command-cwds.jsonl").read_text().splitlines()
        ]
        self.assertTrue(any(arguments == ["--help"] for _, arguments in invocations))
        self.assertTrue(
            any(arguments[:1] == ["--check"] for _, arguments in invocations)
        )
        self.assertTrue(all(Path(cwd) != ROOT for cwd, _ in invocations))
        self.assertTrue(
            all(
                Path(cwd).name.startswith("jirawarrior-cli-check-")
                for cwd, _ in invocations
            )
        )

    def test_non_executable_promoted_command_recovers_from_previous_sha(self):
        result = self.run_update(NEW, OLD, BAD_TARGET_LAUNCH="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restored and verified PREVIOUS_SHA", result.stderr)
        self.assertEqual(
            json.loads(self.state.read_text()), {"sha": OLD, "usable": True}
        )
        for name in ("jirawarrior", "jw"):
            command = self.root / "tool/bin" / name
            self.assertEqual(
                subprocess.run(
                    [str(command), "--help"],
                    check=False,
                    env=self.env,
                    capture_output=True,
                ).returncode,
                0,
            )

    def test_failed_post_promotion_check_restores_known_previous_sha(self):
        result = self.run_update(NEW, OLD, BAD_TARGET_HELP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restored and verified PREVIOUS_SHA", result.stderr)
        self.assertEqual(
            json.loads(self.state.read_text()), {"sha": OLD, "usable": True}
        )

    def test_broken_installed_snapshot_restores_previous_sha_despite_passing_stage(self):
        result = self.run_update(NEW, OLD, FAIL_INSTALLED_SNAPSHOT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Staged synthetic snapshot --check passed", result.stdout)
        self.assertIn("installed synthetic snapshot --check failed", result.stderr)
        self.assertIn("restored and verified PREVIOUS_SHA", result.stderr)
        self.assertNotIn("Installed and verified", result.stdout)
        self.assertEqual(json.loads(self.state.read_text()), {"sha": OLD, "usable": True})

    def test_installed_snapshot_timeout_restores_previous_sha(self):
        result = self.run_update(
            NEW, OLD, smoke_timeout=3, SMOKE_FAULT="installed:snapshot:hang",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("smoke timed out after 3s", result.stderr)
        self.assertIn("restored and verified PREVIOUS_SHA", result.stderr)
        self.assertEqual(json.loads(self.metadata.read_text())["vcs_info"]["commit_id"], OLD)

    def test_installed_snapshot_cannot_confirm_update_after_link_disappears(self):
        result = self.run_update(NEW, OLD, SMOKE_FAULT="installed:snapshot:remove-link")

        self.assertEqual(result.returncode, 1)
        self.assertIn("installation changed during smoke verification", result.stderr)
        self.assertIn("refusing recovery", result.stderr)
        self.assertNotIn("Installed and verified", result.stdout)
        self.assertFalse((self.installed_bin / "jw").is_symlink())
        self.assertEqual(json.loads(self.metadata.read_text())["vcs_info"]["commit_id"], NEW)

    def test_recovered_snapshot_cannot_confirm_rollback_after_sha_changes(self):
        result = self.run_update(
            NEW, OLD, PARTIAL_PROMOTION="1", SMOKE_FAULT="recovery:snapshot:change-sha",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("recovery could not verify PREVIOUS_SHA", result.stderr)
        self.assertIn("installation changed during smoke verification", result.stderr)
        self.assertNotIn("recovered and verified", result.stderr)
        self.assertEqual(json.loads(self.metadata.read_text())["vcs_info"]["commit_id"], OTHER)

    def test_success_checks_both_staged_commands_then_promotes_exact_sha(self):
        result = self.run_update(NEW, OLD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("missing-token --check smoke", result.stdout)
        self.assertIn("staged and installed synthetic snapshot --check passed", result.stdout)
        self.assertIn("not live Jira acceptance", result.stdout)
        self.assertEqual(
            json.loads(self.state.read_text()), {"sha": NEW, "usable": True}
        )
        invocations = [
            json.loads(line) for line in self.uv_log.read_text().splitlines()
        ]
        self.assertTrue(
            any(
                call[-1].endswith("@" + NEW) and "--force" not in call
                for call in invocations
            )
        )
        self.assertTrue(
            any(
                call[-1].endswith("@" + NEW) and "--force" in call
                for call in invocations
            )
        )


if __name__ == "__main__":
    unittest.main()
