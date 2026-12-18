"""The drop-in that loads Agent Box's own nft tables again after nftables.service changed the
ruleset (#316, ADR 0030). The .deb ships it (#317).

It reads the drop-in, runs its command with stand-ins for nft and systemctl (and with a real
nft in an unprivileged namespace where it can), and runs systemd-analyze, where it exists, on a
copy. Nothing touches the machine's own ruleset or systemd.

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox import generate  # noqa: E402

PATH = os.path.join(REPO, "rpm", "nftables.service.d", "agentbox.conf")
HOOKS = ("ExecStartPost", "ExecReload", "ExecStopPost")

# Ubuntu 26.04's nftables.service (Debian's unit): it loads /etc/nftables.conf, whose stock
# form begins with `flush ruleset`, at start and on reload, and flushes the ruleset on stop.
NFTABLES_SERVICE = """\
[Unit]
Description=nftables
Documentation=man:nft(8) http://wiki.nftables.org
Wants=network-pre.target
Before=network-pre.target shutdown.target
Conflicts=shutdown.target
DefaultDependencies=no

[Service]
Type=oneshot
RemainAfterExit=yes
StandardInput=null
ProtectSystem=full
ProtectHome=true
ExecStart=/usr/sbin/nft -f /etc/nftables.conf
ExecReload=/usr/sbin/nft -f /etc/nftables.conf
ExecStop=/usr/sbin/nft flush ruleset

[Install]
WantedBy=sysinit.target
"""

NETWORK = {"mode": "network", "bind": "192.0.2.8", "web_port": 8800, "home_network": "192.0.2.0/24"}


def lines():
    """{hook: [command]} of the drop-in's [Service] section."""
    with open(PATH) as f:
        text = f.read()
    found = {}
    for line in text.splitlines():
        key, _, value = line.strip().partition("=")
        if key in HOOKS:
            found.setdefault(key, []).append(value)
    return found


def argv(command):
    """A command line as systemd hands it over: its quoting, then `$$` for a literal `$`."""
    return [word.replace("$$", "$") for word in shlex.split(command)]


def namespaces():
    return (shutil.which("nft") and shutil.which("unshare")
            and subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode == 0)


class NftablesDropInTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="agentbox-dropin-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.conf = os.path.join(self.dir, "etc", "agentbox")
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.conf)
        os.makedirs(self.bin)

    def program(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def run_hook(self, hook="ExecReload", *, vmnet="active", failing=None, real_nft=False, before=""):
        """The drop-in's command for `hook`, its paths under this test's directory, with a
        systemctl that says `vmnet` for agentbox-vmnet.service and an nft that records its
        calls (failing on the file `failing`), or the real one in a namespace of its own after
        the shell commands `before`."""
        (command,) = lines()[hook]
        words = [w.replace("/etc/agentbox/", self.conf + "/") for w in argv(command)]
        self.assertEqual(words[:2], ["/bin/sh", "-c"])
        self.program("systemctl", f'[ "$*" = "is-active agentbox-vmnet.service" ] || exit 9\necho {vmnet}\n'
                                  f'[ {vmnet} = active ]\n')
        calls = os.path.join(self.dir, "nft-calls")
        if not real_nft:
            self.program("nft", f'echo "$*" >> {calls}\n'
                                + (f'[ "$2" != {shlex.quote(os.path.join(self.conf, failing))} ]\n' if failing else ""))
        env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"]}
        script = words[2]
        if real_nft:
            r = subprocess.run(["unshare", "-rn", "sh", "-c", f"{before}\nsh -c {shlex.quote(script)}\necho exit=$?\n"
                                "nft list tables"], capture_output=True, text=True, env=env, timeout=60)
            return r
        r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=60)
        try:
            with open(calls) as f:
                r.calls = f.read().splitlines()
        except FileNotFoundError:
            r.calls = []
        return r

    def write(self, name, text="table inet x\n"):
        with open(os.path.join(self.conf, name), "w") as f:
            f.write(text)

    def test_each_hook_loads_the_own_tables_itself_and_queues_no_job(self):
        found = lines()
        self.assertEqual(sorted(found), sorted(HOOKS))
        commands = {hook: found[hook] for hook in HOOKS}
        # one command per hook, the same everywhere: the nftables service's start, reload and
        # stop end only once it ran, and fail when it fails
        self.assertEqual([len(c) for c in commands.values()], [1, 1, 1])
        self.assertEqual(len({c[0] for c in commands.values()}), 1)
        script = argv(commands["ExecReload"][0])[2]
        self.assertIn("nft -f /etc/agentbox/ports.nft", script)
        self.assertIn("nft -f /etc/agentbox/vm-input.nft", script)
        # systemctl only asks: a job from inside nftables.service's own job could wait for it
        self.assertNotIn("--no-block", script)
        for verb in ("reload", "restart", "start", "stop"):
            self.assertNotRegex(script, rf"systemctl[^;|]* {verb}\b")
        with open(PATH) as f:
            self.assertIn("[Service]", f.read())

    def test_it_loads_both_files_while_the_vm_networks_unit_runs(self):
        self.write("ports.nft")
        self.write("vm-input.nft")
        for state in ("active", "activating", "reloading"):
            with self.subTest(vmnet=state):
                os.makedirs(self.dir, exist_ok=True)
                r = self.run_hook(vmnet=state)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.calls, [f"-f {self.conf}/ports.nft", f"-f {self.conf}/vm-input.nft"])
                os.remove(os.path.join(self.dir, "nft-calls"))

    def test_the_vm_networks_table_follows_its_unit(self):
        """agentbox-vmnet.service deletes its table on stop: a unit that is not running gets
        none, and one that starts loads its own."""
        self.write("ports.nft")
        self.write("vm-input.nft")
        for state in ("inactive", "failed", "deactivating"):
            with self.subTest(vmnet=state):
                r = self.run_hook(vmnet=state)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.calls, [f"-f {self.conf}/ports.nft"])
                os.remove(os.path.join(self.dir, "nft-calls"))

    def test_a_state_it_cannot_tell_fails_the_hook_and_says_so(self):
        """systemctl that cannot answer, or a state the hook does not know: it does not skip
        vm-input.nft silently; ports.nft still loads."""
        self.write("ports.nft")
        self.write("vm-input.nft")
        for state in ("''", "maintenance"):
            with self.subTest(vmnet=state):
                r = self.run_hook(vmnet=state)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.calls, [f"-f {self.conf}/ports.nft"])
                self.assertIn("agentbox-vmnet.service", r.stderr)
                os.remove(os.path.join(self.dir, "nft-calls"))

    def test_without_the_files_it_loads_nothing_and_succeeds(self):
        """A Host not set up yet has no ports.nft: the nftables service still starts."""
        for hook in HOOKS:
            with self.subTest(hook=hook):
                r = self.run_hook(hook, vmnet="inactive")
                self.assertEqual((r.returncode, r.calls), (0, []), r.stderr)

    def test_a_load_that_fails_fails_the_hook_and_the_other_table_still_loads(self):
        self.write("ports.nft")
        self.write("vm-input.nft")
        for failing, other in (("ports.nft", "vm-input.nft"), ("vm-input.nft", "ports.nft")):
            with self.subTest(failing=failing):
                r = self.run_hook(failing=failing)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(f"-f {self.conf}/{other}", r.calls)
                os.remove(os.path.join(self.dir, "nft-calls"))

    @unittest.skipUnless(namespaces(), "needs nft and user namespaces")
    def test_after_the_stock_configuration_flushes_the_ruleset_both_tables_are_back(self):
        """With a real nft in a namespace of its own: the owner's /etc/nftables.conf, beginning
        with `flush ruleset`, loads (what ExecStart and ExecReload run), then the drop-in's
        command does; the owner's table and both of Agent Box's are there. Not in the claims:
        it skips itself where unprivileged namespaces are not allowed."""
        self.write("ports.nft", generate.port_rules(NETWORK))
        self.write("vm-input.nft", generate.nft_rules([], home_network=NETWORK["home_network"]))
        stock = os.path.join(self.dir, "nftables.conf")
        with open(stock, "w") as f:
            f.write("#!/usr/sbin/nft -f\nflush ruleset\ntable inet filter {\n  chain input {\n"
                    "    type filter hook input priority filter;\n  }\n}\n")
        load = (f"nft -f {self.conf}/ports.nft && nft -f {self.conf}/vm-input.nft && nft -f {stock} && "
                "[ \"$(nft list tables)\" = 'table inet filter' ]")
        for hook, stock_command in (("ExecStartPost", f"nft -f {stock}"), ("ExecReload", f"nft -f {stock}"),
                                    ("ExecStopPost", "nft flush ruleset")):
            with self.subTest(hook=hook):
                r = self.run_hook(hook, real_nft=True, before=f"{load} && {stock_command}")
                self.assertIn("exit=0", r.stdout, r.stderr)
                tables = sorted(line for line in r.stdout.splitlines() if line.startswith("table "))
                wanted = ["table inet agentbox_ports", "table inet agentbox_vm"]
                if hook != "ExecStopPost":
                    wanted.append("table inet filter")
                self.assertEqual(tables, wanted, r.stderr)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is not installed")
    def test_it_passes_systemd_analyze_verify_above_the_nftables_service(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "nftables.service.d"))
            shutil.copyfile(PATH, os.path.join(folder, "nftables.service.d", "agentbox.conf"))
            with open(os.path.join(folder, "nftables.service"), "w") as f:
                f.write(NFTABLES_SERVICE)
            # the drop-in is found beside the unit; the machine's own units keep the targets
            search = [folder] + [d for d in ("/usr/lib/systemd/system", "/lib/systemd/system")
                                 if os.path.isdir(d)]
            r = subprocess.run(["systemd-analyze", "verify", "nftables.service"], capture_output=True,
                               text=True, timeout=120,
                               env={**os.environ, "LC_ALL": "C", "SYSTEMD_UNIT_PATH": os.pathsep.join(search)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual([line for line in r.stderr.splitlines()
                              if "nftables.service" in line or "agentbox" in line], [], r.stderr)


if __name__ == "__main__":
    unittest.main()
