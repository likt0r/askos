"""Control Room backend (`web/agentbox-web`): the versioned API /api/v1, the live events
from `agentbox watch`, notifications, the version event and serving the UI (#12, #13, #21).

Every route that calls agentbox runs it through the real CLI (test_control_room.RealCliTest:
bin/agentbox under AGENTBOX_ROOT, run by the command helper as it runs it for the Control Room,
with the fakes of the CLI's tests on PATH). Those tests check the answer, the state after it (the VM's record and
libvirt's state in fake_virsh.py, the lists and files under the root, a Build's request file) and
the CLI's Activity with its actor. The arguments of the calls are checked only where they are the
contract (after every test, RealCliTest.assertCallsKeptTheContract: a command of the helper's
list first and the actor after it, --json, never --force; a key only on stdin;
nothing run for a request the backend refuses itself).

How the backend maps agentbox's failures onto HTTP statuses (ADR 0012) is checked with the real
CLI's refusals where it gives them here (RefusalTest), and with injected answers (respond) for
what it never does here: a crash, an answer that is no JSON, a code a route cannot bring about
(ErrorTest).

What runs no agentbox (sessions, routing, the live events of `agentbox watch`, the readings, the
UI) runs against V1Test: fake_agentbox.py plays the watch stream, with fake kernel files and a
placeholder UI build (tests/ui_build, not a real Nuxt build).

The real server runs on 127.0.0.1 with a throwaway certificate and password. Besides HTTP
responses the tests look at the events on the stream and the server's stderr (the Host journal in
production).

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import base64
import hashlib
import http.client
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_journald import Journald  # noqa: E402
import served_port  # noqa: E402
from command_helper_run import Helper, fake_agentbox  # noqa: E402
import test_control_room  # noqa: E402
import test_control_room_images as images_tests  # noqa: E402
import test_control_room_settings as settings_tests  # noqa: E402
import vm_records  # noqa: E402
from journal_writers import write_passwd  # noqa: E402
from real_cli import (BUILDS, LAPTOP, LAPTOP_FP, PHONE, NewVms, entry, fingerprint, key, proxy_line,  # noqa: E402
                      read_back, record, rx, store_allowlist, store_github_apps, stored_allowlist, vm_log_entry,
                      watch)
from test_control_room import ACTOR, RealCliTest, failure  # noqa: E402
from test_host_readings import DEVICE_LINKS, TITAN, Stream  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "web", "agentbox-web")
UI_BUILD = os.path.join(ROOT, "tests", "ui_build")
PASSWORD = test_control_room.PASSWORD
FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
CODE = "orca://pair?code=Qq7_secret"

# the throwaway certificate and password, for V1Test and RealCliTest alike
setUpModule = test_control_room.setUpModule
tearDownModule = test_control_room.tearDownModule


def vm(name, state="running", **fields):
    return {"name": name, "state": state, "libvirt_state": "running", "network": 1, "orca_port": 6801,
            "image": "base", "build_pin": None, "agents": {}, "devices": [], **fields}


def sha256(text):
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


class V1Test(unittest.TestCase):
    """The server with fake kernel files, a placeholder UI build and fake_agentbox.py as its
    agentbox, for what runs no agentbox but `agentbox watch`, whose stream it plays (WATCH,
    watch_lines): sessions, routing, the live events, the readings, the UI."""

    UI = True                   # install a UI build
    UI_SOURCE = UI_BUILD        # which one: the placeholder (test_control_room_ui.py: the real one)
    ENV = {}
    WATCH = []                  # lines `agentbox watch` prints at once
    WATCH_CONF = None           # watch.json (see fake_agentbox.py), there before the server starts its first watch

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.ui = os.path.join(self.dir, "ui")
        if self.UI:
            shutil.copytree(self.UI_SOURCE, self.ui)
        for path, content in TITAN.items():
            self.write(path, content)
        for link, target in DEVICE_LINKS.items():
            os.symlink(os.path.join(self.dir, target), os.path.join(self.dir, link))
        os.makedirs(os.path.join(self.dir, "bin"))
        if self.WATCH:
            self.watch_lines(*self.WATCH)
        if self.WATCH_CONF:
            self.write("watch.json", json.dumps(self.WATCH_CONF))
        self.journald = Journald(os.path.join(self.dir, "journal.socket"))
        self.addCleanup(self.journald.close)
        self.stderr_path = os.path.join(self.dir, "server.err")
        self.helper = Helper(self.dir, os.path.join(self.dir, "root"), fake_agentbox(self.dir),
                             path=os.path.join(self.dir, "bin"))
        self.addCleanup(self.helper.stop)
        env = dict(os.environ, PATH=os.path.join(self.dir, "bin"), AGENTBOX_ROOT=os.path.join(self.dir, "root"),
                   AGENTBOX_WEB_CONF=test_control_room.conf.name, AGENTBOX_WEB_UI=self.ui,
                   AGENTBOX_WEB_BIND="127.0.0.1", AGENTBOX_WEB_PORT="0", **self.helper.backend_env(),
                   AGENTBOX_WEB_JOURNAL=self.journald.path,
                   AGENTBOX_WEB_PROC=os.path.join(self.dir, "proc"), AGENTBOX_WEB_SYS=os.path.join(self.dir, "sys"),
                   AGENTBOX_WEB_SAMPLE_SECONDS="3600", AGENTBOX_WEB_HEARTBEAT_SECONDS="0.5",
                   AGENTBOX_WEB_WATCH_RETRY_SECONDS="0.1", AGENTBOX_WEB_UI_CHECK_SECONDS="0.1")
        env.update(self.ENV)
        with open(self.stderr_path, "w") as err:
            self.server = subprocess.Popen([sys.executable, "-I", SERVER], env=env, start_new_session=True,
                                           stdout=subprocess.DEVNULL, stderr=err)
        self.addCleanup(self.stop_server)
        self.ssl = ssl._create_unverified_context()
        self.wait_for_server()
        self.cookie = None

    def stop_server(self):
        if self.server.poll() is None:
            os.killpg(self.server.pid, signal.SIGTERM)
            try:
                self.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(self.server.pid, signal.SIGKILL)
                self.server.wait()

    def wait_for_server(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self.port = served_port.port(self.server_log())
            if self.port:
                return
            if self.server.poll() is not None:
                self.fail("server exited early: " + self.server_log())
            time.sleep(0.05)
        self.fail("server did not start: " + self.server_log())

    def server_log(self):
        with open(self.stderr_path) as f:
            return f.read()

    def write(self, path, content):
        full = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full + ".new", "w") as f:
            f.write(content)
        os.replace(full + ".new", full)

    # --- fake agentbox -----------------------------------------------------------

    def calls(self):
        """argv of every agentbox call but watch: none should happen here (fake_agentbox.py)."""
        try:
            with open(os.path.join(self.dir, "agentbox-calls.jsonl")) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def watch_lines(self, *events):
        """Lines `agentbox watch` prints (now, or as soon as it notices them)."""
        path = os.path.join(self.dir, "watch.jsonl")
        try:
            with open(path) as f:
                old = f.read()
        except FileNotFoundError:
            old = ""
        lines = "".join(json.dumps({"event": n, "time": "2026-11-03T12:00:00Z", "data": d}) + "\n" for n, d in events)
        self.write("watch.jsonl", old + lines)

    def watch_starts(self):
        try:
            with open(os.path.join(self.dir, "watch-starts.jsonl")) as f:
                return len(f.readlines())
        except FileNotFoundError:
            return 0

    # --- HTTP --------------------------------------------------------------------

    def request(self, method, path, body=None, header=True, cookie=None, headers=None, raw=False):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ssl, timeout=60)
        h = {"User-Agent": FIREFOX}
        if body is not None:
            h["Content-Type"] = "application/json"
        if header:
            h["X-Agentbox"] = "1"
        if cookie or self.cookie:
            h["Cookie"] = cookie or self.cookie
        h.update(headers or {})
        data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            payload = resp.read()
            return resp.status, payload if raw else (json.loads(payload) if payload else None), resp
        finally:
            conn.close()

    def login(self):
        status, obj, resp = self.request("POST", "/api/v1/session", {"password": PASSWORD})
        self.assertEqual(status, 200, obj)
        self.cookie = resp.getheader("Set-Cookie").split(";")[0]

    def stream(self, last_id=None):
        s = Stream(self, last_id=last_id)
        self.addCleanup(s.close)
        return s

    def assertError(self, answer, status, code):
        self.assertEqual(answer[0], status, answer[1])
        self.assertEqual(answer[1]["error"]["code"], code)
        self.assertRegex(answer[1]["error"]["message"], r"^[A-Z][\x20-\x7e]*$")


# --- sign-in, CSRF, routing ------------------------------------------------------

class AccessTest(V1Test):
    def test_everything_but_signing_in_needs_a_session(self):
        for method, path in (("GET", "/api/v1/vms"), ("GET", "/api/v1/session"), ("POST", "/api/v1/vms/work/reset"),
                             ("GET", "/api/v1/nope"), ("GET", "/api/v1/events"), ("PATCH", "/api/v1/settings"),
                             ("GET", "/api/v1/vms/work/logs")):
            with self.subTest(path=path):
                self.assertError(self.request(method, path, {} if method != "GET" else None), 401, "unauthenticated")
        self.assertError(self.request("GET", "/api/v1/vms", cookie="agentbox=bogus"), 401, "unauthenticated")
        self.assertEqual(self.calls(), [])

    def test_changes_need_the_csrf_header(self):
        self.login()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                self.assertError(self.request(method, "/api/v1/vms/work/reset", None, header=False), 403,
                                 "csrf_header_missing")
        self.assertError(self.request("POST", "/api/v1/session", None, header=False), 403, "csrf_header_missing")
        self.assertEqual(self.calls(), [])

    def test_sign_in_and_out(self):
        status, obj, resp = self.request("POST", "/api/v1/session", {"password": PASSWORD})
        self.assertEqual(status, 200)
        self.assertEqual(obj["authenticated"], True)
        self.assertRegex(obj["expires"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        cookie = resp.getheader("Set-Cookie")
        self.assertRegex(cookie, r"^agentbox=[A-Za-z0-9_-]{43}; Max-Age=43200; Path=/; Secure; HttpOnly; "
                                 r"SameSite=Strict$")
        self.cookie = cookie.split(";")[0]
        self.assertEqual(self.request("GET", "/api/v1/session")[:2], (200, obj))
        status, obj, resp = self.request("DELETE", "/api/v1/session")
        self.assertEqual((status, obj), (200, {"authenticated": False}))
        self.assertIn("Max-Age=0", resp.getheader("Set-Cookie"))
        self.assertError(self.request("GET", "/api/v1/session"), 401, "unauthenticated")
        kinds = [(e["AGENTBOX_ACTION"], e["AGENTBOX_ACTOR"]) for e in self.journald.entries()]
        self.assertEqual(kinds, [("signin", "Firefox/Linux (127.0.0.1)"), ("signout", "Firefox/Linux (127.0.0.1)")])

    def test_login_brake(self):
        for _ in range(5):
            self.assertError(self.request("POST", "/api/v1/session", {"password": "guess-4711"}), 401,
                             "wrong_password")
        answer = self.request("POST", "/api/v1/session", {"password": PASSWORD})
        self.assertError(answer, 429, "too_many_attempts")
        self.assertTrue(0 < int(answer[2].getheader("Retry-After")) <= 900)
        self.assertNotIn(PASSWORD, self.server_log())
        self.assertNotIn("guess-4711", json.dumps(self.journald.entries()))

    def test_odd_requests(self):
        self.login()
        self.assertError(self.request("POST", "/api/v1/session", {"password": 5}), 400, "invalid_field")
        self.assertError(self.request("GET", "/api/v1/nope"), 404, "not_found")
        answer = self.request("PUT", "/api/v1/vms")
        self.assertError(answer, 405, "method_not_allowed")
        self.assertEqual(answer[2].getheader("Allow"), "GET, POST")
        self.assertError(self.request("POST", "/api/v1/vms", b"[1]"), 400, "invalid_body")
        self.assertError(self.request("POST", "/api/v1/vms", b"{"), 400, "invalid_body")
        self.assertError(self.request("POST", "/api/v1/vms", b"{" + b" " * 9000 + b"}"), 413, "body_too_large")
        self.assertEqual(self.calls(), [])

    def test_under_api_only_v1(self):
        # no other sign-in: without a session every other path is unauthenticated, and sets no cookie
        for method, path in (("POST", "/api/login"), ("POST", "/api/session"), ("GET", "/api/status")):
            with self.subTest(path=path):
                answer = self.request(method, path, {"password": PASSWORD} if method == "POST" else None)
                self.assertError(answer, 401, "unauthenticated")
                self.assertIsNone(answer[2].getheader("Set-Cookie"))
        self.assertError(self.request("POST", "/api/login", None, header=False), 403, "csrf_header_missing")
        self.assertEqual(self.journald.entries(), [])
        self.login()
        for method, path in (("GET", "/api/status"), ("GET", "/api/events"), ("GET", "/api/host"),
                             ("POST", "/api/work/restart"), ("POST", "/api/logout"), ("PUT", "/api/v2/vms")):
            with self.subTest(path=path):
                self.assertError(self.request(method, path, {} if method != "GET" else None), 404, "not_found")
        self.assertEqual(self.calls(), [])


class SessionLanguageTest(V1Test):
    """GET and POST /session carry the effective `default_language` of the Settings (#22),
    read from the file like session_hours, so the UI needs no GET /settings (a call of agentbox)."""

    def setUp(self):
        super().setUp()
        # read as agentbox reads it, under AGENTBOX_ROOT: never the Host's file
        self.settings = os.path.join(self.dir, "root", "etc", "agentbox", "settings.json")
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)

    def settings_file(self, text):
        with open(self.settings, "w") as f:
            f.write(text)

    def sign_in(self):
        status, obj, resp = self.request("POST", "/api/v1/session", {"password": PASSWORD})
        self.assertEqual(status, 200, obj)
        self.cookie = resp.getheader("Set-Cookie").split(";")[0]
        return obj

    def language(self):
        status, obj, _ = self.request("GET", "/api/v1/session")
        self.assertEqual(status, 200, obj)
        return obj["default_language"]

    def test_browser_without_a_settings_file(self):
        obj = self.sign_in()
        self.assertEqual(obj["default_language"], "browser")
        self.assertEqual(set(obj), {"authenticated", "expires", "default_language"})
        self.assertEqual(self.language(), "browser")
        self.assertEqual(self.calls(), [])

    def test_the_value_of_the_file_at_every_request(self):
        self.settings_file('{"default_language": "de"}')
        self.assertEqual(self.sign_in()["default_language"], "de")
        self.settings_file('{"session_hours": 3, "default_language": "en"}')
        self.assertEqual(self.language(), "en")
        self.settings_file('{"default_language": "browser"}')
        self.assertEqual(self.language(), "browser")
        self.assertEqual(self.calls(), [])

    def test_browser_without_the_key(self):
        self.sign_in()
        self.settings_file('{"session_hours": 3}')
        self.assertEqual(self.language(), "browser")
        self.settings_file("{}")
        self.assertEqual(self.language(), "browser")

    def test_a_value_agentbox_refuses_is_no_browser(self):
        # never the default in its place: the request is refused and the backend ends
        # (test_control_room_settings.RefusedSettingsTest)
        self.sign_in()
        self.settings_file('{"default_language": "EN"}')
        self.assertError(self.request("GET", "/api/v1/session"), 503, "settings_unreadable")
        self.assertEqual(self.server.wait(timeout=15), 78)

    def test_not_without_a_session(self):
        self.settings_file('{"default_language": "de"}')
        self.assertError(self.request("GET", "/api/v1/session"), 401, "unauthenticated")
        self.sign_in()
        status, obj, _ = self.request("DELETE", "/api/v1/session")
        self.assertEqual((status, obj), (200, {"authenticated": False}))


# --- the routes through the real CLI -------------------------------------------------------

CONF = "etc/agentbox"
WATCHLIST, LEGITIMATE, HARMLESS = f"{CONF}/watchlist.json", f"{CONF}/legitimate.json", f"{CONF}/harmless"
FORBIDS = f"{CONF}/forbids.json"
FEEDS = "var/lib/agentbox/feeds"
# a family of mirrors, as a Regex entry is for one (ADR 0013)
MIRRORS = r"^mirror[0-9]+\.vendor\.example$"
CDNS = r"^cdn[0-9]+\.vendor\.example$"
SPLIT = r"^a/b&c[0-9]+\.vendor\.example$"
# where the installed Release keeps the Containerfiles (paths.VM_SOURCE), laid out as the repository
RELEASE = "usr/share/agentbox/vm"
# the VMs' changes in libvirt (fake_virsh.py records them with their domain)
CHANGES = ("start", "shutdown", "destroy", "managedsave", "managedsave-remove")


class RoutesTest(NewVms, RealCliTest):
    """work and priv on the Host of real_cli.py (lab and lab2 free to create), with the real
    classifier and a Watchlist that gives evil.example a strong Signal; signed in. After each test
    every call of agentbox it made is checked where argv is the contract
    (RealCliTest.assertCallsKeptTheContract)."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()
        self.add_classifier([watch("evil.example")])

    def setUp(self):
        super().setUp()
        self.login()

    def root_runs(self, *args, stdin=None):
        """agentbox as root at the Host, for the state a test starts from: neither its Activity nor
        what the fakes were called with counts."""
        result = self.at_the_host(*args, stdin=stdin)
        self.forget_activity()
        self.forget_calls()
        return result

    def ok(self, method, path, body=None, status=200):
        """The answer to a request that gets this status."""
        answer = self.request(method, path, body)
        self.assertEqual(answer[0], status, answer[1])
        return answer[1]

    def vm_record(self, vm="work"):
        """A VM's record in the registry (record(), from real_cli, is a list file's text)."""
        return vm_records.read(self.root, vm)

    def entries(self, rel):
        """The entries of a list record (watchlist.json, legitimate.json, forbids.json)."""
        return json.loads(self.read(rel))["entries"]

    def vm_calls(self):
        """What changed the VMs in libvirt, in order: (command, domain)."""
        return [(c["cmd"], c["dom"]) for c in self.calls() if c["cmd"] in CHANGES and "dom" in c]

    def assertAbout(self, when, seconds):
        """A time (epoch seconds) about this many seconds from now."""
        self.assertAlmostEqual(when, time.time() + seconds, delta=60)


class VmReadTest(RoutesTest):
    @staticmethod
    def but_now(answer):
        """describe's answer without when it found how a VM responds: the time it asked."""
        for each in answer.get("vms", [answer]):
            each["responding"].pop("since")
        return answer

    def test_the_vms_and_one_vm_as_agentbox_describes_them(self):
        self.root_runs("set-container-image-cleanup", "work", "off", "--days", "14")
        listed = self.ok("GET", "/api/v1/vms")
        self.assertEqual(self.but_now(listed), self.but_now(self.at_the_host("describe")))
        self.assertEqual([v["name"] for v in listed["vms"]], ["work", "priv"])
        shown = self.ok("GET", "/api/v1/vms/work")
        self.assertEqual(self.but_now(shown), self.but_now(self.at_the_host("describe", "work")))
        # the fields of the Container image cleanup pass through
        self.assertEqual((shown["container_image_cleanup"], shown["container_image_cleanup_days"]), (False, 14))
        self.assertEqual(self.actions(), [])

    def test_a_vms_allowlist_as_agentbox_lists_it(self):
        store_allowlist(self.path(CONF), entry("github.com", "all"), entry("docs.rs", "work"),
                        entry("priv.example", "priv"))
        shown = self.ok("GET", "/api/v1/vms/work/allowlist")
        self.assertEqual(shown, self.at_the_host("allowlist", "work"))
        listed = json.dumps(shown)
        self.assertIn("github.com", listed)
        self.assertIn("docs.rs", listed)
        self.assertNotIn("priv.example", listed)
        self.assertEqual(self.actions(), [])


class LifecycleRouteTest(RoutesTest):
    """Start, Pause, Restart, Reset and Focus: libvirt's state after each (fake_virsh.py)."""

    def test_start_pause_and_restart(self):
        self.scenario(vms={"priv": {"state": "shut off"}})
        self.assertEqual(self.ok("POST", "/api/v1/vms/priv/start", {}),
                         {"vm": "priv", "state": "running", "message": "priv is running"})
        self.assertEqual(self.ok("POST", "/api/v1/vms/work/pause")["state"], "paused")
        self.assertEqual(self.ok("POST", "/api/v1/vms/priv/restart", {})["state"], "running")
        self.assertEqual(self.vm_calls()[:2], [("start", "agentbox-priv"), ("managedsave", "agentbox-work")])
        self.assertEqual(self.vm_calls()[-1], ("start", "agentbox-priv"))
        # work paused (saved by libvirt); priv running as libvirt says: whether Orca in it answers
        # yet (running, else starting) is the wake's judgement and depends on this machine's speed
        vms = {v["name"]: v for v in self.at_the_host("describe")["vms"]}
        self.assertEqual((vms["work"]["state"], vms["priv"]["libvirt_state"]), ("paused", "running"))
        self.assertEqual(self.actions(), [("start", "ok", ACTOR), ("pause", "ok", ACTOR), ("restart", "ok", ACTOR)])

    def test_reset_with_and_without_a_start(self):
        answer = self.ok("POST", "/api/v1/vms/work/reset", {})
        self.assertEqual((answer["state"], answer["message"]),
                         ("running", "work: fresh System disk (base-20261101.qcow2)\nwork started"))
        self.assertEqual(self.vm_calls()[-1], ("start", "agentbox-work"))
        self.forget_calls()
        answer = self.ok("POST", "/api/v1/vms/priv/reset", {"start": False})
        self.assertEqual((answer["state"], answer["message"]),
                         ("shut off", "priv: fresh System disk (base-20261101.qcow2)"))
        self.assertNotIn(("start", "agentbox-priv"), self.vm_calls())
        self.assertEqual(self.actions(), [("reset", "ok", ACTOR)] * 2)
        # the server's log names the change, not what agentbox answered, and no read
        self.ok("GET", "/api/v1/vms")
        log = self.server_log()
        self.assertIn("127.0.0.1: work v1 POST post_reset -> ok", log)
        self.assertNotIn("fresh System disk", log)
        self.assertNotIn("describe", log)

    def test_focus_and_its_end(self):
        answer = self.ok("POST", "/api/v1/vms/work/focus", {})
        self.assertEqual((answer["focus"], answer["others"]), ("work", [{"vm": "priv", "state": "paused"}]))
        self.assertEqual(self.vm_calls(), [("managedsave", "agentbox-priv")])
        self.assertEqual(self.ok("DELETE", "/api/v1/focus"),
                         {"focus": "off", "others": [], "message": "all VMs wake up again when needed"})
        self.assertEqual(self.actions(), [("focus", "ok", ACTOR)] * 2)


class VmSettingsRouteTest(RoutesTest):
    """The memory limit, the Container image cleanup, the VM variables and Open web of a VM."""

    def cleanup(self, vm="work"):
        return {k: v for k, v in self.vm_record(vm).items() if k.startswith("container_image_cleanup")}

    def test_memory_limit(self):
        answer = self.ok("PUT", "/api/v1/vms/work/memory", {"memory_mib": 16384})
        self.assertEqual((answer["memory_mib"], answer["previous_mib"]), (16384, 26624))
        self.assertEqual((self.vm_record()["memory_mib"], self.vm_record("priv")["memory_mib"]), (16384, 26624))
        self.assertEqual(self.actions(), [("set-memory", "ok", ACTOR)])

    def test_container_image_cleanup_on_off_and_days(self):
        answer = self.ok("PUT", "/api/v1/vms/work/container-image-cleanup", {"enabled": True, "days": 14})
        self.assertEqual((answer["container_image_cleanup"], answer["container_image_cleanup_days"]), (True, 14))
        self.assertEqual(self.cleanup(), {"container_image_cleanup_days": 14})
        self.ok("PUT", "/api/v1/vms/work/container-image-cleanup", {"enabled": False})
        self.assertEqual(self.cleanup(), {"container_image_cleanup": False, "container_image_cleanup_days": 14})
        self.ok("PUT", "/api/v1/vms/work/container-image-cleanup", {"days": 7})
        self.assertEqual(self.cleanup(), {"container_image_cleanup": False, "container_image_cleanup_days": 7})
        self.assertEqual(self.cleanup("priv"), {})
        self.assertEqual(self.actions(), [("set-container-image-cleanup", "ok", ACTOR)] * 3)

    def test_hold_time_set_and_removed(self):
        answer = self.ok("PUT", "/api/v1/vms/work/hold-time", {"seconds": 10})
        self.assertEqual((answer["vm"], answer["hold_seconds"], answer["previous"], answer["changed"]),
                         ("work", 10, None, True))
        self.assertEqual((self.vm_record().get("hold_seconds"), self.vm_record("priv").get("hold_seconds")), (10, None))
        shown = self.ok("GET", "/api/v1/vms/work")
        self.assertEqual((shown["hold_seconds"], shown["hold_seconds_effective"]), (10, 10))
        self.ok("PUT", "/api/v1/vms/work/hold-time", {"seconds": 0})
        self.assertEqual(self.vm_record()["hold_seconds"], 0)
        answer = self.ok("DELETE", "/api/v1/vms/work/hold-time")
        self.assertEqual((answer["hold_seconds"], answer["previous"]), (None, 0))
        self.assertNotIn("hold_seconds", self.vm_record())
        shown = self.ok("GET", "/api/v1/vms/work")
        self.assertEqual((shown["hold_seconds"], shown["hold_seconds_effective"]), (None, 30))
        self.assertEqual(self.actions(), [("set-hold-time", "ok", ACTOR), ("set-hold-time", "ok", ACTOR),
                                          ("unset-hold-time", "ok", ACTOR)])

    def test_vm_variables_are_the_whole_list(self):
        self.root_runs("set-env", "work", "OLD=1")
        # a value stays the value of its name, whatever it looks like
        env = {"DATABASE_URL": "postgres://db/x", "FLAG": "--json", "E": ""}
        self.assertEqual(self.ok("PUT", "/api/v1/vms/work/env", {"env": env})["env"], env)
        self.assertEqual(self.vm_record()["env"], env)
        self.assertEqual(self.ok("PUT", "/api/v1/vms/work/env", {"env": {}})["env"], {})
        self.assertFalse(self.vm_record().get("env"))
        self.assertEqual(self.actions(), [("set-env", "ok", ACTOR)] * 2)

    def test_open_web_for_a_while_and_closed(self):
        answer = self.ok("POST", "/api/v1/vms/work/open-web", {"minutes": 45})
        self.assertAbout(answer["open_until"], 45 * 60)
        self.assertEqual(self.read(f"{CONF}/open-work"), f"{answer['open_until']}\n")
        # 30 minutes unless the request says otherwise
        self.assertAbout(self.ok("POST", "/api/v1/vms/priv/open-web", {})["open_until"], 30 * 60)
        self.assertEqual(self.ok("DELETE", "/api/v1/vms/work/open-web"),
                         {"vm": "work", "message": "work: Open web closed"})
        self.assertFalse(os.path.exists(self.path(f"{CONF}/open-work")))
        self.assertEqual(self.actions(), [("open-web", "ok", ACTOR)] * 2 + [("close-web", "ok", ACTOR)])


class SshKeyRouteTest(RoutesTest):
    """The SSH keys of a VM besides test_control_room_vms.SshAccessTest: the name a key gets, and
    removing one."""

    def keys(self, vm="work"):
        return [(k["fingerprint"], k["name"]) for k in self.vm_record(vm).get("ssh_keys", [])]

    def test_a_key_is_named_by_its_comment_or_by_a_name_whatever_it_looks_like(self):
        self.assertEqual(self.ok("POST", "/api/v1/vms/work/ssh-keys", {"key": LAPTOP, "name": ""}, 201)["name"],
                         "laptop")
        self.assertEqual(self.ok("POST", "/api/v1/vms/work/ssh-keys", {"key": PHONE, "name": " --mine "}, 201)["name"],
                         "--mine")
        self.assertEqual(self.keys(), [(LAPTOP_FP, "laptop"), (fingerprint(PHONE), "--mine")])
        # the keys only on stdin, in no argument
        self.assertEqual(self.cli_stdins(), [LAPTOP, PHONE])
        for argv in self.cli_calls():
            self.assertFalse(any(k.split()[1] in a for k in (LAPTOP, PHONE) for a in argv), argv)
        self.assertEqual(self.actions(), [("ssh.key-added", "ok", ACTOR)] * 2)

    def test_a_key_is_removed_by_its_fingerprint(self):
        self.root_runs("add-ssh-key", "work", stdin=LAPTOP + "\n")
        self.root_runs("add-ssh-key", "work", stdin=PHONE + "\n")
        self.ok("POST", "/api/v1/vms/work/ssh-keys/remove", {"fingerprint": LAPTOP_FP})
        self.assertEqual(self.keys(), [(fingerprint(PHONE), "phone")])
        self.assertEqual(self.actions(), [("ssh.key-removed", "ok", ACTOR)])


class ForbidsRouteTest(RoutesTest):
    """Forbids (ADR 0024): per VM, a domain each."""

    def forbidden(self):
        return {e["domain"]: e for e in self.entries(FORBIDS)}

    def test_forbid_list_and_change(self):
        self.ok("POST", "/api/v1/vms/work/forbids",
                {"domain": "Telemetry.Example", "duration": "8h", "note": "--force"}, 201)
        self.ok("POST", "/api/v1/vms/work/forbids", {"domain": "ads.example"}, 201)
        self.ok("POST", "/api/v1/vms/work/forbids", {"domain": "t.example", "duration": "default"}, 201)
        rows = self.forbidden()
        self.assertEqual({d: (e["scope"], e["note"], e["added_by"]) for d, e in rows.items()},
                         {"telemetry.example": ("work", "--force", ACTOR), "ads.example": ("work", "", ACTOR),
                          "t.example": ("work", "", ACTOR)})
        self.assertAbout(rows["telemetry.example"]["expires"], 8 * 3600)
        self.assertIsNone(rows["ads.example"]["expires"])
        # temporary: for as long as the Settings say (an hour by default)
        self.assertAbout(rows["t.example"]["expires"], 3600)
        listed = self.ok("GET", "/api/v1/vms/work/forbids")
        at_the_host = self.at_the_host("forbids", "work")
        for row in (*listed, *at_the_host):
            row.pop("remaining")
        self.assertEqual(listed, at_the_host)
        self.assertEqual(sorted(r["domain"] for r in listed), ["ads.example", "t.example", "telemetry.example"])
        self.ok("POST", "/api/v1/vms/work/forbids/t.example/extend", {"duration": "15min"})
        self.assertAbout(self.forbidden()["t.example"]["expires"], 3600 + 900)
        self.ok("POST", "/api/v1/vms/work/forbids/t.example/make-permanent", {})
        self.ok("PUT", "/api/v1/vms/work/forbids/t.example/note", {"note": "ads"})
        changed = self.forbidden()["t.example"]
        self.assertEqual((changed["expires"], changed["note"]), (None, "ads"))
        self.ok("DELETE", "/api/v1/vms/work/forbids/Ads.Example")
        self.assertEqual(sorted(self.forbidden()), ["t.example", "telemetry.example"])
        self.assertEqual(self.actions(), [(a, "ok", ACTOR) for a in (
            "forbid", "forbid", "forbid", "forbid-extend", "forbid-make-permanent", "forbid-set-note", "unforbid")])


class RegexRouteTest(RoutesTest):
    """Regex entries in the Allowlist (ADR 0013): the pattern is the value of --regex, as given but
    for the spaces around it; a path under /regex names it in ?regex=."""

    def stored(self):
        return stored_allowlist(self.path(CONF))

    def test_a_pattern_is_checked_then_allowed_only_confirmed_as_given(self):
        query = urlencode({"list": "allowlist", "regex": MIRRORS, "host": " Mirror7.Vendor.Example ", "scope": "work"})
        checked = self.ok("GET", f"/api/v1/regex/check?{query}")
        at_the_host = self.at_the_host("check-regex", "allowlist", f"--regex={MIRRORS}", "mirror7.vendor.example",
                                       "--scope=work")
        # how far back the proxy log was read: a week before each call
        self.assertAlmostEqual(checked["preview"].pop("reaches_back"), at_the_host["preview"].pop("reaches_back"),
                               delta=60)
        self.assertEqual(checked, at_the_host)
        self.assertEqual(checked["matches"], {"mirror7.vendor.example": True})
        self.assertEqual(self.ok("GET", "/api/v1/regex/check?" + urlencode({"list": "watchlist", "regex": ".*"})),
                         {"list": "watchlist", "regex": ".*", "scope": None, "matches": {}, "preview": None})
        answer = self.ok("POST", "/api/v1/allowlist", {"scope": "work", "regex": f" \t{MIRRORS}\r\n", "duration": "1h",
                                                       "confirm": True}, 201)
        self.assertEqual((answer["regex"], answer["domain"]), (MIRRORS, None))
        [stored] = self.stored()
        self.assertEqual((stored["regex"], stored["scope"], stored["added_by"]), (MIRRORS, "work", ACTOR))
        self.assertAbout(stored["expires"], 3600)
        # never lowercased: agentbox refuses the capital, as the pattern was given
        answer = self.request("POST", "/api/v1/allowlist", {"scope": "work", "regex": r"^Mirror[0-9]+\.example$",
                                                            "confirm": True})
        self.assertError(answer, 400, "invalid_pattern")
        self.assertEqual(answer[1]["error"]["params"], {"reason": "uppercase"})
        # a pattern that looks like an option is still the value of --regex
        answer = self.ok("POST", "/api/v1/allowlist", {"scope": "all", "regex": "--force", "domain": None,
                                                       "confirm": True}, 201)
        self.assertEqual([(e["regex"], e["scope"]) for e in self.stored()], [("--force", "all"), (MIRRORS, "work")])
        self.assertEqual(self.actions(), [("allow", "ok", ACTOR), ("allow", "failed", ACTOR), ("allow", "ok", ACTOR)])

    def test_a_pattern_is_changed_and_removed_by_its_query_parameter(self):
        now = int(time.time())
        store_allowlist(self.path(CONF), rx(MIRRORS, "work", expires=now + 600), rx(CDNS, "all", expires=now + 600),
                        rx(SPLIT, "work", expires=now + 600))
        # a pattern with & and /, which a query split before it is decoded would cut
        self.ok("POST", "/api/v1/allowlist/work/regex/extend?" + urlencode({"regex": SPLIT}), {"duration": "1h"})
        self.assertAlmostEqual({e["regex"]: e for e in self.stored()}[SPLIT]["expires"], now + 600 + 3600, delta=60)
        self.ok("DELETE", "/api/v1/allowlist/work/regex?" + urlencode({"regex": SPLIT}))
        self.forget_activity()
        self.ok("POST", "/api/v1/allowlist/work/regex/extend?" + urlencode({"regex": MIRRORS}), {"duration": "1h"})
        self.ok("POST", "/api/v1/allowlist/all/regex/make-permanent?" + urlencode({"regex": CDNS}), {})
        self.ok("PUT", "/api/v1/allowlist/all/regex/note?" + urlencode({"regex": CDNS}), {"note": "the CDN"})
        rows = {e["regex"]: e for e in self.stored()}
        self.assertAlmostEqual(rows[MIRRORS]["expires"], now + 600 + 3600, delta=60)
        self.assertEqual((rows[CDNS]["expires"], rows[CDNS]["note"]), (None, "the CDN"))
        self.ok("DELETE", "/api/v1/allowlist/work/regex?" + urlencode({"regex": MIRRORS}))
        self.assertEqual([e["regex"] for e in self.stored()], [CDNS])
        self.assertEqual(self.actions(), [(a, "ok", ACTOR) for a in ("extend", "make-permanent", "set-note",
                                                                     "disallow")])


class ListsRouteTest(RoutesTest):
    """The Watchlist, the Legitimate domains and the Harmless marks (#20, #48): what would lift a
    strong Signal needs --force, which only the CLI at the Host passes. The threat-intelligence list
    is fetched (a Legitimate domain is checked against it)."""

    def lay_out(self):
        super().lay_out()
        os.makedirs(self.path(FEEDS))
        self.write(f"{FEEDS}/threat-intelligence", "bad.example\n")

    def test_the_watchlist_and_a_domain_check(self):
        self.assertEqual(self.ok("GET", "/api/v1/watchlist"), self.at_the_host("watchlist"))
        report = self.ok("GET", "/api/v1/watchlist/check?domain=%20Evil.Example%20")
        self.assertEqual(report, self.at_the_host("check-domain", "evil.example"))
        self.assertEqual((report["domain"], report["strong"]), ("evil.example", True))
        self.assertEqual(self.actions(), [])

    def test_watchlist_entries_by_domain_and_by_pattern(self):
        self.ok("POST", "/api/v1/watchlist/entries", {"domain": "Drop.Example", "category": "payload",
                                                      "source": "Incident 11/2026", "note": "--force"}, 201)
        drops = r"^drop[0-9]+\.xyz$"
        self.ok("POST", "/api/v1/watchlist/entries", {"regex": drops, "category": "paste"}, 201)
        rows = {e.get("domain") or e.get("regex"): e for e in self.entries(WATCHLIST)}
        self.assertEqual({k: (e["category"], e["source"], e["note"]) for k, e in rows.items()},
                         {"evil.example": ("exfil", "", ""), "drop.example": ("payload", "Incident 11/2026", "--force"),
                          drops: ("paste", "", "")})
        self.ok("PUT", "/api/v1/watchlist/entries/drop.example/note", {"note": ""})
        self.ok("PUT", "/api/v1/watchlist/entries/regex/note?" + urlencode({"regex": drops}), {"note": "wide"})
        rows = {e.get("domain") or e.get("regex"): e for e in self.entries(WATCHLIST)}
        self.assertEqual((rows["drop.example"]["note"], rows[drops]["note"]), ("", "wide"))
        # a weak category goes as it is; a strong one only with --force, at the Host
        self.ok("DELETE", "/api/v1/watchlist/entries/drop.example")
        answer = self.request("DELETE", "/api/v1/watchlist/entries/regex?" + urlencode({"regex": drops}))
        self.assertError(answer, 409, "force_required")
        self.assertEqual([e.get("domain") or e.get("regex") for e in self.entries(WATCHLIST)], ["evil.example", drops])
        self.assertEqual(self.actions(), [(a, "ok", ACTOR) for a in ("watch-add", "watch-add", "watch-set-note",
                                                                     "watch-set-note", "watch-remove")]
                         + [("watch-remove", "failed", ACTOR)])

    def test_legitimate_domains_by_domain_and_by_pattern(self):
        self.ok("POST", "/api/v1/watchlist/legitimate", {"domain": "Mirror.Example", "note": "the mirror"}, 201)
        self.ok("POST", "/api/v1/watchlist/legitimate", {"regex": MIRRORS, "note": "n"}, 201)
        added = [(e.get("domain") or e.get("regex"), e["note"], e["added_by"]) for e in self.entries(LEGITIMATE)]
        self.assertEqual(added, [("mirror.example", "the mirror", ACTOR), (MIRRORS, "n", ACTOR)])
        self.ok("PUT", "/api/v1/watchlist/legitimate/mirror.example/note", {"note": "x"})
        self.ok("PUT", "/api/v1/watchlist/legitimate/regex/note?" + urlencode({"regex": MIRRORS}), {"note": "y"})
        self.assertEqual([(e.get("domain") or e.get("regex"), e["note"]) for e in self.entries(LEGITIMATE)],
                         [("mirror.example", "x"), (MIRRORS, "y")])
        listed = self.ok("GET", "/api/v1/watchlist/legitimate")
        self.assertEqual(listed, self.at_the_host("legitimate"))
        self.assertEqual([(r["domain"], r["regex"]) for r in listed if not r["builtin"]],
                         [("mirror.example", None), (None, MIRRORS)])
        self.ok("DELETE", "/api/v1/watchlist/legitimate/mirror.example")
        self.ok("DELETE", "/api/v1/watchlist/legitimate/regex?" + urlencode({"regex": MIRRORS}))
        self.assertEqual(self.entries(LEGITIMATE), [])
        self.assertEqual(self.actions(), [(a, "ok", ACTOR) for a in (
            "legitimate-add", "legitimate-add", "legitimate-set-note", "legitimate-set-note", "legitimate-remove",
            "legitimate-remove")])

    def test_harmless_marks_by_domain_and_by_pattern(self):
        self.ok("PUT", "/api/v1/watchlist/harmless/Cdn.Example")
        self.ok("PUT", "/api/v1/watchlist/harmless/regex?" + urlencode({"regex": CDNS}))
        listed = self.ok("GET", "/api/v1/watchlist/harmless")
        self.assertEqual(listed, self.at_the_host("harmless"))
        self.assertEqual([(m["domain"], m["regex"]) for m in listed], [("cdn.example", None), (None, CDNS)])
        self.ok("DELETE", "/api/v1/watchlist/harmless/cdn.example")
        self.ok("DELETE", "/api/v1/watchlist/harmless/regex?" + urlencode({"regex": CDNS}))
        self.assertEqual(self.ok("GET", "/api/v1/watchlist/harmless"), [])
        self.assertEqual(self.actions(), [(a, "ok", ACTOR) for a in ("mark-harmless", "mark-harmless",
                                                                     "unmark-harmless", "unmark-harmless")])

    def test_never_forced(self):
        """ADR 0009: what would make a destination with strong Signals reachable is refused, and only
        `watch-add --force` at the Host creates a missing Watchlist (the proxy would pass connections
        again): the Control Room passes no --force, whatever a request says."""
        before = self.files()
        for method, path, body in (
                ("POST", "/api/v1/watchlist/entries", {"domain": "evil.example", "category": "payload", "force": True}),
                ("POST", "/api/v1/watchlist/entries", {"domain": "evil.example", "category": "payload",
                                                       "note": "--force"}),
                ("DELETE", "/api/v1/watchlist/entries/evil.example", None),
                # on the threat-intelligence list
                ("POST", "/api/v1/watchlist/legitimate", {"domain": "bad.example", "force": True}),
                ("POST", "/api/v1/watchlist/legitimate", {"domain": "bad.example", "note": "--force"})):
            with self.subTest(method=method, path=path, body=body):
                self.assertError(self.request(method, path, body), 409, "force_required")
        self.assertEqual(self.files(), before)
        os.remove(self.path(WATCHLIST))
        answer = self.request("POST", "/api/v1/watchlist/entries", {"domain": "drop.example", "category": "payload",
                                                                    "force": True})
        self.assertError(answer, 409, "watchlist_recreate_force_required")
        self.assertFalse(os.path.exists(self.path(WATCHLIST)))
        # each reached agentbox, which refused it; that none carried --force is checked after every test
        self.assertEqual(len(self.cli_calls()), 6)


class DetectionRouteTest(RoutesTest):
    """What the proxy of work blocked and the Alerts it raised, from its log (the Host's journal,
    fake_journalctl.py), and Alerts marked as seen."""

    def lay_out(self):
        super().lay_out()
        write_passwd(self.root)         # the proxy's user, whose lines count

    def setUp(self):
        super().setUp()
        self.journal([proxy_line("work", "BLOCKED pypi.org (not on the Allowlist)", 900),
                      proxy_line("work", "BLOCKED a.example (not on the Allowlist)", 650),
                      proxy_line("work", "ALERT a.example [young]", 600),
                      proxy_line("work", "ALERT b.example [lookalike]", 300),
                      proxy_line("priv", "BLOCKED docs.rs (not on the Allowlist)", 200)])

    def seen(self):
        return {a["domain"]: a["seen"] for a in self.at_the_host("alerts", "work")}

    def test_blocked_destinations_and_alerts(self):
        blocked = self.ok("GET", "/api/v1/vms/work/blocked")
        self.assertEqual(blocked, self.at_the_host("blocked", "work"))
        self.assertEqual([(b["domain"], b["suspicious"]) for b in blocked],
                         [("a.example", ["young"]), ("pypi.org", [])])
        alerts = self.ok("GET", "/api/v1/vms/work/alerts")
        self.assertEqual(alerts, self.at_the_host("alerts", "work"))
        self.assertEqual([(a["domain"], a["seen"]) for a in alerts], [("b.example", False), ("a.example", False)])
        self.assertEqual(self.actions(), [])

    def test_alerts_marked_as_seen_one_destination_or_all(self):
        self.assertEqual(self.ok("POST", "/api/v1/vms/work/alerts/seen", {"domain": " A.Example "})["domain"],
                         "a.example")
        self.assertEqual(self.seen(), {"a.example": True, "b.example": False})
        self.assertIsNone(self.ok("POST", "/api/v1/vms/work/alerts/seen", {})["domain"])
        self.assertEqual(self.seen(), {"a.example": True, "b.example": True})
        self.assertEqual(self.actions(), [("mark-seen", "ok", ACTOR)] * 2)


class PairingsRouteTest(RoutesTest):
    """Paired devices (#19): what Orca's devices wrapper in the VM answers (fake_virsh.py's
    responses), and the Pairing code Orca wrote to the VM's journal."""

    DEVICES = {"devices": [{"id": "phone-1", "name": "Pixel", "scope": "mobile", "paired_ms": 1761645600000,
                            "last_seen_ms": 0}]}
    # the VM's journal, where Orca wrote its Pairing code
    PAIRING = {"entries": [vm_log_entry(f"Pairing: {CODE}", _SYSTEMD_UNIT="agentbox-orca.service")]}

    def wrapper_calls(self):
        return [c["arg"] for c in self.calls("guest-exec")
                if c["path"] == "/usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-devices"]

    def test_the_paired_devices(self):
        self.scenario(responses=[{"stdout": json.dumps(self.DEVICES)}])
        listed = self.ok("GET", "/api/v1/vms/work/pairings")
        self.assertEqual(listed, self.at_the_host("pairings", "work"))
        self.assertEqual([d["id"] for d in listed["devices"]], ["phone-1"])
        self.assertEqual(self.actions(), [])

    def test_a_single_device_cannot_be_removed(self):
        self.scenario(responses=[{"stdout": json.dumps(self.DEVICES)}])
        answer = self.request("POST", "/api/v1/vms/work/pairings/remove", {"device": "phone-1"})
        self.assertError(answer, 501, "unpair_unsupported")
        self.assertIn("agentbox revoke-pairings work --confirm work", answer[1]["error"]["detail"])
        self.assertError(self.request("POST", "/api/v1/vms/work/pairings/remove", {"device": "laptop-1"}), 404,
                         "device_not_found")
        # nothing changed in the VM: Orca was only asked for its devices
        self.assertEqual(self.wrapper_calls(), [["list"]] * 2)
        self.assertEqual(self.actions(), [("unpair", "failed", ACTOR)] * 2)

    def test_revoking_every_pairing(self):
        # the codes before, then what the wrapper removed
        revoked = {"removed": ["orca-devices.json"], "started": True}
        self.scenario(responses=[self.PAIRING, {"stdout": json.dumps(revoked)}])
        answer = self.ok("POST", "/api/v1/vms/work/pairings/revoke", {"confirm": "work"})
        self.assertIn("all pairings revoked", answer["message"])
        self.assertEqual(self.wrapper_calls(), [["revoke-all"]])
        self.assertEqual(self.actions(), [("revoke-pairings", "ok", ACTOR)])

    def test_the_pairing_code_goes_only_to_the_browser(self):
        self.scenario(responses=[self.PAIRING])
        self.assertEqual(self.ok("POST", "/api/v1/vms/work/pairing-code", {"confirm": True}),
                         {"vm": "work", "code": CODE})
        self.assertEqual(self.actions(), [("pair", "ok", ACTOR)])
        for where in (self.server_log(), *(b"".join(j.raw()).decode() for j in (self.activity, self.journald))):
            self.assertNotIn("Qq7_secret", where)


class ImagesRouteTest(RoutesTest):
    """Update now (#114) and the Containerfiles of the installed Release (#67); the Builds are in
    test_control_room_images.py."""

    request_file = images_tests.BuildTest.request_file
    started = images_tests.BuildTest.started

    def lay_out(self):
        super().lay_out()
        self.add_build_unit()

    def test_update_now(self):
        answer = self.ok("POST", "/api/v1/updates", {"reset": ["work", "priv"]}, 202)
        self.assertEqual((answer["unit"], answer["started"], answer["reset"]),
                         ("agentbox-build@update.service", True, ["work", "priv"]))
        self.assertEqual(self.request_file("update"), {"actor": ACTOR, "reset": ["work", "priv"],
                                                       "images": {"work": "base", "priv": "base"}, "check": True})
        # its unit has not taken the request yet
        answer = self.request("POST", "/api/v1/updates", {})
        self.assertError(answer, 409, "update_running")
        os.remove(self.path(f"{BUILDS}/request-update.json"))
        self.assertEqual(self.ok("POST", "/api/v1/updates", {}, 202)["reset"], [])
        self.assertEqual(self.request_file("update"), {"actor": ACTOR, "reset": [], "images": {}, "check": True})
        self.assertEqual(self.started(), ["agentbox-build@update.service"] * 2)
        self.assertEqual(self.actions(), [("update-now", "ok", ACTOR), ("update-now", "failed", ACTOR),
                                          ("update-now", "ok", ACTOR)])

    def test_a_build_without_resets(self):
        self.assertEqual(self.ok("POST", "/api/v1/builds", {"image": "base", "reset": []}, 202)["reset"], [])
        self.assertEqual(self.request_file(), {"actor": ACTOR, "reset": []})

    def test_the_containerfile_of_an_image(self):
        for rel, text in (("vm/Containerfile", "FROM quay.io/fedora/fedora-bootc\n"),
                          ("vm/images/rust-2/Containerfile", "ARG BASE\nFROM ${BASE}\nRUN dnf -y install rust\n")):
            os.makedirs(os.path.dirname(self.path(f"{RELEASE}/{rel}")), exist_ok=True)
            self.write(f"{RELEASE}/{rel}", text)
        for image, text in (("base", "FROM quay.io/fedora/fedora-bootc\n"),
                            ("rust-2", "ARG BASE\nFROM ${BASE}\nRUN dnf -y install rust\n")):
            with self.subTest(image=image):
                shown = self.ok("GET", f"/api/v1/images/{image}/containerfile")
                self.assertEqual(shown, self.at_the_host("containerfile", image))
                self.assertEqual((shown["image"], shown["text"]), (image, text))
        answer = self.request("GET", "/api/v1/images/cuda/containerfile")
        self.assertError(answer, 404, "containerfile_not_found")
        self.assertEqual(self.actions(), [])


class GitHubAppRouteTest(RoutesTest):
    """One of several GitHub Apps goes (#58); setting one up is in test_control_room_credentials.py."""

    GITHUB = f"{CONF}/github"

    def test_removing_one_of_two_apps(self):
        store_github_apps(self.path(self.GITHUB), (777, b"the key of 777\n"), (12345, b"the key of 12345\n"))
        self.assertEqual(self.ok("DELETE", "/api/v1/github-app/777"), {"id": 777, "removed": True})
        self.assertEqual(self.read(f"{self.GITHUB}/app.conf"), "APP_ID=12345\n")
        self.assertEqual(sorted(os.listdir(self.path(self.GITHUB))), ["app-12345.pem", "app.conf"])
        answer = self.request("DELETE", "/api/v1/github-app/777")
        self.assertError(answer, 404, "github_app_not_found")
        self.assertEqual(self.actions(), [("remove-github-app", "ok", ACTOR), ("remove-github-app", "failed", ACTOR)])


class SettingsRouteTest(RoutesTest):
    """Settings besides test_control_room_settings.py's."""

    stored = settings_tests.SettingsTest.stored

    def test_reset_age_language_and_the_cleanup_default(self):
        self.ok("PATCH", "/api/v1/settings", {"reset_age_days": 10, "default_language": "en"})
        self.assertEqual(self.stored(), {"reset_age_days": 10, "default_language": "en"})
        self.ok("PATCH", "/api/v1/settings", {"default_container_image_cleanup": False,
                                              "default_container_image_cleanup_days": 14})
        self.assertEqual(self.stored(), {"reset_age_days": 10, "default_language": "en",
                                         "default_container_image_cleanup": False,
                                         "default_container_image_cleanup_days": 14})
        self.assertEqual(self.actions(), [("set-settings", "ok", ACTOR)] * 2)


class ActivityRouteTest(RoutesTest):
    """#69: the UI words an Activity entry from its code and parameters, a failure also from its
    error code: they pass through as agentbox reads them back (the filters are in
    test_control_room.ActivityEndpointTest)."""

    def lay_out(self):
        super().lay_out()
        write_passwd(self.root)

    def test_entries_keep_their_code_and_parameters(self):
        self.assertError(self.request("POST", "/api/v1/allowlist", {"scope": "work", "domain": "evil.example"}), 409,
                         "domain_suspicious")
        self.ok("POST", "/api/v1/vms/work/pause")
        entries = self.activity.entries()
        self.journal([read_back(e, 60 - i, f"c{i}") for i, e in enumerate(entries)])
        timeline = self.ok("GET", "/api/v1/activity")
        self.assertEqual(timeline, self.at_the_host("activity"))
        paused, refused = timeline["entries"]
        self.assertEqual((paused["code"], paused["outcome"]), ("pause", "ok"))
        self.assertEqual({k: refused[k] for k in ("code", "params", "outcome", "error", "error_params")},
                         {"code": "allow", "params": {"domain": "evil.example", "scope": "work"}, "outcome": "failed",
                          "error": "domain_suspicious", "error_params": {"domain": "evil.example"}})


class EndpointTest(RoutesTest):
    """What the backend refuses itself: agentbox never runs, nothing changes."""

    def setUp(self):
        super().setUp()
        self.before = self.files()

    def tearDown(self):
        try:
            self.assertEqual(self.cli_calls(), [])
            self.assertEqual(self.files(), self.before)
        finally:
            super().tearDown()

    def test_invalid_requests_never_reach_agentbox(self):
        cases = [
            ("POST", "/api/v1/vms", {"name": "Lab"}, "invalid_name"),
            ("POST", "/api/v1/vms", {}, "invalid_field"),
            ("POST", "/api/v1/vms", {"name": "lab", "memory_mib": True}, "invalid_field"),
            ("POST", "/api/v1/vms", {"name": "lab", "github_owners": "likt0r"}, "invalid_field"),
            ("POST", "/api/v1/vms", {"name": "lab", "github_owners": ["-x"]}, "invalid_field"),
            ("DELETE", "/api/v1/vms/lab", {"confirm": "work"}, "confirmation_required"),
            ("DELETE", "/api/v1/vms/lab", {"confirm": "lab", "delete_data_disk": "yes"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/reset", {"start": "no"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/github-owners", {"owners": []}, "github_owner_required"),
            ("PUT", "/api/v1/vms/work/memory", {}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/memory", {"memory_mib": "16384"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/memory", {"memory_mib": True}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/memory", {"memory_mib": 8192.5}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/memory", {"memory_mib": -8192}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/container-image-cleanup", {}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/container-image-cleanup", {"enabled": "on"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/container-image-cleanup", {"enabled": 1}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/container-image-cleanup", {"days": True}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/container-image-cleanup", {"days": 7.5}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/container-image-cleanup", {"days": "7"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/env", {}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/env", {"env": ["A=1"]}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"A": 1}}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"A": None}}, "invalid_field"),
            # a name agentbox would read differently (NAME=VALUE, an option), a NUL no argument carries
            ("PUT", "/api/v1/vms/work/env", {"env": {"A=B": "c"}}, "invalid_env_name"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"--replace": ""}}, "invalid_env_name"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"": "x"}}, "invalid_env_name"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"A" * 65: "x"}}, "invalid_env_name"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"A": "a\u0000b"}}, "invalid_env_value"),
            # a lone UTF-16 surrogate (JSON "\\ud800") is no UTF-8 an argument could carry
            ("PUT", "/api/v1/vms/work/env", {"env": {"A": "a\ud800b"}}, "invalid_env_value"),
            ("PUT", "/api/v1/vms/work/env", {"env": {"A": "\udfff"}}, "invalid_env_value"),
            # a Forbid: a domain that is no option, the durations of the Allowlist
            ("POST", "/api/v1/vms/work/forbids", {}, "invalid_field"),
            ("POST", "/api/v1/vms/work/forbids", {"domain": "--force"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/forbids", {"domain": "t.example", "duration": "2h"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/forbids/t.example/extend", {"duration": "permanent"}, "invalid_field"),
            ("DELETE", "/api/v1/vms/work/forbids/-x", None, "invalid_field"),
            ("PUT", "/api/v1/vms/work/forbids/t.example/note", {}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/ssh", {}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/ssh", {"enabled": "on"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/ssh", {"enabled": 1}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": " \n"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": ["ssh-ed25519 AAAA"]}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": "ssh-ed25519 AAAA", "name": 5}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": "ssh-ed25519 AAAA", "name": "a\u0000b"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": "ssh-ed25519 AAAA", "name": "\ud800"}, "invalid_field"),
            # what no stdin can carry: a NUL is no key either, a lone surrogate has no UTF-8
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": "ssh-ed25519 AAAA\u0000"}, "ssh_key_invalid"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"key": "ssh-ed25519 \ud800"}, "ssh_key_invalid"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"from": "priv", "key": "ssh-ed25519 AAAA"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"from": "work"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys", {"from": "-x"}, "vm_not_found"),
            ("POST", "/api/v1/vms", {"name": "lab", "copy_ssh_keys_from": "--json"}, "vm_not_found"),
            ("POST", "/api/v1/vms/work/ssh-keys/remove", {}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys/remove", {"fingerprint": "--json"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys/remove", {"fingerprint": "SHA256:short"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/ssh-keys/remove",
             {"fingerprint": "MD5:ZkAslGjFiUHdGf/WUL8rQvkib4PTvQatUV0OUQSncCA"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/image", {"image": "../x"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/image", {"image": "base", "build": "latest"}, "invalid_field"),
            ("PUT", "/api/v1/vms/work/claude-token", {"token": " "}, "invalid_field"),
            ("POST", "/api/v1/vms/work/open-web", {"minutes": "30; rm"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/pairing-code", {"confirm": "yes"}, "confirmation_required"),
            ("POST", "/api/v1/vms/work/pairings/remove", {"device": "--all"}, "invalid_field"),
            ("POST", "/api/v1/vms/work/pairings/revoke", {}, "confirmation_required"),
            ("POST", "/api/v1/allowlist", {"scope": 5, "domain": "x.org"}, "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "Everyone", "domain": "x.org"}, "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "domain": "-x.org"}, "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "domain": "x.org", "duration": "2h"}, "invalid_field"),
            ("POST", "/api/v1/allowlist/all/x.org/extend", {"duration": "permanent"}, "invalid_field"),
            ("PUT", "/api/v1/allowlist/all/x.org/note", {}, "invalid_field"),
            ("DELETE", "/api/v1/allowlist/all/-x", None, "invalid_field"),
            ("GET", "/api/v1/allowlist?vm=Work", None, "vm_not_found"),
            ("GET", "/api/v1/watchlist/check", None, "invalid_domain"),
            ("POST", "/api/v1/watchlist/entries", {"domain": "x.org"}, "invalid_field"),
            ("POST", "/api/v1/watchlist/entries", {"domain": "x.org", "category": "--force"}, "invalid_field"),
            ("POST", "/api/v1/watchlist/entries", {"domain": "-x.org", "category": "exfil"}, "invalid_field"),
            ("POST", "/api/v1/watchlist/entries", {"domain": "x.org", "category": "exfil", "source": 5},
             "invalid_field"),
            ("DELETE", "/api/v1/watchlist/entries/--force", None, "invalid_field"),
            ("PUT", "/api/v1/watchlist/entries/x.org/note", {}, "invalid_field"),
            ("POST", "/api/v1/watchlist/legitimate", {"domain": ["x.org"]}, "invalid_field"),
            ("POST", "/api/v1/watchlist/legitimate", {"domain": "x.org", "note": 1}, "invalid_field"),
            ("DELETE", "/api/v1/watchlist/legitimate/-x.org", None, "invalid_field"),
            ("PUT", "/api/v1/watchlist/legitimate/x.org/note", {"note": None}, "invalid_field"),
            # a regex Allowlist entry only confirmed, after the preview
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "^a\\.example$"}, "pattern_confirmation_required"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "^a\\.example$", "confirm": "yes"},
             "pattern_confirmation_required"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "^a$", "domain": "a.org", "confirm": True},
             "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": 5, "confirm": True}, "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": " ", "confirm": True}, "invalid_field"),
            # nothing but printable ASCII without spaces: a NUL byte cannot even be a process argument
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "a\u0000b", "confirm": True}, "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "a b", "confirm": True}, "invalid_field"),
            ("POST", "/api/v1/watchlist/entries", {"regex": "\u00e4\\.example", "category": "exfil"}, "invalid_field"),
            ("DELETE", "/api/v1/allowlist/all/regex?regex=a%00b", None, "invalid_field"),
            ("PUT", "/api/v1/watchlist/harmless/regex?regex=a%0Ab", None, "invalid_field"),
            ("GET", "/api/v1/regex/check?list=watchlist&regex=a%09b", None, "invalid_field"),
            # only spaces, tabs, CR and LF are dropped around it; other control or Unicode
            # whitespace is refused, not trimmed away
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "\u001c^a\\.example$", "confirm": True},
             "invalid_field"),
            ("POST", "/api/v1/allowlist", {"scope": "all", "regex": "^a\\.example$\u0085", "confirm": True},
             "invalid_field"),
            ("POST", "/api/v1/watchlist/legitimate", {"regex": "\u00a0^a\\.example$"}, "invalid_field"),
            ("DELETE", "/api/v1/allowlist/all/regex?regex=%1Fa", None, "invalid_field"),
            ("DELETE", "/api/v1/allowlist/all/regex", None, "invalid_field"),
            ("DELETE", "/api/v1/allowlist/all/regex?regex=a&regex=b", None, "invalid_query"),
            ("POST", "/api/v1/allowlist/all/regex/extend?regex=a", {}, "invalid_field"),
            ("GET", "/api/v1/regex/check?list=allow&regex=a", None, "invalid_field"),
            ("GET", "/api/v1/regex/check?list=watchlist", None, "invalid_field"),
            ("GET", "/api/v1/regex/check?list=allowlist&regex=a&host=--x", None, "invalid_field"),
            ("GET", "/api/v1/regex/check?list=allowlist&regex=a&scope=Every", None, "invalid_field"),
            ("POST", "/api/v1/watchlist/entries", {"regex": ["a"], "category": "exfil"}, "invalid_field"),
            ("PUT", "/api/v1/watchlist/harmless/regex", None, "invalid_field"),
            ("PUT", "/api/v1/watchlist/entries/regex/note?regex=a", {}, "invalid_field"),
            ("GET", "/api/v1/activity?vm=a&vm=b", None, "invalid_query"),
            ("POST", "/api/v1/builds", {"image": "../x"}, "invalid_field"),
            ("POST", "/api/v1/builds", {"image": "all", "reset": ["work"]}, "invalid_field"),
            ("POST", "/api/v1/builds", {"image": "base", "reset": "work"}, "invalid_field"),
            ("POST", "/api/v1/builds", {"image": "base", "reset": ["--all"]}, "invalid_field"),
            ("POST", "/api/v1/builds", {"image": "base", "reset": ["Work"]}, "invalid_field"),
            ("POST", "/api/v1/builds", {"image": "base", "reset": [None]}, "invalid_field"),
            ("POST", "/api/v1/updates", {"reset": "work"}, "invalid_field"),
            ("POST", "/api/v1/updates", {"reset": ["--all"]}, "invalid_field"),
            ("POST", "/api/v1/updates", {"reset": ["work"] * 65}, "invalid_field"),
            ("GET", "/api/v1/images/base/log?build=x", None, "invalid_build"),
            ("PUT", "/api/v1/github-app", {"app_id": "12a", "private_key": "a key"}, "invalid_app_id"),
            ("DELETE", "/api/v1/github-app/0777", None, "invalid_app_id"),
            ("DELETE", "/api/v1/github-app/--json", None, "invalid_app_id"),
            ("PATCH", "/api/v1/settings", {}, "invalid_field"),
            ("PATCH", "/api/v1/settings", {"password": "x"}, "unknown_setting"),
            ("PATCH", "/api/v1/settings", {"reset_age_days": [1]}, "invalid_field"),
            ("PATCH", "/api/v1/settings", {"reset_age_days": True}, "invalid_field"),
            ("PATCH", "/api/v1/settings", {"auto_update": None}, "invalid_field"),
            ("PATCH", "/api/v1/settings", {"default_container_image_cleanup": None}, "invalid_field"),
            ("PATCH", "/api/v1/settings", {"default_container_image_cleanup_days": 7.5}, "invalid_field"),
        ]
        for method, path, body, code in cases:
            with self.subTest(path=path, body=body):
                answer = self.request(method, path, body)
                self.assertError(answer, 404 if code == "vm_not_found" else 400, code)
                self.assertRegex(answer[1]["error"]["message"], r"^[A-Z][\x20-\x7e]*$")

    def test_container_image_cleanup_validation_names_the_field(self):
        path = "/api/v1/vms/work/container-image-cleanup"
        for body, field in (({"enabled": "on"}, "enabled"), ({"days": "14"}, "days"), ({}, None)):
            with self.subTest(body=body):
                answer = self.request("PUT", path, body)
                self.assertError(answer, 400, "invalid_field")
                self.assertEqual(answer[1]["error"].get("field"), field)

    def test_vm_names_in_paths(self):
        for path in ("/api/v1/vms/Work", "/api/v1/vms/x/reset", "/api/v1/vms/--all/reset", "/api/v1/vms/../reset"):
            with self.subTest(path=path):
                self.assertError(self.request("POST", path, {}), 404, "not_found")

    def test_image_names_in_paths(self):
        for path in ("/api/v1/images/Base/containerfile", "/api/v1/images/-x/containerfile",
                     "/api/v1/images/../containerfile", "/api/v1/images/base/containerfile/x",
                     "/api/v1/images/base%2F..%2Fx/containerfile"):
            with self.subTest(path=path):
                self.assertError(self.request("GET", path), 404, "not_found")
        # read only
        self.assertError(self.request("POST", "/api/v1/images/base/containerfile", {}), 405, "method_not_allowed")


