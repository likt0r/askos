"""Allowlist with scope and temporary entries (#14).

Seam C: the real proxy (`proxy/agentbox-proxy`) on a Unix socket with a temporary
configuration. Allowed tunnels go to a local echo server instead of the resolved
address (AGENTBOX_PROXY_TEST_UPSTREAM, honoured only next to AGENTBOX_CONF_DIR), so
the tests can hold tunnels open and see the proxy close them. The proxy checks for
withdrawn access every 0.1 s here (AGENTBOX_PROXY_CHECK_SECONDS).

Seam A: the `agentbox` CLI against a temporary root (AGENTBOX_ROOT) with a fake
classifier, a fake journalctl (fake_journalctl.py) and a stand-in for journald's
socket (fake_journald.py).

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vm_records  # noqa: E402
from client_hello import ACCESS_DENIED, answer, client_hello  # noqa: E402
from fake_journald import Journald  # noqa: E402
from journal_writers import FORGED, proxy, write_passwd, written_by  # noqa: E402
from real_cli import entry, fake, one, proxy_line, store_allowlist, stored_allowlist  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROXY = os.path.join(REPO, "proxy", "agentbox-proxy")
AGENTBOX = os.path.join(REPO, "bin", "agentbox")
CHECK = 0.1                     # the proxy's check interval in these tests
HELLO = 2.0                     # how long the proxy waits for a ClientHello in these tests
SETTLE = 6 * CHECK              # long enough for the proxy to have acted on a change
FIREFOX = "Firefox/Linux (192.0.2.23)"


def write(path, data, mode=0o644):
    """Replace a file atomically, as agentbox does."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)




# --- Seam C: the proxy over a socket ------------------------------------------------

class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            while data := self.request.recv(4096):
                self.request.sendall(data)
        except OSError:
            pass


class EchoServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True


class ProxyTest(unittest.TestCase):
    """The proxy of VM `work`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.conf = os.path.join(self.dir, "conf")
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("exfil.example", "exfil")))
        write(os.path.join(self.conf, "legitimate.json"), '{"entries": []}\n')
        self.hold(0)             # refused at once, as without a hold; HoldTest holds
        self.sock = os.path.join(self.dir, "proxy.sock")
        self.log_path = os.path.join(self.dir, "proxy.log")
        self.echo = EchoServer(("127.0.0.1", 0), Echo)
        threading.Thread(target=self.echo.serve_forever, daemon=True).start()
        self.addCleanup(self.echo.server_close)
        self.addCleanup(self.echo.shutdown)
        self.proxy = None

    def store(self, *entries, raw=None):
        write(os.path.join(self.conf, "allowlist.json"),
              raw if raw is not None else json.dumps({"entries": list(entries)}))

    def hold(self, seconds):
        """The Setting hold_seconds in settings.json."""
        write(os.path.join(self.conf, "settings.json"), json.dumps({"hold_seconds": seconds}))

    def open_web(self, seconds=600):
        write(os.path.join(self.conf, "open-work"), f"{int(time.time()) + seconds}\n")

    def close_web(self):
        os.remove(os.path.join(self.conf, "open-work"))

    def start(self, upstream=None, resolve=None):
        """The proxy, every allowed destination going to upstream (port on 127.0.0.1; the echo
        server by default; False: the proxy resolves names and connects itself). resolve: the
        addresses names resolve to, as {name: [address, ...]} (AGENTBOX_PROXY_TEST_RESOLVE,
        honoured only next to AGENTBOX_CONF_DIR like the test upstream), the check for public
        addresses running as always; a name not in it resolves to nothing."""
        port = self.echo.server_address[1] if upstream is None else upstream
        env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8", "AGENTBOX_CONF_DIR": self.conf,
               "AGENTBOX_FEEDS_DIR": os.path.join(self.dir, "feeds"), "AGENTBOX_PROXY_CHECK_SECONDS": str(CHECK),
               "AGENTBOX_PROXY_HELLO_SECONDS": str(HELLO),
               **({"AGENTBOX_PROXY_TEST_UPSTREAM": "127.0.0.1:%d" % port} if port is not False else {}),
               **({"AGENTBOX_PROXY_TEST_RESOLVE": json.dumps(resolve)} if resolve is not None else {})}
        with open(self.log_path, "wb") as err:
            self.proxy = subprocess.Popen([sys.executable, "-I", PROXY, "work", self.sock], env=env,
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 15
        while "[work] ready" not in self.log():
            if self.proxy.poll() is not None or time.monotonic() > deadline:
                self.fail("proxy did not start: " + self.log())
            time.sleep(0.02)

    def stop(self):
        if self.proxy and self.proxy.poll() is None:
            self.proxy.terminate()
            self.proxy.wait(10)

    def log(self):
        with open(self.log_path, encoding="utf-8", errors="replace") as f:
            return f.read()

    def request(self, host):
        """A socket after the ClientHello for host, and the proxy's answer (client_hello.answer)."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s.close)
        s.settimeout(10)
        s.connect(self.sock)
        hello = client_hello(host)
        s.sendall(hello)
        return s, answer(s, hello)

    def tunnel(self, host):
        s, answered = self.request(host)
        self.assertEqual(answered, "open", self.log())
        self.assertTrue(self.alive(s))
        return s

    def refused(self, host):
        s, answered = self.request(host)
        s.close()
        return answered == ACCESS_DENIED

    def alive(self, s):
        """The tunnel still carries data both ways."""
        try:
            s.sendall(b"ping")
            return s.recv(4) == b"ping"
        except OSError:
            return False

    def closed(self, s, timeout=5):
        """The proxy closed the tunnel within the time limit."""
        s.settimeout(timeout)
        try:
            return s.recv(1) == b""
        except socket.timeout:
            return False
        except OSError:
            return True


