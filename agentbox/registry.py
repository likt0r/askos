"""The VM registry: one root-owned record per VM in /etc/agentbox/vms/<name>.json.

Everything else about a VM (network, Orca port, units, disks, its libvirt
definition) is derived from its record by `agentbox regenerate`.
"""
import json
import sys

from . import footprint, list_records, paths, settings, sshkeys, state_files, vmenv
from .errors import Fail, die
from .sanitize import clean

# the same pattern guards the token service and the Control Room (a test keeps them equal)
NAME = list_records.VM_NAME
# Words that stand, or may come to stand, where a VM name may stand: `agentbox focus
# off`, "all" for Allowlist entries of every VM, the Control Room's areas and the words
# of its paths (login, logout, activity, ...), its API versions v1, v2, ... and "new" in
# the UI's /vms/<vm> routes. A VM keeps its name for good, so a reserved word stays
# reserved once a path no longer uses it, and a new one is reserved before anything uses it.
RESERVED = list_records.RESERVED_NAMES
API_VERSION = list_records.API_VERSION
IMAGE = settings.IMAGE
ORCA_BASE = 6800                     # Orca port = ORCA_BASE + network number
SSH_BASE = 2200                      # SSH port = SSH_BASE + network number (ADR 0020)
# The Container image cleanup of a record: on or off, and its days. Both fields are
# optional: a record without them means the cleanup on and 7 days, and no code rewrites
# an existing record to add them (every reader uses these defaults).
CLEANUP_DAYS = (1, 365)
CLEANUP_DEFAULT = (True, 7)
FIELDS = {"name": str, "network": int, "orca_port": int, "image": str, "build": (str, type(None)),
          "memory_mib": int, "data_disk_gib": int, "github_owners": list, "created": str}
# Fields a record may lack: the VM variables (vmenv.py) and the names of the secrets (their
# values live only in footprint.vm_secrets_file), none when missing, the Container image
# cleanup (CLEANUP_DEFAULT when missing), SSH access and its SSH keys (sshkeys.py), off and
# none when missing, and the VM's own hold time (list_records.HOLD_KEY, which its proxy reads
# from the record itself), the Setting hold_seconds when missing
OPTIONAL = {"env": dict, "secrets": list, "container_image_cleanup": bool, "container_image_cleanup_days": int,
            "ssh_access": bool, "ssh_keys": list, list_records.HOLD_KEY: int}


reserved = list_records.reserved_name


def problem(rec, name):
    """What is wrong with this record, or None."""
    if not isinstance(rec, dict):
        return "not a JSON object"
    for key, kind in FIELDS.items():
        if key not in rec or isinstance(rec[key], bool) or not isinstance(rec[key], kind):
            return f"field {key} is missing or has the wrong type"
    for key, kind in OPTIONAL.items():           # True is an int too, so only a bool field takes one
        if key in rec and (isinstance(rec[key], bool) and kind is not bool or not isinstance(rec[key], kind)):
            return f"field {key} has the wrong type"
    if rec["name"] != name:
        return "the name does not match the file name"
    if reserved(name):
        return f"the name {name} is reserved"
    if not 1 <= rec["network"] <= 254:
        return "network must be 1 to 254"
    if rec["orca_port"] != ORCA_BASE + rec["network"]:
        return f"orca_port must be {ORCA_BASE} + network"
    if not IMAGE.fullmatch(rec["image"]) or rec["build"] is not None and not IMAGE.fullmatch(rec["build"]):
        return "invalid image or build"
    if rec["memory_mib"] < 1024 or rec["data_disk_gib"] < 1:
        return "memory_mib or data_disk_gib too small"
    if not all(isinstance(o, str) for o in rec["github_owners"]):
        return "github_owners must be a list of names"
    days = rec.get("container_image_cleanup_days", CLEANUP_DEFAULT[1])
    if not CLEANUP_DAYS[0] <= days <= CLEANUP_DAYS[1]:
        return f"container_image_cleanup_days must be {CLEANUP_DAYS[0]} to {CLEANUP_DAYS[1]}"
    if list_records.HOLD_KEY in rec and list_records.hold_problem(rec[list_records.HOLD_KEY]):
        return list_records.hold_problem(rec[list_records.HOLD_KEY])
    why = vmenv.problem(rec["env"]) if "env" in rec else None
    if why:
        return f"env: {why}"
    why = vmenv.names_problem(rec["secrets"]) if "secrets" in rec else None
    if why:
        return f"secrets: {why}"
    if len(rec.get("env", {})) + len(rec.get("secrets", [])) > vmenv.MAX_VARIABLES:
        return f"more than {vmenv.MAX_VARIABLES} VM variables and secrets together"
    why = sshkeys.problem(rec["ssh_keys"]) if "ssh_keys" in rec else None
    return f"ssh_keys: {why}" if why else None


