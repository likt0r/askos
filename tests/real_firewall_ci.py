#!/usr/bin/env python3
"""Exercise Network mode's two firewall layers with real packets in GitHub CI.

This is deliberately not a unittest and is never run by the normal test suite. It needs root,
changes the active firewall, installs a unit and creates network namespaces. Both GitHub's CI
variables and the explicit AGENTBOX_REAL_FIREWALL_CI opt-in are required before any production
or system command.

Ubuntu cannot run the Fedora/libvirt-specific `agentbox setup`. This harness therefore calls the
production code setup and regenerate call for the two layers: `generate.load_port_rules` writes
/etc/agentbox/ports.nft and loads it through the shipped agentbox-ports.service under the real
systemd, and the Host firewall Adapter (`host_firewall`) detects and tells the real firewalld or
ufw. Simple TCP listeners stand in for the Control Room, Orca and SSH forwarders. Real packets
come from a home-network and an outside network namespace, over IPv4 and IPv6.

AGENTBOX_CI_FIREWALL names the leg: `none` (no Host firewall: the Own table is the only layer),
`firewalld` (running) or `ufw` (active). Each leg runs twice: with the Own table, then with it
stopped and removed, which shows what the Host firewall alone still keeps out.
"""
import ipaddress
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPT_IN = "allow-root-network-mutations"
LEGS = ("none", "firewalld", "ufw")
PORTS = {"Control Room": 18880, "Orca": 6801, "SSH": 2201}
UNIT = "agentbox-ports.service"
ANSWER = b"agentbox-real-firewall-ci\n"
PROBE = r"""
import errno
import socket
import sys

family, address, port = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
try:
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect((address, port))
        answer = sock.recv(128)
    if answer != b"agentbox-real-firewall-ci\n":
        print(f"wrong listener response: {answer!r}", file=sys.stderr)
        sys.exit(3)
except (ConnectionRefusedError, TimeoutError):
    sys.exit(10)
except OSError as error:
    # nft/firewalld rejects can be reported as ICMP host/admin errors; ufw drops time out.
    if error.errno in (errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.EACCES):
        sys.exit(10)
    print(f"unexpected probe error: {error}", file=sys.stderr)
    sys.exit(2)
"""


def run(args, *, check=True, timeout=120, capture=False):
    print("+ " + shlex.join(str(a) for a in args), flush=True)
    result = subprocess.run([str(a) for a in args], check=check, timeout=timeout,
                            capture_output=capture, text=True)
    if capture:
        print(result.stdout + result.stderr, end="", flush=True)
    return result


def expect(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"ok {message}", flush=True)


class SignalStop(BaseException):
    def __init__(self, signum):
        self.signum = signum
        super().__init__(f"signal {signum}")