class ScopeTest(ProxyTest):
    def test_entries_for_all_vms_and_for_this_vm(self):
        self.store(entry("all.example", "all"), entry("work.example", "work"), entry("priv.example", "priv"))
        self.start()
        self.tunnel("all.example")
        self.tunnel("cdn.all.example")          # subdomains too
        self.tunnel("work.example")
        self.assertTrue(self.refused("priv.example"))
        self.assertTrue(self.refused("notall.example"))
        log = self.log()
        self.assertIn("[work] ALLOWED all.example (allowlist all.example all)\n", log)
        self.assertIn("[work] ALLOWED cdn.all.example (allowlist all.example all)\n", log)
        self.assertIn("[work] ALLOWED work.example (allowlist work.example work)\n", log)
        self.assertIn("[work] BLOCKED priv.example (not on the Allowlist)\n", log)


    def test_the_most_specific_entry_is_logged_the_vms_own_on_a_tie(self):
        self.store(entry("example.org", "all"), entry("example.org", "work"), entry("api.example.org", "all"))
        self.start()
        self.tunnel("api.example.org")
        self.tunnel("www.example.org")
        self.assertIn("ALLOWED api.example.org (allowlist api.example.org all)\n", self.log())
        self.assertIn("ALLOWED www.example.org (allowlist example.org work)\n", self.log())

    def test_changes_apply_without_restart(self):
        self.store()
        self.start()
        self.assertTrue(self.refused("later.example"))
        self.store(entry("later.example", "work"))
        self.tunnel("later.example")

    def test_a_broken_entry_breaks_the_record_and_a_starting_proxy_allows_nothing(self):
        # checked as the CLI checks them: a wrong type, a missing field, a domain that is none
        # (com would cover every .com host), a second entry
        partial = {k: v for k, v in entry("a.example", "work").items() if k != "note"}
        for broken, why in (({"domain": "a.example", "scope": "work", "expires": "never"},
                             "field expires missing or of the wrong type"),
                            (partial, "field note missing or of the wrong type"),
                            (entry("com", "all"), "invalid domain com"),
                            (entry("A.example.", "all"), "invalid domain A.example."),
                            (entry("c.example", "work"), "c.example (work) twice")):
            with self.subTest(why=why):
                self.store(broken, entry("c.example", "work"))
                self.start()
                for host in ("a.example", "c.example", "x.com"):
                    self.assertTrue(self.refused(host))
                self.assertIn(f"unreadable (broken entry ({why})), nothing is allowed until it is fixed"
                              if "twice" not in why else f"unreadable ({why}), nothing is allowed", self.log())
                self.stop()
                os.remove(self.sock)        # the next proxy binds it again

    def test_a_running_proxy_keeps_its_entries_when_an_entry_breaks(self):
        self.store(entry("c.example", "work"))
        self.start()
        self.tunnel("c.example")
        self.store(entry("com", "all"), entry("c.example", "work"))
        time.sleep(SETTLE)
        self.tunnel("c.example")
        self.assertTrue(self.refused("x.com"))
        self.assertIn("unreadable (broken entry (invalid domain com)), the previous entries stay", self.log())

    def test_a_broken_file_keeps_the_entries_before_it(self):
        self.store(entry("a.example", "work"))
        self.start()
        t = self.tunnel("a.example")
        self.store(raw="{kaputt")
        time.sleep(SETTLE)
        self.tunnel("a.example")
        self.assertTrue(self.alive(t))
        self.assertIn("[work] ERROR ", self.log())

    def test_without_the_store_nothing_is_allowed_until_it_exists(self):
        self.start()
        self.assertTrue(self.refused("new.example"))
        self.store(entry("new.example", "work"))
        self.tunnel("new.example")

    def test_the_text_files_from_before_the_records_allow_nothing(self):
        # left on a Host from a Release before the records (#252): neither read nor removed
        write(os.path.join(self.conf, "allowlist"), "# Base list\nold.example\n")
        write(os.path.join(self.conf, "allowlist-work"), "own.example\n")
        self.start()
        for host in ("old.example", "own.example"):
            with self.subTest(host=host):
                self.assertTrue(self.refused(host))
                self.assertIn(f"[work] BLOCKED {host} (not on the Allowlist)\n", self.log())

    def test_the_text_files_from_before_the_records_do_not_stand_in_for_a_lost_store(self):
        self.store(entry("a.example", "work"))
        self.start()
        self.tunnel("a.example")
        os.remove(os.path.join(self.conf, "allowlist.json"))
        write(os.path.join(self.conf, "allowlist"), "old.example\n")
        write(os.path.join(self.conf, "allowlist-work"), "own.example\n")
        time.sleep(SETTLE)
        for host in ("old.example", "own.example"):
            with self.subTest(host=host):
                self.assertTrue(self.refused(host))
        # neither read nor removed
        self.assertTrue(os.path.exists(os.path.join(self.conf, "allowlist")))
        self.assertTrue(os.path.exists(os.path.join(self.conf, "allowlist-work")))

    def test_the_watchlist_text_file_from_before_the_records_does_not_stand_in_at_the_start(self):
        # a proxy started after an update, where a Host from before the records has only it
        os.remove(os.path.join(self.conf, "watchlist.json"))
        write(os.path.join(self.conf, "suspicious-domains"), "exfil.example exfil # Test\n")
        self.open_web()
        self.start()
        self.assertTrue(self.refused("free.example"))
        self.assertIn("[work] BLOCKED free.example (Watchlist unreadable)\n", self.log())


class ExpiryTest(ProxyTest):
    def test_expired_entry_stops_new_connections_but_the_open_tunnel_continues(self):
        self.store()
        self.start()
        expires = int(time.time()) + 3      # written once the proxy is ready, however long its start took
        self.store(entry("a.example", "work", expires=expires))
        t = self.tunnel("a.example")
        time.sleep(max(expires + 0.5 - time.time(), SETTLE))
        self.assertTrue(self.refused("a.example"))
        self.assertIn("[work] BLOCKED a.example (not on the Allowlist)\n", self.log())
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        # the timer removes the expired entry: still nothing is closed
        self.store()
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        self.assertNotIn("CLOSED", self.log())

    def test_extending_or_making_permanent_closes_nothing(self):
        self.store(entry("a.example", "work", expires=int(time.time()) + 600))
        self.start()
        t = self.tunnel("a.example")
        self.store(entry("a.example", "work", expires=int(time.time()) + 7200))
        time.sleep(SETTLE)
        self.store(entry("a.example", "work"))
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        self.assertNotIn("CLOSED", self.log())


class RemovalTest(ProxyTest):
    def test_removing_an_entry_closes_only_its_tunnels(self):
        self.store(entry("a.example", "work", expires=int(time.time()) + 600), entry("b.example", "all"))
        self.start()
        ta, ta2, tb = self.tunnel("a.example"), self.tunnel("www.a.example"), self.tunnel("b.example")
        self.store(entry("b.example", "all"))
        self.assertTrue(self.closed(ta))
        self.assertTrue(self.closed(ta2))
        self.assertTrue(self.alive(tb))
        self.assertIn("[work] CLOSED a.example (removed from the Allowlist)\n", self.log())
        self.assertIn("[work] CLOSED www.a.example (removed from the Allowlist)\n", self.log())

    def test_a_tunnel_another_entry_still_allows_stays(self):
        self.store(entry("example.org", "all"), entry("example.org", "work"), entry("api.example.org", "work"))
        self.start()
        t = self.tunnel("api.example.org")
        self.store(entry("example.org", "work"), entry("example.org", "all"))
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        self.store(entry("example.org", "all"))
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        self.store()
        self.assertTrue(self.closed(t))

    def test_an_entry_of_another_vm_closes_nothing_here(self):
        self.store(entry("a.example", "work"), entry("a.example", "priv"))
        self.start()
        t = self.tunnel("a.example")
        self.store(entry("a.example", "work"))
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))

    def test_removing_an_entry_while_the_web_is_open_keeps_the_tunnel_until_it_closes(self):
        self.store(entry("a.example", "work"))
        self.open_web()
        self.start()
        t = self.tunnel("a.example")
        self.store()
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        self.close_web()
        self.assertTrue(self.closed(t))
        self.assertIn("[work] CLOSED a.example (Open web ended)\n", self.log())


