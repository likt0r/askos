"""Paired devices of a VM's Orca: list them, revoke all of them (#19).

What Orca supports (checked in its CLI and bundled code, see ARCHITECTURE.md):
the CLI and the runtime RPC have no command to list or remove Paired devices;
only the desktop GUI does (Settings > Mobile). Orca keeps them in
orca-devices.json in its data directory in the VM, its identity in
orca-e2ee-keypair.json next to it. So:

- Listing reads orca-devices.json inside the VM through a fixed wrapper in the
  Image (agentbox-devices, ADR 0004; no shell, time limit), never a disk. The
  wrapper leaves out tokens. The Observer is the device the Host's own Orca
  data directory names as its paired device; it is marked and not removable.
- Removing a single device is not possible without stopping Orca and editing
  its registry, which Orca overwrites while it runs; `unpair` therefore only
  explains that. Revoking all is: the wrapper stops Orca, deletes registry and
  key and starts it again, so Orca has a new identity and every device must
  pair again. The Host re-pairs itself as Observer when it was one.

`agentbox watch` compares the list with the one it saw last (watched()), for each running VM
whose Orca answers, and records a device that paired or is gone in Activity. What it saw is kept
per VM (footprint.paired_devices_file), across restarts of watch and starts of the VM: a VM
wakes on a connection to Orca, so a device that pairs before watch's first look in a start is
recorded all the same. Only the first look at a VM, with no set yet, records nothing. The
Observer is compared by its id like any device but has no entry, also under an id it had
before: it has its own (`observe`). A revoke and `observe` hold the file's lock while they
change the devices, and watch skips a VM whose lock is held; a revoke leaves the set empty, so
its devices gone have no entries of their own and a device that pairs after it has one.

Pairing codes never leave this module: the new code is only used to re-pair the
Observer, and every message passes through sanitize.clean.

Exit codes: those of guest.py; 2 invalid usage.
"""
import json
import os
import re
import subprocess
import sys

from . import activity, footprint, guest, journal, lifecycle, state_files, times
from .commands import Result, declare
from .errors import Fail, die
from .registry import check
from .sanitize import clean

DEVICES = "/usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-devices"
LIST_LIMIT = 20
REVOKE_LIMIT = 45                    # two systemctl calls of 20 s in the wrapper
DEVICE_ID = r"[A-Za-z0-9_-]{1,64}"
# entries per VM and look of watch: the registry is a file of the agent user in the VM, which
# anything in the VM can rewrite; changes beyond these are compared again in the next look
MAX_ENTRIES = 10


def _iso(ms):
    if not ms:
        return None
    try:
        return times.iso(ms / 1000)
    except (OverflowError, OSError, ValueError):
        return None


def observer_ids(ctx):
    """Device IDs the Host's own Orca data directory names as its paired device(s).
    None when the Host is no Observer of this VM (no data directory)."""
    d = footprint.observer_dir(ctx)
    if not os.path.isdir(d):
        return None
    ids = set()

    def walk(v):
        if isinstance(v, dict):
            p = v.get("pairedDeviceId")
            if isinstance(p, str):
                ids.add(p)
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(state_files.read_json(os.path.join(d, "orca-environments.json")))
    return ids


def devices(ctx):
    """The VM's Paired devices as public dicts, newest pairing first. The guest agent has
    LIST_LIMIT + 10 s for the whole list, however slowly it answers (guest.execute)."""
    out, _ = guest.run_in_vm(ctx, ["list"], DEVICES, LIST_LIMIT)
    try:
        rows = json.loads(out)["devices"]
        if not isinstance(rows, list):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        die(f"{ctx}: unexpected answer from the device list in the VM", 6, error="action_failed", vm=ctx)
    observer = observer_ids(ctx)
    result = []
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str):
            continue
        result.append({
            "id": clean(r["id"], False)[:64],
            "name": clean(str(r.get("name") or ""), False)[:128],
            "scope": "runtime" if r.get("scope") == "runtime" else "mobile",
            "paired_at": _iso(r.get("paired_ms")),
            "last_seen_at": _iso(r.get("last_seen_ms")),
            "observer": bool(observer) and r["id"] in observer,
            "removable": False,      # Orca offers no removal of a single device to us (module docstring)
        })
    result.sort(key=lambda d: d["paired_at"] or "", reverse=True)
    return result, observer


