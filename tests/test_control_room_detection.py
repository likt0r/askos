"""Control Room backend (`web/agentbox-web`): the detection endpoints of #20 (domain
check, harmless list, Alerts marked as seen), through the real CLI (#264).

Uses the server harness of test_control_room.py (RealCliTest): work and priv with the real
classifier and a Watchlist that gives evil.example a strong Signal, and the proxy log of work
(the Host's journal, fake_journalctl.py) with two Alerts. The tests check the answer, the files
after it and the CLI's Activity; the arguments of the calls only where nothing ran for a request
the backend refuses itself.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_control_room  # noqa: E402
from journal_writers import write_passwd  # noqa: E402
from real_cli import proxy_line, watch  # noqa: E402
from test_control_room import ACTOR, RealCliTest  # noqa: E402

HARMLESS = "etc/agentbox/harmless"
# which Alerts of work count as seen (mark-seen)
SEEN = "var/lib/agentbox/alerts-seen-work.json"


def setUpModule():
    test_control_room.setUpModule()


def tearDownModule():
    test_control_room.tearDownModule()


class DetectionTest(RealCliTest):
    def lay_out(self):
        super().lay_out()
        self.add_vms()
        self.add_classifier([watch("evil.example")])
        write_passwd(self.root)         # the proxy's user, whose lines count
        self.journal([proxy_line("work", "ALERT a.example [young]", 600),
                      proxy_line("work", "ALERT b.example [lookalike]", 300)])

    def setUp(self):
        super().setUp()
        self.login()

    def at_the_host(self, *args):
        """agentbox's own JSON answer to these arguments, as root at the Host gets it."""
        code, out, err = self.run_agentbox(*args, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def marks(self):
        """The domains of the Harmless marks, as agentbox lists them at the Host."""
        return [m["domain"] for m in self.at_the_host("harmless")]


class CheckDomainTest(DetectionTest):
    def test_answers_with_the_json_of_agentbox(self):
        report = self.get("/api/v1/watchlist/check?domain=%20Evil.Example%20")
        self.assertEqual(report, (200, self.at_the_host("check-domain", "evil.example")))
        self.assertEqual((report[1]["domain"], report[1]["strong"]), ("evil.example", True))
        self.assertEqual(self.actions(), [])

    def test_failure_is_reported(self):
        answer = self.request("GET", "/api/v1/watchlist/check?domain=a_b.example")
        self.assertError(answer, 400, "invalid_domain")
        self.assertEqual(answer[1]["error"]["detail"], "invalid domain: a_b.example")
        # agentbox's refusal, not the backend's
        self.assertEqual([argv[0] for argv in self.cli_calls()], ["check-domain"])

    def test_missing_or_option_like_domains_never_reach_agentbox(self):
        for query in ("", "?domain=", "?domain=%20%20", "?domain=--json", "?domain=a&domain=b"):
            with self.subTest(query=query):
                status, obj = self.get("/api/v1/watchlist/check" + query)
                self.assertEqual(status, 400)
                self.assertIn(obj["error"]["code"], ("invalid_domain", "invalid_query"))
        self.assertEqual(self.cli_calls(), [])


class HarmlessTest(DetectionTest):
    def test_list(self):
        self.assertEqual(self.run_agentbox("mark-harmless", "githbu.com")[0], 0)
        self.forget_activity()
        listed = self.get("/api/v1/watchlist/harmless")
        self.assertEqual(listed, (200, self.at_the_host("harmless")))
        self.assertEqual([m["domain"] for m in listed[1]], ["githbu.com"])

    def test_mark_and_unmark(self):
        status, obj, _ = self.request("PUT", "/api/v1/watchlist/harmless/Githbu.com")
        self.assertEqual((status, obj["domain"]), (200, "githbu.com"), obj)
        self.assertEqual(self.marks(), ["githbu.com"])
        status, obj, _ = self.request("DELETE", "/api/v1/watchlist/harmless/githbu.com")
        self.assertEqual((status, obj["domain"]), (200, "githbu.com"), obj)
        self.assertEqual(self.marks(), [])
        # the Control Room only silences Alerts: never with --force (checked after every test)
        self.assertEqual(self.actions(), [("mark-harmless", "ok", ACTOR), ("unmark-harmless", "ok", ACTOR)])
        self.assertIn("- v1 PUT put_harmless -> ok", self.server_log())

    def test_option_like_domains_never_reach_agentbox(self):
        for method in ("PUT", "DELETE"):
            with self.subTest(method=method):
                self.assertError(self.request(method, "/api/v1/watchlist/harmless/--force"), 400, "invalid_field")
        self.assertEqual(self.cli_calls(), [])

    def test_requires_session_and_header(self):
        self.assertError(self.request("PUT", "/api/v1/watchlist/harmless/githbu.com", header=False), 403,
                         "csrf_header_missing")
        self.cookie = None
        self.assertError(self.request("PUT", "/api/v1/watchlist/harmless/githbu.com"), 401, "unauthenticated")
        self.assertError(self.request("GET", "/api/v1/watchlist/harmless"), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])
        self.assertFalse(os.path.exists(self.path(HARMLESS)))


class MarkSeenTest(DetectionTest):
    def seen(self):
        return {a["domain"]: a["seen"] for a in self.at_the_host("alerts", "work")}

    def test_all_alerts_of_a_vm(self):
        for body in ({}, {"domain": None}, {"domain": ""}):
            with self.subTest(body=body):
                if os.path.exists(self.path(SEEN)):
                    os.remove(self.path(SEEN))
                self.assertEqual(self.seen(), {"a.example": False, "b.example": False})
                status, obj, _ = self.request("POST", "/api/v1/vms/work/alerts/seen", body)
                self.assertEqual((status, obj["vm"], obj["domain"]), (200, "work", None), obj)
                self.assertEqual(self.seen(), {"a.example": True, "b.example": True})
        self.assertEqual(self.actions(), [("mark-seen", "ok", ACTOR)] * 3)

    def test_alerts_of_one_destination(self):
        status, obj, _ = self.request("POST", "/api/v1/vms/work/alerts/seen", {"domain": "a.example"})
        self.assertEqual((status, obj["vm"], obj["domain"]), (200, "work", "a.example"), obj)
        self.assertEqual(self.seen(), {"a.example": True, "b.example": False})
        self.assertEqual(self.actions(), [("mark-seen", "ok", ACTOR)])

    def test_option_like_domain_is_rejected(self):
        self.assertError(self.request("POST", "/api/v1/vms/work/alerts/seen", {"domain": "--json"}), 400,
                         "invalid_field")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.seen(), {"a.example": False, "b.example": False})


if __name__ == "__main__":
    unittest.main()
