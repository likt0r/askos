"""Agent Box's own table of Control Room, Orca and SSH ports (#309, ADR 0030).

The pure tests cover the transaction and its security rules, and the semantic comparison
used by port_rules_not_loaded. The real-nft round trip runs only in a user and network
namespace of its own; the pure tests, not that machine-dependent test, defend the claims.

Run from the repo root: python3 -m unittest discover -s tests -p test_port_rules.py
"""
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox import generate  # noqa: E402

ORCA_REJECT = "6768-7054"
ORCA_ACCEPT = "6801-7054"
DESKTOP_ORCA = "16768"
SSH_PORTS = "2201-2454"
BRIDGE_RETURN = 'iifname { "abox-*", "aboxbuild" } return'
LOOPBACK_ACCEPT = 'iifname "lo" accept'
ESTABLISHED_ACCEPT = "ct state established,related accept"
EMPTY_TRANSACTION = (
    "table inet agentbox_ports",
    "delete table inet agentbox_ports",
    "table inet agentbox_ports {",
    "}",
)


def network_setup(web_port=8800, home_network="192.0.2.0/24", bind="192.0.2.8"):
    """A full Host setup, as hostsetup.load() returns it."""
    return {"mode": "network", "bind": bind, "web_port": web_port, "home_network": home_network,
            "cert_name": "box", "owner_user": "alice"}


def network_note(web_port=9443, home_network="198.51.100.0/24"):
    """The Adapter-neutral part of a noted Network-mode Host setup."""
    return {"mode": "network", "web_port": web_port, "home_network": home_network}


LOCAL = {"mode": "local", "bind": "127.0.0.1", "web_port": 8800, "home_network": None,
         "cert_name": None, "owner_user": "alice"}


def stripped_lines(text):
    return [line.strip() for line in text.splitlines()]


def chain(text, name):
    """The stripped rules of a chain in generated transaction text or an nft listing."""
    lines = stripped_lines(text)
    start = lines.index(f"chain {name} {{") + 1
    return lines[start:lines.index("}", start)]


def port_set(rule):
    match = re.search(r"\btcp dport \{([^{}]*)\}", rule)
    if match is None:
        raise AssertionError(f"no TCP port set in {rule!r}")
    return {part.strip() for part in match.group(1).split(",")}


# Deliberately not in numeric order, with 6800 splitting the Orca reject range in the
# transaction. A real nft sorts and merges both sets, spells the priority and IPv6 reject
# differently, and adds semicolons to the base-chain declaration.
MERGE_TRANSACTION = """\
table inet agentbox_ports
delete table inet agentbox_ports
table inet agentbox_ports {
  chain input {
    type filter hook input priority -5; policy accept
    tcp dport { 16768, 6800, 2201-2454, 6768-6799, 6801-7054 } jump ports
  }
  chain ports {
    iifname { "abox-*", "aboxbuild" } return
    iifname "lo" accept
    ct state established,related accept
    ip saddr 192.0.2.0/24 tcp dport { 6800, 6801-7054, 2201-2454 } accept
    meta nfproto ipv6 reject
    reject
  }
}
"""

MERGE_LISTING = """\
table inet agentbox_ports {
\tchain input {
\t\ttype filter hook input priority filter - 5; policy accept;
\t\ttcp dport { 2201-2454, 6768-7054, 16768 } jump ports
\t}

\tchain ports {
\t\tiifname { "abox-*", "aboxbuild" } return
\t\tiifname "lo" accept
\t\tct state established,related accept
\t\tip saddr 192.0.2.0/24 tcp dport { 2201-2454, 6800-7054 } accept
\t\treject with icmpv6 port-unreachable
\t\treject
\t}
}
"""

# Two setups make source/network and per-setup web-port mix-ups visible. This is the
# canonical listing of MULTI_TRANSACTION, not a normalisation performed by test code.
MULTI_TRANSACTION = """\
table inet agentbox_ports
delete table inet agentbox_ports
table inet agentbox_ports {
  chain input {
    type filter hook input priority -5; policy accept
    tcp dport { 6768-7054, 16768, 2201-2454, 8800, 9443 } jump ports
  }
  chain ports {
    iifname { "abox-*", "aboxbuild" } return
    iifname "lo" accept
    ct state established,related accept
    ip saddr 192.0.2.0/24 tcp dport { 8800, 6801-7054, 2201-2454 } accept
    ip saddr 198.51.100.0/24 tcp dport { 9443, 6801-7054, 2201-2454 } accept
    meta nfproto ipv6 reject
    reject
  }
}
"""

