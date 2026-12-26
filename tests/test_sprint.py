"""Sprint action through the session and real HTTP/Textual boundaries."""
import asyncio
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from httpx import Response
from textual.events import Key, MouseDown, MouseMove, MouseUp
from textual.widgets import Button, Footer, Input, OptionList, Static
from textual.widgets._footer import FooterKey

from jira_overview.app import Overview, SprintChoice
from jira_overview.core import Jira, OverviewError, ProfileBusy, Sprint, State
from jira_overview.presentation import IssueTable
from jira_overview.session import ReviewSession
from support.jira import Server, TOKEN, comment, issue
from support.overview import OverviewCase


class SprintTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = Server()
        self.server.sprint_post_status = 204
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.opened = []

    async def asyncTearDown(self):
        self.server.request_gate = False
        self.server.request_release.set()
        await asyncio.to_thread(self.server.close)

    async def browser(self, url):
        self.opened.append(url)
        return True

    def jira(self):
        return Jira(self.server.url, TOKEN, allow_local_http=True)

    def session(self):
        session = ReviewSession(self.jira(), Path(self.temp.name), 3600, self.browser)
        self.addAsyncCleanup(session.aclose)
        return session

    def app(self):
        return Overview(self.jira(), Path(self.temp.name), browser=self.browser)

    async def wait_until(self, condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.01)

    @property
    def posts(self):
        return [entry for entry in self.server.requests if entry[0] == "POST"]

    async def test_only_structural_legacy_membership_allows_a_write(self):
        jira = self.jira()
        self.addAsyncCleanup(jira.close)
        snapshot = await jira.snapshot()
        shown = next(item for item in snapshot.issues if item.id == "2")
        target = snapshot.active_sprints[0]
        fields = self.server.issues[1]["fields"]
        for value in ("Other[id=3,state=CLOSED]", "Sprint@a[state=CLOSED,name=old id=3]",
                      "Sprint@a[id=3,state=CLOSED,id=2]", "Sprint@a[id=3,state=CLOSED,name=old id=2]"):
            with self.subTest(value=value):
                fields["customfield_123"] = [value]
                with self.assertRaises(OverviewError):
                    await jira.add_to_sprint(shown, target, snapshot.user_id)
                self.assertEqual(self.posts, [])

        fields["customfield_123"] = [
            "com.atlassian.greenhopper.service.sprint.Sprint@abc[id=3,rapidViewId=5,state=CLOSED,name=[Team] Old]"]
        self.assertTrue(await jira.add_to_sprint(shown, target, snapshot.user_id))
        self.assertEqual([entry[2] for entry in self.posts], [{"issues": ["2"]}])

    async def test_ambiguous_legacy_readback_keeps_other_writes_blocked(self):
        self.server.issues.append(issue(4))
        jira = self.jira()
        self.addAsyncCleanup(jira.close)
        snapshot = await jira.snapshot()
        shown, other = (item for item in snapshot.issues if item.id in ("2", "4"))
        target = snapshot.active_sprints[0]
        self.server.sprint_post_status = 503
        with self.assertRaises(OverviewError):
            await jira.add_to_sprint(shown, target, snapshot.user_id)

        self.server.sprint_post_status = 204
        fields = self.server.issues[1]["fields"]
        for value in ("Sprint@a[state=ACTIVE,name=plan id=1]", "Sprint@a[id=1,state=ACTIVE,id=3]"):
            with self.subTest(value=value):
                fields["customfield_123"] = [value]
                with self.assertRaisesRegex(OverviewError, "предыдущего"):
                    await jira.add_to_sprint(other, target, snapshot.user_id)

        fields["customfield_123"] = ["Sprint@abc[id=1,state=ACTIVE]"]
        self.assertFalse(await jira.add_to_sprint(shown, target, snapshot.user_id))
        self.assertEqual([entry[2] for entry in self.posts], [{"issues": ["2"]}])

    async def test_session_adds_then_refreshes_without_acknowledging_markers(self):
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        assert session.view.snapshot is not None
        self.assertEqual(session.view.snapshot.active_sprints, (Sprint("1", "Sprint 1"),))
        self.server.issues.append(issue(4))
        session.refresh()
        await self.wait_until(lambda: not session.view.refreshing)
        self.server.issues[-1]["comments"].append(comment(41))
        session.refresh()
        await self.wait_until(lambda: not session.view.refreshing)
        shown = next(item for item in session.view.items if item.issue.id == "4")
        self.assertTrue(shown.new)
        self.assertEqual(shown.unread_comments, 1)
        session.add_to_sprint(shown.issue)
        await self.wait_until(lambda: not session.view.sprint_busy)
        added = next(item for item in session.view.items if item.issue.id == "4")
        self.assertEqual(added.issue.sprints, ("Sprint 1 (#1)",))
        self.assertTrue(added.new)
        self.assertEqual(added.unread_comments, 1)
        assert session.view.sprint_notice is not None
        self.assertIn("подтверждено", session.view.sprint_notice)
        self.assertEqual(self.posts[0][2], {"issues": ["4"]})
        self.assertEqual(self.opened, [])

    async def test_session_chooses_explicit_target_and_cancel_is_read_only(self):
        self.server.issues.append(issue(5, [{"id": 2}]))
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        shown = next(item.issue for item in session.view.items if item.issue.id == "2")
        requests = len(self.server.requests)
        session.add_to_sprint(shown)
        self.assertEqual(session.view.sprint_issue, shown)
        self.assertEqual(session.view.sprint_choices, (Sprint("1", "Sprint 1"), Sprint("2", "Sprint 2")))
        self.assertEqual(len(self.server.requests), requests)
        session.cancel_sprint()
        self.assertEqual(session.view.sprint_choices, ())
        self.assertIsNone(session.view.sprint_issue)
        self.assertEqual(self.posts, [])
        session.add_to_sprint(shown, Sprint("999", "Not in overview"))
        self.assertEqual(self.posts, [])
        session.add_to_sprint(shown)
        session.add_to_sprint(shown, Sprint("2", "Sprint 2"))
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertEqual(self.posts[0][1], "/rest/agile/1.0/sprint/2/issue")
        self.assertEqual(session.view.sprint_choices, ())

    async def test_confirmation_rechecks_account_changed_while_sprint_picker_was_open(self):
        self.server.issues.append(issue(5, [{"id": 2}]))
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        accepted = session.view.snapshot
        shown = next(item.issue for item in session.view.items if item.issue.id == "2")
        target = Sprint("2", "Sprint 2")
        for failure, message in (("/rest/api/2/myself", "403"), (None, "Учётная запись изменилась")):
            self.server.user = "me"
            session.add_to_sprint(shown)
            self.assertIn(target, session.view.sprint_choices)
            self.server.fail_path = failure
            self.server.user = "another"
            session.add_to_sprint(shown, target)
            await self.wait_until(lambda: not session.view.sprint_busy)
            self.assertIn(message, session.view.sprint_notice or "")
            self.assertIs(session.view.snapshot, accepted)
            self.assertFalse(self.posts)

        self.server.user = "me"
        session.add_to_sprint(shown, target)
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertFalse(self.posts)  # A mismatch requires a refresh with the original profile.
        session.refresh()
        await self.wait_until(lambda: not session.view.refreshing)
        session.add_to_sprint(shown, target)
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertEqual([entry[2] for entry in self.posts], [{"issues": ["2"]}])

    async def test_a_adds_selected_issue_and_keeps_id_when_it_moves_between_tables(self):
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            await pilot.pause()
            await pilot.press("tab")
            self.assertIs(app.focused, app.query_one("#other", IssueTable))
            await pilot.press("a")
            await self.wait_until(lambda: bool(self.posts) and not app.session.view.sprint_busy)
            await pilot.pause()
            self.assertIs(app.focused, app.query_one("#sprint", IssueTable))
            table = app.query_one("#sprint", IssueTable)
            self.assertEqual(table.shown[table._key_at(table.cursor_row)].id, "2")
            self.assertEqual(self.posts[0][2], {"issues": ["2"]})
            await pilot.press("a")
            await self.wait_until(lambda: not app.session.view.sprint_busy)
            self.assertEqual(len(self.posts), 1)
            assert app.session.view.sprint_notice is not None
            self.assertIn("уже", app.session.view.sprint_notice)
            self.assertEqual(self.opened, [])

    async def test_navigation_and_sprint_key_received_together_add_the_later_row(self):
        self.server.issues.append(issue(3))
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None and not app.refreshing)
            table = app.query_one("#other", IssueTable)
            table.focus()
            await pilot.pause()
            self.assertEqual(table._key_at(table.cursor_row), "2")
            entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def block_table():
                entered.set()
                await release.wait()

            table.call_later(block_table)
            try:
                async with asyncio.timeout(3):
                    await entered.wait()
                    app.post_message(Key("down", None))
                    app.post_message(Key("A", "A"))
                    app.call_later(received.set)
                    await received.wait()
            finally:
                release.set()

            await self.wait_until(lambda: bool(self.posts) and not app.session.view.sprint_busy)
            self.assertEqual([entry[2] for entry in self.posts], [{"issues": ["3"]}])

    async def test_batched_area_switch_never_activates_the_previous_issue(self):
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None and not app.refreshing)
            await pilot.press("/", *"task", "enter")
            other = app.query_one("#other", IssueTable)
            sprint = app.query_one("#sprint", IssueTable)
            for switch in ("tab", "shift+tab"):
                for action in ("enter", "A"):
                    with self.subTest(switch=switch, action=action):
                        await pilot.press("tab")
                        self.assertIs(app.focused, other)
                        release, received = asyncio.Event(), asyncio.Event()
                        # Hold the eligible row's queue until the app has received both keys.
                        other.call_later(release.wait)
                        try:
                            app.post_message(Key(switch, None))
                            app.post_message(Key(action, "A" if action == "A" else None))
                            app.call_later(received.set)
                            await asyncio.wait_for(received.wait(), 3)
                            self.assertIs(app.focused, sprint)
                        finally:
                            release.set()
                        await pilot.pause()
                        await self.wait_until(lambda: not app.opening and not app.session.view.sprint_busy)
                        if action == "enter":
                            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-1"])
                            self.opened.clear()
                        else:
                            self.assertIn("уже", app.session.view.sprint_notice or "")
                        self.assertEqual(self.posts, [])

    async def test_sprint_keys_received_before_refresh_cannot_write_after_repaint(self):
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            table = app.query_one("#other", IssueTable)
            table.focus()
            await pilot.pause()
            self.assertEqual(table._key_at(table.cursor_row), "2")
            for key, replacement in (("a", issue(3)), ("A", issue(3, summary="Repainted target"))):
                with self.subTest(key=key):
                    entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()

                    async def block_table(entered=entered, release=release):
                        entered.set()
                        await release.wait()

                    table.call_later(block_table)
                    try:
                        await asyncio.wait_for(entered.wait(), 3)
                        app.post_message(Key(key, key))
                        app.call_later(received.set)
                        await asyncio.wait_for(received.wait(), 3)
                        self.server.issues[1] = replacement
                        app.session.refresh()
                        await self.wait_until(lambda: not app.refreshing)
                        self.assertEqual(table.shown["3"].summary, replacement["fields"]["summary"])
                    finally:
                        release.set()

                    await pilot.pause()
                    self.assertFalse(app.session.view.sprint_busy)
                    self.assertEqual(self.posts, [])

            await pilot.press("A")
            await self.wait_until(lambda: bool(self.posts) and not app.session.view.sprint_busy)
            self.assertEqual([entry[2] for entry in self.posts], [{"issues": ["3"]}])

    async def test_footer_and_sprint_picker_require_completed_left_clicks(self):
        self.server.issues.append(issue(5, [{"id": 2}]))
        app = self.app()

        def send(event_type, where, button=1):
            # Go through the App, not Pilot's direct dispatch of a synthetic Click.
            app.post_message(event_type(None, *where, 0, 0, button, shift=False, meta=False, ctrl=False))

        async with app.run_test(size=(110, 32)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            app.query_one("#other", IssueTable).focus()
            await pilot.pause()
            sprint_key = next(key for key in app.query_one(Footer).query(FooterKey)
                              if key.action == "add_to_sprint")
            footer_point = sprint_key.region.offset
            self.assertIs(app.get_widget_at(*footer_point)[0], sprint_key)
            for button in (2, 3):
                send(MouseDown, footer_point, button)
                send(MouseUp, footer_point, button)
                await pilot.pause()
                self.assertNotIsInstance(app.screen, SprintChoice)

            send(MouseDown, footer_point)
            await pilot.pause()
            self.assertNotIsInstance(app.screen, SprintChoice)
            elsewhere = (footer_point.x, footer_point.y - 1)
            send(MouseMove, elsewhere)
            send(MouseMove, footer_point)
            send(MouseUp, footer_point)
            await pilot.pause()
            self.assertNotIsInstance(app.screen, SprintChoice)
            self.assertEqual(self.posts, [])

            send(MouseDown, footer_point)
            send(MouseUp, footer_point)
            await self.wait_until(lambda: isinstance(app.screen, SprintChoice))
            await pilot.pause()
            choices = app.screen.query_one("#sprint-choices", OptionList)
            region = choices.content_region
            points = [next((region.x + 1, y) for y in range(region.y, region.bottom)
                           if app.screen.get_style_at(region.x + 1, y).meta.get("option") == index)
                      for index in range(2)]
            first, second = points
            for button in (2, 3):
                send(MouseDown, second, button)
                send(MouseUp, second, button)
                await pilot.pause()
                self.assertIsInstance(app.screen, SprintChoice)

            send(MouseDown, first)
            send(MouseUp, second)
            await pilot.pause()
            self.assertIsInstance(app.screen, SprintChoice)
            send(MouseDown, second)
            await pilot.pause()
            self.assertIsInstance(app.screen, SprintChoice)
            self.assertEqual(self.posts, [])
            send(MouseUp, second)
            await self.wait_until(lambda: bool(self.posts) and not app.session.view.sprint_busy)
            self.assertEqual([(entry[1], entry[2]) for entry in self.posts],
                             [("/rest/agile/1.0/sprint/2/issue", {"issues": ["2"]})])

    async def test_multiple_sprints_chooser_uses_full_unfiltered_overview_and_cancels(self):
        self.server.issues.append(issue(5, [{"id": 2}], summary="Hidden sprint source"))
        self.server.issues[1]["fields"]["summary"] = "Unique target"
        app = self.app()
        async with app.run_test(size=(80, 24)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            await pilot.press("/", "U", "n", "i", "q", "u", "e", "enter")
            self.assertIs(app.focused, app.query_one("#other", IssueTable))
            await pilot.press("a")
            await pilot.pause()
            choices = app.screen.query_one("#sprint-choices", OptionList)
            self.assertEqual(choices.option_count, 2)
            self.assertEqual(self.posts, [])
            await pilot.press("escape")
            await pilot.pause()
            self.assertIs(app.focused, app.query_one("#other", IssueTable))
            self.assertEqual(self.posts, [])
            await pilot.press("a")
            await pilot.pause()
            # The default is Cancel; Tab explicitly enters the sprint list.
            await pilot.press("tab", "down", "enter")
            await self.wait_until(lambda: bool(self.posts) and not app.session.view.sprint_busy)
            await pilot.pause()
            self.assertEqual(self.posts[0][1], "/rest/agile/1.0/sprint/2/issue")
            table = app.query_one("#sprint", IssueTable)
            self.assertEqual(table.shown[table._key_at(table.cursor_row)].id, "2")
            self.assertEqual(app.query_one("#summary-filter", Input).value, "Unique")

    async def test_post_redirect_blocks_writes_until_membership_confirmed_by_id(self):
        self.server.sprint_post_status = 303
        self.server.issues.append(issue(3))
        jira = self.jira()
        self.addAsyncCleanup(jira.close)
        snapshot = await jira.snapshot()
        shown = {item.id: item for item in snapshot.issues}
        target, = snapshot.active_sprints

        with self.assertRaisesRegex(OverviewError, "не подтвердила"):
            await jira.add_to_sprint(shown["2"], target, snapshot.user_id)
        after_post = self.server.requests.index(self.posts[0]) + 1
        self.assertIn(("GET", "/rest/api/2/issue/2"),
                      [req[:2] for req in self.server.requests[after_post:]])
        for iid in ("2", "3"):
            before = len(self.server.requests)
            with self.assertRaisesRegex(OverviewError, "предыдущего"):
                await jira.add_to_sprint(shown[iid], target, snapshot.user_id)
            self.assertIn(("GET", "/rest/api/2/issue/2"),
                          [req[:2] for req in self.server.requests[before:]])

        self.server.issues[1]["key"] = "MOVED-2"
        self.server.issues[1]["fields"]["customfield_123"] = [{"id": 1}]
        self.assertFalse(await jira.add_to_sprint(shown["2"], target, snapshot.user_id))
        # Losing that membership later must not revive the resolved write.
        self.server.issues[1]["fields"]["customfield_123"] = None
        self.assertFalse(await jira.add_to_sprint(shown["1"], target, snapshot.user_id))
        self.assertEqual([post[2] for post in self.posts], [{"issues": ["2"]}])
        self.assertNotIn("/post-redirect", [req[1] for req in self.server.requests])

    async def test_denial_and_refresh_failure_keep_last_snapshot(self):
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        before = session.view.snapshot
        shown = next(item.issue for item in session.view.items if item.issue.id == "2")
        self.server.sprint_post_status = 403
        session.add_to_sprint(shown)
        await self.wait_until(lambda: not session.view.sprint_busy)
        assert session.view.sprint_notice is not None
        self.assertIn("403", session.view.sprint_notice)
        self.assertIs(session.view.snapshot, before)
        self.server.sprint_post_status = 204
        self.server.sprint_post_fail_refresh = True
        session.add_to_sprint(shown)
        await self.wait_until(lambda: not session.view.sprint_busy)
        assert session.view.sprint_notice is not None
        self.assertIn("подтверждено", session.view.sprint_notice)
        assert session.view.refresh_error is not None
        self.assertIn("403", session.view.refresh_error)
        self.assertIs(session.view.snapshot, before)
        self.assertEqual(len(self.posts), 2)

    async def test_history_reads_are_unique_and_bounded_after_the_target_check(self):
        jira = self.jira()
        self.addAsyncCleanup(jira.close)
        shown = next(i for i in (await jira.snapshot()).issues if i.id == "2")
        self.server.requests.clear()
        self.server.sprint_states.update(dict.fromkeys(range(2, 9), "closed"))
        self.server.issues[1]["fields"]["customfield_123"] = [
            *({"id": sid} for sid in range(1, 9)), "Sprint[id=1,state=active]", {"id": "2"}]
        get = jira.get
        gate = asyncio.Event()
        active = peak = 0

        async def delayed_get(path, params=None):
            nonlocal active, peak
            if "/sprint/" not in path or not self.server.requests:
                return await get(path, params)
            active += 1
            peak = max(active, peak)
            if active == 4:
                gate.set()
            try:
                await gate.wait()
                return await get(path, params)
            finally:
                active -= 1

        with patch.object(jira, "get", delayed_get):
            added = await asyncio.wait_for(jira.add_to_sprint(shown, Sprint("1", "Sprint 1"), "key:me"), 5)
        self.assertFalse(added)
        self.assertEqual(peak, 4)
        reads = [path for method, path, *_ in self.server.requests if method == "GET" and "/sprint/" in path]
        self.assertEqual(reads[0], "/rest/agile/1.0/sprint/1")
        self.assertCountEqual(reads[1:], [f"/rest/agile/1.0/sprint/{sid}" for sid in range(1, 9)])
        self.assertFalse(self.posts)

    async def test_deadline_releases_busy_and_only_an_uncertain_write_requires_reconciliation(self):
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        before = session.view.snapshot
        shown = next(item.issue for item in session.view.items if item.issue.id == "2")
        timeout = asyncio.timeout

        async def expire_during_get():
            # Expire the full-cycle deadline only once the loopback GET is stalled.
            deadline = timeout(None)
            self.server.request_started.clear()
            self.server.request_release.clear()
            try:
                with patch.object(asyncio, "timeout", lambda delay: deadline if delay == 120 else timeout(delay)):
                    session.add_to_sprint(shown)
                    self.assertTrue(await asyncio.to_thread(self.server.request_started.wait, 2))
                    self.assertTrue(session.view.sprint_busy)
                    deadline.reschedule(0)
                    await self.wait_until(lambda: not session.view.sprint_busy)
            finally:
                self.server.request_gate = False
                self.server.request_release.set()
            self.assertIs(session.view.snapshot, before)

        self.server.request_gate = True
        await expire_during_get()
        self.assertIn("не отправлена", session.view.sprint_notice or "")
        self.assertFalse(self.posts)

        self.server.sprint_post_status = 202
        self.server.sprint_post_gate_readback = True
        await expire_during_get()
        self.assertIn("заблокированы", session.view.sprint_notice or "")
        self.assertEqual(len(self.posts), 1)
        self.server.sprint_post_gate_readback = False
        session.add_to_sprint(shown)
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertIn("предыдущего", session.view.sprint_notice or "")
        self.assertEqual(len(self.posts), 1)

        self.server.issues[1]["fields"]["customfield_123"] = [{"id": 1}]
        session.add_to_sprint(shown)
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertIn("уже", session.view.sprint_notice or "")
        self.assertEqual(len(self.posts), 1)

    async def test_session_serializes_write_refresh_and_exit(self):
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        shown = next(item.issue for item in session.view.items if item.issue.id == "2")
        self.server.request_started.clear()
        self.server.request_gate = True
        session.add_to_sprint(shown)
        self.assertTrue(await asyncio.to_thread(self.server.request_started.wait, 2))
        count = len(self.server.requests)
        session.add_to_sprint(shown)
        session.refresh()
        self.assertEqual(len(self.server.requests), count)
        self.server.request_gate = False
        self.server.request_release.set()
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertEqual(len(self.posts), 1)
        self.server.request_started.clear()
        self.server.request_release.clear()
        self.server.request_gate = True
        session.add_to_sprint(shown)
        self.assertTrue(await asyncio.to_thread(self.server.request_started.wait, 2))
        await asyncio.wait_for(session.aclose(), 2)
        self.assertTrue(session.view.closed)
        self.assertFalse(session.view.sprint_busy)
        self.assertEqual(len(self.posts), 1)
        self.server.request_release.set()

    async def test_ctrl_c_exits_while_sprint_write_is_busy(self):
        app = self.app()
        try:
            async with app.run_test(size=(100, 30)) as pilot:
                await self.wait_until(lambda: app.snapshot is not None)
                app.query_one("#other", IssueTable).focus()
                self.server.request_started.clear()
                self.server.request_gate = True
                await pilot.press("a")
                self.assertTrue(await asyncio.to_thread(self.server.request_started.wait, 2))
                self.assertTrue(app.session.view.sprint_busy)
                app.post_message(Key("ctrl+c", None))
                await self.wait_until(lambda: not app.is_running)
            self.assertTrue(app.session.view.closed)
            self.assertFalse(app.session.view.sprint_busy)
            self.assertEqual(self.posts, [])
        finally:
            self.server.request_gate = False
            self.server.request_release.set()

    async def test_target_closes_between_target_and_membership_reads_without_post(self):
        session = self.session()
        await session.start()
        await self.wait_until(lambda: not session.view.refreshing)
        shown = next(item.issue for item in session.view.items if item.issue.id == "2")
        self.server.issues[1]["fields"]["customfield_123"] = [{"id": 1}]
        self.server.close_sprint_after_get = 1
        session.add_to_sprint(shown)
        await self.wait_until(lambda: not session.view.sprint_busy)
        self.assertEqual(self.posts, [])
        self.assertIn("Целевой спринт больше не активен", session.view.sprint_notice or "")

    async def test_exit_after_sprint_post_was_sent(self):
        await self._assert_exit_during_sprint_request("POST", "/rest/agile/1.0/sprint/1/issue")

    async def test_exit_during_sprint_membership_get(self):
        await self._assert_exit_during_sprint_request("GET", "/rest/api/2/issue/2",
                                                     fields="customfield_123")

    async def _assert_exit_during_sprint_request(self, method, path, *, fields=None):
        jira = self.jira()
        directory = Path(self.temp.name)
        ready, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        entered: asyncio.Future[asyncio.Task] = asyncio.get_running_loop().create_future()
        notifications = []

        def changed():
            view = session.view
            notifications.append(view)
            if view.snapshot is not None and not view.refreshing:
                ready.set()

        async def hold_response(response: Response):
            # The loopback server has received the request, but Jira has not
            # processed the reply. The fields filter excludes the preflight GET.
            request = response.request
            if (entered.done() or request.method != method or request.url.path != "/jira" + path
                    or request.url.params.get("fields") != fields):
                return
            operation = asyncio.current_task()
            assert operation is not None
            entered.set_result(operation)
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
                raise

        jira.client.event_hooks["response"].append(hold_response)
        session = ReviewSession(jira, directory, 3600, self.browser, changed)
        self.addAsyncCleanup(session.aclose)
        closing = None
        expected_post = [("/rest/agile/1.0/sprint/1/issue", {"issues": ["2"]})]
        try:
            await session.start()
            await asyncio.wait_for(ready.wait(), 5)
            shown = next(item.issue for item in session.view.items if item.issue.id == "2")
            user = session.view.user_id
            assert user is not None
            session.add_to_sprint(shown)
            operation = await asyncio.wait_for(entered, 5)
            self.assertEqual([(entry[1], entry[2]) for entry in self.posts], expected_post)
            notifications.clear()

            closing = asyncio.create_task(session.aclose())
            await asyncio.wait_for(cancelling.wait(), 5)
            with self.assertRaises(ProfileBusy):
                State(directory, jira.url, user).close()
            self.assertFalse(closing.done())
        finally:
            release.set()
            if closing is not None:
                await asyncio.wait_for(closing, 5)

        self.assertTrue(operation.done())
        State(directory, jira.url, user).close()
        self.assertTrue(session.view.closed)
        self.assertFalse(session.view.sprint_busy)
        self.assertEqual(notifications, [])
        self.assertEqual([(entry[1], entry[2]) for entry in self.posts], expected_post)

    async def test_no_active_sprint_has_message_and_no_post(self):
        self.server.sprint_states[1] = "closed"
        app = self.app()
        async with app.run_test(size=(80, 24)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            app.query_one("#other", IssueTable).focus()
            await pilot.press("a")
            assert app.session.view.sprint_notice is not None
            self.assertIn("нет активных", app.session.view.sprint_notice)
            self.assertEqual(self.posts, [])

    async def test_epic_child_is_eligible_but_epic_and_subtask_are_not(self):
        self.server.issues = [issue(90, epic=True), issue(2, epic_key="DEMO-90"),
                              issue(4, parent="DEMO-2"), issue(1, [{"id": 1}])]
        app = self.app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            await pilot.press("e", "a")
            self.assertEqual(self.posts, [])
            assert app.session.view.sprint_notice is not None
            self.assertIn("Эпики и подзадачи", app.session.view.sprint_notice)
            await pilot.press("down", "a")
            await self.wait_until(lambda: bool(self.posts) and not app.session.view.sprint_busy)
            await pilot.pause()
            table = app.query_one("#epic", IssueTable)
            self.assertEqual(table.shown[table._key_at(table.cursor_row)].id, "2")
            await pilot.press("down", "a")
            self.assertEqual(len(self.posts), 1)
            assert app.session.view.sprint_notice is not None
            self.assertIn("Эпики и подзадачи", app.session.view.sprint_notice)
            self.assertEqual(self.opened, [])

    async def test_batched_filter_input_does_not_dispatch_sprint_shortcut(self):
        app = self.app()
        async with app.run_test() as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            app.query_one("#other", IssueTable).focus()
            await pilot.pause()
            for character in "/aA/":
                app.post_message(Key("slash" if character == "/" else character, character))
            await pilot.pause()
            self.assertEqual(app.query_one("#summary-filter", Input).value, "aA/")
            self.assertFalse(app.session.view.sprint_busy)
            self.assertEqual(self.posts, [])

    async def test_a_is_filter_text_and_is_inert_in_sidebars(self):
        app = self.app()
        async with app.run_test(size=(80, 24)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            await pilot.press("/")
            requests = len(self.server.requests)
            await pilot.press("a", "A", "enter")
            self.assertEqual(app.query_one("#summary-filter", Input).value, "aA")
            self.assertIsInstance(app.focused, IssueTable)
            self.assertEqual(len(self.server.requests), requests)
            await pilot.press("escape", "t", "a", "A", "escape", "s", "a", "A", "escape")
            self.assertEqual(self.posts, [])
            self.assertEqual(self.opened, [])

    async def test_chooser_defaults_to_cancel_and_fits_small_terminal(self):
        self.server.issues.append(issue(5, [{"id": 2}]))
        app = self.app()
        async with app.run_test(size=(45, 16)) as pilot:
            await self.wait_until(lambda: app.snapshot is not None)
            app.query_one("#other", IssueTable).focus()
            await pilot.press("a")
            await pilot.pause()
            self.assertIs(app.focused, app.screen.query_one("#cancel-sprint", Button))
            await pilot.press("enter")
            await pilot.pause()
            self.assertFalse(app.session.view.sprint_choices)
            self.assertEqual(self.posts, [])
            self.assertIs(app.focused, app.query_one("#other", IssueTable))


class SprintNoticeTests(OverviewCase):
    async def test_a_during_open_does_not_hide_browser_or_save_failure(self):
        self.server.sprint_post_status = 204
        async with self.running() as (app, pilot):
            self.server.issues[1]["comments"].append(comment(21))
            await self.refresh(app, pilot)
            await pilot.press("tab")
            path = next(self.state_dir.glob("*.json"))
            before = path.read_bytes()
            notice = app.query_one("#notice", Static)
            for accepted, error in (
                (False, "Браузер не принял ссылку; отметки сохранены."),
                (True, "Не удалось сохранить отметки на диск; изменения НЕ сохранены."),
            ):
                with self.subTest(browser_accepted=accepted):
                    self.browser_ok = accepted
                    self.browser_gate = asyncio.Event()
                    await pilot.press("enter")
                    self.assertTrue(app.opening)
                    await pilot.press("A")
                    self.assertIn("Дождитесь", self.notice(app))
                    with patch("jira_overview.core.os.replace", side_effect=OSError()) if accepted else nullcontext():
                        self.browser_gate.set()
                        await self.settled(app, pilot)
                    self.assertIsNone(app.session.view.sprint_notice)
                    self.assertTrue(notice.display)
                    self.assertEqual(notice.content, error)
                    self.assert_row_highlight(app, "other", 0, unread=1)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertFalse(any(method == "POST" for method, *_ in self.server.requests))


if __name__ == "__main__":
    unittest.main()