# --- errors from agentbox ---------------------------------------------------------------

def server_module():
    loader = importlib.machinery.SourceFileLoader("agentbox_web", SERVER)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def backend():
    """The backend as a module, loaded once: its table of agentbox's codes (AGENTBOX_ERRORS)."""
    global _server
    if _server is None:
        _server = server_module()
    return _server


_server = None


class RefusalTest(RoutesTest):
    """ADR 0012: the backend answers agentbox's refusal with the status of its code and its
    English message, agentbox's own words only as detail, and the field and parameters the UI
    words it with. Here the real CLI refuses, as it does at the Host for the same arguments."""

    def refused(self, method, path, body=None):
        """The answer to a request agentbox refused; its detail is what the CLI says at the Host to
        the same arguments (run again as root there: a refusal changes nothing it would see)."""
        calls = len(self.cli_calls())
        answer = self.request(method, path, body)
        [argv] = self.cli_calls()[calls:]
        code, out, err = self.run_agentbox(*argv, stdin=self.cli_stdins()[-1])
        self.assertNotEqual(code, 0, out)
        said = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(answer[1]["error"]["code"], said["error"], answer[1])
        self.assertEqual(answer[1]["error"].get("detail"), said["message"][:500])
        return answer

    def test_codes_become_statuses(self):
        def stopped(t):
            t.scenario(vms={"priv": {"state": "shut off"}})

        def unreadable(rel):
            return lambda t: t.write(rel, "broken")

        cases = [
            # (state before, method, path, body, status, code)
            (None, "POST", "/api/v1/vms/lab/reset", {}, 404, "vm_not_found"),
            (None, "POST", "/api/v1/vms", {"name": "work"}, 409, "vm_exists"),
            (None, "POST", "/api/v1/vms", {"name": "status"}, 400, "name_reserved"),
            (stopped, "GET", "/api/v1/vms/priv/logs", None, 409, "vm_not_running"),
            (lambda t: t.scenario(agent_down=True), "GET", "/api/v1/vms/work/logs", None, 503,
             "guest_agent_unavailable"),
            (lambda t: t.scenario(responses=[{"stdout": "", "exitcode": 124}]), "GET", "/api/v1/vms/work/logs", None,
             504, "vm_query_timeout"),
            (lambda t: t.scenario(responses=[{"exitcode": 1, "stderr": "journalctl: broken"}]), "GET",
             "/api/v1/vms/work/logs", None, 502, "vm_journal_failed"),
            (None, "GET", "/api/v1/vms/work/logs?lines=x", None, 400, "invalid_argument"),
            (None, "POST", "/api/v1/allowlist", {"scope": "work", "domain": "evil.example"}, 409, "domain_suspicious"),
            (None, "POST", "/api/v1/allowlist/all/x.org/extend", {"duration": "1h"}, 404, "allowlist_entry_not_found"),
            (unreadable(WATCHLIST), "POST", "/api/v1/allowlist", {"scope": "work", "domain": "x.org"}, 409,
             "watchlist_unreadable"),
            (None, "POST", "/api/v1/watchlist/entries", {"domain": "x.org", "category": "nope"}, 400,
             "invalid_category"),
            (None, "PUT", "/api/v1/watchlist/entries/x.org/note", {"note": ""}, 404, "watchlist_entry_not_found"),
            (None, "DELETE", "/api/v1/watchlist/legitimate/github.com", None, 409, "builtin_entry"),
            (None, "PUT", "/api/v1/watchlist/legitimate/x.org/note", {"note": "x"}, 404,
             "legitimate_domain_not_found"),
            (unreadable(LEGITIMATE), "POST", "/api/v1/watchlist/legitimate", {"domain": "x.org"}, 409,
             "legitimate_unreadable"),
            (None, "GET", "/api/v1/images/all/containerfile", None, 400, "invalid_image"),
            (None, "DELETE", "/api/v1/github-app/777", None, 404, "github_app_not_found"),
            (lambda t: t.scenario(vms={"work": {"start_fails": "active"}}), "POST", "/api/v1/vms/work/reset", {}, 500,
             "reset_start_failed"),
            (lambda t: t.scenario(vms={"work": {"pinned_backing": "/var/lib/agentbox/images/base-20261020.qcow2"}}),
             "POST", "/api/v1/vms/work/reset", {}, 500, "build_mismatch"),
            (lambda t: t.scenario(vms={"priv": {"state": "shut off", "start_fails": True}}), "POST",
             "/api/v1/vms/priv/start", {}, 500, "action_failed"),
        ]
        for before, method, path, body, status, code in cases:
            with self.subTest(code=code):
                self.scenario()
                self.write(WATCHLIST, record(watch("evil.example")))
                if os.path.exists(self.path(LEGITIMATE)):
                    os.remove(self.path(LEGITIMATE))
                if before:
                    before(self)
                answer = self.refused(method, path, body)
                self.assertError(answer, status, code)
                self.assertEqual(answer[1]["error"]["message"], backend().AGENTBOX_ERRORS[code][1])
                self.assertNotIn("field", answer[1]["error"])
                self.assertNotIn("params", answer[1]["error"])

    def test_memory_limit_refusals(self):
        # out of range (set-memory, create) names the field
        for method, path, body in (("PUT", "/api/v1/vms/work/memory", {"memory_mib": 512}),
                                   ("POST", "/api/v1/vms", {"name": "lab", "memory_mib": 512})):
            with self.subTest(path=path):
                answer = self.refused(method, path, body)
                self.assertError(answer, 400, "invalid_memory")
                self.assertEqual(answer[1]["error"]["field"], "memory_mib")
        # a paused VM must be started first
        self.root_runs("pause", "work")
        answer = self.refused("PUT", "/api/v1/vms/work/memory", {"memory_mib": 16384})
        self.assertError(answer, 409, "vm_paused")
        self.assertNotIn("field", answer[1]["error"])
        # saved, but libvirt refused the definition: the UI says that regenerate finishes it (not
        # compared with a run at the Host: run again, the limit is saved and nothing is refused)
        self.root_runs("start", "work")
        self.scenario(virt_install_fails=["agentbox-work"])
        answer = self.request("PUT", "/api/v1/vms/work/memory", {"memory_mib": 16384})
        self.assertError(answer, 500, "memory_not_applied")
        self.assertIn("agentbox regenerate finishes it", answer[1]["error"]["detail"])
        self.assertEqual(self.vm_record()["memory_mib"], 16384)

    def test_container_image_cleanup_refusals(self):
        path = "/api/v1/vms/work/container-image-cleanup"
        for vm, body, status, error, field in (
                ("work", {"days": 400}, 400, "invalid_cleanup_days", "days"),
                ("work", {"days": -1}, 400, "invalid_cleanup_days", "days"),
                ("lab", {"enabled": True}, 404, "vm_not_found", None)):
            with self.subTest(body=body, vm=vm):
                answer = self.refused("PUT", path.replace("work", vm), body)
                self.assertError(answer, status, error)
                self.assertEqual(answer[1]["error"]["message"], backend().AGENTBOX_ERRORS[error][1])
                self.assertEqual(answer[1]["error"].get("field"), field)

    def test_hold_time_refusals(self):
        path = "/api/v1/vms/work/hold-time"
        for vm, body, status, error, field in (
                ("work", {"seconds": 121}, 400, "invalid_hold_seconds", "seconds"),
                ("lab", {"seconds": 5}, 404, "vm_not_found", None)):
            with self.subTest(body=body, vm=vm):
                answer = self.refused("PUT", path.replace("work", vm), body)
                self.assertError(answer, status, error)
                self.assertEqual(answer[1]["error"]["message"], backend().AGENTBOX_ERRORS[error][1])
                self.assertEqual(answer[1]["error"].get("field"), field)
        answer = self.refused("DELETE", "/api/v1/vms/lab/hold-time")
        self.assertError(answer, 404, "vm_not_found")
        # checked before agentbox runs: a negative number would read as an option there
        calls = len(self.cli_calls())
        answer = self.request("PUT", path, {"seconds": -1})
        self.assertError(answer, 400, "invalid_hold_seconds")
        self.assertEqual(answer[1]["error"]["field"], "seconds")
        for body in ({}, {"seconds": "5"}, {"seconds": True}, {"seconds": 5.5}, {"seconds": None}):
            with self.subTest(body=body):
                answer = self.request("PUT", path, body)
                self.assertError(answer, 400, "invalid_field")
                self.assertEqual(answer[1]["error"]["field"], "seconds")
        self.assertEqual(len(self.cli_calls()), calls)
        self.assertNotIn("hold_seconds", self.vm_record())

    def test_vm_variable_refusals_name_the_variable(self):
        # the UI says which variable a Safeguard or Agent Box needs, or which is too long
        for env, error, params in (({"NODE_OPTIONS": ""}, "env_name_reserved", {"name": "NODE_OPTIONS"}),
                                   ({"BIG": "x" * 5000}, "env_too_large", {"name": "BIG"}),
                                   ({f"V{i}": "x" for i in range(65)}, "env_too_large", None),
                                   ({"A": "a\x1b[31mb"}, "invalid_env_value", {"name": "A"})):
            with self.subTest(error=error, params=params):
                answer = self.refused("PUT", "/api/v1/vms/work/env", {"env": env})
                self.assertError(answer, 400, error)
                self.assertEqual((answer[1]["error"]["field"], answer[1]["error"].get("params")), ("env", params))
        self.assertFalse(self.vm_record().get("env"))

    def test_ssh_access_refusals_pass_through(self):
        self.root_runs("add-ssh-key", "work", stdin=LAPTOP + "\n")
        for line, status, error in (("ssh-ed25519 AAAA", 400, "ssh_key_invalid"),
                                    (key("ssh-dss"), 400, "ssh_key_type_refused"),
                                    ('command="/bin/true" ' + PHONE, 400, "ssh_key_options_refused"),
                                    (LAPTOP, 409, "ssh_key_duplicate")):
            with self.subTest(error=error):
                answer = self.refused("POST", "/api/v1/vms/work/ssh-keys", {"key": line})
                self.assertError(answer, status, error)
        answer = self.refused("POST", "/api/v1/vms/work/ssh-keys/remove", {"fingerprint": fingerprint(PHONE)})
        self.assertError(answer, 404, "ssh_key_not_found")
        self.assertEqual([k["fingerprint"] for k in self.vm_record()["ssh_keys"]], [LAPTOP_FP])

    def test_what_a_pattern_breaks_goes_to_the_ui(self):
        # which rule, or which host of the breadth check's sample, so the UI can word it
        answer = self.refused("POST", "/api/v1/watchlist/entries", {"regex": "(a+)+", "category": "c2"})
        self.assertError(answer, 400, "invalid_pattern")
        self.assertEqual(answer[1]["error"]["params"], {"reason": "nested-quantifier"})
        answer = self.refused("POST", "/api/v1/allowlist", {"scope": "work", "regex": ".*", "confirm": True})
        self.assertError(answer, 400, "pattern_too_broad")
        self.assertEqual(answer[1]["error"]["params"], {"host": "google.com"})


