"""The drop-in that loads Agent Box's own nft tables again after nftables.service changed the
ruleset (#316, ADR 0030). The .deb ships it (#317).

It only reads files, and runs systemd-analyze, where it exists, on a copy.

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Ubuntu 26.04's nftables.service, in essence: it flushes the ruleset at start (the stock
# /etc/nftables.conf begins with `flush ruleset`), on reload and on stop.
NFTABLES_SERVICE = """\
[Unit]
Description=Netfilter Tables
Documentation=man:nft(8)
Wants=network-pre.target
Before=network-pre.target shutdown.target
Conflicts=shutdown.target
DefaultDependencies=no

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/nftables.conf
ExecReload=/usr/sbin/nft -f /etc/nftables.conf
ExecStop=/usr/sbin/nft flush ruleset

[Install]
WantedBy=sysinit.target
"""


class NftablesDropInTest(unittest.TestCase):
    PATH = os.path.join(REPO, "rpm", "nftables.service.d", "agentbox.conf")

    def text(self):
        with open(self.PATH) as f:
            return f.read()

    def test_it_reloads_the_own_tables_after_the_nftables_service_changed_the_ruleset(self):
        lines = [line.strip() for line in self.text().splitlines()
                 if line.strip().startswith(("ExecStartPost=", "ExecReload=", "ExecStopPost="))]
        self.assertEqual(lines, [
            "ExecStartPost=systemctl --no-block reload agentbox-ports.service",
            "ExecReload=systemctl --no-block reload agentbox-ports.service",
            "ExecStopPost=systemctl --no-block reload agentbox-ports.service",
            "ExecStartPost=systemctl --no-block try-restart agentbox-vmnet.service",
            "ExecReload=systemctl --no-block try-restart agentbox-vmnet.service",
            "ExecStopPost=systemctl --no-block try-restart agentbox-vmnet.service",
        ])
        self.assertIn("[Service]", self.text())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is not installed")
    def test_it_passes_systemd_analyze_verify_above_the_nftables_service(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "nftables.service.d"))
            shutil.copyfile(self.PATH, os.path.join(folder, "nftables.service.d", "agentbox.conf"))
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
