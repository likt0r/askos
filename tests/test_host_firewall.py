"""Isolated tests of the Host firewall Adapter (#309).

Every external program is a fake on PATH. No Host firewall, systemctl, nft or ip command of
this machine is run, and every file the Adapter writes is below the test's temporary directory.
"""
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
sys.path.insert(0, REPO)
from real_cli import fake, script  # noqa: E402
from agentbox import firewall, host_firewall  # noqa: E402

NETWORK = {"mode": "network", "bind": "192.0.2.8", "web_port": 8800,
           "home_network": "192.0.2.0/24"}
LOCAL = {"mode": "local", "bind": "127.0.0.1", "web_port": 8800, "home_network": None}


def drop_table(family="inet", name="outside", chain="external-input", hook="input", policy="drop"):
    return (f"table {family} {name} {{\n"
            f"  chain {chain} {{\n"
            f"    type filter hook {hook} priority filter; policy {policy};\n"
            f"  }}\n"
            f"}}\n")


# What an active ufw leaves in nft through iptables-nft (Ubuntu): its base chains are
# iptables' INPUT with policy drop, jumping into ufw's chains (ufw6-* over IPv6).
UFW_RULESET = """\
# Warning: table ip filter is managed by iptables-nft, do not touch!
table ip filter {
\tchain INPUT {
\t\ttype filter hook input priority filter; policy drop;
\t\tcounter packets 12 bytes 840 jump ufw-before-logging-input
\t\tcounter packets 12 bytes 840 jump ufw-before-input
\t\tcounter packets 0 bytes 0 jump ufw-after-input
\t\tcounter packets 0 bytes 0 jump ufw-reject-input
\t}

\tchain ufw-before-input {
\t\tiifname "lo" counter packets 12 bytes 840 accept
\t\tctstate related,established counter packets 0 bytes 0 accept
\t}
}
# Warning: table ip6 filter is managed by iptables-nft, do not touch!
table ip6 filter {
\tchain INPUT {
\t\ttype filter hook input priority filter; policy drop;
\t\tcounter packets 0 bytes 0 jump ufw6-before-logging-input
\t\tcounter packets 0 bytes 0 jump ufw6-before-input
\t}

\tchain ufw6-before-input {
\t\tiifname "lo" counter packets 0 bytes 0 accept
\t}
}
"""