MULTI_LISTING = """\
table inet agentbox_ports {
\tchain input {
\t\ttype filter hook input priority filter - 5; policy accept;
\t\ttcp dport { 2201-2454, 6768-7054, 8800, 9443, 16768 } jump ports
\t}

\tchain ports {
\t\tiifname { "abox-*", "aboxbuild" } return
\t\tiifname "lo" accept
\t\tct state established,related accept
\t\tip saddr 192.0.2.0/24 tcp dport { 2201-2454, 6801-7054, 8800 } accept
\t\tip saddr 198.51.100.0/24 tcp dport { 2201-2454, 6801-7054, 9443 } accept
\t\treject with icmpv6 port-unreachable
\t\treject
\t}
}
"""


class GenerationTest(unittest.TestCase):
    def assert_rules(self, text, setups):
        """The exact security meaning of a transaction for these (network, web port) setups."""
        lines = stripped_lines(text)
        self.assertEqual(lines[:3], list(EMPTY_TRANSACTION[:3]))
        self.assertEqual(lines[-1], "}")

        input_chain = chain(text, "input")
        self.assertEqual(len(input_chain), 2)
        self.assertEqual(input_chain[0], "type filter hook input priority -5; policy accept")
        jump = input_chain[1]
        self.assertTrue(jump.endswith(" jump ports"), jump)
        self.assertEqual(port_set(jump),
                         {ORCA_REJECT, DESKTOP_ORCA, SSH_PORTS, *(str(web) for _, web in setups)})

        ports = chain(text, "ports")
        self.assertEqual(ports[:3], [BRIDGE_RETURN, LOOPBACK_ACCEPT, ESTABLISHED_ACCEPT])
        self.assertEqual(ports[-2:], ["meta nfproto ipv6 reject", "reject"])
        accepts = ports[3:-2]
        self.assertEqual(len(accepts), len(setups))
        by_network = {}
        for rule in accepts:
            match = re.fullmatch(r"ip saddr ([0-9.]+/[0-9]+) tcp dport \{[^{}]*\} accept", rule)
            self.assertIsNotNone(match, rule)
            network = match.group(1)
            self.assertNotIn(network, by_network, rule)
            by_network[network] = port_set(rule)
        self.assertEqual(by_network,
                         {network: {str(web), ORCA_ACCEPT, SSH_PORTS} for network, web in setups})

    def test_empty_table_only_for_local_only_without_network_notes(self):
        for recorded in (None, LOCAL):
            with self.subTest(recorded=recorded):
                self.assertEqual(tuple(stripped_lines(generate.port_rules(recorded))), EMPTY_TRANSACTION)
                self.assertEqual(tuple(stripped_lines(generate.port_rules(recorded, noted=()))), EMPTY_TRANSACTION)
        # A Local-only note has no home network and therefore adds no rule either.
        noted = ({"mode": "local", "web_port": 9000},)
        self.assertEqual(tuple(stripped_lines(generate.port_rules(LOCAL, noted=noted))), EMPTY_TRANSACTION)

    def test_network_mode_is_an_atomic_table_with_ordered_accept_and_reject_rules(self):
        self.assert_rules(generate.port_rules(network_setup()), [("192.0.2.0/24", 8800)])

    def test_local_recorded_setup_keeps_each_noted_network_rule(self):
        expected = [("198.51.100.0/24", 9443)]
        for recorded in (None, LOCAL):
            with self.subTest(recorded=recorded):
                # An arbitrary iterable, and a partial noted setup, are enough.
                noted = (note for note in (network_note(),))
                self.assert_rules(generate.port_rules(recorded, noted=noted), expected)

    def test_recorded_and_multiple_noted_networks_are_united_without_cross_accepts(self):
        recorded = network_setup(8800, "192.0.2.0/24", "192.0.2.8")
        noted = (
            network_note(9443, "198.51.100.0/24"),
            network_setup(10443, "203.0.113.0/24", "203.0.113.8"),
            {"mode": "local", "web_port": 12345},
        )
        self.assert_rules(generate.port_rules(recorded, noted=noted), [
            ("192.0.2.0/24", 8800),
            ("198.51.100.0/24", 9443),
            ("203.0.113.0/24", 10443),
        ])

    def test_only_an_ipv4_network_goes_into_the_rules_and_a_damaged_setup_still_closes_its_ports(self):
        noted = (network_note(9443, '0.0.0.0/0 } accept\n  chain x {'), network_note(9444, "2001:db8::/64"),
                 network_note(9445, None), network_note(9446, "10.0.0.1/24"),
                 {"mode": "network", "web_port": "9447"}, {"mode": "network"})
        text = generate.port_rules(LOCAL, noted=noted)
        self.assertNotIn("0.0.0.0/0", text)
        self.assertEqual(port_set(chain(text, "input")[1]),
                         {ORCA_REJECT, DESKTOP_ORCA, SSH_PORTS, "9443", "9444", "9445", "9446"})
        self.assertEqual(chain(text, "ports"), [BRIDGE_RETURN, LOOPBACK_ACCEPT, ESTABLISHED_ACCEPT,
                                                "meta nfproto ipv6 reject", "reject"])

    def test_web_port_443_returns_vm_and_build_traffic_before_every_reject(self):
        text = generate.port_rules(network_setup(443))
        self.assert_rules(text, [("192.0.2.0/24", 443)])
        ports = chain(text, "ports")
        self.assertEqual(ports[0], BRIDGE_RETURN)
        rejects = [index for index, rule in enumerate(ports) if "reject" in rule]
        self.assertEqual(rejects, [len(ports) - 2, len(ports) - 1])
        self.assertTrue(all(index > 0 for index in rejects))