# --- what watch saw ---------------------------------------------------------------------

def _seen(rec):
    """The devices of the file's record {id: {"name", "scope", "observer"}}, or None (no set to
    compare with)."""
    if not isinstance(rec, dict) or not isinstance(rec.get("devices"), dict):
        return None
    out = {}
    for i, d in rec["devices"].items():
        if not (isinstance(d, dict) and isinstance(d.get("name"), str) and d.get("scope") in ("mobile", "runtime")):
            return None
        out[i] = {"name": d["name"], "scope": d["scope"], "observer": d.get("observer") is True}
    return out


def _keep(ctx, seen):
    state_files.write_json(footprint.paired_devices_file(ctx), {"devices": seen}, indent=None)


def watched(ctx, actor):
    """watch's look at the Paired devices of the running VM: a device that paired since its last
    look, also in an earlier start of the VM, or is gone, gets an Activity entry (kind
    `pairing`), at most MAX_ENTRIES per look, the Observer none. The first look at the VM (no
    set yet) only keeps what it saw. The set is written before the entries, so a device is
    recorded once, and none while the file cannot be written; a device whose entry the journal
    did not take is written back as the set had it, so the next look records it (unless that
    write fails too: it raises, and the entry is lost). Nothing when a
    revoke or `observe` holds the file's lock; a list that cannot be read raises, and the set
    stays."""
    path = footprint.paired_devices_file(ctx)
    with state_files.locked_unless_held(path) as free:
        if not free:
            return
        rows, _ = devices(ctx)
        before = _seen(state_files.json_object(path))
        was = before or {}
        # an id that was the Observer stays one: the Host pairs again under a new id (observe),
        # and its old one may stay in Orca's list
        now = {d["id"]: {"name": d["name"], "scope": d["scope"],
                         "observer": d["observer"] or was.get(d["id"], {}).get("observer", False)} for d in rows}
        if before is None:
            _keep(ctx, now)
            return
        changes = ([("added", i) for i, d in now.items() if i not in before and not d["observer"]]
                   + [("removed", i) for i, d in before.items() if i not in now and not d["observer"]])
        kept = dict(now)
        for change, i in changes[MAX_ENTRIES:]:        # left for the next look
            if change == "added":
                del kept[i]
            else:
                kept[i] = before[i]
        if kept != before:
            _keep(ctx, kept)
        missed = []
        for change, i in changes[:MAX_ENTRIES]:
            if change == "added":
                sent = activity.record("pairing", "pairing.device-added", "Device paired with Orca: "
                                       f"{now[i]['name'] or 'no name'} ({i}, {now[i]['scope']})", ctx, actor=actor,
                                       params={"id": i, "name": now[i]["name"], "scope": now[i]["scope"]})
            else:
                sent = activity.record("pairing", "pairing.device-removed", "Paired device gone from Orca: "
                                       f"{before[i]['name'] or 'no name'} ({i}, {before[i]['scope']})", ctx,
                                       actor=actor,
                                       params={"id": i, "name": before[i]["name"], "scope": before[i]["scope"]})
            if sent != journal.SENT:
                missed.append((change, i))
        # an entry the journal did not take: that device goes back to how the set had it, so the
        # next look records it
        for change, i in missed:
            if change == "added":
                del kept[i]
            else:
                kept[i] = before[i]
        if missed:
            _keep(ctx, kept)


def changing(ctx):
    """The lock of the VM's Paired devices for a command that changes them (a revoke, `observe`):
    watch compares nothing while it is held."""
    return state_files.locked(footprint.paired_devices_file(ctx))


def pairings(parsed):
    """agentbox pairings <vm> [--json]"""
    ctx = check(parsed.positional[0])
    rows, observer = devices(ctx)

    def text(data):
        if not data["devices"]:
            yield f"{ctx}: no Paired devices"
        for d in data["devices"]:
            mark = "  [Observer, not removable]" if d["observer"] else ""
            yield (f"{d['id']}  {d['name'] or '-'}  paired {d['paired_at'] or '?'}  "
                   f"last seen {d['last_seen_at'] or 'never'}{mark}")
    return Result({"vm": ctx, "devices": rows, "observer_known": observer is not None, "single_removal": False},
                  text)