class HoldTest(ProxyTest):
    """A destination that is not allowed is held for up to hold_seconds, so the owner can allow it
    meanwhile (#39); destinations with strong Signals or on the Watchlist never are. The
    Watchlist here: exfil.example (exfil)."""

    def setUp(self):
        super().setUp()
        self.hellos = {}            # held socket: the ClientHello it sent

    def held(self, host, check=True, announced=True):
        """A socket whose ClientHello for host the proxy holds: logged as HELD (the first
        connection to host; not with announced False, the VM's budget of HELD lines being used
        up), and with check unanswered for a moment."""
        before = self.log().count(f"] HELD {host} (")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s.close)
        s.connect(self.sock)
        self.hellos[s] = client_hello(host)
        s.sendall(self.hellos[s])
        deadline = time.monotonic() + 5
        while announced and self.log().count(f"] HELD {host} (") == before and host not in self.holding():
            self.assertLess(time.monotonic(), deadline, self.log())
            time.sleep(0.02)
        check = check or not announced      # unannounced, only the silence shows the hold
        if check:
            s.settimeout(3 * CHECK)
            with self.assertRaises(socket.timeout):
                s.recv(1)
        return s

    def holding(self):
        """Hosts the log shows held, for a second connection to the same host (one HELD line)."""
        return {line.split()[2] for line in self.log().splitlines() if " HELD " in line}

    def answered(self, s):
        """What the proxy answered the held socket s at last (client_hello.answer)."""
        s.settimeout(10)
        return answer(s, self.hellos[s])

    def at_once(self, host):
        """The proxy refuses host without holding it."""
        started = time.monotonic()
        self.assertTrue(self.refused(host))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertNotIn(f"HELD {host} ", self.log())

    def test_an_entry_added_during_the_hold_lets_the_connection_through(self):
        self.hold(30)
        self.start()
        s = self.held("new.example")
        self.store(entry("new.example", "work"))
        self.assertEqual(self.answered(s), "open")
        self.assertTrue(self.alive(s))
        log = self.log()
        self.assertIn("[work] HELD new.example (up to 30 s)\n[work] ALLOWED new.example (allowlist new.example work)\n",
                      log)
        self.assertNotIn("BLOCKED", log)

    def test_without_the_setting_the_hold_is_30_seconds(self):
        os.remove(os.path.join(self.conf, "settings.json"))
        self.start()
        s = self.held("new.example")
        self.assertIn("[work] HELD new.example (up to 30 s)\n", self.log())
        self.open_web()             # Open web lets a held connection through too
        self.assertEqual(self.answered(s), "open")
        self.assertIn("[work] ALLOWED new.example (open web)\n", self.log())

    def test_a_hold_that_runs_out_is_blocked_as_without_one(self):
        self.hold(1)
        self.start()
        started = time.monotonic()
        self.assertTrue(self.refused("late.example"))
        self.assertGreater(time.monotonic() - started, 0.9)
        log = self.log()
        self.assertIn("[work] HELD late.example (up to 1 s)\n[work] BLOCKED late.example (not on the Allowlist)\n", log)
        self.assertNotIn("ALLOWED", log)

    def test_strong_signals_and_the_watchlist_are_refused_at_once(self):
        self.hold(30)
        write(os.path.join(self.dir, "feeds", "threat-intelligence"), "bad.example\n")
        write(os.path.join(self.conf, "watchlist.json"),
              watch_record(("exfil.example", "exfil"), ("drop.example", "payload")))
        write(os.path.join(self.dir, "feeds", "newly-registered"), "young.example\n")
        self.start()
        for host, why in (("upload.exfil.example", "suspicious: exfil"), ("bad.example", "suspicious: threat"),
                          # payload is a weak Signal, but a Watchlist hit all the same
                          ("drop.example", "not on the Allowlist")):
            with self.subTest(host=host):
                self.at_once(host)
                self.assertIn(f"[work] BLOCKED {host} ({why})\n", self.log())
        # a weak Signal outside the Watchlist does not keep a destination from being held
        s = self.held("young.example")
        self.assertIn("[work] ALERT young.example [young]\n[work] HELD young.example (up to 30 s)\n", self.log())
        s.close()

    def test_while_the_watchlist_cannot_be_read_nothing_is_held(self):
        self.hold(30)
        write(os.path.join(self.conf, "watchlist.json"), "{broken")
        self.start()
        self.at_once("new.example")
        self.assertIn("[work] BLOCKED new.example (Watchlist unreadable)\n", self.log())

    def test_a_strong_signal_or_an_unreadable_watchlist_during_the_hold_refuses_at_once(self):
        self.hold(30)
        self.start()
        s = self.held("turns.example")
        started = time.monotonic()
        write(os.path.join(self.dir, "feeds", "threat-intelligence"), "turns.example\n")
        self.assertEqual(self.answered(s), ACCESS_DENIED)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("[work] ALERT turns.example [threat]\n[work] BLOCKED turns.example (suspicious: threat)\n",
                      self.log())
        # and a Watchlist that becomes unreadable: which Signals are strong is unknown then
        s = self.held("waits.example")
        write(os.path.join(self.conf, "watchlist.json"), "{broken")
        self.assertEqual(self.answered(s), ACCESS_DENIED)
        self.assertIn("[work] BLOCKED waits.example (Watchlist unreadable)\n", self.log())

    def test_open_web_holds_nothing(self):
        self.hold(30)
        self.open_web()
        self.start()
        started = time.monotonic()
        self.tunnel("anything.example")
        self.assertLess(time.monotonic() - started, 1.5)
        self.at_once("upload.exfil.example")
        log = self.log()
        self.assertIn("[work] ALLOWED anything.example (open web)\n", log)
        self.assertNotIn("HELD", log)

    def test_other_connections_keep_flowing_while_one_is_held(self):
        self.hold(30)
        self.store(entry("ok.example", "work"))
        self.start()
        s = self.held("waiting.example")
        t = self.tunnel("ok.example")
        self.at_once("upload.exfil.example")
        other = self.held("other.example")
        self.assertTrue(self.alive(t))
        # a client that gives up ends its hold: blocked as without one
        s.close()
        deadline = time.monotonic() + 5
        while "BLOCKED waiting.example" not in self.log():
            self.assertLess(time.monotonic() - deadline, 0, self.log())
            time.sleep(0.02)
        self.assertIn("[work] BLOCKED waiting.example (not on the Allowlist)\n", self.log())
        self.store(entry("ok.example", "work"), entry("other.example", "work"))
        self.assertEqual(self.answered(other), "open")

    def test_a_vm_trying_many_names_announces_at_most_10_holds_a_minute(self):
        self.hold(30)
        self.start()
        hosts = [f"a{i}.x.example" for i in range(25)]
        socks = [self.held(host, announced=i < 10) for i, host in enumerate(hosts)]
        log = self.log()
        self.assertEqual(log.count("] HELD "), 10)
        self.assertEqual([h for h in hosts if f"HELD {h} " in log], hosts[:10])
        # the others are held all the same, and end as always
        self.store(*[entry(host, "work") for host in hosts])
        for s, host in zip(socks, hosts):
            self.assertEqual(self.answered(s), "open", host)
        log = self.log()
        self.assertEqual(log.count("] ALLOWED "), 25)
        self.assertEqual(log.count("] HELD "), 10)

    def test_a_hold_beyond_the_announcements_ends_with_its_blocked_line(self):
        self.hold(1)
        self.start()
        hosts = [f"b{i}.x.example" for i in range(12)]
        socks = [self.held(host, announced=i < 10) for i, host in enumerate(hosts)]
        for s, host in zip(socks, hosts):
            self.assertEqual(self.answered(s), ACCESS_DENIED, host)
        log = self.log()
        self.assertEqual(log.count("] HELD "), 10)
        for host in hosts:
            self.assertIn(f"[work] BLOCKED {host} (not on the Allowlist)\n", log)

    def test_a_client_sending_more_than_a_waiting_client_does_ends_the_hold(self):
        # the proxy reads while it holds: nothing a client sends piles up unread, so neither its
        # leaving nor its flooding goes unseen
        self.hold(30)
        self.start()
        s = self.held("flood.example")
        started = time.monotonic()
        s.settimeout(10)
        try:
            s.sendall(b"x" * 1_000_000)
        except OSError:
            pass
        self.assertEqual(self.answered(s), ACCESS_DENIED)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("[work] HELD flood.example (up to 30 s)\n[work] BLOCKED flood.example (not on the Allowlist)\n",
                      self.log())

    def test_a_client_that_leaves_after_a_flood_frees_its_slot(self):
        self.hold(30)
        self.start()
        s = self.held("gone.example")
        s.sendall(b"x" * 300_000)
        s.close()
        deadline = time.monotonic() + 5
        while "BLOCKED gone.example" not in self.log():
            self.assertLess(time.monotonic(), deadline, self.log())
            time.sleep(0.02)

    def test_what_a_client_sends_during_the_hold_goes_on_after_the_allow(self):
        # a ChangeCipherSpec after the ClientHello is what TLS 1.3 clients send at once
        self.hold(30)
        self.start()
        s = self.held("late.example")
        s.sendall(b"\x14\x03\x03\x00\x01\x01")
        time.sleep(3 * CHECK)
        self.store(entry("late.example", "work"))
        s.settimeout(10)
        want = self.hellos[s] + b"\x14\x03\x03\x00\x01\x01"
        data = b""
        while len(data) < len(want):
            chunk = s.recv(len(want) - len(data))
            self.assertTrue(chunk, self.log())
            data += chunk
        self.assertEqual(data, want)

    def test_a_weak_watchlist_hit_during_the_hold_ends_it(self):
        # payload raises an Alert only, but a Watchlist hit is never held, nor kept held
        self.hold(30)
        self.start()
        s = self.held("drop.example")
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("drop.example", "payload")))
        self.assertEqual(self.answered(s), ACCESS_DENIED)
        log = self.log()
        self.assertIn("[work] ALERT drop.example [payload]\n[work] BLOCKED drop.example (not on the Allowlist)\n", log)
        self.assertEqual(log.count("HELD drop.example"), 1)

    def test_open_web_lets_everything_without_a_strong_signal_through_as_before(self):
        self.hold(30)
        self.open_web()
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("exfil.example", "exfil"), ("drop.example", "payload")))
        self.start()
        started = time.monotonic()
        self.tunnel("drop.example")             # a weak Signal does not block in Open web
        self.tunnel("anything.example")
        self.assertLess(time.monotonic() - started, 1.5)
        self.at_once("upload.exfil.example")
        self.assertNotIn("HELD", self.log())

    def test_hold_time_0_refuses_at_once_and_changes_apply_without_restart(self):
        self.hold(0)
        self.start()
        self.at_once("new.example")
        self.assertIn("[work] BLOCKED new.example (not on the Allowlist)\n", self.log())
        self.hold(5)
        time.sleep(SETTLE)
        s = self.held("new.example")
        self.assertIn("[work] HELD new.example (up to 5 s)\n", self.log())
        s.close()
        # a broken file keeps the last good value
        write(os.path.join(self.conf, "settings.json"), json.dumps({"hold_seconds": 121}))
        s = self.held("next.example")
        self.assertIn("[work] HELD next.example (up to 5 s)\n", self.log())
        self.assertIn("settings.json unreadable (hold_seconds: invalid value (allowed: whole number from 0 to 120)), "
                      "the hold time stays 5 s\n", self.log())
        s.close()

    def own_hold(self, seconds=None, raw=None):
        """The VM's record in the VM registry, with its own hold time (none with seconds None)."""
        rec = {"name": "work", "network": 1, **({"hold_seconds": seconds} if seconds is not None else {})}
        write(os.path.join(self.conf, "vms", "work.json"), raw if raw is not None else json.dumps(rec))

    def test_the_vms_own_hold_time_wins_over_the_setting_and_changes_apply_without_restart(self):
        self.hold(30)
        self.own_hold(5)
        self.start()
        s = self.held("own.example")
        self.assertIn("[work] HELD own.example (up to 5 s)\n", self.log())
        s.close()
        # without its own, the Setting applies
        self.own_hold()
        time.sleep(SETTLE)
        s = self.held("setting.example")
        self.assertIn("[work] HELD setting.example (up to 30 s)\n", self.log())
        s.close()
        # 0 refuses at once for this VM, whatever the Setting says
        self.own_hold(0)
        time.sleep(SETTLE)
        self.at_once("zero.example")
        self.assertIn("[work] BLOCKED zero.example (not on the Allowlist)\n", self.log())
        # a record it cannot use keeps the VM's last good hold time
        for raw in (json.dumps({"name": "work", "hold_seconds": 121}), "{not json", json.dumps({"name": "work", "hold_seconds": "5"})):
            self.own_hold(raw=raw)
            time.sleep(SETTLE)
            self.at_once("broken.example")
        self.assertIn("work.json unreadable (hold_seconds: invalid value (allowed: whole number from 0 to 120)), "
                      "the hold time stays 0 s\n", self.log())
        # a Setting that changes meanwhile does not reach a VM with its own
        self.hold(20)
        time.sleep(SETTLE)
        self.at_once("still.example")
        self.own_hold(7)
        time.sleep(SETTLE)
        s = self.held("seven.example")
        self.assertIn("[work] HELD seven.example (up to 7 s)\n", self.log())
        s.close()
        # a VM without a record has none: the Setting applies
        os.remove(os.path.join(self.conf, "vms", "work.json"))
        time.sleep(SETTLE)
        s = self.held("gone.example")
        self.assertIn("[work] HELD gone.example (up to 20 s)\n", self.log())
        s.close()

    def test_at_most_32_connections_are_held_at_once(self):
        self.hold(30)
        self.start()
        # several to one host: one HELD line for them
        hosts = ["one.example"] * 4 + [f"h{i}.example" for i in range(28)]
        held = [self.held(host, check=host == "one.example", announced=i < 9) for i, host in enumerate(hosts)]
        self.assertEqual(self.log().count("HELD one.example"), 1)
        self.at_once("more.example")
        self.assertIn("[work] BLOCKED more.example (not on the Allowlist)\n", self.log())
        # entries added meanwhile let all of them through
        self.store(*[entry(host, "work") for host in sorted(set(hosts))])
        for s, host in zip(held, hosts):
            self.assertEqual(self.answered(s), "open")
        self.assertEqual(self.log().count("ALLOWED one.example"), 4)


