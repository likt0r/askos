"""The registry put to work: the Host configuration of every VM generated from it.

`agentbox regenerate` writes per VM the libvirt network, the sockets and services of
the proxy, the token service and its Anthropic route, the Orca port forwarder, the SSH port
forwarder while the VM has SSH access, the Data disk, the Claude placeholder (made once) and
an empty Claude token file, the file of its VM variables (vmenv.py), the file of its secrets (never
from the record: it holds their values, the record only their names), the file of its SSH access
with the SSH host key it makes once (sshkeys.py), the Observer directory and the
libvirt domain (through virt-install, ADR 0004);
for all VMs together the nftables rules of the VM networks, the Own table of Host-access
ports and the storage pool of their disks, and the journald
namespace of Activity with its retention, the timer of the Maintenance window (maintenance
time; maintenance.py) and of the Feeds (feed interval) with the Feeds service (young-domain
days), the unit of the Builds and the services of the version check (versions.py), all from
the Settings. It loads the Own table on every run and tells the Host firewall through the
Adapter before any socket moves (host_firewall.py), so an update needs no setup for them.
Running it again changes nothing unless a record or the retention changed; the mandatory
table load is not a change. What was written but not applied when a run failed (VM network
rules, units) is applied by the next run.
"""
import base64
import collections
import ipaddress
import os
import re
import stat
import sys

from . import activity, build_vm_run, firewall, footprint, host_firewall, hostsetup, paths, programs, registry, settings, sshkeys
from . import domain_args, host_units, hostfacts, state_files
from . import states, versions, virsh, vmenv
from .commands import Result, declare
from .errors import Fail, die
from .registry import bridge, dom, guest_ip, host_ip, mac

MAX_VCPUS = 24      # a VM gets as many vCPUs as the Host has, but at most this many
VM_RULES = os.path.join(paths.CONF, "vm-input.nft")     # host_units.VMNET loads them (enabled by agentbox setup)
PORT_RULES = os.path.join(paths.CONF, "ports.nft")      # host_units.PORTS loads them before any port socket
# More for the Anthropic route's unit: its process holds every VM's Claude token (ADR 0023), and
# needs only its inherited connection, files, the journal and TCP to api.anthropic.com (glibc's
# resolver may use AF_UNIX and AF_NETLINK). MemoryDenyWriteExecute stays out: not every Python
# build runs with it.
CLAUDE_HARDENING = ("CapabilityBoundingSet=\nAmbientCapabilities=\n"
                    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK\n"
                    "ProtectKernelTunables=yes\nProtectKernelModules=yes\nProtectKernelLogs=yes\n"
                    "ProtectControlGroups=yes\nRestrictNamespaces=yes\nLockPersonality=yes\nRestrictRealtime=yes\n"
                    "SystemCallFilter=@system-service\nSystemCallArchitectures=native\n")
POOL = "agentbox-vms"
JOURNALD = f"systemd-journald@{activity.NAMESPACE}"     # journald instance of the Activity namespace
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SAID = {"network": "network created or started", "units": "units written",
        "sockets": "changed sockets restarted on their new addresses",
        "network-redefined": "network brought to the current definition",
        "network-redefined-running": "network brought to the current definition and restarted; the running "
                                     "VM has no network until its next Restart (libvirt does not reconnect "
                                     "a running VM to a restarted network)",
        "data-disk": "Data disk created", "claude": "Claude placeholder and token file created",
        "vm-env": "VM variables written (apply from the next start)",
        "vm-secrets": "secrets written (apply from the next start)",
        "ssh-host-key": "SSH host key made, SSH access written (applies from the next start)",
        "vm-ssh": "SSH access written (applies from the next start)",
        "observer": "directory for the Observer created",
        "domain": "VM defined again (applies from the next start)",
        "domain-postponed": "VM definition postponed, the VM is paused"}


# --- regenerate --------------------------------------------------------------

def nft_rules(records, home_network=None):
    """A VM network reaches only the Host's resolver, proxy and token service (GitHub on 9100, the
    Anthropic route on 9101) on it. Only DHCP
    is accepted before the address check (the VM asks before it has an address); everything
    else, the resolver's port 53 included, only to the Host's address on the VM's own network,
    so no other resolver on the Host (one on its LAN address) can be reached. What reaches the
    Host's address on another port is refused at once (a TCP reset, ICMP port unreachable for
    UDP), so a program fails without waiting for a timeout: every name resolves to that address.
    Other addresses, IPv6 and anything but TCP and UDP are dropped. A reject ends the packet like
    a drop, so firewalld's zone libvirt (a later hook) never sees it. Nothing is forwarded from
    or to a VM network (vm_forward): what a VM sends to another address is routed, so the input
    hook never sees it, and the drop comes before libvirt's own rules for an isolated network,
    which reject it, and before any Host firewall's.

    The build VMs' network (build_vm_run.rule_lines) has chains of its own: to the Host only
    DHCP and DNS, nothing forwarded to the home network (the Host setup's `home_network`), the
    VMs, other special-purpose ranges or over IPv6."""
    return "".join(line + "\n" for line in [
        "table inet agentbox_vm",
        "delete table inet agentbox_vm",
        "table inet agentbox_vm {",
        "  chain input {",
        "    type filter hook input priority -5; policy accept",
        '    iifname "abox-*" jump from_vm',
        build_vm_run.input_jump(),
        "  }",
        "  chain from_vm {",
        "    meta nfproto ipv6 drop",
        "    udp dport 67 accept",
        *(f'    iifname "{bridge(r)}" ip daddr != {host_ip(r)} drop' for r in records),
        "    ct state established,related accept",
        "    udp dport 53 accept",
        "    tcp dport { 53, 443, 9100, 9101 } accept",
        "    meta l4proto tcp reject with tcp reset",
        "    meta l4proto udp reject with icmp type port-unreachable",
        "    drop",
        "  }",
        "  chain vm_forward {",
        "    type filter hook forward priority -5; policy accept",
        '    iifname "abox-*" drop',
        '    oifname "abox-*" drop',
        "  }",
        *build_vm_run.rule_lines(home_network),
        "}",
    ])


