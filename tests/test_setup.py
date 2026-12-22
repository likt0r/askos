"""`agentbox setup` (ADR 0009): Local-only, the default mode, Network mode, and its Host steps
(#102).

The real CLI runs with AGENTBOX_ROOT pointing at a temporary root, the Release's programs and
lists installed under it as the RPM lays them out, and fake virsh, qemu-img, systemctl,
virt-install, firewall-cmd, getent, usermod, gpasswd and chattr on PATH (see test_registry.py).
The password hash is made by the real Control Room backend, the certificate by the real
openssl, and the detection self-test by the real proxy and classifier.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vm_records  # noqa: E402
from fake_journald import Journald  # noqa: E402
from real_cli import AGENTBOX, REPO, fake  # noqa: E402
from test_registry import PRIV_UUID, RegistryTest  # noqa: E402
from agentbox import hoststeps  # noqa: E402

PASSWORD = "correct horse battery staple"
# alice runs `sudo agentbox setup` (SUDO_USER) and becomes the owner user
LOCAL_RECORD = {"mode": "local", "bind": "127.0.0.1", "web_port": 8800, "owner_user": "alice"}
NETWORK_ARGS = ["--mode", "network", "--bind", "192.0.2.8", "--home-network", "192.0.2.0/24"]
LIBVIRT_GID = 975
# the units setup enables itself; all of them run once it is done
ENABLED = ["agentbox-alert-watch.service", "agentbox-allowlist-expire.timer", "agentbox-command.socket",
           "agentbox-container-image-cleanup.timer", "agentbox-vmnet.service", "agentbox-ports.service",
           "agentbox-web.service",
           "libvirt-guests.service"]
SEEDS = ("allowlist.json", "watchlist.json", "legitimate.json")


def accounts(home):
    """A Fedora Host after `dnf install agentbox`: alice and bob, the Control Room's service user,
    libvirt and agentbox-journal without members."""
    return {"users": {"root": {"uid": 0, "gid": 0, "home": "/root"},
                      "alice": {"uid": 1000, "gid": 1000, "home": os.path.join(home, "alice")},
                      "bob": {"uid": 1001, "gid": 1001, "home": os.path.join(home, "bob")},
                      "agentbox-web": {"uid": 990, "gid": 990, "home": "/", "shell": "/usr/sbin/nologin"}},
            "groups": {"alice": {"gid": 1000, "members": []}, "bob": {"gid": 1001, "members": []},
                       "libvirt": {"gid": LIBVIRT_GID, "members": []},
                       "agentbox-journal": {"gid": 974, "members": []}}}


def meaningful(text):
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def rich_rules(net="192.0.2.0/24", web=8800):
    """(accept, reject) rules of Network mode, as setup sets them."""
    accept = [f'rule priority="-110" family="ipv4" source address="{net}" port port="{p}" protocol="tcp" accept'
              for p in (str(web), "6801-7054", "2201-2454")]
    reject = [f'rule priority="-100" family="{fam}" port port="{p}" protocol="tcp" reject'
              for p in (str(web), "6768-7054", "16768", "2201-2454") for fam in ("ipv4", "ipv6")]
    return accept, reject


class JournalSocketsTest(unittest.TestCase):
    """hoststeps.journal_sockets() as root, with ownership faked: the state journald's first
    start leaves (directory and sockets root:systemd-journal) is repaired, once."""
    JOURNALD_GID, JOURNAL_GID = 190, 974
    RESTART = ["try-restart", "agentbox-proxy-*.service", "agentbox-web.service"]

    def setUp(self):
        sys.path.insert(0, REPO)
        try:
            from agentbox import activity, errors, hoststeps, paths, programs
        finally:
            sys.path.remove(REPO)
        self.hoststeps, self.errors = hoststeps, errors
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state)
        self.marker = os.path.join(self.state, "pending", "journal-streams")
        self.restart_fails = False
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.owner = {self.folder: (0, 0)}
        self.calls = []
        self.groups = {"systemd-journal": self.JOURNALD_GID, "agentbox-journal": self.JOURNAL_GID}
        for name in hoststeps.JOURNAL_SOCKETS:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.bind(os.path.join(self.folder, name))
            os.chmod(os.path.join(self.folder, name), 0o660)
            self.owner[os.path.join(self.folder, name)] = (0, self.JOURNAL_GID)
        os.chmod(self.folder, 0o755)
        real_lstat, owner = os.lstat, self.owner

        def lstat(path):
            st = list(real_lstat(path))
            st[4], st[5] = owner[path]
            return os.stat_result(st)

        def chown(path, uid, gid):
            old = owner[path]
            owner[path] = (old[0] if uid == -1 else uid, old[1] if gid == -1 else gid)

        def group(name, comes_with):
            if name not in self.groups:
                self.errors.die(f"the group {name} is missing ({comes_with})", error="action_failed", group=name)
            return self.groups[name], set()

        def systemctl(*args, **limits):
            self.calls.append(list(args))
            if self.restart_fails:
                self.errors.die("systemctl try-restart fails", error="action_failed", program="systemctl")

        for patch in (mock.patch.object(activity, "JOURNAL_RUN", self.folder), mock.patch.object(paths, "STATE", self.state),
                      mock.patch.object(os, "geteuid", lambda: 0),
                      mock.patch.object(os, "lstat", lstat), mock.patch.object(os, "chown", chown),
                      mock.patch.object(hoststeps, "_group", group),
                      mock.patch.object(programs, "systemctl", systemctl)):
            patch.start()
            self.addCleanup(patch.stop)

    def sockets(self, gid):
        return {name: self.owner[os.path.join(self.folder, name)] for name in self.hoststeps.JOURNAL_SOCKETS} == \
            {name: (0, gid) for name in self.hoststeps.JOURNAL_SOCKETS}

    def test_the_state_journald_leaves_is_repaired_and_the_proxies_restart_once(self):
        self.owner[self.folder] = (0, 0)
        for name in self.hoststeps.JOURNAL_SOCKETS:
            self.owner[os.path.join(self.folder, name)] = (0, self.JOURNALD_GID)
        said = self.hoststeps.journal_sockets()
        self.assertEqual(self.owner[self.folder], (0, self.JOURNALD_GID))
        self.assertTrue(self.sockets(self.JOURNAL_GID))
        self.assertEqual(self.calls, [self.RESTART])
        self.assertFalse(os.path.exists(self.marker))
        self.assertEqual(said, [f"{self.folder}: root:systemd-journal, mode 755"] +
                         [f"{self.folder}/{n}: agentbox-journal, mode 660" for n in ("stdout", "socket", "dev-log")] +
                         ["running proxies and the Control Room restarted to reconnect their log streams"])
        self.calls.clear()
        self.assertEqual(self.hoststeps.journal_sockets(), [])
        self.assertEqual(self.calls, [])

    def test_a_failed_restart_is_tried_again_by_the_next_run(self):
        for name in self.hoststeps.JOURNAL_SOCKETS:
            self.owner[os.path.join(self.folder, name)] = (0, self.JOURNALD_GID)
        self.restart_fails = True
        with self.assertRaises(self.errors.Fail):
            self.hoststeps.journal_sockets()
        self.assertTrue(os.path.exists(self.marker))
        self.assertTrue(self.sockets(self.JOURNAL_GID))
        self.restart_fails = False
        self.calls.clear()
        self.assertEqual(self.hoststeps.journal_sockets()[-1:],
                         ["running proxies and the Control Room restarted to reconnect their log streams"])
        self.assertEqual(self.calls, [self.RESTART])
        self.assertFalse(os.path.exists(self.marker))
        self.calls.clear()
        self.assertEqual(self.hoststeps.journal_sockets(), [])
        self.assertEqual(self.calls, [])

    def test_only_the_directory_wrong_is_repaired_without_a_restart(self):
        self.owner[self.folder] = (0, 0)
        os.chmod(self.folder, 0o700)
        said = self.hoststeps.journal_sockets()
        self.assertEqual(said, [f"{self.folder}: root:systemd-journal, mode 755"])
        self.assertEqual(os.stat(self.folder).st_mode & 0o777, 0o755)
        self.assertEqual(self.calls, [])

    def test_a_missing_group_of_journald_stops_setup(self):
        del self.groups["systemd-journal"]
        with self.assertRaisesRegex(self.errors.Fail, "group systemd-journal is missing"):
            self.hoststeps.journal_sockets()


class SetupTest(RegistryTest):
    def setUp(self):
        super().setUp()
        bin_dir = os.path.join(self.dir, "bin")
        fake(os.path.join(bin_dir, "firewall-cmd"), "fake_firewall_cmd.py")
        fake(os.path.join(bin_dir, "chattr"), "fake_chattr.py")
        for program in ("getent", "usermod", "gpasswd"):
            with open(os.path.join(bin_dir, program), "w") as f:
                f.write(f'#!/bin/sh\nexec python3 "{os.path.join(REPO, "tests", "fake_accounts.py")}" {program} "$@"\n')
            os.chmod(os.path.join(bin_dir, program), 0o755)
        # what the RPM installs: the Control Room backend, the proxy and classifier of the
        # self-test, the lists a new Host starts with
        libexec = self.path("usr/libexec")
        os.makedirs(libexec)
        for name, folder in (("agentbox-web", "web"), ("agentbox-proxy", "proxy"), ("agentbox-suspicious", "proxy")):
            os.symlink(os.path.join(REPO, folder, name), os.path.join(libexec, name))
        os.makedirs(self.path("usr/share/agentbox/lists"))
        for name in SEEDS:
            shutil.copy(os.path.join(REPO, "proxy", name), self.path("usr/share/agentbox/lists"))
        os.makedirs(self.path("etc/sysconfig"))
        # a Host for build VMs: KVM and 32 GiB of memory (BuildVmStepTest takes them away)
        for folder in ("dev", "proc"):
            os.makedirs(self.path(folder), exist_ok=True)
        self.write("dev/kvm", "")
        self.write("proc/meminfo", "MemTotal:       32768000 kB\nMemAvailable:   30000000 kB\n")
        self.password_file = os.path.join(self.dir, "password")
        with open(self.password_file, "w") as f:
            f.write(PASSWORD + "\n")

    def scenario(self, **s):
        """A Host fresh from the RPM unless said otherwise: its users and groups, and no VMs in
        libvirt (work and priv not defined)."""
        vms = {"work": {"defined": False}, "priv": {"defined": False}, **s.pop("vms", {})}
        super().scenario(**{"accounts": accounts(os.path.join(self.dir, "home")), "vms": vms, **s})

    def setup_run(self, *args, stdin=None, sudo_user="alice", sudo_uid=None):
        """(exit code, stdout, stderr) of `agentbox setup` as run with sudo by sudo_user (None:
        by root itself), with SUDO_UID when given; stdin is never a terminal."""
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
               "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC"}
        if sudo_user:
            env["SUDO_USER"] = sudo_user
        if sudo_uid is not None:
            env["SUDO_UID"] = str(sudo_uid)
        r = subprocess.run([AGENTBOX, "setup", *args], capture_output=True, text=True, env=env, timeout=120,
                           input=stdin if stdin is not None else "")
        return r.returncode, r.stdout, r.stderr

    def ok(self, *args, **kw):
        code, out, err = self.setup_run(*args, **kw)
        self.assertEqual(code, 0, err)
        return out

    def host_setup(self):
        return json.loads(self.read("etc/agentbox/host.json"))

    def san(self):
        out = subprocess.run(["openssl", "x509", "-in", self.path("etc/agentbox/web/cert.pem"), "-noout", "-ext",
                              "subjectAltName"], capture_output=True, text=True).stdout
        return out

    def firewall_calls(self):
        return self.calls("firewall-cmd")

    def rich(self, verb):
        """The rich rules passed to --add-rich-rule / --remove-rich-rule, in order."""
        prefix = f"--{verb}-rich-rule="
        return [a[len(prefix):] for c in self.firewall_calls() for a in c["argv"] if a.startswith(prefix)]

    def fake_state(self, name, default=None):
        """What a fake keeps as changed so far (firewall.json, systemctl.json, accounts.json)."""
        try:
            with open(os.path.join(self.dir, name)) as f:
                return json.load(f)
        except FileNotFoundError:
            return default

    def members(self, group):
        state = self.fake_state("accounts.json") or accounts(os.path.join(self.dir, "home"))
        return sorted(state["groups"][group]["members"])

    def enabled(self):
        return self.fake_state("systemctl.json", {"enabled": []})["enabled"]

    def zone(self, name, side="permanent"):
        return self.fake_state("firewall.json")[side][name]

    def changing_calls(self):
        """The calls that change something: firewall-cmd adding, removing or reloading, usermod,
        gpasswd and chattr, and systemctl other than asking and other than regenerate's `enable --now`
        of units setup does not enable itself (they are enabled already from then on)."""
        out = []
        for c in self.calls():
            argv = c["argv"]
            if c["cmd"] in ("usermod", "gpasswd", "chattr"):
                out.append(c)
            elif c["cmd"] == "firewall-cmd" and any(a.startswith(("--add-", "--remove-")) or a == "--reload"
                                                    for a in argv):
                out.append(c)
            elif c["cmd"] == "systemctl" and argv[0] not in ("is-enabled", "is-active") \
                    and argv != ["reload-or-restart", "agentbox-ports.service"] \
                    and not (argv[:2] == ["enable", "--now"] and not set(argv[2:]) & set(ENABLED)):
                out.append(c)
        return out

class LocalOnlyTest(SetupTest):
    def test_sets_the_host_up_for_this_machine_only(self):
        out = self.ok("--password-file", self.password_file)
        self.assertEqual(self.host_setup(), LOCAL_RECORD)
        self.assertEqual(self.mode("etc/agentbox/host.json"), 0o644)
        self.assertIn("https://127.0.0.1:8800", out)
        self.assertRegex(out, r"fingerprint[^:]*: ([0-9A-F]{2}:){31}[0-9A-F]{2}")
        # the Control Room is started with the new mode
        systemctl = [c["argv"] for c in self.calls("systemctl")]
        self.assertLess(systemctl.index(["enable", "agentbox-web.service"]),
                        systemctl.index(["restart", "agentbox-web.service"]))
        self.assertEqual(systemctl[-1], ["reload-or-restart", "agentbox-ports.service"])
        # nothing is opened towards a network: no rule, only the zone of the VM networks changes
        self.assertEqual(self.rich("add"), [])
        changes = [c["argv"] for c in self.changing_calls() if c["cmd"] == "firewall-cmd"]
        self.assertTrue(changes)
        self.assertTrue(all("--zone=libvirt" in a or a == ["--reload"] for a in changes), changes)

    def test_stores_a_hash_of_the_password_readable_by_the_control_room_group_only(self):
        self.ok("--password-file", self.password_file)
        stored = self.read("etc/agentbox/web/password")
        self.assertRegex(stored, r"^scrypt\$32768\$8\$1\$[0-9a-f]+\$[0-9a-f]+\n$")
        self.assertNotIn(PASSWORD, stored)
        self.assertEqual(self.mode("etc/agentbox/web/password"), 0o640)
        self.assertEqual(self.mode("etc/agentbox/web"), 0o750)

    def test_creates_a_certificate_for_loopback_and_the_given_name(self):
        out = self.ok("--password-stdin", "--cert-name", "laptop", "--json", stdin=PASSWORD + "\n")
        self.assertTrue(json.loads(out)["certificate_created"])
        self.assertEqual(self.mode("etc/agentbox/web/key.pem"), 0o640)
        self.assertEqual(self.mode("etc/agentbox/web/cert.pem"), 0o644)
        san = self.san()
        for name in ("DNS:localhost", "IP Address:127.0.0.1", "DNS:laptop"):
            self.assertIn(name, san)
        self.assertEqual(self.host_setup(), {**LOCAL_RECORD, "cert_name": "laptop"})

    def test_remembers_the_owner_user(self):
        self.ok("--password-file", self.password_file, "--owner-user", "bob")
        self.assertEqual(self.host_setup(), {**LOCAL_RECORD, "owner_user": "bob"})

    def test_refuses_a_password_that_is_too_short_and_writes_nothing(self):
        for pw in ("", "fifteen chars!!"):
            with self.subTest(pw):
                code, out, err = self.setup_run("--password-stdin", stdin=pw + "\n")
                self.assertEqual(code, 1)
                self.assertIn("at least 16 characters", err)
                self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
                self.assertFalse(os.path.exists(self.path("etc/agentbox/web/password")))
                self.assertEqual(self.calls("systemctl"), [])

    def test_without_a_password_source_and_without_a_terminal_it_asks_for_one_option(self):
        code, _, err = self.setup_run()
        self.assertEqual(code, 1)
        self.assertIn("--password-file", err)
        self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))

    def test_refuses_options_and_modes_it_does_not_know(self):
        for args in (["--bogus"], ["network"], ["--mode", "both"], ["--mode"], ["--cert-name", "a b"], ["--owner-user", "x/y"]):
            with self.subTest(args):
                code, _, err = self.setup_run(*args, "--password-file", self.password_file)
                self.assertEqual(code, 2, err)
                self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))


class NetworkModeTest(SetupTest):
    def test_sets_the_host_up_for_the_named_home_network(self):
        out = self.ok(*NETWORK_ARGS, "--cert-name", "titan", "--password-file", self.password_file)
        self.assertEqual(self.host_setup(), {"mode": "network", "bind": "192.0.2.8", "web_port": 8800,
                                             "home_network": "192.0.2.0/24",
                                             "cert_name": "titan", "owner_user": "alice"})
        self.assertIn("https://192.0.2.8:8800", out)
        self.assertIn("192.0.2.0/24", out)
        systemctl = [c["argv"] for c in self.calls("systemctl")]
        self.assertLess(systemctl.index(["enable", "agentbox-web.service"]),
                        systemctl.index(["restart", "agentbox-web.service"]))
        self.assertEqual(systemctl[-1], ["reload-or-restart", "agentbox-ports.service"])

    def test_the_firewall_accepts_only_that_network_and_rejects_the_rest(self):
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        accept, reject = rich_rules()
        self.assertEqual(sorted(self.rich("add")), sorted(accept + reject))
        self.assertEqual(self.rich("remove"), [])
        # the accept rules are the ones titan has today, the reject rules cover both address families
        self.assertIn('rule priority="-110" family="ipv4" source address="192.0.2.0/24" port port="8800" '
                      'protocol="tcp" accept', accept)
        self.assertIn('rule priority="-100" family="ipv6" port port="6768-7054" protocol="tcp" reject', reject)
        # the SSH ports like the Orca ports (ADR 0020)
        self.assertIn('rule priority="-110" family="ipv4" source address="192.0.2.0/24" port port="2201-2454" '
                      'protocol="tcp" accept', accept)
        self.assertIn('rule priority="-100" family="ipv6" port port="2201-2454" protocol="tcp" reject', reject)
        calls = [c["argv"] for c in self.firewall_calls()]
        self.assertEqual([c["argv"] for c in self.changing_calls() if c["cmd"] == "firewall-cmd"][-1], ["--reload"])
        self.assertTrue(all("--permanent" in a for a in calls if any(x.startswith("--add-rich-rule") for x in a)))
        # the Own table carries the same accept, and was loaded before the Adapter was told
        self.assertIn('ip saddr 192.0.2.0/24 tcp dport { 8800, 6801-7054, 2201-2454 } accept',
                      self.read("etc/agentbox/ports.nft"))
        argv = [c["argv"] for c in self.calls("systemctl")]
        self.assertLess(argv.index(["reload-or-restart", "agentbox-ports.service"]),
                        argv.index(["restart", "agentbox-web.service"]))

    def test_rules_that_are_already_there_are_not_added_again(self):
        accept, reject = rich_rules()
        self.scenario(firewall_rules=accept + reject)
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        self.assertEqual(self.rich("add"), [])

    def test_the_certificate_names_the_address_and_the_given_name(self):
        self.ok(*NETWORK_ARGS, "--cert-name", "titan.example", "--password-file", self.password_file)
        san = self.san()
        for name in ("IP Address:192.0.2.8", "IP Address:127.0.0.1", "DNS:titan.example", "DNS:localhost"):
            self.assertIn(name, san)

    def test_another_port_is_used_everywhere(self):
        self.ok(*NETWORK_ARGS, "--web-port", "9443", "--password-file", self.password_file)
        self.assertEqual(self.host_setup()["web_port"], 9443)
        self.assertTrue(any('port port="9443"' in r for r in self.rich("add")))
        self.assertFalse(any('port port="8800"' in r for r in self.rich("add")))

    def test_switching_from_local_only_rebinds_the_orca_ports_of_existing_vms(self):
        vm_records.write(self.root)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        self.ok("--password-file", self.password_file)
        self.assertIn("ListenStream=127.0.0.1:6802\n", self.read("etc/systemd/system/agentbox-gui-priv.socket"))
        # the mode switch needs no password: the one there stays (#138)
        password = self.read("etc/agentbox/web/password")
        out = self.ok(*NETWORK_ARGS, "--force")
        self.assertIn("the existing password stays", out)
        self.assertEqual(self.read("etc/agentbox/web/password"), password)
        self.assertIn("ListenStream=6802\n", self.read("etc/systemd/system/agentbox-gui-priv.socket"))

    def test_another_home_network_takes_back_only_what_no_longer_applies(self):
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        old_accept, old_reject = rich_rules()
        new_accept, _ = rich_rules(net="10.0.0.0/24")
        self.scenario(firewall_rules=old_accept + old_reject)
        self.forget_calls()
        self.ok(*NETWORK_ARGS[:5], "10.0.0.0/24", "--force")
        self.assertEqual(sorted(self.rich("remove")), sorted(old_accept))
        self.assertEqual(sorted(self.rich("add")), sorted(new_accept))
        table = self.read("etc/agentbox/ports.nft")
        self.assertIn("10.0.0.0/24", table)
        self.assertNotIn("192.0.2.0/24", table)

    def test_an_unreadable_host_firewall_still_takes_the_old_home_network_out_of_the_own_table(self):
        """The Adapter changes nothing in a firewall it cannot read, but the Own table is Agent
        Box's own: the last step leaves it with the recorded Host setup alone."""
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        old_accept, reject = rich_rules()
        unknown = "table inet outside {\n  chain input {\n    type filter hook input priority filter; policy drop;\n  }\n}\n"
        self.scenario(firewall_rules=old_accept + reject, nft_ruleset=unknown)
        self.forget_calls()
        out = self.ok(*NETWORK_ARGS[:5], "10.0.0.0/24", "--force")
        self.assertIn("its noted openings stay", out)
        table = self.read("etc/agentbox/ports.nft")
        self.assertIn("10.0.0.0/24", table)
        self.assertNotIn("192.0.2.0/24", table)
        self.assertEqual(self.rich("add") + self.rich("remove"), [])
        self.assertFalse(os.path.exists(self.path("var/lib/agentbox/pending/home-network-rules.json")))

    def test_a_switch_that_stops_after_the_host_setup_keeps_the_old_table_for_regenerate(self):
        """A Network-to-Local-only switch writes the new Host setup, then stops. NOTED keeps the
        old setup and openings, so regenerate (or a reboot) still has them; the next setup
        takes them back only once every listener moved."""
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        old_accept, reject = rich_rules()
        self.scenario(systemctl_fails=["restart"])
        code, _, err = self.setup_run("--mode", "local", "--force")
        self.assertEqual(code, 1, err)
        self.assertEqual(self.host_setup()["mode"], "local")
        self.assertIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        self.scenario()
        self.forget_calls()
        self.assertEqual(self.run_agentbox("regenerate")[0], 0)
        self.assertIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        for side in ("permanent", "runtime"):
            self.assertEqual(sorted(self.zone("public", side)["rich_rules"]), sorted(old_accept + reject))
        self.ok()
        self.assertNotIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        for side in ("permanent", "runtime"):
            self.assertEqual(self.zone("public", side)["rich_rules"], [])

    def test_a_change_that_stops_before_the_host_setup_leaves_no_rule_of_the_new_home_network(self):
        """The Own table of the new home network comes first; a run that stops before the Host
        setup is written keeps the old one. Running setup again leaves exactly the rules of the
        recorded Host setup: those of the new home network go, those of the old one stay."""
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        old_accept, reject = rich_rules()
        new_accept, _ = rich_rules(net="10.0.0.0/24")
        self.forget_calls()
        os.chmod(self.path("etc/agentbox"), 0o555)      # ports.nft cannot be replaced
        try:
            code, _, err = self.setup_run(*NETWORK_ARGS[:5], "10.0.0.0/24", "--force")
        finally:
            os.chmod(self.path("etc/agentbox"), 0o755)
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at Firewall for the home network: ", err)
        self.assertEqual(self.host_setup()["home_network"], "192.0.2.0/24")
        # The new Own table was noted but could not be loaded, so no new Adapter rule was added.
        self.assertEqual(self.rich("add"), [])
        self.assertIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        self.assertNotIn("10.0.0.0/24", self.read("etc/agentbox/ports.nft"))
        self.forget_calls()
        self.ok()
        # It was noted, never added: there is nothing to remove, and nothing was claimed.
        self.assertEqual(self.rich("remove"), [])
        for side in ("permanent", "runtime"):
            self.assertEqual(sorted(self.zone("public", side)["rich_rules"]), sorted(old_accept + reject))
        # and nothing is left to take back: the next run changes no rule
        self.forget_calls()
        self.ok()
        self.assertEqual(self.rich("remove"), [])

    def test_refuses_what_makes_no_sense_and_changes_nothing(self):
        base = ["--password-file", self.password_file]
        cases = {
            "no address": (2, NETWORK_ARGS[:2] + NETWORK_ARGS[4:]),
            "no home network": (2, NETWORK_ARGS[:4] + NETWORK_ARGS[6:]),
            "address is a name": (1, ["--mode", "network", "--bind", "titan", *NETWORK_ARGS[4:]]),
            "loopback address": (1, ["--mode", "network", "--bind", "127.0.0.1", *NETWORK_ARGS[4:]]),
            "every address": (1, ["--mode", "network", "--bind", "0.0.0.0", *NETWORK_ARGS[4:]]),
            "network with host bits": (1, [*NETWORK_ARGS[:4], "--home-network", "192.0.2.8/24"]),
            "not a network": (1, [*NETWORK_ARGS[:4], "--home-network", "home"]),
            "network option in Local-only": (2, ["--bind", "192.0.2.8"]),
            "port as text": (2, [*NETWORK_ARGS, "--web-port", "https"]),
            "port out of range": (1, [*NETWORK_ARGS, "--web-port", "70000"]),
            "port below 1024": (1, ["--web-port", "443"]),
        }
        for name, (exit_code, args) in cases.items():
            with self.subTest(name):
                code, _, err = self.setup_run(*args, *base)
                self.assertEqual(code, exit_code, err)
                self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
                self.assertFalse(os.path.exists(self.path("etc/agentbox/web/password")))
                self.assertEqual(self.firewall_calls(), [])
                self.assertEqual(self.calls("systemctl"), [])

    def test_the_control_rooms_port_is_1024_or_higher(self):
        """It runs without capabilities (ADR 0029), so it could not bind a lower one."""
        code, out, err = self.setup_run("--web-port", "443", "--password-file", self.password_file, "--json")
        self.assertEqual((code, out), (1, ""), err)
        said = json.loads(err.strip().splitlines()[-1])
        self.assertIn("web_port must be 1024 or higher, not 443: the Control Room runs without capabilities",
                      said["message"])
        self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
        self.ok("--web-port", "1024", "--password-file", self.password_file)
        self.assertEqual(json.loads(self.read("etc/agentbox/host.json"))["web_port"], 1024)


