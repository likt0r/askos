"""The real CLI in tests: a Host under a test directory, with the fake programs on PATH.

Shared by the CLI's tests (test_registry.RegistryTest and the harnesses built on it) and the
Control Room backend's (test_control_room.RealCliTest, which starts web/agentbox-web with this
CLI as its agentbox), so both lay out the state the CLI finds the same way:

  <dir>/root/           AGENTBOX_ROOT: the Host's /etc/agentbox, /var/lib/agentbox, ...
  <dir>/bin/            the fake programs (virsh, qemu-img, systemctl, virt-install,
                        firewall-cmd, journalctl), first on PATH
  <dir>/scenario.json   what the fakes answer (fake_virsh.py)
  <dir>/journal.json    the Host's journal as journalctl reads it (fake_journalctl.py)
  <dir>/anthropic.json  what Anthropic answers to a Claude token's check (anthropic(): fake_anthropic_curl.py)
  <dir>/github.json     the GitHub App(s) GitHub knows and its answers (github(): fake_github_curl.py)
  <dir>/calls.jsonl     what they were called with, {"cmd": ..., "argv": [...]} per call

Host is a mixin for a TestCase that sets self.dir and self.root (<dir>/root) and calls
lay_out() before the CLI runs; NewVms, before it, leaves the VMs a test creates (NEW_VMS)
unknown to libvirt.

Run from the repo root: python3 -m unittest discover -s tests
"""
import base64
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import vm_records  # noqa: E402
from agentbox import paths, sshkeys  # noqa: E402
from journal_writers import proxy, writer  # noqa: E402

AGENTBOX = os.path.join(REPO, "bin", "agentbox")
TESTS = os.path.join(REPO, "tests")
# the Control Room's sudoers rule (sudo_allows)
SUDOERS = os.path.join(REPO, "rpm", "agentbox-web.sudoers")
# the directories a Host has before its first VM, and the programs agentbox runs most
DIRECTORIES = ("var/lib/agentbox/vms", "etc/agentbox/github", "etc/agentbox/secrets", "etc/systemd/system")
# (journalctl: the CLI reads the proxies' logs and Activity with it, never the Host's journal in tests)
PROGRAMS = (("virsh", "fake_virsh.py"), ("qemu-img", "fake_qemu_img.py"), ("systemctl", "fake_systemctl.py"),
            ("virt-install", "fake_virt_install.py"), ("firewall-cmd", "fake_firewall_cmd.py"),
            ("journalctl", "fake_journalctl.py"))
# the classifier the proxy and agentbox ask for a destination's Signals (add_classifier)
SUSPICIOUS = os.path.join(REPO, "proxy", "agentbox-suspicious")
# where the Builds' disks lie, and their records (add_build)
IMAGES = "var/lib/agentbox/images"
BUILDS = "var/lib/agentbox/builds"
# The Base image's Build the VMs of add_vms() run on
BASE_BUILD = f"{IMAGES}/base-20261101.qcow2"
# the wrapper in the Image through which agentbox runs journalctl in a VM (journalctl_in_vm)
JOURNAL_WRAPPER = "/usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-journal"
# VMs tests create: libvirt does not know them beforehand (NewVms)
NEW_VMS = ("lab", "lab2", "lab3", "lab4", "lab5", "research-project")
# the archive of lab's Data disk, as delete names it
ARCHIVED = re.compile(r"lab-data-\d{8}T\d{6}Z(-\d+)?\.qcow2")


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


def rx(pattern, scope="all", expires=None, note=""):
    """An Allowlist entry with a pattern in place of the domain (a Regex entry, ADR 0013)."""
    return {"regex": pattern, "scope": scope, "expires": expires, "note": note, "added": 1793700000,
            "added_by": "bewr"}


def watch(domain, category="exfil", source="", note="", added=1793700000, added_by="bewr"):
    """A Watchlist entry as watchlist.json stores it."""
    return {"domain": domain, "category": category, "source": source, "note": note, "added": added,
            "added_by": added_by}