# firewalld's own table as nft lists it: an owner table names its program after the brace
FIREWALLD_RULESET = """\
table inet firewalld { # progname firewalld
\tflags owner,persist

\tchain filter_INPUT { # handle 7
\t\ttype filter hook input priority filter + 10; policy accept;
\t\tct state established,related accept
\t\tjump filter_INPUT_ZONES
\t\treject with icmpx admin-prohibited
\t}

\tchain filter_INPUT_ZONES {
\t\tgoto filter_IN_public
\t}
}
"""


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.root = os.path.join(self.dir, "root")
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.bin)
        os.makedirs(self.root)
        for program, source in (("systemctl", "fake_systemctl.py"),
                                ("firewall-cmd", "fake_firewall_cmd.py"),
                                ("firewall-offline-cmd", "fake_firewall_offline_cmd.py"),
                                ("ufw", "fake_ufw.py"), ("nft", "fake_nft.py")):
            fake(os.path.join(self.bin, program), source)
        script(os.path.join(self.bin, "ip"), """#!/usr/bin/env python3
import json, os, sys
with open(os.path.join(os.environ['FAKE_DIR'], 'calls.jsonl'), 'a') as f:
    f.write(json.dumps({'cmd': 'ip', 'argv': sys.argv[1:]}) + '\\n')
with open(os.path.join(os.environ['FAKE_DIR'], 'scenario.json')) as f:
    scenario = json.load(f)
print(json.dumps(scenario.get('ip_addresses', [
    {'ifname': 'eth0', 'addr_info': [{'local': '192.0.2.8', 'family': 'inet'}]}])))
""")
        self.env = mock.patch.dict(os.environ, {"PATH": self.bin + os.pathsep + os.environ["PATH"],
                                                "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.noted = os.path.join(self.root, "var/lib/agentbox/pending/home-network-rules.json")
        noted_patch = mock.patch.object(host_firewall, "NOTED", self.noted)
        noted_patch.start()
        self.addCleanup(noted_patch.stop)
        self.scenario()

    def scenario(self, **values):
        with open(os.path.join(self.dir, "scenario.json"), "w") as f:
            json.dump(values, f)

    def calls(self, cmd=None):
        try:
            with open(os.path.join(self.dir, "calls.jsonl")) as f:
                rows = [json.loads(line) for line in f]
        except FileNotFoundError:
            return []
        return [r for r in rows if cmd is None or r["cmd"] == cmd]

    def clear_calls(self):
        try:
            os.remove(os.path.join(self.dir, "calls.jsonl"))
        except FileNotFoundError:
            pass

    def state(self, name):
        with open(os.path.join(self.dir, name + ".json")) as f:
            return json.load(f)

    def detected(self, **scenario):
        self.scenario(**scenario)
        found = host_firewall.detect()
        self.clear_calls()
        return found

    def write_noted_raw(self, value):
        os.makedirs(os.path.dirname(self.noted), exist_ok=True)
        with open(self.noted, "w") as f:
            if isinstance(value, str):
                f.write(value)
            else:
                json.dump(value, f)


class DetectTest(AdapterTest):
    def test_running_firewalld(self):
        found = host_firewall.detect()
        self.assertEqual(found, {"state": "none", "firewalls": [], "firewalld_offline": False,
                                 "problems": []})
        self.scenario(systemctl_active=["firewalld.service"])
        found = host_firewall.detect()
        self.assertEqual(found, {"state": "firewalld", "firewalls": ["firewalld"],
                                 "firewalld_offline": False, "problems": []})
        self.assertIn(["--state"], [r["argv"] for r in self.calls("firewall-cmd")])
        self.assertEqual(host_firewall.describe_detection(found), "firewalld running")

    def test_enabled_but_stopped_firewalld_uses_the_offline_command(self):
        self.scenario(systemctl_enabled=["firewalld.service"], firewall_down=True,
                      firewall_zone="work")
        found = host_firewall.detect()
        self.assertEqual(found["state"], "firewalld")
        self.assertTrue(found["firewalld_offline"])
        self.assertEqual(found["problems"], [])
        self.assertEqual([r["argv"] for r in self.calls("firewall-offline-cmd")],
                         [["--get-default-zone"]])
        self.assertEqual(self.calls("firewall-cmd"), [])
        self.assertEqual(host_firewall.describe_detection(found), "firewalld enabled, stopped (offline)")

    def test_active_ufw_and_inactive_ufw(self):
        self.scenario(ufw_active=True)
        found = host_firewall.detect()
        self.assertEqual(found["state"], "ufw")
        self.assertEqual(found["firewalls"], ["ufw"])
        self.assertEqual(host_firewall.describe_detection(found), "ufw active")
        self.scenario(ufw_active=False)
        self.assertEqual(host_firewall.detect()["state"], "none")

    def test_firewalld_and_ufw_are_both_found(self):
        self.scenario(systemctl_active=["firewalld.service"], ufw_active=True)
        found = host_firewall.detect()
        self.assertEqual(found["state"], "firewalld+ufw")
        self.assertEqual(found["firewalls"], ["firewalld", "ufw"])
        self.assertEqual(host_firewall.describe_detection(found), "firewalld running; ufw active")

    def test_a_running_firewalld_whose_command_fails_is_unknown_and_changes_nothing(self):
        found = self.detected(systemctl_active=["firewalld.service"], firewall_down=True,
                              ufw_active=True)
        self.assertEqual(found["state"], "unknown")
        self.assertTrue(any("firewall-cmd" in p for p in found["problems"]))
        self.assertEqual(host_firewall.vm_ports(found=found), [])
        self.assertEqual(host_firewall.home_network(NETWORK, found=found), [])
        self.assertEqual(host_firewall.ssh_ports(NETWORK, found=found), [])
        self.assertEqual(self.calls(), [])
        self.assertIn("Host firewall unknown", host_firewall.describe_detection(found))

    def test_enabled_offline_firewalld_whose_command_fails_is_unknown(self):
        self.scenario(systemctl_enabled=["firewalld.service"], firewall_offline_error=True)
        found = host_firewall.detect()
        self.assertEqual(found["state"], "unknown")
        self.assertTrue(any("firewall-offline-cmd" in p for p in found["problems"]))

    def test_ufw_status_failures_and_unknown_answers_are_unknown(self):
        for scenario in ({"ufw_status_error": True}, {"ufw_status_raw": "Status: perhaps\n"}):
            with self.subTest(scenario=scenario):
                self.scenario(**scenario)
                found = host_firewall.detect()
                self.assertEqual(found["state"], "unknown")
                self.assertTrue(any("ufw status" in p for p in found["problems"]))

    def test_nft_failures_and_malformed_listings_are_unknown(self):
        for scenario in ({"nft_ruleset_error": "Operation not permitted"},
                         {"nft_ruleset": "this is not a ruleset\n"},
                         {"nft_ruleset": "table inet broken {\n"}):
            with self.subTest(scenario=scenario):
                self.scenario(**scenario)
                found = host_firewall.detect()
                self.assertEqual(found["state"], "unknown")
                self.assertTrue(any("nft" in p for p in found["problems"]))

    def test_known_drop_policy_tables_and_shared_chains_are_not_unknown(self):
        ruleset = "".join([
            *(drop_table(name=name) for name in ("agentbox_vm", "agentbox_ports", "firewalld",
                                                 "libvirt_network", "netavark", "docker-bridges")),
            drop_table("ip", "filter", "ufw-input"),
            drop_table("ip6", "filter", "DOCKER-INPUT"),
            drop_table("inet", "accepted", "input", policy="accept"),
            drop_table("inet", "forward-only", "forward", hook="forward"),
        ])
        self.scenario(nft_ruleset=ruleset)
        self.assertEqual(host_firewall.detect()["state"], "none")

    def test_firewalld_s_owner_table_is_read(self):
        found = self.detected(systemctl_active=["firewalld.service"], nft_ruleset=FIREWALLD_RULESET)
        self.assertEqual((found["state"], found["problems"]), ("firewalld", []))
        broken = "table inet firewalld { flags\n}\n"
        found = self.detected(systemctl_active=["firewalld.service"], nft_ruleset=broken)
        self.assertEqual(found["problems"], ["nft list ruleset: answer is not a ruleset: table inet firewalld { flags"])

    def test_an_active_ufws_input_chains_are_ufws(self):
        found = self.detected(ufw_active=True, nft_ruleset=UFW_RULESET)
        self.assertEqual((found["state"], found["problems"]), ("ufw", []))
        # while ufw is inactive, a drop-policy INPUT is not its own: nothing to tell, unknown
        found = self.detected(ufw_active=False, nft_ruleset=UFW_RULESET)
        self.assertEqual(found["state"], "unknown")
        self.assertTrue(any("ip filter chain INPUT" in p for p in found["problems"]), found)
        self.assertTrue(any("ip6 filter chain INPUT" in p for p in found["problems"]), found)

    def test_an_external_input_drop_chain_is_unknown(self):
        for ufw_active in (False, True):
            with self.subTest(ufw_active=ufw_active):
                self.scenario(ufw_active=ufw_active,
                              nft_ruleset=drop_table("ip", "filter", "INPUT"))
                found = host_firewall.detect()
                self.assertEqual(found["state"], "unknown")
                self.assertTrue(any("filter" in p and "INPUT" in p for p in found["problems"]))

    def test_none_calls_nothing_after_detection(self):
        found = self.detected()
        self.assertEqual(found["state"], "none")
        self.assertEqual(host_firewall.vm_ports(found=found), [])
        self.assertEqual(host_firewall.home_network(NETWORK, found=found), [])
        self.assertEqual(host_firewall.ssh_ports(NETWORK, found=found), [])
        self.assertEqual(host_firewall.missing(NETWORK, found=found), [])
        self.assertEqual(host_firewall.plan_vm_ports(found=found), [])
        self.assertEqual(host_firewall.plan_home_network(NETWORK, found=found), [])
        self.assertEqual(self.calls(), [])
        self.assertIn("own rules are the only layer", host_firewall.describe_detection(found))


class VmPortsTest(AdapterTest):
    def test_firewalld_opens_every_vm_port_and_removes_ssh_idempotently(self):
        found = self.detected(systemctl_active=["firewalld.service"])
        changed = host_firewall.vm_ports(found=found)
        self.assertEqual(len(changed), 6)
        self.assertEqual(changed[:2], ["firewalld: port 53/udp open", "firewalld: port 53/tcp open"])
        self.assertEqual(changed[-1], "firewalld: service ssh removed")
        zone = self.state("firewall")["permanent"]["libvirt"]
        self.assertEqual(zone["ports"], ["53/udp", "53/tcp", "443/tcp", "9100/tcp", "9101/tcp"])
        self.assertNotIn("ssh", zone["services"])
        self.assertEqual(self.state("firewall")["runtime"], self.state("firewall")["permanent"])
        self.clear_calls()
        self.assertEqual(host_firewall.vm_ports(found=found), [])
        self.assertNotIn("--reload", [a for r in self.calls("firewall-cmd") for a in r["argv"]])

    def test_offline_firewalld_changes_only_permanent_state(self):
        found = self.detected(systemctl_enabled=["firewalld.service"], firewall_down=True)
        changed = host_firewall.vm_ports(found=found)
        self.assertEqual(len(changed), 6)
        state = self.state("firewall")
        self.assertEqual(state["permanent"]["libvirt"]["ports"],
                         ["53/udp", "53/tcp", "443/tcp", "9100/tcp", "9101/tcp"])
        self.assertNotIn("ssh", state["permanent"]["libvirt"]["services"])
        self.assertIn("ssh", state["runtime"]["libvirt"]["services"])
        self.assertEqual(self.calls("firewall-cmd"), [])
        self.assertFalse(any("--reload" in r["argv"] for r in self.calls("firewall-offline-cmd")))
        self.assertFalse(any("--permanent" in r["argv"] for r in self.calls("firewall-offline-cmd")))

    def test_ufw_opens_every_vm_port_on_abox_bridges_with_comments(self):
        found = self.detected(ufw_active=True)
        changed = host_firewall.vm_ports(found=found)
        rules = self.state("ufw")["rules"]
        expected = [(p, proto) for p, proto in (("67", "udp"), ("53", "udp"), ("53", "tcp"),
                                                ("443", "tcp"), ("9100", "tcp"), ("9101", "tcp"))]
        self.assertEqual(len(rules), 6)
        self.assertEqual(len(changed), 6)
        for rule, (port, proto) in zip(rules, expected):
            words = shlex.split(rule)
            self.assertEqual(words[:3], ["allow", "in", "on"])
            self.assertEqual(words[3], "abox-+")
            self.assertEqual(words[words.index("port") + 1], port)
            self.assertEqual(words[words.index("proto") + 1], proto)
            self.assertEqual(words[words.index("comment") + 1:], ["Agent Box VM ports"])
        self.clear_calls()
        self.assertEqual(host_firewall.vm_ports(found=found), [])
        self.assertEqual([r for r in self.calls("ufw") if r["argv"] and r["argv"][0] == "allow"], [])
        self.assertEqual(len(self.state("ufw")["rules"]), 6)

    def test_both_active_firewalls_are_told(self):
        found = self.detected(systemctl_active=["firewalld.service"], ufw_active=True)
        changed = host_firewall.vm_ports(found=found)
        self.assertEqual(len(self.state("ufw")["rules"]), 6)
        self.assertEqual(len(self.state("firewall")["permanent"]["libvirt"]["ports"]), 5)
        self.assertEqual(len(changed), 12)


class HomeNetworkTest(AdapterTest):
    def test_firewalld_rules_go_to_the_bind_interfaces_zone_unchanged(self):
        found = self.detected(systemctl_active=["firewalld.service"], firewall_zone="public",
                              firewall_interfaces={"eth0": "work"},
                              firewall_zones={"work": {"rich_rules": []}})
        planned = host_firewall.plan_home_network(NETWORK, found=found)
        accept, reject = firewall.home_network_rules(NETWORK)
        self.assertEqual([i["rule"] for i in planned], accept + reject)
        self.assertTrue(all(i == {"firewall": "firewalld", "zone": "work", "rule": i["rule"]}
                            for i in planned))
        changed = host_firewall.home_network(NETWORK, found=found)
        self.assertEqual(len(changed), len(accept + reject))
        state = self.state("firewall")["permanent"]
        self.assertEqual(state["work"]["rich_rules"], accept + reject)
        self.assertEqual(state["public"]["rich_rules"], [])
        self.assertIn(["--get-zone-of-interface=eth0"],
                      [r["argv"] for r in self.calls("firewall-cmd")])
        self.assertEqual(self.calls("ip")[0]["argv"], ["-json", "-4", "address", "show"])

    def test_an_interface_without_a_zone_falls_back_to_the_default_zone(self):
        found = self.detected(systemctl_active=["firewalld.service"], firewall_zone="work",
                              firewall_interfaces={}, firewall_zones={"work": {"rich_rules": []}})
        host_firewall.home_network(NETWORK, found=found)
        accept, reject = firewall.home_network_rules(NETWORK)
        self.assertEqual(self.state("firewall")["permanent"]["work"]["rich_rules"], accept + reject)

    def test_offline_firewalld_uses_the_offline_interface_zone_and_permanent_state(self):
        found = self.detected(systemctl_enabled=["firewalld.service"], firewall_down=True,
                              firewall_interfaces={"eth0": "work"},
                              firewall_zones={"work": {"rich_rules": []}})
        host_firewall.home_network(NETWORK, found=found)
        accept, reject = firewall.home_network_rules(NETWORK)
        state = self.state("firewall")
        self.assertEqual(state["permanent"]["work"]["rich_rules"], accept + reject)
        self.assertEqual(state["runtime"]["work"]["rich_rules"], [])
        self.assertIn(["--get-zone-of-interface=eth0"],
                      [r["argv"] for r in self.calls("firewall-offline-cmd")])
        self.assertEqual(self.calls("firewall-cmd"), [])

    def test_ufw_accepts_only_the_home_network_on_all_three_port_sets(self):
        found = self.detected(ufw_active=True)
        changed = host_firewall.home_network(NETWORK, found=found)
        self.assertEqual(len(changed), 3)
        rules = [shlex.split(r) for r in self.state("ufw")["rules"]]
        self.assertEqual([r[r.index("from") + 1] for r in rules], ["192.0.2.0/24"] * 3)
        self.assertEqual([r[r.index("port") + 1] for r in rules], ["8800", "6801:7054", "2201:2454"])
        self.assertEqual([rule[rule.index("comment") + 1:] for rule in rules],
                         [["Agent Box home network"], ["Agent Box home network"], ["Agent Box SSH ports"]])
        for rule in rules:
            self.assertEqual(rule[rule.index("proto") + 1], "tcp")

    def test_ssh_only_rules_preserve_rich_rules_and_use_the_ufw_range(self):
        found = self.detected(systemctl_active=["firewalld.service"], firewall_zone="work",
                              firewall_interfaces={"eth0": "work"},
                              firewall_zones={"work": {"rich_rules": []}})
        planned = host_firewall.plan_ssh_ports(NETWORK, found=found)
        accept, reject = firewall.ssh_rules(NETWORK)
        self.assertEqual([i["rule"] for i in planned], accept + reject)
        host_firewall.ssh_ports(NETWORK, found=found)
        self.assertEqual(self.state("firewall")["permanent"]["work"]["rich_rules"], accept + reject)

        other = self.detected(ufw_active=True)
        # detected() replaces the scenario; no ufw change has created persistent state yet.
        self.clear_calls()
        host_firewall.ssh_ports(NETWORK, found=other)
        rule = shlex.split(self.state("ufw")["rules"][0])
        self.assertEqual(rule[rule.index("port") + 1], "2201:2454")
        self.assertEqual(rule[rule.index("comment") + 1:], ["Agent Box SSH ports"])

    def test_local_only_home_and_ssh_calls_do_not_even_detect(self):
        self.clear_calls()
        self.assertEqual(host_firewall.plan_home_network(LOCAL), [])
        self.assertEqual(host_firewall.plan_ssh_ports(LOCAL), [])
        self.assertEqual(host_firewall.home_network(LOCAL), [])
        self.assertEqual(host_firewall.ssh_ports(LOCAL), [])
        self.assertEqual(self.calls(), [])


class MissingTest(AdapterTest):
    def test_running_firewalld_checks_vm_home_and_ssh_rules_in_runtime_not_permanent_state(self):
        accept, reject = firewall.home_network_rules(NETWORK)
        self.scenario(systemctl_active=["firewalld.service"], firewall_interfaces={"eth0": "work"},
                      firewall_zones={"work": {"rich_rules": accept + reject},
                                      "libvirt": {"ports": ["53/udp", "53/tcp", "443/tcp", "9100/tcp", "9101/tcp"],
                                                  "services": []}},
                      firewall_runtime_zones={"work": {"rich_rules": []}, "libvirt": {"ports": [], "services": []}})
        found = host_firewall.detect()
        missing = host_firewall.missing(NETWORK, found=found)
        self.assertEqual(len(missing), 5 + len(accept + reject))
        self.assertTrue(any(i.get("kind") == "port" and i["rule"] == "9101/tcp" for i in missing))
        self.assertTrue(any(i["rule"] == reject[-1] for i in missing))
        self.assertTrue(all("--permanent" not in r["argv"] for r in self.calls("firewall-cmd")
                            if any(a.startswith("--query-") for a in r["argv"])))
        host_firewall.vm_ports(found=found)
        host_firewall.home_network(NETWORK, found=found)
        self.assertEqual(host_firewall.missing(NETWORK, found=found), [])

    def test_offline_firewalld_is_not_an_active_firewall_missing_openings(self):
        found = self.detected(systemctl_enabled=["firewalld.service"], firewall_down=True)
        self.assertEqual(host_firewall.missing(NETWORK, found=found), [])
        self.assertEqual(self.calls(), [])

    def test_ufw_status_covers_vm_home_and_ssh_openings(self):
        found = self.detected(ufw_active=True)
        missing = host_firewall.missing(NETWORK, found=found)
        self.assertEqual(len(missing), 6 + 3)
        self.assertTrue(all(i["firewall"] == "ufw" for i in missing))
        host_firewall.vm_ports(found=found)
        host_firewall.home_network(NETWORK, found=found)
        self.assertEqual(host_firewall.missing(NETWORK, found=found), [])
        self.assertEqual(len(host_firewall.plan_ssh_ports(NETWORK, found=found)), 1)

    def test_ufw_missing_can_be_repaired_by_ssh_ports_alone(self):
        found = self.detected(ufw_active=True, ufw_rules=[
            host_firewall.plan_ssh_ports(NETWORK, found={"state": "ufw", "firewalls": ["ufw"],
                                                         "firewalld_offline": False, "problems": []})[0]["rule"]])
        # VM and full home openings are absent, but the SSH opening itself is present.
        missing = host_firewall.missing(NETWORK, found=found)
        ssh_rule = host_firewall.plan_ssh_ports(NETWORK, found=found)[0]["rule"]
        self.assertIn(ssh_rule, [i["rule"] for i in host_firewall.plan_home_network(NETWORK, found=found)])
        self.assertNotIn(ssh_rule, [i["rule"] for i in missing])
        self.clear_calls()
        self.assertEqual(host_firewall.ssh_ports(NETWORK, found=found), [])
        self.assertEqual([r for r in self.calls("ufw") if r["argv"] and r["argv"][0] == "allow"], [])


class NotedTest(AdapterTest):
    def test_legacy_strings_become_firewalld_openings_in_the_default_zone(self):
        self.scenario(firewall_zone="work")
        rich = firewall.ssh_rules(NETWORK)[0][0]
        self.write_noted_raw([rich, 3, None, {"rule": "ignored"}])
        noted = host_firewall.read_noted()
        self.assertEqual(noted, {"setups": [], "openings": [
            {"firewall": "firewalld", "zone": "work", "rule": rich}]})

    def test_legacy_read_without_a_readable_firewall_never_raises_a_traceback(self):
        self.scenario(firewall_down=True, firewall_offline_error=True)
        self.write_noted_raw(["rule one"])
        self.assertEqual(host_firewall.read_noted()["openings"], [
            {"firewall": "firewalld", "zone": "public", "rule": "rule one"}])

    def test_invalid_json_and_entries_are_ignored(self):
        for raw in ("not json", {"setups": "bad", "openings": "bad"},
                    {"setups": [{"mode": "invalid"}, {"mode": "network", "web_port": 8800},
                                {"mode": "network", "web_port": True}, 4],
                     "openings": [{"firewall": "other", "rule": "x"},
                                  {"firewall": "ufw", "rule": "unterminated '"},
                                  {"firewall": "firewalld", "zone": "work", "rule": "ok"}, None]}):
            with self.subTest(raw=raw):
                self.write_noted_raw(raw)
                noted = host_firewall.read_noted()
                self.assertIsInstance(noted, dict)
                if isinstance(raw, dict) and isinstance(raw.get("openings"), list):
                    # a Network-mode setup keeps its mode with a field that makes no sense as None
                    self.assertEqual(noted["setups"], [{"mode": "network", "web_port": 8800},
                                                       {"mode": "network", "web_port": None}])
                    self.assertEqual(noted["openings"], [
                        {"firewall": "firewalld", "zone": "work", "rule": "ok"}])
                else:
                    self.assertEqual(noted, {"setups": [], "openings": []})

    def test_a_damaged_network_mode_note_still_closes_the_ports(self):
        from agentbox import generate
        self.write_noted_raw({"setups": [{"mode": "network", "web_port": "abc", "home_network": "10.0.0.0/24"},
                                         {"mode": "network", "web_port": 9443, "home_network": "not a net"}]})
        text = generate.port_rules(LOCAL, noted=host_firewall.read_noted()["setups"])
        self.assertIn("tcp dport { 9443, 6768-7054, 16768, 2201-2454 } jump ports", text)
        self.assertNotIn("saddr", text)
        self.assertIn("    reject\n", text)

    def test_new_object_round_trip_deduplicates_and_uses_private_modes(self):
        noted = {"setups": [NETWORK, NETWORK],
                 "openings": [{"firewall": "ufw", "rule": "allow from 192.0.2.0/24 to any port 8800 proto tcp"},
                              {"firewall": "ufw", "rule": "allow from 192.0.2.0/24 to any port 8800 proto tcp"}]}
        host_firewall.write_noted(noted)
        self.assertEqual(host_firewall.read_noted(), {
            "setups": [NETWORK],
            "openings": [{"firewall": "ufw", "rule": "allow from 192.0.2.0/24 to any port 8800 proto tcp"}]})
        self.assertEqual(stat.S_IMODE(os.stat(self.noted).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.noted)).st_mode), 0o700)
        host_firewall.write_noted({"setups": [], "openings": []})
        self.assertFalse(os.path.exists(self.noted))

    def test_note_merges_planned_openings_before_they_are_applied(self):
        found = self.detected(ufw_active=True)
        planned = host_firewall.plan_ssh_ports(NETWORK, found=found)
        noted = host_firewall.note(setups=[NETWORK], openings=planned)
        self.assertEqual(noted["openings"], planned)
        self.assertEqual(host_firewall.read_noted(), noted)
        self.assertEqual(self.state("ufw")["rules"] if os.path.exists(os.path.join(self.dir, "ufw.json")) else [], [])
        added = host_firewall.apply(planned, found=found)
        self.assertEqual(added, planned)
        self.assertEqual(host_firewall.apply(planned, found=found), [])


