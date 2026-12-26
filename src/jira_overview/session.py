"""Own the asynchronous lifecycle and accepted view for one Jira overview."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
import time
from typing import Awaitable, Callable

from .core import AccountChanged, Issue, Jira, OverviewError, ProfileBusy, Snapshot, Sprint, State
from .processes import LockOwner, find_lock_owner, stop_lock_owner
from .settings import validate_refresh_seconds


@dataclass(frozen=True)
class ReviewItem:
    issue: Issue
    new: bool
    unread_comments: int


@dataclass(frozen=True)
class ReviewView:
    snapshot: Snapshot | None = None
    items: tuple[ReviewItem, ...] = ()
    display_name: str | None = None
    user_id: str | None = None
    updated_at: str | None = None
    next_refresh_at: str | None = None
    refreshing: bool = False
    opening: bool = False
    refresh_error: str | None = None
    open_notice: str | None = None
    sprint_busy: bool = False
    sprint_notice: str | None = None
    sprint_issue: Issue | None = None
    sprint_choices: tuple[Sprint, ...] = ()
    profile_busy: bool = False
    lock_owner: LockOwner | None = None
    recovery_busy: bool = False
    recovery_notice: str | None = None
    started: bool = False
    closed: bool = False


class ReviewSession:
    """One fixed Jira/account review; consumers observe only immutable views."""

    def __init__(self, jira: Jira, state_dir: Path, interval: float,
                 browser: Callable[[str], Awaitable[bool]], on_change: Callable[[], object] | None = None):
        self._jira, self._state_dir, self._interval = jira, state_dir, interval
        self._browser, self._on_change = browser, on_change
        self._state: State | None = None
        self._history_lock = asyncio.Lock()
        self._account_changed = False
        self._view = ReviewView()
        self._refresh_task: asyncio.Task | None = None
        self._open_task: asyncio.Task | None = None
        self._sprint_task: asyncio.Task | None = None
        self._timer_task: asyncio.Task | None = None
        self._close_task: asyncio.Task | None = None
        self._recovery_task: asyncio.Task | None = None
        self._conflict_path: Path | None = None
        self._closing = False
        self._jira_closed = False
        self._next_tick: float | None = None
        self._timer_changed = asyncio.Event()

    @property
    def interval(self) -> float:
        return self._interval

    def set_interval(self, interval: float) -> None:
        interval = validate_refresh_seconds(interval)
        if self._closing:
            raise RuntimeError("session is closing")
        if interval == self._interval:
            return
        self._interval = interval
        if self._view.started:
            self._next_tick = time.monotonic() + interval
            self._timer_changed.set()
            self._replace_view(next_refresh_at=self._scheduled_refresh())

    @property
    def view(self) -> ReviewView:
        return self._view

    async def start(self) -> None:
        if self._closing:
            raise RuntimeError("session is closing")
        if self._view.started:
            return
        self._next_tick = time.monotonic() + self._interval
        self._replace_view(started=True, next_refresh_at=self._scheduled_refresh())
        self.refresh()
        self._timer_task = asyncio.create_task(self._timer())

    def refresh(self) -> None:
        self._require_started()
        if (self._closing or self._view.refreshing or self._view.recovery_busy
                or self._view.sprint_busy or self._view.sprint_choices
                or self._view.lock_owner is not None):
            return
        self._replace_view(refreshing=True)
        self._refresh_task = asyncio.create_task(self._refresh())

    def open(self, shown: Issue) -> None:
        self._require_started()
        if self._closing or self._view.opening or self._view.sprint_busy or self._view.sprint_choices:
            return
        self._replace_view(opening=True, open_notice=None, sprint_notice=None)
        self._open_task = asyncio.create_task(self._open(shown))

    def cancel_sprint(self) -> None:
        if not self._closing:
            self._replace_view(sprint_issue=None, sprint_choices=())

    def add_to_sprint(self, shown: Issue, target: Sprint | None = None) -> None:
        self._require_started()
        if self._closing or self._view.sprint_busy:
            return
        if self._view.refreshing or self._view.opening:
            self._replace_view(sprint_notice="Дождитесь завершения текущей операции и повторите A.")
            return
        if self._account_changed:
            self._replace_view(sprint_notice="Запись запрещена: обновите обзор с исходной учётной записью.")
            return
        snapshot = self._view.snapshot
        if (snapshot is None or self._state is None or not shown.tracked
                or not any(item.id == shown.id for item in snapshot.issues)):
            self._replace_view(sprint_notice="Сначала выберите задачу в успешно загруженном обзоре.")
            return
        if shown.is_epic or shown.is_subtask:
            self._replace_view(sprint_notice="Эпики и подзадачи нельзя добавлять в спринт.")
            return
        choices = snapshot.active_sprints
        if not choices:
            self._replace_view(sprint_notice="В полном обзоре нет активных спринтов.",
                               sprint_issue=None, sprint_choices=())
            return
        if target is None and len(choices) > 1:
            self._replace_view(sprint_issue=shown, sprint_choices=choices, sprint_notice=None,
                               open_notice=None)
            return
        if target is None:
            target = next(iter(choices))
        if target not in choices:
            self._replace_view(sprint_notice="Выбранный спринт больше не доступен в обзоре.",
                               sprint_issue=None, sprint_choices=())
            return
        self._replace_view(sprint_busy=True, sprint_notice="Добавление в спринт…", open_notice=None,
                           sprint_issue=None, sprint_choices=())
        self._sprint_task = asyncio.create_task(self._add_to_sprint(shown, target, snapshot.user_id))

    async def _add_to_sprint(self, shown: Issue, target: Sprint, expected_user: str) -> None:
        try:
            added = await self._jira.add_to_sprint(shown, target, expected_user)
            if self._closing:
                return
            self._replace_view(sprint_notice=("Добавление в спринт подтверждено Jira." if added else
                                              "Задача уже в выбранном спринте; запись не требуется."))
            self._replace_view(refreshing=True)
            await self._refresh()
        except OverviewError as exc:
            if isinstance(exc, AccountChanged):
                self._account_changed = True
            if not self._closing:
                self._replace_view(sprint_notice=str(exc))
        finally:
            self._sprint_task = None
            if not self._closing:
                self._replace_view(sprint_busy=False, next_refresh_at=self._scheduled_refresh())

    def find_lock_owner(self) -> None:
        self._require_started()
        if (self._closing or self._view.refreshing or self._view.recovery_busy
                or not self._view.profile_busy):
            return
        self._replace_view(recovery_busy=True, lock_owner=None, recovery_notice="Поиск другого экземпляра…")
        self._recovery_task = asyncio.create_task(self._recover())

    def cancel_lock_recovery(self) -> None:
        if not self._closing:
            self._replace_view(lock_owner=None, recovery_notice=None)

    def stop_lock_owner(self, owner: LockOwner) -> None:
        self._require_started()
        if (self._closing or self._view.refreshing or self._view.recovery_busy or not self._view.profile_busy
                or owner != self._view.lock_owner):
            return
        self._replace_view(recovery_busy=True, lock_owner=None,
                           recovery_notice=f"Завершение экземпляра PID {owner.pid}…")
        self._recovery_task = asyncio.create_task(self._recover(owner))

    async def _recover(self, confirmed: LockOwner | None = None) -> None:
        path = self._conflict_path
        retry = False
        try:
            if path is None:
                return
            if confirmed is None:
                owner = await find_lock_owner(path)
                if not self._closing and path == self._conflict_path:
                    self._replace_view(lock_owner=owner, recovery_notice=None)
                    retry = owner is None
            else:
                await stop_lock_owner(path, confirmed)
                if not self._closing:
                    self._replace_view(recovery_notice=None)
                    retry = True
        except OverviewError as exc:
            if not self._closing:
                self._replace_view(lock_owner=None, recovery_notice=str(exc))
        finally:
            self._recovery_task = None
            if not self._closing:
                self._replace_view(recovery_busy=False)
                if retry:
                    self.refresh()

    def _scheduled_refresh(self) -> str | None:
        if self._next_tick is None:
            return None
        deadline = self._next_tick
        retry_at = self._jira.retry_at
        if retry_at > deadline:
            # Round up to the next tick without forming a potentially enormous tick count.
            deadline = retry_at + (deadline - retry_at) % self._interval
        delay = max(0, deadline - time.monotonic())
        try:
            return datetime.fromtimestamp(time.time() + delay).astimezone().strftime("%H:%M:%S %Z")
        except (OverflowError, OSError, ValueError):
            # Retry-After can exceed the platform's calendar range; the monotonic gate still applies.
            return f"не раньше чем через {delay:.0f} с"

    async def _timer(self) -> None:
        try:
            while True:
                assert self._next_tick is not None
                self._timer_changed.clear()
                try:
                    await asyncio.wait_for(self._timer_changed.wait(),
                                           timeout=max(0, self._next_tick - time.monotonic()))
                    continue
                except TimeoutError:
                    if time.monotonic() < self._next_tick:
                        continue
                self._next_tick = time.monotonic() + self._interval
                self._replace_view(next_refresh_at=self._scheduled_refresh())
                # Keep the cadence, but don't animate a request that cannot run.
                if time.monotonic() >= self._jira.retry_at:
                    self.refresh()
        except asyncio.CancelledError:
            pass

    def _claim_profile(self, user_id: str) -> None:
        if self._state is None:
            self._state = State(self._state_dir, self._jira.url, user_id)
        self._account_changed = self._state.user != user_id
        if self._account_changed:
            raise AccountChanged()

    async def _update_history(self, operation, value):
        # Refresh and browser handoff may finish together. Serialize the entire
        # read/modify/write, not just replace(), and never unlock a live writer.
        async with self._history_lock:
            write = asyncio.create_task(asyncio.to_thread(operation, value))
            try:
                return await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise

    async def _refresh(self) -> None:
        try:
            snapshot = await self._jira.snapshot(on_identity=self._claim_profile)
            if self._closing:
                return
            assert self._state is not None  # Claimed after /myself, before the rest of the snapshot.
            await self._update_history(self._state.ingest, snapshot)
            if self._closing:
                return
            updated = datetime.now().astimezone().strftime("%H:%M:%S %Z")
            self._conflict_path = None
            self._replace_view(snapshot=snapshot, items=self._items(snapshot), display_name=snapshot.display_name,
                               user_id=snapshot.user_id, updated_at=updated, refresh_error=None,
                               profile_busy=False, lock_owner=None, recovery_notice=None)
        except OverviewError as exc:
            if not self._closing:
                self._conflict_path = exc.lock_path if isinstance(exc, ProfileBusy) else None
                self._replace_view(refresh_error=str(exc), profile_busy=isinstance(exc, ProfileBusy),
                                   lock_owner=None)
        finally:
            self._refresh_task = None
            if not self._closing:
                self._replace_view(refreshing=False, next_refresh_at=self._scheduled_refresh())

    async def _open(self, shown: Issue) -> None:
        notice = None
        try:
            if not await self._browser(self._jira.browser_url(shown)):
                raise OverviewError("Браузер не принял ссылку; отметки сохранены.")
            if self._closing:
                return
            if self._state is None:
                raise OverviewError("Локальное состояние недоступно; отметки НЕ сохранены.")
            if shown.tracked and await self._update_history(self._state.acknowledge, shown):
                if self._closing:
                    return
                # A concurrent refresh may have moved, replaced or removed the
                # row. Recompute only its current markers, not the shown ones.
                items = self._view.items
                for index, item in enumerate(items):
                    if item.issue.id == shown.id and item.issue.tracked:
                        updated = ReviewItem(item.issue, *self._state.markers(item.issue))
                        if updated != item:
                            self._replace_view(items=tuple(updated if i == index else old
                                                           for i, old in enumerate(items)))
                        break
        except OverviewError as exc:
            notice = str(exc)
        finally:
            self._open_task = None
            if not self._closing:
                # While opening, A can only publish a temporary wait hint.
                self._replace_view(opening=False, open_notice=notice, sprint_notice=None)

    def _items(self, snapshot: Snapshot | None) -> tuple[ReviewItem, ...]:
        if snapshot is None or self._state is None:
            return ()
        return tuple(ReviewItem(issue, *self._state.markers(issue)) for issue in snapshot.issues)

    def _replace_view(self, **changes) -> None:
        self._view = replace(self._view, **changes)
        if self._on_change is not None and not self._closing:
            self._on_change()

    def _require_started(self) -> None:
        if not self._view.started:
            raise RuntimeError("session has not started")

    async def aclose(self) -> None:
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._cleanup())
        if self._close_task.done():
            self._close_task.result()
            return
        cancelled = False
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        await self._close_task
        if cancelled:
            raise asyncio.CancelledError

    async def _cleanup(self) -> None:
        pending = (self._timer_task, self._refresh_task, self._open_task,
                   self._recovery_task, self._sprint_task)
        # The startup fallback can run after Textual's loop has already closed.
        # Only live tasks still need cancellation and a join before unlocking.
        tasks = [task for task in pending if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._state is not None:
            self._state.close()
            self._state = None
        if not self._jira_closed:
            self._jira_closed = True
            await self._jira.close()
        self._view = replace(self._view, refreshing=False, opening=False, recovery_busy=False,
                             sprint_busy=False, sprint_issue=None, sprint_choices=(),
                             lock_owner=None, next_refresh_at=None, closed=True)