def watch_rx(pattern, category="exfil", source="", note=""):
    """A Watchlist entry with a pattern in place of the domain."""
    return {"regex": pattern, "category": category, "source": source, "note": note, "added": 1793700000,
            "added_by": "bewr"}


def legit(domain, note="", added=1793700000, added_by="bewr"):
    """A Legitimate domain as legitimate.json stores it."""
    return {"domain": domain, "note": note, "added": added, "added_by": added_by}


def legit_rx(pattern, note=""):
    """A Legitimate domain with a pattern in place of the domain."""
    return {"regex": pattern, "note": note, "added": 1793700000, "added_by": "bewr"}


def record(*entries):
    """The text of a list record (watchlist.json, legitimate.json) with these entries."""
    return json.dumps({"entries": list(entries)})


def proxy_line(vm, message, age):
    """A line of VM vm's proxy log in the journal, age seconds old, written by the proxy's user."""
    return {"__REALTIME_TIMESTAMP": str(int((time.time() - age) * 10**6)), "__CURSOR": f"c{vm}{age}",
            "SYSLOG_IDENTIFIER": f"agentbox-proxy-{vm}", "MESSAGE": f"[{vm}] {message}", **proxy(vm)}


def journal_entry(ident, message, age, **fields):
    """A record of the Host's journal (journalctl -o json), `age` seconds old, by the
    writer agentbox knows for the identifier unless `fields` say otherwise."""
    return {"__REALTIME_TIMESTAMP": str(int((time.time() - age) * 10**6)), "__CURSOR": f"c-{ident}-{age}",
            "_BOOT_ID": "b1", "PRIORITY": "5", "SYSLOG_IDENTIFIER": ident, "MESSAGE": message,
            **writer(ident, fields.get("AGENTBOX_KIND")), **fields}


def read_back(entry, age=0, cursor="c1"):
    """An entry a stand-in journald received (fake_journald.py: what the CLI or the Control Room
    recorded) as journalctl reads it back from the Host's journal, `age` seconds old: with its
    time, cursor and boot, and the fields journald adds for its writer."""
    return {**entry, "__REALTIME_TIMESTAMP": str(int((time.time() - age) * 10**6)), "__CURSOR": cursor,
            "_BOOT_ID": "b1", **writer(entry["SYSLOG_IDENTIFIER"], entry.get("AGENTBOX_KIND"))}


def vm_log_entry(message, **fields):
    """A record of a VM's own journal as journalctl in the VM prints it (-o json), which the guest
    agent hands over (fake_virsh.py: the "entries" of a guest-exec's response)."""
    e = {
        "MESSAGE": message,
        "__REALTIME_TIMESTAMP": "1761732000123456",
        "__CURSOR": "s=1a;i=7;b=b1",
        "_BOOT_ID": "b1",
        "PRIORITY": "6",
        "SYSLOG_IDENTIFIER": "orca",
        "_SYSTEMD_UNIT": "agentbox-orca.service",
        "_HOSTNAME": "priv",
        "_PID": "42",
    }
    e.update(fields)
    return e


def build_line(n, message, at, unit="agentbox-build@base.service"):
    """A line a Build's unit wrote to the Host's journal (its log), at `at` (epoch seconds), with
    the cursor c<n>."""
    return {"__REALTIME_TIMESTAMP": str(int(at * 10**6)), "__CURSOR": f"c{n}", "_SYSTEMD_UNIT": unit,
            "SYSLOG_IDENTIFIER": "agentbox-build", "PRIORITY": "6", "MESSAGE": message, "_BOOT_ID": "b1"}


def fw_cfg_line(name, value):
    """A VM variable's or secret's line in the file QEMU passes in as fw_cfg (NAME=base64)."""
    return f"{name}={base64.b64encode(value.encode()).decode()}"


# --- GitHub Apps (agentbox/github.py) ---

