"""Control Room backend (`web/agentbox-web`): the logs of a VM, Activity (the actor on every
agentbox call, sign-ins, the timeline). Its harness, ControlRoomTest, runs the server and the real
command helper it reaches agentbox through (command_helper_run.Helper, without root), with
fake_agentbox.py as the helper's agentbox, which plays only `agentbox watch`, and serves the other
test_control_room_* modules; RealCliTest runs the real CLI behind the helper instead (#264), as
every test that calls agentbox does.
The sign-ins (SignInActivityTest) are the server's own: no agentbox runs for them.

The real server runs on 127.0.0.1 with a throwaway certificate and password and no UI
build; the tests only look at HTTP responses of the API (/api/v1, docs/control-room-api.md),
what the CLI did (the VM's journal it read, the Activity it recorded with the actor, the timeline
it reads back), the server's stderr (which goes to the Host journal in production) and the entries
it sends to a stand-in for journald's socket (fake_journald.py), never to the Host's journal. The
arguments of the agentbox calls are checked where nothing else shows them: after every test of
RealCliTest each call against the helper's list and the call contract (assertCallsKeptTheContract),
here also the actor of a read, which records no Activity; and nothing runs for a request the server
refuses itself. That the server reports an answer that is no JSON without its content is
tested with an injected answer (respond): the real CLI never gives one.

Note: without the X-Agentbox header the server answers 403 without reading the request
body and closes the connection; with a non-empty body the client may then see a TCP reset
instead of the 403, so those tests send no body.

Run from the repo root: python3 -m unittest discover -s tests
"""
import http.client
import json
import os
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import real_cli  # noqa: E402
import served_port  # noqa: E402
from command_helper_run import Helper, fake_agentbox  # noqa: E402
from fake_journald import Journald  # noqa: E402
from journal_writers import write_passwd  # noqa: E402
from real_cli import NewVms, read_back, vm_log_entry  # noqa: E402

sys.path.insert(0, real_cli.REPO)
from agentbox import command_helper  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "web", "agentbox-web")
FAKE = os.path.join(ROOT, "tests", "fake_agentbox.py")
PASSWORD = "correct horse battery staple"
# who the CLI records as the actor of a request without a User-Agent (RealCliTest)
ACTOR = "unknown device (127.0.0.1)"
CODE = "orca://pair?code=SECRET"

conf = None  # TemporaryDirectory with cert.pem, key.pem, password


def setUpModule():
    global conf
    conf = tempfile.TemporaryDirectory()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-days", "1", "-subj", "/CN=t",
                    "-keyout", os.path.join(conf.name, "key.pem"), "-out", os.path.join(conf.name, "cert.pem")],
                   check=True, capture_output=True)
    r = subprocess.run([sys.executable, "-I", SERVER, "--hash-password"], input=PASSWORD + "\n",
                       capture_output=True, text=True, check=True)
    with open(os.path.join(conf.name, "password"), "w") as f:
        f.write(r.stdout)


def tearDownModule():
    conf.cleanup()


def failure(error, message, **params):
    """What agentbox writes on stderr when a call with --json fails (agentbox/cli.py)."""
    return json.dumps({"error": error, "message": message, "params": params})