def unpair(parsed):
    """agentbox unpair <vm> <device-id> [--json]: always a refusal, Orca cannot do it."""
    ctx = check(parsed.positional[0])
    device = parsed.positional[1]
    if not re.fullmatch(DEVICE_ID, device):
        die(f"{ctx}: invalid device ID", 2, error="device_not_found", vm=ctx)
    rows, _ = devices(ctx)
    hit = next((d for d in rows if d["id"] == device), None)
    if hit is None:
        die(f"{ctx}: no such device: {device}", 2, error="device_not_found", vm=ctx, device=device)
    if hit["observer"]:
        die(f"{ctx}: this is the Observer (the Host), it cannot be removed", 2, error="observer_not_removable",
            vm=ctx, device=device)
    die(f"{ctx}: Orca cannot remove a single device; revoke all pairings: "
        f"agentbox revoke-pairings {ctx} --confirm {ctx}", 2, error="unpair_unsupported", vm=ctx, device=device)


def revoke_all(parsed, say):
    """agentbox revoke-pairings <vm> --confirm <vm> [--json]: says its progress. When the Host
    was Observer and cannot pair again, the result is printed all the same, and the command
    fails after it (exit 8)."""
    ctx = check(parsed.positional[0])
    if parsed.values.get("confirm") != ctx:
        die(f"revoking only with --confirm {ctx}", 2, error="confirmation_required", vm=ctx)
    observer = footprint.observer_dir(ctx)
    was_observer = os.path.isdir(observer)
    with changing(ctx):
        old = guest.boot_codes(ctx)            # codes of the old identity are no use afterwards
        out, _ = guest.run_in_vm(ctx, ["revoke-all"], DEVICES, REVOKE_LIMIT)
        try:
            removed = json.loads(out)["removed"]
        except (ValueError, KeyError, TypeError):
            die(f"{ctx}: unexpected answer to revoking in the VM", 6, error="action_failed", vm=ctx)
        if not removed:
            die(f"{ctx}: Orca has no pairing data (nothing revoked); Orca was restarted", 6, error="no_pairings",
                vm=ctx)
        # every device is gone, which this command's entry says: watch compares the next list with
        # none. Bookkeeping only: a file that cannot be written is reported, the revoke goes on
        try:
            _keep(ctx, {})
        except Fail as f:
            print(f"agentbox: {f.message.strip()}", file=sys.stderr, flush=True)
        say(f"{ctx}: all pairings revoked, Orca has a new identity; every device must pair again")
        repaired = None
        if was_observer:
            code = guest.find_code(ctx, exclude=old)
            lifecycle.orca_cli(ctx, "environment", "rm", "--environment", ctx,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            r = lifecycle.orca_cli(ctx, "environment", "add", "--name", ctx, "--pairing-code", code,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            repaired = r.returncode == 0
            say(f"{ctx}: the Host is Observer again" if repaired
                else f"{ctx}: the Host could not pair again, repeat agentbox observe {ctx}")
    failure = Fail("Observer not paired again", 8, error="action_failed", vm=ctx) if repaired is False else None
    return Result({"vm": ctx, "observer_repaired": repaired}, failure=failure)


DECLARATIONS = {
    "pairings": declare(pairings, "agentbox pairings <vm> [--json]", options={"json": False},
                         read_only=True, control_room=True,
                        help="Paired devices (the Observer marked, not removable)",
                        arguments=("<vm>",)),
    "unpair": declare(unpair, "agentbox unpair <vm> <device> [--json]", options={"json": False},
                       control_room=True, kind="pairing",
                       describe=lambda a: activity.said("Remove a single device"),
                      help="remove a single device: Orca does not support it",
                      arguments=("<vm>", "<device>")),
    "revoke-pairings": declare(revoke_all, "agentbox revoke-pairings <vm> --confirm <vm> [--json]",
                                options={"confirm": True, "json": False}, control_room=True, kind="pairing", says=True,
                                describe=lambda a: activity.said("Revoke all pairings"),
                               help=("\n"
                                     "revoke all pairings (new Orca identity); the Host pairs again as Observer"),
                               arguments=("<vm>",)),
}