class OpenWebTest(ProxyTest):
    def test_closing_open_web_closes_the_tunnels_only_it_allowed(self):
        self.store(entry("listed.example", "work"))
        self.open_web()
        self.start()
        free, listed = self.tunnel("free.example"), self.tunnel("listed.example")
        self.assertIn("[work] ALLOWED free.example (open web)\n", self.log())
        self.assertIn("[work] ALLOWED listed.example (allowlist listed.example work)\n", self.log())
        self.close_web()
        self.assertTrue(self.closed(free))
        self.assertTrue(self.alive(listed))
        self.assertIn("[work] CLOSED free.example (Open web ended)\n", self.log())
        self.assertTrue(self.refused("free.example"))

    def test_open_web_running_out_closes_them_too(self):
        self.store()
        self.start()
        self.open_web(seconds=3)            # once the proxy is ready, however long its start took
        t = self.tunnel("free.example")
        self.assertTrue(self.closed(t, timeout=8))

    def test_an_entry_added_meanwhile_keeps_the_tunnel(self):
        self.store()
        self.open_web()
        self.start()
        t = self.tunnel("free.example")
        self.store(entry("free.example", "all"))
        self.close_web()
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))

    def test_strongly_suspicious_destinations_stay_blocked_also_with_an_entry(self):
        self.store()
        self.open_web()
        self.start()
        self.assertTrue(self.refused("upload.exfil.example"))
        self.assertIn("[work] BLOCKED upload.exfil.example (suspicious: exfil)\n", self.log())
        # an entry does not let it through either (ADR 0021)
        self.store(entry("exfil.example", "work"))
        self.assertTrue(self.refused("upload.exfil.example"))
        self.assertEqual(self.log().count("[work] BLOCKED upload.exfil.example (suspicious: exfil)\n"), 2)
        self.assertIn("[work] ALERT upload.exfil.example [exfil]\n", self.log())
        self.assertNotIn("ALLOWED upload.exfil.example", self.log())

    def test_an_unreadable_watchlist_closes_open_web(self):
        # the Watchlist is missing: what Open web would keep blocked is unknown, so it lets
        # nothing through; back, it does again
        os.remove(os.path.join(self.conf, "watchlist.json"))
        self.open_web()
        self.start()
        self.assertTrue(self.refused("free.example"))
        self.assertIn("[work] BLOCKED free.example (Watchlist unreadable)\n", self.log())
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("exfil.example", "exfil")))
        self.tunnel("free.example")


def watch_record(*entries):
    """watchlist.json with these (domain, category) entries."""
    return json.dumps({"entries": [{"domain": d, "category": c, "source": "Test", "note": "", "added": 1793700000,
                                    "added_by": "bewr"} for d, c in entries]})


def unreadable(path):
    """The file at path made unreadable for the proxy: no read permission, or (as root, who reads
    it all the same) a directory in its place."""
    os.chmod(path, 0)
    if os.access(path, os.R_OK):
        os.remove(path)
        os.mkdir(path)


