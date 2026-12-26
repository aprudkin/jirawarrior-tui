"""Shared preferences and refresh interval, independent of Jira profiles and private TOML."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path

from .core import OverviewError, decode_json, read_json_bytes, write_json

DEFAULT_REFRESH_SECONDS = 3600


class PreferenceFile:
    """Compare against the exact contents used to populate the open panel."""

    def __init__(self, path: Path):
        self.path = path
        self._loaded: bytes | None = None
        self._readable = False

    def _contents(self) -> bytes | None:
        try:
            return read_json_bytes(self.path)
        except FileNotFoundError:
            return None

    def read(self) -> dict | None:
        self._readable = False
        self._loaded = self._contents()
        # Explicit confirmation can repair malformed JSON, but not an unreadable file.
        self._readable = True
        if self._loaded is None:
            return None
        data = decode_json(self._loaded)
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1):
            raise ValueError()
        return data

    def write(self, data: dict) -> None:
        if not self._readable:
            raise OverviewError("Не удалось прочитать настройку. Откройте панель заново.")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OverviewError("Настройка занята другим экземпляром. Повторите попытку.") from None
            if self._contents() != self._loaded:
                raise OverviewError("Настройка изменилась; выбор не сохранён. Откройте панель заново.")
            write_json(self.path, data, f".{self.path.stem}-")
        finally:
            os.close(fd)


def validate_refresh_seconds(value: object) -> int | float:
    if not (type(value) is int or type(value) is float) or not 5 <= value <= 86400:
        raise ValueError("Интервал должен быть числом от 5 до 86400 секунд.")
    return value


def read_refresh_seconds(preference: PreferenceFile) -> int | float | None:
    try:
        data = preference.read()
        if data is None:
            return None
        return validate_refresh_seconds(data.get("refresh_seconds"))
    except (OSError, ValueError):
        raise OverviewError("Не удалось загрузить интервал; используется значение из конфигурации.") from None


def write_refresh_seconds(preference: PreferenceFile, value: int | float) -> None:
    value = validate_refresh_seconds(value)
    try:
        preference.write({"version": 1, "refresh_seconds": value})
    except OSError:
        raise OverviewError("Не удалось сохранить интервал. Прежняя настройка сохранена; повторите или отмените ввод.") from None
