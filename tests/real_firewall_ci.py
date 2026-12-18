#!/usr/bin/env python3
"""Exercise Network mode's two firewall layers with real packets in GitHub CI.

This is deliberately not a unittest and is never run by the normal test suite. It needs root,
changes the active firewall and creates network namespaces. Both GitHub's CI variables and the
explicit AGENTBOX_REAL_FIREWALL_CI opt-in are required before any production or system command.

Ubuntu cannot run the Fedora/libvirt-specific `agentbox setup`. This harness therefore uses the
production `generate.port_rules` and Host firewall Adapter APIs directly, with simple TCP listeners
standing in for the Control Room, Orca and SSH forwarders. It still uses the real firewalld/ufw,
real nftables and real packets; it does not replace those parts with fakes.
"""
import ipaddress
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPT_IN = "allow-root-network-mutations"
PORTS = {"Control Room": 18880, "Orca": 6801, "SSH": 2201}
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


def run(args, *, check=True, timeout=120):
    print("+ " + shlex.join(str(a) for a in args), flush=True)
    return subprocess.run([str(a) for a in args], check=check, timeout=timeout)


class SignalStop(BaseException):
    def __init__(self, signum):
        self.signum = signum
        super().__init__(f"signal {signum}")


class Listener:
    """One dual-stack TCP listener; a fixed answer distinguishes it from any other service."""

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
    def __init__(self, firewall):
        self.firewall = firewall
        # Linux interface names are limited to 15 bytes. All names and addresses are unique to
        # this run, so cleanup never targets a pre-existing namespace, link or network.
        self.tag = (f"{os.getpid():x}" + secrets.token_hex(4))[:10]
        self.namespaces = {side: f"abfw-{side}-{self.tag}" for side in ("home", "outside")}
        self.links = {side: f"fw{side[0]}{self.tag}" for side in ("home", "outside")}
        self.peers = {side: f"fw{side[0]}p{self.tag}" for side in ("home", "outside")}
        second = 64 + secrets.randbelow(192)
        third = secrets.randbelow(256)
        other = (third + 1 + secrets.randbelow(255)) % 256
        self.ipv4 = {
            "home": ipaddress.IPv4Network(f"10.{second}.{third}.0/24"),
            "outside": ipaddress.IPv4Network(f"10.{second}.{other}.0/24"),
        }
        global_id = secrets.token_hex(5)
        prefix = f"fd{global_id[:2]}:{global_id[2:6]}:{global_id[6:10]}"
        self.ipv6 = {
            side: ipaddress.IPv6Network(f"{prefix}:{index}::/64")
            for side, index in (("home", 1), ("outside", 2))
        }
        self.listeners = []

    def configure_firewall(self):
        if self.firewall == "firewalld":
            if shutil.which("ufw"):
                run(["ufw", "--force", "disable"], check=False)
            run(["systemctl", "unmask", "firewalld.service"], check=False)
            run(["systemctl", "enable", "--now", "firewalld.service"])
            run(["firewall-cmd", "--state"])
        else:
            if shutil.which("firewall-cmd"):
                # An enabled but stopped firewalld is also an Adapter target. Leave no second
                # firewall for the ufw matrix leg to configure.
                run(["systemctl", "disable", "--now", "firewalld.service"], check=False)
            # Ubuntu defaults to IPV6=yes. Set it explicitly because the Host-firewall-only
            # phase must reject outside IPv6 too, not silently omit IPv6 rules.
            defaults = "/etc/default/ufw"
            with open(defaults) as file:
                lines = file.read().splitlines()
            replaced = False
            for index, line in enumerate(lines):
                if line.startswith("IPV6="):
                    lines[index], replaced = "IPV6=yes", True
            if not replaced:
                lines.append("IPV6=yes")
            with open(defaults, "w") as file:
                file.write("\n".join(lines) + "\n")
            run(["ufw", "--force", "reset"])
            run(["ufw", "default", "deny", "incoming"])
            run(["ufw", "default", "allow", "outgoing"])
            run(["ufw", "--force", "enable"])

    def make_namespaces(self):
        for side in ("home", "outside"):
            namespace = self.namespaces[side]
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

    def host_setup(self):
        return {"mode": "network", "bind": str(self.ipv4["home"][1]),
                "web_port": PORTS["Control Room"], "home_network": str(self.ipv4["home"]),
                "cert_name": None, "owner_user": None}

    def load_production_rules(self, directory):
        # Imported only after the safety guard. This direct API call is the CI equivalent of
        # setup's Network mode, without requiring Fedora, libvirt or a Host installation.
        if REPO not in sys.path:
            sys.path.insert(0, REPO)
        from agentbox import generate, host_firewall

        setup = self.host_setup()
        # The recorded CI setup is the only one: there are no pending note-and-take-back setups.
        rules = generate.port_rules(setup, noted=())
        path = os.path.join(directory, "ports.nft")
        with open(path, "w") as file:
            file.write(rules)
        run(["nft", "-f", path])
        run(["nft", "list", "table", "inet", "agentbox_ports"])
        # Own rules come first. The Adapter then opens only the home network in the real Host
        # firewall. Calling ssh_ports as regenerate does is idempotent with home_network.
        host_firewall.home_network(setup)
        host_firewall.ssh_ports(setup)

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

    def verify(self, phase):
        for name, port in PORTS.items():
            # Loopback is the one IPv6 location accepted by design. It is also a positive control
            # for the dual-stack listener before checking outside IPv6 rejection.
            self.probe(None, "::1", socket.AF_INET6, port, True, f"{phase}: {name} IPv6 loopback")
            self.probe(self.namespaces["home"], str(self.ipv4["home"][1]), socket.AF_INET,
                       port, True, f"{phase}: {name} IPv4 home")
            self.probe(self.namespaces["outside"], str(self.ipv4["outside"][1]), socket.AF_INET,
                       port, False, f"{phase}: {name} IPv4 outside")
            # The home network is IPv4: over IPv6 these ports are only on loopback, so both
            # namespaces are rejected, but both are exercised in each phase.
            self.probe(self.namespaces["home"], str(self.ipv6["home"][1]), socket.AF_INET6,
                       port, False, f"{phase}: {name} IPv6 home")
            self.probe(self.namespaces["outside"], str(self.ipv6["outside"][1]), socket.AF_INET6,
                       port, False, f"{phase}: {name} IPv6 outside")

    def exercise(self):
        self.configure_firewall()
        self.make_namespaces()
        with tempfile.TemporaryDirectory(prefix="agentbox-real-firewall-ci-") as directory:
            self.load_production_rules(directory)
        for name, port in PORTS.items():
            # Wildcard listeners, including the Control Room stand-in, make every outside
            # rejection a firewall result rather than an artifact of a bind-address mismatch.
            self.listeners.append(Listener(name, port))
        self.verify("Own table and Host firewall")
        # The actual agentbox-ports.service intentionally has no ExecStop: systemctl stop leaves
        # its table loaded. This direct-API harness does not install that unit, so explicitly
        # delete the table in this disposable CI runner to simulate the stopped/missing Own-table
        # layer. Do not mistake a service stop alone for this second phase.
        run(["nft", "delete", "table", "inet", "agentbox_ports"])
        self.verify("Host firewall alone (Own table removed)")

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
    firewall = os.environ.get("AGENTBOX_CI_FIREWALL")
    if firewall not in ("firewalld", "ufw"):
        raise SystemExit("AGENTBOX_CI_FIREWALL must be firewalld or ufw")
    for tool in ("ip", "nft", "systemctl", firewall):
        if not shutil.which(tool):
            raise SystemExit(f"required CI tool is missing: {tool}")
    return firewall


def main():
    firewall = guard()
    harness = Harness(firewall)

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
    print(f"real {firewall} passed both firewall-layer packet phases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