class ErrorTest(RealCliTest):
    """How the backend reads agentbox's failure, with injected answers (respond): a crash, an
    answer that is no JSON, a code or a parameter a route cannot bring about from the real CLI
    here."""

    def setUp(self):
        super().setUp()
        self.login()

    def fails(self, stderr, exitcode=1, method="POST", path="/api/v1/vms/work/reset", body=None):
        self.respond("", stderr=stderr, exitcode=exitcode)
        return self.request(method, path, {} if body is None and method != "GET" else body)

    def test_codes_become_statuses(self):
        cases = [
            # needs a shutdown that ends with the VM running again, after the Host's shutdown timeout
            ("vm_not_off", "work: the VM is not off (running), the System disk stays unchanged", 409),
            # the backend refuses an unknown key itself, so agentbox's own refusal never comes back
            ("unknown_setting", "unknown setting: x", 400),
            # what the backend never passes: agentbox refuses it from the Control Room
            ("control_room_refused", "--mine is only for the CLI at the Host", 500),
            # the hourly cleanup raises them, no route
            ("container_image_cleanup_missing", "work: the VM's Build has no Container image cleanup yet", 409),
            ("container_image_cleanup_failed", "work: the Container image cleanup in the VM failed (x)", 502),
            # the Build of a VM without SSH access in its Image, 16 keys or 64 KiB of them
            ("ssh_missing", "work: the VM's Build has no SSH access yet", 409),
            ("ssh_keys_too_many", "at most 16 SSH keys per VM", 409),
            ("ssh_keys_too_large", "the SSH keys of a VM take at most 64512 bytes together", 409),
        ]
        for error, message, status in cases:
            with self.subTest(error=error):
                answer = self.fails(failure(error, message, vm="work"))
                self.assertError(answer, status, error)
                # agentbox's own text only as detail
                self.assertEqual(answer[1]["error"]["detail"], message)
                self.assertNotIn("field", answer[1]["error"])

    def test_the_code_decides_not_the_wording(self):
        # a message that names a missing VM, but the code says what happened
        answer = self.fails(failure("invalid_argument", "No such VM: lab"))
        self.assertError(answer, 400, "invalid_argument")
        answer = self.fails(failure("vm_not_found", "anything at all"))
        self.assertError(answer, 404, "vm_not_found")

    def test_agentbox_s_own_line_counts(self):
        # programs agentbox ran may have written before it, the untrusted warning comes after
        stderr = "\n".join([failure("vm_not_found", "from a program agentbox ran"), "error: libvirt said x",
                            failure("vm_paused", "work is paused"),
                            "agentbox: 2 journal entries left out: no known writer wrote them"])
        answer = self.fails(stderr)
        self.assertError(answer, 409, "vm_paused")
        self.assertEqual(answer[1]["error"]["detail"], "work is paused")

    def test_without_a_code_the_exit_code_decides(self):
        cases = [
            ("agentbox: invalid value for --since: yesterday", 2, 400, "invalid_argument"),
            ("agentbox: priv: the VM is not running", 3, 409, "vm_not_running"),
            ("agentbox: priv: the guest agent does not answer", 4, 503, "guest_agent_unavailable"),
            ("agentbox: priv: query took too long", 5, 504, "vm_query_timeout"),
            ("agentbox: priv: journalctl fails in the VM", 6, 502, "vm_journal_failed"),
            ("agentbox: No such VM: lab", 1, 500, "action_failed"),
            ("error: Failed to start domain 'agentbox-work'", 1, 500, "action_failed"),
            ("Traceback (most recent call last):", 1, 500, "action_failed"),
            # half a line, or an object that is not a failure
            ('{"error": "vm_not_found", "mess', 3, 409, "vm_not_running"),
            (json.dumps({"error": "vm_not_found"}), 1, 500, "action_failed"),
            (json.dumps(["vm_not_found", "x"]), 1, 500, "action_failed"),
        ]
        for stderr, exitcode, status, code in cases:
            with self.subTest(stderr=stderr, exitcode=exitcode):
                self.assertError(self.fails(stderr, exitcode), status, code)
        answer = self.fails("agentbox: priv: the VM is not running", 3)
        self.assertEqual(answer[1]["error"]["detail"], "priv: the VM is not running")

    def test_a_code_the_table_does_not_know_is_action_failed(self):
        # agentbox named a code, so its exit code says nothing more: exit 3 is not vm_not_running
        for exitcode in (1, 2, 3, 4, 5, 6):
            with self.subTest(exitcode=exitcode):
                answer = self.fails(failure("something_new", "a new refusal", vm="work"), exitcode)
                self.assertError(answer, 500, "action_failed")
                self.assertEqual(answer[1]["error"]["detail"], "a new refusal")
                self.assertNotIn("field", answer[1]["error"])

    def test_only_parameters_in_their_own_form_go_to_the_ui(self):
        # the real ones: RefusalTest.test_what_a_pattern_breaks_goes_to_the_ui
        body = {"regex": "(a+)+", "category": "c2"}
        for stderr in (failure("invalid_pattern", "x", reason="<b>x</b>", pattern="(a+)+"),
                       failure("pattern_too_broad", "x", host=["google.com"]),
                       failure("vm_not_found", "No such VM: lab", vm="lab")):
            with self.subTest(stderr=stderr):
                self.assertNotIn("params", self.fails(stderr, path="/api/v1/watchlist/entries", body=body)[1]["error"])
        answer = self.fails(failure("invalid_pattern", "x", reason="nested-quantifier", pattern="(a+)+"),
                            path="/api/v1/watchlist/entries", body=body)
        self.assertEqual(answer[1]["error"]["params"], {"reason": "nested-quantifier"})

    def test_an_invalid_setting_names_only_a_known_field(self):
        # the real refusal: test_control_room_settings.SettingsApiTest.test_a_refusal_of_agentbox_is_passed_on
        settings = dict(method="PATCH", path="/api/v1/settings", body={"maintenance_time": "99:99"})
        answer = self.fails(failure("invalid_setting", "maintenance_time: invalid value 99:99",
                                    setting="maintenance_time", value="99:99"), **settings)
        self.assertError(answer, 400, "invalid_setting")
        self.assertEqual(answer[1]["error"]["field"], "maintenance_time")
        for params in ({"setting": "nokey"}, {}, {"setting": ["maintenance_time"]}):
            with self.subTest(params=params):
                answer = self.fails(failure("invalid_setting", "maintenance_time: invalid value", **params), **settings)
                self.assertError(answer, 400, "invalid_setting")
                self.assertNotIn("field", answer[1]["error"])

    def test_container_image_cleanup_refusals_the_route_cannot_bring_about(self):
        for error, message, status in (
                ("container_image_cleanup_missing", "The VM's Build has no Container image cleanup yet; build its "
                                                    "Image and reset the VM first", 409),
                ("container_image_cleanup_failed", "The Container image cleanup in the VM failed", 502)):
            with self.subTest(error=error):
                answer = self.fails(failure(error, "agentbox said no"), 1, method="PUT",
                                    path="/api/v1/vms/work/container-image-cleanup", body={"enabled": True})
                self.assertError(answer, status, error)
                self.assertEqual((answer[1]["error"]["message"], answer[1]["error"]["detail"]),
                                 (message, "agentbox said no"))
                self.assertNotIn("field", answer[1]["error"])

    def test_vm_variable_refusals_name_only_a_name(self):
        env = dict(method="PUT", path="/api/v1/vms/work/env", body={"env": {"NODE_OPTIONS": ""}})
        # the backend checks names as agentbox does, so agentbox's own invalid_env_name comes only so
        self.assertError(self.fails(failure("invalid_env_name", "x"), **env), 400, "invalid_env_name")
        # a name only in the form of one
        answer = self.fails(failure("env_name_reserved", "x", name="<b>x</b>"), **env)
        self.assertEqual(answer[1]["error"]["field"], "env")
        self.assertNotIn("params", answer[1]["error"])

    def test_the_command_that_finishes_an_ssh_change_only_in_its_own_form(self):
        remove = dict(path="/api/v1/vms/work/ssh-keys/remove", body={"fingerprint": LAPTOP_FP})
        # the UI names the command that finishes a change saved but not applied
        for finish in ("agentbox regenerate", "agentbox set-ssh work off", f"agentbox remove-ssh-key work {LAPTOP_FP}"):
            with self.subTest(finish=finish):
                answer = self.fails(failure("ssh_not_applied", "x", vm="work", finish=finish), **remove)
                self.assertError(answer, 500, "ssh_not_applied")
                self.assertEqual(answer[1]["error"]["params"], {"finish": finish})
        for finish in ("rm -rf /", "agentbox regenerate; reboot", "agentbox set-ssh work on"):
            with self.subTest(finish=finish):
                answer = self.fails(failure("ssh_not_applied", "x", vm="work", finish=finish), method="PUT",
                                    path="/api/v1/vms/work/ssh", body={"enabled": False})
                self.assertNotIn("params", answer[1]["error"])

    def test_long_details_are_cut(self):
        answer = self.fails(failure("action_failed", "x" * 2000))
        self.assertEqual(answer[1]["error"]["detail"], "x" * 500)

    def test_unreadable_answer(self):
        self.respond("not JSON")
        self.assertError(self.request("GET", "/api/v1/vms"), 502, "bad_agentbox_answer")