class StrongSignalsTest(ProxyTest):
    """Strong Signals always block, also a destination on the Allowlist (#59, ADR 0021). The
    Watchlist here: exfil.example (exfil)."""

    def feed(self, *entries):
        write(os.path.join(self.dir, "feeds", "threat-intelligence"), "".join(e + "\n" for e in sorted(entries)))

    def test_a_feed_hit_below_a_domain_entry_is_blocked_its_neighbours_pass(self):
        # claudeusercontent.com is on the Allowlist a new Host starts with
        self.store(entry("claudeusercontent.com", "all", added_by="migration"))
        self.feed("evil.claudeusercontent.com")
        self.start()
        self.assertTrue(self.refused("evil.claudeusercontent.com"))
        self.tunnel("other.claudeusercontent.com")
        log = self.log()
        self.assertIn("[work] ALERT evil.claudeusercontent.com [threat]\n", log)
        self.assertIn("[work] BLOCKED evil.claudeusercontent.com (suspicious: threat)\n", log)
        self.assertIn("[work] ALLOWED other.claudeusercontent.com (allowlist claudeusercontent.com all)\n", log)
        self.assertNotIn("ALLOWED evil.claudeusercontent.com", log)

    def test_an_exact_entry_for_a_strong_watchlist_host_does_not_let_it_through(self):
        # as allow --force stores one unchecked while the Watchlist cannot be read, or a hand edit
        self.store(entry("exfil.example", "work"), entry("exfil.example", "all"))
        self.start()
        for host in ("exfil.example", "upload.exfil.example"):
            self.assertTrue(self.refused(host))
            self.assertIn(f"[work] BLOCKED {host} (suspicious: exfil)\n", self.log())

    def test_a_feed_or_watchlist_entry_added_after_the_allowlist_entry_blocks_it(self):
        self.store(entry("later.example", "work"), entry("other.example", "work"))
        self.start()
        self.tunnel("api.later.example")
        self.tunnel("www.other.example")
        self.feed("api.later.example")
        self.assertTrue(self.refused("api.later.example"))
        self.assertIn("[work] BLOCKED api.later.example (suspicious: threat)\n", self.log())
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("other.example", "c2")))
        self.assertTrue(self.refused("www.other.example"))
        self.assertIn("[work] BLOCKED www.other.example (suspicious: c2)\n", self.log())
        # its neighbours pass as before
        self.tunnel("www.later.example")

    def test_without_strong_signals_entries_work_as_before_weak_ones_only_raise_alerts(self):
        self.store(entry("young.example", "work"), entry("plain.example", "work"))
        write(os.path.join(self.dir, "feeds", "newly-registered"), "young.example\n")
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("drop.plain.example", "payload")))
        self.start()
        t = self.tunnel("young.example")
        self.tunnel("drop.plain.example")       # payload is a weak category
        self.tunnel("www.plain.example")
        log = self.log()
        self.assertIn("[work] ALERT young.example [young]\n", log)
        self.assertIn("[work] ALLOWED young.example (allowlist young.example work)\n", log)
        self.assertIn("[work] ALERT drop.plain.example [payload]\n", log)
        self.assertIn("[work] ALLOWED drop.plain.example (allowlist plain.example work)\n", log)
        self.assertNotIn("ALERT www.plain.example", log)
        self.assertNotIn("BLOCKED", log)
        # gaining a weak Signal closes nothing
        write(os.path.join(self.conf, "watchlist.json"),
              watch_record(("drop.plain.example", "payload"), ("young.example", "payload")))
        time.sleep(SETTLE)
        self.assertTrue(self.alive(t))
        self.assertNotIn("CLOSED", self.log())

    def test_a_tunnel_closes_when_its_destination_gains_a_strong_signal(self):
        self.store(entry("a.example", "work"), entry("b.example", "work"), entry("c.example", "work"))
        self.open_web()
        self.start()
        ta, ta2, tb, tc, free = (self.tunnel("a.example"), self.tunnel("a.example"), self.tunnel("www.b.example"),
                                 self.tunnel("c.example"), self.tunnel("free.example"))
        # a Feed update: both tunnels to a.example close, within a few check intervals
        self.feed("a.example")
        self.assertTrue(self.closed(ta, timeout=10 * CHECK))
        self.assertTrue(self.closed(ta2, timeout=10 * CHECK))
        self.assertTrue(self.alive(tb) and self.alive(tc) and self.alive(free))
        log = self.log()
        self.assertIn("[work] ALERT a.example [threat]\n[work] CLOSED a.example (suspicious: threat)\n", log)
        self.assertEqual(log.count("ALERT a.example"), 1)     # one Alert for the host, two tunnels closed
        # a new Watchlist entry, above the host
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("b.example", "exfil")))
        self.assertTrue(self.closed(tb, timeout=10 * CHECK))
        self.assertIn("[work] CLOSED www.b.example (suspicious: exfil)\n", self.log())
        # an Open web tunnel too
        write(os.path.join(self.conf, "watchlist.json"), watch_record(("b.example", "exfil"), ("free.example", "c2")))
        self.assertTrue(self.closed(free, timeout=10 * CHECK))
        self.assertIn("[work] CLOSED free.example (suspicious: c2)\n", self.log())
        self.assertTrue(self.alive(tc))
        self.assertNotIn("CLOSED c.example", self.log())

    def test_while_the_watchlist_cannot_be_read_nothing_passes_until_it_is_fixed(self):
        path = os.path.join(self.conf, "watchlist.json")
        for case in ("broken JSON", "unreadable file"):
            with self.subTest(case=case):
                write(path, watch_record(("exfil.example", "exfil")))
                self.store(entry("listed.example", "work"))
                self.open_web()
                self.start()
                self.tunnel("listed.example")
                if case == "broken JSON":
                    write(path, "{broken")
                else:
                    unreadable(path)
                for host in ("listed.example", "www.listed.example", "free.example"):
                    self.assertTrue(self.refused(host))
                    self.assertIn(f"[work] BLOCKED {host} (Watchlist unreadable)\n", self.log())
                # fixed: entries and Open web work again, without a restart
                if os.path.isdir(path):
                    os.rmdir(path)
                write(path, watch_record(("exfil.example", "exfil")))
                self.tunnel("listed.example")
                self.tunnel("free.example")
                self.assertTrue(self.refused("exfil.example"))
                self.stop()
                os.remove(self.sock)        # the next proxy binds it again

    def test_while_the_watchlist_cannot_be_read_every_tunnel_closes(self):
        self.store(entry("listed.example", "work"))
        self.open_web()
        self.start()
        listed, free = self.tunnel("listed.example"), self.tunnel("free.example")
        write(os.path.join(self.conf, "watchlist.json"), "{broken")
        self.assertTrue(self.closed(listed, timeout=10 * CHECK))
        self.assertTrue(self.closed(free, timeout=10 * CHECK))
        log = self.log()
        self.assertIn("[work] CLOSED listed.example (Watchlist unreadable)\n", log)
        self.assertIn("[work] CLOSED free.example (Watchlist unreadable)\n", log)


# --- Seam A: the CLI ------------------------------------------------------------------

# agentbox-suspicious: evil.* strongly suspicious (exit 2), weak.* a weak Signal, slow.* no answer,
# unknown.* as while the Watchlist cannot be read (exit 3), the rest unremarkable
CLASSIFIER = '''#!/bin/sh
echo "$1" >> "{dir}/classifier.log"
case "$1" in evil.*) echo exfil; exit 2;; weak.*) echo young; exit 0;; slow.*) exec sleep 60;;
  unknown.*) echo; echo "/etc/agentbox/watchlist.json: not valid JSON" >&2; exit 3;; esac
echo
'''


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = {}           # more environment for agentbox
        self.dir = os.path.realpath(tmp.name)
        self.root = os.path.join(self.dir, "root")
        self.conf = os.path.join(self.root, "etc", "agentbox")
        vm_records.write(self.root)
        write_passwd(self.root)
        fake(os.path.join(self.dir, "bin", "journalctl"), "fake_journalctl.py")
        classifier = os.path.join(self.root, "usr", "libexec", "agentbox-suspicious")
        os.makedirs(os.path.dirname(classifier))
        with open(classifier, "w") as f:
            f.write(CLASSIFIER.format(dir=self.dir))
        os.chmod(classifier, 0o755)
        self.journald = Journald(os.path.join(self.root, "run", "systemd", "journal.agentbox", "socket"))
        self.addCleanup(self.journald.close)
        self.scenario()

    def scenario(self, **s):
        with open(os.path.join(self.dir, "scenario.json"), "w") as f:
            json.dump(s, f)

    def run_agentbox(self, *args):
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_DIR": self.dir,
               "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC", **self.env}
        r = subprocess.run([AGENTBOX, *args], capture_output=True, text=True, env=env, timeout=60)
        return r.returncode, r.stdout, r.stderr

    def ok(self, *args):
        code, out, err = self.run_agentbox(*args)
        self.assertEqual((code, err), (0, ""), args)
        return out

    def json(self, *args):
        return json.loads(self.ok(*args, "--json"))

    def refused(self, *args):
        """The command fails with this message and changes nothing."""
        before = self.files()
        code, out, err = self.run_agentbox(*args)
        self.assertEqual((code, out), (1, ""), err)
        self.assertEqual(self.files(), before)
        self.assertTrue(err.startswith("agentbox: "), err)
        return err[len("agentbox: "):].rstrip("\n")

    def files(self):
        out = {}
        for f in sorted(os.listdir(self.conf)):
            if os.path.isfile(os.path.join(self.conf, f)):
                with open(os.path.join(self.conf, f), "rb") as fh:
                    out[f] = fh.read()
        return out

    def store(self, *entries):
        store_allowlist(self.conf, *entries)

    def stored(self):
        return stored_allowlist(self.conf)

    def one(self, domain, scope):
        return one(self.stored(), domain, scope)

    def classified(self):
        try:
            with open(os.path.join(self.dir, "classifier.log")) as f:
                return f.read().split()
        except FileNotFoundError:
            return []

    def activity(self):
        return [(e["AGENTBOX_KIND"], e["AGENTBOX_ACTION"], e.get("AGENTBOX_VM"), e["AGENTBOX_DESCRIPTION"])
                for e in self.journald.entries()]

    def journal(self, entries):
        with open(os.path.join(self.dir, "journal.json"), "w") as f:
            json.dump(entries, f)

    def until(self, expires):
        """How the CLI shows the end of a temporary entry (TZ=UTC)."""
        if time.strftime("%Y-%m-%d", time.gmtime(expires)) == time.strftime("%Y-%m-%d", time.gmtime()):
            return time.strftime("%H:%M", time.gmtime(expires))
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(expires))