def port_rules(recorded, noted=()):
    """The one atomic transaction for Agent Box's own table of Host-access ports.

    The recorded Host setup and every Network-mode setup still noted by setup contribute
    their own home network and Control Room port. VM and build bridges return to
    ``agentbox_vm``; loopback and established replies pass; IPv6 and every other source
    are rejected. With only Local-only setups there are no chains and so no port rules. A
    Network-mode setup whose port or network a file damaged still closes what it can: the
    Orca and SSH ports, and its port when that is a port, with no accept.
    """
    setups, web_ports, network_mode = [], set(), False
    for setup in (recorded, *tuple(noted)):
        if not isinstance(setup, dict) or setup.get("mode") != hostsetup.NETWORK:
            continue
        network_mode = True
        network, port = setup.get("home_network"), setup.get("web_port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            continue
        web_ports.add(port)
        try:        # only an IPv4 network goes into the nft text, never what else a file says
            network = str(ipaddress.IPv4Network(network, strict=True))
        except (TypeError, ValueError):
            continue
        if (network, port) not in setups:
            setups.append((network, port))
    lines = ["table inet agentbox_ports", "delete table inet agentbox_ports",
             "table inet agentbox_ports {"]
    if network_mode:
        jump_ports = [*(str(port) for port in sorted(web_ports)), firewall.ORCA_REJECT[0],
                      firewall.ORCA_REJECT[1], firewall.SSH_PORTS]
        lines += [
            "  chain input {",
            "    type filter hook input priority -5; policy accept",
            f"    tcp dport {{ {', '.join(jump_ports)} }} jump ports",
            "  }",
            "  chain ports {",
            '    iifname { "abox-*", "aboxbuild" } return',
            '    iifname "lo" accept',
            "    ct state established,related accept",
        ]
        for network, port in setups:
            lines.append(f"    ip saddr {network} tcp dport {{ {port}, {firewall.ORCA_ACCEPT}, "
                         f"{firewall.SSH_PORTS} }} accept")
        lines += ["    meta nfproto ipv6 reject", "    reject", "  }"]
    lines.append("}")
    return "".join(line + "\n" for line in lines)


def _port_table(text):
    """The chains of an agentbox_ports transaction or listing, in their written order."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    try:
        start = lines.index("table inet agentbox_ports {", 2 if lines[:2] == [
            "table inet agentbox_ports", "delete table inet agentbox_ports"] else 0)
    except ValueError:
        raise ValueError("table inet agentbox_ports is missing") from None
    chains, current = {}, None
    for line in lines[start + 1:]:
        if line == "}" and current is None:
            return chains
        if current is None:
            match = re.fullmatch(r"chain\s+(\S+)\s*\{", line)
            if match is None:
                raise ValueError(f"unexpected table line: {line}")
            current = match.group(1)
            chains[current] = []
        elif line == "}":
            current = None
        else:
            chains[current].append(line)
    raise ValueError("table inet agentbox_ports is not complete")


def _numeric_set(rule):
    match = re.search(r"\btcp dport\s*\{([^{}]*)\}", rule)
    if match is None:
        return None
    intervals = []
    for element in match.group(1).split(","):
        bounds = element.strip().split("-", 1)
        try:
            first = int(bounds[0])
            last = int(bounds[-1])
        except ValueError:
            raise ValueError(f"not a numeric TCP port set: {match.group(1)}") from None
        intervals.append((first, last))
    merged = []
    for first, last in sorted(intervals):
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
        else:
            merged.append((first, last))
    return rule[:match.start()] + repr(merged) + rule[match.end():]


def _same_port_rule(expected, found):
    def words(line):
        line = line.strip().removesuffix(";")
        return re.sub(r"\s+", " ", line)

    expected, found = words(expected), words(found)
    expected = re.sub(r"priority\s+(?:filter\s+)?-\s*5\b", "priority -5", expected)
    found = re.sub(r"priority\s+(?:filter\s+)?-\s*5\b", "priority -5", found)
    if expected == "meta nfproto ipv6 reject" and found == "reject with icmpv6 port-unreachable":
        return True
    try:
        expected_set, found_set = _numeric_set(expected), _numeric_set(found)
    except ValueError:
        return False
    if expected_set is None or found_set is None:
        return expected == found
    return expected_set == found_set


def port_rules_problem(expected, found):
    """None when a real ``nft list table`` has exactly the expected rules, else the difference.

    nft's cosmetic priority spelling, sorted/merged numeric TCP sets and canonical IPv6
    reject do not count as differences. Chain and rule order and every security decision do.
    """
    try:
        wanted, actual = _port_table(expected), _port_table(found)
    except ValueError as e:
        return str(e)
    if list(wanted) != list(actual):
        return f"chains differ: expected {list(wanted)}, found {list(actual)}"
    for name, rules in wanted.items():
        other = actual[name]
        if len(rules) != len(other):
            return f"chain {name}: expected {len(rules)} rules, found {len(other)}"
        for index, (one, two) in enumerate(zip(rules, other), 1):
            if not _same_port_rule(one, two):
                return f"chain {name}, rule {index}: expected {one!r}, found {two!r}"
    return None


def _dnsmasq_options(rec):
    return (f"address=/#/{host_ip(rec)}", "local=/#/", "no-hosts", "no-resolv")


def network_xml(rec, uuid=None):
    """Isolated: no forwarding, DHCP for the one VM only, and libvirt's dnsmasq as the VM's
    resolver, answering every name with the Host's address on this network (ADR 0014): the
    proxy there takes the real destination from the TLS handshake. Every other record type
    gets an empty answer (`local=/#/`), nothing comes from the Host's hosts file, and nothing
    is forwarded (`no-resolv`, which libvirt sets for an isolated network as well). `uuid` is the
    one of an existing network being redefined: libvirt refuses the same name with another."""
    uuid_line = f"  <uuid>{uuid}</uuid>\n" if uuid else ""
    options = "".join(f"    <dnsmasq:option value='{o}'/>\n" for o in _dnsmasq_options(rec))
    return f"""<network xmlns:dnsmasq='http://libvirt.org/schemas/network/dnsmasq/1.0'>
  <name>{dom(rec['name'])}</name>
{uuid_line}  <bridge name='{bridge(rec)}' stp='on' delay='0'/>
  <ip address='{host_ip(rec)}' netmask='255.255.255.0'>
    <dhcp>
      <range start='{guest_ip(rec)}' end='{guest_ip(rec)}'/>
      <host mac='{mac(rec)}' ip='{guest_ip(rec)}'/>
    </dhcp>
  </ip>
  <dnsmasq:options>
{options}  </dnsmasq:options>
</network>
"""


def journal_access(user):
    """Unit lines that let a service running as `user` connect its log stream to the
    Activity namespace, whose sockets only root and activity.JOURNAL_GROUP may write
    (the package's drop-in). The group is the primary group: systemd connects stdout and
    stderr with the unit's user and primary group, before it adds the
    SupplementaryGroups=, where the user's own group stays. Nothing while the group
    does not exist, because a unit naming it would not start."""
    if not activity.group_exists(activity.JOURNAL_GROUP):
        return ""
    return f"Group={activity.JOURNAL_GROUP}\nSupplementaryGroups={user}\n"


def units(rec):
    """systemd units of a VM by file name: proxy, token service and Anthropic route on the Host's
    address in the VM network, logging into the Activity namespace, the Orca port
    and, while the VM has SSH access, its SSH port (ADR 0020), both only on this Host in
    Local-only and on every address in Network mode, where every
    connection wakes the VM if needed, with the client's address as actor (socat:
    SELinux keeps systemd-socket-proxyd off the port). wake returns once Orca answers
    and sshd may start a moment later, so the SSH port tries port 22 for up to 10 seconds."""
    vm, host, port = rec["name"], host_ip(rec), rec["orca_port"]
    names = {kind: footprint.unit_name(vm, kind) for kind in footprint.UNIT_KINDS}
    setup = hostsetup.load()
    hardening = "NoNewPrivileges=yes\nProtectSystem=strict\nProtectHome=yes\nPrivateTmp=yes\n"
    return {
        names["proxy.socket"]: f"""[Unit]
Description=Allowlist proxy for VM {vm}

[Socket]
ListenStream={host}:443
FreeBind=yes

[Install]
WantedBy=sockets.target
""",
        names["proxy.service"]: f"""[Unit]
Description=Allowlist proxy for VM {vm}
Requires=agentbox-proxy-{vm}.socket

[Service]
ExecStart={paths.PROXY} {vm}
User={activity.PROXY_USER}
{journal_access(activity.PROXY_USER)}SyslogIdentifier=agentbox-proxy-{vm}
LogNamespace={activity.NAMESPACE}
{hardening}""",
        names["ghvm.socket"]: f"""[Unit]
Description=GitHub App tokens for VM {vm}

[Socket]
ListenStream={host}:9100
FreeBind=yes
Accept=yes
MaxConnections=16

[Install]
WantedBy=sockets.target
""",
        names["ghvm@.service"]: f"""[Unit]
Description=Issue a GitHub App token for VM {vm}

[Service]
ExecStart={paths.TOKEND} {vm}
User={activity.TOKEN_USER}
{journal_access(activity.TOKEN_USER)}StandardInput=socket
StandardOutput=socket
StandardError=journal
SyslogIdentifier=agentbox-gh-{vm}
LogNamespace={activity.NAMESPACE}
{hardening}""",
        # the route serves at most claude_route SLOTS (64) connections at once; the socket lets one
        # more in, which the route refuses so that Activity shows it (ADR 0023). Each connection is its
        # own instance with its own cgroup: a body of up to 32 MB is held (twice, while it is cut
        # into the request), so 256M each; the route is one thread, 8 tasks are ample
        names["claude.socket"]: f"""[Unit]
Description=Anthropic route for VM {vm}

[Socket]
ListenStream={host}:9101
FreeBind=yes
Accept=yes
MaxConnections=65

[Install]
WantedBy=sockets.target
""",
        names["claude@.service"]: f"""[Unit]
Description=Anthropic request of VM {vm}

[Service]
ExecStart={paths.CLAUDE_ROUTE} {vm}
User={activity.CLAUDE_USER}
{journal_access(activity.CLAUDE_USER)}StandardInput=socket
StandardOutput=socket
StandardError=journal
SyslogIdentifier=agentbox-claude-{vm}
LogNamespace={activity.NAMESPACE}
RuntimeDirectory=agentbox-claude/{vm}
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
MemoryMax=256M
TasksMax=8
CPUQuota=50%
{hardening}{CLAUDE_HARDENING}""",
        names["gui.socket"]: f"""[Unit]
Description=Orca access to VM {vm}
Requires={host_units.PORTS}
After={host_units.PORTS}

[Socket]
ListenStream={hostsetup.port_listen(setup, port)}
Accept=yes
MaxConnections=32

[Install]
WantedBy=sockets.target
""",
        names["gui@.service"]: f"""[Unit]
Description=Orca connection to VM {vm}

[Service]
ExecStartPre={paths.CLI} "--actor=Orca (${{REMOTE_ADDR}})" wake {vm}
ExecStart=/usr/bin/socat STDIO TCP:{guest_ip(rec)}:{port}
StandardInput=socket
StandardOutput=socket
StandardError=journal
TimeoutStartSec=180
""",
        **({names["ssh.socket"]: f"""[Unit]
Description=SSH access to VM {vm}
Requires={host_units.PORTS}
After={host_units.PORTS}

[Socket]
ListenStream={hostsetup.port_listen(setup, registry.ssh_port(rec))}
Accept=yes
MaxConnections=32

[Install]
WantedBy=sockets.target
""",
            names["ssh@.service"]: f"""[Unit]
Description=SSH connection to VM {vm}

[Service]
ExecStartPre={paths.CLI} "--actor=SSH (${{REMOTE_ADDR}})" wake {vm}
ExecStart=/usr/bin/socat STDIO TCP:{guest_ip(rec)}:22,retry=20,interval=0.5
StandardInput=socket
StandardOutput=socket
StandardError=journal
TimeoutStartSec=180
"""} if registry.ssh_access(rec) else {}),
    }


def virt_install_args(rec, uuid):
    """virt-install only prints the domain (--dry-run creates nothing). It insists
    on a size for disks that do not exist yet; size=1 only satisfies that check."""
    vm = rec["name"]
    return [
        *domain_args.base(dom(vm), rec["memory_mib"], domain_args.vcpus(MAX_VCPUS), uuid=uuid),
        # the VM learns its name, Orca port, Claude placeholder, the address devices pair with, its
        # VM variables, its SSH access and its secrets at boot; values that could hold a comma
        # only as files (virt-install splits --sysinfo at commas)
        "--sysinfo", f"type=fwcfg,entry0.name=opt/agentbox/context,entry0={vm},"
                     f"entry1.name=opt/agentbox/orca_port,entry1={rec['orca_port']},"
                     f"entry2.name=opt/agentbox/claude_placeholder,"
                     f"entry2.file={footprint.claude_placeholder_fw_cfg_file(vm)},"
                     f"entry3.name=opt/agentbox/pairing_address,"
                     f"entry3={hostsetup.pairing_address(hostsetup.load())},"
                     f"entry4.name=opt/agentbox/env,entry4.file={footprint.vm_env_file(vm)},"
                     f"entry5.name=opt/agentbox/ssh,entry5.file={footprint.vm_ssh_file(vm)},"
                     f"entry6.name=opt/agentbox/secrets,entry6.file={footprint.vm_secrets_file(vm)}",
        "--disk", domain_args.disk(footprint.system_disk(vm), "vda", size=1),
        "--disk", domain_args.disk(footprint.data_disk(vm), "vdb", size=1) + ",serial=agentbox-data",
        "--network", f"network={dom(vm)},mac={mac(rec)},model=virtio",
        "--serial", "pty", "--console", "pty",
        "--channel", "unix,target.type=virtio,target.name=org.qemu.guest_agent.0",
        "--memballoon", "model=virtio,freePageReporting=on",
        "--rng", "/dev/urandom",
    ]


def _pending(what):
    """Marker: `what` was written but is not applied yet."""
    return os.path.join(paths.STATE, "pending", what)


def is_pending(what):
    return os.path.exists(_pending(what))


def mark_pending(pending):
    state_files.directory(os.path.dirname(_pending(pending)), 0o700, only_new=True)
    open(_pending(pending), "w").close()


def _write_if_changed(path, data, mode, pending):
    """Write when different; the pending marker comes first, so a run that dies
    before applying leaves it for the next run."""
    return state_files.write_if_changed(path, data, mode, before=lambda: mark_pending(pending), fail=False)


def load_port_rules(recorded=None, noted=None):
    """Write and atomically load the Own table, reloading even when the file is unchanged.

    ``recorded`` lets setup include a new Host setup before it writes host.json. ``noted``
    is the list of pending Host setups; by default it comes from the Adapter-neutral NOTED
    file. A failed load raises before the caller can write, rebind or enable any socket.
    Returns whether ports.nft changed, not whether the mandatory reload ran.
    """
    recorded = hostsetup.load() if recorded is None else recorded
    if noted is None:
        noted = host_firewall.read_noted()["setups"]
    changed = state_files.write_if_changed(
        PORT_RULES, port_rules(recorded, noted=noted).encode(), 0o644)
    programs.systemctl("reload-or-restart", host_units.PORTS)
    return changed


def apply_pending(what, *systemctl, timeout=120):
    """systemctl with these arguments when `what` is pending, then the marker goes;
    whether it ran."""
    if not os.path.exists(_pending(what)):
        return False
    programs.systemctl(*systemctl, timeout=timeout)
    os.remove(_pending(what))
    return True


def _qemu():
    """(uid, gid) of QEMU's user and the group that reads QEMU's files as root, else (-1, -1)."""
    facts = hostfacts.of(paths.DISTRIBUTION)
    uid, _ = state_files.user_ids(facts["qemu_user"], "is libvirt installed?")
    if uid == -1:
        return -1, -1
    missing = "the agentbox package creates it" if paths.DISTRIBUTION == "ubuntu" else "is libvirt installed?"
    return uid, state_files.group_id(facts["qemu_files_group"], missing)


def _network_matches(rec):
    """An existing network must be the one the record describes: network numbers are fixed
    once a VM exists. Its definition as libvirt gives it (virsh.network_definition)."""
    definition = virsh.network_definition(rec["name"])
    found = {k: (definition or {}).get(k) for k in ("bridge", "address", "mac")}
    wanted = {"bridge": bridge(rec), "address": host_ip(rec), "mac": mac(rec)}
    if definition is None or found != wanted:
        die(f"{rec['name']}: network {dom(rec['name'])} does not match the record "
            f"({', '.join(f'{k} {found[k]} instead of {wanted[k]}' for k in wanted if found[k] != wanted[k])})",
            error="action_failed", vm=rec["name"])
    return definition


def _resolver_current(rec, definition):
    """Whether a network's definition has the resolver network_xml() gives it: every dnsmasq
    option, DNS not switched off, and nothing that sends names or packets on (a `server=`
    option, a `<forwarder>`, a `<forward>`)."""
    options = definition["dnsmasq_options"]
    return (not definition["dns_off"] and not definition["forwarding"]
            and not any(o.startswith("server=") for o in options)
            and all(o in options for o in _dnsmasq_options(rec)))


def _network(rec):
    """The VM's network created, brought to the current definition, autostarted and started:
    True or the key of what it said, else False. libvirt's dnsmasq reads its options only when
    the network starts, so an active network whose resolver is not the current one is
    stopped and started again."""
    name = rec["name"]
    try:
        found = states.network(name)
    except Fail:                # virsh cannot tell: defined as if there were none
        found = None
    changed = False
    if found is not None:
        active, autostart = found
        definition = _network_matches(rec)
        if not _resolver_current(rec, definition):
            virsh.define_network(network_xml(rec, definition["uuid"]), f"{name}: define network")
            changed = "network-redefined"
            if active:
                live = states.has_process(name)
                virsh.stop_network(name, f"{name}: stop network")
                virsh.start_network(name, f"{name}: start network")
                changed = "network-redefined-running" if live else changed
    else:
        virsh.define_network(network_xml(rec), f"{name}: create network")
        active = autostart = False
        changed = True
    if not autostart:
        virsh.autostart_network(name, f"{name}: autostart network")
        changed = changed or True
    if not active:
        virsh.start_network(name, f"{name}: start network")
        changed = changed or True
    return changed


def _units(rec):
    """The VM's units written. A socket unit that existed with other text is marked, before
    it is written, to be listened on again (_rebind). Without SSH access the units of the SSH
    port go, its socket stopped first, so the port closes."""
    changed = False
    texts = units(rec)
    for kind in footprint.SSH_UNIT_KINDS:
        name = footprint.unit_name(rec["name"], kind)
        if name in texts or not os.path.exists(footprint.unit_file(name)):
            continue
        if name.endswith(".socket"):
            programs.systemctl("disable", "--now", name)
            state_files.remove(footprint.socket_pending_file(name))
        mark_pending("units")
        state_files.remove(footprint.unit_file(name))
        changed = True
    for name, text in texts.items():
        path = footprint.unit_file(name)
        if name.endswith(".socket"):
            try:
                with open(path, "rb") as f:
                    if f.read() != text.encode():
                        footprint.mark_socket(name)
            except FileNotFoundError:
                pass
        changed |= _write_if_changed(path, text.encode(), 0o644, "units")
    return changed


def _rebind(rec):
    """Each of the VM's sockets whose unit text changed, listening where it now says, after
    daemon-reload: systemd keeps an active socket on its old address, and a service that was
    handed the listening socket (Accept=no, the proxy) keeps serving it, so that service is
    stopped first and the socket restarted; the next connection starts the service on the
    new socket. Whether one was restarted."""
    done = False
    for name, text in units(rec).items():
        if not name.endswith(".socket") or not os.path.exists(footprint.socket_pending_file(name)):
            continue
        if "Accept=yes" not in text:
            programs.systemctl("stop", name[:-len(".socket")] + ".service")
        programs.systemctl("restart", name)
        os.remove(footprint.socket_pending_file(name))
        done = True
    return done


def _storage_pool():
    """virt-install makes up a storage pool for any disk directory without one;
    agentbox defines it instead, once. Any pool on that directory will do."""
    if virsh.pool_on(paths.VMS):
        return False
    virsh.define_pool(POOL, paths.VMS)
    return True


def _data_disk(rec):
    """Created once and kept: repositories, Orca's identity and pairings live there."""
    path = footprint.data_disk(rec["name"])
    if os.path.exists(path):
        return False
    programs.run(["qemu-img", "create", "-q", "-f", "qcow2", path, f"{rec['data_disk_gib']}G"], 120,
                 what=f"{rec['name']}: create Data disk", c_locale=True)
    uid, gid = _qemu()
    if uid != -1:
        os.chown(path, uid, gid)
    return True


def _claude_file(path, data, uid, gid):
    """One of the route's files, written when missing, with owner and mode 0400 applied every
    time, its content kept. Whether something was done."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        state_files.write_atomic(path, data, 0o400, gid, uid)
        return True
    except OSError as e:
        die(f"{path}: {e.strerror}", error="action_failed")
    if uid in (-1, st.st_uid) and gid in (-1, st.st_gid) and stat.S_IMODE(st.st_mode) == 0o400:
        return False
    try:
        os.chown(path, uid, gid)      # -1: unchanged (not root)
        os.chmod(path, 0o400)
    except OSError as e:
        die(f"{path}: {e.strerror}", error="action_failed")
    return True


def _claude(rec):
    """What the VM's Anthropic route needs (ADR 0023): its placeholder, made once with 32 random
    bytes and kept until the VM is deleted, and its token file, `none` until a token is stored;
    both owned by the route's user, mode 0400, in a directory of its group with mode 0750. The
    placeholder also goes into the file QEMU passes in, where `guest-setup` finds it; the token
    never does. Whether something was made or written."""
    from .credentials import claude_route_ids
    name = rec["name"]
    uid, gid = claude_route_ids()
    try:
        state_files.directory(footprint.CLAUDE_DIR, 0o750, gid)
    except OSError as e:
        die(f"{footprint.CLAUDE_DIR}: {e.strerror}", error="action_failed", vm=name)
    placeholder = _placeholder(name)
    if placeholder is None:
        placeholder = b"agentbox-claude-" + base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=")
        state_files.write_atomic(footprint.claude_placeholder_file(name), placeholder + b"\n", 0o400, gid, uid)
        made = True
    else:
        made = _claude_file(footprint.claude_placeholder_file(name), b"", uid, gid)
    made = _claude_file(footprint.claude_token_file(name), b"none\n", uid, gid) or made
    return fw_cfg_file(footprint.claude_placeholder_fw_cfg_file(name), placeholder + b"\n") or made


PLACEHOLDER = re.compile(rb"agentbox-claude-[A-Za-z0-9_-]{43}")


def _placeholder(name):
    """The VM's placeholder, None when it has none (yet) or the file holds no placeholder."""
    try:
        with open(footprint.claude_placeholder_file(name), "rb") as f:
            data = f.read(200).strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        die(f"{e.filename}: {e.strerror}", error="action_failed", vm=name)
    return data if PLACEHOLDER.fullmatch(data) else None


def fw_cfg_file(path, data):
    """Write a file QEMU passes into a VM as an fw_cfg entry, when its content or mode differ:
    owner root, the group that reads QEMU's files (hostfacts), mode 0640, in a directory of the
    same group with mode 0750. The paths lie under the state (footprint.py): on Ubuntu, libvirt's
    AppArmor confinement of a VM's QEMU lets it read no file under /etc. Whether it was written."""
    gid = _qemu()[1]
    state_files.directory(os.path.dirname(path), 0o750, gid)
    return state_files.write_if_changed(path, data, 0o640, gid, fail=False)


def vm_env(rec):
    """The file of the VM's VM variables (vmenv.py), from its record; a VM picks a change up at
    its next start. Written before the domain is defined, which names it."""
    return fw_cfg_file(footprint.vm_env_file(rec["name"]), vmenv.fw_cfg(rec.get("env", {})))


def secrets_file(rec, values):
    """The content of the VM's secrets file: these values of the secrets its record names, in
    their order (vmenv.fw_cfg: "none" without any, never a refused name)."""
    return vmenv.fw_cfg({n: values[n] for n in registry.secrets(rec) if n in values})


def read_secrets(name):
    """The values in the VM's secrets file (vmenv.parse); {} without the file."""
    try:
        with open(footprint.vm_secrets_file(name), "rb") as f:
            return vmenv.parse(f.read())
    except FileNotFoundError:
        return {}


def vm_secrets(rec):
    """The file of the VM's secrets, the only place their values are kept: created as "none"
    when it is missing, else written again only to leave
    out what the record no longer names or a secret may no longer have (and to fix its mode).
    No value ever comes from the record. Written before the domain is defined, which names it."""
    try:
        values = read_secrets(rec["name"])
    except OSError as e:
        die(f"{rec['name']}: {e.filename}: {e.strerror}", error="action_failed", vm=rec["name"])
    return fw_cfg_file(footprint.vm_secrets_file(rec["name"]), secrets_file(rec, values))


# the DER of an Ed25519 key as openssl writes it: PKCS#8 ending in the key's 32-byte secret,
# and the SubjectPublicKeyInfo ending in its 32-byte public key
ED25519_PRIVATE = bytes.fromhex("302e020100300506032b657004220420")
ED25519_PUBLIC = bytes.fromhex("302a300506032b6570032100")


def _der(pem):
    """The DER of the one PEM block openssl wrote; b"" when there is none."""
    lines = pem.strip().splitlines()
    try:
        return base64.b64decode("".join(lines[1:-1]), validate=True)
    except ValueError:
        return b""


def ssh_host_key(rec):
    """The VM's SSH host key, made once and kept (ADR 0020): an Ed25519 key whose secret
    openssl makes, in OpenSSH's own format; owner root, the group that reads QEMU's files,
    mode 0640, in /etc/agentbox/secrets: the one file QEMU reads for a VM under /etc, the others lie under
    the state (footprint.py). Made when SSH access is first turned on or a first SSH key is
    added; regenerate makes one that is missing while the VM has SSH access or SSH keys. Its public
    half goes beside, readable by everyone (footprint.ssh_host_key_public_file), also for a key
    made before. Whether the key was made."""
    path = footprint.ssh_host_key_file(rec["name"])
    made = not os.path.exists(path)
    if made:
        what = f"{rec['name']}: making the SSH host key"
        pem = programs.run(["openssl", "genpkey", "-algorithm", "ed25519"], 30, what=what, c_locale=True).stdout
        public = programs.run(["openssl", "pkey", "-pubout"], 30, what=what, c_locale=True, input=pem).stdout
        secret, public = _der(pem), _der(public)
        if not (len(secret) == 48 and secret.startswith(ED25519_PRIVATE)
                and len(public) == 44 and public.startswith(ED25519_PUBLIC)):
            die(f"{what}: openssl gave no Ed25519 key", error="action_failed", vm=rec["name"])
        gid = _qemu()[1]
        state_files.directory(os.path.dirname(path), 0o750, gid)
        state_files.write_atomic(path, sshkeys.host_key_file(secret[16:], public[12:], sshkeys.alias(rec["name"])),
                                 0o640, gid)
    blob = sshkeys.host_public(host_key(rec["name"]) or b"")
    if blob:
        public_path = footprint.ssh_host_key_public_file(rec["name"])
        state_files.directory(os.path.dirname(public_path), 0o755, only_new=True)
        state_files.write_if_changed(public_path, (sshkeys.public_line(blob) + "\n").encode(), 0o644, fail=False)
    return made


def host_key(name):
    """The VM's SSH host key file as bytes; None when it has none (yet)."""
    try:
        with open(footprint.ssh_host_key_file(name), "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def vm_ssh(rec):
    """The file of the VM's SSH access (sshkeys.fw_cfg) from its record and its host key, which
    is made here when the VM has SSH access or SSH keys and none yet (a VM created with keys
    copied from another); a VM picks a change up at its next start. Written before the domain
    is defined, which names it. False, or what was done: "ssh-host-key" (made, and the file
    written) or "vm-ssh" (the file written)."""
    made = (registry.ssh_access(rec) or bool(registry.ssh_keys(rec))) and ssh_host_key(rec)
    data = sshkeys.fw_cfg(registry.ssh_access(rec), registry.ssh_keys(rec), host_key(rec["name"]) or b"")
    written = fw_cfg_file(footprint.vm_ssh_file(rec["name"]), data)
    return "ssh-host-key" if made else "vm-ssh" if written else False


def ssh_port(rec, load=False):
    """The units of the VM's SSH port as its SSH access says, behind both firewall layers.

    While access is on, the Own table and the Adapter's SSH openings are loaded before any
    unit is written, rebound or enabled. While access is off, closing the port stays the first
    operation; with ``load`` (set-ssh) the mandatory table load follows it. Callers hold the
    registry lock. Returns whether a unit changed.
    """
    access = registry.ssh_access(rec)
    if access:
        load_port_rules()
        host_firewall.ssh_ports(hostsetup.load())
    changed = _units(rec)
    apply_pending("units", "daemon-reload")
    changed = _rebind(rec) or changed
    if access:
        programs.systemctl("enable", "--now", footprint.unit_name(rec["name"], "ssh.socket"))
    elif load:
        load_port_rules()
    return changed


def _observer(rec):
    return state_files.directory(footprint.observer_dir(rec["name"]), 0o700, only_new=True)


def domain(rec):
    """Defined again whenever virt-install's output changed; a running VM picks
    it up at its next start (libvirt keeps the new definition for then). Not while
    paused: its saved memory belongs to the old definition. "domain",
    "domain-postponed" or None (unchanged). Callers hold state_files.locked(paths.REGISTRY) (vm_change:
    the order of the locks)."""
    vm = rec["name"]
    try:
        uuid = virsh.domain_uuid(vm)
    except Fail:                # virsh cannot tell: defined as if there were none
        uuid = None
    if uuid and not UUID.fullmatch(uuid):
        uuid = None
    xml = programs.run(["virt-install", *virt_install_args(rec, uuid)], 120, what=f"{vm}: virt-install",
                       c_locale=True).stdout
    saved = footprint.domain_file(vm)
    try:
        with open(saved) as f:
            if uuid and f.read() == xml:
                return None
    except FileNotFoundError:
        pass
    if uuid and states.has_pause(vm):
        return "domain-postponed"
    virsh.define_domain(xml, f"{vm}: define VM")
    state_files.directory(os.path.dirname(saved), 0o700, only_new=True)
    state_files.write_atomic(saved, xml.encode(), 0o600)
    return "domain"


def _activity_journal(days):
    """The journald namespace of Activity, keeping entries for `days` days; its
    journald picks a changed retention up on restart (it keeps the log streams
    of the services meanwhile). Returns the days when they changed, else None."""
    _write_if_changed(activity.JOURNALD_CONF, activity.journald_conf(days).encode(), 0o644, "journald")
    changed = apply_pending("journald", "try-restart", f"{JOURNALD}.service")
    programs.systemctl("enable", "--now", f"{JOURNALD}.socket")
    return days if changed else None


FEEDS_SERVICE_TEXT = """\
# Generated by agentbox regenerate (young_domain_days in /etc/agentbox/settings.json)
[Unit]
Description=Fetch the HaGeZi lists for the detection
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=agentbox-feeds
ExecStart={program}
Environment=AGENTBOX_FEEDS_YOUNG_DAYS={young_days}
SyslogIdentifier=agentbox-feeds
# writes only /var/lib/agentbox/feeds (systemd creates it for the user)
StateDirectory=agentbox/feeds
StateDirectoryMode=0755
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
MemoryMax=1G
TimeoutStartSec=1h
"""

# for a Host that is awake for long; the Maintenance window fetches them every day as well
FEEDS_TIMER_TEXT = """\
# Generated by agentbox regenerate (feed_interval_hours in /etc/agentbox/settings.json)
[Unit]
Description=Fetch the HaGeZi lists for the detection regularly

[Timer]
OnBootSec=10min
OnUnitActiveSec={hours}h
RandomizedDelaySec=15min

[Install]
WantedBy=timers.target
"""


# A Build as a unit, its journal is its log (ADR 0004); agentbox build starts
# it, agentbox-build@all builds the Base image and then all other Images
BUILD_SERVICE_TEXT = f"""\
# Generated by agentbox regenerate
[Unit]
Description=Agent Box: build Image %i from the installed Release (all: every Image; update: each with an update)
Wants=network-online.target
After=network-online.target

[Service]
Type=exec
ExecStart={paths.CLI} build-run %i
SyslogIdentifier=agentbox-build
# podman as root; without User= systemd sets no HOME
Environment=HOME=/root
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
RuntimeMaxSec=6h
# the teardown of a running build VM, a minute to spare
TimeoutStopSec={build_vm_run.TEARDOWN_SECONDS + 60}s
"""


# What a new Build would bring (versions.py), in two parts: the query to npm, GitHub, quay.io
# and fedoraproject.org (with the download of the build VMs' image, build_vm.py) as
# agentbox-feeds, without access to keys, tokens, VMs and Builds; then as root only what root
# needs (package updates in a container of the Build, pulling and pinning the digests a Build
# uses, digests.py, checking the build VMs' image), which reads the answer as untrusted input
VERSIONS_FETCH_SERVICE_TEXT = """\
# Generated by agentbox regenerate (package_min_age_days, orca_version and
# playwright_version in /etc/agentbox/settings.json)
[Unit]
Description=Agent Box: ask npm, GitHub, quay.io and Fedora for the versions available
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=agentbox-feeds
ExecStart={program} fetch-versions
Environment=AGENTBOX_VERSIONS_MIN_AGE_DAYS={days}
Environment=AGENTBOX_VERSIONS_ORCA_VERSION={orca}
Environment=AGENTBOX_VERSIONS_PLAYWRIGHT_VERSION={playwright}
SyslogIdentifier=agentbox-versions-fetch
# writes only /var/lib/agentbox/available (systemd creates it for the user)
StateDirectory=agentbox/available
StateDirectoryMode=0755
UMask=0022
# of /var/lib/agentbox only available/ (allowlist); nothing of /etc/agentbox, libvirt, podman
TemporaryFileSystem=/var/lib/agentbox:ro
BindPaths=/var/lib/agentbox/available
# which build VM image is in use, so the fetch downloads only a new one (none before the first)
BindReadOnlyPaths=-/var/lib/agentbox/build-vm/image.json
InaccessiblePaths=-/etc/agentbox -/var/lib/libvirt -/var/lib/containers -/run/libvirt -/run/podman
# the internet yes; not link-local, multicast and the VM networks (the VMs' proxy and token listeners)
IPAddressDeny=169.254.0.0/16 224.0.0.0/4 10.77.0.0/16 fe80::/10 ff00::/8
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
PrivateIPC=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
ProtectProc=invisible
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
MemoryMax=1G
# a new build VM image is about 0.6 GB (curl's own limit: 40 minutes)
TimeoutStartSec={timeout}s
"""

# the version check: the second step of the Maintenance window, or at once by hand
VERSIONS_SERVICE_TEXT = f"""\
# Generated by agentbox regenerate
[Unit]
Description=Agent Box: check the versions available of the tools in the Images
Wants=network-online.target {host_units.VERSIONS_FETCH}
After=network-online.target {host_units.VERSIONS_FETCH}

[Service]
Type=oneshot
ExecStart={paths.CLI} --actor=timer check-versions
SyslogIdentifier=agentbox-versions
# podman as root; without User= systemd sets no HOME
Environment=HOME=/root
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
TimeoutStartSec=1h
"""


MAINTENANCE_STAMP = paths.host(f"/var/lib/systemd/timers/stamp-{host_units.MAINTENANCE_TIMER}")   # its last run

# The Maintenance window (#49): Feeds, version check, weekly rebuild and Reset check
# one after another, each step waits for the previous one (maintenance.py)
MAINTENANCE_SERVICE_TEXT = f"""\
# Generated by agentbox regenerate
[Unit]
Description=Agent Box: Maintenance window (Feeds, version check, weekly rebuild, Reset check)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
# the actor in Activity
ExecStart={paths.CLI} --actor=timer maintenance
SyslogIdentifier=agentbox-maintenance
# it waits for the Builds it started, which end on their own (RuntimeMaxSec of their unit)
TimeoutStartSec=infinity
"""

# Persistent: a window missed while the Host was off runs once after boot. Waking a sleeping
# Host is the Host's business (no WakeSystem=)
MAINTENANCE_TIMER_TEXT = """\
# Generated by agentbox regenerate (maintenance_time in /etc/agentbox/settings.json)
[Unit]
Description=Agent Box: Maintenance window daily

[Timer]
OnCalendar=*-*-* {time}
Persistent=true

[Install]
WantedBy=timers.target
"""

def _stamp_maintenance_timer():
    """The Maintenance timer's last run set to now (see _host_units)."""
    os.makedirs(os.path.dirname(MAINTENANCE_STAMP), exist_ok=True)
    with open(MAINTENANCE_STAMP, "a"):
        pass
    os.utime(MAINTENANCE_STAMP)


# A Host unit regenerate writes: its text; the pending marker a change of it leaves until the
# change is applied (the names on installed Hosts: a marker an interrupted run left is acted on
# by the next one); what follows a change of the units of that marker, before the one
# daemon-reload and after it (systemctl's arguments, or a function to call); and whether every
# run enables and starts it.
HostUnit = collections.namedtuple("HostUnit", "text pending before after enabled", defaults=((), (), False))


def _step(step):
    """A step of a HostUnit: systemctl's arguments, or a function to call."""
    if callable(step):
        step()
    else:
        programs.systemctl(*step)


def _host_units(values):
    """The Host units regenerate writes (host_units.GENERATED), from the Settings, in the order
    in which what follows their change runs."""
    return {
        # The Maintenance window (#49) at maintenance_time. Its timer is Persistent: reloaded or
        # restarted while its last run lies before today's new time, systemd would catch that run
        # up at once (tried on titan with the Reset timer before it). A changed timer is stopped
        # before the reload and started with its stamp set to now, so it waits for its new time;
        # first after the reload, so that nothing failing after it leaves the timer stopped.
        host_units.MAINTENANCE: HostUnit(MAINTENANCE_SERVICE_TEXT, "maintenance"),
        host_units.MAINTENANCE_TIMER: HostUnit(
            MAINTENANCE_TIMER_TEXT.format(time=values["maintenance_time"]), "maintenance-timer",
            before=(("stop", host_units.MAINTENANCE_TIMER),),
            after=(_stamp_maintenance_timer, ("start", host_units.MAINTENANCE_TIMER)), enabled=True),
        # The Feeds: a changed unit restarts their timer, so a new interval applies at once (a
        # restarted timer fetches the lists at once)
        host_units.FEEDS: HostUnit(FEEDS_SERVICE_TEXT.format(program=paths.FEEDS_PROGRAM,
                                                             young_days=values["young_domain_days"]), "timers"),
        host_units.FEEDS_TIMER: HostUnit(FEEDS_TIMER_TEXT.format(hours=values["feed_interval_hours"]), "timers",
                                         after=(("restart", host_units.FEEDS_TIMER),), enabled=True),
        host_units.BUILD: HostUnit(BUILD_SERVICE_TEXT, "builds"),
        # The version check, which the Maintenance window starts: the fetch as agentbox-feeds (with
        # package_min_age_days, orca_version and playwright_version of the Settings), then the
        # root part. A changed service checks at once (with auto_update, an update may start a
        # Build then).
        host_units.VERSIONS_FETCH: HostUnit(VERSIONS_FETCH_SERVICE_TEXT.format(
            program=paths.CLI, days=values["package_min_age_days"], orca=values["orca_version"],
            playwright=values["playwright_version"], timeout=versions.FETCH_SECONDS), "versions"),
        host_units.VERSIONS: HostUnit(VERSIONS_SERVICE_TEXT, "versions",
                                      after=(("start", "--no-block", host_units.VERSIONS),)),
    }


def _apply_host_units(values):
    """Writes the Host units that changed, then for every pending marker, written now or left by
    an interrupted run: what has to happen before the reload, one daemon-reload, what follows
    the change, in the order of _host_units, and the markers go. The timers are enabled and
    started every time. Returns whether something changed."""
    units = _host_units(values)
    for name, unit in units.items():
        _write_if_changed(os.path.join(paths.SYSTEMD, name), unit.text.encode(), 0o644, unit.pending)
    pending = [marker for marker in dict.fromkeys(unit.pending for unit in units.values()) if is_pending(marker)]
    changed = [unit for unit in units.values() if unit.pending in pending]
    for step in [step for unit in changed for step in unit.before]:
        _step(step)
    if pending:
        programs.systemctl("daemon-reload")
    for step in [step for unit in changed for step in unit.after]:
        _step(step)
    for marker in pending:
        os.remove(_pending(marker))
    for name, unit in units.items():
        if unit.enabled:
            programs.systemctl("enable", "--now", name)
    return bool(pending)


# what each VM reaches on the Host's address in its network besides the token service: the
# resolver (libvirt's dnsmasq) and the proxy
VM_SERVICE_PORTS = (("tcp", 53), ("udp", 53), ("tcp", 443))


def _wildcard_listeners():
    """The (protocol, port) of VM_SERVICE_PORTS a socket on all of the Host's addresses
    (0.0.0.0 or ::) holds, from /proc/net: TCP in LISTEN, UDP bound. Agent Box's own resolver
    and proxy bind only the Host's address in each VM network, so such a socket is another
    service's, and the kernel lets neither of them bind its address while it is there."""
    found = set()
    for proto in ("tcp", "udp"):
        for table in (proto, proto + "6"):
            try:
                with open(paths.host(f"/proc/net/{table}")) as f:
                    rows = f.read().splitlines()[1:]
            except FileNotFoundError:
                continue
            for row in rows:
                fields = row.split()
                if len(fields) < 4 or (proto == "tcp" and fields[3] != "0A"):     # 0A: LISTEN
                    continue
                address, _, port = fields[1].rpartition(":")
                try:
                    wildcard, port = int(address, 16) == 0, int(port, 16)
                except ValueError:
                    continue
                if wildcard and (proto, port) in VM_SERVICE_PORTS:
                    found.add((proto, port))
    return found


def listens_on(port):
    """Whether a TCP socket listens on the port at any address of the Host, from /proc/net."""
    for table in ("tcp", "tcp6"):
        try:
            with open(paths.host(f"/proc/net/{table}")) as f:
                rows = f.read().splitlines()[1:]
        except FileNotFoundError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) >= 4 and fields[3] == "0A":      # 0A: LISTEN
                try:
                    if int(fields[1].rpartition(":")[2], 16) == port:
                        return True
                except ValueError:
                    continue
    return False


def ports_free():
    """Dies, before anything changes, when another service holds a port of the VMs' resolver
    or proxy on all of the Host's addresses: libvirt could not start a VM network's dnsmasq,
    nor systemd the proxy's socket."""
    taken = ", ".join(f"{port}/{proto}" for proto, port in sorted(_wildcard_listeners(), key=lambda t: (t[1], t[0])))
    if taken:
        die(f"another service listens on {taken} on all of the Host's addresses: the VMs' resolver and proxy "
            "need these ports on the Host's address in each VM network, and could not start. Stop that "
            "service or bind it only to the addresses it serves.", error="action_failed", ports=taken)


def apply():
    """The Host configuration of every VM from the registry and both port-firewall layers.

    The Own table is always loaded, then the Adapter adds the SSH openings, before any unit
    is written. ``host_firewall`` reports the detection and its human-readable changes;
    ``port_rules`` says only whether ports.nft changed (its load itself happens every run).
    Callers hold state_files.locked(paths.REGISTRY), so runs never overlap.
    """
    records = registry.all_records()     # a broken registry stops everything before any change
    values = settings.load()             # so do broken settings
    ports_free()                         # so does a service that would keep resolver or proxy from starting
    setup = hostsetup.load()
    own_rules = load_port_rules(setup)
    found = host_firewall.detect()
    adapter_changes = host_firewall.ssh_ports(setup, found=found)
    days = values["activity_retention_days"]
    # a VM being deleted stays isolated until its network is gone
    isolated = records + [m["record"] for m in footprint.being_deleted() if not m.get("network_removed")]
    _write_if_changed(VM_RULES,
                      nft_rules(sorted(isolated, key=lambda r: r["network"]), setup["home_network"]).encode(),
                      0o644, "firewall")
    nft = apply_pending("firewall", "restart", host_units.VMNET)     # before any new bridge comes up
    retention = _activity_journal(days)     # before units that log into it start
    storage = _storage_pool() if records else False
    changes = {}
    for rec in records:
        done = []
        for key, step in (("network", _network), ("units", _units), ("data-disk", _data_disk),
                          ("claude", _claude), ("vm-env", vm_env), ("vm-secrets", vm_secrets),
                          ("vm-ssh", vm_ssh),
                          ("observer", _observer)):
            got = step(rec)
            if got:
                done.append(got if isinstance(got, str) else key)
        defined = domain(rec)
        if defined:
            done.append(defined)
        changes[rec["name"]] = done
    # the build VMs' network exists only while build_vm is on; a build VM's start makes it
    # (best effort: libvirt failing here says so and fails nothing; the next apply tries again).
    # Its ufw openings go with it: opened while it may exist, taken back by remove_network().
    if values["build_vm"]:
        adapter_changes += host_firewall.build_ports(build_vm_run.BRIDGE, found=found)
    try:
        build_network = False if values["build_vm"] else build_vm_run.remove_network()
    except Fail as f:
        build_network = False
        print(f"agentbox: the network {build_vm_run.NETWORK} of the build VMs was not removed: {f.message}; "
              "the next regenerate tries again", file=sys.stderr)
    timers = _apply_host_units(values)
    apply_pending("units", "daemon-reload")
    for rec in records:
        if _rebind(rec):
            changes[rec["name"]].append("sockets")
    if records:
        programs.systemctl("enable", "--now", *[s for rec in records for s in footprint.sockets(rec)])
    return {"vms": changes, "firewall": nft, "port_rules": own_rules,
            "host_firewall": {**found, "changes": adapter_changes}, "storage": storage,
            "retention": retention, "timers": timers, "build_network_removed": build_network}


def report(result):
    """The lines saying what apply() changed (none when nothing changed)."""
    lines = [f"{vm}: {SAID[key]}" for vm, done in result["vms"].items() for key in done]
    if result["firewall"]:
        lines.append("network rules reloaded")
    if result["port_rules"]:
        lines.append("Own table of the Control Room, Orca and SSH ports written and loaded")
    lines.extend(result["host_firewall"]["changes"])
    if result["storage"]:
        lines.append(f"storage pool {POOL} for {paths.VMS} created")
    if result["retention"]:
        lines.append(f"Activity is kept for {result['retention']} days")
    if result["timers"]:
        lines.append("timers and services for the Maintenance window, lists, Builds and versions written again "
                     "and restarted")
    if result.get("build_network_removed"):
        lines.append(f"network {build_vm_run.NETWORK} of the build VMs removed (build_vm is off)")
    return lines


def regenerate(parsed):
    """agentbox regenerate [--json]: regenerate every VM and reconcile both firewall layers.

    The Adapter first opens the VM services on their bridges. apply() then loads the Own
    table and the Adapter's SSH openings before writing any socket unit.
    """
    hostsetup.load()    # a Host setup that makes no sense stops us before anything is written
    with state_files.locked(paths.REGISTRY):
        registry.all_records()      # a broken registry stops everything before any change
        settings.load()             # so do broken settings
        ports_free()                # so does a service holding the resolver's or the proxy's ports
        found = host_firewall.detect()
        vm_changes = host_firewall.vm_ports(found=found)
        result = apply()
    result["host_firewall"]["changes"] = vm_changes + result["host_firewall"]["changes"]

    def text(result):
        lines = [f"Host firewall: {host_firewall.describe_detection(result['host_firewall'])}"] + report(result)
        return "\n".join(lines)
    return Result(result, text)


DECLARATIONS = {
    "regenerate": declare(regenerate, "agentbox regenerate [--json]", options={"json": False},
                            describe=lambda a: activity.said("Generate the configuration from the VM registry"),
                           help=("networks, units, disks and VM definitions from the registry,\n"
                                 "the Own table of Host-access ports and the Host firewall\n"
                                 "Adapter's VM and Network-mode openings")),

}
