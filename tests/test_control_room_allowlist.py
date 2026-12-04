"""Control Room backend (`web/agentbox-web`): the Allowlist endpoints of #14, through the real CLI
(test_control_room.RealCliTest: bin/agentbox under AGENTBOX_ROOT, called as the Control Room's
sudo rule calls it, with the real classifier and a Watchlist naming evil.example). The tests check
the answer, the Allowlist after it (allowlist.json), and the CLI's Activity with its actor; the
arguments of the calls only where they are the contract: never --force (ADR 0009), and nothing
run for a refused request.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_control_room  # noqa: E402
from journal_writers import proxy, write_passwd  # noqa: E402
from test_control_room import RealCliTest  # noqa: E402

# the throwaway certificate and password of the harness
setUpModule = test_control_room.setUpModule
tearDownModule = test_control_room.tearDownModule

ALLOWLIST, FORBIDS, WATCHLIST = "etc/agentbox/allowlist.json", "etc/agentbox/forbids.json", "etc/agentbox/watchlist.json"
SETTINGS = "etc/agentbox/settings.json"
# who the CLI records as the actor of a request of these tests (no User-Agent)
ACTOR = "unknown device (127.0.0.1)"
SECONDS = {"15min": 900, "1h": 3600, "8h": 8 * 3600, "7d": 7 * 86400}
STRONG = ("evil.example has strong Signals (exfil), which block it whatever the Allowlist says, also with --force. "
          "Lift the Signal on the Host instead: ")


def entry(domain, scope, expires=None, note="", added=1793700000, added_by="migration"):
    """An Allowlist entry (also the shape of a Forbid) as allowlist.json stores it."""
    return {"domain": domain, "scope": scope, "expires": expires, "note": note, "added": added,
            "added_by": added_by}


def proxy_line(vm, message, age):
    """A line of a VM's proxy log in the journal, age seconds old, written by the proxy's user."""
    return {"__REALTIME_TIMESTAMP": str(int((time.time() - age) * 10**6)), "__CURSOR": f"c{vm}{age}",
            "SYSLOG_IDENTIFIER": f"agentbox-proxy-{vm}", "MESSAGE": f"[{vm}] {message}", **proxy(vm)}


class AllowlistTest(RealCliTest):
    """work and priv; the real classifier, whose Watchlist gives evil.example a strong Signal."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()
        self.add_classifier([{"domain": "evil.example", "category": "exfil", "source": "", "note": "",
                              "added": 1793700000, "added_by": "bewr"}])

    def setUp(self):
        super().setUp()
        self.login()

    def store(self, *entries):
        self.write(ALLOWLIST, json.dumps({"entries": list(entries)}))

    def stored(self):
        """The entries of allowlist.json; none without it."""
        if not os.path.exists(self.path(ALLOWLIST)):
            return []
        return json.loads(self.read(ALLOWLIST))["entries"]

    def one(self, domain, scope):
        [e] = [e for e in self.stored() if e["domain"] == domain and e["scope"] == scope]
        return e

    def allow(self, body):
        return self.request("POST", "/api/v1/allowlist", body)[:2]

    def assertAbout(self, expires, seconds):
        """A temporary entry's end, seconds from now."""
        self.assertAlmostEqual(expires, time.time() + seconds, delta=60)

    def assertNeverForced(self):
        """No call the Control Room made carried --force (ADR 0009): that is the CLI's at the Host."""
        for argv in self.cli_calls():
            self.assertFalse(any(a == "--force" or a.startswith("--force=") for a in argv), argv)