class PackageTest(unittest.TestCase):
    """The backend reads agentbox's files with the package's own readers, through its leaf
    modules only: never one that pulls in the CLI's commands (activity, images, github)."""

    LEAVES = {"agentbox", "agentbox.errors", "agentbox.paths", "agentbox.state_files", "agentbox.sanitize",
              "agentbox.commands", "agentbox.durations", "agentbox.ids",
              "agentbox.hostsetup", "agentbox.settings", "agentbox.version", "agentbox.registry",
              "agentbox.vmenv", "agentbox.safeguards", "agentbox.journal", "agentbox.times",
              "agentbox.list_records", "agentbox.footprint", "agentbox.sshkeys", "agentbox.sign_in_links",
              "agentbox.callers"}

    def test_it_imports_only_leaf_modules(self):
        code = ("import importlib.machinery, importlib.util, sys\n"
                "loader = importlib.machinery.SourceFileLoader('agentbox_web', sys.argv[1])\n"
                "loader.exec_module(importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader)))\n"
                "print(' '.join(m for m in sys.modules if m == 'agentbox' or m.startswith('agentbox.')))")
        out = subprocess.run([sys.executable, "-I", "-c", code, SERVER], capture_output=True, text=True,
                             check=True, timeout=30).stdout
        loaded = set(out.split())
        self.assertIn("agentbox.hostsetup", loaded)
        self.assertLessEqual(loaded, self.LEAVES)