def openssl(*args, data=None):
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True).stdout


def app_key():
    """A GitHub App's private key as GitHub hands it out: RSA, PKCS#1 PEM."""
    return openssl("pkey", "-traditional", data=openssl("genpkey", "-algorithm", "RSA",
                                                        "-pkeyopt", "rsa_keygen_bits:2048"))


def public(pem):
    """The public key (PEM) of a private key."""
    return openssl("pkey", "-pubout", data=pem)


def key_lines(pem):
    """The base64 lines of a key: none of them may show up anywhere."""
    return [line.strip() for line in pem.decode("utf-8", "replace").splitlines()
            if len(line.strip()) >= 16 and not line.startswith("-----")]


def installation(id, login, kind="Organization", selection="all", suspended=False):
    """An installation of a GitHub App as GitHub's /app/installations lists it."""
    return {"id": id, "account": {"login": login, "type": kind}, "repository_selection": selection,
            "suspended_at": "2026-10-01T00:00:00Z" if suspended else None,
            "html_url": f"https://github.com/organizations/{login}/settings/installations/{id}"}


def store_github_apps(github_dir, *apps, conf=None):
    """These Apps in github_dir (etc/agentbox/github), (App ID, key) each, and only these;
    app.conf as given or naming them."""
    for name in os.listdir(github_dir):
        os.chmod(os.path.join(github_dir, name), 0o600)
        os.remove(os.path.join(github_dir, name))
    conf = conf or "".join(f"APP_ID={app_id}\n" for app_id, _ in apps).encode()
    for name, data, mode in (("app.conf", conf, 0o640),
                             *((f"app-{app_id}.pem", key, 0o400) for app_id, key in apps)):
        f = os.path.join(github_dir, name)
        with open(f, "wb") as fh:
            fh.write(data)
        os.chmod(f, mode)


def github_knows(directory, app_id, public_key, **scenario):
    """github.json of fake_github_curl.py in directory: GitHub knows the App app_id by its public
    key (a path); scenario as that file describes it."""
    with open(os.path.join(directory, "github.json"), "w") as f:
        json.dump({"app_id": app_id, "public_key": public_key, **scenario}, f)


# --- SSH keys (agentbox/sshkeys.py) ---

# a key and its fingerprint as `ssh-keygen -lf` gives it
LAPTOP = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f laptop"
LAPTOP_FP = "SHA256:ZkAslGjFiUHdGf/WUL8rQvkib4PTvQatUV0OUQSncCA"


def ssh_string(data):
    return struct.pack(">I", len(data)) + data


# the base point of each curve (FIPS 186-4, D.1.2), for ECDSA keys that are points on it
GENERATOR = {
    "nistp256": (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
                 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5),
    "nistp384": (0xaa87ca22be8b05378eb1c71ef320ad746e1d3b628ba79b9859f741e082542a385502f25dbf55296c3a545e3872760ab7,
                 0x3617de4a96262c6f5d9e98bf9292dc29f8f41dbd289a147ce9da3113b5f0b8c00a60b1ce1d7e819d7a431d7c90ea0e5f),
    "nistp521": (0xc6858e06b70404e9cd9e3ecb662395b4429c648139053fb521f828af606b4d3dbaa14b5e77efe75928fe1dc127a2ffa8de3348b3c1856a429bf97e7e31c2e5bd66,
                 0x11839296a789a3bc0045c8a5fb42c7d1bd998f54449579b446817afbd17273e662c97ee72995ef42640c550b9013fad0761353c7086a272c24088be94769fd16650),
}