class ControlRoomTest(unittest.TestCase):
    HELPER_LIMITS = {}          # the command helper's limit seams (command_helper_run.Helper)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        # the server reads agentbox's files (the Settings) as agentbox does, under AGENTBOX_ROOT:
        # never the Host's
        self.root = os.path.join(self.dir, "root")
        self.settings = os.path.join(self.root, "etc", "agentbox", "settings.json")
        os.makedirs(os.path.dirname(self.settings))
        self.stderr_path = os.path.join(self.dir, "server.err")
        self.journald = Journald(os.path.join(self.dir, "journal.socket"))
        self.addCleanup(self.journald.close)
        self.ssl = ssl._create_unverified_context()
        self.lay_out()
        self.start_helper()
        self.start_server()
        self.wait_for_server()
        self.cookie = None
        self.user_agent = None

    def lay_out(self):
        """What the server finds under AGENTBOX_ROOT when it starts: here only the directory of the
        Settings (RealCliTest: the Host of real_cli.py)."""

    def start_helper(self):
        """The command helper the server runs agentbox through, stopped after the server."""
        self.helper = Helper(self.dir, self.root, self.agentbox_program(), path=self.helper_path(),
                             **self.HELPER_LIMITS)
        self.addCleanup(self.helper.stop)

    def agentbox_program(self):
        """What the helper runs as agentbox: fake_agentbox.py with its files here."""
        return fake_agentbox(self.dir)

    def helper_path(self):
        return os.environ["PATH"]

    def server_env(self):
        return dict(os.environ,
                    AGENTBOX_ROOT=self.root,
                    AGENTBOX_WEB_CONF=conf.name, AGENTBOX_WEB_UI=os.path.join(self.dir, "ui"),
                    AGENTBOX_WEB_BIND="127.0.0.1", AGENTBOX_WEB_PORT="0",
                    AGENTBOX_WEB_JOURNAL=self.journald.path,
                    **self.helper.backend_env())

    def start_server(self):
        """The server, its stderr in a new server.err; it may stop at once (wait_for_server)."""
        with open(self.stderr_path, "w") as err:
            # stdin /dev/null, as systemd gives the service: a call of agentbox without input gets it
            # its own process group: stopping it also ends the agentbox watch it starts at once
            self.server = subprocess.Popen([sys.executable, "-I", SERVER], env=self.server_env(),
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                           start_new_session=True)
        self.addCleanup(self.stop_server, self.server)

    def tearDown(self):
        self.stop_server()

    def stop_server(self, server=None):
        """The server and every process it started end before the test's directory goes: a
        child still starting (watch) would write into it while it is removed. Once per server: its
        group's id may belong to another test's server later."""
        server = server or self.server
        if getattr(server, "group_ended", False):
            return
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        deadline = time.monotonic() + 10
        while True:
            try:
                os.killpg(server.pid, signal.SIGKILL)
            except ProcessLookupError:
                server.group_ended = True
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"processes of the server's group {server.pid} do not end")
            time.sleep(0.02)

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

    def request(self, method, path, body=None, header=True):
        """(status, JSON answer, response) of one request; body None sends none."""
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ssl, timeout=60)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if header:
            headers["X-Agentbox"] = "1"
        if self.cookie:
            headers["Cookie"] = self.cookie
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
            return resp.status, json.loads(payload) if payload else None, resp
        finally:
            conn.close()

    def get(self, path):
        return self.request("GET", path)[:2]

    def login(self):
        status, obj, resp = self.request("POST", "/api/v1/session", {"password": PASSWORD})
        self.assertEqual(status, 200, obj)
        self.cookie = resp.getheader("Set-Cookie").split(";")[0]

    def assertError(self, answer, status, code):
        """The v1 error format: {"error": {"code", "message", ...}}."""
        self.assertEqual(answer[0], status, answer[1])
        self.assertEqual(answer[1]["error"]["code"], code)