class ListTest(AllowlistTest):
    def setUp(self):
        super().setUp()
        self.now = int(time.time())
        self.store(entry("github.com", "all"),
                   entry("docs.rs", "priv", expires=self.now + 3600, note="Rust", added_by="Firefox/Linux (192.0.2.23)"),
                   entry("pypi.org", "work"))
        # uses in the last 24 hours, from the proxies' logs
        write_passwd(self.root)
        self.journal([proxy_line("work", "ALLOWED api.github.com (allowlist github.com all)", 600),
                      proxy_line("priv", "ALLOWED github.com (allowlist github.com all)", 500),
                      proxy_line("priv", "ALLOWED docs.rs (allowlist docs.rs priv)", 400)])

    def rows(self, query=""):
        status, rows = self.get("/api/v1/allowlist" + query)
        self.assertEqual(status, 200, rows)
        return rows

    def test_every_entry(self):
        rows = self.rows()
        # agentbox's own answer, unchanged
        code, out, err = self.run_agentbox("allowlist", "--json")
        self.assertEqual(code, 0, err)
        cli = json.loads(out)
        for r in (*rows, *cli):
            if r["remaining"] is not None:
                self.assertAlmostEqual(r.pop("remaining"), 3600, delta=60)
        self.assertEqual(rows, cli)
        self.assertEqual([(r["domain"], r["scope"], r["uses_24h"]) for r in rows],
                         [("github.com", "all", 2), ("docs.rs", "priv", 1), ("pypi.org", "work", 0)])
        self.assertEqual({k: rows[1][k] for k in ("expires", "note", "added_by", "expired", "regex", "refused")},
                         {"expires": self.now + 3600, "note": "Rust", "added_by": "Firefox/Linux (192.0.2.23)",
                          "expired": False, "regex": None, "refused": None})
        # reading records nothing
        self.assertEqual(self.actions(), [])

    def test_filter_by_vm_or_all(self):
        self.assertEqual([r["domain"] for r in self.rows("?vm=priv")], ["github.com", "docs.rs"])
        self.assertEqual([r["domain"] for r in self.rows("?vm=all")], ["github.com"])
        self.assertEqual([r["domain"] for r in self.rows("?vm=")], ["github.com", "docs.rs", "pypi.org"])

    def test_a_vm_agentbox_does_not_know(self):
        answer = self.request("GET", "/api/v1/allowlist?vm=lab")
        self.assertError(answer, 404, "vm_not_found")
        self.assertEqual(answer[1]["error"]["detail"], "No such VM: lab")

    def test_odd_filters_never_reach_agentbox(self):
        for query, status in (("vm=--force", 404), ("vm=Priv", 404), ("vm=a", 404), ("vm=priv&vm=work", 400)):
            with self.subTest(query=query):
                self.assertEqual(self.get(f"/api/v1/allowlist?{query}")[0], status)
        self.assertEqual(self.cli_calls(), [])

    def test_needs_a_session(self):
        self.cookie = None
        self.assertError(self.request("GET", "/api/v1/allowlist"), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])


