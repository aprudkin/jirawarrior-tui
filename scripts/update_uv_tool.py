#!/usr/bin/env python3
"""Preflight and recover this project's uv tool from exact Git commit IDs."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = "https://github.com/aprudkin/jirawarrior-tui.git"
PACKAGE = "jirawarrior-tui"
COMMANDS = ("jirawarrior", "jw")
SHA = re.compile(r"^[0-9a-f]{40}$")
SMOKE_TIMEOUT = 15


class UpdateError(RuntimeError):
    pass


def run(args, *, env=None, cwd=None, check=True, timeout=None):
    try:
        result = subprocess.run(
            args, check=False, cwd=cwd, env=env, text=True, capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise UpdateError(
            f"smoke timed out after {error.timeout:g}s: {args[0]} {args[1]}"
        ) from error
    except OSError as error:
        raise UpdateError(f"could not launch {args[0]}: {error.strerror}") from error
    if check and result.returncode:
        raise UpdateError(f"command failed ({result.returncode}): {args[0]} {args[1]}")
    return result


def origin(env_dir):
    distributions = env_dir.glob("lib/python*/site-packages/jirawarrior_tui-*.dist-info")
    distribution = next(distributions, None)
    if distribution is None or next(distributions, None) is not None:
        return None  # Do not choose arbitrarily between Python trees or installs.
    try:
        data = json.loads((distribution / "direct_url.json").read_text())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("url") == REPOSITORY:
        vcs = data.get("vcs_info")
        if isinstance(vcs, dict) and vcs.get("vcs") == "git":
            commit = vcs.get("commit_id")
            if isinstance(commit, str) and SHA.fullmatch(commit):
                return commit
    return None


def _observe_installation(tool_dir, bin_dir):
    env_dir = tool_dir / PACKAGE
    commit = origin(env_dir)
    missing = []
    for name in COMMANDS:
        command = bin_dir / name
        try:
            entry = command.lstat()  # A dangling symlink is still an occupied path.
        except FileNotFoundError:
            missing.append(name)
            continue
        if commit is None or not stat.S_ISLNK(entry.st_mode):
            return "unknown", ()
        try:
            launcher = env_dir.resolve(strict=True) / "bin" / name
            if command.resolve(strict=True) != launcher or not launcher.is_file():
                return "unknown", ()
        except (FileNotFoundError, RuntimeError):
            return "unknown", ()
    if commit is not None:
        # Keep missing links distinct so recovery cannot overwrite a changed install.
        return commit, tuple(missing)
    try:
        env_dir.lstat()
    except FileNotFoundError:
        return "absent", tuple(missing)
    return "unknown", ()


def check_commands(bin_dir):
    with tempfile.TemporaryDirectory(prefix="jirawarrior-cli-check-") as temporary:
        config = Path(temporary) / "config.toml"
        config.write_text(
            'url = "https://jira.example.invalid/jira"\n'
            'token_env = "JW_UPDATE_SYNTHETIC_MISSING_TOKEN"\n'
        )
        env = os.environ.copy()
        env.pop("JW_UPDATE_SYNTHETIC_MISSING_TOKEN", None)
        for command in COMMANDS:
            executable = bin_dir / command
            result = run(
                [str(executable), "--help"], cwd=temporary, check=False,
                timeout=SMOKE_TIMEOUT,
            )
            if result.returncode or f"usage: {command} " not in result.stdout:
                raise UpdateError(f"installed command failed --help: {command}")
            regression = run(
                [str(executable), "--check", "--config", str(config)],
                cwd=temporary,
                env=env,
                check=False,
                timeout=SMOKE_TIMEOUT,
            )
            if (
                regression.returncode != 1
                or "Переменная окружения с токеном" not in regression.stderr
            ):
                raise UpdateError(
                    f"installed missing-token --check smoke failed: {command}"
                )


def check_snapshot(tool_dir, phase):
    with tempfile.TemporaryDirectory(prefix="jirawarrior-candidate-check-") as temporary:
        result = run(
            [str(tool_dir / PACKAGE / "bin/python"), "-I", "-B",
             str(Path(__file__).with_name("check_tool_snapshot.py"))],
            cwd=temporary, check=False, timeout=SMOKE_TIMEOUT,
        )
        if result.returncode:
            raise UpdateError(f"{phase} synthetic snapshot --check failed")


def _verify_smokes(tool_dir, bin_dir, installation, phase, *, snapshot=False):
    _, missing = installation
    if missing:
        raise UpdateError(f"{phase} missing installed command: {missing[0]}")
    check_commands(bin_dir)
    if _observe_installation(tool_dir, bin_dir) != installation:
        raise UpdateError(f"{phase} installation changed during smoke verification; inspect before retry")
    if snapshot:
        check_snapshot(tool_dir, phase)
        if _observe_installation(tool_dir, bin_dir) != installation:
            raise UpdateError(f"{phase} installation changed during smoke verification; inspect before retry")


def restore_previous(uv, tool_dir, bin_dir, previous_sha, observed, context):
    if _observe_installation(tool_dir, bin_dir) != observed:
        raise UpdateError(f"{context}: installation changed; refusing recovery; inspect before retry")
    recovery = run(
        [uv, "tool", "install", "--force", "--no-cache", "--python", "3.12",
         f"git+{REPOSITORY}@{previous_sha}"],
        check=False,
    )
    installation = _observe_installation(tool_dir, bin_dir)
    recovered, _ = installation
    if recovery.returncode or recovered != previous_sha:
        raise UpdateError(
            f"{context}: recovery did not confirm PREVIOUS_SHA (observed {recovered}); inspect before retry"
        )
    try:
        _verify_smokes(tool_dir, bin_dir, installation, "recovered", snapshot=True)
    except (OSError, UpdateError) as error:
        raise UpdateError(
            f"{context}: recovery could not verify PREVIOUS_SHA: {error}; inspect before retry"
        ) from error


def main(argv):
    if len(argv) != 2 or not all(SHA.fullmatch(value) for value in argv):
        print(
            "usage: update_uv_tool.py TARGET_SHA PREVIOUS_SHA (both full 40-character Git SHAs)",
            file=sys.stderr,
        )
        return 2
    target_sha, previous_sha = argv
    uv = shutil.which("uv")
    if not uv:
        print("uv is not on PATH", file=sys.stderr)
        return 2
    source = f"git+{REPOSITORY}@"
    try:
        tool_dir = Path(run([uv, "tool", "dir"]).stdout.strip())
        bin_dir = Path(run([uv, "tool", "dir", "--bin"]).stdout.strip())
        initial = _observe_installation(tool_dir, bin_dir)
        known_origin, _ = initial
        if known_origin == "absent":
            raise UpdateError(
                "installed tool and both commands are absent; cannot confirm PREVIOUS_SHA; "
                "reinstall the last independently verified SHA before retrying"
            )
        if known_origin != previous_sha:
            raise UpdateError(
                f"installed provenance is {known_origin}, not supplied PREVIOUS_SHA; no update attempted"
            )
        _verify_smokes(tool_dir, bin_dir, initial, "previous")
        with tempfile.TemporaryDirectory(prefix="jirawarrior-tool-stage-") as temporary:
            staging = Path(temporary)
            staged_tools = staging / "tools"
            staged_bin = staging / "bin"
            staged_env = os.environ.copy()
            staged_env.update(
                {
                    "UV_TOOL_DIR": str(staged_tools),
                    "UV_TOOL_BIN_DIR": str(staged_bin),
                    "UV_CACHE_DIR": str(staging / "cache"),
                }
            )
            staged_spec = source + target_sha
            run(
                [uv, "tool", "install", "--python", "3.12", staged_spec], env=staged_env
            )
            staged = _observe_installation(staged_tools, staged_bin)
            if staged[0] != target_sha:
                raise UpdateError("staged tool provenance did not match TARGET_SHA")
            _verify_smokes(staged_tools, staged_bin, staged, "staged", snapshot=True)
            print("Staged synthetic snapshot --check passed (mock HTTP; no live Jira or state writes).")
        if _observe_installation(tool_dir, bin_dir) != initial:
            raise UpdateError("installed provenance changed during staging; no promotion attempted")

        result = run(
            [
                uv,
                "tool",
                "install",
                "--force",
                "--refresh-package",
                "jirawarrior-tui",
                "--python",
                "3.12",
                source + target_sha,
            ],
            check=False,
        )
        installation = _observe_installation(tool_dir, bin_dir)
        observed, _ = installation
        if result.returncode == 0 and observed == target_sha:
            try:
                _verify_smokes(tool_dir, bin_dir, installation, "installed", snapshot=True)
            except (OSError, UpdateError) as validation_error:
                context = f"candidate verification failed: {validation_error}"
                restore_previous(uv, tool_dir, bin_dir, previous_sha, installation, context)
                raise UpdateError(
                    f"{context}; restored and verified PREVIOUS_SHA"
                ) from validation_error
            print(
                f"Installed and verified {target_sha}; both commands pass --help and missing-token --check smoke; "
                "staged and installed synthetic snapshot --check passed (not live Jira acceptance)."
            )
            return 0

        # A failed or incomplete promotion may have changed the environment.
        print(
            f"Promotion exited {result.returncode}; observed installed provenance: {observed}.",
            file=sys.stderr,
        )
        if observed not in (previous_sha, target_sha, "absent"):
            raise UpdateError(
                "partial outcome has unknown provenance; refusing to overwrite it; inspect before retry"
            )
        if observed == previous_sha:
            try:
                _verify_smokes(tool_dir, bin_dir, installation, "previous")
            except (OSError, UpdateError) as command_error:
                restore_previous(uv, tool_dir, bin_dir, previous_sha, installation,
                                 f"previous SHA was unusable: {command_error}")
                raise UpdateError(
                    "promotion failed; previous command was unusable, restored and verified PREVIOUS_SHA"
                ) from command_error
            raise UpdateError(
                "promotion failed; confirmed the previous exact-SHA installation remains usable"
            )

        restore_previous(uv, tool_dir, bin_dir, previous_sha, installation, "promotion failed")
        raise UpdateError(
            "promotion failed; recovered and verified the previous exact-SHA installation"
        )
    except (OSError, UpdateError) as error:
        print(f"update not confirmed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
