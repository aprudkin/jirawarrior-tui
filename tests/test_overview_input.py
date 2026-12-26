"""Overview input integration checks; synthetic Jira only."""
import asyncio
import unittest
from unittest.mock import patch

from support.jira import comment, issue
from support.overview import OverviewCase
from textual.events import Click, Key, MouseDown, MouseUp
from textual.widgets import Static

from jira_overview.app import IssueTable


class OverviewInputTests(OverviewCase):
    async def test_compact_other_rows_render_navigate_and_ignore_clicks_outside_issues(self):
        self.server.issues = [issue(i) for i in range(1, 8)]
        for item, status in zip(self.server.issues,
                                ["In Progress", "To Do", "Hold", "Backlog", "Open", "Review", "Zulu"], strict=True):
            item["fields"]["status"]["name"] = status
        async with self.running() as (app, pilot):
            table = app.query_one("#other", IssueTable)
            await pilot.press("tab", "ctrl+home")
            expected = [f"DEMO-{i}" for i in (5, 1, 2, 3, 4, 6, 7)]
            self.assertEqual(table.row_count, len(expected))
            self.assertEqual([row[0] for row in self.rows(app, "other")], expected)
            for index, key in enumerate(expected):
                rendered = "".join(segment.text for segment in
                                   table.render_line(table.header_height + index))
                self.assertIn(key, rendered)
            self.assertEqual(table.cursor_row, 0)
            await pilot.press("down")
            self.assertEqual(table.cursor_row, 1)
            await pilot.press("up")
            self.assertEqual(table.cursor_row, 0)
            await pilot.press("pagedown")
            self.assertEqual(table.cursor_row, len(expected) - 1)
            await pilot.press("pageup")
            self.assertEqual(table.cursor_row, 0)
            await pilot.press("ctrl+end", "enter")
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-7"])
            self.server.issues[0]["comments"].append(comment(12))
            await self.refresh(app, pilot)
            self.assertEqual(table.cursor_row, len(expected) - 1)
            self.assertIn("Comment +1", self.visible(app))
            await pilot.press("ctrl+home")
            for control in (False, True):
                for y in (0, table.header_height + table.row_count):
                    await pilot.click("#other", offset=(5, y), control=control)
                    await self.settled(app, pilot)
                    self.assertEqual(len(self.opened), 1)
                    self.assertIn("Comment +1", self.visible(app))
            await pilot.click("#other", offset=(5, table.header_height), control=True)
            await self.settled(app, pilot)
            self.assertEqual(self.opened[-1], self.server.url + "/browse/DEMO-1")
            self.assertNotIn("Comment +1", self.visible(app))
            self.assertEqual(table.cursor_row, 1)

    async def test_mouse_requires_control_in_both_areas(self):
        async with self.running() as (app, pilot):
            self.server.issues.extend([issue(3, [{"id": 1}]), issue(4)])
            await self.refresh(app, pilot)
            profile = next(self.state_dir.glob("*.json"))
            requests = len(self.server.requests)
            for area, iid in (("sprint", "3"), ("other", "4")):
                table = app.query_one("#" + area, IssueTable)
                row = next(n for n in range(table.row_count) if table._key_at(n) == iid)
                saved = profile.read_bytes()
                for times, shift, meta in ((1, False, False), (2, False, False),
                                           (1, True, False), (1, False, True)):
                    table.move_cursor(row=table.row_count - 1)
                    await pilot.click("#" + area, offset=(5, table.header_height + row),
                                      times=times, shift=shift, meta=meta)
                    await self.settled(app, pilot)
                    self.assertIs(app.focused, table)
                    self.assertEqual(table._key_at(table.cursor_row), iid)
                    self.assertIn("NEW", str(table.get_row_at(table.cursor_row)))
                    self.assertEqual(profile.read_bytes(), saved)
                    self.assertEqual(len(self.opened), 0 if area == "sprint" else 2)
                # Browser refusal on Ctrl+click must not acknowledge the shown issue.
                self.browser_ok = False
                await pilot.click("#" + area, offset=(5, table.header_height + row), control=True)
                await self.settled(app, pilot)
                self.assertEqual(profile.read_bytes(), saved)
                self.assertIn("NEW", str(table.get_row_at(table.cursor_row)))
                self.browser_ok = True
                await pilot.click("#" + area, offset=(5, table.header_height + row), control=True)
                await self.settled(app, pilot)
                self.assertEqual(self.opened[-2:], [self.server.url + "/browse/DEMO-" + iid] * 2)
                self.assertEqual(table._key_at(table.cursor_row), iid)
                self.assertNotIn("NEW", str(table.get_row_at(table.cursor_row)))
                self.assertEqual(len(self.server.requests), requests)

    async def test_delayed_control_click_cannot_acknowledge_a_repainted_row(self):
        self.server.issues = [issue(1), issue(2)]
        async with self.running() as (app, pilot):
            table = app.query_one("#other", IssueTable)
            profile = next(self.state_dir.glob("*.json"))
            # First change the clicked issue in place, then insert a NEW issue above it.
            for expected_first in ("1", "3"):
                with self.subTest(expected_first=expected_first):
                    self.assertEqual(table._key_at(0), "1")
                    held = []
                    post = table.post_message

                    def hold_click(message):
                        if isinstance(message, Click):
                            held.append(message)
                            return True
                        return post(message)

                    with patch.object(table, "post_message", side_effect=hold_click):
                        await pilot.click(table, offset=(0, table.header_height), control=True)
                    click, = held
                    if expected_first == "1":
                        self.server.issues[0]["comments"].append(comment(12))
                    else:
                        self.server.issues.append(issue(3))
                    await self.refresh(app, pilot)
                    self.assertEqual(table._key_at(0), expected_first)
                    saved = profile.read_bytes()
                    table.post_message(click)
                    await self.settled(app, pilot)
                    self.assertEqual(self.opened, [])
                    self.assertEqual(profile.read_bytes(), saved)
                    self.assertEqual(table._key_at(table.cursor_row), "1")

            await pilot.click(table, offset=(0, table.header_height), control=True)
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-3"])
            self.assertNotIn("NEW", self.visible(app))
            self.assertIn("Comment +1", self.visible(app))

    async def test_refresh_between_mouse_down_and_up_cancels_the_gesture(self):
        self.server.issues = [issue(1), issue(2)]
        async with self.running() as (app, pilot):
            table = app.query_one("#other", IssueTable)
            x, y = table.region.x + 1, table.region.y + table.header_height

            def send(event: type[MouseDown] | type[MouseUp]):
                # Pilot.click synthesizes Click; use the driver's entry point instead,
                # so the application itself constructs Click when it receives MouseUp.
                app.post_message(event(None, x, y, 0, 0, 1, shift=False, meta=False, ctrl=True))

            self.assertEqual(table._key_at(0), "1")
            send(MouseDown)
            await pilot.pause()
            self.assertIs(app.focused, table)
            self.server.issues.append(issue(3))
            await self.refresh(app, pilot)
            self.assertEqual(table._key_at(0), "3")
            profile = next(self.state_dir.glob("*.json"))
            saved = profile.read_bytes()

            send(MouseUp)
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [])
            self.assertEqual(profile.read_bytes(), saved)
            self.assertEqual(table._key_at(table.cursor_row), "1")

            send(MouseDown)
            send(MouseUp)
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-3"])
            self.assertNotIn("NEW", self.visible(app))

    async def test_enter_received_before_refresh_cannot_open_replacement_row(self):
        self.server.issues = [issue(1), issue(2)]
        async with self.running() as (app, pilot):
            table = app.query_one("#other", IssueTable)
            table.focus()
            await pilot.pause()
            self.assertEqual(table._key_at(table.cursor_row), "1")
            entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def block_table():
                entered.set()
                await release.wait()

            table.call_later(block_table)
            try:
                async with asyncio.timeout(3):
                    await entered.wait()
                    app.post_message(Key("enter", None))
                    app.call_later(received.set)
                    await received.wait()
                    self.server.issues = [issue(2)]
                    app.session.refresh()
                    while app.refreshing:
                        await asyncio.sleep(0.01)
                self.assertEqual(table._key_at(table.cursor_row), "2")
                profile = next(self.state_dir.glob("*.json"))
                saved = profile.read_bytes()
            finally:
                release.set()

            await self.settled(app, pilot)
            self.assertEqual(self.opened, [])
            self.assertEqual(profile.read_bytes(), saved)
            await pilot.press("enter")
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-2"])

    async def test_navigation_and_enter_received_together_open_the_later_row(self):
        self.server.issues = [issue(1), issue(2)]
        async with self.running() as (app, pilot):
            table = app.query_one("#other", IssueTable)
            table.focus()
            await pilot.pause()
            entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def block_table():
                entered.set()
                await release.wait()

            table.call_later(block_table)
            try:
                async with asyncio.timeout(3):
                    await entered.wait()
                    app.post_message(Key("down", None))
                    app.post_message(Key("enter", None))
                    app.call_later(received.set)
                    await received.wait()
            finally:
                release.set()

            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-2"])

    async def test_tab_cycles_only_visible_tables_with_a_retained_filter(self):
        self.epic_fixture()
        async with self.running() as (app, pilot):
            await pilot.press("/", *"task", "enter")
            for key in ("tab", "shift+tab"):
                for area in ("other", "sprint"):
                    await pilot.press(key)
                    self.assertIs(app.focused, app.query_one("#" + area, IssueTable))
            await pilot.press("e")
            for key in ("tab", "shift+tab"):
                await pilot.press(key)
                self.assertIs(app.focused, app.query_one("#epic", IssueTable))

    async def test_pending_issue_keys_are_cancelled_even_if_focus_returns(self):
        self.server.issues = [issue(1, [{"id": 1}]), issue(2), issue(3)]
        self.server.sprint_post_status = 204
        async with self.running() as (app, pilot):
            table = app.query_one("#other", IssueTable)
            sprint = app.query_one("#sprint", IssueTable)
            app.screen.set_focus(table)
            await pilot.pause()
            entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def block_table():
                entered.set()
                await release.wait()

            table.call_later(block_table)
            try:
                async with asyncio.timeout(3):
                    await entered.wait()
                    app.post_message(Key("enter", None))
                    app.post_message(Key("A", "A"))
                    app.call_later(received.set)
                    await received.wait()
                app.screen.set_focus(sprint)
                app.screen.set_focus(table)
                table.move_cursor(row=1)
            finally:
                release.set()

            await self.settled(app, pilot)
            self.assertEqual(self.opened, [])
            self.assertEqual([entry for entry in self.server.requests if entry[0] == "POST"], [])
            self.assertFalse(app.session.view.sprint_busy)

    async def test_ctrl_c_exits_from_the_overview(self):
        async with self.running() as (app, _):
            self.assertIsInstance(app.focused, IssueTable)
            app.post_message(Key("ctrl+c", None))
            async with asyncio.timeout(3):
                while app.is_running:
                    await asyncio.sleep(0.01)
        self.assertTrue(app.session.view.closed)
        self.assertEqual(self.opened, [])

    async def test_enter_and_control_click_acknowledge(self):
        async with self.running() as (app, pilot):
            self.server.issues[0]["comments"].append(comment(12))
            await self.refresh(app, pilot)
            await pilot.press("enter")
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-1"])
            self.assertNotIn("Comment", self.visible(app))
            self.assertEqual(self.notice(app), "")
            self.server.issues[1]["comments"].append(comment(21))
            await self.refresh(app, pilot)
            await pilot.click("#other", offset=(5, 1))
            await self.settled(app, pilot)
            self.assertEqual(len(self.opened), 1)
            self.assertIn("Comment +1", self.visible(app))
            await pilot.click("#other", offset=(5, 1), control=True)
            await self.settled(app, pilot)
            self.assertNotIn("Comment", self.visible(app))
            self.assertEqual(self.opened[-1], self.server.url + "/browse/DEMO-2")
            self.assertEqual(len(self.opened), 2)
            self.assertEqual(self.notice(app), "")

    async def test_multiple_sprints_move_selection_and_no_duplicate(self):
        self.server.issues[0]["fields"]["customfield_123"] = [
            {"id": 1}, "com.atlassian.Sprint@a[id=2,state=ACTIVE,name=legacy]", {"id": 3}]
        async with self.running() as (app, pilot):
            heading = str(app.query_one("#sprint-heading", Static).render())
            self.assertIn("Sprint 1 (#1)", heading)
            self.assertIn("Sprint 2 (#2)", heading)
            self.assertNotIn("Sprint 3", heading)
            self.assertEqual(self.rows(app, "sprint"), [
                ["DEMO-1", "Synthetic task 1", "In Progress", "—"],
            ])
            self.server.issues[0]["fields"]["customfield_123"] = None
            await self.refresh(app, pilot)
            self.assertEqual(len(self.rows(app, "sprint")), 0)
            self.assertEqual(len(self.rows(app, "other")), 2)
            self.assertTrue(all(len(row) == 4 for row in self.rows(app, "other")))
            self.assertNotIn("NEW", self.visible(app))
            self.assertIs(app.focused, app.query_one("#other", IssueTable))
            await pilot.press("enter")
            await self.settled(app, pilot)
            self.assertEqual(self.opened, [self.server.url + "/browse/DEMO-1"])

    async def test_selection_tracks_issue_across_status_area_move_and_removal(self):
        self.server.issues = [issue(1, [{"id": 1}]), issue(2), issue(3)]
        async with self.running() as (app, pilot):
            await pilot.press("tab")
            table = app.query_one("#other", IssueTable)
            self.assertEqual(table.get_row_at(table.cursor_row)[0].plain, "DEMO-2")
            self.server.issues[1]["fields"]["status"]["name"] = "To Do"
            self.server.issues[1]["fields"]["customfield_123"] = [{"id": 1}]
            await self.refresh(app, pilot)
            table = app.query_one("#sprint", IssueTable)
            self.assertIs(app.focused, app.query_one("#sprint", IssueTable))
            self.assertEqual(table.get_row_at(table.cursor_row)[0].plain, "DEMO-2")
            self.server.issues.pop(1)
            await self.refresh(app, pilot)
            self.assertIs(app.focused, app.query_one("#sprint", IssueTable))
            self.assertEqual(table.get_row_at(table.cursor_row)[0].plain, "DEMO-1")
            self.assertTrue(table.get_row_at(table.cursor_row)[2])

    async def test_empty_and_long_lists_selection_survives_and_nearest_on_removal(self):
        self.server.issues = []
        async with self.running() as (app, pilot):
            self.assertIn("нет задач", str(app.query_one("#other-heading", Static).render()))
            await pilot.press("up", "down", "pageup", "pagedown", "ctrl+end", "enter")
            self.assertEqual(app.query_one("#sprint", IssueTable).cursor_row, 0)
            self.assertFalse(self.opened)
            self.server.issues = [issue(i) for i in range(1, 31)]
            await self.refresh(app, pilot)
            await pilot.press("tab", "down", "down", "pagedown")
            table = app.query_one("#other", IssueTable)
            self.assertIs(app.focused, table)
            self.assertEqual(table.cursor_row, 2 + max(1, table.size.height - 2))
            await pilot.press("pageup")
            self.assertEqual(table.cursor_row, 2)
            await pilot.press("ctrl+end", "down", "pagedown")
            self.assertEqual(table.cursor_row, 29)
            await pilot.press("ctrl+home", "up", "pageup")
            self.assertEqual(table.cursor_row, 0)
            await pilot.press("pagedown")
            key = table.get_row_at(table.cursor_row)[0].plain.split()[0]
            await self.refresh(app, pilot)
            self.assertEqual(table.get_row_at(table.cursor_row)[0].plain.split()[0], key)
            self.server.issues = [i for i in self.server.issues if i["key"] != key]
            row = table.cursor_row
            await self.refresh(app, pilot)
            self.assertEqual(table.cursor_row, min(row, 28))
            self.assertFalse(self.opened)
            await pilot.press("enter")
            await self.settled(app, pilot)
            self.assertNotEqual(self.opened[-1].rsplit("/", 1)[1], key)


if __name__ == "__main__":
    unittest.main()