class AllowTest(CliTest):
    def test_permanent_entry_for_one_vm(self):
        self.assertEqual(self.run_agentbox("--actor", FIREFOX, "allow", "work", "example.org"),
                         (0, "work: example.org allowed\n", ""))
        e = self.one("example.org", "work")
        self.assertAlmostEqual(e.pop("added"), time.time(), delta=60)
        self.assertEqual(e, {"domain": "example.org", "scope": "work", "expires": None, "note": "",
                             "added_by": FIREFOX})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.conf, "allowlist.json")).st_mode), 0o644)
        self.assertEqual(self.classified(), ["example.org"])

    def test_entry_for_all_vms(self):
        self.assertEqual(self.ok("allow", "all", "example.org"), "all VMs: example.org allowed\n")
        self.assertEqual(self.one("example.org", "all")["expires"], None)

    def test_temporary_entries(self):
        for duration, seconds in (("15min", 900), ("1h", 3600), ("8h", 8 * 3600), ("7d", 7 * 86400)):
            with self.subTest(duration=duration):
                domain = f"d{seconds}.example"
                out = self.ok("allow", "work", domain, "--for", duration)
                expires = self.one(domain, "work")["expires"]
                self.assertAlmostEqual(expires, time.time() + seconds, delta=60)
                self.assertEqual(out, f"work: {domain} allowed until {self.until(expires)}\n")

    def test_temporary_with_the_default_duration(self):
        self.ok("allow", "priv", "example.org", "--temporary", "--note=for a research task")
        e = self.one("example.org", "priv")
        self.assertAlmostEqual(e["expires"], time.time() + 3600, delta=60)
        self.assertEqual(e["note"], "for a research task")

    def test_temporary_follows_the_settings(self):
        with open(os.path.join(self.root, "etc/agentbox/settings.json"), "w") as f:
            f.write('{"temporary_entry_default": "15min"}\n')
        self.ok("allow", "priv", "example.org", "--temporary")
        self.assertAlmostEqual(self.one("example.org", "priv")["expires"], time.time() + 900, delta=60)

    def test_json(self):
        result = self.json("allow", "all", "example.org", "--for=8h", "--note", " Doku ")
        self.assertAlmostEqual(result.pop("added"), time.time(), delta=60)
        expires = result.pop("expires")
        self.assertEqual(result, {"domain": "example.org", "regex": None, "scope": "all", "note": "Doku",
                                  "added_by": result["added_by"], "forbids_lifted": [], "forbidden_for": [],
                                  "message": f"all VMs: example.org allowed until {self.until(expires)}"})

    def test_an_existing_entry_is_widened_never_shortened(self):
        self.ok("allow", "work", "perm.example", "--note", "erste")
        self.ok("allow", "work", "perm.example", "--for", "1h")
        self.assertEqual((self.one("perm.example", "work")["expires"], self.one("perm.example", "work")["note"]),
                         (None, "erste"))
        self.ok("allow", "work", "temp.example", "--for", "8h")
        long = self.one("temp.example", "work")["expires"]
        self.ok("allow", "work", "temp.example", "--for", "1h", "--note", "zweite")
        self.assertEqual((self.one("temp.example", "work")["expires"], self.one("temp.example", "work")["note"]),
                         (long, "zweite"))
        self.ok("allow", "work", "temp.example", "--for", "7d")
        self.assertAlmostEqual(self.one("temp.example", "work")["expires"], time.time() + 7 * 86400, delta=60)
        self.ok("allow", "work", "temp.example")
        self.assertIsNone(self.one("temp.example", "work")["expires"])
        self.assertEqual(len(self.stored()), 2)

    def test_same_domain_for_all_vms_and_one_vm_are_two_entries(self):
        self.ok("allow", "all", "example.org")
        self.ok("allow", "work", "example.org", "--for", "1h")
        self.assertEqual(sorted((e["scope"], e["expires"] is None) for e in self.stored()),
                         [("all", True), ("work", False)])

    def test_strong_signals_are_refused_also_with_force(self):
        # the proxy would block it whatever the entry (ADR 0021): the message says how to lift it
        for args in (["allow", "work", "evil.example"], ["allow", "all", "evil.example", "--for", "15min"],
                     ["allow", "work", "evil.example", "--force"], ["allow", "work", "evil.example", "--force",
                                                                    "--temporary"]):
            with self.subTest(args=args):
                said = self.refused(*args)
                self.assertTrue(said.startswith("evil.example has strong Signals (exfil), which block it whatever "
                                                "the Allowlist says, also with --force. Lift the Signal on the Host "
                                                "instead: "), said)
                for hint in ("agentbox watch-remove --force", "agentbox legitimate-add --force",
                             "agentbox check-domain evil.example"):
                    self.assertIn(hint, said)
        # with a stable code and the domain (ADR 0012)
        code, out, err = self.run_agentbox("allow", "work", "evil.example", "--force", "--json")
        failure = json.loads(err)
        self.assertEqual((code, out, failure["error"], failure["params"]),
                         (1, "", "domain_suspicious", {"domain": "evil.example"}))
        self.assertNotIn("allowlist.json", self.files())

    def test_while_the_signals_cannot_be_told_only_with_force_which_stores_it_unchecked(self):
        # the Watchlist cannot be read (the classifier exits 3)
        self.assertEqual(self.refused("allow", "work", "unknown.example"),
                         "Watchlist unreadable, the proxy lets nothing through: /etc/agentbox/watchlist.json: not "
                         "valid JSON; whether unknown.example has strong Signals cannot be checked. Allowing it "
                         "unchecked only with --force")
        self.assertEqual(self.ok("allow", "work", "unknown.example", "--force"), "work: unknown.example allowed\n")
        # a classifier that does not answer
        self.env["AGENTBOX_CLASSIFIER_SECONDS"] = "1"
        started = time.monotonic()
        self.assertEqual(self.refused("allow", "work", "slow.example"),
                         "Whether slow.example has strong Signals cannot be checked (agentbox-suspicious does not "
                         "answer). Allowing it unchecked only with --force")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(self.ok("allow", "work", "slow.example", "--force"), "work: slow.example allowed\n")

    def test_weak_signals_need_no_force(self):
        self.assertEqual(self.ok("allow", "work", "weak.example"), "work: weak.example allowed\n")

    def test_invalid_arguments(self):
        cases = [
            (["dev", "example.org"], "No such VM: dev"),
            (["status", "example.org"], "No such VM: status"),
            ([], "usage: agentbox allow <vm|all> <domain>|--regex PATTERN [--confirm-pattern] [--for D|--temporary] [--note TEXT] [--force] [--json]"),
            (["work"], "usage: agentbox allow <vm|all> <domain>|--regex PATTERN [--confirm-pattern] [--for D|--temporary] [--note TEXT] [--force] [--json]"),
            (["work", "--for", "2h", "example.org"], "--for must be 15min, 1h, 8h or 7d"),
            (["work", "example.org", "--for", "permanent"], "--for must be 15min, 1h, 8h or 7d"),
            (["work", "example.org", "--for", "1H"], "--for must be 15min, 1h, 8h or 7d"),
            (["work", "example.org", "--for"], "--for needs a value"),
            (["work", "example.org", "--for", "1h", "--temporary"], "--for and --temporary not together"),
            (["work", "example.org", "--temporary=1h"], "--temporary takes no value"),
            (["work", "example.org", "--note", "x" * 201], "--note: at most 200 printable characters on one line"),
            (["work", "example.org", "--note", "zwei\nZeilen"], "--note: at most 200 printable characters on one line"),
            (["work", "example.org", "--note", "a‮b"], "--note: at most 200 printable characters on one line"),
            (["work", "example.org", "--scope", "all"], "unknown option: --scope"),
            (["work", "example.org", "other.org"], "usage: agentbox allow <vm|all> <domain>|--regex PATTERN [--confirm-pattern] [--for D|--temporary] [--note TEXT] [--force] [--json]"),
            (["work", "example.org", "--regex", "^a$"], "usage: agentbox allow <vm|all> <domain>|--regex PATTERN [--confirm-pattern] [--for D|--temporary] [--note TEXT] [--force] [--json]"),
        ]
        for d in ("Example.org", "exa mple.org", "localhost", "-example.org", "example-.org", "example.org.", ""):
            cases.append((["work", d], f"invalid domain: {d}"))
        for args, message in cases:
            with self.subTest(args=args):
                self.assertEqual(self.refused("allow", *args), message)
        self.assertEqual(self.classified(), [])
        self.assertFalse(os.path.exists(os.path.join(self.conf, "allowlist.json")))

    def test_concurrent_allows_keep_every_entry(self):
        """The Control Room may send several requests at once; none may be lost."""
        domains = [f"d{i}.example" for i in range(12)]
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_DIR": self.dir,
               "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8"}
        procs = [subprocess.Popen([AGENTBOX, "allow", "priv", d], env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE) for d in domains]
        errors = [p.communicate(timeout=60)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * len(domains), errors)
        self.assertEqual(sorted(e["domain"] for e in self.stored()), sorted(domains))