class AllowTest(AllowlistTest):
    def test_permanent_by_default(self):
        status, answer = self.allow({"scope": "work", "domain": " Example.org "})
        self.assertEqual(status, 201, answer)
        added = self.one("example.org", "work")
        self.assertAlmostEqual(added["added"], time.time(), delta=60)
        self.assertEqual(added, entry("example.org", "work", added=added["added"], added_by=ACTOR))
        self.assertEqual(answer, {**added, "regex": None, "forbids_lifted": [], "forbidden_for": [],
                                  "message": "work: example.org allowed"})
        self.assertEqual(self.actions(), [("allow", "ok", ACTOR)])

    def test_for_all_vms_with_duration_and_note(self):
        status, answer = self.allow({"scope": "all", "domain": "example.org", "duration": "8h", "note": "Doku"})
        self.assertEqual(status, 201, answer)
        self.assertAbout(answer["expires"], SECONDS["8h"])
        self.assertEqual((self.one("example.org", "all")["expires"], self.one("example.org", "all")["note"]),
                         (answer["expires"], "Doku"))
        # permanent widens it; an empty note clears it
        self.assertEqual(self.allow({"scope": "all", "domain": "example.org", "duration": "permanent", "note": ""})[0],
                         201)
        self.assertEqual(self.stored(), [{**self.one("example.org", "all"), "expires": None, "note": ""}])
        self.assertEqual(self.actions(), [("allow", "ok", ACTOR)] * 2)

    def test_a_blocked_domain_with_a_duration_or_the_default(self):
        for duration in ("15min", "1h", "8h", "7d"):
            with self.subTest(duration=duration):
                domain = f"blocked-{duration}.example"
                self.assertEqual(self.allow({"scope": "priv", "domain": domain, "duration": duration})[0], 201)
                self.assertAbout(self.one(domain, "priv")["expires"], SECONDS[duration])
        # default: the Setting temporary_entry_default
        self.write(SETTINGS, '{"temporary_entry_default": "15min"}')
        self.assertEqual(self.allow({"scope": "priv", "domain": "blocked.example", "duration": "default"})[0], 201)
        self.assertAbout(self.one("blocked.example", "priv")["expires"], SECONDS["15min"])

    def test_the_vms_whose_forbid_still_wins_are_passed_on(self):
        # ADR 0024: the add dialog names them
        self.write(FORBIDS, json.dumps({"entries": [entry("docs.rs", "work")]}))
        status, answer = self.allow({"scope": "all", "domain": "docs.rs"})
        self.assertEqual(status, 201, answer)
        self.assertEqual((answer["forbids_lifted"], answer["forbidden_for"]), ([], [{"vm": "work", "domain": "docs.rs"}]))
        self.assertEqual(self.one("docs.rs", "all")["expires"], None)
        self.assertEqual(json.loads(self.read(FORBIDS))["entries"], [entry("docs.rs", "work")])

    def test_strong_signals_are_refused_with_the_explanation(self):
        answer = self.request("POST", "/api/v1/allowlist", {"scope": "priv", "domain": "evil.example",
                                                            "duration": "1h"})
        self.assertError(answer, 409, "domain_suspicious")
        self.assertTrue(answer[1]["error"]["detail"].startswith(STRONG), answer[1])
        self.assertIn("agentbox check-domain evil.example", answer[1]["error"]["detail"])
        self.assertEqual(self.stored(), [])
        # and an entry it has already (stored before its Signal came) is neither extended nor made permanent
        later = int(time.time()) + 600
        self.store(entry("evil.example", "priv", expires=later))
        for path, body in (("extend", {"duration": "1h"}), ("make-permanent", {})):
            with self.subTest(path=path):
                answer = self.request("POST", f"/api/v1/allowlist/priv/evil.example/{path}", body)
                self.assertError(answer, 409, "domain_suspicious")
                self.assertTrue(answer[1]["error"]["detail"].startswith(STRONG), answer[1])
        self.assertEqual(self.stored(), [entry("evil.example", "priv", expires=later)])
        self.assertEqual(self.actions(), [("allow", "failed", ACTOR), ("extend", "failed", ACTOR),
                                          ("make-permanent", "failed", ACTOR)])
        self.assertNeverForced()

    def test_while_the_watchlist_cannot_be_read_nothing_is_allowed(self):
        # only --force would store it unchecked, which only the CLI at the Host passes
        self.write(WATCHLIST, "kaputt")
        answer = self.request("POST", "/api/v1/allowlist", {"scope": "priv", "domain": "docs.rs", "force": True})
        self.assertError(answer, 409, "watchlist_unreadable")
        self.store(entry("docs.rs", "priv", expires=int(time.time()) + 600))
        before = self.stored()
        for path, body in (("extend", {"duration": "1h", "force": True}), ("make-permanent", {"force": True})):
            with self.subTest(path=path):
                self.assertError(self.request("POST", f"/api/v1/allowlist/priv/docs.rs/{path}", body), 409,
                                 "watchlist_unreadable")
        self.assertEqual(self.stored(), before)
        self.assertNeverForced()

    def test_never_forced(self):
        for i, body in enumerate(({"force": True}, {"--force": True}, {"note": "--force"}, {"note": " --force"},
                                  {"options": ["--force"]})):
            with self.subTest(body=body):
                status, answer = self.allow({"scope": "priv", "domain": f"d{i}.example", **body})
                # agentbox refuses --force from the Control Room (control_room_refused): it got none
                self.assertEqual(status, 201, answer)
        self.assertEqual([e["note"] for e in self.stored()], ["", "", "--force", "--force", ""])
        self.store(entry("docs.rs", "priv", expires=int(time.time()) + 600))
        for method, path, body, status in (
                ("POST", "/api/v1/allowlist/priv/docs.rs/extend", {"duration": "1h", "force": True}, 200),
                ("POST", "/api/v1/allowlist/priv/docs.rs/make-permanent", {"force": True}, 200),
                ("PUT", "/api/v1/allowlist/priv/docs.rs/note", {"note": "--force"}, 200),
                # the pattern is the value of --regex, never an option
                ("POST", "/api/v1/allowlist/priv/regex/make-permanent?regex=--force", {"force": True}, 404)):
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, body)[0], status)
        self.assertEqual(self.one("docs.rs", "priv"), entry("docs.rs", "priv", note="--force"))
        self.assertEqual(len(self.cli_calls()), 9)
        self.assertEqual([a for a, _, _ in self.actions()],
                         ["allow"] * 5 + ["extend", "make-permanent", "set-note", "make-permanent"])
        self.assertNeverForced()

    def test_odd_values_are_rejected_not_converted(self):
        for body in ({"domain": "--force"}, {"domain": "-x.example"}, {}, {"domain": ["a.example"]},
                     {"domain": "a.example", "duration": "2h"}, {"domain": "a.example", "duration": 3600},
                     {"domain": "a.example", "duration": ["1h"]}, {"domain": "a.example", "duration": True},
                     {"domain": "a.example", "note": 5}, {"domain": "a.example", "note": ["x"]}):
            with self.subTest(body=body):
                self.assertError(self.request("POST", "/api/v1/allowlist", {"scope": "priv", **body}), 400,
                                 "invalid_field")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.stored(), [])