class ExistingHostTest(SetupTest):
    def test_does_not_overwrite_an_existing_host_setup(self):
        vm_records.write_host_setup(self.root)
        before = self.snapshot()
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.calls("systemctl"), [])

    def test_force_replaces_a_host_setup_that_cannot_be_read(self):
        self.ok("--password-file", self.password_file)
        with open(self.path("etc/agentbox/host.json"), "w") as f:
            f.write("{not json")
        self.ok(*NETWORK_ARGS, "--force")
        self.assertEqual(self.host_setup()["home_network"], "192.0.2.0/24")
        self.assertIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))

    def test_force_replaces_it_and_rebinds_the_orca_ports_of_existing_vms(self):
        vm_records.write(self.root)
        accept, reject = rich_rules()
        # the firewall as Network mode left it (regenerate changes only the zone of the VM networks)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}}, firewall_rules=accept + reject)
        vm_records.write_host_setup(self.root)
        self.assertEqual(self.run_agentbox("regenerate")[0], 0)
        self.assertIn("ListenStream=6802\n", self.read("etc/systemd/system/agentbox-gui-priv.socket"))
        self.ok("--password-file", self.password_file, "--force")
        self.assertEqual(self.host_setup(), LOCAL_RECORD)
        self.assertIn("ListenStream=127.0.0.1:6802\n", self.read("etc/systemd/system/agentbox-gui-priv.socket"))
        # Local-only takes back what Network mode had opened, and adds nothing
        self.assertEqual(sorted(self.rich("remove")), sorted(accept + reject))
        self.assertEqual(self.rich("add"), [])

    def test_a_mode_switch_takes_the_ssh_ports_and_their_rules_along(self):
        vm_records.write(self.root, vm_records.record("work", 1, ssh_access=True), vm_records.record("priv", 2))
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        socket_unit = "etc/systemd/system/agentbox-ssh-work.socket"
        accept, reject = rich_rules()
        ssh_rules = sorted(r for r in accept + reject if 'port="2201-2454"' in r)
        self.assertEqual(len(ssh_rules), 3)
        # Local-only: on the loopback address, no rule
        self.ok("--password-file", self.password_file)
        self.assertIn("\nListenStream=127.0.0.1:2201\n", self.read(socket_unit))
        self.assertEqual(self.rich("add"), [])
        # to Network mode: on every address, the rules of the SSH ports added with the others
        self.forget_calls()
        self.ok(*NETWORK_ARGS, "--force")
        self.assertIn("\nListenStream=2201\n", self.read(socket_unit))
        self.assertEqual(sorted(r for r in self.rich("add") if 'port="2201-2454"' in r), ssh_rules)
        # and back: the rules taken back with the others, the port on the loopback address again
        self.forget_calls()
        self.ok("--force")
        self.assertIn("\nListenStream=127.0.0.1:2201\n", self.read(socket_unit))
        self.assertEqual(sorted(self.rich("remove")), sorted(accept + reject))
        self.assertEqual(self.rich("add"), [])
        for side in ("permanent", "runtime"):
            self.assertEqual(self.zone("public", side)["rich_rules"], [])

    def ordered_calls(self):
        """firewall-cmd's calls that change a rich rule or reload, and systemctl's that move a
        port to its address: restarting the Orca and SSH port sockets, enabling them, restarting
        the Control Room; as (cmd, argv) in the order they ran."""
        out = []
        for c in self.calls():
            argv = c.get("argv", [])
            if c["cmd"] == "firewall-cmd" and any(a.startswith(("--add-rich-rule", "--remove-rich-rule"))
                                                  or a == "--reload" for a in argv):
                out.append((c["cmd"], argv))
            elif c["cmd"] == "systemctl" and argv[:1] in (["restart"], ["enable"]) \
                    and any(a.startswith(("agentbox-gui-", "agentbox-ssh-", "agentbox-web.")) for a in argv):
                out.append((c["cmd"], argv))
        return out

    def two_vms(self):
        vm_records.write(self.root, vm_records.record("work", 1, ssh_access=True), vm_records.record("priv", 2))
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})

    def test_a_switch_to_network_mode_adds_the_rules_before_any_port_listens_on_every_address(self):
        """#150: the rules come first, then the sockets move."""
        self.two_vms()
        self.ok("--password-file", self.password_file)
        self.forget_calls()
        self.ok(*NETWORK_ARGS, "--force")
        calls = self.ordered_calls()
        added = [i for i, (cmd, argv) in enumerate(calls) if cmd == "firewall-cmd"]
        moved = [i for i, (cmd, argv) in enumerate(calls) if cmd == "systemctl"]
        self.assertEqual(len(added), 12)        # 11 rules and the reload
        self.assertEqual(calls[added[-1]], ("firewall-cmd", ["--reload"]))
        for socket in ("agentbox-gui-work.socket", "agentbox-ssh-work.socket", "agentbox-gui-priv.socket"):
            self.assertIn(("systemctl", ["restart", socket]), calls)
        self.assertLess(added[-1], moved[0])
        argv = [c["argv"] for c in self.calls("systemctl")]
        self.assertLess(argv.index(["reload-or-restart", "agentbox-ports.service"]),
                        argv.index(["restart", "agentbox-gui-work.socket"]))

    def test_a_switch_to_network_mode_whose_own_table_does_not_load_moves_no_socket(self):
        """A failed load stops setup before any port moves to every address, and the Adapter
        opens nothing; the Host setup stays Local-only."""
        self.two_vms()
        self.ok("--password-file", self.password_file)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}}, systemctl_fails=["reload-or-restart"])
        self.forget_calls()
        code, _, err = self.setup_run(*NETWORK_ARGS, "--force")
        self.assertEqual(code, 1, err)
        self.assertEqual(self.host_setup()["mode"], "local")
        self.assertEqual(self.rich("add"), [])
        moved = [c["argv"] for c in self.calls("systemctl") if c["argv"][0] in ("restart", "enable", "start")
                 and any(a.endswith(".socket") for a in c["argv"])]
        self.assertEqual(moved, [])
        for name in ("agentbox-gui-work.socket", "agentbox-ssh-work.socket", "agentbox-gui-priv.socket"):
            self.assertIn("ListenStream=127.0.0.1:", self.read(f"etc/systemd/system/{name}"))

    def test_a_switch_to_local_only_takes_the_rules_back_only_once_every_port_left_every_address(self):
        """#150: the sockets on 127.0.0.1 again and the Control Room on it, then the rules go."""
        self.two_vms()
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        self.forget_calls()
        self.ok("--force")
        calls = self.ordered_calls()
        removed = [i for i, (cmd, argv) in enumerate(calls) if cmd == "firewall-cmd"]
        self.assertEqual(len(removed), 12)
        self.assertEqual(calls[removed[-1]], ("firewall-cmd", ["--reload"]))
        for unit in ("agentbox-gui-work.socket", "agentbox-ssh-work.socket", "agentbox-gui-priv.socket",
                     "agentbox-web.service"):
            self.assertLess(calls.index(("systemctl", ["restart", unit])), removed[0], unit)
        self.assertEqual(self.zone("public", "runtime")["rich_rules"], [])
        self.assertNotIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        everything = [(c["cmd"], c.get("argv", [])) for c in self.calls()]
        last_own = max(i for i, call in enumerate(everything)
                       if call == ("systemctl", ["reload-or-restart", "agentbox-ports.service"]))
        last_adapter = max(i for i, (cmd, argv) in enumerate(everything)
                           if cmd == "firewall-cmd" and any(a.startswith("--remove-") or a == "--reload"
                                                           for a in argv))
        self.assertLess(last_adapter, last_own)

    def test_a_switch_to_local_only_that_stops_keeps_the_rules_until_a_run_again_moved_the_ports(self):
        """#150: regenerate fails before the sockets left every address: the rules stay, and
        running setup again takes them back once the sockets and the Control Room moved."""
        self.two_vms()
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        accept, reject = rich_rules()
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}}, virt_install_fails=["agentbox-work"])
        code, _, err = self.setup_run("--force")
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at regenerate: ", err)
        self.assertEqual(self.host_setup()["mode"], "local")
        for side in ("permanent", "runtime"):
            self.assertEqual(sorted(self.zone("public", side)["rich_rules"]), sorted(accept + reject))
        self.assertEqual(self.rich("remove"), [])
        self.assertIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        # once the cause is gone, a run again without options moves the ports, then the rules go
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        self.forget_calls()
        self.ok()
        self.assertIn("\nListenStream=127.0.0.1:2201\n", self.read("etc/systemd/system/agentbox-ssh-work.socket"))
        calls = self.ordered_calls()
        removed = [i for i, (cmd, argv) in enumerate(calls) if cmd == "firewall-cmd"]
        self.assertEqual(sorted(self.rich("remove")), sorted(accept + reject))
        for unit in ("agentbox-gui-work.socket", "agentbox-ssh-work.socket", "agentbox-gui-priv.socket",
                     "agentbox-web.service"):
            self.assertLess(calls.index(("systemctl", ["restart", unit])), removed[0], unit)
        for side in ("permanent", "runtime"):
            self.assertEqual(self.zone("public", side)["rich_rules"], [])
        self.assertNotIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        # and nothing is left to take back
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}}, systemctl_active=ENABLED)
        self.forget_calls()
        self.ok()
        self.assertEqual(self.rich("remove"), [])
        self.assertNotIn(["restart", "agentbox-web.service"], [c["argv"] for c in self.calls("systemctl")])

    def test_a_switch_to_local_only_keeps_the_rules_while_a_vm_being_deleted_may_listen_on_every_address(self):
        """A delete that stopped before the VM's units went leaves its Orca and SSH ports on
        every address, and regenerate rebinds only VMs in the registry: the rules stay until the
        delete finished, and running setup again takes them back then."""
        self.two_vms()
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file)
        accept, reject = rich_rules()
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}}, systemctl_fails=["disable"])
        code, _, err = self.run_agentbox("delete", "work", "--confirm", "work")
        self.assertEqual(code, 1, err)
        self.assertTrue(os.path.exists(self.path("var/lib/agentbox/pending/delete-work.json")))
        self.assertIn("\nListenStream=2201\n", self.read("etc/systemd/system/agentbox-ssh-work.socket"))
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        code, _, err = self.setup_run("--force")
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at Firewall rules taken back: ", err)
        self.assertIn("agentbox delete work --confirm work", err)
        self.assertEqual(self.host_setup()["mode"], "local")
        self.assertIn("ListenStream=127.0.0.1:6802\n", self.read("etc/systemd/system/agentbox-gui-priv.socket"))
        self.assertEqual(self.rich("remove"), [])
        for side in ("permanent", "runtime"):
            self.assertEqual(sorted(self.zone("public", side)["rich_rules"]), sorted(accept + reject))
        self.assertIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))
        # once the delete finished, running setup again takes them back
        code, _, err = self.run_agentbox("delete", "work", "--confirm", "work")
        self.assertEqual(code, 0, err)
        self.forget_calls()
        self.ok()
        self.assertEqual(sorted(self.rich("remove")), sorted(accept + reject))
        for side in ("permanent", "runtime"):
            self.assertEqual(self.zone("public", side)["rich_rules"], [])
        self.assertNotIn("192.0.2.0/24", self.read("etc/agentbox/ports.nft"))

    def test_never_touches_settings_the_registry_the_certificate_or_the_github_app(self):
        vm_records.write(self.root)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        self.write("etc/agentbox/settings.json", '{"builds_kept": 5}\n')
        self.write("etc/agentbox/github/app-id", "12345\n")
        os.makedirs(self.path("etc/agentbox/web"), exist_ok=True)
        self.write("etc/agentbox/web/cert.pem", "an existing certificate\n")
        self.write("etc/agentbox/web/key.pem", "an existing key\n", 0o640)
        keep = ["etc/agentbox/settings.json", "etc/agentbox/github/app-id", "etc/agentbox/web/cert.pem",
                "etc/agentbox/web/key.pem"] + [f"etc/agentbox/vms/{n}" for n in self.registry()]
        before = {k: v for k, v in self.snapshot().items() if k in keep}
        result = json.loads(self.ok("--password-file", self.password_file, "--json"))
        self.assertFalse(result["certificate_created"])
        self.assertEqual({k: v for k, v in self.snapshot().items() if k in keep}, before)