def secrets(rec):
    """The names of the VM's secrets (never their values: those are only in its secrets file)."""
    return list(rec.get("secrets", []))


def load(name):
    """The record of this VM; dies if the name is unknown or the record broken."""
    if not name:
        die("no VM given", error="vm_not_found")
    if not NAME.fullmatch(name):
        die("No such VM: " + clean(name, False)[:40], error="vm_not_found", vm=clean(name, False)[:40])
    f = footprint.record_file(name)
    try:
        with open(f, encoding="utf-8") as fh:
            rec = json.load(fh)
    except FileNotFoundError:
        die(f"No such VM: {name}", error="vm_not_found", vm=name)
    except OSError as e:
        die(f"{f}: {e.strerror}", error="action_failed", vm=name)
    except ValueError:
        rec = None
    why = problem(rec, name)
    if why:
        die(f"{f}: broken record ({why})", error="action_failed", vm=name)
    return rec


def scan():
    """The usable records ordered by network number, and (name, problem) for
    the others: broken records and VMs sharing a network."""
    records, problems = [], []
    for name in (f[:-5] for f in state_files.listdir(paths.REGISTRY) if f.endswith(".json") and NAME.fullmatch(f[:-5])):
        try:
            records.append(load(name))
        except Fail as f:
            problems.append((name, f.message))
    by_network = {}
    for r in records:
        by_network.setdefault(r["network"], []).append(r["name"])
    for network, shared in by_network.items():
        if len(shared) > 1:
            problems += [(n, f"network {network} given twice: {' and '.join(shared)}") for n in shared]
    records = sorted((r for r in records if len(by_network[r["network"]]) == 1), key=lambda r: r["network"])
    return records, problems


def all_records():
    """Every record ordered by network number. Dies on any problem, so nothing
    generates configuration from half a registry."""
    records, problems = scan()
    if problems:
        die(problems[0][1], error="action_failed", vm=problems[0][0])
    return records


def names():
    """The usable VMs; problems with the others go to stderr, so status and
    the like still show what works."""
    records, problems = scan()
    for _, problem in problems:
        print(f"agentbox: {problem}", file=sys.stderr, flush=True)
    return [r["name"] for r in records]


def save(rec):
    """Write a record (callers changing one hold its lock: vm_change.changing)."""
    why = problem(rec, rec.get("name"))
    if why:
        die(f"record for {rec.get('name')} invalid ({why})", error="action_failed")
    state_files.directory(paths.REGISTRY, 0o755, only_new=True)     # the token service reads it as agentbox-gh
    state_files.write_json(footprint.record_file(rec["name"]), rec)


def check(name):
    load(name)
    return name


def cleanup(rec):
    """(on, days) of the VM's Container image cleanup: the record's two fields, else the
    defaults of a record without them (on, 7 days)."""
    return (rec.get("container_image_cleanup", CLEANUP_DEFAULT[0]),
            rec.get("container_image_cleanup_days", CLEANUP_DEFAULT[1]))


def hold_seconds(rec):
    """The VM's own hold time (0 to list_records.MAX_HOLD_SECONDS), None without one: the
    Setting hold_seconds applies."""
    return rec.get(list_records.HOLD_KEY)


def ssh_access(rec):
    """Whether the VM has SSH access (ADR 0020); a record without the field has none."""
    return rec.get("ssh_access", False)


def ssh_keys(rec):
    return rec.get("ssh_keys", [])


def ssh_port(rec):
    return SSH_BASE + rec["network"]


def dom(name):
    return f"agentbox-{name}"


def host_ip(rec):
    return f"10.77.{rec['network']}.1"


def guest_ip(rec):
    return f"10.77.{rec['network']}.2"


def bridge(rec):
    """Linux limits interface names to 15 characters; longer names use the
    network number (names start with a letter, so the two never collide)."""
    return f"abox-{rec['name']}" if len(rec["name"]) <= 10 else f"abox-{rec['network']}"


def mac(rec):
    return "52:54:00:77:%02x:02" % rec["network"]


def orca_address(name):
    """Where Orca in the VM listens: (VM address, Orca port)."""
    rec = load(name)
    return guest_ip(rec), rec["orca_port"]