class HeldBoundTest(unittest.TestCase):
    def test_what_is_remembered_of_held_destinations_stays_bounded(self):
        web = server_module()
        watch = web.Watch()
        # many VMs, each with its own budget: the dict still never outgrows its bound
        for i in range(web.HELD_MAX_KEPT * 3):
            watch.first_hold(f"vm{i}", "x.example")
            self.assertLessEqual(len(watch.held), web.HELD_MAX_KEPT)
        # one VM's endless names add nothing beyond its budget
        watch = web.Watch()
        notified = [watch.first_hold("work", f"a{i}.example") for i in range(1000)]
        self.assertEqual(notified.count(True), web.HELD_PER_VM)
        self.assertEqual(len(watch.held), web.HELD_PER_VM)


    def test_a_held_destination_is_notified_again_after_a_minute(self):
        """#39: the owner chose a minute, so a program retrying after a missed hold asks again."""
        web = server_module()
        self.assertEqual(web.HELD_REPEAT_SECONDS, 60)
        watch, now = web.Watch(), [1000.0]
        with mock.patch.object(web.time, "monotonic", lambda: now[0]):
            self.assertTrue(watch.first_hold("work", "new.example"))
            now[0] += 59
            self.assertFalse(watch.first_hold("work", "new.example"))
            now[0] += 2
            self.assertTrue(watch.first_hold("work", "new.example"))


