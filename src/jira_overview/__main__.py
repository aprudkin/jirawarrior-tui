"""CLI configuration is private TOML; secrets are read only from the environment."""
import argparse
import asyncio
import os
from pathlib import Path
import sys
import tomllib

from .app import Overview
from .core import Jira, OverviewError
from .settings import DEFAULT_REFRESH_SECONDS, validate_refresh_seconds


def _xdg_home(variable: str, fallback: str) -> Path:
    path = Path(os.environ.get(variable, ""))
    if path.is_absolute():
        return path
    try:
        return Path.home() / fallback
    except RuntimeError:
        raise OverviewError(f"Не удалось определить домашний каталог. Задайте абсолютный путь в {variable}.") from None


def configuration(path: Path):
    try:
        data = tomllib.loads(path.read_text())
        url, variable = data["url"], data["token_env"]
        interval = validate_refresh_seconds(data.get("refresh_seconds", DEFAULT_REFRESH_SECONDS))
        if not isinstance(url, str) or not isinstance(variable, str) or not variable:
            raise ValueError()
        token = os.environ.get(variable)
        if not token or any(c.isspace() for c in token):
            raise OverviewError("Переменная окружения с токеном отсутствует или некорректна.")
        if "state_dir" in data:
            try:
                state_dir = Path(data["state_dir"]).expanduser()
            except RuntimeError:
                raise OverviewError("Не удалось раскрыть домашний каталог в state_dir.") from None
            if not state_dir.is_absolute():
                raise OverviewError("Укажите абсолютный путь в state_dir.")
        else:
            state_dir = _xdg_home("XDG_STATE_HOME", ".local/state") / "jira-overview"
        return Jira(url, token), state_dir, interval
    except (OSError, ValueError, KeyError, TypeError):
        raise OverviewError("Не удалось прочитать конфигурацию Jira TUI. Проверьте TOML: url, token_env, refresh_seconds.") from None


def run_overview(app):
    try:
        app.run()
    finally:
        # Textual may fail before mount/unmount; the session also owns an unstarted client.
        asyncio.run(app.session.aclose())


async def check(jira):
    try:
        snapshot = await jira.snapshot()
        own = [issue for issue in snapshot.issues if issue.tracked]
        print(f"GET-проверка успешна: задач {len(own)}, "
              f"в активных спринтах {sum(bool(i.sprints) for i in own)}. "
              "Комментарии загружены полностью. Состояние не изменялось.")
    finally:
        await jira.close()


def main():
    parser = argparse.ArgumentParser(description="Jira TUI; локальные отметки просмотра и добавление в спринт")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--check", action="store_true", help="Проверить GET-загрузку без UI и записи baseline")
    args = parser.parse_args()
    try:
        config = args.config or _xdg_home("XDG_CONFIG_HOME", ".config") / "jira-overview/config.toml"
        jira, state_dir, interval = configuration(config)
        if args.check:
            asyncio.run(check(jira))
        else:
            run_overview(Overview(jira, state_dir, interval))
    except OverviewError as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