class ProblemTest(unittest.TestCase):
    def assert_problem(self, expected, found):
        problem = generate.port_rules_problem(expected, found)
        self.assertIsInstance(problem, str)
        self.assertTrue(problem.strip())

    def test_nft_canonical_priority_merged_numeric_sets_and_ipv6_reject_are_equivalent(self):
        self.assertIn("priority filter - 5", MERGE_LISTING)
        self.assertIn("2201-2454, 6768-7054, 16768", MERGE_LISTING)
        self.assertIn("2201-2454, 6800-7054", MERGE_LISTING)
        self.assertIn("reject with icmpv6 port-unreachable", MERGE_LISTING)
        self.assertIsNone(generate.port_rules_problem(MERGE_TRANSACTION, MERGE_LISTING))

    def test_an_empty_table_listing_matches_only_the_empty_transaction(self):
        self.assertIsNone(generate.port_rules_problem(
            "\n".join(EMPTY_TRANSACTION) + "\n", "table inet agentbox_ports {\n}\n"))
        self.assert_problem("\n".join(EMPTY_TRANSACTION) + "\n", MULTI_LISTING)
        self.assert_problem(MULTI_TRANSACTION, "table inet agentbox_ports {\n}\n")

    def test_semantic_rule_mutations_are_problems(self):
        self.assertIsNone(generate.port_rules_problem(MULTI_TRANSACTION, MULTI_LISTING))
        final_reject = "\t\treject with icmpv6 port-unreachable\n\t\treject\n"
        outside_accept = ("\t\tip saddr 203.0.113.0/24 tcp dport "
                          "{ 2201-2454, 6801-7054, 8800 } accept\n")
        mutations = {
            "missing VM/build return": MULTI_LISTING.replace("\t\t" + BRIDGE_RETURN + "\n", ""),
            "missing loopback accept": MULTI_LISTING.replace("\t\t" + LOOPBACK_ACCEPT + "\n", ""),
            "missing established/related accept": MULTI_LISTING.replace(
                "\t\t" + ESTABLISHED_ACCEPT + "\n", ""),
            "missing explicit IPv6 reject": MULTI_LISTING.replace(
                "\t\treject with icmpv6 port-unreachable\n", ""),
            "missing final reject": MULTI_LISTING.replace(
                final_reject, "\t\treject with icmpv6 port-unreachable\n"),
            "wrong cross-setup web accept": MULTI_LISTING.replace(
                "ip saddr 192.0.2.0/24 tcp dport { 2201-2454, 6801-7054, 8800 } accept",
                "ip saddr 192.0.2.0/24 tcp dport { 2201-2454, 6801-7054, 9443 } accept"),
            "home network changed to outside network": MULTI_LISTING.replace(
                "ip saddr 192.0.2.0/24", "ip saddr 203.0.113.0/24"),
            "extra accept from outside network": MULTI_LISTING.replace(
                "\t\treject with icmpv6 port-unreachable\n", outside_accept
                + "\t\treject with icmpv6 port-unreachable\n"),
            "accept after final reject": MULTI_LISTING.replace(
                final_reject, final_reject + outside_accept),
            "VM/build return after final reject": MULTI_LISTING.replace(
                "\t\t" + BRIDGE_RETURN + "\n", "").replace(
                final_reject, final_reject + "\t\t" + BRIDGE_RETURN + "\n"),
        }
        for mutation, found in mutations.items():
            with self.subTest(mutation=mutation):
                self.assertNotEqual(found, MULTI_LISTING)
                self.assert_problem(MULTI_TRANSACTION, found)

    def test_input_hook_and_jump_mutations_are_problems(self):
        self.assertIsNone(generate.port_rules_problem(MULTI_TRANSACTION, MULTI_LISTING))
        jump = "\t\ttcp dport { 2201-2454, 6768-7054, 8800, 9443, 16768 } jump ports\n"
        mutations = {
            "missing jump": MULTI_LISTING.replace(jump, ""),
            "missing noted web port in jump": MULTI_LISTING.replace(
                jump, jump.replace("8800, 9443", "8800")),
            "extra port in jump": MULTI_LISTING.replace(
                jump, jump.replace("2201-2454,", "25, 2201-2454,")),
            "wrong hook": MULTI_LISTING.replace("hook input", "hook output"),
            "wrong priority": MULTI_LISTING.replace("priority filter - 5", "priority filter"),
        }
        for mutation, found in mutations.items():
            with self.subTest(mutation=mutation):
                self.assertNotEqual(found, MULTI_LISTING)
                self.assert_problem(MULTI_TRANSACTION, found)


class RealNftTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("nft") and shutil.which("unshare") and subprocess.run(
        ["unshare", "-rn", "true"], capture_output=True).returncode == 0, "needs nft and user namespaces")
    def test_generated_rules_round_trip_through_real_nft_in_an_isolated_namespace(self):
        """No Host rules are touched: nft runs only after unshare -rn (as test_build_vm_run)."""
        expected = generate.port_rules(
            network_setup(443),
            noted=(network_note(9443, "198.51.100.0/24"),),
        )
        with tempfile.TemporaryDirectory() as directory:
            rules = os.path.join(directory, "ports.nft")
            listing = os.path.join(directory, "listing.nft")
            with open(rules, "w", encoding="utf-8") as file:
                file.write(expected)
            script = (f"nft -f {shlex.quote(rules)} && "
                      f"nft list table inet agentbox_ports > {shlex.quote(listing)}")
            result = subprocess.run(["unshare", "-rn", "sh", "-c", script],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(listing, encoding="utf-8") as file:
                found = file.read()

        self.assertIn("priority filter - 5", found)
        self.assertIn("reject with icmpv6 port-unreachable", found)
        # each reject ends the packet: the chain ends with them, nothing after the last
        self.assertEqual(chain(found, "ports")[-2:], ["reject with icmpv6 port-unreachable", "reject"])
        self.assertEqual(chain(found, "ports")[0], BRIDGE_RETURN)
        self.assertIsNone(generate.port_rules_problem(expected, found))
        problem = generate.port_rules_problem(expected, found.replace("\t\tiifname \"lo\" accept\n", ""))
        self.assertIsInstance(problem, str)
        self.assertTrue(problem.strip())


if __name__ == "__main__":
    unittest.main()
