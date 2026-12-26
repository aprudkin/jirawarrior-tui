#!/usr/bin/env python3
"""Private, repository-local command receipts. No journal, scheduler or automatic retry."""
import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path


_RESULT_SAVED = "result-saved"


# Receipt creation from instruction_patches.atomic_create, kept standalone so
# the runner can be vendored without installing Pi or its patch engine.
def atomic_create(path, data, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        os.fchmod(stream.fileno(), mode)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True) + "\n").encode()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE,
                                   env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})


def candidate(repo):
    names = set(git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")) - {b""}
    files = {}
    for raw in sorted(names):
        name = os.fsdecode(raw)
        path = repo / name
        if path.is_symlink():
            value = ["symlink", os.readlink(path)]
        elif path.is_file():
            value = ["file", bool(path.stat().st_mode & 0o111), sha(path.read_bytes())]
        elif not path.exists():
            value = ["deleted"]
        else:
            raise ValueError("Unsupported candidate entry (including submodule): " + name)
        files[name] = value
    try:
        head = git(repo, "rev-parse", "--verify", "HEAD").decode().strip()
    except subprocess.CalledProcessError:
        head = None
    return {"head": head, "filesSha256": sha(encoded(files)),
            "indexSha256": sha(git(repo, "ls-files", "--stage", "-z")),
            "diffSha256": sha(git(repo, "diff", "--binary", "--no-ext-diff", *( ["HEAD"] if head else [] ))),
            "fileCount": len(files)}


def input_digest(path, ancestors=frozenset()):
    """Hash only explicitly declared files/trees, retaining symlink routing identity."""
    resolved = path.resolve()
    if resolved in ancestors:
        raise ValueError("Dependency symlink cycle")
    if path.is_dir():
        values = {item.name: input_digest(item, ancestors | {resolved})
                  for item in sorted(path.iterdir())
                  if item.name != "__pycache__" and item.suffix != ".pyc"}
        content = sha(encoded(values))
    elif path.is_file():
        content = sha(path.read_bytes())
    else:
        raise ValueError("Missing/unsupported dependency: " + str(path))
    return {"resolved": str(resolved), "sha256": content,
            "executable": bool(path.stat().st_mode & 0o111)}


def command_environment():
    # macOS /usr/bin/git (xcrun) supplies SDK/CPATH and prepends git-core to PATH.
    # Use that same effective environment for checks AND hook validation; do not
    # waive compiler variables or ignore changed tool paths to force a match.
    script = 'import os,json; print(json.dumps(dict(os.environ)))'
    alias = '!' + shlex.join([sys.executable, '-c', script])
    raw = subprocess.check_output(['git', '-c', 'alias.check-receipt-env=' + alias,
                                   'check-receipt-env'], text=True)
    try:
        env = json.loads(raw)
    except ValueError as error:
        raise ValueError('Could not identify the Git check environment') from error
    env = {key: value for key, value in env.items() if not key.startswith('GIT_')}
    # Re-entering Git prepends an identical directory; duplicate search entries
    # do not alter executable selection, but their order relative to others does.
    env['PATH'] = os.pathsep.join(dict.fromkeys(env.get('PATH', '').split(os.pathsep)))
    return env


def environment(command, dependencies=()):
    # Values are hashed, never copied to receipts. Shell bookkeeping is not a dependency.
    effective = command_environment()
    env = {key: value for key, value in effective.items()
           if key not in {"_", "PWD", "OLDPWD", "SHLVL"} and not key.startswith("GIT_")}
    executable = shutil.which(command[0], path=effective.get('PATH'))
    inputs = {str(Path(file).absolute()): input_digest(Path(file)) for file in dependencies}
    return {"variablesSha256": sha(encoded(env)), "platform": platform.platform(),
            "dependencies": inputs, "executable": executable,
            "executableSha256": sha(Path(executable).read_bytes()) if executable else None,
            "python": sys.version, "runnerSha256": sha(Path(__file__).read_bytes())}


def store(repo):
    common = Path(os.fsdecode(git(repo, "rev-parse", "--git-common-dir")).strip())
    if not common.is_absolute():
        common = repo / common
    root = common.resolve() / "check-attempts"
    if root.is_symlink():
        raise ValueError("Unsafe receipt directory")
    root.mkdir(mode=0o700, exist_ok=True)
    if root.stat().st_uid != os.geteuid() or not root.is_dir():
        raise ValueError("Unsafe receipt owner")
    os.chmod(root, 0o700)
    return root


def record_full_start(repo):
    """Reserve publication order before probing inputs or launching checks."""
    root = store(repo)
    attempt = str(uuid.uuid4())
    pending = root / (".full-start-" + attempt)
    atomic_create(pending, (attempt + "\n").encode(), 0o600)
    try:
        # This replacement, not the clock or finish order, defines the latest start.
        pending.replace(root / ".latest-full")
        sync_directory(root)
    finally:
        pending.unlink(missing_ok=True)
    return attempt


def latest_full(repo):
    try:
        return (store(repo) / ".latest-full").read_text().strip()
    except FileNotFoundError as error:
        raise ValueError("Run full before main promotion/push") from error


def attempt_path(repo, attempt):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", attempt):
        raise ValueError("Invalid attempt ID")
    path = store(repo) / attempt
    if path.is_symlink():
        raise ValueError("Unsafe attempt directory")
    return path


def now():
    return datetime.now(UTC).isoformat()


def run(repo, command, label, timeout=600, attempt=None, dependencies=()):
    if not command or timeout <= 0:
        raise ValueError("Command and positive timeout required")
    attempt = attempt or str(uuid.uuid4())
    directory = attempt_path(repo, attempt)
    directory.mkdir(mode=0o700)  # Collision/retry never opens an existing attempt.
    before = candidate(repo)
    start = {"version": 1, "attempt": attempt, "repository": str(repo), "command": command,
             "label": label, "startedAt": now(), "outcome": "STARTED", "pid": os.getpid(),
             "timeoutSeconds": timeout, "candidate": before, "environment": environment(command, dependencies),
             "stdout": str(directory / "stdout"), "stderr": str(directory / "stderr")}
    atomic_create(directory / "start.json", encoded(start), 0o600)
    began = time.monotonic()
    code, process, detail = None, None, None
    def interrupted(signum, frame):
        raise InterruptedError("Runner received signal " + str(signum))
    previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        with (directory / "stdout").open("xb") as out, (directory / "stderr").open("xb") as err:
            os.chmod(out.name, 0o600)
            os.chmod(err.name, 0o600)
            process = subprocess.Popen(command, cwd=repo, stdout=out, stderr=err, start_new_session=True,
                                       env={**command_environment(), 'PWD': str(repo)})
            code = process.wait(timeout=timeout)
            outcome = "PASS" if code == 0 else "INTERRUPTED" if code < 0 else "FAIL"
    except subprocess.TimeoutExpired:
        outcome = "TIMEOUT"
    except (InterruptedError, KeyboardInterrupt):
        outcome = "INTERRUPTED"
    except OSError as error:
        outcome, detail = "ERROR", type(error).__name__
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if process:
            # Also stop descendants retaining output descriptors after their leader exits.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            code = process.returncode
    after = candidate(repo)
    if outcome == "PASS" and (before != after or start["environment"] != environment(command, dependencies)):
        outcome = "INVALIDATED"
    skip_count = re.compile(r'(?:skipped=|# skipped )(\d+)')
    test_summary = re.compile(r'Ran \d+ tests?|# tests \d+')
    reported_skips = None
    for name in ('stdout', 'stderr'):
        with (directory / name).open(errors='replace') as log:
            for line in log:
                for match in skip_count.finditer(line):
                    reported_skips = (reported_skips or 0) + int(match[1])
                if reported_skips is None and test_summary.search(line):
                    reported_skips = 0
    result = {**start, "endedAt": now(), "durationSeconds": time.monotonic() - began,
              "exitStatus": code, "outcome": outcome, "candidateAfter": after, "error": detail,
              "reportedSkips": reported_skips, "skipSource": "unittest/Node summaries, null if not reported"}
    atomic_create(directory / "result.json", encoded(result), 0o600)
    if outcome == "PASS":
        # A visible result.json is not proof that its file and directory fsyncs succeeded.
        (directory / _RESULT_SAVED).mkdir(mode=0o700)
    return {"attempt": attempt, "directory": str(directory), "outcome": outcome,
            "exitStatus": code, "durationSeconds": result["durationSeconds"], "reportedSkips": reported_skips}


def load(repo, attempt):
    directory = attempt_path(repo, attempt)
    try:
        start = json.loads((directory / "start.json").read_text())
        path = directory / "result.json"
        result = json.loads(path.read_text()) if path.exists() else {**start, "outcome": "UNKNOWN"}
    except (OSError, ValueError) as error:
        raise ValueError("Unknown or unreadable attempt receipt; no global fallback") from error
    if result["outcome"] == "PASS" and not (directory / _RESULT_SAVED).is_dir():
        raise ValueError(f"PASS receipt was not saved successfully; inspect {directory} or rerun the check")
    return directory, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="action", required=True)
    execute = commands.add_parser("run")
    execute.add_argument("--label", required=True)
    execute.add_argument("--attempt")
    execute.add_argument("--dependency", action="append", default=[], help="Explicit environment file/tree to hash (never copy); omit secret/runtime directories")
    execute.add_argument("--timeout", type=float, default=600)
    execute.add_argument("command", nargs=argparse.REMAINDER)
    for name in ("status", "verify"):
        query = commands.add_parser(name)
        query.add_argument("attempt")
        query.add_argument("--label")
        query.add_argument("--full", action="store_true")
    args = parser.parse_args()
    repo = Path(os.fsdecode(git(args.repo, "rev-parse", "--show-toplevel")).strip()).resolve()
    if args.action == "run":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        summary = run(repo, command, args.label, args.timeout, args.attempt, args.dependency)
        print(json.dumps(summary))
        return 0 if summary["outcome"] == "PASS" else 1
    directory, result = load(repo, args.attempt)
    current = (result["outcome"] == "PASS" and result.get("candidate") == result.get("candidateAfter")
               == candidate(repo) and result["environment"] == environment(result["command"], result["environment"]["dependencies"])
               and result["repository"] == str(repo))
    if args.label and result["label"] != args.label:
        current = False
    print(json.dumps(result if args.full else {"attempt": args.attempt, "outcome": result["outcome"],
                                              "current": current, "directory": str(directory)}))
    return 0 if args.action == "status" or current else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