class ChangeTest(AllowlistTest):
    def test_extend(self):
        soon = int(time.time()) + 600
        self.store(entry("docs.rs", "priv", expires=soon, note="Rust"))
        status, answer = self.request("POST", "/api/v1/allowlist/priv/docs.rs/extend", {"duration": "1h"})[:2]
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.stored(), [entry("docs.rs", "priv", expires=soon + 3600, note="Rust")])
        self.assertEqual((answer["domain"], answer["scope"], answer["expires"]), ("docs.rs", "priv", soon + 3600))
        self.assertEqual(self.actions(), [("extend", "ok", ACTOR)])

    def test_agentbox_refusing_a_change_is_passed_on(self):
        self.store(entry("docs.rs", "priv"))
        for method, path, body, status, code in (
                ("POST", "/api/v1/allowlist/priv/docs.rs/extend", {"duration": "1h"}, 409, "allowlist_entry_permanent"),
                ("POST", "/api/v1/allowlist/work/docs.rs/extend", {"duration": "1h"}, 404, "allowlist_entry_not_found"),
                ("PUT", "/api/v1/allowlist/all/docs.rs/note", {"note": "x"}, 404, "allowlist_entry_not_found"),
                ("POST", "/api/v1/allowlist/lab/docs.rs/make-permanent", {}, 404, "vm_not_found")):
            with self.subTest(path=path):
                self.assertError(self.request(method, path, body), status, code)
        self.assertEqual(self.stored(), [entry("docs.rs", "priv")])

    def test_extend_needs_a_duration(self):
        self.store(entry("docs.rs", "priv", expires=int(time.time()) + 600))
        before = self.stored()
        for duration in (None, "permanent", "default", "1d"):
            with self.subTest(duration=duration):
                self.assertError(self.request("POST", "/api/v1/allowlist/priv/docs.rs/extend", {"duration": duration}),
                                 400, "invalid_field")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.stored(), before)

    def test_make_permanent_and_remove(self):
        self.store(entry("docs.rs", "all", expires=int(time.time()) + 600), entry("docs.rs", "priv"))
        status, answer = self.request("POST", "/api/v1/allowlist/all/docs.rs/make-permanent", {})[:2]
        self.assertEqual((status, answer["expires"]), (200, None), answer)
        self.assertEqual(self.one("docs.rs", "all")["expires"], None)
        status, answer = self.request("DELETE", "/api/v1/allowlist/priv/docs.rs")[:2]
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"scope": "priv", "domain": "docs.rs", "regex": None, "removed": True,
                                  "message": "priv: docs.rs removed"})
        # the entry of that scope only
        self.assertEqual(self.stored(), [entry("docs.rs", "all")])
        self.assertEqual(self.actions(), [("make-permanent", "ok", ACTOR), ("disallow", "ok", ACTOR)])

    def test_set_note(self):
        self.store(entry("docs.rs", "priv", note="alt"))
        self.assertEqual(self.request("PUT", "/api/v1/allowlist/priv/docs.rs/note", {"note": "Rust-Doku"})[0], 200)
        self.assertEqual(self.one("docs.rs", "priv")["note"], "Rust-Doku")
        self.assertEqual(self.request("PUT", "/api/v1/allowlist/priv/docs.rs/note", {"note": ""})[0], 200)
        self.assertEqual(self.one("docs.rs", "priv")["note"], "")
        self.assertError(self.request("PUT", "/api/v1/allowlist/priv/docs.rs/note", {}), 400, "invalid_field")
        self.assertEqual(self.actions(), [("set-note", "ok", ACTOR)] * 2)
        self.assertEqual(len(self.cli_calls()), 2)

    def test_changes_need_a_session_and_the_header(self):
        self.store(entry("docs.rs", "priv", expires=int(time.time()) + 600))
        before = self.snapshot()
        changes = (("POST", "/api/v1/allowlist", {"scope": "priv", "domain": "docs.rs"}),
                   ("POST", "/api/v1/allowlist/priv/docs.rs/extend", {"duration": "1h"}),
                   ("POST", "/api/v1/allowlist/priv/docs.rs/make-permanent", {}),
                   ("PUT", "/api/v1/allowlist/priv/docs.rs/note", {"note": "x"}),
                   ("DELETE", "/api/v1/allowlist/priv/docs.rs", None))
        for method, path, body in changes:
            with self.subTest(path=path, method=method):
                self.assertError(self.request(method, path, None, header=False), 403, "csrf_header_missing")
        self.cookie = None
        for method, path, body in changes:
            with self.subTest(path=path, method=method):
                self.assertError(self.request(method, path, body), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.actions(), [])


if __name__ == "__main__":
    unittest.main()
