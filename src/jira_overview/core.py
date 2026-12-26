"""Jira reads, one verified sprint-add operation, and profile-local unread state."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx


class OverviewError(Exception):
    """Safe to display: never contains an HTTP body, URL, token or raw exception."""


class AccountChanged(OverviewError):
    def __init__(self):
        super().__init__("Учётная запись изменилась; перезапустите приложение для нового профиля.")


class ProfileBusy(OverviewError):
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        super().__init__("Другой экземпляр уже использует этот профиль.")


class RateLimited(OverviewError):
    def __init__(self, seconds: float):
        self.seconds = seconds
        super().__init__(f"Ограничение частоты (429). Повтор не раньше чем через {seconds:.0f} с.")


def plain(value: str) -> str:
    # Remove terminal controls, bidi/format controls and surrogates; Rich markup
    # is disabled separately at the rendering boundary.
    return "".join(c if not unicodedata.category(c).startswith("C") else " " for c in value)


_IDENTITY_FIELDS = ("accountId", "key", "name")


def identity(user: object) -> str:
    if isinstance(user, dict):
        for field in _IDENTITY_FIELDS:
            if isinstance(user.get(field), str) and user[field]:
                return field + ":" + user[field]
    raise OverviewError("Неполная идентичность пользователя Jira.")


def _own_comment(me: dict, author: dict) -> bool:
    # The author may expose fewer identifiers than /myself. A stronger shared
    # identifier wins even when display/login names have been reused.
    for field in _IDENTITY_FIELDS:
        if (isinstance(me.get(field), str) and me[field]
                and isinstance(author.get(field), str) and author[field]):
            return me[field] == author[field]
    raise OverviewError("Не удалось сопоставить автора комментария с пользователем Jira.")


async def _load_bounded(keys: Collection[str], load: Callable[[str], Awaitable[None]]) -> None:
    pending = iter(keys)

    async def worker():
        for key in pending:
            await load(key)

    tasks = [asyncio.create_task(worker()) for _ in range(min(4, len(keys)))]
    try:
        await asyncio.gather(*tasks)
    finally:
        # No reads may outlive a failed or cancelled operation.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def required_text(obj: dict, key: str) -> str:
    value = obj[key]
    if not isinstance(value, str) or not value:
        raise ValueError(key)
    return value


def _updated_at(value: object) -> datetime | None:
    """Optional Jira instant, normalized to UTC; never guess a missing timezone."""
    if not isinstance(value, str):
        return None
    try:
        updated = datetime.fromisoformat(value)
        if updated.tzinfo is None:
            return None
        return updated.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class Issue:
    id: str
    key: str
    summary: str
    status: str
    sprints: tuple[str, ...]
    comments: frozenset[str]
    foreign_comments: frozenset[str]
    is_epic: bool = False
    epic_key: str | None = None
    # Captured with the displayed issue: context must never acknowledge a later
    # observed version of the same issue after a concurrent refresh.
    tracked: bool = True
    updated: datetime | None = None
    is_subtask: bool = False
    parent_key: str | None = None


@dataclass(frozen=True)
class Sprint:
    id: str
    name: str


@dataclass(frozen=True)
class Snapshot:
    user_id: str
    display_name: str
    issues: tuple[Issue, ...]
    active_sprints: tuple[Sprint, ...] = ()


# GreenHopper puts the ID first. Later fields include unescaped free text,
# so a second ID-like assignment cannot be disambiguated safely.
_LEGACY_SPRINT = re.compile(
    r"(?:com\.atlassian\.(?:greenhopper\.service\.sprint\.)?)?Sprint(?:@[0-9a-fA-F]+)?"
    r"\[id=([0-9]+),(?:rapidViewId=[0-9]+,)?state=[A-Za-z]+(?:,[A-Za-z]+=.*)?\]",
    re.DOTALL,
)
_EXTRA_SPRINT_ID = re.compile(r"\bid\s*=", re.IGNORECASE)


def _sprint_ids(values: object) -> list[str]:
    """Server/DC memberships use objects or legacy GreenHopper strings."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError()
    ids = []
    for sprint in values:
        if isinstance(sprint, dict):
            sid = sprint["id"]
            if type(sid) is int:
                sid = str(sid)
        elif isinstance(sprint, str):
            match = _LEGACY_SPRINT.fullmatch(sprint)
            if match is None or _EXTRA_SPRINT_ID.search(sprint, match.end(1)):
                raise ValueError()
            sid = match[1]
        else:
            raise ValueError()
        if not isinstance(sid, str) or not re.fullmatch(r"[0-9]+", sid):
            raise ValueError()
        ids.append(sid)
    return ids