class TakeBackTest(AdapterTest):
    def test_each_item_is_removed_from_its_own_firewall_and_zone(self):
        accept, reject = firewall.home_network_rules(NETWORK)
        rich = accept[0]
        ufw_rule = "allow from 192.0.2.0/24 to any port 8800 proto tcp comment 'Agent Box home network'"
        self.scenario(systemctl_active=["firewalld.service"], ufw_active=True,
                      firewall_interfaces={"eth0": "work"},
                      firewall_zones={"work": {"rich_rules": [rich]}, "public": {"rich_rules": [rich]}},
                      ufw_rules=[ufw_rule])
        items = [{"firewall": "firewalld", "zone": "work", "rule": rich},
                 {"firewall": "ufw", "rule": ufw_rule}]
        changed = host_firewall.take_back(items)
        self.assertEqual(len(changed), 2)
        state = self.state("firewall")["permanent"]
        self.assertEqual(state["work"]["rich_rules"], [])
        self.assertEqual(state["public"]["rich_rules"], [rich])
        self.assertEqual(self.state("ufw")["rules"], [])
        self.assertEqual(self.calls("nft"), [])

    def test_noted_firewalld_rules_are_taken_back_offline_when_it_is_not_running(self):
        rich = firewall.ssh_rules(NETWORK)[0][0]
        self.scenario(firewall_down=True, firewall_zone="work", firewall_rules=[rich])
        changed = host_firewall.take_back([{"firewall": "firewalld", "zone": "work", "rule": rich}])
        self.assertEqual(len(changed), 1)
        state = self.state("firewall")
        self.assertEqual(state["permanent"]["work"]["rich_rules"], [])
        self.assertEqual(state["runtime"]["work"]["rich_rules"], [rich])
        self.assertEqual(self.calls("firewall-cmd"), [])
        self.assertIn(["--zone=work", f"--remove-rich-rule={rich}"],
                      [r["argv"] for r in self.calls("firewall-offline-cmd")])

    def test_legacy_noted_rules_are_taken_back_from_the_default_zone(self):
        rich = firewall.ssh_rules(NETWORK)[0][0]
        self.scenario(systemctl_active=["firewalld.service"], firewall_zone="work", firewall_rules=[rich])
        self.write_noted_raw([rich])
        noted = host_firewall.read_noted()
        host_firewall.take_back(noted["openings"])
        self.assertEqual(self.state("firewall")["permanent"]["work"]["rich_rules"], [])

    def test_ufw_rules_are_taken_back_even_after_ufw_became_inactive(self):
        rule = "allow from 192.0.2.0/24 to any port 2201:2454 proto tcp comment 'Agent Box SSH ports'"
        self.scenario(ufw_active=False, ufw_rules=[rule])
        self.assertEqual(len(host_firewall.take_back([{"firewall": "ufw", "rule": rule}])), 1)
        self.assertEqual(self.state("ufw")["rules"], [])
        self.assertEqual([r["argv"][:2] for r in self.calls("ufw")], [["delete", "allow"]])
        # a rule that is gone already is not reported as taken back (ufw says so with exit 0)
        self.assertEqual(host_firewall.take_back([{"firewall": "ufw", "rule": rule}]), [])

    def test_take_back_does_not_depend_on_current_unknown_detection(self):
        rule = "allow in on abox-+ to any port 53 proto udp comment 'Agent Box VM ports'"
        self.scenario(ufw_active=True, nft_ruleset=drop_table(name="external"), ufw_rules=[rule])
        self.assertEqual(host_firewall.detect()["state"], "unknown")
        self.clear_calls()
        self.assertEqual(len(host_firewall.take_back([{"firewall": "ufw", "rule": rule}])), 1)
        self.assertEqual(self.calls("nft"), [])

    def test_invalid_take_back_entries_are_ignored(self):
        self.clear_calls()
        self.assertEqual(host_firewall.take_back([None, {}, {"firewall": "other", "rule": "x"},
                                                  {"firewall": "ufw", "rule": "bad '"}]), [])
        self.assertEqual(self.calls(), [])



