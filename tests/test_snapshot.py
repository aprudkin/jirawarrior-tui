"""Snapshot validation and bounded comment reads, using deterministic HTTP gates."""

import asyncio
import json
import time
import unittest
from unittest.mock import patch

import httpx
from support.jira import TOKEN, comment, issue

from jira_overview.core import Jira, OverviewError, RateLimited, _sprint_ids
from jira_overview.session import ReviewSession


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.items = [issue(i, [{"id": 1}]) for i in range(1, 9)]
        self.raw_search_json = None
        self.metadata = {"id": 1, "name": "Sprint 1", "state": "active"}
        self.sprint_reads = 0
        self.jira = Jira("https://jira.example.invalid", TOKEN)
        await self.jira.client.aclose()
        self.jira.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.addAsyncCleanup(self.jira.close)

    async def handle(self, request):
        path = request.url.path
        if path.endswith("/myself"):
            data = {"key": "me", "displayName": "Synthetic User"}
        elif path.endswith("/field"):
            data = [{"id": field, "schema": {"custom": "com.pyxis.greenhopper.jira:" + kind}}
                    for field, kind in (("customfield_123", "gh-sprint"),
                                        ("customfield_456", "gh-epic-label"),
                                        ("customfield_789", "gh-epic-link"))]
        elif path.endswith("/search"):
            if self.raw_search_json is not None:
                return httpx.Response(200, content=self.raw_search_json)
            data = {"issues": self.items, "startAt": 0, "total": len(self.items)}
        elif "/sprint/" in path:
            self.sprint_reads += 1
            data = self.metadata
        elif path.endswith("/comment"):
            return await self.comment_page(request)
        else:
            self.fail(f"Unexpected HTTP request: {request.method} {path}")
        return httpx.Response(200, json=data)

    async def comment_page(self, request):
        iid = request.url.path.split("/")[-2]
        start = int(request.url.params["startAt"])
        return httpx.Response(200, json={"comments": [comment(int(iid) * 10 + start)],
                                        "startAt": start, "total": 2})

    def test_sprint_ids_reject_incompatible_values_for_both_read_and_write_paths(self):
        self.assertEqual(_sprint_ids(None), [])
        self.assertEqual(_sprint_ids([{"id": 1}, {"id": "2"}, "Sprint[id=3,state=active]"]),
                         ["1", "2", "3"])
        for values in ({"id": 1}, [True], [{"id": True}], [{"id": 1.5}],
                       [{"id": "../1"}], [{"id": "١"}], ["Sprint[state=active]"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                _sprint_ids(values)

    def test_concurrent_rate_limits_cannot_shorten_an_existing_retry_after(self):
        with self.assertRaises(RateLimited):
            self.jira._rate_limit(httpx.Response(429, headers={"Retry-After": "60"}))
        deadline = self.jira.retry_at
        with self.assertRaises(RateLimited):
            self.jira._rate_limit(httpx.Response(429, headers={"Retry-After": "1"}))
        self.assertGreaterEqual(self.jira.retry_at, deadline)

    async def test_sprint_formats_share_validation_and_cache_only_within_one_snapshot(self):
        self.items[1]["fields"]["customfield_123"] = [
            "com.atlassian.Sprint@a[id=1,state=ACTIVE,name=legacy]", {"id": "1"}]
        for expected_reads in (1, 2):
            snapshot = await self.jira.snapshot()
            self.assertEqual(self.sprint_reads, expected_reads)
            self.assertEqual(len(snapshot.active_sprints), 1)
            self.assertTrue(all(i.sprints == ("Sprint 1 (#1)",) for i in snapshot.issues))
            self.assertTrue(all(len(i.comments) == 2 for i in snapshot.issues))

    async def test_incompatible_metadata_never_publishes_or_ingests_a_new_snapshot(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temporary:
            session = ReviewSession(self.jira, Path(temporary), 3600, lambda _: asyncio.sleep(0, True))
            self.addAsyncCleanup(session.aclose)
            await session.start()
            # The shared HTTP fixture is instant; use the session's completion handle, not a sleep.
            task = session._refresh_task
            assert task is not None
            await task
            accepted = session.view.snapshot
            saved = next(Path(temporary).glob("*.json"))
            before = saved.read_bytes()
            for metadata in ({"id": 999, "name": "Wrong sprint", "state": "active"},
                             {"id": 1, "state": "closed"},
                             {"id": 1, "name": "Sprint", "state": "unknown"},
                             {"id": True, "name": "Sprint", "state": "active"}):
                with self.subTest(metadata=metadata):
                    self.metadata = metadata
                    session.refresh()
                    task = session._refresh_task
                    assert task is not None
                    await task
                    self.assertIs(session.view.snapshot, accepted)
                    self.assertIsNotNone(session.view.refresh_error)
                    self.assertEqual(saved.read_bytes(), before)
                    with self.assertRaises(OverviewError):
                        await self.jira._sprint_state("1")

    async def test_duplicate_json_key_preserves_last_good_snapshot_and_history(self):
        import tempfile
        from pathlib import Path

        temporary = self.enterContext(tempfile.TemporaryDirectory())
        state_dir = Path(temporary)
        self.items = [issue(1)]
        session = ReviewSession(self.jira, state_dir, 3600, lambda _: asyncio.sleep(0, True))
        self.addAsyncCleanup(session.aclose)
        await session.start()
        task = session._refresh_task
        assert task is not None
        await task
        accepted = session.view.snapshot
        self.assertIsNotNone(accepted)
        saved = next(state_dir.glob("*.json"))
        before = saved.read_bytes()

        # The second value is a valid page that would put a new issue into history.
        page = {"issues": [issue(2)], "startAt": 0, "total": 1}
        self.raw_search_json = b'{"issues":[],' + json.dumps(page).encode()[1:]
        session.refresh()
        task = session._refresh_task
        assert task is not None
        await task

        self.assertIs(session.view.snapshot, accepted)
        self.assertIn("некорректный JSON", session.view.refresh_error or "")
        self.assertEqual(saved.read_bytes(), before)

    async def test_excessively_nested_response_is_a_safe_load_error(self):
        nested = httpx.Response(200, content=b"[" * 20_000 + b"]" * 20_000)
        with (patch.object(self.jira.client, "get", return_value=nested),
              self.assertRaisesRegex(OverviewError, "некорректный JSON")):
            await self.jira.snapshot()

    async def test_author_uses_strongest_common_identifier_across_pages(self):
        self.items = [issue(1)]
        original = self.jira.get

        async def get(path, params=None):
            if path.endswith("/myself"):
                return {"key": "me", "name": "login", "displayName": "Me"}
            if path.endswith("/comment"):
                authors = [{"name": "login"}, {"key": "other", "name": "login"},
                           {"key": "me", "name": "old-login"}]
                assert params is not None
                start = params["startAt"]
                return {"comments": [{**comment(start), "author": authors[start]}],
                        "startAt": start, "total": len(authors)}
            return await original(path, params)

        with patch.object(self.jira, "get", get):
            snapshot = await self.jira.snapshot()
        self.assertEqual(snapshot.user_id, "key:me")
        self.assertEqual(snapshot.issues[0].comments, {"0", "1", "2"})
        self.assertEqual(snapshot.issues[0].foreign_comments, {"1"})

    async def test_bad_first_comment_stops_before_requesting_another_page(self):
        self.items = [issue(1)]
        starts = []

        async def malformed(request):
            start = int(request.url.params["startAt"])
            starts.append(start)
            return httpx.Response(200, json={"comments": [{"id": str(start)}],
                                             "startAt": start, "total": 2})

        with patch.object(self, "comment_page", malformed), self.assertRaises(OverviewError):
            await self.jira.snapshot()
        self.assertEqual(starts, [0])

    async def test_context_and_sprints_share_bounded_deduplicated_loading(self):
        self.items = [issue(i, [{"id": i}], parent=f"DEMO-{100+i}") for i in range(1, 7)]
        self.items.append(issue(7, [{"id": 1}], parent="DEMO-101"))
        original = self.jira.get
        requested = set()
        active = 0
        peak = {}
        gates = {phase: asyncio.Event() for phase in ("parent", "epic", "sprint")}

        async def get(path, params=None):
            nonlocal active
            if "/sprint/" in path:
                phase = "sprint"
                sid = int(path.rsplit("/", 1)[1])
                data = {"id": sid, "name": f"Sprint {sid}", "state": "active"}
            elif "/issue/DEMO-" in path:
                iid = int(path.rsplit("-", 1)[1])
                phase = "parent" if iid < 200 else "epic"
                data = issue(iid, epic=True) if iid >= 200 else issue(iid, epic_key=f"DEMO-{iid+100}")
            else:
                return await original(path, params)
            self.assertNotIn(path, requested)
            requested.add(path)
            active += 1
            peak[phase] = max(active, peak.get(phase, 0))
            if active == 4:
                gates[phase].set()
            try:
                await gates[phase].wait()
                await asyncio.sleep(0)
                return data
            finally:
                active -= 1

        with patch.object(self.jira, "get", get):
            snapshot = await asyncio.wait_for(self.jira.snapshot(), 3)
        self.assertEqual(peak, {"parent": 4, "epic": 4, "sprint": 4})
        self.assertEqual(len(snapshot.active_sprints), 6)
        self.assertEqual({i.key for i in snapshot.issues if not i.tracked},
                         {f"DEMO-{n+i}" for n in (100, 200) for i in range(1, 7)})

    async def test_comment_reads_overlap_with_a_fixed_bound_and_sequential_pages(self):
        entered, release = asyncio.Event(), asyncio.Event()
        active = set()
        peak = 0
        starts = {}
        original = self.comment_page

        async def gated(request):
            nonlocal peak
            iid = request.url.path.split("/")[-2]
            start = int(request.url.params["startAt"])
            self.assertNotIn(iid, active)
            self.assertEqual(start, len(starts.setdefault(iid, [])))
            starts[iid].append(start)
            active.add(iid)
            peak = max(peak, len(active))
            if len(active) == 4:
                entered.set()
            try:
                await release.wait()
                return await original(request)
            finally:
                active.remove(iid)

        with patch.object(self, "comment_page", gated):
            task = asyncio.create_task(self.jira.snapshot())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual(len(starts), 4)
                release.set()
                snapshot = await task
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(peak, 4)
        self.assertFalse(active)
        self.assertEqual(starts, {str(i): [0, 1] for i in range(1, 9)})
        self.assertEqual(len(snapshot.issues), 8)

    async def test_one_failed_comment_read_cancels_siblings_and_preserves_rate_limit(self):
        entered = asyncio.Event()
        active = set()
        cancelled = set()

        async def failing(request):
            iid = request.url.path.split("/")[-2]
            active.add(iid)
            if len(active) == 4:
                entered.set()
            try:
                await entered.wait()
                if iid == "1":
                    return httpx.Response(429, headers={"Retry-After": "60"})
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.add(iid)
                raise
            finally:
                active.remove(iid)

        with patch.object(self, "comment_page", failing), self.assertRaises(RateLimited):
            await asyncio.wait_for(self.jira.snapshot(), 2)
        self.assertFalse(active)
        self.assertEqual(cancelled, {"2", "3", "4"})
        self.assertGreater(self.jira.retry_at, time.monotonic())
        with self.assertRaises(RateLimited):
            await self.jira.snapshot()

    async def test_cancelled_snapshot_joins_all_comment_workers(self):
        entered = asyncio.Event()
        active = set()

        async def gated(request):
            iid = request.url.path.split("/")[-2]
            active.add(iid)
            if len(active) == 4:
                entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                active.remove(iid)

        with patch.object(self, "comment_page", gated):
            task = asyncio.create_task(self.jira.snapshot())
            try:
                await asyncio.wait_for(entered.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertFalse(active)


if __name__ == "__main__":
    unittest.main()