class Jira:
    def __init__(self, url: str, token: str, *, allow_local_http: bool = False):
        try:
            parts = urlsplit(url)
            # urlsplit defers port validation until this property is accessed.
            _ = parts.port
            httpx.URL(url)
        except (ValueError, httpx.InvalidURL):
            raise OverviewError("Некорректный URL Jira; проверьте адрес конфигурации.") from None
        if (parts.scheme != "https" and not (
            allow_local_http and parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
        )) or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise OverviewError("Нужен HTTPS URL Jira без пароля, query и fragment.")
        self.url = url.rstrip("/")
        # Never follow redirects, even same-origin. No auth can escape the origin.
        self.client = httpx.AsyncClient(
            headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
            timeout=httpx.Timeout(15.0), follow_redirects=False,
        )
        self.retry_at = 0.0
        self._unverified_sprint_issue: tuple[str, str] | None = None

    async def close(self):
        await self.client.aclose()

    def _rate_limit(self, response: httpx.Response) -> None:
        retry = response.headers.get("Retry-After", "60")
        try:
            delay = float(retry)
        except ValueError:
            try:
                delay = parsedate_to_datetime(retry).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                delay = 60
        delay = max(1, delay) if math.isfinite(delay) else 60
        self.retry_at = max(self.retry_at, time.monotonic() + delay)
        raise RateLimited(delay)

    async def get(self, path: str, params: dict | None = None):
        if time.monotonic() < self.retry_at:
            raise RateLimited(self.retry_at - time.monotonic())
        try:
            response = await self.client.get(self.url + path, params=params)
        except httpx.InvalidURL:
            raise OverviewError("Некорректный URL Jira; проверьте адрес конфигурации.") from None
        except httpx.HTTPError:
            raise OverviewError("Сетевая ошибка или ошибка TLS; повторите обновление.") from None
        code = response.status_code
        if code == 401:
            raise OverviewError("Авторизация истекла или токен неверен (401).")
        if code == 403:
            raise OverviewError("Недостаточно прав Jira (403).")
        if code == 429:
            self._rate_limit(response)
        if 300 <= code < 400:
            raise OverviewError("Перенаправление Jira отклонено; проверьте адрес конфигурации.")
        if code != 200:
            raise OverviewError(f"Ошибка Jira HTTP {code}; последний обзор сохранён.")
        try:
            return response.json(object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            raise OverviewError("Jira вернула некорректный JSON; обновление отклонено.") from None

    async def pages(self, path: str, field: str, params: dict | None = None) -> AsyncIterator[dict]:
        seen: set[str] = set()
        total = None
        while True:
            page = await self.get(path, {**(params or {}), "startAt": len(seen), "maxResults": 100})
            try:
                items = page[field]
                count = page["total"]
                if (type(count) is not int or count < 0 or type(page["startAt"]) is not int
                        or page["startAt"] != len(seen) or not isinstance(items, list)
                        or (total is not None and total != count)):
                    raise ValueError()
                total = count
                for item in items:
                    item_id = required_text(item, "id")
                    if item_id in seen:
                        raise ValueError()
                    seen.add(item_id)
                if len(seen) > total or (not items and len(seen) < total):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise OverviewError("Неполная или изменившаяся пагинация Jira; повторите обновление.") from None
            for item in items:
                yield item
            if len(seen) == total:
                return
            del page, items

    async def snapshot(self, *, on_identity: Callable[[str], None] | None = None) -> Snapshot:
        """Load a full snapshot; a session can claim its profile as soon as /myself returns."""
        # A finite full-cycle timeout in addition to per-request deadlines.
        try:
            async with asyncio.timeout(120):
                return await self._snapshot(on_identity)
        except TimeoutError:
            raise OverviewError("Истекло время полной загрузки; последний обзор сохранён.") from None
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OverviewError("Неполный или несовместимый ответ Jira; обновление отклонено.") from None

    @staticmethod
    def _software_field(fields, kind: str, label: str) -> str:
        if not isinstance(fields, list):
            raise ValueError()
        matches = [required_text(f, "id") for f in fields
                   if f.get("schema", {}).get("custom") == "com.pyxis.greenhopper.jira:" + kind]
        if len(matches) != 1:
            raise OverviewError(f"Не удалось однозначно определить поле {label} по метаданным Jira.")
        return matches[0]

    async def _software_fields(self) -> tuple[str, str, str]:
        fields = await self.get("/rest/api/2/field")
        return (self._software_field(fields, "gh-sprint", "Sprint"),
                self._software_field(fields, "gh-epic-label", "Epic Name"),
                self._software_field(fields, "gh-epic-link", "Epic Link"))

    async def _snapshot(self, on_identity: Callable[[str], None] | None) -> Snapshot:
        me = await self.get("/rest/api/2/myself")
        user_id = identity(me)
        if on_identity is not None:
            on_identity(user_id)
        sprint_field, epic_name_field, epic_link_field = await self._software_fields()
        context_fields = "summary,status,parent,updated," + epic_name_field + "," + epic_link_field
        by_key: dict[str, dict] = {}
        ids: set[str] = set()

        def checked_key(value):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", value):
                raise ValueError()
            return value

        def cache(item):
            key = checked_key(required_text(item, "key"))
            iid = required_text(item, "id")
            if (not iid.isdigit() or key in by_key or iid in ids
                    or not isinstance(item["fields"], dict)):
                raise ValueError()
            by_key[key] = item
            ids.add(iid)

        async for item in self.pages("/rest/api/2/search", "issues", {
            "jql": 'assignee = currentUser() AND resolution = Unresolved ORDER BY key ASC',
            "fields": context_fields + "," + sprint_field,
        }):
            cache(item)
        # Filter only after full pagination; excluded tasks must not load related
        # data or comments, or enter local observation. Keep them cached in case
        # a remaining task needs one as its contextual parent/epic.
        raw = [item for item in by_key.values()
               if required_text(item["fields"]["status"], "name").casefold() != "verifying"]

        def is_epic(item):
            # Epic Name is the mandatory, Epic-only locked Jira Software field.
            # Its schema is stable even when type/field names are translated.
            name = item["fields"].get(epic_name_field)
            if name is not None and (not isinstance(name, str) or not name):
                raise ValueError()
            return name is not None

        async def load_related(key: str):
            item = await self.get("/rest/api/2/issue/" + quote(key, safe=""),
                                  {"fields": context_fields})
            if item["key"] != key:
                raise ValueError()
            cache(item)

        parents = {}
        for item in raw:
            parent = item["fields"].get("parent")
            if parent is not None:
                parents[item["key"]] = checked_key(required_text(parent, "key"))
        parent_keys = set(parents.values())
        await _load_bounded(parent_keys - by_key.keys(), load_related)

        def epic_link(item):
            link = item["fields"].get(epic_link_field)
            return checked_key(link) if link is not None else None

        # A subtask belongs to its parent's epic, not a second family. Validate
        # this before accepting the snapshot or touching local history.
        own_keys = {item["key"] for item in raw}
        memberships = {}
        for key in own_keys | parent_keys:
            item = by_key[key]
            if key in parent_keys and item["fields"].get("parent") is not None:
                raise ValueError()
            if key not in parents:
                memberships[key] = None if is_epic(item) else epic_link(item)
        for key, parent in parents.items():
            inherited = parent if is_epic(by_key[parent]) else memberships[parent]
            link = epic_link(by_key[key])
            if is_epic(by_key[key]) or (link is not None and link != inherited):
                raise ValueError()
            memberships[key] = inherited

        epic_keys = {key for key in memberships.values() if key is not None}
        await _load_bounded(epic_keys - by_key.keys(), load_related)
        if any(not is_epic(by_key[key]) for key in epic_keys):
            raise ValueError()

        sprint_ids = {item["id"]: _sprint_ids(item["fields"][sprint_field]) for item in raw}
        sprint_cache: dict[str, tuple[str, str]] = {}

        async def load_sprint(sid: str):
            sprint_cache[sid] = await self._sprint_state(sid)

        await _load_bounded({sid for values in sprint_ids.values() for sid in values}, load_sprint)
        comments_by_id = await self._load_comments(sprint_ids.keys(), me)
        active_sprints: dict[str, Sprint] = {}
        issues = []
        for item in raw:
            data = item["fields"]
            sprints = []
            issue_id, key = item["id"], item["key"]
            for sid in sprint_ids[issue_id]:
                state, sprint_name = sprint_cache[sid]
                if state == "active":
                    active_sprints[sid] = Sprint(sid, sprint_name)
                    sprints.append(sprint_name + " (#" + sid + ")")
            all_ids, foreign_ids = comments_by_id[issue_id]
            issues.append(Issue(issue_id, key, plain(required_text(data, "summary")),
                                plain(required_text(data["status"], "name")),
                                tuple(sorted(set(sprints))), all_ids, foreign_ids,
                                is_epic(item), memberships[key], updated=_updated_at(data.get("updated")),
                                is_subtask=key in parents, parent_key=parents.get(key)))
        context_keys = parent_keys | epic_keys
        for key in sorted(context_keys - own_keys):
            item = by_key[key]
            data = item["fields"]
            issues.append(Issue(item["id"], key, plain(required_text(data, "summary")),
                                plain(required_text(data["status"], "name")), (),
                                frozenset(), frozenset(), is_epic=is_epic(item),
                                epic_key=memberships.get(key), tracked=False,
                                updated=_updated_at(data.get("updated")),
                                is_subtask=bool(data.get("parent"))))
        return Snapshot(user_id, plain(required_text(me, "displayName")),
                        tuple(sorted(issues, key=lambda i: i.key)),
                        tuple(active_sprints[sid] for sid in sorted(active_sprints)))

    async def _load_comments(self, issue_ids: Collection[str], me: dict
                             ) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
        result = {}

        async def load(issue_id: str):
            all_ids, foreign_ids = set(), set()
            path = "/rest/api/2/issue/" + quote(issue_id, safe="") + "/comment"
            async for comment in self.pages(path, "comments"):
                cid = comment["id"]  # Already validated and deduplicated by pages().
                required_text(comment, "created")
                all_ids.add(cid)
                if not _own_comment(me, comment["author"]):
                    foreign_ids.add(cid)
            result[issue_id] = frozenset(all_ids), frozenset(foreign_ids)

        await _load_bounded(issue_ids, load)
        return result

    async def _sprint_issue_state(self, issue: Issue, expected_user: str) -> dict[str, str]:
        # The standard custom field includes ALL active/future memberships,
        # unlike Agile's single `sprint` object. Never infer backlog from absence.
        try:
            sprint_field, epic_field, _ = await self._software_fields()
            data = await self.get("/rest/api/2/issue/" + quote(issue.id, safe=""),
                                  {"fields": f"{sprint_field},{epic_field},issuetype,parent,"
                                             "assignee,resolution,status"})
            if data["id"] != issue.id or data["key"] != issue.key:
                raise ValueError()
            fields = data["fields"]
            if fields["issuetype"]["subtask"] is not False or fields[epic_field] is not None:
                raise OverviewError("Эпики и подзадачи нельзя добавлять в спринт.")
            if fields.get("parent") is not None:
                raise OverviewError("Эпики и подзадачи нельзя добавлять в спринт.")
            memberships: dict[str, str] = {}

            async def load_sprint(sid: str):
                memberships[sid], _ = await self._sprint_state(sid)

            await _load_bounded(set(_sprint_ids(fields[sprint_field])), load_sprint)
            # Check the actor after all potentially slow metadata reads, just
            # before POST. An account change must also block future attempts.
            if identity(await self.get("/rest/api/2/myself")) != expected_user:
                raise AccountChanged()
            if (identity(fields["assignee"]) != expected_user or fields["resolution"] is not None
                    or required_text(fields["status"], "name").casefold() == "verifying"):
                raise OverviewError("Задача больше не входит в область обзора.")
            return memberships
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OverviewError("Jira вернула неполные сведения о выбранной задаче или спринтах.") from None

    async def _verify_membership(self, issue_id: str, sprint_id: str) -> bool:
        # A move, reassignment, or type change does not change the issue's ID.
        try:
            fields = await self.get("/rest/api/2/field")
            sprint_field = self._software_field(fields, "gh-sprint", "Sprint")
            data = await self.get("/rest/api/2/issue/" + quote(issue_id, safe=""),
                                  {"fields": sprint_field})
            if data["id"] != issue_id:
                raise ValueError()
            return sprint_id in _sprint_ids(data["fields"][sprint_field])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OverviewError("Jira вернула неполные сведения о выбранной задаче или спринтах.") from None

    async def _sprint_state(self, sprint_id: str) -> tuple[str, str]:
        if not re.fullmatch(r"[0-9]+", sprint_id):
            raise OverviewError("Невозможно проверить целевой спринт Jira.")
        metadata = await self.get("/rest/agile/1.0/sprint/" + quote(sprint_id, safe=""))
        sid = metadata.get("id") if isinstance(metadata, dict) else None
        if type(sid) is int:
            sid = str(sid)
        if sid != sprint_id:
            raise OverviewError("Jira вернула неполные сведения о целевом спринте.")
        name = metadata.get("name")
        state = metadata.get("state")
        if not isinstance(name, str) or not name or state not in ("active", "future", "closed"):
            raise OverviewError("Jira вернула неполные сведения о целевом спринте.")
        return state, plain(name)

    async def add_to_sprint(self, shown: Issue, target: Sprint, expected_user: str) -> bool:
        """Verify eligibility and the acting account before the only POST, then read back membership."""
        try:
            async with asyncio.timeout(120):
                return await self._add_to_sprint(shown, target, expected_user)
        except TimeoutError:
            if self._unverified_sprint_issue is not None:
                raise OverviewError("Истекло время ожидания. Результат добавления неизвестен; "
                                    "новые записи заблокированы до сверки.") from None
            raise OverviewError("Истекло время проверки; запись не отправлена.") from None

    async def _add_to_sprint(self, shown: Issue, target: Sprint, expected_user: str) -> bool:
        if (not re.fullmatch(r"[0-9]+", shown.id)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+", shown.key)
                or not re.fullmatch(r"[0-9]+", target.id)
                or shown.is_epic or shown.is_subtask or not shown.tracked):
            raise OverviewError("Выбранную задачу или спринт нельзя добавить.")
        if self._unverified_sprint_issue is not None:
            previous = self._unverified_sprint_issue
            try:
                confirmed = await self._verify_membership(*previous)
            except OverviewError:
                confirmed = False
            if not confirmed:
                raise OverviewError("Исход предыдущего добавления неизвестен; новая запись не отправлена.")
            self._unverified_sprint_issue = None
            if previous == (shown.id, target.id):
                return False
        state, name = await self._sprint_state(target.id)
        if state != "active" or name != target.name:
            raise OverviewError("Целевой спринт больше не активен или изменился.")
        memberships = await self._sprint_issue_state(shown, expected_user)
        if target.id in memberships:
            if memberships[target.id] != "active":
                raise OverviewError("Целевой спринт больше не активен.")
            return False
        if any(state in ("active", "future") for state in memberships.values()):
            raise OverviewError("Задача уже находится в другом активном или будущем спринте.")
        try:
            if time.monotonic() < self.retry_at:
                raise RateLimited(self.retry_at - time.monotonic())
            # Keep uncertainty even if cancellation interrupts the request/readback.
            # ReviewSession serializes callers; never silently replay this POST.
            self._unverified_sprint_issue = (shown.id, target.id)
            response = await self.client.post(
                self.url + "/rest/agile/1.0/sprint/" + quote(target.id, safe="") + "/issue",
                json={"issues": [shown.id]},
            )
        except httpx.HTTPError:
            response = None
        # A redirect can follow a committed write. Ignore Location and verify by ID.
        if (response is not None and 400 <= response.status_code < 500
                and response.status_code != 408):
            self._unverified_sprint_issue = None
            code = response.status_code
            if code == 401:
                raise OverviewError("Авторизация истекла или токен неверен (401).")
            if code == 403:
                raise OverviewError("Недостаточно прав Jira (403).")
            if code == 429:
                self._rate_limit(response)
            raise OverviewError(f"Ошибка Jira HTTP {code}; результат операции не подтверждён.")
        try:
            added = await self._verify_membership(shown.id, target.id)
        except OverviewError:
            raise OverviewError("Результат добавления неизвестен; обновите задачу перед повтором.") from None
        # A negative read can precede application of an accepted or timed-out
        # request. Only positive membership ends the uncertainty in this session.
        if not added:
            raise OverviewError("Jira пока не подтвердила добавление; новые записи заблокированы до сверки.")
        self._unverified_sprint_issue = None
        return True

    def browser_url(self, issue: Issue) -> str:
        return self.url + "/browse/" + quote(issue.key, safe="")


def write_json(path: Path, data: dict, prefix: str) -> None:
    """Replace a private JSON file atomically; callers translate I/O errors."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=prefix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def read_json_bytes(path: Path) -> bytes:
    """Check the opened file without waiting for a writer if it is a FIFO."""
    with open(path, "rb", opener=lambda name, flags: os.open(
            name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Ожидался обычный файл.")
        return stream.read()


def decode_json(raw: bytes) -> Any:
    """Reject ambiguous or excessively nested local state before any rewrite."""
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except RecursionError:
        raise ValueError("Слишком глубокая вложенность JSON.") from None


def read_json(path: Path) -> Any:
    return decode_json(read_json_bytes(path))


class State:
    """Only IDs and unread flags persist. One lock per instance/account profile."""
    def __init__(self, directory: Path, instance: str, user: str):
        self.lock = None
        self.user = user
        self.data = {"version": 1, "baseline": False, "issues": {}}
        profile = hashlib.sha256((instance + "\0" + user).encode()).hexdigest()
        self.path = directory / (profile + ".json")
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(directory / (profile + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
            self.lock = os.fdopen(fd, "a+")
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProfileBusy(directory / (profile + ".lock")) from None
            try:
                data = read_json(self.path)
            except FileNotFoundError:
                return
            self.validate(data)
            self.data = data
        except OverviewError:
            self.close()
            raise
        except (ValueError, TypeError, KeyError):
            self.close()
            raise OverviewError("Состояние повреждено; файл сохранён. Восстановите резервную копию перед повтором.") from None
        except OSError:
            self.close()
            raise OverviewError("Не удалось открыть локальное состояние; проверьте доступ к каталогу.") from None

    @staticmethod
    def validate(data):
        if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
                or type(data.get("baseline")) is not bool or not isinstance(data.get("issues"), dict)):
            raise ValueError()
        if not data["baseline"] and data["issues"]:
            raise ValueError()
        for key, value in data["issues"].items():
            if (not isinstance(key, str) or not isinstance(value, dict)
                    or type(value.get("new")) is not bool
                    or not isinstance(value.get("seen"), list)
                    or not all(isinstance(c, str) for c in value["seen"])):
                raise ValueError()

    def close(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def save(self, data):
        try:
            write_json(self.path, data, ".state-")
        except OSError:
            raise OverviewError("Не удалось сохранить отметки на диск; изменения НЕ сохранены.") from None
        self.data = data

    def ingest(self, snapshot: Snapshot):
        baseline = self.data["baseline"]
        records = self.data["issues"]
        updated = records
        for issue in snapshot.issues:
            if issue.tracked and issue.id not in updated:
                if updated is records:
                    updated = records.copy()
                updated[issue.id] = {"new": baseline, "seen": sorted(issue.comments)}
        if not baseline or updated is not records:
            self.save({**self.data, "baseline": True, "issues": updated})

    def markers(self, issue: Issue) -> tuple[bool, int]:
        if not issue.tracked:
            return False, 0
        record = self.data["issues"][issue.id]
        return record["new"], len(issue.foreign_comments - set(record["seen"]))

    def acknowledge(self, shown: Issue) -> bool:
        if not shown.tracked:
            return False
        records = self.data["issues"]
        record = records[shown.id]
        seen = record["seen"]
        if shown.comments.issubset(seen):
            if not record["new"]:
                return False
        else:
            seen = sorted(shown.comments.union(seen))
        acknowledged = {**record, "new": False, "seen": seen}
        self.save({**self.data, "issues": {**records, shown.id: acknowledged}})
        return True
