"""The AppArmor rule of Agent Box's own for the build VMs' virtiofsd socket (#314, ADR 0031).

On Ubuntu libvirt confines each VM's QEMU with AppArmor, and every profile includes the
abstraction libvirt-qemu. The rule file in this repository is installed as
/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox by the Ubuntu package (#317): it lets
a build VM's QEMU connect to the virtiofsd socket that serves its output directory, and
nothing else under /run/agentbox.

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from real_cli import REPO  # noqa: E402

sys.path.insert(0, REPO)
from agentbox import build_vm_run, paths  # noqa: E402

RULE_FILE = os.path.join(REPO, "apparmor", "libvirt-qemu.d", "agentbox")
INSTALLED_AT = "/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox"


def rule_lines(path):
    """The rules of an AppArmor file: no comments, no blank lines."""
    with open(path, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")]


class RuleFileTest(unittest.TestCase):
    def test_it_allows_only_the_build_vms_virtiofsd_socket(self):
        """The one rule names the socket as build_vm_run names it, RUN/<id>/virtiofs.sock:
        a moved run directory or socket, or a broader rule, fails here."""
        vm = build_vm_run.names("base", "20260101-1530", system_disk_gib=30)
        run = build_vm_run.RUN.removeprefix(paths.ROOT)
        inside = os.path.relpath(vm["fs_socket"], build_vm_run.RUN)
        # <id>/<socket>: the rule's * stands for the id directory, nothing deeper
        self.assertEqual(len(inside.split(os.sep)), 2)
        self.assertEqual(rule_lines(RULE_FILE), [f"{run}/*/{inside.split(os.sep)[1]} rw,"])

    def test_it_says_what_it_allows_and_where_it_is_installed(self):
        with open(RULE_FILE, encoding="utf-8") as f:
            comments = [line for line in f if line.lstrip().startswith("#")]
        self.assertTrue(comments)
        self.assertIn(INSTALLED_AT, "".join(comments))
