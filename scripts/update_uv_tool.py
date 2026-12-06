#!/usr/bin/env python3
"""Preflight and recover this project's uv tool from exact Git commit IDs."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = "https://github.com/aprudkin/jirawarrior-tui.git"
PACKAGE = "jirawarrior-tui"
COMMANDS = ("jirawarrior", "jw")
SHA = re.compile(r"^[0-9a-f]{40}$")


class UpdateError(RuntimeError):
    pass


def run(args, *, env=None, cwd=None, check=True):
    try:
        result = subprocess.run(
            args, check=False, cwd=cwd, env=env, text=True, capture_output=True
        )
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


def installed_origin(tool_dir, bin_dir):
    env_dir = tool_dir / PACKAGE
    commit = origin(env_dir)
    for name in COMMANDS:
        command = bin_dir / name
        try:
            command.lstat()  # A dangling symlink is still an occupied path.
        except FileNotFoundError:
            continue
        if commit is None:
            return "unknown"
        try:
            launcher = env_dir.resolve(strict=True) / "bin" / name
            if command.resolve(strict=True) != launcher or not launcher.is_file():
                return "unknown"
        except (FileNotFoundError, RuntimeError):
            return "unknown"
    if commit is not None:
        return commit
    try:
        env_dir.lstat()
    except FileNotFoundError:
        return "absent"
    return "unknown"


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
            if not executable.is_file():
                raise UpdateError(f"missing installed command: {command}")
            result = run([str(executable), "--help"], cwd=temporary, check=False)
            if result.returncode or f"usage: {command} " not in result.stdout:
                raise UpdateError(f"installed command failed --help: {command}")
            regression = run(
                [str(executable), "--check", "--config", str(config)],
                cwd=temporary,
                env=env,
                check=False,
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
            cwd=temporary, check=False,
        )
        if result.returncode:
            raise UpdateError(f"{phase} synthetic snapshot --check failed")


def restore_previous(uv, tool_dir, bin_dir, previous_sha, observed, context):
    if installed_origin(tool_dir, bin_dir) != observed:
        raise UpdateError(f"{context}: installation changed; refusing recovery; inspect before retry")
    recovery = run(
        [uv, "tool", "install", "--force", "--no-cache", "--python", "3.12",
         f"git+{REPOSITORY}@{previous_sha}"],
        check=False,
    )
    recovered = installed_origin(tool_dir, bin_dir)
    if recovery.returncode or recovered != previous_sha:
        raise UpdateError(
            f"{context}: recovery did not confirm PREVIOUS_SHA (observed {recovered}); inspect before retry"
        )
    try:
        check_commands(bin_dir)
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
        known_origin = installed_origin(tool_dir, bin_dir)
        if known_origin == "absent":
            raise UpdateError(
                "installed tool and both commands are absent; cannot confirm PREVIOUS_SHA; "
                "reinstall the last independently verified SHA before retrying"
            )
        if known_origin != previous_sha:
            raise UpdateError(
                f"installed provenance is {known_origin}, not supplied PREVIOUS_SHA; no update attempted"
            )
        check_commands(bin_dir)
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
            if installed_origin(staged_tools, staged_bin) != target_sha:
                raise UpdateError("staged tool provenance did not match TARGET_SHA")
            check_commands(staged_bin)
            check_snapshot(staged_tools, "staged")
            print("Staged synthetic snapshot --check passed (mock HTTP; no live Jira or state writes).")
        if installed_origin(tool_dir, bin_dir) != previous_sha:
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
        observed = installed_origin(tool_dir, bin_dir)
        if result.returncode == 0 and observed == target_sha:
            try:
                check_commands(bin_dir)
                check_snapshot(tool_dir, "installed")
            except (OSError, UpdateError) as validation_error:
                context = f"candidate verification failed: {validation_error}"
                restore_previous(uv, tool_dir, bin_dir, previous_sha, observed, context)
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
                check_commands(bin_dir)
            except UpdateError as command_error:
                restore_previous(uv, tool_dir, bin_dir, previous_sha, observed,
                                 "previous SHA was unusable")
                raise UpdateError(
                    "promotion failed; previous command was unusable, restored and verified PREVIOUS_SHA"
                ) from command_error
            raise UpdateError(
                "promotion failed; confirmed the previous exact-SHA installation remains usable"
            )

        restore_previous(uv, tool_dir, bin_dir, previous_sha, observed, "promotion failed")
        raise UpdateError(
            "promotion failed; recovered and verified the previous exact-SHA installation"
        )
    except (OSError, UpdateError) as error:
        print(f"update not confirmed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
