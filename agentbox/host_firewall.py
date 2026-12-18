"""The Host firewall Adapter (ADR 0030).

Agent Box's own nft tables carry the security rules. This module only tells an active Host
firewall which of those accepts it must let through: the VM services on the VM bridges and,
in Network mode, the Control Room, Orca and SSH ports from the home network.

detect() is deliberately separate from the changing calls. Setup can plan and note openings
before applying them, and can reuse one detection result throughout a step. An unknown Host
firewall is never changed; with none there is nothing to call. firewalld and ufw are both
served when both are active. Enabled but stopped firewalld is changed offline, permanently.

The NOTED helpers keep setup's pending file Adapter-neutral. They also read its old JSON list
of firewalld rich-rule strings. Only valid entries are returned; broken JSON and broken entries
are ignored, as they were by setup's old reader.
"""
import ipaddress
import json
import os
import re
import shlex
import shutil

from . import firewall, hostsetup, paths, programs, state_files, states
from .errors import Fail

FIREWALLD, UFW = "firewalld", "ufw"
VM_PORTS = ("53/udp", "53/tcp", "443/tcp", "9100/tcp", "9101/tcp")
UFW_VM_PORTS = (("67", "udp"), ("53", "udp"), ("53", "tcp"),
                ("443", "tcp"), ("9100", "tcp"), ("9101", "tcp"))
NOTED = os.path.join(paths.STATE, "pending", "home-network-rules.json")

_VM_COMMENT = "Agent Box VM ports"
_HOME_COMMENT = "Agent Box home network"
_SSH_COMMENT = "Agent Box SSH ports"
_BUILD_COMMENT = "Agent Box build network"
# the build network's bridge does not match abox-+ of the VM networks' rules
_BUILD_PORTS = (("67", "udp"), ("53", "udp"), ("53", "tcp"))
# firewalld_policy_drop: firewalld's own table while it starts, reloads or panics
_KNOWN_TABLES = {"agentbox_vm", "agentbox_ports", "firewalld", "firewalld_policy_drop",
                 "libvirt_network", "netavark", "docker-bridges"}
_KINDS = {"rich-rule", "port", "service"}
_SETUP_FIELDS = ("mode", "bind", "web_port", "home_network")


def _run(argv, *, ok=(0,)):
    return programs.run(argv, 120, ok=ok, c_locale=True)


def _problem(program, error):
    return f"{program}: {error.message}"


def _empty_detection():
    return {"state": "none", "firewalls": [], "firewalld_offline": False, "problems": []}


def _base_drops(text, ufw_active=False):
    """Unknown input base chains with a drop policy, plus malformed listing errors.

    In the tables iptables-nft shares (ip filter, ip6 filter), ufw's chains are named ufw-*
    and ufw6-*, docker's DOCKER*; ufw's own base chain is iptables' INPUT, whose rules jump
    into them. That INPUT counts as ufw's only while ufw is active.

    nft's listing is indentation-independent. Braces in sets are balanced on their own lines,
    so tracking table and chain depth is enough; no shell-like parsing of rules is involved.
    """
    problems = []
    table = None
    table_depth = 0
    chain = None
    chain_depth = 0
    chain_lines = []

    def finish_chain(family, table_name, name, lines):
        nonlocal problems
        body = "\n".join(lines)
        if not re.search(r"\bhook\s+input\b", body) or not re.search(r"\bpolicy\s+drop\s*;", body):
            return
        known = table_name in _KNOWN_TABLES
        if family in ("ip", "ip6") and table_name == "filter":
            known = name.startswith(("ufw-", "ufw6-", "DOCKER")) or (
                ufw_active and name == "INPUT" and re.search(r"\bjump\s+ufw6?-", body) is not None)
        if not known:
            problems.append(f"nft list ruleset: {family} {table_name} chain {name} "
                            "hooks input with policy drop")

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if table is None:
            # an owner table (firewalld's) says so after its brace: "{ # progname firewalld"
            match = re.fullmatch(r"table\s+(\S+)\s+(\S+)\s*\{\s*(?:#.*)?", stripped)
            if not match:
                return [f"nft list ruleset: answer is not a ruleset: {stripped[:120]}"]
            table = match.groups()
            table_depth = 1
            continue
        if chain is None and table_depth == 1:
            match = re.fullmatch(r"chain\s+(\S+)\s*\{\s*(?:#.*)?", stripped)
            if match:
                chain = match.group(1)
                chain_depth = 1
                chain_lines = []
                table_depth += 1
                continue
        if chain is not None:
            chain_lines.append(line)
        table_depth += line.count("{") - line.count("}")
        if chain is not None:
            chain_depth += line.count("{") - line.count("}")
            if chain_depth == 0:
                finish_chain(*table, chain, chain_lines)
                chain = None
                chain_lines = []
        if table_depth == 0:
            table = None
        elif table_depth < 0:
            return ["nft list ruleset: unbalanced braces"]
    if table is not None or chain is not None:
        return ["nft list ruleset: unbalanced braces"]
    return problems


