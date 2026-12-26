"""Public verification boundary on tiny synthetic repos, not recursive real suites."""
import concurrent.futures
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class VerificationEntrypointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jw-verification-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("scripts", "tests", ".githooks"):
            (self.root / directory).mkdir()
        for name in ("verify.py", "check_attempt.py"):
            shutil.copy2(ROOT / "scripts" / name, self.root / "scripts" / name)
        for name in ("pre-commit", "pre-push"):
            shutil.copy2(ROOT / ".githooks" / name, self.root / ".githooks" / name)
        (self.root / ".gitignore").write_text("__pycache__/\n.venv/\n")
        for name in ("configuration", "sprint", "sprint_api", "profile_control"):
            (self.root / "tests" / f"test_{name}.py").write_text(
                "import unittest\nclass Control(unittest.TestCase):\n def test_control(self): self.assertTrue(True)\n")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("GIT_") and key != "PYTHONDONTWRITEBYTECODE"}
        self.env.update(UV_NO_PROJECT="1", UV_PYTHON=sys.executable)
        for args in (("init", "-q"), ("config", "user.name", "Synthetic"),
                     ("config", "user.email", "synthetic@example.invalid")):
            self.assertEqual(self.git(*args).returncode, 0)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], env=self.env,
                              capture_output=True, text=True, check=False)

    def verify_command(self, *args):
        return ['uv', 'run', '--frozen', 'python', '-B', 'scripts/verify.py', *args]

    def run_verify(self, *args):
        return subprocess.run(self.verify_command(*args), cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=30, check=False)

    def prepare_full_candidate(self):
        # Substitute the workload, one deadline and the dependency inventory
        # in this throwaway checkout. The real CLI, hashing and hooks still arbitrate.
        script = self.root / "scripts/verify.py"
        body, entrypoint = script.read_text().rsplit('\nif __name__ == "__main__":', 1)
        script.write_text(body + textwrap.dedent("""
            import signal
            import socket
            import time

            import check_attempt

            def synthetic_mode():
                control = ROOT / ".git/full-control"
                return control.read_text() if control.exists() else "pass"

            def dependencies():
                rendezvous = ROOT / ".git/gate-rendezvous"
                if sys.argv[1] == "pre-push" and rendezvous.exists():
                    port = int(rendezvous.read_text())
                    with socket.create_connection(("127.0.0.1", port), timeout=15) as stream:
                        stream.sendall(b"D")
                        if stream.recv(1) != b"R":
                            raise OSError("Dependency check was not released")
                return [ROOT / ".git/full-dependency"]

            original_execute = execute
            def execute(profile):
                if profile != "full":
                    return original_execute(profile)
                mode = synthetic_mode()
                if mode == "real-workload":
                    from unittest.mock import patch

                    with patch.object(sys, "platform", "darwin"), patch.object(shutil, "which", return_value=sys.executable):
                        return original_execute(profile)
                if mode == "fail":
                    return 7
                if mode == "timeout":
                    time.sleep(20)
                if mode == "crash":
                    os.kill(os.getppid(), signal.SIGKILL)
                if mode == "hold":
                    (ROOT / ".git/full-ready").touch()
                    deadline = time.monotonic() + 30
                    while not (ROOT / ".git/full-release").exists():
                        if time.monotonic() >= deadline:
                            return 8
                        time.sleep(0.02)
                return 0

            original_run = run
            def run(repo, command, profile, **kwargs):
                if profile == "full":
                    mode = synthetic_mode()
                    if mode == "timeout":
                        kwargs["timeout"] = 0.5
                    if mode == "fsync-error":
                        original_sync = check_attempt.sync_directory

                        def sync_directory(path):
                            if (path / "result.json").is_file():
                                raise OSError("synthetic result directory fsync failure")
                            original_sync(path)

                        check_attempt.sync_directory = sync_directory
                return original_run(repo, command, profile, **kwargs)
            """) + '\nif __name__ == "__main__":' + entrypoint)
        self.full_control = self.root / ".git/full-control"
        self.full_dependency = self.root / ".git/full-dependency"
        self.full_dependency.write_text("version 1")
        self.assertEqual(self.git("add", ".").returncode, 0)
        self.assertEqual(self.git("commit", "-qm", "candidate").returncode, 0)
        self.assertEqual(self.run_verify("install-hook").returncode, 0)
        remote = self.root / ".git/synthetic-remote.git"
        self.assertEqual(self.git("init", "--bare", str(remote)).returncode, 0)
        self.assertEqual(self.git("remote", "add", "synthetic", str(remote)).returncode, 0)

    def push_candidate(self):
        return self.git("push", "--dry-run", "synthetic", "HEAD:main")

    def push_during_dependency_check(self, on_check):
        rendezvous = self.root / ".git/gate-rendezvous"
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor, socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(15)
                rendezvous.write_text(str(listener.getsockname()[1]))
                pending = executor.submit(self.push_candidate)
                stream, _ = listener.accept()
                with stream:
                    stream.settimeout(15)
                    self.assertEqual(stream.recv(1), b"D")
                    on_check()
                    stream.sendall(b"R")
                return pending.result(timeout=15)
        finally:
            rendezvous.unlink(missing_ok=True)

    def passing_full(self):
        completed = self.run_verify("full")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        receipt = json.loads(completed.stdout)
        self.assertEqual(receipt["outcome"], "PASS")
        return receipt["attempt"]

    def test_profile_runs_only_selected_module_and_rejects_unknown(self):
        (self.root / "tests/test_sprint.py").write_text("raise RuntimeError('other profile must not run')\n")
        result = self.run_verify("profile", "profile_control")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["outcome"], "PASS")
        unknown = self.run_verify("profile", "unknown")
        self.assertEqual(unknown.returncode, 2)
        self.assertNotIn("RuntimeError", unknown.stderr)

    def test_actual_commit_passes_control_rejects_failure_and_unstaged_mask(self):
        self.assertEqual(self.run_verify("install-hook").returncode, 0)
        self.git("add", ".")
        good = self.git("commit", "-qm", "synthetic control")
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        test = self.root / "tests/test_configuration.py"
        test.write_text(test.read_text().replace("self.assertTrue(True)", "self.fail('intentional error')"))
        self.git("add", ".")
        bad = self.git("commit", "-qm", "must fail")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("FAIL", bad.stdout + bad.stderr)
        test.write_text(test.read_text().replace("self.fail('intentional error')", "self.assertTrue(True)"))
        masked = self.git("commit", "-qm", "must reject unstaged fix")
        self.assertNotEqual(masked.returncode, 0)
        self.assertIn("Unstaged", masked.stdout + masked.stderr)

    def reject_untracked_import(self, helper):
        self.assertEqual(self.run_verify("install-hook").returncode, 0)
        (self.root / "tests/test_configuration.py").write_text(
            "import sys, unittest\nfrom pathlib import Path\n"
            f"sys.path.insert(0, str(Path.cwd() / {str(helper.parent)!r}))\n"
            "from synthetic_helper import answer\n"
            "class Control(unittest.TestCase):\n def test_answer(self): self.assertEqual(answer(), 42)\n"
        )
        self.assertEqual(self.git("add", ".").returncode, 0)
        (self.root / helper.parent).mkdir(parents=True, exist_ok=True)
        (self.root / helper).write_text("def answer(): return 42\n")
        masked = self.git("commit", "-qm", "missing helper")
        self.assertNotEqual(masked.returncode, 0)
        self.assertIn("Untracked check inputs", masked.stdout + masked.stderr)
        self.assertEqual(self.git("add", str(helper)).returncode, 0)
        fixed = self.git("commit", "-qm", "include helper")
        self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)

    def test_actual_commit_rejects_an_untracked_import(self):
        self.reject_untracked_import(Path("tests/synthetic_helper.py"))

    def test_actual_commit_rejects_an_untracked_root_import(self):
        self.reject_untracked_import(Path("synthetic_helper.py"))

    def test_actual_commit_rejects_an_untracked_import_outside_check_directories(self):
        self.reject_untracked_import(Path("plugins/synthetic_helper.py"))

    def test_fast_rejects_a_failure_in_sprint_api(self):
        (self.root / "tests/test_sprint_api.py").write_text(
            "import unittest\nclass Control(unittest.TestCase):\n def test_guard(self): self.fail('sprint API guard')\n")
        result = self.run_verify("fast")
        self.assertNotEqual(result.returncode, 0)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["outcome"], "FAIL")
        self.assertIn("sprint API guard", (Path(receipt["directory"]) / "stderr").read_text())

    def test_selected_sprint_api_requires_discoverable_tests(self):
        module = self.root / "tests/test_sprint_api.py"
        for state in ("missing", "empty"):
            if state == "missing":
                module.unlink()
                commands = (("fast",),)
            else:
                module.write_text("")
                commands = (("fast",), ("profile", "sprint_api"))
            for command in commands:
                with self.subTest(state=state, command=command):
                    result = self.run_verify(*command)
                    self.assertNotEqual(result.returncode, 0)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt["outcome"], "FAIL")
                    self.assertIn("No tests discovered for tests/test_sprint_api.py",
                                  (Path(receipt["directory"]) / "stderr").read_text())

    def test_fast_reports_a_skipped_sprint_api_module(self):
        (self.root / "tests/test_sprint_api.py").write_text(
            "import unittest\nraise unittest.SkipTest('synthetic module skip')\n")
        result = self.run_verify("fast")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["outcome"], "PASS")
        stderr = (Path(receipt["directory"]) / "stderr").read_text()
        self.assertIn("synthetic module skip", stderr)
        self.assertIn("skipped=1", stderr)

    def test_install_preserves_foreign_hook_configuration(self):
        self.git("config", "core.hooksPath", "foreign-hooks")
        self.assertNotEqual(self.run_verify("install-hook").returncode, 0)
        self.assertEqual(self.git("config", "--get", "core.hooksPath").stdout.strip(), "foreign-hooks")

    def test_full_rejects_stale_lock_without_rewriting_project_files(self):
        project = self.root / "pyproject.toml"
        lock = self.root / "uv.lock"
        project.write_text('[project]\nname = "synthetic"\nversion = "0.0.0"\nrequires-python = ">=3.11"\n')
        env = self.env.copy()
        del env["UV_NO_PROJECT"]
        env.update(UV_OFFLINE="1", UV_CACHE_DIR=str(self.root / ".git/uv-cache"))
        locked = subprocess.run(["uv", "lock"], cwd=self.root, env=env, capture_output=True, text=True,
                                timeout=30, check=False)
        self.assertEqual(locked.returncode, 0, locked.stdout + locked.stderr)
        original_lock = lock.read_bytes()
        self.prepare_full_candidate()
        self.full_control.write_text("real-workload")
        command = [sys.executable, "-B", "scripts/verify.py", "full"]
        current = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True,
                                 timeout=30, check=False)
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        self.assertEqual(json.loads(current.stdout)["outcome"], "PASS")

        changed_project = project.read_bytes().replace(b">=3.11", b">=3.10")
        project.write_bytes(changed_project)
        stale = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True,
                               timeout=30, check=False)
        self.assertEqual(stale.returncode, 1, stale.stdout + stale.stderr)
        receipt = json.loads(stale.stdout)
        self.assertEqual(receipt["outcome"], "FAIL")
        self.assertIn("uv", (Path(receipt["directory"]) / "stderr").read_text())
        self.assertEqual(lock.read_bytes(), original_lock)
        self.assertEqual(project.read_bytes(), changed_project)

    def test_readme_full_command_authorizes_actual_push_only_while_clean(self):
        self.prepare_full_candidate()
        attempt = self.passing_full()
        self.assertEqual(self.run_verify("verify-full", attempt).returncode, 0)
        pushed = self.push_candidate()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.full_dependency.write_text("version 2")
        mismatched = self.push_candidate()
        self.assertNotEqual(mismatched.returncode, 0)
        self.assertIn("exact candidate/environment", mismatched.stderr)
        self.full_dependency.write_text("version 1")
        (self.root / "fixture").write_text("unverified")
        self.assertNotEqual(self.run_verify("verify-full", attempt).returncode, 0)
        self.assertNotEqual(self.push_candidate().returncode, 0)

    def test_full_pass_on_dirty_tree_cannot_authorize_publication(self):
        self.prepare_full_candidate()
        (self.root / "tests/test_configuration.py").write_text("# local fix\n")
        attempt = self.passing_full()
        verified = self.run_verify("verify-full", attempt)
        self.assertNotEqual(verified.returncode, 0)
        self.assertIn("clean candidate", verified.stderr)
        pushed = self.push_candidate()
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("clean candidate", pushed.stderr)

    def test_hidden_tracked_edits_block_both_publication_and_commit(self):
        self.prepare_full_candidate()
        hidden = "tests/test_configuration.py"
        path = self.root / hidden
        original = path.read_text()
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.assertEqual(self.git("update-index", f"--{flag}", "--", hidden).returncode, 0)
                try:
                    path.write_text("# Hidden local change\n")
                    self.assertEqual(self.git("status", "--porcelain").stdout, "")
                    attempt = self.passing_full()
                    for denied in (self.run_verify("verify-full", attempt), self.push_candidate()):
                        self.assertNotEqual(denied.returncode, 0)
                        self.assertIn(f"Hidden tracked path {hidden!r}", denied.stderr)
                    denied = self.git("commit", "--allow-empty", "-qm", "masked change")
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn(f"Hidden tracked path {hidden!r}", denied.stderr)
                finally:
                    self.assertEqual(self.git("update-index", f"--no-{flag}", "--", hidden).returncode, 0)
                    path.write_text(original)

    def test_fsync_failure_does_not_authorize_publication_even_with_visible_pass(self):
        self.prepare_full_candidate()
        previous = self.passing_full()
        self.assertEqual(self.run_verify("verify-full", previous).returncode, 0)
        self.assertEqual(self.push_candidate().returncode, 0)
        self.full_control.write_text("fsync-error")
        interrupted = self.run_verify("full")
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertIn("synthetic result directory fsync failure", interrupted.stderr)
        receipts = [json.loads(path.read_text())
                    for path in (self.root / ".git/check-attempts").glob("*/result.json")
                    if path.parent.name != previous]
        [unpersisted] = receipts
        self.assertEqual(unpersisted["outcome"], "PASS")
        self.assertNotEqual(self.run_verify("verify-full", previous).returncode, 0)
        for denied in (self.run_verify("verify-full", unpersisted["attempt"]), self.push_candidate()):
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("receipt was not saved successfully", denied.stderr)

    def test_latest_failure_timeout_or_crash_replaces_pass_without_source_change(self):
        self.prepare_full_candidate()
        for mode, outcome in (("fail", "FAIL"), ("timeout", "TIMEOUT"), ("crash", "UNKNOWN")):
            with self.subTest(mode=mode):
                self.full_control.write_text("pass")
                previous = self.passing_full()
                pushed = self.push_candidate()
                self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
                self.full_control.write_text(mode)
                failed = self.run_verify("full")
                self.assertNotEqual(failed.returncode, 0)
                if mode != "crash":
                    self.assertEqual(json.loads(failed.stdout)["outcome"], outcome)
                self.assertNotEqual(self.run_verify("verify-full", previous).returncode, 0)
                pushed = self.push_candidate()
                self.assertNotEqual(pushed.returncode, 0)
                self.assertIn(f"({outcome})", pushed.stderr)

    def test_overlapping_full_attempts_are_ordered_by_start_not_finish(self):
        self.prepare_full_candidate()
        previous = self.passing_full()
        self.full_control.write_text("hold")
        with subprocess.Popen(self.verify_command("full"), cwd=self.root, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as older:
            try:
                marker = self.root / ".git/full-ready"
                deadline = time.monotonic() + 15
                while not marker.exists() and older.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "first full did not reach the synthetic workload")
                self.assertNotEqual(self.run_verify("verify-full", previous).returncode, 0)
                pending = self.push_candidate()
                self.assertNotEqual(pending.returncode, 0)
                self.assertIn("(UNKNOWN)", pending.stderr)
                self.full_control.write_text("fail")
                failed = self.run_verify("full")
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(json.loads(failed.stdout)["outcome"], "FAIL")
            finally:
                (self.root / ".git/full-release").touch()
            stdout, stderr = older.communicate(timeout=30)
        self.assertEqual(older.returncode, 0, stdout + stderr)
        receipt = json.loads(stdout)
        self.assertEqual(receipt["outcome"], "PASS")
        self.assertNotEqual(self.run_verify("verify-full", receipt["attempt"]).returncode, 0)
        pushed = self.push_candidate()
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("(FAIL)", pushed.stderr)

    def test_push_rejects_receipt_superseded_during_dependency_check(self):
        self.prepare_full_candidate()
        self.passing_full()
        denied = self.push_during_dependency_check(self.passing_full)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("newer full attempt started", denied.stderr)
        self.assertEqual(self.push_candidate().returncode, 0)

    def test_push_requires_candidate_to_stay_clean_during_dependency_check(self):
        self.prepare_full_candidate()
        self.passing_full()
        pushed = self.push_during_dependency_check(lambda: None)
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)

        tracked = self.root / "tests/test_configuration.py"
        denied = self.push_during_dependency_check(lambda: tracked.write_text("# local edit\n"))
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("clean candidate", denied.stderr)


if __name__ == "__main__":
    unittest.main()
