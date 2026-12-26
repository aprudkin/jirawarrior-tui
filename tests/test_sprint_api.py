"""Synthetic Jira HTTP boundary for the one permitted sprint write."""
import copy
import json
import unittest
from dataclasses import replace
from email.utils import formatdate
import time

import httpx

from jira_overview.core import AccountChanged, Issue, Jira, OverviewError, RateLimited, Sprint


class SprintFixture:
    def __init__(self):
        self.fields = [
            {"id": "customfield_123", "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"}},
            {"id": "customfield_456", "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-label"}},
            {"id": "customfield_789", "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"}},
        ]
        self.issue = {"id": "10001", "key": "ABC-1", "fields": {
            "issuetype": {"name": "Задача", "subtask": False}, "parent": None,
            "assignee": {"key": "me"}, "resolution": None, "status": {"name": "Open"},
            "customfield_456": None, "customfield_123": None,
        }}
        self.user = "me"
        self.other_issues = {}
        self.sprints = {7: {"id": 7, "name": "Current", "state": "active"},
                        8: {"id": 8, "name": "Other", "state": "future"},
                        9: {"id": 9, "name": "Old", "state": "closed"}}
        self.calls = []
        self.post_status = 204
        self.apply = True
        self.drop = False
        self.fail_verify = False
        self.preflight_issue_json: bytes | None = None
        self.readback_issue_json: bytes | None = None
        self.retry_after = "60"
        self.location = "https://unrelated.example/secret"

    def handle(self, request):
        self.calls.append((request.method, request.url.path, request.content))
        path = request.url.path.removeprefix("/jira")
        if path == "/rest/api/2/myself":
            return httpx.Response(200, json={"key": self.user})
        if path == "/rest/api/2/field":
            return httpx.Response(200, json=self.fields)
        issues = {"10001": self.issue, **self.other_issues}
        if path.startswith("/rest/api/2/issue/"):
            iid = path.rsplit("/", 1)[1]
            if self.fail_verify and self.posts and iid == "10001":
                return httpx.Response(503, text="secret body")
            issue = issues[iid]
            requested = request.url.params["fields"].split(",")
            if iid == "10001":
                raw = (self.readback_issue_json if requested == ["customfield_123"]
                       else self.preflight_issue_json)
                if raw is not None:
                    return httpx.Response(200, content=raw)
            return httpx.Response(200, json={**issue, "fields": {
                field: issue["fields"][field] for field in requested if field in issue["fields"]
            }})
        if request.method == "POST":
            if self.apply:
                iid = json.loads(request.content)["issues"][0]
                sid = int(path.split("/")[-2])
                issues[iid]["fields"]["customfield_123"] = [{"id": sid}]
            if self.drop:
                raise httpx.ReadError("secret URL/token/body")
            return httpx.Response(self.post_status, text="secret body", headers={
                "Retry-After": self.retry_after, "Location": self.location})
        if path.startswith("/rest/agile/1.0/sprint/"):
            return httpx.Response(200, json=self.sprints[int(path.rsplit("/", 1)[1])])
        return httpx.Response(404, text="secret body")

    @property
    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


class SprintApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = SprintFixture()
        self.jira = Jira("http://127.0.0.1/jira", "synthetic-token", allow_local_http=True)
        await self.jira.client.aclose()
        self.jira.client = httpx.AsyncClient(transport=httpx.MockTransport(self.fixture.handle),
                                           follow_redirects=False)
        self.addAsyncCleanup(self.jira.close)
        self.shown = Issue("10001", "ABC-1", "Task", "Open", (), frozenset(), frozenset())
        self.target = Sprint("7", "Current")

    async def test_adds_one_issue_using_server_schema_and_verifies_readback(self):
        self.assertTrue(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(self.fixture.posts, [
            ("POST", "/jira/rest/agile/1.0/sprint/7/issue", b'{"issues":["10001"]}')])
        self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_refuses_other_unfinished_sprints_including_legacy_values(self):
        for state in ("active", "future"):
            for value in ({"id": 8}, "Sprint@abc[id=8,state=FUTURE,name=Other]"):
                with self.subTest(state=state, value=value):
                    self.fixture.sprints[8]["state"] = state
                    self.fixture.issue["fields"]["customfield_123"] = [value]
                    with self.assertRaisesRegex(OverviewError, "другом"):
                        await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(self.fixture.posts, [])
        self.fixture.issue["fields"]["customfield_123"] = [{"id": 9}]
        self.assertTrue(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))

    async def test_epics_subtasks_missing_and_changed_identity_fail_without_post(self):
        original = copy.deepcopy(self.fixture.issue)
        for changes in ({"customfield_456": "Локализованный эпик"},
                        {"issuetype": {"name": "Подзадача", "subtask": True}},
                        {"issuetype": {"name": "Unknown"}},
                        {"parent": {"key": "ABC-2"}}):
            with self.subTest(changes=changes):
                self.fixture.issue = copy.deepcopy(original)
                self.fixture.issue["fields"].update(changes)
                with self.assertRaises(OverviewError):
                    await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.fixture.issue = copy.deepcopy(original)
        del self.fixture.issue["fields"]["customfield_123"]
        with self.assertRaises(OverviewError):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        for field, value in (("id", "10002"), ("key", "MOVED-1")):
            with self.subTest(field=field):
                self.fixture.issue = {**original, field: value}
                with self.assertRaises(OverviewError):
                    await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(self.fixture.posts, [])
        for shown in (replace(self.shown, is_epic=True), replace(self.shown, is_subtask=True),
                      replace(self.shown, tracked=False), replace(self.shown, id="../1")):
            calls = len(self.fixture.calls)
            with self.assertRaises(OverviewError):
                await self.jira.add_to_sprint(shown, self.target, "key:me")
            self.assertEqual(len(self.fixture.calls), calls)

    async def test_rejects_changed_or_unknown_issue_scope_without_post(self):
        original = self.fixture.issue["fields"].copy()
        for field, value in (
            ("assignee", {"key": "other"}), ("assignee", None), ("assignee", {}),
            ("resolution", {"id": "1"}), ("status", {"name": "VeRiFYinG"}),
            ("status", {"name": ""}), ("status", None),
        ):
            with self.subTest(field=field, value=value):
                self.fixture.issue["fields"] = {**original, field: value}
                with self.assertRaises(OverviewError):
                    await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        for field in ("assignee", "resolution", "status"):
            with self.subTest(missing=field):
                self.fixture.issue["fields"] = original.copy()
                del self.fixture.issue["fields"][field]
                with self.assertRaises(OverviewError):
                    await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(self.fixture.posts, [])

    async def test_duplicate_json_key_in_preflight_blocks_post(self):
        # A last-key-wins decoder would accept the displayed issue ID and write.
        self.fixture.preflight_issue_json = (
            b'{"id":"99999",' + json.dumps(self.fixture.issue).encode()[1:])
        with self.assertRaises(OverviewError):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(self.fixture.posts, [])

    async def test_account_changed_is_not_masked_by_changed_assignee(self):
        self.fixture.user = "other"
        self.fixture.issue["fields"]["assignee"] = {"key": "other"}
        with self.assertRaises(AccountChanged):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(self.fixture.posts, [])

    async def test_unknown_transport_outcome_reconciles_and_never_reposts_automatically(self):
        self.fixture.drop = True
        self.assertTrue(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 1)
        self.fixture.issue["fields"]["customfield_123"] = None
        self.fixture.apply = False
        with self.assertRaisesRegex(OverviewError, "не подтвердила"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(len(self.fixture.posts), 2)

    async def test_accepted_is_confirmed_by_membership_and_not_reposted(self):
        self.fixture.post_status = 202
        self.assertTrue(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_accepted_without_target_membership_is_not_success(self):
        self.fixture.post_status = 202
        self.fixture.apply = False
        self.fixture.issue["fields"]["customfield_123"] = [{"id": 9}]
        with self.assertRaisesRegex(OverviewError, "не подтвердила"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_delayed_membership_blocks_retries_and_other_writes_until_positive_read(self):
        other = copy.deepcopy(self.fixture.issue)
        other.update(id="10002", key="ABC-2")
        self.fixture.other_issues["10002"] = other
        second = replace(self.shown, id="10002", key="ABC-2")
        for code, drop in ((202, False), (204, True), (408, False), (503, False)):
            with self.subTest(code=code, drop=drop):
                self.fixture.post_status = code
                self.fixture.drop = drop
                self.fixture.apply = False
                self.fixture.issue["fields"]["customfield_123"] = None
                before = len(self.fixture.posts)
                with self.assertRaisesRegex(OverviewError, "не подтвердила"):
                    await self.jira.add_to_sprint(self.shown, self.target, "key:me")
                for issue in (self.shown, second):
                    with self.assertRaisesRegex(OverviewError, "предыдущего"):
                        await self.jira.add_to_sprint(issue, self.target, "key:me")
                self.fixture.issue["fields"]["customfield_123"] = [{"id": 7}]
                self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
                self.assertEqual(len(self.fixture.posts), before + 1)

    async def test_reconciliation_requires_only_unambiguous_sprint_metadata(self):
        self.fixture.fail_verify = True
        with self.assertRaisesRegex(OverviewError, "неизвестен"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.fixture.fail_verify = False
        sprint = self.fixture.fields[0]
        self.fixture.fields = [sprint, sprint]
        with self.assertRaisesRegex(OverviewError, "предыдущего"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.fixture.fields = [sprint]
        self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_duplicate_json_key_in_readback_cannot_confirm_membership(self):
        other = copy.deepcopy(self.fixture.issue)
        other.update(id="10002", key="ABC-2")
        self.fixture.other_issues["10002"] = other
        second = replace(self.shown, id="10002", key="ABC-2")
        self.fixture.post_status = 202
        self.fixture.readback_issue_json = (
            b'{"id":"10001","fields":{"customfield_123":null,"customfield_123":[{"id":7}]}}'
        )

        with self.assertRaisesRegex(OverviewError, "неизвестен"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(len(self.fixture.posts), 1)
        with self.assertRaisesRegex(OverviewError, "предыдущего"):
            await self.jira.add_to_sprint(second, self.target, "key:me")
        self.assertEqual(len(self.fixture.posts), 1)

        self.fixture.readback_issue_json = None
        self.assertTrue(await self.jira.add_to_sprint(second, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 2)

    async def test_failed_verification_is_unknown_and_next_action_reads_before_post(self):
        self.fixture.fail_verify = True
        with self.assertRaisesRegex(OverviewError, "неизвестен"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.fixture.fail_verify = False
        self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_denial_redirect_and_server_failure_are_safe_and_not_blindly_retried(self):
        self.fixture.apply = False
        for code in (400, 401, 403, 302, 503):
            with self.subTest(code=code):
                self.fixture.post_status = code
                before = len(self.fixture.posts)
                with self.assertRaises(OverviewError) as raised:
                    await self.jira.add_to_sprint(self.shown, self.target, "key:me")
                self.assertEqual(len(self.fixture.posts), before + 1)
                for secret in ("secret", "http", "unrelated"):
                    self.assertNotIn(secret, str(raised.exception))
                self.assertFalse(any("unrelated" in path for _, path, _ in self.fixture.calls))
                if code in (302, 503):
                    # Either response can follow a committed write.
                    self.fixture.issue["fields"]["customfield_123"] = [{"id": 7}]
                    self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
                    self.assertEqual(len(self.fixture.posts), before + 1)
                    self.fixture.issue["fields"]["customfield_123"] = None
        self.fixture.apply = True
        self.fixture.post_status = 204
        self.assertTrue(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))

    async def test_closed_changed_or_invalid_target_has_no_write(self):
        for target in (Sprint("7", "Renamed"), Sprint("8", "Other"), Sprint("../7", "Current")):
            with self.subTest(target=target), self.assertRaises(OverviewError):
                await self.jira.add_to_sprint(self.shown, target, "key:me")
        self.fixture.sprints[7]["state"] = "closed"
        with self.assertRaises(OverviewError):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(self.fixture.posts, [])

    async def test_post_retry_after_http_date_throttles_subsequent_reads(self):
        self.fixture.apply = False
        self.fixture.post_status = 429
        self.fixture.retry_after = formatdate(time.time() + 120, usegmt=True)
        with self.assertRaises(RateLimited) as raised:
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertGreater(raised.exception.seconds, 115)
        calls = len(self.fixture.calls)
        with self.assertRaises(RateLimited):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        self.assertEqual(len(self.fixture.calls), calls)

    async def test_unverified_accepted_write_blocks_other_writes_until_stable_id_readback(self):
        other = copy.deepcopy(self.fixture.issue)
        other.update(id="10002", key="ABC-2")
        self.fixture.other_issues["10002"] = other
        second = replace(self.shown, id="10002", key="ABC-2")
        other_target = Sprint("8", "Other")
        self.fixture.sprints[8]["state"] = "active"
        self.fixture.post_status = 202
        self.fixture.fail_verify = True
        with self.assertRaisesRegex(OverviewError, "неизвестен"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        with self.assertRaisesRegex(OverviewError, "предыдущего"):
            await self.jira.add_to_sprint(second, other_target, "key:me")
        self.assertEqual(len(self.fixture.posts), 1)

        self.fixture.fail_verify = False
        self.fixture.issue["id"] = "99999"
        with self.assertRaisesRegex(OverviewError, "предыдущего"):
            await self.jira.add_to_sprint(second, other_target, "key:me")
        self.assertEqual(len(self.fixture.posts), 1)

        self.fixture.issue.update(id="10001", key="MOVED-1")
        self.fixture.issue["fields"].update(
            issuetype={"subtask": True}, assignee={"key": "other"},
            resolution={"id": "1"}, status={"name": "Verifying"},
        )
        self.fixture.sprints[7]["state"] = "closed"
        self.fixture.post_status = 204
        calls = len(self.fixture.calls)
        self.assertTrue(await self.jira.add_to_sprint(second, other_target, "key:me"))
        trace = [(method, path) for method, path, _ in self.fixture.calls[calls:]]
        self.assertLess(trace.index(("GET", "/jira/rest/api/2/issue/10001")),
                        trace.index(("POST", "/jira/rest/agile/1.0/sprint/8/issue")))
        self.assertFalse(await self.jira.add_to_sprint(second, other_target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 2)

    async def test_unverified_a_is_reconciled_before_any_write_to_b(self):
        other = copy.deepcopy(self.fixture.issue)
        other.update(id="10002", key="ABC-2")
        self.fixture.other_issues["10002"] = other
        second = replace(self.shown, id="10002", key="ABC-2")
        self.fixture.fail_verify = True
        with self.assertRaisesRegex(OverviewError, "неизвестен"):
            await self.jira.add_to_sprint(self.shown, self.target, "key:me")
        with self.assertRaisesRegex(OverviewError, "предыдущего"):
            await self.jira.add_to_sprint(second, self.target, "key:me")
        self.assertEqual(len(self.fixture.posts), 1)
        self.fixture.fail_verify = False
        self.assertTrue(await self.jira.add_to_sprint(second, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 2)
        self.assertFalse(await self.jira.add_to_sprint(self.shown, self.target, "key:me"))
        self.assertEqual(len(self.fixture.posts), 2)


if __name__ == "__main__":
    unittest.main()