class DisallowTest(CliTest):
    def setUp(self):
        super().setUp()
        self.store(entry("example.org", "work"), entry("example.org", "all"), entry("pypi.org", "work"))

    def test_removes_the_entry_of_that_scope_only(self):
        self.assertEqual(self.ok("disallow", "work", "example.org"), "work: example.org removed\n")
        self.assertEqual([(e["domain"], e["scope"]) for e in self.stored()],
                         [("example.org", "all"), ("pypi.org", "work")])
        self.assertEqual(self.json("disallow", "all", "example.org"),
                         {"scope": "all", "domain": "example.org", "regex": None, "removed": True,
                          "message": "all VMs: example.org removed"})
        self.assertEqual([e["domain"] for e in self.stored()], ["pypi.org"])

    def test_not_on_the_list_changes_nothing_and_is_no_activity(self):
        self.assertEqual(self.ok("disallow", "priv", "example.org"),
                         "priv: example.org is not on the Allowlist (applies to all VMs: agentbox disallow all "
                         "example.org)\n")
        self.assertEqual(self.json("disallow", "work", "other.org")["removed"], False)
        self.assertEqual(len(self.stored()), 3)
        self.assertEqual(self.activity(), [])

    def test_rejects_invalid_domains(self):
        self.assertEqual(self.refused("disallow", "work", "Example.org"), "invalid domain: Example.org")


class ChangeTest(CliTest):
    def test_extend_adds_to_the_remaining_time(self):
        soon = int(time.time()) + 600
        self.store(entry("a.example", "work", expires=soon), entry("b.example", "all", expires=1000))
        out = self.ok("extend", "work", "a.example", "--for", "1h")
        self.assertEqual(self.one("a.example", "work")["expires"], soon + 3600)
        self.assertEqual(out, f"work: a.example allowed until {self.until(soon + 3600)}\n")
        # an expired one (not yet removed by the timer) runs again from now
        result = self.json("extend", "all", "b.example", "--for=15min")
        self.assertAlmostEqual(result["expires"], time.time() + 900, delta=60)

    def test_extend_refuses_permanent_and_missing_entries(self):
        self.store(entry("a.example", "work"))
        self.assertEqual(self.refused("extend", "work", "a.example", "--for", "1h"),
                         "work: a.example is allowed permanently")
        self.assertEqual(self.refused("extend", "all", "a.example", "--for", "1h"),
                         "all VMs: a.example is not on the Allowlist")
        self.assertEqual(self.refused("extend", "work", "a.example"), "extend needs --for 15min, 1h, 8h or 7d")
        self.assertEqual(self.refused("extend", "work", "a.example", "--for", "2d"),
                         "--for must be 15min, 1h, 8h or 7d")

    def test_make_permanent(self):
        self.store(entry("a.example", "work", expires=int(time.time()) + 600))
        self.assertEqual(self.ok("make-permanent", "work", "a.example"), "work: a.example allowed permanently\n")
        self.assertIsNone(self.one("a.example", "work")["expires"])
        # already permanent: nothing changes, nothing to record
        self.assertEqual(self.ok("make-permanent", "work", "a.example"), "work: a.example allowed permanently\n")
        self.assertEqual(len(self.activity()), 1)
        self.assertEqual(self.refused("make-permanent", "priv", "a.example"),
                         "priv: a.example is not on the Allowlist")

    def test_strong_signals_are_refused_to_extend_or_make_permanent_also_with_force(self):
        later = int(time.time()) + 600
        self.store(entry("evil.example", "work", expires=later))
        for args in (["extend", "work", "evil.example", "--for", "1h"], ["make-permanent", "work", "evil.example"],
                     ["extend", "work", "evil.example", "--for", "1h", "--force"],
                     ["make-permanent", "work", "evil.example", "--force"]):
            with self.subTest(args=args):
                said = self.refused(*args)
                self.assertTrue(said.startswith("evil.example has strong Signals (exfil), which block it"), said)
                self.assertIn("agentbox check-domain evil.example", said)
                code, _, err = self.run_agentbox(*args, "--json")
                self.assertEqual((code, json.loads(err)["error"]), (1, "domain_suspicious"))
        self.assertEqual(self.one("evil.example", "work")["expires"], later)
        # while its Signals cannot be told, --force extends it unchecked
        self.store(entry("unknown.example", "work", expires=later))
        self.assertTrue(self.refused("extend", "work", "unknown.example", "--for", "1h").startswith(
            "Watchlist unreadable, the proxy lets nothing through: "))
        self.ok("extend", "work", "unknown.example", "--for", "1h", "--force")
        self.ok("make-permanent", "work", "unknown.example", "--force")
        self.assertIsNone(self.one("unknown.example", "work")["expires"])

    def test_set_note(self):
        self.store(entry("a.example", "all", note="alt"))
        self.assertEqual(self.ok("set-note", "all", "a.example", "--note", "package source of X"),
                         "all VMs: note on a.example saved\n")
        self.assertEqual(self.one("a.example", "all")["note"], "package source of X")
        self.ok("set-note", "all", "a.example", "--note=")
        self.assertEqual(self.one("a.example", "all")["note"], "")
        self.assertEqual(self.refused("set-note", "all", "a.example"), "set-note needs --note TEXT")
        self.assertEqual(self.refused("set-note", "work", "a.example", "--note", "x"),
                         "work: a.example is not on the Allowlist")
        self.assertEqual(self.classified(), [])

    def test_activity_of_each_command(self):
        self.store(entry("a.example", "all", expires=int(time.time()) + 600))
        for args in (["allow", "all", "b.example", "--for", "1h"], ["allow", "work", "c.example", "--temporary"],
                     ["allow", "priv", "unknown.example", "--note=x", "--force"],
                     ["extend", "all", "a.example", "--for=8h"], ["make-permanent", "all", "a.example"],
                     ["set-note", "all", "a.example", "--note", "geheim?"], ["disallow", "all", "a.example"]):
            self.ok("--actor", FIREFOX, *args)
        self.assertEqual(self.activity(), [
            ("allowlist", "allow", None, "Allow b.example for all VMs for 1 hour"),
            ("allowlist", "allow", "work", "Allow c.example temporarily"),
            ("allowlist", "allow", "priv", "Allow unknown.example with --force"),
            ("allowlist", "extend", None, "Extend the Allowlist entry a.example for all VMs by 8 hours"),
            ("allowlist", "make-permanent", None, "Make the Allowlist entry a.example for all VMs permanent"),
            ("allowlist", "set-note", None, "Note on the Allowlist entry a.example for all VMs"),
            ("allowlist", "disallow", None, "Remove the Allowlist entry a.example for all VMs"),
        ])
        self.assertEqual({e["AGENTBOX_ACTOR"] for e in self.journald.entries()}, {FIREFOX})




