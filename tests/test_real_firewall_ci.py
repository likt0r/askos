"""Static checks for the real-firewall CI job and its root-only packet harness.

These tests only read and parse files. They never import or execute the integration harness.
"""
import ast
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(REPO, *parts)) as file:
        return file.read()


class RealFirewallWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = read(".github", "workflows", "ci.yml")
        cls.job = cls.workflow.split("  real-firewall:\n", 1)[1]
        cls.harness = read("tests", "real_firewall_ci.py")

    def test_the_independent_job_has_a_real_firewall_matrix_and_read_only_access(self):
        self.assertIn("    runs-on: ubuntu-latest\n", self.job)
        self.assertIn("    permissions:\n      contents: read\n", self.job)
        self.assertIn("      fail-fast: false\n", self.job)
        self.assertIn("        firewall: [firewalld, ufw]\n", self.job)
        self.assertIn("iproute2 nftables firewalld ufw", self.job)
        self.assertEqual(self.workflow.count("tests/real_firewall_ci.py"), 1)

    def test_root_network_changes_need_the_explicit_github_ci_opt_in(self):
        self.assertIn("AGENTBOX_REAL_FIREWALL_CI: allow-root-network-mutations", self.job)
        self.assertIn("--preserve-env=CI,GITHUB_ACTIONS,AGENTBOX_REAL_FIREWALL_CI", self.job)
        self.assertIn('OPT_IN = "allow-root-network-mutations"', self.harness)
        guard = self.harness.split("def guard():\n", 1)[1].split("\ndef main():", 1)[0]
        self.assertIn('os.environ.get("CI") != "true"', guard)
        self.assertIn('os.environ.get("GITHUB_ACTIONS") != "true"', guard)
        self.assertIn('os.environ.get("AGENTBOX_REAL_FIREWALL_CI") != OPT_IN', guard)
        self.assertIn("os.geteuid() != 0", guard)

    def test_the_harness_parses_and_uses_production_rules_and_real_packet_probes(self):
        ast.parse(self.harness, filename="tests/real_firewall_ci.py")
        self.assertIn("from agentbox import generate, host_firewall", self.harness)
        self.assertIn("generate.port_rules(setup, noted=())", self.harness)
        self.assertIn("host_firewall.home_network(setup)", self.harness)
        self.assertIn("host_firewall.ssh_ports(setup)", self.harness)
        self.assertIn('"Control Room": 18880, "Orca": 6801, "SSH": 2201', self.harness)
        self.assertIn('"ip", "netns", "exec", namespace', self.harness)
        self.assertIn('self.namespaces["home"]', self.harness)
        self.assertIn('self.namespaces["outside"]', self.harness)
        self.assertIn('self.probe(None, "::1", socket.AF_INET6', self.harness)

    def test_the_second_phase_explicitly_removes_the_own_table(self):
        first = self.harness.index('self.verify("Own table and Host firewall")')
        delete = self.harness.index('["nft", "delete", "table", "inet", "agentbox_ports"]', first)
        second = self.harness.index('self.verify("Host firewall alone (Own table removed)")')
        self.assertLess(first, delete)
        self.assertLess(delete, second)
        self.assertIn("has no ExecStop: systemctl stop leaves", self.harness)

    def test_signals_and_failures_reach_namespace_and_table_cleanup(self):
        self.assertIn("for signum in (signal.SIGINT, signal.SIGTERM):", self.harness)
        self.assertRegex(self.harness, r"finally:\n\s+harness\.cleanup\(\)")
        cleanup = self.harness.split("    def cleanup(self):\n", 1)[1].split("\ndef guard():", 1)[0]
        self.assertIn('["nft", "delete", "table", "inet", "agentbox_ports"]', cleanup)
        self.assertIn('["ip", "netns", "delete", namespace]', cleanup)
        self.assertNotRegex(self.workflow.split("  real-firewall:\n", 1)[1], re.compile(r"(?m)^\s+run:.*\$\{\{"))


if __name__ == "__main__":
    unittest.main()
