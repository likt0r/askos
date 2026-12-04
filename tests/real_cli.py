"""The real CLI in tests: a Host under a test directory, with the fake programs on PATH.

Shared by the CLI's tests (test_registry.RegistryTest and the harnesses built on it) and the
Control Room backend's (test_control_room.RealCliTest, which starts web/agentbox-web with this
CLI as its agentbox), so both lay out the state the CLI finds the same way:

  <dir>/root/           AGENTBOX_ROOT: the Host's /etc/agentbox, /var/lib/agentbox, ...
  <dir>/bin/            the fake programs (virsh, qemu-img, systemctl, virt-install,
                        firewall-cmd, journalctl), first on PATH
  <dir>/scenario.json   what the fakes answer (fake_virsh.py)
  <dir>/journal.json    the Host's journal as journalctl reads it (fake_journalctl.py)
  <dir>/calls.jsonl     what they were called with, {"cmd": ..., "argv": [...]} per call

Host is a mixin for a TestCase that sets self.dir and self.root (<dir>/root) and calls
lay_out() before the CLI runs.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import stat
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vm_records  # noqa: E402
from journal_writers import proxy  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTBOX = os.path.join(REPO, "bin", "agentbox")
TESTS = os.path.join(REPO, "tests")
# the directories a Host has before its first VM, and the programs agentbox runs most
DIRECTORIES = ("var/lib/agentbox/vms", "etc/agentbox/github", "etc/agentbox/secrets", "etc/systemd/system")
# (journalctl: the CLI reads the proxies' logs and Activity with it, never the Host's journal in tests)
PROGRAMS = (("virsh", "fake_virsh.py"), ("qemu-img", "fake_qemu_img.py"), ("systemctl", "fake_systemctl.py"),
            ("virt-install", "fake_virt_install.py"), ("firewall-cmd", "fake_firewall_cmd.py"),
            ("journalctl", "fake_journalctl.py"))
# the classifier the proxy and agentbox ask for a destination's Signals (add_classifier)
SUSPICIOUS = os.path.join(REPO, "proxy", "agentbox-suspicious")
# The Base image's Build the VMs of add_vms() run on
BASE_BUILD = "var/lib/agentbox/images/base-20261101.qcow2"


def fake(path, program):
    """An executable at path that runs the fake program tests/<program> with its arguments."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f'#!/bin/sh\nexec python3 "{os.path.join(TESTS, program)}" "$@"\n')
    os.chmod(path, 0o755)


def script(path, text):
    """An executable at path with this text."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o755)


def entry(domain, scope, expires=None, note="", added=1793700000, added_by="bewr"):
    """An Allowlist entry (also the shape of a Forbid) as allowlist.json stores it."""
    return {"domain": domain, "scope": scope, "expires": expires, "note": note, "added": added,
            "added_by": added_by}


def proxy_line(vm, message, age):
    """A line of VM vm's proxy log in the journal, age seconds old, written by the proxy's user."""
    return {"__REALTIME_TIMESTAMP": str(int((time.time() - age) * 10**6)), "__CURSOR": f"c{vm}{age}",
            "SYSLOG_IDENTIFIER": f"agentbox-proxy-{vm}", "MESSAGE": f"[{vm}] {message}", **proxy(vm)}


def store_allowlist(conf, *entries):
    """allowlist.json in the directory conf with these entries."""
    path = os.path.join(conf, "allowlist.json")
    os.makedirs(conf, exist_ok=True)
    with open(path + ".new", "w") as f:
        json.dump({"entries": list(entries)}, f)
    os.replace(path + ".new", path)


def stored_allowlist(conf):
    """The entries of allowlist.json in conf; none without it."""
    try:
        with open(os.path.join(conf, "allowlist.json")) as f:
            return json.load(f)["entries"]
    except FileNotFoundError:
        return []


def one(entries, domain, scope):
    """The one entry for domain and scope."""
    [e] = [e for e in entries if e["domain"] == domain and e["scope"] == scope]
    return e


class Host:
    def lay_out(self):
        """The Host before its first VM: its directories, the fake programs, an empty scenario."""
        for sub in DIRECTORIES:
            os.makedirs(self.path(sub), exist_ok=True)
        for name, program in PROGRAMS:
            fake(os.path.join(self.dir, "bin", name), program)
        self.scenario()

    def add_vms(self):
        """work (network 1) and priv (network 2) in the registry, on a Build of the Base image."""
        os.makedirs(self.path("var/lib/agentbox/images"), exist_ok=True)
        self.write(BASE_BUILD, "")
        os.symlink(os.path.basename(BASE_BUILD), self.path("var/lib/agentbox/images/base.qcow2"))
        vm_records.write(self.root)

    def add_classifier(self, watchlist=()):
        """The real classifier (proxy/agentbox-suspicious) at the Host, as the package installs it,
        and a Watchlist of these entries (Watchlist records, {"domain", "category", ...})."""
        os.makedirs(self.path("usr/libexec"), exist_ok=True)
        os.symlink(SUSPICIOUS, self.path("usr/libexec/agentbox-suspicious"))
        self.write("etc/agentbox/watchlist.json", json.dumps({"entries": list(watchlist)}))

    def journal(self, entries):
        """The Host's journal as the fake journalctl reads it: entries as `journalctl -o json` prints them."""
        with open(os.path.join(self.dir, "journal.json"), "w") as f:
            json.dump(entries, f)

    def cli_env(self):
        """The environment the CLI runs with: the fakes first on PATH, the Host under AGENTBOX_ROOT."""
        return {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
                "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC"}

    def run_agentbox(self, *args):
        """(exit status, stdout, stderr) of the CLI as root runs it at the Host."""
        r = subprocess.run([AGENTBOX, *args], capture_output=True, text=True, env=self.cli_env(), timeout=60)
        return r.returncode, r.stdout, r.stderr

    def path(self, rel):
        return os.path.join(self.root, rel)

    def scenario(self, **s):
        with open(os.path.join(self.dir, "scenario.json"), "w") as f:
            json.dump(s, f)

    def write(self, rel, content, mode=0o644):
        with open(self.path(rel), "w") as f:
            f.write(content)
        os.chmod(self.path(rel), mode)

    def read(self, rel):
        with open(self.path(rel)) as f:
            return f.read()

    def mode(self, rel):
        return stat.S_IMODE(os.stat(self.path(rel)).st_mode)

    def calls(self, cmd=None):
        """The fake programs' calls, {"cmd", "argv", ...}, of one program or all."""
        try:
            with open(os.path.join(self.dir, "calls.jsonl")) as f:
                calls = [json.loads(line) for line in f]
        except FileNotFoundError:
            return []
        return [c for c in calls if cmd is None or c["cmd"] == cmd]

    def forget_calls(self):
        if os.path.exists(os.path.join(self.dir, "calls.jsonl")):
            os.remove(os.path.join(self.dir, "calls.jsonl"))

    def snapshot(self):
        """Every file under the root with its content and mode."""
        files = {}
        for top, _, names in os.walk(self.root):
            for n in names:
                p = os.path.join(top, n)
                if stat.S_ISSOCK(os.lstat(p).st_mode):     # a stand-in for journald's (fake_journald.py)
                    continue
                with open(p, "rb") as f:
                    files[os.path.relpath(p, self.root)] = (f.read(), stat.S_IMODE(os.stat(p).st_mode))
        return files
