#!/usr/bin/env python3
"""Run deterministic checks with repository-local immutable command receipts."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

from check_attempt import candidate, environment, git, latest_full, load, record_full_start, run

ROOT = Path(__file__).resolve().parents[1]
FAST_TESTS = ("configuration", "sprint", "sprint_api")
CHECK_INPUTS = ("src", "tests", "scripts", ".githooks", ".gitignore", "pyproject.toml", "uv.lock", ":(glob)**/*.py")


def profiles():
    return {path.stem.removeprefix("test_"): path for path in (ROOT / "tests").glob("test_*.py")}


def install_hook():
    existing = subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=ROOT,
                              capture_output=True, text=True, check=False)
    if existing.returncode == 0 and existing.stdout.strip() != ".githooks":
        raise ValueError("Existing core.hooksPath differs; refusing to replace foreign hooks")
    default = Path(git(ROOT, "rev-parse", "--git-path", "hooks").decode().strip())
    if not default.is_absolute():
        default = ROOT / default
    if existing.returncode != 0 and default.exists() and any(
        file.is_file() and not file.name.endswith(".sample") for file in default.iterdir()
    ):
        raise ValueError("Existing local hooks; integrate explicitly, do not replace")
    subprocess.run(["git", "config", "--local", "core.hooksPath", ".githooks"], cwd=ROOT, check=True)
    print("Installed repository-local .githooks (shared by its worktrees).")
    return 0


def dependencies():
    paths = [Path(sysconfig.get_path('stdlib')), Path(sysconfig.get_path('purelib'))]
    paths += [file for file in (ROOT / '.venv/pyvenv.cfg', ROOT / 'uv.lock') if file.is_file()]
    paths += [Path(value) for name in ('uv', 'task', 'ps', 'lsof') if (value := shutil.which(name))]
    return sorted({str(file.absolute()) for file in paths})


def check_command(profile):
    return [sys.executable, "-B", str(ROOT / "scripts/verify.py"), "_run", profile]


def reject_hidden_entries(entries):
    # ls-files -v prints S for skip-worktree and lowercases assume-unchanged tags.
    for entry in entries.split(b"\0"):
        if entry.startswith(b"S ") or entry[:1].islower():
            path = os.fsdecode(entry[2:])
            raise ValueError(f"Hidden tracked path {path!r}: clear assume-unchanged/skip-worktree and rerun checks")


def require_clean_candidate():
    reject_hidden_entries(git(ROOT, "ls-files", "-v", "-z"))
    if git(ROOT, "status", "--porcelain", "--untracked-files=all").strip():
        raise ValueError("Main publication requires a clean candidate; commit intended changes and rerun full")


def full_receipt(attempt=None, *, expected_head=None):
    require_clean_candidate()
    latest = latest_full(ROOT)
    if attempt is not None and attempt != latest:
        raise ValueError(f"Only the latest started full attempt ({latest}) can authorize main publication")
    try:
        directory, receipt = load(ROOT, latest)
    except ValueError as error:
        raise ValueError(f"Latest full attempt ({latest}): {error}") from error
    if receipt["outcome"] != "PASS":
        raise ValueError(f"Latest full did not pass ({receipt['outcome']}); inspect {directory} or rerun full")
    command = check_command("full")
    current = candidate(ROOT)
    if expected_head is not None and current["head"] != expected_head:
        raise ValueError("Run full in the actual outgoing main candidate checkout")
    if not (receipt["label"] == "full"
            and receipt["command"] == command and receipt["repository"] == str(ROOT)
            and receipt["candidate"] == receipt.get("candidateAfter") == current
            and receipt["environment"] == environment(command, dependencies())):
        raise ValueError("No current full receipt for this exact candidate/environment; rerun full")
    require_clean_candidate()
    if git(ROOT, "rev-parse", "--verify", "HEAD").decode().strip() != current["head"]:
        raise ValueError("Candidate HEAD changed during verification; rerun full for the outgoing candidate")
    if latest != latest_full(ROOT):
        raise ValueError("A newer full attempt started during verification; verify its receipt")
    return directory


def pre_push():
    for line in sys.stdin:
        _, local_sha, remote_ref, _ = line.split()
        if remote_ref != "refs/heads/main" or set(local_sha) == {"0"}:
            continue
        full_receipt(expected_head=local_sha)
    return 0


def _run_suite(pattern):
    import unittest

    suite = unittest.TestLoader().discover("tests", pattern=pattern)
    # Unlike 3.12+, the Python 3.11 unittest CLI returns success for zero tests.
    if not suite.countTestCases():
        raise ValueError(f"No tests discovered for tests/{pattern}")
    return int(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())


def execute(profile):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if profile == "full":
        missing = [name for name in ("lsof", "ps", "task") if not shutil.which(name)]
        if sys.platform != "darwin" or missing:
            print("NOT RUN: full requires macOS and lsof, ps, Go Task; missing: " + ", ".join(missing), file=sys.stderr)
            return 2
        selected = [None]
    else:
        selected = FAST_TESTS if profile == "fast" else [profile]
    statuses = []
    for name in selected:
        pattern = f"test_{name}.py" if name else "test*.py"
        command = [sys.executable, "-B", str(ROOT / "scripts/verify.py"), "_suite", pattern]
        print("CHECK " + json.dumps(command), flush=True)
        statuses.append(subprocess.run(command, cwd=ROOT, env=env, check=False).returncode)
    if profile == "full" and not any(statuses):
        command = ["uv", "lock", "--check"]
        print("CHECK " + json.dumps(command), flush=True)
        statuses.append(subprocess.run(command, cwd=ROOT, env=env, check=False).returncode)
    return int(any(statuses))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fast", "full", "profile", "install-hook", "pre-commit", "pre-push", "verify-full", "_run", "_suite"))
    parser.add_argument("name", nargs="?")
    args = parser.parse_args()
    if args.mode == "install-hook":
        if args.name:
            parser.error("install-hook does not accept an ID/profile")
        return install_hook()
    if args.mode == "pre-push":
        if args.name:
            parser.error("pre-push does not accept an ID/profile")
        return pre_push()
    if args.mode == "verify-full":
        if not args.name:
            parser.error('verify-full requires an attempt ID')
        print(full_receipt(args.name))
        return 0
    if args.mode == "_suite":
        return _run_suite(args.name)
    if args.mode == "_run":
        if args.name not in ("full", "fast", *profiles()):
            parser.error("Unknown internal profile")
        return execute(args.name)
    if args.mode == "profile":
        if not args.name or args.name.removeprefix("test_") not in profiles():
            parser.error("unknown test profile")
        profile = args.name.removeprefix("test_")
    else:
        if args.name:
            parser.error(args.mode + " does not accept an ID/profile")
        profile = args.mode
    if profile == "pre-commit":
        # Preserve the hook's index, including temporary indexes used by git commit.
        reject_hidden_entries(subprocess.check_output(["git", "ls-files", "-v", "-z"], cwd=ROOT))
        if subprocess.run(["git", "diff", "--quiet", "--", *CHECK_INPUTS], cwd=ROOT, check=False).returncode:
            raise ValueError("Unstaged check inputs: stage intended code before committing")
        if subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "-z", "--", *CHECK_INPUTS],
                                   cwd=ROOT):
            raise ValueError("Untracked check inputs: add intended files or remove them before committing")
        subprocess.run(["git", "diff", "--cached", "--check"], cwd=ROOT, check=True)
        profile = "fast"
    attempt = record_full_start(ROOT) if profile == "full" else None
    result = run(ROOT, check_command(profile), profile, timeout=1800 if profile == "full" else 600,
                 attempt=attempt, dependencies=dependencies())
    print(json.dumps(result))
    return 0 if result["outcome"] == "PASS" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