class NewPasswordTest(SetupTest):
    """#138: --force replaces the Host setup and keeps the Control Room password; a new one
    is set with --new-password, with --password-file/--password-stdin or the prompt, and a
    password source without it is refused on a Host that has one."""

    def test_a_mode_switch_with_force_keeps_the_password_and_says_so(self):
        self.ok("--password-file", self.password_file)
        password = self.read("etc/agentbox/web/password")
        out = self.ok(*NETWORK_ARGS, "--force")
        self.assertIn("the existing password stays", out)
        self.assertEqual(self.read("etc/agentbox/web/password"), password)
        self.assertEqual(self.host_setup()["mode"], "network")
        # and back again, without any password asked for
        out = self.ok("--force")
        self.assertIn("the existing password stays", out)
        self.assertEqual(self.read("etc/agentbox/web/password"), password)
        self.assertEqual(self.host_setup()["mode"], "local")

    def test_force_without_a_password_there_asks_for_one_as_today(self):
        vm_records.write_host_setup(self.root)
        code, _, err = self.setup_run("--force")
        self.assertEqual(code, 1)
        self.assertIn("no terminal: give the password with --password-file or --password-stdin", err)
        out = self.ok("--force", "--password-file", self.password_file)
        self.assertIn("password set", out)
        self.assertEqual(self.host_setup(), LOCAL_RECORD)
        self.assertRegex(self.read("etc/agentbox/web/password"), r"^scrypt\$32768\$8\$1\$[0-9a-f]+\$[0-9a-f]+\n$")

    def test_new_password_sets_one_with_and_without_force(self):
        self.ok("--password-file", self.password_file)
        old = self.read("etc/agentbox/web/password")
        # without --force the Host setup stays; only the password changes
        out = self.ok("--new-password", "--password-stdin", "--json", stdin=PASSWORD + "\n")
        self.assertIn("password set", out)
        self.assertEqual(json.loads(out)["host_setup"], "kept")
        self.assertNotEqual(self.read("etc/agentbox/web/password"), old)
        # with --force the Host setup is replaced as well
        old = self.read("etc/agentbox/web/password")
        self.ok(*NETWORK_ARGS, "--new-password", "--password-file", self.password_file, "--force")
        self.assertNotEqual(self.read("etc/agentbox/web/password"), old)
        self.assertEqual(self.host_setup()["mode"], "network")

    def test_activity_records_a_new_password_never_its_value(self):
        journald = Journald(self.path("run/systemd/journal.agentbox/socket"))
        self.addCleanup(journald.close)
        self.ok("--password-file", self.password_file)
        self.ok("--new-password", "--password-stdin", stdin=PASSWORD + "\n")
        entries = [e for e in journald.entries() if e.get("AGENTBOX_ACTION") == "setup"]
        self.assertEqual([e["AGENTBOX_OUTCOME"] for e in entries], ["ok", "ok"])
        self.assertEqual(entries[0]["AGENTBOX_DESCRIPTION"], "Set up the Host")
        self.assertIn("new Control Room password", entries[-1]["AGENTBOX_DESCRIPTION"])
        for datagram in journald.raw():
            self.assertNotIn(PASSWORD.encode(), datagram)