class ErrorTableTest(unittest.TestCase):
    """The codes agentbox raises, the web service's table, the UI's translations and the
    API docs name the same codes."""

    @classmethod
    def setUpClass(cls):
        cls.web = server_module()

    def raised_codes(self):
        """The codes of every die() and Fail() in agentbox/: each has error=, a code (or a
        choice of codes) or one passed on from a failure it caught."""
        def literal(expr):
            if isinstance(expr, ast.Constant):
                return {expr.value}
            if isinstance(expr, ast.IfExp):
                return literal(expr.body) | literal(expr.orelse)
            return set()
        codes = set()
        folder = os.path.join(ROOT, "agentbox")
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".py") or name == "errors.py":
                continue
            with open(os.path.join(folder, name)) as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id in ("die", "Fail")):
                    continue
                with self.subTest(module=name, line=node.lineno):
                    error = [k.value for k in node.keywords if k.arg == "error"]
                    self.assertEqual(len(error), 1, "no error= code")
                    codes |= literal(error[0])
        return codes

    def test_every_code_agentbox_raises_has_a_status(self):
        raised = self.raised_codes()
        self.assertIn("vm_not_found", raised)
        self.assertEqual(raised - set(self.web.AGENTBOX_ERRORS), set())
        self.assertLessEqual(set(self.web.AGENTBOX_EXITS.values()), set(self.web.AGENTBOX_ERRORS))
        for code, (status, message) in self.web.AGENTBOX_ERRORS.items():
            with self.subTest(code=code):
                self.assertRegex(code, r"^[a-z][a-z_]*$")
                self.assertIn(status, (400, 404, 409, 422, 500, 501, 502, 503, 504))
                self.assertRegex(message, r"^[A-Z][\x20-\x7e]*$")

    def test_the_ui_translates_every_code_and_the_docs_name_it(self):
        with open(os.path.join(ROOT, "docs", "control-room-api.md")) as f:
            docs = f.read()
        for language in ("de", "en"):
            with open(os.path.join(ROOT, "web", "ui", "i18n", "locales", f"{language}.ts")) as f:
                block = re.search(r"\n  errors: \{\n(.*?)\n  \},", f.read(), re.S).group(1)
            translated = set(re.findall(r"^    ([a-z_]+): ", block, re.M))
            with self.subTest(language=language):
                self.assertEqual(set(self.web.AGENTBOX_ERRORS) - translated, set())
        for code in self.web.AGENTBOX_ERRORS:
            with self.subTest(code=code):
                self.assertIn(f"`{code}`", docs)