class RealCliTest(real_cli.Host, ControlRoomTest):
    """ControlRoomTest with the real CLI as agentbox (#264): each route runs bin/agentbox through
    the command helper as the Control Room does (SUDO_USER agentbox-web, which the helper sets, so
    agentbox's own checks for the Control Room apply), on the Host of real_cli.py under
    AGENTBOX_ROOT with the CLI tests' fakes on PATH; the CLI gets the helper's environment, and of
    real_cli's only where the fakes find their files and TZ. A test lays out state with real_cli.Host's
    helpers (write, add_vms, scenario, or run_agentbox as root at the Host) and checks the
    outcome: the answer, the files after it (read, snapshot), the fakes' calls (calls) and the
    CLI's Activity (self.activity, its journal). Only `agentbox watch` stays fake_agentbox.py's
    stream (watch.jsonl, watch.json), and so do the answers a test injects with respond(): what
    the real CLI never does, such as echo a secret. After every test each call the server made
    must have kept the call contract (assertCallsKeptTheContract)."""

    def lay_out(self):
        super().lay_out()
        self.activity = Journald(self.path("run/systemd/journal.agentbox/socket"))
        self.addCleanup(self.activity.close)
        env = {k: v for k, v in self.cli_env().items() if k in ("FAKE_VIRSH_DIR", "FAKE_DIR", "TZ")}
        real_cli.script(self.cli_program(), f'''#!{sys.executable} -I
# agentbox as the command helper runs it for the Control Room. Each call but watch is noted in
# cli-calls.jsonl, its arguments and what it got on stdin, for cli_calls() and cli_stdins(); it
# then runs the real CLI with that stdin, or fake_agentbox.py while a test injects an answer
# (respond). With a file hold-<command> it first notes its PID in held and waits for release.
import json, os, sys, time
os.environ.update({env!r}, FAKE_AGENTBOX_DIR={self.dir!r})
if sys.argv[1:2] == ["watch"]:
    os.execv(sys.executable, [sys.executable, "-I", {FAKE!r}, *sys.argv[1:]])
data = sys.stdin.buffer.read()
with open({self.path_of_cli_calls()!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": data.decode("utf-8", "surrogateescape")}}) + "\\n")
if os.path.exists(os.path.join({self.dir!r}, "hold-" + sys.argv[1])):
    with open(os.path.join({self.dir!r}, "held"), "w") as f:
        f.write(str(os.getpid()))
    while not os.path.exists(os.path.join({self.dir!r}, "release")):
        time.sleep(0.02)
if data:
    # the same stdin again: a request's body is at most 8 KiB, which fits into a pipe
    r, w = os.pipe()
    os.write(w, data)
    os.close(w)
    os.dup2(r, 0)
    os.close(r)
if os.path.exists(os.path.join({self.injected()!r}, "response.json")):
    os.environ["FAKE_AGENTBOX_DIR"] = {self.injected()!r}
    os.execv(sys.executable, [sys.executable, "-I", {FAKE!r}, *sys.argv[1:]])
os.execv({real_cli.AGENTBOX!r}, [{real_cli.AGENTBOX!r}, *sys.argv[1:]])
''')

    def cli_program(self):
        return os.path.join(self.dir, "helper-agentbox")

    def agentbox_program(self):
        return self.cli_program()

    def helper_path(self):
        return self.cli_env()["PATH"]

    def path_of_cli_calls(self):
        return os.path.join(self.dir, "cli-calls.jsonl")

    def injected(self):
        """Where fake_agentbox.py finds the answer a test injects (respond), apart from watch's files."""
        return os.path.join(self.dir, "injected")

    def recorded_cli_calls(self):
        try:
            with open(self.path_of_cli_calls()) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def cli_calls(self):
        """The arguments of each agentbox call the server made, but watch, in order: what a
        test checks where argv is the contract, or that a refused request ran nothing."""
        return [c["argv"] for c in self.recorded_cli_calls()]

    def cli_stdins(self):
        """What each of these calls got on stdin, in the same order ("" for none): where a
        secret goes, its only way to agentbox."""
        return [c["stdin"] for c in self.recorded_cli_calls()]

    def respond(self, stdout=None, stderr="", exitcode=0):
        """From now on fake_agentbox.py answers agentbox's calls with this instead of the CLI: an
        injected answer, for what the real CLI never does."""
        os.makedirs(self.injected(), exist_ok=True)
        r = {"stderr": stderr, "exitcode": exitcode}
        if stdout is not None:
            r["stdout"] = stdout if isinstance(stdout, str) else json.dumps(stdout)
        with open(os.path.join(self.injected(), "response.json"), "w") as f:
            json.dump(r, f)

    def tearDown(self):
        try:
            self.assertCallsKeptTheContract()
        finally:
            super().tearDown()

    def assertCallsKeptTheContract(self):
        """Every call of agentbox the server made, after every test: one of the command helper's
        list first (agentbox/command_helper.py) and the actor right after it (a read records no
        Activity, so only here does its actor show), --json (so that a failure names its code,
        ADR 0012), and never --force (ADR 0009: what needs it is the CLI's at the Host)."""
        for argv in self.cli_calls():
            self.assertIn(argv[0], command_helper.COMMANDS, argv)
            self.assertRegex(argv[1] if len(argv) > 1 else "", r"^--actor=[^\n]+ \(127\.0\.0\.1\)\Z", argv)
            self.assertIn("--json", argv)
            self.assertFalse([a for a in argv if a.startswith("--force")], argv)

    def server_env(self):
        return {**super().server_env(), **self.cli_env()}

    def at_the_host(self, *args, stdin=None):
        """agentbox's own JSON answer to these arguments, as root at the Host gets it."""
        code, out, err = self.run_agentbox(*args, "--json", stdin=stdin)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def actions(self):
        """(action, outcome, actor) of every entry the CLI recorded in the Activity."""
        return [(e.get("AGENTBOX_ACTION"), e.get("AGENTBOX_OUTCOME"), e.get("AGENTBOX_ACTOR"))
                for e in self.activity.entries()]

    def forget_activity(self):
        """No Activity entry so far counts for actions(): those of a test's setup as root."""
        self.activity.raw()
        self.activity.datagrams.clear()