class BuildPortsTest(AdapterTest):
    """The build network's openings (#316): ufw lets the bridge's DHCP and DNS in and forwards
    from it; the build network's own chains still decide what a build VM reaches."""

    def planned(self, found):
        return host_firewall.plan_build_ports("aboxbuild", found=found)

    def test_ufw_gets_the_build_networks_dhcp_dns_and_route_openings(self):
        found = self.detected(ufw_active=True)
        planned = self.planned(found)
        self.assertEqual([shlex.split(i["rule"]) for i in planned], [
            ["allow", "in", "on", "aboxbuild", "to", "any", "port", "67", "proto", "udp",
             "comment", "Agent Box build network"],
            ["allow", "in", "on", "aboxbuild", "to", "any", "port", "53", "proto", "udp",
             "comment", "Agent Box build network"],
            ["allow", "in", "on", "aboxbuild", "to", "any", "port", "53", "proto", "tcp",
             "comment", "Agent Box build network"],
            ["route", "allow", "in", "on", "aboxbuild", "comment", "Agent Box build network"],
        ])
        changed = host_firewall.build_ports("aboxbuild", found=found)
        self.assertEqual(len(changed), 4)
        self.assertEqual(self.state("ufw")["rules"], [i["rule"] for i in planned])
        # noted before applying, so a later run can take them back
        self.assertEqual(host_firewall.read_noted()["openings"], planned)
        # the status lists them, the route rule too: telling ufw again changes nothing
        self.clear_calls()
        self.assertEqual(host_firewall.build_ports("aboxbuild", found=found), [])
        self.assertEqual([c["argv"] for c in self.calls("ufw") if c["argv"][:1] in (["allow"], ["route"])], [])

    def test_inactive_or_absent_ufw_gets_no_build_opening(self):
        found = self.detected(ufw_active=False)
        self.assertEqual(self.planned(found), [])
        self.assertEqual(host_firewall.build_ports("aboxbuild", found=found), [])
        self.assertEqual(self.calls("ufw"), [])
        self.assertFalse(os.path.exists(self.noted))
        absent = {"state": "none", "firewalls": [], "firewalld_offline": False, "problems": []}
        self.assertEqual(self.planned(absent), [])
        self.assertEqual(host_firewall.build_ports("aboxbuild", found=absent), [])
        self.assertEqual(self.calls("ufw"), [])

    def test_firewalld_alone_is_not_told_about_the_build_network(self):
        found = self.detected(systemctl_active=["firewalld.service"])
        self.assertEqual(self.planned(found), [])
        self.assertEqual(host_firewall.build_ports("aboxbuild", found=found), [])
        self.assertEqual([c["argv"] for c in self.calls("firewall-cmd")
                          if c["argv"][0].startswith(("--add", "--remove"))], [])

    def test_take_back_removes_only_the_build_openings_and_keeps_the_host_setups(self):
        found = self.detected(ufw_active=True)
        home = host_firewall.plan_ssh_ports(NETWORK, found=found)
        build = self.planned(found)
        host_firewall.note(setups=[NETWORK], openings=home + build)
        host_firewall.apply(home + build, found=found)
        self.clear_calls()
        changed = host_firewall.take_back_build()
        self.assertEqual(len(changed), len(build))
        # as ufw(8) writes them: `ufw delete allow ...`, but `ufw route delete allow ...`
        self.assertEqual([c["argv"][:3] for c in self.calls("ufw")],
                         [["delete", "allow", "in"]] * 3 + [["route", "delete", "allow"]])
        self.assertEqual(self.state("ufw")["rules"], [i["rule"] for i in home])
        noted = host_firewall.read_noted()
        self.assertEqual(noted["setups"], [NETWORK])
        self.assertEqual(noted["openings"], home)
        # nothing noted any more: nothing is removed
        self.assertEqual(host_firewall.take_back_build(), [])

    def test_missing_names_the_build_openings_only_with_its_bridge(self):
        found = self.detected(ufw_active=True)
        self.assertEqual(len(host_firewall.missing(NETWORK, found=found)), 6 + 3)
        self.assertEqual(len(host_firewall.missing(NETWORK, found=found, bridge="aboxbuild")), 6 + 3 + 4)
        host_firewall.vm_ports(found=found)
        host_firewall.home_network(NETWORK, found=found)
        host_firewall.build_ports("aboxbuild", found=found)
        self.assertEqual(host_firewall.missing(NETWORK, found=found, bridge="aboxbuild"), [])