def detect():
    """Inspect the Host firewall without changing it.

    Returns {
      "state": "none" | "firewalld" | "ufw" | "firewalld+ufw" | "unknown",
      "firewalls": ["firewalld", "ufw"] (only those present, in that order),
      "firewalld_offline": bool,
      "problems": [human-readable detection problems]
    }. state is "unknown" whenever problems is non-empty, including when a known
    firewall was also found. Passing this result to a changing call makes it a no-op.
    """
    found = _empty_detection()
    problems = found["problems"]
    active = None
    try:
        active = states.started("firewalld.service", timeout=60)
    except Fail as e:
        problems.append(_problem("systemctl is-active firewalld.service", e))

    if active is True:
        try:
            r = _run(["firewall-cmd", "--state"])
            if r.stdout.strip() != "running":
                problems.append("firewall-cmd --state: answer is not 'running'")
            else:
                found["firewalls"].append(FIREWALLD)
        except Fail as e:
            problems.append(_problem("firewall-cmd --state", e))
    elif active is False:
        try:
            enabled = states.enabled("firewalld.service", timeout=60)
        except Fail as e:
            problems.append(_problem("systemctl is-enabled firewalld.service", e))
            enabled = False
        if enabled:
            try:
                r = _run(["firewall-offline-cmd", "--get-default-zone"])
                if not r.stdout.strip():
                    problems.append("firewall-offline-cmd --get-default-zone: empty answer")
                else:
                    found["firewalls"].append(FIREWALLD)
                    found["firewalld_offline"] = True
            except Fail as e:
                problems.append(_problem("firewall-offline-cmd --get-default-zone", e))

    ufw_active = False
    if shutil.which("ufw"):
        try:
            r = _run(["ufw", "status"])
            lines = r.stdout.splitlines()
            if not lines or lines[0].strip() not in ("Status: active", "Status: inactive"):
                problems.append("ufw status: answer has no known Status line")
            else:
                ufw_active = lines[0].strip() == "Status: active"
                if ufw_active:
                    found["firewalls"].append(UFW)
        except Fail as e:
            problems.append(_problem("ufw status", e))

    if not shutil.which("nft"):
        problems.append("nft list ruleset: nft is missing")
    else:
        try:
            r = _run(["nft", "list", "ruleset"])
            problems.extend(_base_drops(r.stdout, ufw_active))
        except Fail as e:
            problems.append(_problem("nft list ruleset", e))

    if problems:
        found["state"] = "unknown"
    elif found["firewalls"]:
        found["state"] = "+".join(found["firewalls"])
    return found


def describe_detection(found):
    """One human-readable sentence fragment for setup/regenerate reports."""
    if found["problems"]:
        return "Host firewall unknown; nothing changed: " + "; ".join(found["problems"])
    if not found["firewalls"]:
        return "no Host firewall active: Agent Box's own rules are the only layer"
    said = []
    if FIREWALLD in found["firewalls"]:
        said.append("firewalld enabled, stopped (offline)" if found["firewalld_offline"]
                    else "firewalld running")
    if UFW in found["firewalls"]:
        said.append("ufw active")
    return "; ".join(said)


