"""Static checks for the real-firewall CI job and its root-only packet harness.

These tests only read and parse files. They never import or execute the integration harness,
which needs root and changes the Host's firewall (tests/real_firewall_ci.py).
"""
import ast
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(REPO, *parts)) as file:
        return file.read()


def function(source, name):
    """The source of a function or method of the harness, by name."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"{name} is missing")


class RealFirewallWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = read(".github", "workflows", "ci.yml")
        cls.job = cls.workflow.split("  real-firewall:\n", 1)[1]
        cls.harness = read("tests", "real_firewall_ci.py")

    def test_a_job_of_its_own_runs_each_leg_as_root_with_read_only_access(self):
        self.assertIn("    runs-on: ubuntu-latest\n", self.job)
        self.assertIn("    permissions:\n      contents: read\n", self.job)
        self.assertIn("      fail-fast: false\n", self.job)
        self.assertIn("        firewall: [none, firewalld, ufw]\n", self.job)
        self.assertIn('LEGS = ("none", "firewalld", "ufw")', self.harness)
        self.assertIn("nftables firewalld ufw", self.job)
        self.assertRegex(self.job, r'run: sudo --preserve-env=\S+ "\$\(command -v python3\)" tests/real_firewall_ci\.py')
        self.assertEqual(self.workflow.count("tests/real_firewall_ci.py"), 1)
        # no expression is expanded into a shell line
        self.assertNotRegex(self.job, re.compile(r"(?m)^\s+run:.*\$\{\{"))

    def test_root_network_changes_need_the_explicit_github_ci_opt_in(self):
        self.assertIn("AGENTBOX_REAL_FIREWALL_CI: allow-root-network-mutations", self.job)
        self.assertIn("--preserve-env=CI,GITHUB_ACTIONS,AGENTBOX_REAL_FIREWALL_CI", self.job)
        self.assertIn('OPT_IN = "allow-root-network-mutations"', self.harness)
        guard = function(self.harness, "guard")
        self.assertIn('os.environ.get("CI") != "true"', guard)
        self.assertIn('os.environ.get("GITHUB_ACTIONS") != "true"', guard)
        self.assertIn('os.environ.get("AGENTBOX_REAL_FIREWALL_CI") != OPT_IN', guard)
        self.assertIn("os.geteuid() != 0", guard)
        # the guard runs before anything else in main, and agentbox is imported only after it
        main = function(self.harness, "main")
        self.assertTrue(main.split("\n")[1].strip().startswith("leg = guard()"), main)
        self.assertNotRegex(self.harness, r"(?m)^from agentbox|^import agentbox")

    def test_the_layers_come_from_the_production_code_and_the_shipped_unit(self):
        load = function(self.harness, "load_both_layers")
        for call in ("host_firewall.detect()", "generate.load_port_rules(setup, noted=())",
                     "generate.port_rules_problem(", "host_firewall.vm_ports(found=found)",
                     "host_firewall.home_network(setup, found=found)",
                     "host_firewall.ssh_ports(setup, found=found)",
                     "host_firewall.build_ports(self.bridge, found=found)",
                     "host_firewall.missing(setup, found=found, bridge=self.bridge)"):
            self.assertIn(call, load)
        self.assertIn('found["state"] == self.leg', load)
        self.assertIn('os.path.join(REPO, "rpm", "units", UNIT)', function(self.harness, "install_unit"))
        self.assertIn("self.host_firewall.take_back(self.planned)", function(self.harness, "take_back"))

    def test_packets_from_home_outside_and_a_vm_bridge_over_both_families(self):
        verify = function(self.harness, "verify")
        for side in ("home", "outside"):
            self.assertIn(f'self.namespaces["{side}"], self.ipv4["{side}"][1], socket.AF_INET,', verify)
            self.assertIn(f'self.namespaces["{side}"], self.ipv6["{side}"][1], socket.AF_INET6,', verify)
        self.assertIn('self.namespaces["vm"]', verify)
        self.assertIn('"vm": f"abox-{self.tag}"', self.harness)
        self.assertIn('"ping", flag', function(self.harness, "paths_work"))

    def test_the_second_phase_stops_the_unit_then_removes_the_own_table(self):
        exercise = function(self.harness, "exercise")
        steps = ['self.verify("Own table and Host firewall", own_table=True)',
                 'run(["systemctl", "stop", UNIT])',
                 'run(["nft", "delete", "table", "inet", "agentbox_ports"])',
                 'self.verify("Host firewall alone (Own table removed)", own_table=False)',
                 "self.take_back()"]
        places = [exercise.index(step) for step in steps]
        self.assertEqual(places, sorted(places))

    def test_every_call_of_the_harness_own_functions_passes_arguments_they_take(self):
        # the harness runs only in GitHub CI as root: a wrong keyword would crash every leg there
        tree = ast.parse(self.harness)
        taken = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                args = node.args
                taken[node.name] = (None if args.kwarg else
                                    {a.arg for a in args.args + args.kwonlyargs + args.posonlyargs})
        calls = [node for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in taken]
        self.assertTrue(any(call.func.id == "run" for call in calls))
        for call in calls:
            accepted = taken[call.func.id]
            if accepted is None:
                continue
            for keyword in call.keywords:
                self.assertIn(keyword.arg, accepted,
                              f"line {call.lineno}: {call.func.id}() takes no {keyword.arg}=")

    def test_signals_and_failures_reach_namespace_and_table_cleanup(self):
        main = function(self.harness, "main")
        self.assertIn("for signum in (signal.SIGINT, signal.SIGTERM):", main)
        self.assertRegex(main, r"finally:\n\s+harness\.cleanup\(\)")
        cleanup = function(self.harness, "cleanup")
        self.assertIn('["nft", "delete", "table", "inet", "agentbox_ports"]', cleanup)
        self.assertIn('["ip", "netns", "delete", namespace]', cleanup)


if __name__ == "__main__":
    unittest.main()