# --- live events from agentbox watch -----------------------------------------------------------

STATE = {"vms": [vm("work"), vm("priv", "paused")], "problems": []}


class EventsTest(V1Test):
    WATCH = [("vms", STATE), ("services", {"units": [{"unit": "ollama.service", "active": "active"}],
                                           "warnings": [{"code": "maintenance_timer_missing", "message": "m"}]}),
             ("host-reboot", {"needed": False, "packages": [], "checked": "2026-11-03T12:00:00Z"})]

    def setUp(self):
        super().setUp()
        self.login()

    def until_state(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            s = self.stream()
            blocks = [s.block() for _ in range(6)]
            s.close()
            if any(b.get("event") == "state" for b in blocks):
                return blocks
            time.sleep(0.1)
        self.fail("no state")

    def test_connect_gets_hello_then_the_current_state(self):
        blocks = self.until_state()
        self.assertEqual(blocks[0]["event"], "hello")
        names = [b["event"] for b in blocks[1:]]
        self.assertEqual([n for n in names if n != "host"], ["version", "watch", "state", "host-reboot", "services"])
        by = {b["event"]: json.loads(b["data"]) for b in blocks[1:]}
        self.assertEqual(by["state"], STATE)
        self.assertEqual(by["watch"]["running"], True)
        self.assertEqual(by["host-reboot"]["needed"], False)
        self.assertEqual(by["version"]["ui"], "nuxt")
        ids = [b["id"] for b in blocks[1:]]
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}-\d+", i) for i in ids))

    def test_vm_changes_are_events_and_update_the_snapshot(self):
        self.until_state()
        s = self.stream()
        s.event("state")
        self.watch_lines(("vm", vm("work", "stopped")))
        changed = s.event("vm")
        self.assertEqual(json.loads(changed["data"])["state"], "stopped")
        # a new connection gets the changed list
        fresh = self.stream()
        self.assertEqual([v["state"] for v in json.loads(fresh.event("state")["data"])["vms"]], ["stopped", "paused"])
        # and one that reconnects gets what it missed
        s.close()
        self.watch_lines(("vm", vm("priv", "running")))
        fresh.event("vm")
        again = self.stream(last_id=changed["id"])
        self.assertEqual(json.loads(again.block()["data"])["resumed"], True)
        self.assertEqual(json.loads(again.event("vm")["data"])["name"], "priv")

    def test_forwarded_events(self):
        self.until_state()
        s = self.stream()
        s.event("state")
        activity = {"time": "2026-11-03T12:00:01Z", "vm": "work", "actor": "x", "kind": "action", "action": "reset",
                    "outcome": "failed", "description": "Reset without start: interrupted", "code": "reset",
                    "params": {"no_start": "true"}, "error": "interrupted", "error_params": {}}
        log = {"unit": "agentbox-build@base.service", "target": "base", "image": "base", "build": "1", "entries": [],
               "cursor": None, "truncated": False}
        self.watch_lines(("activity", activity), ("build-log", log), ("unknown-later", {"x": 1}))
        self.assertEqual(json.loads(s.event("activity")["data"]), activity)
        self.assertEqual(json.loads(s.event("build-log")["data"]), log)

    def test_notifications(self):
        self.until_state()
        s = self.stream()
        s.event("state")
        self.watch_lines(
            ("alert", {"time": "t", "vm": "work", "domain": "paste.example:443", "signals": ["paste", "young"]}),
            ("github-token", {"time": "t", "vm": "work", "action": "issued", "repository": "a/b", "request": "a/b"}),
            ("github-token", {"time": "t", "vm": "work", "action": "refused", "request": "evil/repo",
                              "reason": "Owner evil not allowed"}),
            ("build", {"image": "base", "build": "20261103-120000", "status": "running", "step": "build"}),
            ("build", {"image": "rust", "build": "20261103-130000", "status": "failed", "error": "podman"}),
            ("build", {"image": "base", "build": "20261103-120000", "status": "rejected", "error": "npm"}),
            ("host-reboot", {"needed": True, "packages": ["kernel-core"], "checked": "t"}),
            ("host-reboot", {"needed": True, "packages": ["kernel-core"], "checked": "t2"}),
            # a Pause by an Alert (#11), and one that failed (no notification of its own)
            ("activity", {"time": "t", "vm": "work", "kind": "alert", "action": "alert.paused", "outcome": "ok",
                          "code": "alert.paused", "params": {"domain": "paste.example", "signals": "paste, young"},
                          "description": "Paused for an Alert: paste.example [paste,young]"}),
            ("activity", {"time": "t", "vm": "priv", "kind": "alert", "action": "alert.paused", "outcome": "failed",
                          "code": "alert.paused", "params": {"domain": "paste.example", "signals": "paste"},
                          "description": "Pause for an Alert failed"}))
        got = [json.loads(s.event("notification")["data"]) for _ in range(6)]
        self.assertEqual([(n["kind"], n["severity"], n["vm"]) for n in got], [
            ("alert", "critical", "work"), ("github-refused", "warning", "work"), ("build-failed", "warning", None),
            ("build-rejected", "critical", None), ("host-reboot", "warning", None), ("alert", "critical", "work")])
        self.assertEqual({k: got[5][k] for k in ("text", "domain", "signals", "paused")},
                         {"text": "work paused: it tried to reach paste.example (paste, young)",
                          "domain": "paste.example", "signals": ["paste", "young"], "paused": True})
        self.assertNotIn("paused", got[0])
        self.assertEqual(got[0]["text"], "work tried to reach paste.example:443 (paste, young)")
        self.assertEqual(got[1]["text"], "work: GitHub token refused for evil/repo")
        self.assertEqual(got[1]["detail"], "Owner evil not allowed")
        self.assertEqual(got[2]["text"], "Build rust-20261103-130000 failed; the previous Build stays in use")
        for n in got:
            self.assertRegex(n["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        # the second host-reboot (still needed) is no new notification
        later = [b for b in (s.block() for _ in range(8)) if b.get("event") == "notification"]
        self.assertEqual(later, [])

    def test_a_held_destination_is_notified_once_in_a_while(self):
        # #39: at once, and not again for each retry of the same VM
        self.until_state()
        s = self.stream()
        s.event("state")
        self.watch_lines(("held", {"time": "t", "vm": "work", "domain": "new.example", "seconds": 30}),
                         ("held", {"time": "t", "vm": "work", "domain": "new.example", "seconds": 30}),
                         ("held", {"time": "t", "vm": "priv", "domain": "new.example", "seconds": 30}),
                         ("held", {"time": "t", "vm": "work", "domain": "other.example", "seconds": 30}))
        got = [json.loads(s.event("notification")["data"]) for _ in range(3)]
        self.assertEqual([(n["kind"], n["severity"], n["vm"], n["domain"]) for n in got], [
            ("held", "warning", "work", "new.example"), ("held", "warning", "priv", "new.example"),
            ("held", "warning", "work", "other.example")])
        self.assertEqual((got[0]["text"], got[0]["seconds"]),
                         ("work wants to reach new.example, held for up to 30 s until it is allowed", 30))
        later = [b for b in (s.block() for _ in range(4)) if b.get("event") == "notification"]
        self.assertEqual(later, [])

    def test_many_distinct_held_destinations_notify_at_most_3_a_minute_per_vm(self):
        self.until_state()
        s = self.stream()
        s.event("state")
        self.watch_lines(*[("held", {"time": "t", "vm": "work", "domain": f"a{i}.x.example", "seconds": 30})
                           for i in range(40)],
                         ("held", {"time": "t", "vm": "priv", "domain": "p.example", "seconds": 30}))
        got = [json.loads(s.event("notification")["data"]) for _ in range(4)]
        self.assertEqual([(n["vm"], n["domain"]) for n in got], [
            ("work", "a0.x.example"), ("work", "a1.x.example"), ("work", "a2.x.example"), ("priv", "p.example")])
        later = [b for b in (s.block() for _ in range(4)) if b.get("event") == "notification"]
        self.assertEqual(later, [])

    def test_system(self):
        self.until_state()
        status, obj, _ = self.request("GET", "/api/v1/system")
        self.assertEqual(status, 200)
        self.assertEqual(obj["watch"]["running"], True)
        self.assertEqual(obj["host_reboot"]["needed"], False)
        self.assertEqual(obj["services"], [{"unit": "ollama.service", "active": "active"}])
        self.assertEqual(obj["warnings"], [{"code": "maintenance_timer_missing", "message": "m"}])
        self.assertEqual(obj["ui"]["ui"], "nuxt")

    def test_one_watch_for_every_client_and_never_a_call(self):
        self.until_state()
        for _ in range(3):
            self.stream().event("state")
        self.assertEqual(self.watch_starts(), 1)
        self.assertEqual(self.calls(), [])


class WatchRestartTest(V1Test):
    WATCH = [("vms", STATE)]
    # every watch, the first one too, ends by itself with exit 1; nothing kills one
    WATCH_CONF = {"exit": 1, "stderr": "agentbox: journalctl is missing"}

    def test_a_watch_that_ends_is_started_again(self):
        self.login()
        deadline = time.monotonic() + 15
        while self.watch_starts() < 3:
            self.assertLess(time.monotonic(), deadline, self.server_log())
            time.sleep(0.05)
        s = self.stream()
        status = json.loads(s.event("watch")["data"])
        self.assertGreaterEqual(status["restarts"], 2)
        self.assertEqual(status["last_exit"], 1)
        self.assertIn("agentbox watch ended (exit 1)", self.server_log())
        self.assertIn("agentbox watch: agentbox: journalctl is missing", self.server_log())
        # a watch that stays up again
        os.remove(os.path.join(self.dir, "watch.json"))
        deadline = time.monotonic() + 15
        while True:
            _, obj, _ = self.request("GET", "/api/v1/system")
            if obj["watch"]["running"]:
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)


# --- temperature ----------------------------------------------------------------------------

class TemperatureTest(V1Test):
    ENV = {"AGENTBOX_WEB_SAMPLE_SECONDS": "0.2"}

    def test_a_temperature_over_its_threshold_notifies_once(self):
        self.login()
        s = self.stream()
        s.event("host")
        self.write("sys/class/hwmon/hwmon4/temp1_input", "91000\n")
        n = json.loads(s.event("notification")["data"])
        self.assertEqual({k: n[k] for k in ("kind", "severity", "reading", "value", "threshold")},
                         {"kind": "temperature", "severity": "warning", "reading": "cpu.temp", "value": 91.0,
                          "threshold": 85})
        self.assertEqual(n["text"], "CPU temperature is 91 °C (threshold 85 °C)")
        blocks = [s.block() for _ in range(8)]
        self.assertNotIn("notification", [b.get("event") for b in blocks])
        # below and above again: a new one
        self.write("sys/class/hwmon/hwmon4/temp1_input", "50000\n")
        time.sleep(0.6)
        self.write("sys/class/hwmon/hwmon4/temp1_input", "90000\n")
        self.assertEqual(json.loads(s.event("notification", limit=200)["data"])["value"], 90.0)


# --- the UI -----------------------------------------------------------------------------------

class UiTest(V1Test):
    def get(self, path, headers=None):
        return self.request("GET", path, header=False, raw=True, headers=headers)

    def index(self):
        with open(os.path.join(self.ui, "index.html")) as f:
            return f.read()

    def test_index_with_csp_hashes_of_its_inline_scripts(self):
        status, body, resp = self.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(body.decode(), self.index())
        self.assertEqual(resp.getheader("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(resp.getheader("Cache-Control"), "no-cache")
        html = self.index()
        color = re.search(r"<script>(\"use strict\".*?)</script>", html, re.S).group(1)
        config = re.search(r"<script>(window\.__NUXT__.*?)</script>", html, re.S).group(1)
        style = re.search(r"<style>(.*?)</style>", html, re.S).group(1)
        csp = resp.getheader("Content-Security-Policy")
        self.assertEqual(csp, "default-src 'self'; style-src 'self' " + sha256(style) + "; script-src 'self' "
                         + " ".join(sorted([sha256(color), sha256(config)])) + "; img-src 'self' data:; "
                         "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                         "form-action 'none'")
        self.assertNotIn("unsafe", csp)

    def test_spa_fallback(self):
        for path in ("/vms/work", "/vms/work/log", "/settings?tab=x", "/allowlist/"):
            with self.subTest(path=path):
                status, body, resp = self.get(path)
                self.assertEqual((status, body.decode()), (200, self.index()))
                self.assertEqual(resp.getheader("Cache-Control"), "no-cache")

    def test_assets(self):
        cases = [("/_nuxt/entry.Bx3k9Q.js", "text/javascript; charset=utf-8", "public, max-age=31536000, immutable"),
                 ("/_nuxt/entry.Dk2a1.css", "text/css; charset=utf-8", "public, max-age=31536000, immutable"),
                 ("/_fonts/inter-latin.woff2", "font/woff2", "public, max-age=31536000, immutable"),
                 ("/favicon.ico", "image/x-icon", "no-cache")]
        for path, ctype, cache in cases:
            with self.subTest(path=path):
                status, body, resp = self.get(path)
                self.assertEqual(status, 200)
                with open(os.path.join(self.ui, path.lstrip("/")), "rb") as f:
                    self.assertEqual(body, f.read())
                self.assertEqual((resp.getheader("Content-Type"), resp.getheader("Cache-Control")), (ctype, cache))
                self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
                etag = resp.getheader("ETag")
                self.assertEqual(self.get(path, {"If-None-Match": etag})[0], 304)

    def test_missing_assets_are_404_not_html(self):
        for path in ("/_nuxt/gone.js", "/_fonts/x.woff2", "/robots.txt", "/x/../../etc/passwd", "/%2e%2e/key.pem",
                     "/_nuxt/..%2f..%2findex.html"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 404)

    def test_api_paths_are_never_the_ui(self):
        self.assertError(self.request("GET", "/api/whatever"), 401, "unauthenticated")
        self.assertError(self.request("GET", "/api/v1/whatever"), 401, "unauthenticated")

    def test_version_event_when_a_new_build_is_installed(self):
        self.login()
        s = self.stream()
        first = json.loads(s.event("version")["data"])
        self.assertEqual(first["version"], hashlib.sha256(self.index().encode()).hexdigest()[:16])
        self.assertEqual(self.request("GET", "/api/v1/version")[1]["version"], first["version"])
        # an update installs a new build: rpm writes each file under a temporary name and
        # renames it over the old one
        html = self.index().replace("placeholder-1", "placeholder-2").replace("light", "lite")
        with open(os.path.join(self.ui, "index.html;update"), "w") as f:
            f.write(html)
        os.replace(os.path.join(self.ui, "index.html;update"), os.path.join(self.ui, "index.html"))
        second = json.loads(s.event("version")["data"])
        self.assertNotEqual(second["version"], first["version"])
        self.assertEqual(second["version"], hashlib.sha256(html.encode()).hexdigest()[:16])
        # the new page and its CSP
        status, body, resp = self.get("/")
        self.assertEqual(body.decode(), html)
        color = re.search(r"<script>(\"use strict\".*?)</script>", html, re.S).group(1)
        self.assertIn(sha256(color), resp.getheader("Content-Security-Policy"))


class NoUiTest(V1Test):
    UI = False

    def test_without_a_build_the_pages_say_so_and_the_api_works(self):
        for path in ("/", "/vms/work", "/_nuxt/entry.Bx3k9Q.js"):
            with self.subTest(path=path):
                status, body, resp = self.request("GET", path, header=False, raw=True)
                self.assertEqual((status, body), (503, b"The Control Room UI is not installed on this Host.\n"))
                self.assertEqual(resp.getheader("Content-Type"), "text/plain; charset=utf-8")
                self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.login()
        self.assertEqual({k: v for k, v in self.request("GET", "/api/v1/version")[1].items() if k != "release"},
                         {"api": 1, "version": None, "ui": None, "installed": None})
        self.assertIn(f"UI: no build installed in {self.ui}", self.server_log())

    def test_a_build_installed_later_is_served_and_announced(self):
        self.login()
        s = self.stream()
        self.assertEqual(s.block()["event"], "hello")
        # whole at once, so the server never sees half a build
        shutil.copytree(UI_BUILD, self.ui + ".new")
        os.rename(self.ui + ".new", self.ui)
        version = json.loads(s.event("version")["data"])
        self.assertEqual(version["ui"], "nuxt")
        status, body, _ = self.request("GET", "/", header=False, raw=True)
        with open(os.path.join(self.ui, "index.html"), "rb") as f:
            self.assertEqual((status, body), (200, f.read()))
        self.assertEqual(version["version"], hashlib.sha256(body).hexdigest()[:16])


if __name__ == "__main__":
    unittest.main()