class WarningCacheTest(AdapterTest):
    """agentbox watch asks for the warnings every few seconds: the Host firewall is asked again
    only after maintenance.FIREWALL_WARNINGS_FOR, or at once when the Host setup changed."""

    def setUp(self):
        super().setUp()
        from agentbox import maintenance
        self.maintenance = maintenance
        patch = mock.patch.object(maintenance, "_firewall_warnings", None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_firewall_is_asked_again_only_after_a_while_or_for_another_host_setup(self):
        self.scenario(systemctl_active=["firewalld.service"])
        said = self.maintenance._host_firewall_warnings(NETWORK)
        self.assertEqual([w["code"] for w in said], ["host_firewall_not_told"])
        self.clear_calls()
        self.assertEqual(self.maintenance._host_firewall_warnings(NETWORK), said)
        self.assertEqual(self.calls(), [])
        other = {**NETWORK, "home_network": "198.51.100.0/24"}
        self.maintenance._host_firewall_warnings(other)
        self.assertTrue(self.calls())
        self.clear_calls()
        with mock.patch.object(self.maintenance, "FIREWALL_WARNINGS_FOR", 0):
            self.maintenance._host_firewall_warnings(other)
        self.assertTrue(self.calls())


if __name__ == "__main__":
    unittest.main()