class LogsTest(NewVms, RealCliTest):
    """#8: GET /api/v1/vms/<vm>/logs maps its query onto `agentbox logs`, always with --json, which
    reads the VM's journal through the guest agent (fake_virsh.py: what journalctl in the VM prints,
    and the arguments it got); the answer is agentbox's JSON, and nothing of it reaches the server's
    log."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()

    def setUp(self):
        super().setUp()
        self.login()

    def in_the_vm(self, *messages, **response):
        """The VM's journal: journalctl in it prints a record per message, with the cursor c<n>."""
        self.scenario(responses=[{"entries": [vm_log_entry(m, __CURSOR=f"c{i}") for i, m in enumerate(messages)],
                                  **response}])

    def logs(self, query="", vm="priv"):
        return self.get(f"/api/v1/vms/{vm}/logs" + (f"?{query}" if query else ""))

    def query_in_vm(self, **params):
        """What journalctl in the VM got for a request with these query parameters, which succeeded."""
        status, obj = self.logs(urlencode(params))
        self.assertEqual(status, 200, obj)
        return self.journalctl_in_vm()

    def assert_refused(self, param, value, option, shown=None):
        """agentbox refuses the value of one option, whole as it was given (shown: as agentbox
        names it, without control characters): nothing runs in the VM."""
        before = len(self.calls("guest-exec"))
        answer = self.request("GET", "/api/v1/vms/priv/logs?" + urlencode({param: value}))
        self.assertError(answer, 400, "invalid_argument")
        self.assertEqual(answer[1]["error"]["detail"], f"priv: invalid value for {option}: {shown or value}")
        self.assertEqual(len(self.calls("guest-exec")), before)

    def test_without_filters_the_latest_lines_of_the_current_boot(self):
        self.in_the_vm("Orca ready")
        self.assertEqual(self.logs(), (200, {
            "vm": "priv", "entries": [{"time": "2025-10-29T10:00:00.123456Z", "unit": "agentbox-orca.service",
                                       "identifier": "orca", "priority": 6, "message": "Orca ready", "boot": "b1",
                                       "cursor": "c0"}],
            "cursor": "c0", "truncated": False}))
        args = self.journalctl_in_vm()
        self.assertIn("--boot=0", args)
        self.assertIn("--lines=200", args)

    def test_each_filter_reaches_journalctl_in_the_vm(self):
        cases = {
            "unit": ("agentbox-orca.service", "--unit=agentbox-orca.service"),
            "priority": ("warning", "--priority=warning"),
            "since": ("-1h", "--since=-1h"),
            "until": ("2025-10-29 10:00", "--until=2025-10-29 10:00:00 UTC"),
            "grep": ("Orca ready", "--grep=Orca ready"),
            "lines": ("50", "--lines=50"),
            "after_cursor": ("s=1a;i=7;b=b1", "--after-cursor=s=1a;i=7;b=b1"),
        }
        for param, (value, arg) in cases.items():
            with self.subTest(param=param):
                self.assertIn(arg, self.query_in_vm(**{param: value}))
        # every boot: journalctl is not limited to one; after a cursor, every newer line
        self.assertFalse([a for a in self.query_in_vm(boot="all") if a.startswith("--boot")])
        self.assertFalse([a for a in self.query_in_vm(after_cursor="c3") if a.startswith("--lines")])

    def test_empty_and_blank_filters_are_dropped(self):
        # agentbox refuses an empty --unit, --grep or --since
        self.assertEqual(self.query_in_vm(unit="", grep="   ", since=""), self.query_in_vm())

    def test_values_are_forwarded_stripped(self):
        # agentbox refuses a unit with spaces
        args = self.query_in_vm(unit="  agentbox-orca.service  ", grep=" error ")
        self.assertIn("--unit=agentbox-orca.service", args)
        self.assertIn("--grep=error", args)

    def test_unknown_parameters_are_not_forwarded(self):
        # agentbox would refuse any of these as an option
        args = self.query_in_vm(**{"search": "x", "output": "verbose", "--output": "cat", "after-cursor": "c",
                                   "json": "0", "ctx": "work", "D": "/var/log"})
        self.assertEqual(args, self.query_in_vm())

    def test_value_starting_with_dash_stays_a_value(self):
        args = self.query_in_vm(grep="--output=cat", since="-1d")
        self.assertIn("--grep=--output=cat", args)
        self.assertIn("--since=-1d", args)
        self.assertEqual([a for a in args if a.startswith("--output")], ["--output=json"])
        # refused as the unit's value, not taken for an option -x
        self.assert_refused("unit", "-x", "--unit")

    def test_control_characters_in_values_stay_inside_one_argument(self):
        # agentbox refuses each as the value of its option; split up, it would name an unknown option
        for param, value, option, shown in (("since", "1\n--output=cat", "--since", "1--output=cat"),
                                            ("priority", "3 --all", "--priority", None),
                                            ("after_cursor", "a --b", "--after-cursor", None)):
            with self.subTest(option=option):
                self.assert_refused(param, value, option, shown)

    def test_a_repeated_filter_is_refused(self):
        self.assertError(self.request("GET", "/api/v1/vms/priv/logs?unit=a&unit=b"), 400, "invalid_query")
        self.assertEqual(self.cli_calls(), [])

    def test_any_vm_name_goes_to_agentbox_which_knows_the_registry(self):
        # a VM created after the server started
        code, _, err = self.run_agentbox("create", "lab")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.run_agentbox("start", "lab")[0], 0)
        self.in_the_vm("Orca ready")
        status, obj = self.logs(vm="lab")
        self.assertEqual((status, obj["vm"], [e["message"] for e in obj["entries"]]), (200, "lab", ["Orca ready"]))
        answer = self.request("GET", "/api/v1/vms/other/logs")
        self.assertError(answer, 404, "vm_not_found")
        self.assertEqual(answer[1]["error"]["detail"], "No such VM: other")

    def test_response_body_is_the_json_from_agentbox(self):
        self.in_the_vm("Orca ready", "second line", "third line")
        status, obj = self.logs("lines=2")
        self.assertEqual(status, 200, obj)
        code, out, err = self.run_agentbox("logs", "priv", "--lines=2", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(obj, json.loads(out))
        self.assertEqual(([e["message"] for e in obj["entries"]], obj["cursor"], obj["truncated"]),
                         (["Orca ready", "second line"], "c1", True))

    def test_log_content_and_pairing_code_are_not_written_to_the_server_log(self):
        # truncated: agentbox says so on stderr as well
        self.in_the_vm("Orca ready", f"Pairing: {CODE}", "secret log line", truncated=True)
        status, obj = self.logs("grep=Pairing")
        self.assertEqual(status, 200, obj)
        self.assertIn("secret log line", json.dumps(obj))
        # agentbox hides the code itself
        self.assertIn("Pairing: orca://pair?[hidden]", [e["message"] for e in obj["entries"]])
        self.assertNotIn("SECRET", json.dumps(obj))
        log = self.server_log()
        for secret in (CODE, "SECRET", "Orca ready", "secret log line", "Pairing", "entries", "truncated"):
            self.assertNotIn(secret, log)

    def test_invalid_json_from_agentbox_is_an_error_without_its_content(self):
        # injected: the real CLI always answers --json with JSON
        self.respond(f"no JSON {CODE}")
        answer = self.request("GET", "/api/v1/vms/priv/logs")
        self.assertError(answer, 502, "bad_agentbox_answer")
        self.assertNotIn("SECRET", json.dumps(answer[1]))
        self.assertNotIn("SECRET", self.server_log())

    def test_failure_text_of_logs_is_not_written_to_the_server_log(self):
        self.scenario(responses=[{"stdout": "", "exitcode": 1, "stderr": "secret text from the VM"}])
        answer = self.request("GET", "/api/v1/vms/priv/logs")
        self.assertError(answer, 502, "vm_journal_failed")
        self.assertIn("secret text", answer[1]["error"]["detail"])
        log = self.server_log()
        self.assertIn("priv v1 GET get_logs -> FAILED vm_journal_failed", log)
        self.assertNotIn("secret text", log)


FIREFOX_LINUX = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
SAFARI_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                 "Version/18.0 Mobile/15E148 Safari/604.1")
EDGE_WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0")
CHROME_ANDROID = ("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0.0.0 Mobile Safari/537.36")