class Listener:
    """One dual-stack TCP listener on every address; a fixed answer tells it from any other."""

    def __init__(self, name, port):
        self.name = name
        self.port = port
        self.socket = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        self.socket.bind(("::", port))
        self.socket.listen()
        self.thread = threading.Thread(target=self.serve, name=f"listener-{port}", daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return             # closed during cleanup
            with connection:
                try:
                    connection.sendall(ANSWER)
                except OSError:
                    pass

    def close(self):
        self.socket.close()


class Harness:
    def __init__(self, leg):
        self.leg = leg
        # Linux interface names are limited to 15 bytes. All names and addresses are unique to
        # this run, so cleanup never targets a pre-existing namespace, link or network.
        self.tag = (f"{os.getpid():x}" + secrets.token_hex(4))[:10]
        sides = ("home", "outside", "vm")
        self.namespaces = {side: f"abfw-{side}-{self.tag}" for side in sides}
        # the VM side's Host link is named like a VM network's bridge (registry.bridge: abox-*)
        self.links = {"home": f"fwh{self.tag}", "outside": f"fwo{self.tag}", "vm": f"abox-{self.tag}"}
        self.peers = {side: f"fw{side[0]}p{self.tag}" for side in sides}
        second = 64 + secrets.randbelow(192)
        thirds = secrets.SystemRandom().sample(range(256), len(sides))
        self.ipv4 = {side: ipaddress.IPv4Network(f"10.{second}.{third}.0/24")
                     for side, third in zip(sides, thirds)}
        global_id = secrets.token_hex(5)
        prefix = f"fd{global_id[:2]}:{global_id[2:6]}:{global_id[6:10]}"
        self.ipv6 = {side: ipaddress.IPv6Network(f"{prefix}:{index}::/64")
                     for index, side in enumerate(sides, 1)}
        self.listeners = []

    # --- the Host as the leg wants it --------------------------------------------------

    def configure_firewall(self):
        if self.leg != "firewalld":
            run(["systemctl", "disable", "--now", "firewalld.service"], check=False)
        if self.leg != "ufw":
            run(["ufw", "--force", "disable"], check=False)
        if self.leg == "firewalld":
            run(["systemctl", "unmask", "firewalld.service"], check=False)
            run(["systemctl", "enable", "--now", "firewalld.service"])
            run(["firewall-cmd", "--state"])
            # Fedora's libvirt ships the zone libvirt, which holds the VM bridges; Ubuntu's
            # runner has no libvirt, so the zone is made as that package makes it.
            zones = run(["firewall-cmd", "--permanent", "--get-zones"], capture=True).stdout.split()
            if "libvirt" not in zones:
                run(["firewall-cmd", "--permanent", "--new-zone=libvirt"])
                run(["firewall-cmd", "--reload"])
        elif self.leg == "ufw":
            # Ubuntu defaults to IPV6=yes. Set it explicitly because the Host-firewall-only
            # phase must reject outside IPv6 too, not silently omit IPv6 rules.
            defaults = "/etc/default/ufw"
            with open(defaults) as file:
                lines = file.read().splitlines()
            lines = [line for line in lines if not line.startswith("IPV6=")] + ["IPV6=yes"]
            with open(defaults, "w") as file:
                file.write("\n".join(lines) + "\n")
            run(["ufw", "--force", "reset"])
            run(["ufw", "default", "deny", "incoming"])
            run(["ufw", "default", "allow", "outgoing"])
            run(["ufw", "--force", "enable"])

    def make_namespaces(self):
        for side, namespace in self.namespaces.items():
            host_link, peer = self.links[side], self.peers[side]
            run(["ip", "netns", "add", namespace])
            run(["ip", "link", "add", host_link, "type", "veth", "peer", "name", peer])
            run(["ip", "link", "set", peer, "netns", namespace])
            run(["ip", "link", "set", host_link, "up"])
            run(["ip", "-n", namespace, "link", "set", "lo", "up"])
            run(["ip", "-n", namespace, "link", "set", peer, "up"])
            run(["ip", "addr", "add", f"{self.ipv4[side][1]}/{self.ipv4[side].prefixlen}",
                 "dev", host_link])
            run(["ip", "-6", "addr", "add", f"{self.ipv6[side][1]}/{self.ipv6[side].prefixlen}",
                 "dev", host_link, "nodad"])
            run(["ip", "-n", namespace, "addr", "add",
                 f"{self.ipv4[side][2]}/{self.ipv4[side].prefixlen}", "dev", peer])
            run(["ip", "-n", namespace, "-6", "addr", "add",
                 f"{self.ipv6[side][2]}/{self.ipv6[side].prefixlen}", "dev", peer, "nodad"])

    def install_unit(self):
        """The unit the package ships, where systemd finds a local one."""
        source = os.path.join(REPO, "rpm", "units", UNIT)
        shutil.copyfile(source, os.path.join("/etc/systemd/system", UNIT))
        run(["systemd-analyze", "verify", os.path.join("/etc/systemd/system", UNIT)])
        run(["systemctl", "daemon-reload"])
        os.makedirs("/etc/agentbox", mode=0o755, exist_ok=True)

    def host_setup(self):
        return {"mode": "network", "bind": str(self.ipv4["home"][1]),
                "web_port": PORTS["Control Room"], "home_network": str(self.ipv4["home"]),
                "cert_name": None, "owner_user": None}

    # --- the two layers, through the production code ---------------------------------

    def load_both_layers(self):
        # Imported only after the safety guard.
        if REPO not in sys.path:
            sys.path.insert(0, REPO)
        from agentbox import build_vm_run, generate, host_firewall
        self.generate, self.host_firewall = generate, host_firewall
        self.bridge = build_vm_run.BRIDGE
        setup = self.host_setup()

        found = host_firewall.detect()
        print(json.dumps(found), flush=True)
        print("Host firewall: " + host_firewall.describe_detection(found), flush=True)
        expect(found["problems"] == [] and found["state"] == self.leg,
               f"detect() finds the Host firewall as {self.leg}")
        self.found = found

        # as setup and regenerate do: the Own table first (start, then the reload path), then
        # the Adapter's openings
        expect(generate.load_port_rules(setup, noted=()) is True,
               "load_port_rules writes ports.nft and starts agentbox-ports.service")
        expect(generate.load_port_rules(setup, noted=()) is False,
               "load_port_rules loads the unchanged file again through ExecReload")
        expect(run(["systemctl", "is-active", UNIT], check=False).returncode == 0, f"{UNIT} is active")
        listing = run(["nft", "list", "table", "inet", "agentbox_ports"], capture_output=True).stdout
        with open(generate.PORT_RULES) as file:
            written = file.read()
        problem = generate.port_rules_problem(written, listing)
        expect(problem is None, f"the kernel's table is what ports.nft says to the warning's check ({problem})")

        said = (host_firewall.vm_ports(found=found) + host_firewall.home_network(setup, found=found)
                + host_firewall.ssh_ports(setup, found=found)
                + host_firewall.build_ports(self.bridge, found=found))
        print("\n".join(said), flush=True)
        expect(bool(said) == (self.leg != "none"), "the Adapter tells an active firewall, and nothing else")
        again = (host_firewall.vm_ports(found=found) + host_firewall.home_network(setup, found=found)
                 + host_firewall.ssh_ports(setup, found=found)
                 + host_firewall.build_ports(self.bridge, found=found))
        expect(again == [], f"telling the firewall again changes nothing ({again})")
        lacking = host_firewall.missing(setup, found=found, bridge=self.bridge)
        expect(lacking == [], f"missing() finds every opening in the running firewall ({lacking})")
        self.planned = (host_firewall.plan_vm_ports(found=found)
                        + host_firewall.plan_home_network(setup, found=found)
                        + host_firewall.plan_build_ports(self.bridge, found=found))

    def take_back(self):
        """What setup's last step does with noted openings, against the real firewall."""
        removed = self.host_firewall.take_back(self.planned)
        print("\n".join(removed), flush=True)
        lacking = self.host_firewall.missing(self.host_setup(), found=self.found, bridge=self.bridge)
        key = lambda items: sorted(json.dumps(i, sort_keys=True) for i in items)     # noqa: E731
        expect(key(lacking) == key(self.planned),
               f"take_back removes every noted opening from the running firewall ({len(self.planned)})")

    # --- packets --------------------------------------------------------------------

    def probe(self, namespace, address, family, port, expected, label):
        command = [sys.executable, "-c", PROBE, str(family), str(address), str(port)]
        if namespace:
            command = ["ip", "netns", "exec", namespace, *command]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=7)
        except subprocess.TimeoutExpired as error:
            raise AssertionError(f"{label}: probe did not finish") from error
        wanted = 0 if expected else 10
        if result.returncode != wanted:
            outcome = "accept" if expected else "reject"
            raise AssertionError(
                f"{label}: expected {outcome}, probe exited {result.returncode}: "
                f"{result.stdout}{result.stderr}")
        print(f"ok {label}: {'accepted' if expected else 'rejected'}", flush=True)

    def paths_work(self):
        """ICMP echo reaches the Host from each namespace over both families (no firewall here
        stops it), so a rejected port below is the firewall's doing, not a missing route."""
        for side in ("home", "outside"):
            for flag, network in (("-4", self.ipv4), ("-6", self.ipv6)):
                run(["ip", "netns", "exec", self.namespaces[side], "ping", flag, "-c", "1", "-W", "3",
                     str(network[side][1])])

    def verify(self, phase, own_table):
        # with no layer left at all, everything that listens answers
        open_to_all = self.leg == "none" and not own_table
        for name, port in PORTS.items():
            # Loopback is the one IPv6 location accepted by design, and the positive control
            # for the dual-stack listener.
            self.probe(None, "::1", socket.AF_INET6, port, True, f"{phase}: {name} IPv6 loopback")
            self.probe(self.namespaces["home"], self.ipv4["home"][1], socket.AF_INET,
                       port, True, f"{phase}: {name} IPv4 home")
            self.probe(self.namespaces["outside"], self.ipv4["outside"][1], socket.AF_INET,
                       port, open_to_all, f"{phase}: {name} IPv4 outside")
            # The home network is IPv4: over IPv6 these ports are only on loopback.
            self.probe(self.namespaces["home"], self.ipv6["home"][1], socket.AF_INET6,
                       port, open_to_all, f"{phase}: {name} IPv6 home")
            self.probe(self.namespaces["outside"], self.ipv6["outside"][1], socket.AF_INET6,
                       port, open_to_all, f"{phase}: {name} IPv6 outside")
            if self.leg == "none":
                # The Own table leaves a VM network's traffic to agentbox_vm (not loaded here),
                # so with no Host firewall nothing rejects it: it is returned, not rejected.
                self.probe(self.namespaces["vm"], self.ipv4["vm"][1], socket.AF_INET,
                           port, True, f"{phase}: {name} IPv4 from a VM bridge (abox-*)")

    def exercise(self):
        self.configure_firewall()
        self.make_namespaces()
        self.install_unit()
        self.load_both_layers()
        for name, port in PORTS.items():
            # Wildcard listeners, including the Control Room stand-in, make every outside
            # rejection a firewall result rather than an artifact of a bind-address mismatch.
            self.listeners.append(Listener(name, port))
        self.paths_work()
        self.verify("Own table and Host firewall", own_table=True)
        # The unit has no ExecStop: a stop leaves the table in the kernel.
        run(["systemctl", "stop", UNIT])
        expect(run(["nft", "list", "table", "inet", "agentbox_ports"], check=False).returncode == 0,
               f"stopping {UNIT} leaves the Own table loaded")
        # A table gone for another reason (nftables.service's flush, for instance):
        run(["nft", "delete", "table", "inet", "agentbox_ports"])
        self.verify("Host firewall alone (Own table removed)", own_table=False)
        self.take_back()

    def cleanup(self):
        for listener in self.listeners:
            listener.close()
        # These commands are best-effort and idempotent. SIGINT/SIGTERM and ordinary exceptions
        # all reach here; SIGKILL cannot be trapped, but the GitHub runner itself is disposable.
        commands = [["nft", "delete", "table", "inet", "agentbox_ports"]]
        commands += [["ip", "netns", "delete", namespace] for namespace in self.namespaces.values()]
        commands += [["ip", "link", "delete", link] for link in self.links.values()]
        for command in commands:
            try:
                subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False, timeout=15)
            except (OSError, subprocess.TimeoutExpired) as error:
                print(f"cleanup: {shlex.join(command)}: {error}", file=sys.stderr)