def ec_point(curve, k):
    """k times the curve's base point, uncompressed (0x04, x, y): a public key OpenSSH takes."""
    p = sshkeys.CURVES[curve][0]

    def plus(a, b):
        if a is None or b is None:
            return a or b
        if a[0] == b[0] and (a[1] + b[1]) % p == 0:
            return None
        slope = ((3 * a[0] * a[0] - 3) * pow(2 * a[1], -1, p) if a == b
                 else (b[1] - a[1]) * pow(b[0] - a[0], -1, p)) % p
        x = (slope * slope - a[0] - b[0]) % p
        return x, (slope * (a[0] - x) - a[1]) % p

    point, step = None, GENERATOR[curve]
    while k:
        if k & 1:
            point = plus(point, step)
        step, k = plus(step, step), k >> 1
    size = (p.bit_length() + 7) // 8
    return b"\x04" + point[0].to_bytes(size, "big") + point[1].to_bytes(size, "big")


def line_of(kind, *parts):
    blob = ssh_string(kind.encode()) + b"".join(ssh_string(p) for p in parts)
    return f"{kind} {base64.b64encode(blob).decode()}"


def key(kind="ssh-ed25519", seed=1, bits=3072, comment="", application=b"ssh:"):
    """A public key line of this type (made up, of the right form; an ECDSA key a point on its
    curve)."""
    body = hashlib.sha512(str(seed).encode()).digest() * 8
    if kind == "ssh-rsa":
        n = int.from_bytes(body[:bits // 8], "big") | (1 << (bits - 1)) | 1
        parts = [b"\x01\x00\x01", n.to_bytes(bits // 8 + 1, "big")]
    elif kind in ("ssh-ed25519", "sk-ssh-ed25519@openssh.com"):
        parts = [body[:32]] + ([application] if kind.startswith("sk-") else [])
    elif kind == "ssh-dss":
        parts = [body[:128], body[:20], body[:128], body[:128]]
    else:
        curve = kind.split("@")[0].rsplit("-", 1)[1]
        parts = [curve.encode(), ec_point(curve, int.from_bytes(body[:32], "big"))] + (
            [application] if kind.startswith("sk-") else [])
    return line_of(kind, *parts) + (f" {comment}" if comment else "")


def fingerprint(line):
    """The SHA256 fingerprint of a key line, as ssh-keygen -lf gives it."""
    blob = base64.b64decode(line.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


PHONE = key(seed=7, comment="phone")


def in_libvirt(root, yes=True):
    """etc/group under root with this user in the group libvirt (its gid among this login's
    groups), or not: root and the members of libvirt may run ssh-config and sign-in-link."""
    gid = os.getegid() if yes else max(os.getgroups() + [os.getegid()]) + 4711
    os.makedirs(os.path.join(root, "etc"), exist_ok=True)
    with open(os.path.join(root, "etc", "group"), "w") as f:
        f.write(f"wheel:x:10:\nlibvirt:x:{gid}:\n")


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


def sudoers_rule():
    """(the command list, the regular expression) of the one rule of rpm/agentbox-web.sudoers."""
    with open(SUDOERS, encoding="utf-8") as f:
        rules = [line for line in f.read().splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert len(rules) == 1, rules
    m = re.fullmatch(rf"agentbox-web ALL=\(root\) NOPASSWD: {re.escape(paths.CLI)} (\^\(([a-z|-]+)\)\( \.\*\)\?\$)",
                     rules[0])
    assert m, rules[0]
    return m.group(2).split("|"), m.group(1)


def sudo_allows(*args):
    """Whether the rule's regular expression takes these arguments as sudo matches them: joined
    with spaces, as a POSIX extended expression, in which . also matches a newline and $ only
    the very end (Python's $ would also match before a last newline: fullmatch instead)."""
    return re.fullmatch(sudoers_rule()[1][1:-1], " ".join(args), re.DOTALL) is not None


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
        os.makedirs(self.path(IMAGES), exist_ok=True)
        self.write(BASE_BUILD, "")
        os.symlink(os.path.basename(BASE_BUILD), self.path(f"{IMAGES}/base.qcow2"))
        vm_records.write(self.root)

    def add_build(self, image, build, current=True, **fields):
        """A Build of the Image as build-run leaves it: its record with these fields (by default a
        Build that succeeded) and, when it succeeded, its disk, made the Image's current one
        (current)."""
        for sub in (IMAGES, BUILDS):
            os.makedirs(self.path(sub), exist_ok=True)
        rec = {"image": image, "build": build, "status": "ok", "step": "done", "started": 1793595600,
               "finished": 1793596800, "base_build": None, "unit": f"agentbox-build@{image}.service",
               "actor": "timer", "agents": None, "problems": [], "error": None, "safeguards": None,
               "container": False, **fields}
        self.write(f"{BUILDS}/{image}-{build}.json", json.dumps(rec))
        if rec["status"] != "ok":
            return
        self.write(f"{IMAGES}/{image}-{build}.qcow2", "")
        if current:
            link = self.path(f"{IMAGES}/{image}.qcow2")
            if os.path.lexists(link):
                os.remove(link)
            os.symlink(f"{image}-{build}.qcow2", link)

    def add_build_unit(self):
        """The template of the Build units, which agentbox regenerate writes: `agentbox build` only
        looks whether it is there before it starts one, and systemctl is the fake, so it stays
        empty here."""
        os.makedirs(self.path("etc/systemd/system"), exist_ok=True)
        self.write("etc/systemd/system/agentbox-build@.service", "")

    def add_classifier(self, watchlist=()):
        """The real classifier (proxy/agentbox-suspicious) at the Host, as the package installs it,
        and a Watchlist of these entries (Watchlist records, {"domain", "category", ...})."""
        os.makedirs(self.path("usr/libexec"), exist_ok=True)
        os.symlink(SUSPICIOUS, self.path("usr/libexec/agentbox-suspicious"))
        self.write("etc/agentbox/watchlist.json", json.dumps({"entries": list(watchlist)}))

    def anthropic(self, answer, exit=0):
        """curl as Anthropic (fake_anthropic_curl.py): its answer to the check of a Claude token."""
        fake(os.path.join(self.dir, "bin", "curl"), "fake_anthropic_curl.py")
        with open(os.path.join(self.dir, "anthropic.json"), "w") as f:
            json.dump({"answer": answer, "exit": exit}, f)

    def github(self, app_id, public_key, **scenario):
        """curl as GitHub (fake_github_curl.py), which knows the App app_id by its public key (a path)."""
        fake(os.path.join(self.dir, "bin", "curl"), "fake_github_curl.py")
        github_knows(self.dir, app_id, public_key, **scenario)

    def journal(self, entries):
        """The Host's journal as the fake journalctl reads it: entries as `journalctl -o json` prints them."""
        with open(os.path.join(self.dir, "journal.json"), "w") as f:
            json.dump(entries, f)

    def cli_env(self):
        """The environment the CLI runs with: the fakes first on PATH, the Host under AGENTBOX_ROOT."""
        return {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
                "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC"}

    def run_agentbox(self, *args, stdin=None):
        """(exit status, stdout, stderr) of the CLI as root runs it at the Host, with this text on stdin."""
        r = subprocess.run([AGENTBOX, *args], input=stdin, capture_output=True, text=True, env=self.cli_env(),
                           timeout=60)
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

    def journalctl_in_vm(self):
        """The arguments of the last journalctl run in a VM (through the wrapper in the Image)."""
        call = self.calls("guest-exec")[-1]
        self.assertEqual(call["path"], JOURNAL_WRAPPER)
        return call["arg"]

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

    def files(self):
        """snapshot() but the locks, which a refused change may leave."""
        return {k: v for k, v in self.snapshot().items() if "/locks/" not in k}


class NewVms:
    """A mixin before Host: its scenario leaves the VMs of NEW_VMS undefined in libvirt, so a test
    can create them; the scenario's own "vms" go on top."""

    def scenario(self, **s):
        vms = {name: {"defined": False} for name in NEW_VMS}
        vms.update(s.pop("vms", {}))
        super().scenario(vms=vms, **s)