class ActorTest(RealCliTest):
    """#15: every agentbox call names the browser's device and address with --actor, right after
    the command (which comes first for the command helper's list, #50); agentbox records it in the
    Activity of each action."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()

    def setUp(self):
        super().setUp()
        self.login()

    def test_actions_pass_device_and_address_after_the_command(self):
        self.user_agent = FIREFOX_LINUX
        status, obj = self.request("POST", "/api/v1/vms/priv/pause", {})[:2]
        self.assertEqual((status, obj["vm"], obj["state"]), (200, "priv", "paused"), obj)
        self.assertEqual(self.actions(), [("pause", "ok", "Firefox/Linux (127.0.0.1)")])

    def test_reading_calls_pass_it_too(self):
        """A read records no Activity: only its arguments show the actor."""
        self.user_agent = EDGE_WINDOWS
        status, obj = self.get("/api/v1/vms")
        self.assertEqual((status, [vm["name"] for vm in obj["vms"]]), (200, ["work", "priv"]), obj)
        self.assertEqual(self.get("/api/v1/vms/priv/logs")[0], 200)
        self.assertEqual(self.actions(), [])
        self.assertEqual([c[:2] for c in self.cli_calls()], [["describe", "--actor=Edge/Windows (127.0.0.1)"],
                                                             ["logs", "--actor=Edge/Windows (127.0.0.1)"]])

    def test_device_from_the_user_agent(self):
        devices = ((FIREFOX_LINUX, "Firefox/Linux"), (SAFARI_IPHONE, "Safari/iPhone"), (EDGE_WINDOWS, "Edge/Windows"),
                   (CHROME_ANDROID, "Chrome/Android"), ("curl/8.11.1", "curl"), (None, "unknown device"),
                   ("--json\x1b[31m; rm -rf /", "unknown device"))
        for agent, _ in devices:
            with self.subTest(agent=agent):
                self.user_agent = agent
                self.assertEqual(self.request("DELETE", "/api/v1/vms/priv/open-web")[0], 200)
        self.assertEqual(self.actions(), [("close-web", "ok", f"{device} (127.0.0.1)") for _, device in devices])

    def test_actions_are_recorded_by_agentbox_not_here(self):
        self.assertEqual(self.request("POST", "/api/v1/vms/priv/pause", {})[0], 200)
        self.assertEqual(self.actions(), [("pause", "ok", ACTOR)])
        # the server's own journal entries: the sign-in only
        self.assertEqual([e["AGENTBOX_ACTION"] for e in self.journald.entries()], ["signin"])


class StopTest(ControlRoomTest):
    """#297: a test's directory goes only after the server and what it started have ended."""

    def lay_out(self):
        with open(os.path.join(self.dir, "watch.json"), "w") as f:
            json.dump({"start_seconds": 1}, f)       # the server's watch is still starting

    def test_a_watch_still_starting_ends_with_the_server(self):
        time.sleep(0.3)                             # the server has started its watch
        self.stop_server()
        time.sleep(1.5)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "watch-starts.jsonl")))