class ListTest(CliTest):
    def setUp(self):
        super().setUp()
        self.now = int(time.time())
        self.store(entry("github.com", "all"), entry("docs.rs", "priv", expires=self.now + 3600, note="Rust"),
                   entry("old.example", "work", expires=self.now - 60), entry("pypi.org", "work"))
        self.journal([
            proxy_line("work", "ALLOWED api.github.com (allowlist github.com all)", 600),
            proxy_line("priv", "ALLOWED github.com (allowlist github.com all)", 500),
            proxy_line("priv", "ALLOWED docs.rs (allowlist docs.rs priv)", 400),
            proxy_line("work", "ALLOWED files.pypi.org (allowlist pypi.org work)", 300),
            proxy_line("work", "ALLOWED github.com (allowlist github.com all)", 25 * 3600),     # older than a day
            proxy_line("work", "ALLOWED pypi.org (open web)", 100),
            proxy_line("work", "BLOCKED pypi.org (not on the Allowlist)", 50),
        ])

    def rows(self, *args):
        return {(r["domain"], r["scope"]): r for r in self.json("allowlist", *args)}

    def test_every_entry_with_remaining_time_and_uses(self):
        rows = self.json("allowlist")
        self.assertEqual([(r["domain"], r["scope"]) for r in rows],
                         [("github.com", "all"), ("docs.rs", "priv"), ("old.example", "work"), ("pypi.org", "work")])
        docs = rows[1]
        self.assertAlmostEqual(docs.pop("remaining"), 3600, delta=60)
        self.assertEqual(docs, {**entry("docs.rs", "priv", expires=self.now + 3600, note="Rust"), "regex": None,
                                "expired": False, "uses_24h": 1, "refused": None})
        self.assertEqual((rows[0]["uses_24h"], rows[0]["remaining"], rows[0]["expired"]), (2, None, False))
        self.assertEqual((rows[2]["expired"], rows[2]["remaining"], rows[2]["uses_24h"]), (True, 0, 0))
        self.assertEqual(rows[3]["uses_24h"], 1)

    def test_reads_the_proxy_logs_of_the_last_24_hours(self):
        self.json("allowlist")
        with open(os.path.join(self.dir, "calls.jsonl")) as f:
            [call] = [json.loads(line)["argv"] for line in f]
        self.assertIn("--namespace=+agentbox", call)
        self.assertEqual(sorted(a for a in call if a.startswith("--identifier=")),
                         ["--identifier=agentbox-proxy-priv", "--identifier=agentbox-proxy-work"])
        since = int([a for a in call if a.startswith("--since=@")][0][len("--since=@"):])
        self.assertAlmostEqual(since, time.time() - 86400, delta=60)

    def test_uses_count_only_the_vms_proxy(self):
        line = proxy_line("priv", "ALLOWED docs.rs (allowlist docs.rs priv)", 30)
        self.journal([proxy_line("priv", "ALLOWED docs.rs (allowlist docs.rs priv)", 400),
                      written_by(line, FORGED), written_by(line, proxy("work"))])
        code, out, err = self.run_agentbox("allowlist", "priv", "--json")
        # a local user's entries are not even read; the proxy of work's are, and left out
        self.assertEqual((code, err), (0, "agentbox: journal entries without a known writer left out: 1\n"))
        self.assertEqual({r["domain"]: r["uses_24h"] for r in json.loads(out)}, {"docs.rs": 1, "github.com": 0})

    def test_filter_by_vm_or_all(self):
        self.assertEqual(sorted(self.rows("priv")), [("docs.rs", "priv"), ("github.com", "all")])
        self.assertEqual(sorted(self.rows("all")), [("github.com", "all")])
        self.assertEqual(self.refused("allowlist", "dev"), "No such VM: dev")
        self.assertEqual(self.refused("allowlist", "work", "priv"), "usage: agentbox allowlist [<vm>|all] [--json]")

    def test_text(self):
        lines = self.ok("allowlist", "work").splitlines()
        self.assertEqual(lines, [
            "github.com                               all VMs          permanent              2x",
            "old.example                              work             expired                0x",
            "pypi.org                                 work             permanent              1x",
        ])
        docs = self.ok("allowlist", "priv").splitlines()[1]
        self.assertTrue(docs.startswith("docs.rs                                  priv             until "), docs)
        self.assertTrue(docs.endswith("     1x  Rust"), docs)

    def test_an_unreadable_journal_leaves_uses_open(self):
        self.scenario(journalctl_exit=4)
        code, out, err = self.run_agentbox("allowlist", "--json")
        self.assertEqual(code, 0)
        self.assertEqual({r["uses_24h"] for r in json.loads(out)}, {None})
        self.assertIn("uses not readable", err)

    def test_a_broken_store_is_an_error(self):
        write(os.path.join(self.conf, "allowlist.json"), '{"entries": [{"domain": "x"}]}')
        code, out, err = self.run_agentbox("allowlist")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("allowlist.json: broken entry", err)
        self.assertEqual(self.run_agentbox("allow", "work", "a.example")[0], 1)


class ExpireTest(CliTest):
    def test_removes_expired_entries_and_records_each(self):
        now = int(time.time())
        self.store(entry("a.example", "work", expires=now - 120), entry("b.example", "all", expires=now - 60),
                   entry("c.example", "work", expires=now + 600), entry("d.example", "priv"))
        out = self.ok("--actor=timer", "expire-allowlist")
        self.assertEqual(out, "all VMs: b.example expired\nwork: a.example expired\n")
        self.assertEqual(sorted(e["domain"] for e in self.stored()), ["c.example", "d.example"])
        entries = self.journald.entries()
        self.assertEqual([(e["AGENTBOX_KIND"], e["AGENTBOX_ACTION"], e.get("AGENTBOX_VM"), e["AGENTBOX_ACTOR"],
                           e["AGENTBOX_PARAM_DOMAIN"], e["AGENTBOX_PARAM_SCOPE"]) for e in entries],
                         [("allowlist", "allowlist.expired", None, "timer", "b.example", "all"),
                          ("allowlist", "allowlist.expired", "work", "timer", "a.example", "work")])
        self.assertTrue(entries[0]["AGENTBOX_DESCRIPTION"].startswith(
            "Temporary Allowlist entry b.example for all VMs expired ("), entries[0])
        self.assertTrue(entries[1]["AGENTBOX_DESCRIPTION"].startswith("Temporary Allowlist entry a.example expired"))
        self.assertEqual(entries[1]["AGENTBOX_EXPIRED"], str(now - 120))

    def test_nothing_expired(self):
        self.store(entry("c.example", "work", expires=int(time.time()) + 600))
        before = os.stat(os.path.join(self.conf, "allowlist.json"))
        self.assertEqual(self.json("--actor=timer", "expire-allowlist"), {"expired": [], "forbids_expired": []})
        self.assertEqual(self.ok("--actor=timer", "expire-allowlist"), "")
        after = os.stat(os.path.join(self.conf, "allowlist.json"))
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertEqual(self.journald.entries(), [])

    def test_the_installed_timer_runs_it_every_minute_as_timer(self):
        """The package's units; agentbox setup enables and starts the timer (test_setup.py)."""
        with open(os.path.join(REPO, "rpm", "units", "agentbox-allowlist-expire.service")) as f:
            self.assertIn("ExecStart=/usr/bin/agentbox --actor=timer expire-allowlist\n", f.read())
        with open(os.path.join(REPO, "rpm", "units", "agentbox-allowlist-expire.timer")) as f:
            self.assertIn("OnUnitActiveSec=1min\n", f.read())


if __name__ == "__main__":
    unittest.main()