def watch(domain):
    return {"domain": domain, "category": "exfil", "source": "Host", "note": "", "added": 1793700000,
            "added_by": "bewr"}


def legit(domain):
    return {"domain": domain, "note": "", "added": 1793700000, "added_by": "bewr"}


def allowed(domain):
    return {"domain": domain, "scope": "all", "expires": None, "note": "", "added": 1793700000, "added_by": "bewr"}


def entries(*items):
    return json.dumps({"entries": list(items)}) + "\n"


class BuildVmStepTest(SetupTest):
    """ADR 0025: build_vm is on by default; setup writes it off on a Host without KVM or with
    less than 16 GiB of memory, says why, and never changes a stored value."""

    def step(self, out):
        return [s for s in json.loads(out)["steps"] if s["step"] == "Build VMs"][0]["changes"]

    def stored(self):
        try:
            return json.loads(self.read("etc/agentbox/settings.json"))
        except FileNotFoundError:
            return None

    def test_a_host_with_kvm_and_16_gib_keeps_the_default(self):
        # a 16 GiB machine: MemTotal is less than 16 GiB
        self.write("proc/meminfo", "MemTotal:       16099652 kB\nMemAvailable:   14000000 kB\n")
        out = self.ok("--password-file", self.password_file, "--json")
        self.assertEqual(self.step(out), [])
        self.assertEqual(json.loads(out)["warnings"], [])
        self.assertIsNone(self.stored())
        code, out, err = self.run_agentbox("settings", "--json")
        self.assertEqual(json.loads(out)["settings"]["build_vm"]["value"], True)
        # no notice that Builds run on the Host
        code, out, err = self.run_agentbox("status", "--json")
        self.assertNotIn("host_warnings", json.loads(out))

    def test_too_little_memory_or_no_kvm_writes_it_off_and_says_why(self):
        for case, said in (("memory", "the Host has 11.4 GiB of memory, build VMs need a Host of 16 GiB"),
                           ("kvm", "the Host has no KVM (/dev/kvm)"),
                           ("unknown", "the Host's memory cannot be read (/proc/meminfo)")):
            with self.subTest(case=case):
                if self.stored() is not None:
                    os.remove(self.path("etc/agentbox/settings.json"))
                self.write("dev/kvm", "")
                self.write("proc/meminfo", "MemTotal:       12000000 kB\n" if case == "memory"
                           else "MemTotal:       32768000 kB\n")
                if case == "kvm":
                    os.remove(self.path("dev/kvm"))
                if case == "unknown":
                    os.remove(self.path("proc/meminfo"))
                # the first run sets the Host up; the others bring it up to date
                first = not os.path.exists(self.path("etc/agentbox/host.json"))
                out = self.ok(*(["--password-file", self.password_file] if first else []), "--json")
                self.assertEqual(self.step(out), [f"build_vm set to false: {said}; Builds run as root on the Host"])
                self.assertEqual(self.stored(), {"build_vm": False})
                # agentbox status and the Control Room's System page say so
                code, out, err = self.run_agentbox("status", "--json")
                self.assertEqual([w["code"] for w in json.loads(out)["host_warnings"]], ["builds_on_host"])

    def ubuntu(self):
        self.write("etc/os-release", 'ID=ubuntu\nVERSION_ID="26.04"\n')

    def test_on_ubuntu_an_unfit_host_writes_nothing_and_warns_with_the_reason(self):
        """ADR 0031: on Ubuntu Builds run only in build VMs, so setup never writes build_vm
        there; an unfit Host is warned about instead."""
        for case, said in (("kvm", "the Host has no KVM (/dev/kvm)"),
                           ("memory", "the Host has 11.4 GiB of memory, build VMs need a Host of 16 GiB"),
                           ("unknown", "the Host's memory cannot be read (/proc/meminfo)")):
            with self.subTest(case=case):
                if self.stored() is not None:
                    os.remove(self.path("etc/agentbox/settings.json"))
                self.ubuntu()
                self.write("dev/kvm", "")
                self.write("proc/meminfo", "MemTotal:       12000000 kB\n" if case == "memory"
                           else "MemTotal:       32768000 kB\n")
                if case == "kvm":
                    os.remove(self.path("dev/kvm"))
                if case == "unknown":
                    os.remove(self.path("proc/meminfo"))
                first = not os.path.exists(self.path("etc/agentbox/host.json"))
                out = self.ok(*(["--password-file", self.password_file] if first else []), "--json")
                self.assertEqual(self.step(out), [])
                self.assertIsNone(self.stored())
                self.assertIn(f"Builds will fail: {said}; on Ubuntu Builds run only in build VMs",
                              json.loads(out)["warnings"])

    def test_on_ubuntu_a_stored_off_warns_that_builds_fail(self):
        self.ubuntu()
        os.makedirs(self.path("etc/agentbox"), exist_ok=True)
        self.write("etc/agentbox/settings.json", json.dumps({"build_vm": False}))
        first = not os.path.exists(self.path("etc/agentbox/host.json"))
        out = self.ok(*(["--password-file", self.password_file] if first else []), "--json")
        self.assertEqual(self.step(out), [])
        self.assertEqual(self.stored(), {"build_vm": False})
        self.assertIn("build_vm is off, as stored: Builds fail until it is on (sudo agentbox set-settings "
                      "build_vm=true): on Ubuntu Builds run only in build VMs", json.loads(out)["warnings"])

    def test_on_ubuntu_a_stored_on_on_an_unfit_host_is_warned_about(self):
        self.ubuntu()
        os.remove(self.path("dev/kvm"))
        os.makedirs(self.path("etc/agentbox"), exist_ok=True)
        self.write("etc/agentbox/settings.json", json.dumps({"build_vm": True}))
        first = not os.path.exists(self.path("etc/agentbox/host.json"))
        out = self.ok(*(["--password-file", self.password_file] if first else []), "--json")
        self.assertEqual(self.stored(), {"build_vm": True})
        self.assertIn("Builds will fail: the Host has no KVM (/dev/kvm); on Ubuntu Builds run only in build VMs",
                      json.loads(out)["warnings"])

    def test_a_stored_value_is_never_changed(self):
        os.remove(self.path("dev/kvm"))         # a Host that could not run them keeps an owner's on, too
        for stored, warned in ((True, []), (False, ["build_vm is off, as stored: Builds run as root on the Host "
                                                    "(sudo agentbox set-settings build_vm=true runs them in build "
                                                    "VMs)"])):
            with self.subTest(stored=stored):
                os.makedirs(self.path("etc/agentbox"), exist_ok=True)
                self.write("etc/agentbox/settings.json", json.dumps({"build_vm": stored}))
                first = not os.path.exists(self.path("etc/agentbox/host.json"))
                out = self.ok(*(["--password-file", self.password_file] if first else []), "--json")
                # it changes nothing, so it reports no change; a stored off warns on every run
                self.assertEqual(self.step(out), [])
                self.assertEqual(json.loads(out)["warnings"], warned)
                self.assertEqual(self.stored(), {"build_vm": stored})