class SignInActivityTest(ControlRoomTest):
    """#15: sign-ins are Activity entries in the journal, with address and device, never the
    password. The server records them itself: no agentbox runs here."""

    def entries(self, action=None):
        return [e for e in self.journald.entries() if action is None or e.get("AGENTBOX_ACTION") == action]

    def assert_no_password(self, *passwords):
        raw = b"".join(self.journald.raw())
        for pw in passwords:
            self.assertNotIn(pw.encode(), raw)
            self.assertNotIn(pw, self.server_log())

    def sign_in(self, password):
        return self.request("POST", "/api/v1/session", {"password": password})

    def test_successful_sign_in(self):
        self.user_agent = FIREFOX_LINUX
        self.login()
        [e] = self.entries()
        self.assertEqual({k: v for k, v in e.items() if k != "MESSAGE"}, {
            "PRIORITY": "5", "SYSLOG_IDENTIFIER": "agentbox-activity", "AGENTBOX_KIND": "signin",
            "AGENTBOX_ACTION": "signin", "AGENTBOX_CODE": "signin", "AGENTBOX_OUTCOME": "ok",
            "AGENTBOX_ACTOR": "Firefox/Linux (127.0.0.1)", "AGENTBOX_DESCRIPTION": "Signed in",
            "AGENTBOX_ADDRESS": "127.0.0.1", "AGENTBOX_DEVICE": "Firefox/Linux"})
        self.assert_no_password(PASSWORD)

    def test_failed_sign_in(self):
        self.user_agent = SAFARI_IPHONE
        self.assertError(self.sign_in("wrong horse battery staple"), 401, "wrong_password")
        [e] = self.entries()
        self.assertEqual((e["AGENTBOX_ACTION"], e["AGENTBOX_CODE"], e["AGENTBOX_OUTCOME"], e["AGENTBOX_ACTOR"],
                          e["PRIORITY"], e["AGENTBOX_DESCRIPTION"]),
                         ("signin.failed", "signin.failed", "failed", "Safari/iPhone (127.0.0.1)", "4",
                          "Sign-in with a wrong password"))
        self.assertFalse([k for k in e if k.startswith(("AGENTBOX_PARAM_", "AGENTBOX_ERROR"))])
        self.assert_no_password("wrong horse battery staple")

    def test_locked_sign_in_after_too_many_failures(self):
        for i in range(5):
            self.sign_in(f"guess-{i}")
        self.assertError(self.sign_in(PASSWORD), 429, "too_many_attempts")
        self.assertEqual([e["AGENTBOX_ACTION"] for e in self.entries()], ["signin.failed"] * 5 + ["signin.locked"])
        self.assertEqual((self.entries()[-1]["AGENTBOX_CODE"], self.entries()[-1]["AGENTBOX_DESCRIPTION"]),
                         ("signin.locked", "Sign-in refused: too many failed attempts"))
        self.assert_no_password(PASSWORD, *(f"guess-{i}" for i in range(5)))

    def test_sign_out(self):
        self.login()
        self.request("DELETE", "/api/v1/session")
        self.assertEqual([(e["AGENTBOX_ACTION"], e["AGENTBOX_CODE"], e["AGENTBOX_DESCRIPTION"])
                          for e in self.entries()], [("signin", "signin", "Signed in"),
                                                     ("signout", "signout", "Signed out")])
        # without a session there is nobody to sign out
        self.request("DELETE", "/api/v1/session")
        self.assertEqual(len(self.entries()), 2)