def _clean_opening(raw):
    if not isinstance(raw, dict) or raw.get("firewall") not in (FIREWALLD, UFW):
        return None
    rule = raw.get("rule")
    if not isinstance(rule, str) or not rule.strip():
        return None
    name = raw["firewall"]
    if name == UFW:
        try:
            words = shlex.split(rule)
        except ValueError:
            return None
        if not words or words[0] not in ("allow", "route"):
            return None
        if words[0] == "route" and words[1:2] != ["allow"]:
            return None
        return {"firewall": UFW, "rule": shlex.join(words)}
    kind = raw.get("kind", "rich-rule")
    if kind not in _KINDS:
        return None
    item = {"firewall": FIREWALLD}
    if "zone" in raw:
        if not isinstance(raw["zone"], str) or not raw["zone"].strip():
            return None
        item["zone"] = raw["zone"].strip()
    item["rule"] = rule
    if kind != "rich-rule":
        item["kind"] = kind
    return item


def _clean_setup(raw):
    """A noted Host setup with what of it makes sense. A Network-mode one is kept with a field
    that does not as None: port_rules still closes the ports for it, with no accept."""
    if not isinstance(raw, dict) or not any(k in raw for k in _SETUP_FIELDS):
        return None
    setup = {}
    if "mode" in raw:
        if raw["mode"] not in (hostsetup.LOCAL, hostsetup.NETWORK):
            return None
        setup["mode"] = raw["mode"]
    keep = setup.get("mode") == hostsetup.NETWORK

    def bad(field):
        setup[field] = None
        return keep

    if "bind" in raw:
        try:
            setup["bind"] = str(ipaddress.IPv4Address(raw["bind"]))
        except (ipaddress.AddressValueError, ValueError, TypeError):
            if not bad("bind"):
                return None
    if "web_port" in raw:
        port = raw["web_port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            if not bad("web_port"):
                return None
        else:
            setup["web_port"] = port
    if "home_network" in raw:
        network = raw["home_network"]
        if network is None:
            setup["home_network"] = None
        else:
            try:
                setup["home_network"] = str(ipaddress.IPv4Network(network, strict=True))
            except (ValueError, TypeError):
                if not bad("home_network"):
                    return None
    return setup


def _unique(items):
    seen, result = set(), []
    for item in items:
        marker = repr(sorted(item.items()))
        if marker not in seen:
            seen.add(marker)
            result.append(item)
    return result


def _legacy_zone():
    """Best effort for old NOTED files; a broken old file must never produce a traceback."""
    for program in ("firewall-cmd", "firewall-offline-cmd"):
        if not shutil.which(program):
            continue
        try:
            r = _run([program, "--get-default-zone"])
            if r.stdout.strip():
                return r.stdout.strip().splitlines()[0]
        except Fail:
            pass
    return "public"


def _clean_noted(raw):
    if isinstance(raw, list):
        rules = [r for r in raw if isinstance(r, str) and r.strip()]
        zone = _legacy_zone() if rules else "public"
        return {"setups": [], "openings": _unique([
            {"firewall": FIREWALLD, "zone": zone, "rule": r} for r in rules])}
    if not isinstance(raw, dict):
        return {"setups": [], "openings": []}
    setups = [_clean_setup(s) for s in raw.get("setups", [])] if isinstance(raw.get("setups"), list) else []
    openings = [_clean_opening(o) for o in raw.get("openings", [])] if isinstance(raw.get("openings"), list) else []
    return {"setups": _unique([s for s in setups if s is not None]),
            "openings": _unique([o for o in openings if o is not None])}


def read_noted(path=None):
    """Return {"setups": [partial Host setups], "openings": [opening dicts]} from NOTED.

    Opening dicts are {"firewall": "firewalld", "zone"?: str, "rule": str,
    "kind"?: "port"|"service"} or {"firewall": "ufw", "rule": shlex-joined str}.
    A missing kind is "rich-rule". Invalid JSON and invalid entries yield no exceptions.
    path defaults to NOTED.
    """
    return _clean_noted(state_files.read_json(NOTED if path is None else path))


def write_noted(noted, path=None):
    """Atomically write a sanitized NOTED object (mode 0600); remove it when empty."""
    path = NOTED if path is None else path
    clean = _clean_noted(noted)
    if not clean["setups"] and not clean["openings"]:
        state_files.remove(path)
        return
    state_files.directory(os.path.dirname(path), 0o700, only_new=True)
    state_files.write_json(path, clean, 0o600)


def note(setups=(), openings=(), path=None):
    """Merge setups/openings into NOTED and return the sanitized object that was written."""
    current = read_noted(path)
    return_value = _clean_noted({"setups": [*current["setups"], *setups],
                                 "openings": [*current["openings"], *openings]})
    write_noted(return_value, path)
    return return_value


def _default_zone(offline):
    program = "firewall-offline-cmd" if offline else "firewall-cmd"
    return _run([program, "--get-default-zone"]).stdout.strip() or "public"


def _interface(address):
    r = programs.run(["ip", "-json", "-4", "address", "show"], 30, c_locale=True)
    try:
        interfaces = json.loads(r.stdout)
    except ValueError:
        raise Fail("ip -json -4 address show: answer is not JSON", error="action_failed", program="ip") from None
    if not isinstance(interfaces, list):
        raise Fail("ip -json -4 address show: answer is not a list", error="action_failed", program="ip")
    for interface in interfaces:
        if not isinstance(interface, dict):
            continue
        addresses = interface.get("addr_info", [])
        if isinstance(addresses, list) and any(isinstance(a, dict) and a.get("local") == address for a in addresses):
            name = interface.get("ifname")
            if isinstance(name, str) and name:
                return name
    return None


def _zone(setup, offline):
    address = setup.get("bind")
    interface = _interface(address) if address else None
    if interface:
        program = "firewall-offline-cmd" if offline else "firewall-cmd"
        # firewalld answers "no zone" with exit 2; 1 is tolerated for older versions.
        r = _run([program, f"--get-zone-of-interface={interface}"], ok=(0, 1, 2))
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[0]
    return _default_zone(offline)


def _usable(found):
    return not found["problems"] and bool(found["firewalls"])


def _ufw_rule(words):
    return {"firewall": UFW, "rule": shlex.join(words)}


def _firewalld_item(zone, rule, kind="rich-rule"):
    item = {"firewall": FIREWALLD, "zone": zone, "rule": rule}
    if kind != "rich-rule":
        item["kind"] = kind
    return item


def plan_vm_ports(*, found=None):
    """The VM openings to note before applying them; [] for none or unknown."""
    found = detect() if found is None else found
    if not _usable(found):
        return []
    items = []
    if FIREWALLD in found["firewalls"]:
        items.extend(_firewalld_item("libvirt", p, "port") for p in VM_PORTS)
    if UFW in found["firewalls"]:
        for port, proto in UFW_VM_PORTS:
            items.append(_ufw_rule(["allow", "in", "on", "abox-+", "to", "any", "port", port,
                                    "proto", proto, "comment", _VM_COMMENT]))
    return items


def plan_build_ports(bridge, *, found=None):
    """The ufw openings of the build network, to note before applying them: DHCP and DNS from
    its bridge to the Host, and its NAT egress (`route allow`). [] for none or unknown.

    The route rule lets ufw forward everything from the bridge; what a build VM may reach is
    still the build network's own chains' to decide (build_vm_run.rule_lines), since a drop in
    any nft base chain is final.
    """
    found = detect() if found is None else found
    if not _usable(found) or UFW not in found["firewalls"]:
        return []
    items = [_ufw_rule(["allow", "in", "on", bridge, "to", "any", "port", port, "proto", proto,
                        "comment", _BUILD_COMMENT]) for port, proto in _BUILD_PORTS]
    items.append(_ufw_rule(["route", "allow", "in", "on", bridge, "comment", _BUILD_COMMENT]))
    return items


def is_build_opening(item):
    """Whether a noted opening is one of the build network's (by its Agent Box comment)."""
    if not isinstance(item, dict) or item.get("firewall") != UFW or not isinstance(item.get("rule"), str):
        return False
    try:
        words = _ufw_words(item["rule"])
    except ValueError:
        return False
    return ("comment" in words
            and " ".join(words[words.index("comment") + 1:]) == _BUILD_COMMENT)


def build_ports(bridge, *, found=None):
    """Open and note the build network's ufw openings; return human-readable changes."""
    found = detect() if found is None else found
    planned = plan_build_ports(bridge, found=found)
    if not planned:
        return []
    note(openings=planned)      # before applying, as setup notes the home network's
    return [_opening_text(i, "add") for i in apply(planned, found=found)]


def take_back_build():
    """Remove the build network's noted openings and forget them; return human-readable changes.

    Runs when the build network goes (build_vm off), under the run lock, so no build VM uses it.
    Without ufw there is nothing left to remove, and the notes go.
    """
    noted = read_noted()
    mine = [item for item in noted["openings"] if is_build_opening(item)]
    if not mine:
        return []
    rest = [item for item in noted["openings"] if item not in mine]
    changed = take_back(mine) if shutil.which("ufw") else []
    write_noted({"setups": noted["setups"], "openings": rest})
    return changed


def _plan_network(setup, found, ssh_only):
    if not _usable(found):
        return []
    items = []
    if FIREWALLD in found["firewalls"]:
        accept, reject = firewall.ssh_rules(setup) if ssh_only else firewall.home_network_rules(setup)
        zone = _zone(setup, found["firewalld_offline"])
        items.extend(_firewalld_item(zone, rule) for rule in accept + reject)
    if UFW in found["firewalls"]:
        ssh_port = firewall.SSH_PORTS.replace("-", ":")
        if ssh_only:
            ports = ((ssh_port, _SSH_COMMENT),)
        else:
            # The SSH item is exactly plan_ssh_ports()'s item: regenerate/set-ssh and setup
            # must not add two copies merely because they reached it through different calls.
            ports = ((str(setup["web_port"]), _HOME_COMMENT),
                     (firewall.ORCA_ACCEPT.replace("-", ":"), _HOME_COMMENT),
                     (ssh_port, _SSH_COMMENT))
        for port, comment in ports:
            items.append(_ufw_rule(["allow", "from", setup["home_network"], "to", "any", "port", port,
                                    "proto", "tcp", "comment", comment]))
    return items


def plan_home_network(setup, *, found=None):
    """All Network-mode openings (Control Room, Orca and SSH), for noting before apply."""
    if setup["mode"] != hostsetup.NETWORK:
        return []
    found = detect() if found is None else found
    return _plan_network(setup, found, False)


def plan_ssh_ports(setup, *, found=None):
    """Only Network mode's SSH-range openings, for noting before apply."""
    if setup["mode"] != hostsetup.NETWORK:
        return []
    found = detect() if found is None else found
    return _plan_network(setup, found, True)


def _offline_ensure(zone, add, remove):
    changed = []
    for wanted, items in ((True, add), (False, remove)):
        for kind, value in items:
            args = [f"--zone={zone}", f"--query-{kind}={value}"]
            present = _run(["firewall-offline-cmd", *args], ok=(0, 1)).returncode == 0
            if present != wanted:
                verb = "add" if wanted else "remove"
                _run(["firewall-offline-cmd", f"--zone={zone}", f"--{verb}-{kind}={value}"])
                changed.append((verb, kind, value))
    return changed


def _ensure(zone, add, remove, offline):
    if offline:
        return _offline_ensure(zone, add, remove)
    return firewall.ensure(zone, add=add, remove=remove)


def _ufw_words(rule):
    return shlex.split(rule)


def _interface_after(words, direction):
    """The interface of `in on X` or `out on X` in a rule's words, None without that direction."""
    if direction not in words:
        return None
    rest = words[words.index(direction) + 1:]
    return rest[rest.index("on") + 1] if "on" in rest else None


def _ufw_present(rule, status):
    """Whether ufw status contains this rule (including its Agent Box comment)."""
    words = _ufw_words(rule)
    routed = words[:1] == ["route"]
    try:
        port = None if routed else words[words.index("port") + 1]
        proto = None if routed else words[words.index("proto") + 1]
    except (ValueError, IndexError):
        return False
    interface = _interface_after(words, "in") or _interface_after(words, "out")
    source = words[words.index("from") + 1] if "from" in words else "Anywhere"
    comment = " ".join(words[words.index("comment") + 1:]) if "comment" in words else ""
    for line in status.splitlines():
        main, marker, said_comment = line.partition("#")
        if comment and (not marker or said_comment.strip() != comment):
            continue
        columns = re.split(r"\s{2,}", main.strip())
        if len(columns) != 3:
            continue
        to, action, actual_source = columns
        if routed:
            # ufw shows a route rule as "To  ALLOW FWD  From", the interfaces on their sides
            wanted_to = "Anywhere" + (f" on {_interface_after(words, 'out')}" if "out" in words else "")
            wanted_from = "Anywhere" + (f" on {_interface_after(words, 'in')}" if "in" in words else "")
            if action == "ALLOW FWD" and to == wanted_to and actual_source.strip() == wanted_from:
                return True
            continue
        to_words = to.split()
        if not to_words or to_words[0] not in (f"{port}/{proto}", port):
            continue
        if interface and to_words[1:] != ["on", interface]:
            continue
        if not action.startswith("ALLOW") or actual_source.strip() != source:
            continue
        return True
    return False


def _add_ufw(items):
    if not items:
        return []
    status = _run(["ufw", "status"]).stdout
    changed = []
    for item in items:
        if _ufw_present(item["rule"], status):
            continue
        argv = ["ufw", *_ufw_words(item["rule"])]
        r = _run(argv)
        if "Skipping adding existing rule" not in r.stdout:
            changed.append(item)
            status += "\n" + item["rule"]  # do not add a duplicate planned item twice
    return changed


def _remove_ufw(items):
    changed = []
    for item in items:
        words = _ufw_words(item["rule"])
        # ufw(8): `ufw delete allow ...`, but a route rule is `ufw route delete allow ...`
        argv = ["ufw", "route", "delete", *words[1:]] if words[:1] == ["route"] else ["ufw", "delete", *words]
        r = _run(argv, ok=None)
        if "non-existent" in (r.stdout + r.stderr).lower():     # ufw says so, with exit 0 or 1
            continue
        if r.returncode:
            programs.fail(r, " ".join(argv), program="ufw")
        changed.append(item)
    return changed


def _key(item):
    return item.get("kind", "rich-rule"), item["rule"]


def _reconcile(add, remove, found):
    """Apply already planned items. Return (added, removed), each actual changes only."""
    if not _usable(found):
        return [], []
    add = _unique([i for i in (_clean_opening(item) for item in add) if i is not None])
    remove = _unique([i for i in (_clean_opening(item) for item in remove) if i is not None])
    add = [i for i in add if i["firewall"] in found["firewalls"]]
    remove = [i for i in remove if i["firewall"] in found["firewalls"]]
    added, removed = [], []
    if FIREWALLD in found["firewalls"]:
        zones = list(dict.fromkeys(i["zone"] for i in add + remove if i["firewall"] == FIREWALLD))
        for zone in zones:
            zone_add = [i for i in add if i["firewall"] == FIREWALLD and i["zone"] == zone]
            zone_remove = [i for i in remove if i["firewall"] == FIREWALLD and i["zone"] == zone]
            changed = _ensure(zone, [_key(i) for i in zone_add], [_key(i) for i in zone_remove],
                              found["firewalld_offline"])
            added_set = {(kind, value) for verb, kind, value in changed if verb == "add"}
            removed_set = {(kind, value) for verb, kind, value in changed if verb == "remove"}
            added.extend(i for i in zone_add if _key(i) in added_set)
            removed.extend(i for i in zone_remove if _key(i) in removed_set)
    if UFW in found["firewalls"]:
        added.extend(_add_ufw([i for i in add if i["firewall"] == UFW]))
        removed.extend(_remove_ufw([i for i in remove if i["firewall"] == UFW]))
    return added, removed


def apply(openings, *, found=None):
    """Add planned openings and return the subset actually added (not those already present).

    This is the structured variant for setup's note/prune transaction. The convenience calls
    below return human-readable descriptions of the same changes.
    """
    found = detect() if found is None else found
    if not _usable(found):
        return []
    items = [_clean_opening(i) for i in openings]
    items = [i for i in items if i is not None]
    offline = found["firewalld_offline"]
    items = [dict(i, zone=_zone_for_item(i, offline)) if i["firewall"] == FIREWALLD else i for i in items]
    added, _ = _reconcile(items, [], found)
    return added


def _zone_for_item(item, offline):
    return item.get("zone") or _default_zone(offline)


def _opening_text(item, verb):
    kind = item.get("kind", "rich-rule")
    if item["firewall"] == UFW:
        return f"ufw: {item['rule']} {'added' if verb == 'add' else 'removed'}"
    if kind == "port":
        return f"firewalld: port {item['rule']} {'open' if verb == 'add' else 'closed'}"
    if kind == "service":
        return f"firewalld: service {item['rule']} {'added' if verb == 'add' else 'removed'}"
    return f"firewalld zone {item['zone']}: rich rule {'added' if verb == 'add' else 'removed'}: {item['rule']}"


def vm_ports(*, found=None):
    """Open the VM services in every detected firewall; return human-readable changes."""
    found = detect() if found is None else found
    if not _usable(found):
        return []
    additions = plan_vm_ports(found=found)
    removals = [_firewalld_item("libvirt", "ssh", "service")] if FIREWALLD in found["firewalls"] else []
    added, removed = _reconcile(additions, removals, found)
    return ([_opening_text(i, "add") for i in added]
            + [_opening_text(i, "remove") for i in removed])


def home_network(setup, *, found=None):
    """Add all Network-mode openings and return human-readable changes; Local-only is a no-op."""
    if setup["mode"] != hostsetup.NETWORK:
        return []
    found = detect() if found is None else found
    added = apply(plan_home_network(setup, found=found), found=found)
    return [_opening_text(i, "add") for i in added]


def ssh_ports(setup, *, found=None):
    """Add Network mode's SSH openings and return human-readable changes; Local-only is a no-op."""
    if setup["mode"] != hostsetup.NETWORK:
        return []
    found = detect() if found is None else found
    added = apply(plan_ssh_ports(setup, found=found), found=found)
    return [_opening_text(i, "add") for i in added]


def missing(setup, *, found=None, bridge=None):
    """Openings an active running firewall lacks, as opening dicts (never permanent-only state).

    Covers VM ports and all Network-mode home/SSH openings, and with ``bridge`` (the build
    network's, while build_vm is on) its ufw openings too. Stopped firewalld is not active
    and is therefore not queried. Unknown and none return [].
    """
    found = detect() if found is None else found
    if not _usable(found):
        return []
    active = dict(found)
    active["firewalls"] = [name for name in found["firewalls"]
                           if name == UFW or not found["firewalld_offline"]]
    if not active["firewalls"]:
        return []
    active["state"] = "+".join(active["firewalls"])
    items = plan_vm_ports(found=active)
    if bridge:
        items += plan_build_ports(bridge, found=active)
    if setup["mode"] == hostsetup.NETWORK:
        items += _plan_network(setup, active, False)
    items = _unique(items)
    result = []
    if FIREWALLD in active["firewalls"]:
        for item in (i for i in items if i["firewall"] == FIREWALLD):
            if not firewall.has(item["zone"], *_key(item), False):
                result.append(item)
    if UFW in active["firewalls"]:
        status = _run(["ufw", "status"]).stdout
        result.extend(i for i in items if i["firewall"] == UFW and not _ufw_present(i["rule"], status))
    return result


def take_back(items):
    """Remove each noted opening from the firewall it names; return human-readable changes.

    No general detection is done. In particular, an unrelated unknown firewall cannot redirect
    or prevent take-back. firewalld alone is checked for running versus offline operation.
    Invalid entries are ignored. ufw deletion also works after ufw became inactive.
    """
    cleaned = [_clean_opening(i) for i in items] if isinstance(items, (list, tuple)) else []
    cleaned = _unique([i for i in cleaned if i is not None])
    if not cleaned:
        return []
    offline = False
    if any(i["firewall"] == FIREWALLD for i in cleaned):
        offline = not states.started("firewalld.service", timeout=60)
    found = {"state": "+".join(sorted({i["firewall"] for i in cleaned})),
             "firewalls": [name for name in (FIREWALLD, UFW) if any(i["firewall"] == name for i in cleaned)],
             "firewalld_offline": offline, "problems": []}
    cleaned = [dict(i, zone=_zone_for_item(i, offline)) if i["firewall"] == FIREWALLD else i
               for i in cleaned]
    _, removed = _reconcile([], cleaned, found)
    return [_opening_text(i, "remove") for i in removed]