class BuildNetworkFirewallTest(SetupTest):
    """The build network's ufw openings (#316): opened and noted while build_vm is on,
    taken back when it goes off, and nothing without an active ufw."""

    def ufw_rules(self):
        return [shlex.split(rule) for rule in (self.fake_state("ufw.json") or {}).get("rules", [])]

    def build_rules(self):
        return [rule for rule in self.ufw_rules() if "aboxbuild" in rule]

    def noted_build(self):
        try:
            openings = json.loads(self.read("var/lib/agentbox/pending/home-network-rules.json"))["openings"]
        except FileNotFoundError:
            return []
        return [opening for opening in openings if "aboxbuild" in opening["rule"]]

    def expected(self):
        return ([["allow", "in", "on", "aboxbuild", "to", "any", "port", port, "proto", proto,
                  "comment", "Agent Box build network"] for port, proto in (("67", "udp"), ("53", "udp"), ("53", "tcp"))]
                + [["route", "allow", "in", "on", "aboxbuild", "comment", "Agent Box build network"]])

    def test_setup_opens_and_notes_them_with_ufw_active(self):
        self.scenario(ufw_active=True)
        self.ok("--password-file", self.password_file)
        self.assertEqual(self.build_rules(), self.expected())
        self.assertEqual([shlex.split(o["rule"]) for o in self.noted_build()], self.expected())

    def test_regenerate_opens_them_again(self):
        self.scenario(ufw_active=True)
        self.ok("--password-file", self.password_file)
        state = self.fake_state("ufw.json")
        state["rules"] = [rule for rule in state["rules"] if "aboxbuild" not in rule]
        with open(os.path.join(self.dir, "ufw.json"), "w") as f:
            json.dump(state, f)
        self.assertEqual(self.run_agentbox("regenerate")[0], 0)
        self.assertEqual(self.build_rules(), self.expected())

    def test_turning_build_vm_off_takes_them_back_and_keeps_the_vm_bridges(self):
        self.scenario(ufw_active=True)
        self.ok("--password-file", self.password_file)
        self.assertTrue(self.build_rules())
        code, _, err = self.run_agentbox("set-settings", "build_vm=false")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.build_rules(), [])
        self.assertEqual(self.noted_build(), [])
        # the VM bridges' openings are not the build network's and stay
        self.assertEqual(len([rule for rule in self.ufw_rules() if "abox-+" in rule]), 6)

    def test_a_take_back_ufw_refuses_says_so_and_keeps_them_noted(self):
        self.scenario(ufw_active=True)
        self.ok("--password-file", self.password_file)
        self.scenario(ufw_active=True, ufw_delete_error=True)
        code, _, err = self.run_agentbox("set-settings", "build_vm=false")
        self.assertEqual(code, 0, err)
        self.assertIn("agentbox: the build network's ufw openings were not taken back: ", err)
        self.assertIn("the next regenerate tries again", err)
        self.assertNotIn("was not removed", err)
        # still noted, so the next run takes them back
        self.assertEqual([shlex.split(o["rule"]) for o in self.noted_build()], self.expected())
        self.scenario(ufw_active=True)
        self.assertEqual(self.run_agentbox("regenerate")[0], 0)
        self.assertEqual((self.build_rules(), self.noted_build()), ([], []))

    def test_without_an_active_ufw_nothing_is_opened_or_noted(self):
        self.ok("--password-file", self.password_file)
        self.assertEqual(self.build_rules(), [])
        self.assertEqual(self.noted_build(), [])