def guard():
    if os.environ.get("CI") != "true" or os.environ.get("GITHUB_ACTIONS") != "true" or \
            os.environ.get("AGENTBOX_REAL_FIREWALL_CI") != OPT_IN:
        raise SystemExit("refusing to run: real firewall CI needs GitHub CI and the explicit opt-in")
    if os.geteuid() != 0:
        raise SystemExit("refusing to run: the CI harness must be started as root by the workflow")
    if not os.path.isdir("/run/systemd/system"):
        raise SystemExit("refusing to run: the real firewall CI needs systemd")
    leg = os.environ.get("AGENTBOX_CI_FIREWALL")
    if leg not in LEGS:
        raise SystemExit(f"AGENTBOX_CI_FIREWALL must be one of {', '.join(LEGS)}")
    for tool in ("ip", "nft", "ping", "systemctl", "systemd-analyze", "firewall-cmd", "ufw"):
        if not shutil.which(tool):
            raise SystemExit(f"required CI tool is missing: {tool}")
    return leg


def main():
    leg = guard()
    harness = Harness(leg)

    def interrupted(number, _frame):
        raise SignalStop(number)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, interrupted)
        harness.exercise()
    except SignalStop as stop:
        print(f"interrupted by signal {stop.signum}; cleaning up", file=sys.stderr)
        return 128 + stop.signum
    finally:
        harness.cleanup()
    print(f"real firewall leg {leg} passed both firewall-layer packet phases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