HOUR = 3600


class ActivityEndpointTest(RealCliTest):
    """#15: GET /api/v1/activity maps its query onto `agentbox activity` and returns its JSON. The
    timeline agentbox reads (the Host's journal, fake_journalctl.py) holds what the server and the
    CLI recorded for the test's own requests (recorded())."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()
        write_passwd(self.root)     # agentbox-web: whose sign-ins count

    def recorded(self):
        """Signed in 3 hours ago, priv paused 2 hours ago and work's Open web closed an hour ago,
        through the Control Room, in the Host's journal."""
        self.login()
        self.assertEqual(self.request("POST", "/api/v1/vms/priv/pause", {})[0], 200)
        self.assertEqual(self.request("DELETE", "/api/v1/vms/work/open-web")[0], 200)
        entries = self.journald.entries() + self.activity.entries()
        self.assertEqual([e["AGENTBOX_ACTION"] for e in entries], ["signin", "pause", "close-web"])
        self.journal([read_back(e, (3 - i) * HOUR, f"c{i}") for i, e in enumerate(entries)])

    def timeline(self, query=""):
        """(status, answer) of GET /activity with this query."""
        return self.get("/api/v1/activity" + (f"?{query}" if query else ""))

    def activity_at_the_host(self, *args):
        """What agentbox activity --json says at the Host to these options."""
        return self.at_the_host("activity", *args)

    @staticmethod
    def actions_in(answer):
        return [e["action"] for e in answer["entries"]]

    def test_requires_a_session(self):
        self.assertError(self.request("GET", "/api/v1/activity"), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])

    def test_without_filters(self):
        self.recorded()
        status, obj = self.timeline()
        self.assertEqual(status, 200, obj)
        self.assertEqual(obj, self.activity_at_the_host())
        self.assertEqual([(e["kind"], e["action"], e["outcome"], e["vm"], e["actor"]) for e in obj["entries"]],
                         [("allowlist", "close-web", "ok", "work", ACTOR), ("action", "pause", "ok", "priv", ACTOR),
                          ("signin", "signin", "ok", None, ACTOR)])
        self.assertEqual((obj["truncated"], obj["retention_days"]), (False, 90))

    def test_each_filter_maps_to_its_option(self):
        self.recorded()
        cases = {
            "kind": ("allowlist,signin", ["close-web", "signin"]),
            "vm": ("priv", ["pause"]),
            "since": ("-150min", ["close-web", "pause"]),
            "until": ("-90min", ["pause", "signin"]),
            # as given, spaces too
            "search": (" Open web", ["close-web"]),
            "lines": ("1", ["close-web"]),
        }
        for param, (value, actions) in cases.items():
            with self.subTest(param=param):
                status, obj = self.timeline(urlencode({param: value}))
                self.assertEqual((status, self.actions_in(obj)), (200, actions), obj)
                self.assertEqual(obj, self.activity_at_the_host(f"--{param}={value}"))
        # the VM's own entries, not a search for its name: priv's pause names priv, no VM is "pri"
        self.assertEqual(self.actions_in(self.timeline("vm=pri")[1]), [])
        self.assertTrue(self.timeline("lines=1")[1]["truncated"])
        # the search as given: the sign-in's text ends with its description, without a space
        self.assertEqual(self.actions_in(self.timeline(urlencode({"search": "Signed in"}))[1]), ["signin"])
        self.assertEqual(self.actions_in(self.timeline(urlencode({"search": "Signed in "}))[1]), [])
        # all at once; other parameters do not count
        status, obj = self.timeline("kind=allowlist,action&vm=priv&since=-7d&until=-1min&search=%20pause&lines=50"
                                    "&json=0&actor=me")
        self.assertEqual((status, self.actions_in(obj)), (200, ["pause"]), obj)

    def test_values_stay_values(self):
        self.recorded()
        answer = self.request("GET", "/api/v1/activity?kind=--json")
        self.assertError(answer, 400, "invalid_argument")
        self.assertTrue(answer[1]["error"]["detail"].startswith("invalid value for --kind"), answer[1])
        # a search, not a second --actor (agentbox would refuse that); an empty vm is no filter
        status, obj = self.timeline("vm=&search=--actor=x")
        self.assertEqual((status, obj), (200, self.activity_at_the_host("--search=--actor=x")))
        self.assertEqual(obj["entries"], [])

    def test_repeated_parameter_is_refused(self):
        self.login()
        self.assertError(self.request("GET", "/api/v1/activity?kind=alert&kind=signin"), 400, "invalid_query")
        self.assertEqual(self.cli_calls(), [])

    def test_agentbox_refusing_a_filter(self):
        self.login()
        answer = self.request("GET", "/api/v1/activity?kind=x")
        self.assertError(answer, 400, "invalid_argument")
        # the CLI's own words, whole, as root at the Host gets them
        code, _, err = self.run_agentbox("activity", "--kind=x", "--json")
        self.assertEqual(code, 2, err)
        self.assertEqual(answer[1]["error"]["detail"], json.loads(err)["message"])


if __name__ == "__main__":
    unittest.main()