class HostStepsTest(SetupTest):
    """The Host steps, done by setup on a Host fresh from the RPM (#102)."""

    def seed(self, name):
        """The entries of the Release's record."""
        with open(os.path.join(REPO, "proxy", name)) as f:
            return json.load(f)["entries"]

    def stored(self, name):
        return {e["domain"] for e in json.loads(self.read(f"etc/agentbox/{name}"))["entries"]}

    def test_a_service_on_the_proxy_port_of_all_addresses_stops_setup_before_any_change(self):
        os.makedirs(self.path("proc/net"))
        self.write("proc/net/tcp6", "  sl  local_address remote_address st tx_queue rx_queue tr tm->when retrnsmt"
                                    "   uid  timeout inode\n   0: " + "0" * 32 + ":01BB " + "0" * 32 + ":0000 0A "
                                    "00000000:00000000 00:00000000 00000000     0        0 4242 1\n")
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1)
        self.assertIn("another service listens on 443/tcp on all of the Host's addresses", err)
        self.assertEqual(out, "Self-test of the detection: passed\n")
        self.assertEqual(self.changing_calls(), [])

    def test_a_fresh_host_gets_every_host_step(self):
        out = self.ok("--password-file", self.password_file)
        # the owner controls the VMs, and who controls them may write Activity
        self.assertEqual(self.members("libvirt"), ["alice"])
        self.assertEqual(self.members("agentbox-journal"), ["alice"])
        # the records of the Release, their entries added by it at the first setup, and an empty
        # list of Harmless marks
        for name in SEEDS:
            stored = json.loads(self.read(f"etc/agentbox/{name}"))["entries"]
            self.assertEqual([{**e, "added": 0} for e in stored], self.seed(name), name)
            self.assertEqual({e["added_by"] for e in stored}, {"release"}, name)
            self.assertLessEqual(abs(stored[0]["added"] - time.time()), 600, name)
        self.assertGreater(len(self.stored("legitimate.json")), 50)
        self.assertEqual(meaningful(self.read("etc/agentbox/harmless")), [])
        for name in ("allowlist.json", "watchlist.json", "legitimate.json", "harmless"):
            self.assertEqual(self.mode(f"etc/agentbox/{name}"), 0o644, name)
        # Builds need nothing of the owner's (#113: Orca comes from its GitHub release)
        self.assertFalse(os.path.lexists(self.path("etc/agentbox/build.conf")))
        # VM networks: proxy and token service open, ssh closed, also in the running firewall
        for side in ("permanent", "runtime"):
            self.assertEqual(sorted(self.zone("libvirt", side)["ports"]), ["443/tcp", "53/tcp", "53/udp", "9100/tcp", "9101/tcp"])
            self.assertNotIn("ssh", self.zone("libvirt", side)["services"])
        # units enabled at boot and running now
        self.assertLessEqual(set(ENABLED), set(self.enabled()))
        systemctl = [c["argv"] for c in self.calls("systemctl")]
        for unit in ("libvirt-guests.service", "agentbox-allowlist-expire.timer",
                     "agentbox-container-image-cleanup.timer", "agentbox-alert-watch.service"):
            self.assertIn(["start", unit], systemctl)
        self.assertIn(["restart", "agentbox-vmnet.service"], systemctl)     # by regenerate, with the new rules
        self.assertNotIn(["restart", "libvirt-guests.service"], systemctl)  # that would shut every VM down
        # the first Feeds right away, not only when their timer is due
        self.assertIn(["start", "--no-block", "agentbox-feeds.service"], systemctl)
        self.assertTrue(os.path.isfile(self.path("etc/agentbox/vm-input.nft")))
        guests = self.read("etc/sysconfig/libvirt-guests")
        for line in ("ON_BOOT=ignore", "ON_SHUTDOWN=shutdown", "PARALLEL_SHUTDOWN=254", "SHUTDOWN_TIMEOUT=60"):
            self.assertIn(line, meaningful(guests))
        # the image directory the package would have made, without copy-on-write, and the
        # modes the package gives them
        self.assertEqual(self.mode("var/lib/agentbox/images"), 0o711)
        self.assertEqual(self.mode("var/lib/agentbox/vms"), 0o711)
        self.assertIn(f"{self.path('var/lib/agentbox/images')} created (without copy-on-write)", out)
        self.assertEqual([c["argv"] for c in self.calls("chattr")], [["+C", self.path("var/lib/agentbox/images")]])
        # each step says what it did
        for step in ("Self-test of the detection: passed", "Groups: alice in the group libvirt",
                     f"; watchlist.json: {len(self.seed('watchlist.json'))} entries from",
                     "Host firewall: firewalld running; firewalld: port 53/udp open",
                     "Network and port rules: Own table written and loaded; agentbox-ports.service enabled",
                     "regenerate: Host setup written",
                     "Control Room: agentbox-command.socket enabled; agentbox-command.socket started; "
                     "agentbox-web.service enabled and restarted"):
            self.assertIn(step, out)
        # the command helper's socket before the Control Room, which runs agentbox through it
        systemctl = [c["argv"] for c in self.calls("systemctl")]
        self.assertLess(systemctl.index(["start", "agentbox-command.socket"]),
                        systemctl.index(["enable", "agentbox-web.service"]))

    def test_a_failed_own_table_load_stops_before_a_socket(self):
        self.scenario(systemctl_fails=["reload-or-restart"])
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1)
        self.assertIn("setup stopped at Network and port rules: ", err)
        self.assertFalse(os.path.exists(self.path("etc/systemd/system/agentbox-gui-work.socket")))
        self.assertIn("ports.nft", os.listdir(self.path("etc/agentbox")))

    def test_the_steps_run_in_their_order(self):
        """ARCHITECTURE.md, "Setting a Host up": the self-test before anything changes, the lists
        before regenerate writes the Host setup, the sockets of the Activity journal only after
        regenerate gave the units their group, the Control Room and then the firewall rules a switch
        took back last."""
        out = self.ok("--password-file", self.password_file, "--json")
        self.assertEqual([s["step"] for s in json.loads(out)["steps"]],
                         ["Self-test of the detection", "Directories", "Groups", "Host facts", "Lists",
                          "Host firewall",
                          "Network and port rules", "libvirt-guests", "Expiry of Temporary allowlist entries",
                          "Container image cleanup", "Pause on Alerts", "Build VMs",
                          "Certificate and password", "Firewall for the home network", "regenerate",
                          "Activity journal", "Feeds", "Control Room", "Firewall rules taken back"])

    def test_libvirt_guests_shuts_the_vms_down_and_is_never_restarted(self):
        """The configuration test_lifecycle.py checks; stopping or restarting the service would
        shut every running VM down, also when setup runs again."""
        self.ok("--password-file", self.password_file)
        self.assertEqual(self.read("etc/sysconfig/libvirt-guests"), (
            "# Generated by agentbox setup: the VMs when the Host shuts down\n"
            "URIS=qemu:///system\n"
            "ON_BOOT=ignore\n"
            "ON_SHUTDOWN=shutdown\n"
            "# all VMs at once (the registry holds at most 254)\n"
            "PARALLEL_SHUTDOWN=254\n"
            "# seconds until the hard power-off, like AGENTBOX_SHUTDOWN_SECONDS for Reset and Restart\n"
            "SHUTDOWN_TIMEOUT=60\n"))
        self.assertEqual(meaningful(self.read("etc/sysconfig/libvirt-guests")),
                         ["URIS=qemu:///system", "ON_BOOT=ignore", "ON_SHUTDOWN=shutdown", "PARALLEL_SHUTDOWN=254",
                          "SHUTDOWN_TIMEOUT=60"])
        self.scenario(systemctl_active=ENABLED)
        self.ok("--force")
        verbs = {c["argv"][0] for c in self.calls("systemctl") if "libvirt-guests.service" in c["argv"]}
        self.assertIn("enable", verbs)
        self.assertEqual(verbs & {"stop", "restart", "try-restart", "reload-or-restart", "kill"}, set())

    def fetched(self):
        """The first Feeds as agentbox-feeds leaves them."""
        os.makedirs(self.path("var/lib/agentbox/feeds"), exist_ok=True)
        self.write("var/lib/agentbox/feeds/status.json", "{}\n")

    def test_a_second_run_changes_nothing(self):
        self.ok("--password-file", self.password_file)
        self.scenario(systemctl_active=ENABLED)        # what the first run started runs
        self.fetched()
        before = self.snapshot()
        self.forget_calls()
        out = self.ok()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.changing_calls(), [])
        self.assertIn("Host setup unchanged: Local-only", out)
        for step in ("Directories", "Groups", "Lists", "Network and port rules",
                     "libvirt-guests", "Pause on Alerts", "regenerate", "Activity journal", "Feeds", "Control Room", "Firewall rules taken back"):
            self.assertIn(f"\n{step}: up to date\n", "\n" + out)
        # also in Network mode, with its rules in place
        self.forget_calls()
        self.ok(*NETWORK_ARGS, "--force")
        before = self.snapshot()
        self.forget_calls()
        self.ok("--json")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.changing_calls(), [])

    def test_running_it_again_finishes_what_a_stopped_run_left_and_keeps_the_host_setup(self):
        vm_records.write_host_setup(self.root, LOCAL_RECORD, owner_user="bob")
        before = self.read("etc/agentbox/host.json")
        result = json.loads(self.ok("--json", sudo_user=None))
        self.assertEqual(result["host_setup"], "kept")
        self.assertEqual(self.read("etc/agentbox/host.json"), before)
        self.assertFalse(os.path.exists(self.path("etc/agentbox/web/password")))
        # the owner user comes from the Host setup
        self.assertEqual(self.members("libvirt"), ["bob"])
        self.assertLessEqual(set(ENABLED), set(self.enabled()))
        systemctl = [c["argv"] for c in self.calls("systemctl")]
        self.assertIn(["start", "agentbox-web.service"], systemctl)
        self.assertNotIn(["restart", "agentbox-web.service"], systemctl)

    def test_a_host_setup_without_owner_user_gets_it_once(self):
        """Written by setup before it kept the owner user: the first run without options records
        the sudo user, and from then on another sudo user does not replace it."""
        before_owner = {k: v for k, v in LOCAL_RECORD.items() if k != "owner_user"}
        vm_records.write_host_setup(self.root, before_owner)
        result = json.loads(self.ok("--json"))
        self.assertEqual(result["host_setup"], "owner_user_added")
        self.assertEqual(self.host_setup(), LOCAL_RECORD)
        self.forget_calls()
        self.assertIn("Host setup unchanged", self.ok(sudo_user="bob"))
        self.assertEqual(self.host_setup(), LOCAL_RECORD)
        self.assertEqual(self.members("libvirt"), ["alice"])
        # --owner-user names it instead, but only while none is recorded
        code, _, err = self.setup_run("--owner-user", "bob")
        self.assertEqual(code, 1, err)
        self.assertIn("--force", err)
        vm_records.write_host_setup(self.root, before_owner)
        out = self.ok("--owner-user", "bob")
        self.assertIn("owner_user bob added to the Host setup", out)
        self.assertIn("Host setup completed with the owner bob", out)
        self.assertEqual(self.host_setup(), {**LOCAL_RECORD, "owner_user": "bob"})

    def test_existing_records_and_lists_are_never_overwritten(self):
        """Also on a first setup: a record the Host has stays, only a missing one comes from the
        Release."""
        self.write("etc/agentbox/allowlist.json", entries(allowed("docs.rs")))
        self.write("etc/agentbox/watchlist.json", entries(watch("webhook.site")))
        self.write("etc/agentbox/harmless", "npm.example\n")
        self.write("etc/agentbox/settings.json", '{"builds_kept": 5}\n')
        keep = ["allowlist.json", "watchlist.json", "harmless", "settings.json"]
        before = {name: self.read(f"etc/agentbox/{name}") for name in keep}
        out = self.ok("--password-file", self.password_file)
        self.assertEqual({name: self.read(f"etc/agentbox/{name}") for name in keep}, before)
        self.assertIn("Lists: legitimate.json: ", out)
        self.assertNotIn("allowlist.json: ", out)
        self.assertEqual(self.stored("legitimate.json"), {e["domain"] for e in self.seed("legitimate.json")})
        # and on a Host set up already, with --force too
        self.write("etc/agentbox/legitimate.json", entries(legit("pnpm.io")))
        before = {name: self.read(f"etc/agentbox/{name}") for name in keep + ["legitimate.json"]}
        self.ok()
        self.ok("--force")
        self.assertEqual({name: self.read(f"etc/agentbox/{name}") for name in keep + ["legitimate.json"]}, before)

    def test_a_first_setup_that_stopped_writes_the_records_when_it_runs_again(self):
        """Until the Host setup is written, a run is a first setup: one that stopped before it
        writes, when it runs again, a record that went missing in between."""
        self.scenario(systemctl_fails=["enable"])
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at Network and port rules", err)
        self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
        self.assertTrue(os.path.exists(self.path("etc/agentbox/ports.nft")))
        os.remove(self.path("etc/agentbox/watchlist.json"))
        legitimate = self.read("etc/agentbox/legitimate.json")
        self.scenario()
        out = self.ok("--password-file", self.password_file)
        self.assertIn("Lists: watchlist.json: ", out)
        self.assertEqual(self.stored("watchlist.json"), {e["domain"] for e in self.seed("watchlist.json")})
        self.assertEqual(self.read("etc/agentbox/legitimate.json"), legitimate)

    def test_a_set_up_host_that_lost_a_record_stays_closed_and_warns(self):
        """The Release's lists would be stale on a Host set up already, and a Watchlist from them
        would let the proxy pass connections again: a lost record is not written again, setup goes
        on and warns, on every run."""
        self.ok("--password-file", self.password_file)
        for name in SEEDS:
            os.remove(self.path(f"etc/agentbox/{name}"))
        for _ in range(2):
            code, out, err = self.setup_run()
            self.assertEqual(code, 0, err)
            self.assertIn("Self-test of the detection: passed", out)
            for name in SEEDS:
                self.assertIn(f"WARNING: {self.path(f'etc/agentbox/{name}')} is missing on a Host set up already",
                              err)
                self.assertFalse(os.path.exists(self.path(f"etc/agentbox/{name}")), name)
            self.assertIn("the proxy allows the VMs nothing until it is back", err)
            self.assertIn("the proxy lets nothing through until it is back", err)
            self.assertIn("only the built-in Legitimate domains count until it is back", err)
        # the proxy lets nothing through, as the commands say
        code, out, err = self.run_agentbox("watchlist", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["unreadable"], f"{self.path('etc/agentbox/watchlist.json')} missing")

    def test_a_broken_seed_of_the_release_stops_setup(self):
        self.write("usr/share/agentbox/lists/allowlist.json", '{"entries": [{"domain": "docs.rs"}]}\n')
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at Lists", err)
        self.assertIn(f"{self.path('usr/share/agentbox/lists/allowlist.json')}: broken entry", err)
        self.assertFalse(os.path.exists(self.path("etc/agentbox/allowlist.json")))

    def test_list_source_is_the_record_else_the_release_s_only_on_a_first_setup(self):
        sys.path.insert(0, REPO)
        try:
            from agentbox import hoststeps, hostsetup, paths
        finally:
            sys.path.remove(REPO)
        conf, seeds = os.path.join(self.dir, "ls-conf"), os.path.join(self.dir, "ls-seeds")
        os.makedirs(conf)
        host = os.path.join(conf, "host.json")
        with mock.patch.object(paths, "CONF", conf), mock.patch.object(paths, "SEED_LISTS", seeds), \
                mock.patch.object(hostsetup, "PATH", host):
            # a new Host: the list of the Release
            self.assertEqual(hoststeps.list_source("watchlist.json"), os.path.join(seeds, "watchlist.json"))
            # the Host's record
            with open(os.path.join(conf, "watchlist.json"), "w") as f:
                f.write("{}")
            self.assertEqual(hoststeps.list_source("watchlist.json"), os.path.join(conf, "watchlist.json"))
            # a Host set up already that lost its record: no Host list, and not the Release's
            with open(host, "w") as f:
                f.write("{}")
            self.assertEqual(hoststeps.list_source("watchlist.json"), os.path.join(conf, "watchlist.json"))
            os.remove(os.path.join(conf, "watchlist.json"))
            self.assertIsNone(hoststeps.list_source("watchlist.json"))

    def test_agentbox_journal_gets_exactly_the_members_of_libvirt(self):
        home = os.path.join(self.dir, "home")
        world = accounts(home)
        world["users"]["carol"] = {"uid": 1002, "gid": LIBVIRT_GID, "home": os.path.join(home, "carol")}
        world["groups"]["libvirt"]["members"] = ["bob"]
        world["groups"]["agentbox-journal"]["members"] = ["mallory"]
        self.scenario(accounts=world)
        self.ok("--password-file", self.password_file)
        self.assertEqual(self.members("libvirt"), ["alice", "bob"])
        self.assertEqual(self.members("agentbox-journal"), ["alice", "bob", "carol"])
        # an owner whose primary group is libvirt is in it already
        self.forget_calls()
        self.ok("--owner-user", "carol", "--force")
        self.assertEqual(self.calls("usermod"), [])

    def test_the_owner_user_must_be_known_and_exist(self):
        code, _, err = self.setup_run("--password-file", self.password_file, sudo_user=None)
        self.assertEqual(code, 2, err)
        self.assertIn("--owner-user", err)
        code, _, err = self.setup_run("--password-file", self.password_file, "--owner-user", "nobody2")
        self.assertEqual(code, 1, err)
        self.assertIn("there is no user nobody2", err)
        self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
        self.assertEqual(self.changing_calls(), [])
        # sudo by root is no owner either; --owner-user names one
        self.assertEqual(self.setup_run("--password-file", self.password_file, sudo_user="root")[0], 2)
        self.ok("--password-file", self.password_file, "--owner-user", "bob", sudo_user=None)
        self.assertEqual(self.host_setup()["owner_user"], "bob")

    def test_the_vm_networks_are_closed_before_any_vm_can_start(self):
        vm_records.write(self.root)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        self.ok("--password-file", self.password_file)
        calls = [(c["cmd"], c.get("argv", [])) for c in self.calls()]

        def first(match):
            return next(i for i, call in enumerate(calls) if match(*call))

        zone = first(lambda cmd, argv: cmd == "firewall-cmd" and "--add-port=443/tcp" in argv)
        boot = first(lambda cmd, argv: cmd == "systemctl" and argv == ["enable", "agentbox-vmnet.service"])
        loaded = first(lambda cmd, argv: cmd == "systemctl" and argv == ["restart", "agentbox-vmnet.service"])
        # fake_virsh records its commands by name: a VM network, a domain, a start
        vm = first(lambda cmd, argv: cmd in ("net-define", "net-start", "define", "start", "virt-install")
                   or (cmd == "systemctl" and any(a.startswith("agentbox-gui-") for a in argv)))
        self.assertLess(zone, boot)
        self.assertLess(boot, loaded)
        self.assertLess(loaded, vm)

    def test_on_an_upgraded_host_the_rules_there_are_loaded_before_any_vm_network(self):
        vm_records.write(self.root)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})
        self.write("etc/agentbox/vm-input.nft", "table inet agentbox_vm\n")
        self.ok("--password-file", self.password_file)
        calls = [(c["cmd"], c.get("argv", [])) for c in self.calls()]
        started = calls.index(("systemctl", ["start", "agentbox-vmnet.service"]))
        network = next(i for i, (cmd, _) in enumerate(calls) if cmd == "net-define")
        self.assertLess(started, network)

    def test_a_step_that_fails_stops_setup_and_says_which(self):
        images = self.path("var/lib/agentbox/images")

        def without_libvirt():
            world = accounts(os.path.join(self.dir, "home"))
            del world["groups"]["libvirt"]
            self.scenario(accounts=world)

        def no_sysconfig():
            os.rmdir(self.path("etc/sysconfig"))
            return lambda: os.makedirs(self.path("etc/sysconfig"))

        def image_dir_is_a_file():
            self.write("var/lib/agentbox/images", "")
            return lambda: os.remove(images)

        def broken_watchlist():
            self.write("etc/agentbox/watchlist.json", "{kaputt")
            return lambda: os.remove(self.path("etc/agentbox/watchlist.json"))

        # (step, what breaks it and returns how to undo that, what the message says)
        cases = [("Self-test of the detection", broken_watchlist, "not valid JSON"),
                 ("Directories", image_dir_is_a_file, images),
                 ("Groups", without_libvirt, "the group libvirt is missing"),
                 ("Host firewall", lambda: self.scenario(firewall_query_error=True), "firewall-cmd"),
                 ("Network and port rules", lambda: self.scenario(systemctl_fails=["enable"]), "systemctl enable"),
                 ("libvirt-guests", no_sysconfig, "libvirt-guests")]
        for step, breaks, said in cases:
            with self.subTest(step):
                for state in ("accounts.json", "firewall.json", "systemctl.json"):
                    if os.path.exists(os.path.join(self.dir, state)):
                        os.remove(os.path.join(self.dir, state))
                self.scenario()
                undo = breaks()
                code, out, err = self.setup_run("--password-file", self.password_file)
                self.assertEqual(code, 1, err)
                self.assertIn(f"agentbox: setup stopped at {step}: ", err)
                self.assertIn(said, err)
                self.assertIn("run setup again", err)
                # the Host setup and the password come only after the steps before them
                self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
                self.assertFalse(os.path.exists(self.path("etc/agentbox/web/password")))
                self.assertNotIn(f"\n{step}: ", "\n" + out)
                self.assertNotIn(["enable", "agentbox-web.service"], [c["argv"] for c in self.calls("systemctl")])
                # no file left half-written
                self.assertEqual([p for p in self.snapshot() if os.path.basename(p).startswith(".")], [])
                if undo:
                    undo()
        # with --json the steps done before go to stderr as text, then the failure's JSON line
        for state in ("accounts.json", "firewall.json", "systemctl.json"):
            if os.path.exists(os.path.join(self.dir, state)):
                os.remove(os.path.join(self.dir, state))
        without_libvirt()
        code, out, err = self.setup_run("--password-file", self.password_file, "--json")
        self.assertEqual((code, out), (1, ""))
        *said, failure = err.splitlines()
        self.assertEqual([line.partition(":")[0] for line in said], ["Self-test of the detection", "Directories"])
        self.assertEqual(json.loads(failure)["error"], "action_failed")
        self.assertIn("setup stopped at Groups: ", json.loads(failure)["message"])
        # once the cause is gone, the same command finishes
        self.scenario()
        self.ok("--password-file", self.password_file)

    def test_a_failure_after_the_host_setup_is_finished_by_running_it_again_without_options(self):
        self.scenario(systemctl_fails=["restart"])     # regenerate cannot load the VM network rules
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at regenerate: ", err)
        self.assertIn("run agentbox setup again without options", err)
        self.assertEqual(self.host_setup(), LOCAL_RECORD)
        self.scenario()
        out = self.ok()
        self.assertIn("network rules reloaded", out)
        # the Control Room starts on the Host setup the stopped run wrote
        self.assertIn(["restart", "agentbox-web.service"], [c["argv"] for c in self.calls("systemctl")])

    def test_a_broken_list_of_the_host_fails_the_self_test_before_anything_changes(self):
        self.write("etc/agentbox/watchlist.json", "{kaputt")
        before = self.snapshot()
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 1, err)
        self.assertIn("setup stopped at Self-test of the detection: ", err)
        self.assertIn(f"{self.path('etc/agentbox/watchlist.json')}: not valid JSON", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.changing_calls(), [])

    def test_neither_the_control_room_nor_a_system_user_can_run_setup_through_sudo(self):
        """setup would put the caller into libvirt, which controls every VM, or change how the
        Host is exposed. agentbox-web is refused as the Control Room (test_control_room_commands),
        any other service or system user here."""
        refused = "setup is not for the Control Room"
        for args in (["--password-file", self.password_file],
                     ["--owner-user", "alice", "--password-file", self.password_file]):
            code, _, err = self.setup_run(*args, sudo_user="agentbox-web", sudo_uid=990)
            self.assertEqual(code, 1, err)
            self.assertIn(refused, err)
        # set up already: neither the Host steps nor --force
        vm_records.write_host_setup(self.root, LOCAL_RECORD)
        before = self.snapshot()
        for args in ([], [*NETWORK_ARGS, "--password-file", self.password_file, "--force"]):
            code, _, err = self.setup_run(*args, sudo_user="agentbox-web", sudo_uid=990)
            self.assertEqual(code, 1, err)
            self.assertIn(refused, err)
        # nor any other system user, also without SUDO_UID
        world = accounts(os.path.join(self.dir, "home"))
        world["users"]["backup"] = {"uid": 34, "gid": 34, "home": "/var/backups"}
        self.scenario(accounts=world)
        for uid in (34, None):
            code, _, err = self.setup_run(sudo_user="backup", sudo_uid=uid)
            self.assertEqual(code, 1, err)
            self.assertIn("not for backup", err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([c for c in self.calls() if c["cmd"] != "getent"], [])
        # root through sudo and a person still may
        self.ok(sudo_user="root", sudo_uid=0)
        self.ok(sudo_uid=1000)

    def test_the_owner_user_must_be_a_persons_account(self):
        home = os.path.join(self.dir, "home")
        world = accounts(home)
        world["users"]["backup"] = {"uid": 34, "gid": 34, "home": "/var/backups"}
        world["users"]["kiosk"] = {"uid": 1005, "gid": 1005, "home": os.path.join(home, "kiosk"),
                                   "shell": "/bin/false"}
        self.scenario(accounts=world)
        for user in ("agentbox-web", "backup", "kiosk", "root"):
            with self.subTest(user):
                code, _, err = self.setup_run("--password-file", self.password_file, "--owner-user", user)
                self.assertEqual(code, 1, err)
                self.assertIn(f"{user} cannot be the owner", err)
                self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
                self.assertEqual(self.changing_calls(), [])
        # the Host's UID_MIN counts, for the owner and for who runs sudo
        self.write("etc/login.defs", "# comment\nUID_MIN                  1001   # people\nUID_MAX 60000\n")
        code, _, err = self.setup_run("--password-file", self.password_file, "--owner-user", "alice",
                                      sudo_user="bob")
        self.assertEqual(code, 1, err)
        self.assertIn("alice cannot be the owner: not a person's account (uid 1000", err)
        self.assertIn("uid 1001 or above", err)
        self.assertIn("not for alice", self.setup_run("--password-file", self.password_file)[2])
        self.ok("--password-file", self.password_file, sudo_user="bob")
        self.assertEqual(self.host_setup()["owner_user"], "bob")

    def test_a_password_there_stays_and_a_new_one_needs_new_password(self):
        os.makedirs(self.path("etc/agentbox/web"))
        self.write("etc/agentbox/web/password", "scrypt$32768$8$1$00$00\n", 0o640)
        # no password asked for (stdin is no terminal), also not with --force
        self.assertIn("the existing password stays", self.ok())
        self.assertIn("the existing password stays", self.ok("--force"))
        self.assertEqual(self.read("etc/agentbox/web/password"), "scrypt$32768$8$1$00$00\n")
        # a password source without --new-password is refused, with and without --force
        for args in (["--password-file", self.password_file],
                     ["--password-file", self.password_file, "--force"],
                     ["--password-stdin", "--force"]):
            with self.subTest(" ".join(args)):
                code, _, err = self.setup_run(*args)
                self.assertEqual(code, 1, err)
                self.assertIn("--new-password", err)
                self.assertEqual(self.read("etc/agentbox/web/password"), "scrypt$32768$8$1$00$00\n")
                code, _, err = self.setup_run(*args, "--json")
                self.assertEqual(code, 1, err)
                said = json.loads(err)
                self.assertEqual((said["error"], said["params"]), ("invalid_argument", {"option": "--new-password"}))
        # with --new-password the source sets a new one, with and without --force
        self.ok("--new-password", "--password-file", self.password_file)
        self.assertNotEqual(self.read("etc/agentbox/web/password"), "scrypt$32768$8$1$00$00\n")
        old = self.read("etc/agentbox/web/password")
        self.ok("--new-password", "--password-stdin", "--force", stdin="another password, new one\n")
        self.assertNotEqual(self.read("etc/agentbox/web/password"), old)

    def test_a_set_up_host_refuses_a_password_source_without_new_password(self):
        self.ok("--password-file", self.password_file)
        password = self.read("etc/agentbox/web/password")
        record = self.host_setup()
        code, _, err = self.setup_run("--force", "--password-file", self.password_file)
        self.assertEqual(code, 1, err)
        self.assertIn("--new-password", err)
        self.assertEqual(self.read("etc/agentbox/web/password"), password)
        self.assertEqual(self.host_setup(), record)

    def test_the_refusal_names_force_too_when_the_options_need_it(self):
        self.ok("--password-file", self.password_file)
        password = self.read("etc/agentbox/web/password")
        code, _, err = self.setup_run(*NETWORK_ARGS, "--password-file", self.password_file)
        self.assertEqual(code, 1, err)
        self.assertIn("--force --new-password", err)
        # the command it names works in one step
        self.ok(*NETWORK_ARGS, "--password-file", self.password_file, "--force", "--new-password")
        self.assertNotEqual(self.read("etc/agentbox/web/password"), password)
        self.assertEqual(self.host_setup()["mode"], "network")
        # a password source alone needs no --force
        code, _, err = self.setup_run("--password-file", self.password_file)
        self.assertNotIn("--force", err)

    def test_a_host_set_up_without_a_password_says_so_and_new_password_sets_one(self):
        vm_records.write_host_setup(self.root, LOCAL_RECORD)
        self.assertIn("no password is set (set one with --new-password)", self.ok())
        self.assertFalse(os.path.exists(self.path("etc/agentbox/web/password")))
        self.assertIn("password set", self.ok("--new-password", "--password-file", self.password_file))

    def test_running_sockets_of_the_activity_journal_admit_only_its_group(self):
        """Sockets with a wrong mode get it in place (the group and the directory's owner need
        root, see tests/test_rpm.py)."""
        folder = self.path("run/systemd/journal.agentbox")
        os.makedirs(folder)
        for name in ("stdout", "dev-log"):          # not socket: agentbox itself would write there
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.bind(os.path.join(folder, name))
            os.chmod(os.path.join(folder, name), 0o666)
        out = self.ok("--password-file", self.password_file)
        self.assertIn(f"Activity journal: {folder}/stdout: agentbox-journal, mode 660", out)
        for name in ("stdout", "dev-log"):
            self.assertEqual(os.stat(os.path.join(folder, name)).st_mode & 0o777, 0o660)
        self.assertIn("\nActivity journal: up to date\n", self.ok())

    def test_copy_on_write_stays_where_the_file_system_has_none(self):
        self.scenario(chattr_fails=True)
        out = self.ok("--password-file", self.password_file)
        self.assertIn(f"Directories: {self.path('var/lib/agentbox/images')} created;", out)
        self.assertNotIn("copy-on-write", out)


KVM_GID, QEMU_FILES_GID = 108, 109


class DistributionTest(SetupTest):
    """What setup says and warns about on this distribution (hoststeps.host_facts): the Ubuntu
    release, the group that reads QEMU's files, and AppArmor on Ubuntu."""

    def ubuntu(self, version="26.04", apparmor="Y\n", secmodels=("apparmor",), members=("libvirt-qemu",),
               primary=None):
        """An Ubuntu Host: its os-release, the AppArmor module, libvirt's security models and
        accounts, with libvirt-qemu in agentbox-qemu (members) and `primary`'s user having it
        as primary group."""
        self.write("etc/os-release", f'ID=ubuntu\nVERSION_ID="{version}"\n')
        os.makedirs(self.path("sys/module/apparmor/parameters"), exist_ok=True)
        if apparmor is None:
            apparmor_file = self.path("sys/module/apparmor/parameters/enabled")
            if os.path.exists(apparmor_file):
                os.remove(apparmor_file)
        else:
            self.write("sys/module/apparmor/parameters/enabled", apparmor)
        world = accounts(os.path.join(self.dir, "home"))
        world["users"]["libvirt-qemu"] = {"uid": 64055, "gid": KVM_GID, "home": "/var/lib/libvirt",
                                          "shell": "/usr/sbin/nologin"}
        world["groups"]["kvm"] = {"gid": KVM_GID, "members": []}
        world["groups"]["agentbox-qemu"] = {"gid": QEMU_FILES_GID, "members": list(members)}
        if primary:
            world["users"][primary]["gid"] = QEMU_FILES_GID
        if os.path.exists(os.path.join(self.dir, "accounts.json")):
            os.remove(os.path.join(self.dir, "accounts.json"))
        self.scenario(accounts=world, secmodels=list(secmodels))

    def codes(self):
        code, out, err = self.run_agentbox("status", "--json")
        self.assertEqual(code, 0, err)
        return [w["code"] for w in json.loads(out).get("host_warnings", [])]

    def setup_warns(self):
        """One more setup run (the password only on the first) that must succeed; (out, err)."""
        if os.path.exists(self.path("etc/agentbox/host.json")):
            code, out, err = self.setup_run()
        else:
            code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        return out, err

    def test_a_good_ubuntu_host_warns_not(self):
        self.ubuntu()
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertNotIn("not supported", err)
        self.assertNotIn("AppArmor", err)
        self.assertEqual(len(self.calls_with("capabilities")), 1)
        self.assertEqual(self.codes(), [])

    def test_only_ubuntu_2604_is_supported(self):
        self.ubuntu(version="24.04")
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertIn("WARNING: Ubuntu 24.04 is not supported: only Ubuntu 26.04 LTS is", err)

    def test_ubuntu_writes_no_libvirt_guests_configuration(self):
        self.ubuntu()
        out, err = self.setup_warns()
        self.assertIn("libvirt-guests keeps its defaults", out)
        self.assertFalse(os.path.exists(self.path("etc/sysconfig/libvirt-guests")))
        self.assertFalse(os.path.exists(self.path("etc/default/libvirt-guests")))
        self.assertEqual([c["argv"] for c in self.calls("systemctl") if "libvirt-guests.service" in c["argv"]], [])

    def test_a_group_with_another_member_warns(self):
        self.ubuntu(members=("libvirt-qemu", "bob"))
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertIn("The group agentbox-qemu that reads QEMU's files is shared (members besides libvirt-qemu: "
                      "bob): only QEMU's user libvirt-qemu may be in it", err)
        self.assertEqual(self.codes(), ["qemu_files_group_shared"])

    def test_a_group_as_another_users_primary_group_warns(self):
        self.ubuntu(primary="bob")
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertIn("The group agentbox-qemu that reads QEMU's files is shared (primary group of bob): only "
                      "QEMU's user libvirt-qemu may be in it", err)
        self.assertEqual(self.codes(), ["qemu_files_group_shared"])

    def test_without_the_apparmor_module_enabled_setup_warns(self):
        for apparmor in ("N\n", None):
            with self.subTest(apparmor=apparmor):
                self.ubuntu(apparmor=apparmor)
                _, err = self.setup_warns()
                self.assertIn("AppArmor is not enabled", err)
                self.assertEqual(self.codes(), ["apparmor_not_confining"])

    def test_without_libvirts_apparmor_security_model_setup_warns(self):
        self.ubuntu(secmodels=("selinux", "dac"))
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertIn("libvirt does not confine QEMU with AppArmor", err)
        self.assertEqual(self.codes(), ["apparmor_not_confining"])

    def fedora_selinux(self, module=True):
        """A Fedora Host for build VMs (KVM, 32 GiB, so build_vm stays on) with SELinux enabled,
        and selinuxfs's context file: a plain file takes any context, as the kernel takes one
        the loaded policy knows; without the module a file that refuses one with EINVAL, as
        selinuxfs does, which /proc/self/oom_score_adj does for anything but a number."""
        for folder in ("proc", "dev", "sys/fs/selinux"):
            os.makedirs(self.path(folder), exist_ok=True)
        self.write("proc/meminfo", "MemTotal:       33554432 kB\nMemAvailable:   16777216 kB\n")
        self.write("dev/kvm", "")
        self.write("sys/fs/selinux/enforce", "1\n")
        context = self.path("sys/fs/selinux/context")
        if os.path.lexists(context):
            os.remove(context)
        if module:
            self.write("sys/fs/selinux/context", "")
        else:
            os.symlink("/proc/self/oom_score_adj", context)

    def test_on_fedora_with_selinux_a_missing_policy_module_warns(self):
        """Without the module no build VM's QEMU may connect to its virtiofsd: every Build fails."""
        self.fedora_selinux(module=False)
        _, err = self.setup_warns()
        self.assertIn("The SELinux policy module agentbox is not in the loaded policy, so no build VM's QEMU may "
                      "connect to its virtiofsd and every Build fails: sudo dnf reinstall agentbox installs it "
                      "(sudo semodule -l lists the modules)", err)
        self.assertEqual(self.codes(), ["selinux_module_missing"])

    def test_with_the_policy_module_or_without_selinux_nothing_is_said(self):
        self.fedora_selinux(module=True)
        _, err = self.setup_warns()
        self.assertNotIn("SELinux", err)
        self.assertEqual(self.codes(), [])
        # SELinux disabled: nothing confines QEMU by labels, nothing is needed
        os.remove(self.path("sys/fs/selinux/enforce"))
        self.fedora_selinux(module=False)
        os.remove(self.path("sys/fs/selinux/enforce"))
        _, err = self.setup_warns()
        self.assertNotIn("SELinux", err)
        self.assertEqual(self.codes(), [])

    def test_with_build_vm_off_the_policy_module_is_not_needed(self):
        self.fedora_selinux(module=False)
        self.write("etc/agentbox/settings.json", json.dumps({"build_vm": False}))
        _, err = self.setup_warns()
        self.assertNotIn("SELinux", err)
        self.assertEqual(self.codes(), ["builds_on_host"])

    def test_libvirt_not_answering_says_nothing_about_its_security_models(self):
        self.ubuntu()
        self.scenario(capabilities_fail=True)
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertNotIn("libvirt does not confine", err)
        self.assertEqual(self.codes(), [])

    def test_on_fedora_neither_check_runs(self):
        code, out, err = self.setup_run("--password-file", self.password_file)
        self.assertEqual(code, 0, err)
        self.assertNotIn("AppArmor", err)
        self.assertEqual(self.calls_with("capabilities"), [])

    def calls_with(self, command):
        """The fake virsh calls of this command (fake_virsh records them)."""
        return [c for c in self.calls() if c["cmd"] == command]


if __name__ == "__main__":
    unittest.main()
