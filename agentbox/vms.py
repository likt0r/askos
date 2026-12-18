"""Creating and deleting VMs.

`agentbox create` enters a VM into the registry with the lowest free network
number (Orca port = 6800 + network), starts it without Allowlist entries of its
own (or with a copy of another VM's), without SSH access and without SSH keys (or with a
copy of another VM's keys, each through the rules of add-ssh-key) and a System disk from its
Image, and brings up everything else through regenerate. It does not start the VM: `agentbox pair`
or the first Orca connection does, so a VM made for later costs no memory.

`agentbox delete` takes down everything regenerate made for a VM, deletes its
System disk and archives its Data disk unless told to delete it. It first moves
the record into a marker (footprint.delete_marker), so nothing wakes or
regenerates the VM any more; running it again finishes an interrupted delete.

Both hold the registry lock for their whole run, as regenerate does, so two
creates never pick the same network and no regenerate sees half a VM.

`agentbox set-memory` changes a VM's memory limit afterwards: the record, then the
libvirt definition. libvirt keeps a new definition of a running VM for its next
start, so the running VM keeps its memory until a Restart or Reset, or until a reboot
inside it, which ends QEMU and leaves it off for its next start. Nothing is changed
live: QEMU cannot raise the maximum of a running VM, and lowering its balloon would
take memory away from working agents. A paused VM is refused, its saved memory belongs to the old definition.

`agentbox set-container-image-cleanup` turns a VM's Container image cleanup on or off
and sets its days (1 to 365), two separate values in the record, so turning it off and
on again keeps the days. Whatever state the VM is in: nothing of the VM is touched, so
it takes effect the next time the cleanup runs. A record without the two fields means
on and 7 days, and only the field a call changes is written.

`agentbox set-hold-time` gives a VM its own hold time (0 to list_records.MAX_HOLD_SECONDS
seconds; 0 refuses at once), which wins over the Setting hold_seconds for that VM, and
`unset-hold-time` removes it, so the Setting applies again. Both write only the record: the VM's
proxy reads the field itself when the record changes, without a restart, whatever state the VM
is in, for connections it holds from then on.

`agentbox set-env`, `unset-env` and `env` change and show a VM's VM variables (vmenv.py):
the record, then the file QEMU passes into the VM at its next start. The domain names that
file and is not defined again, so a paused VM is not refused: it resumes with the variables
of its last boot and gets the new ones at its next Restart or Reset.

`agentbox set-secret` and `unset-secret` do the same for a VM's secrets: values the VM gets
like VM variables, which the Host never shows or logs. The record holds only their names,
the values live only in footprint.vm_secrets_file (root and the group that reads QEMU's files, 0640), which QEMU passes in as
fw_cfg opt/agentbox/secrets. set-secret reads the value from stdin, never from an argument,
so it stays out of shell history, `ps` and Activity; no message, answer or Activity entry
repeats it, and `env` and `describe` show the names only. No name is both a VM variable and a
secret, and vmenv.MAX_VARIABLES counts both together.
"""
import os
import re
import sys
import termios
import time

from . import activity, allowlist, footprint, generate, images, lifecycle, list_records, paths, registry, settings
from . import options, ssh_access, state_files, states, times, virsh, vm_change, vmenv
from .commands import Result, declare, outcome
from .credentials import OWNER
from .errors import Fail, die
from .registry import dom
from .sanitize import clean

MIN_MEMORY_MIB = 1024
MAX_MEMORY_MIB = 1048576             # when the Host's memory is unknown
MAX_DATA_DISK_GIB = 16384
# --- create ------------------------------------------------------------------

def _new_name(name):
    if not registry.NAME.fullmatch(name):
        die("invalid name: " + clean(name, False)[:40] +
            " (2 to 16 characters from a-z, 0-9 and -, starting with a letter)", error="invalid_name",
            name=clean(name, False)[:40])
    if registry.reserved(name):
        die(f"the name {name} is reserved", error="name_reserved", name=name)
    return name


def _image(name):
    """An Image with a Build on the Host (images.py)."""
    available = images.available()
    if name in available:
        return name
    if not available:
        die("no Image yet, first agentbox build base", error="image_has_no_build")
    die(f"No such Image: {clean(name, False)[:40]} (available: {', '.join(available)})", error="image_not_found",
        image=clean(name, False)[:40])


def _host_memory_mib():
    """The Host's memory: no VM may have more."""
    try:
        with open(paths.host("/proc/meminfo")) as f:
            m = re.search(r"^MemTotal:\s+(\d+) kB$", f.read(), re.MULTILINE)
    except OSError:
        m = None
    return int(m.group(1)) // 1024 if m else MAX_MEMORY_MIB


def _whole(value, what, low, high, error="invalid_argument"):
    """A whole number from low to high: text as given, or a default as a number."""
    if isinstance(value, int) and not isinstance(value, bool):
        n = value
    else:
        n = int(value) if re.fullmatch(r"[0-9]{1,9}", value) else None
    if n is None or not low <= n <= high:
        die(f"{what} must be a whole number from {low} to {high}", error=error, low=low, high=high)
    return n


def _number(opts, name, default, low, high, error="invalid_argument"):
    return _whole(opts.get(name, default), f"--{name}", low, high, error)


def _cleanup_days(value):
    """The days of the Container image cleanup: a whole number from 1 to 365 (the text an
    option was given, or an int default)."""
    if isinstance(value, bool) or not isinstance(value, int):
        value = int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value) else None
    if value is None or not registry.CLEANUP_DAYS[0] <= value <= registry.CLEANUP_DAYS[1]:
        die(f"Days for the Container image cleanup out of range "
            f"({registry.CLEANUP_DAYS[0]} to {registry.CLEANUP_DAYS[1]})", error="invalid_cleanup_days")
    return value


def _cleanup_on(value, default):
    """--container-image-cleanup on|off, or the Setting's default without the option."""
    if value is None:
        return default
    if value not in ("on", "off"):
        die("--container-image-cleanup must be on or off", error="invalid_argument",
            option="--container-image-cleanup")
    return value == "on"


def _cleanup_text(on, days):
    """The cleanup as people read it: "on, after 14 days" or "off (14 days)"."""
    return f"on, after {days} days" if on else f"off ({days} days)"


def _owners(names):
    for o in names:
        if not OWNER.fullmatch(o):
            die("invalid GitHub name: " + clean(o, False)[:40], error="invalid_github_owner",
                owner=clean(o, False)[:40])
    return list(dict.fromkeys(names))


def _free_network(records):
    """The lowest network number no VM uses, counting VMs still being deleted."""
    used = {r["network"] for r in records} | {m["record"]["network"] for m in footprint.being_deleted()}
    for n in range(1, 255):
        if n not in used:
            return n
    die("no free network left (at most 254 VMs)", error="no_free_network")


def _leftovers(rec):
    """What an earlier VM of this name left behind; a new VM must not take it over
    (its Claude token, placeholder or secrets, its Orca identity on the Data disk, a network with another
    number, a Workflow grant)."""
    name = rec["name"]
    files = [("Data disk", footprint.data_disk(name)), ("System disk", footprint.system_disk(name)),
             ("Claude token", footprint.claude_token_file(name)), ("Claude token", footprint.claude_placeholder_file(name)),
             ("Claude token", footprint.claude_placeholder_fw_cfg_file(name)), ("VM variables", footprint.vm_env_file(name)),
             ("secrets", footprint.vm_secrets_file(name)), ("SSH host key", footprint.ssh_host_key_file(name)),
             ("SSH host key", footprint.ssh_host_key_public_file(name)), ("SSH access", footprint.vm_ssh_file(name)),
             ("Observer", footprint.observer_dir(name)), ("Workflow grant", footprint.workflow_grant_file(name)),
             *(("units", f) for f in footprint.unit_files(rec))]
    found = list(dict.fromkeys(what for what, path in files if os.path.lexists(path)))
    if _known(virsh.domain_uuid, name):
        found.append(f"VM {dom(name)}")
    if _known(virsh.network_info, name):
        found.append(f"network {dom(name)}")
    return found


def _known(lookup, name):
    """Whether libvirt answers the lookup for the VM; False when it has nothing or cannot tell."""
    try:
        return lookup(name) is not None
    except Fail:
        return False


def create(parsed, say):
    """agentbox create <vm> [--image I] [--memory-mib N] [--data-disk-gib N]
    [--container-image-cleanup on|off] [--container-image-cleanup-days N] [--owner O]...
    [--copy-allowlist-from VM] [--copy-ssh-keys-from VM] [--json]: says its progress; the said
    lines are the "message" of its result (cli.show)"""
    name = _new_name(parsed.positional[0])
    defaults = settings.load()     # the defaults for new VMs (Settings)
    image = _image(parsed.values.get("image", defaults["default_image"]))
    memory = _number(parsed.values, "memory-mib", defaults["default_memory_mib"], MIN_MEMORY_MIB, _host_memory_mib(),
                     "invalid_memory")
    disk = _number(parsed.values, "data-disk-gib", defaults["default_data_disk_gib"], 1, MAX_DATA_DISK_GIB)
    cleanup = _cleanup_on(parsed.values.get("container-image-cleanup"), defaults["default_container_image_cleanup"])
    cleanup_days = _cleanup_days(parsed.values.get("container-image-cleanup-days",
                                          defaults["default_container_image_cleanup_days"]))
    owners = _owners(parsed.values.get("owner", []))
    source = parsed.values.get("copy-allowlist-from")
    ssh_source = parsed.values.get("copy-ssh-keys-from")
    with state_files.locked(paths.REGISTRY):
        records = registry.all_records()         # a broken registry stops create, as it stops regenerate
        generate.ports_free()                    # so does a service holding the resolver's or the proxy's ports
        for given in (source, ssh_source):
            if given is not None and given not in [r["name"] for r in records]:
                die("No such VM: " + clean(given, False)[:40], error="vm_not_found", vm=clean(given, False)[:40])
        if os.path.exists(footprint.record_file(name)):
            die(f"{name} exists already", error="vm_exists", vm=name)
        if os.path.exists(footprint.delete_marker(name)):
            die(f"{name} is being deleted, first finish agentbox delete {name} --confirm {name}",
                error="vm_being_deleted", vm=name)
        n = _free_network(records)
        rec = {"name": name, "network": n, "orca_port": registry.ORCA_BASE + n, "image": image, "build": None,
               "memory_mib": memory, "data_disk_gib": disk, "container_image_cleanup": cleanup,
               "container_image_cleanup_days": cleanup_days, "github_owners": owners,
               "created": times.iso(time.time())}
        left = _leftovers(rec)
        if left:
            die(f"{name}: leftovers of an earlier VM exist ({', '.join(left)}), remove them first",
                error="vm_leftovers", vm=name, leftovers=left)
        keys, refused = [], []
        if ssh_source is not None:
            # SSH access stays off; regenerate makes the host key for the keys (generate.vm_ssh)
            found, refused = ssh_access.keys_of(next(r for r in records if r["name"] == ssh_source))
            ssh_keys, keys, more = ssh_access.copy_keys([], found, activity.actor())
            refused += more
            if ssh_keys:
                rec["ssh_keys"] = ssh_keys
        copied = allowlist.start_vm(name, source)
        state_files.remove(footprint.open_web_file(name))
        registry.save(rec)
        ssh_access.record_copied(name, ssh_source, keys)
        say(f"{name}: entered into the registry (network {n}, Orca port {rec['orca_port']})")
        if source:
            say(f"{name}: {copied} Allowlist entries copied from {source}")
        if ssh_source:
            say(f"{name}: {len(keys)} SSH keys copied from {ssh_source}"
                + (f", SSH access is off (agentbox set-ssh {name} on)" if keys else ""))
            for k in refused:
                say(f"{name}: {ssh_access.label(k)} not copied: {k['message']}")
        todo = f"agentbox reset {name} --no-start and agentbox regenerate finish it"
        try:
            lifecycle.reset(name, False, say)
            todo = "agentbox regenerate finishes it"
            result = generate.apply()
        except Fail as f:
            text = f.message.rstrip("\n") if f.raw else f"agentbox: {f.message}"
            raise Fail(f"{text}\nagentbox: {name} is registered, but not completely set up: {todo} "
                       f"(or agentbox delete {name} --confirm {name})", f.exit, error=f.error, raw=True,
                       **{**f.params, "vm": name})
    for line in generate.report(result):
        say(line)
    say(f"{name} created. Pair with: agentbox pair {name} (starts the VM)")
    return Result({"vm": name, **{k: rec[k] for k in ("network", "orca_port", "image", "memory_mib",
                                                     "data_disk_gib", "container_image_cleanup",
                                                     "container_image_cleanup_days", "github_owners")},
                   "allowlist_from": source, "ssh_keys_from": ssh_source,
                   "ssh_keys": [{"fingerprint": k["fingerprint"], "name": k["name"], "type": k["type"]}
                                for k in keys]})


# --- delete ------------------------------------------------------------------

def delete(parsed, say):
    """agentbox delete <vm> --confirm <vm> [--delete-data-disk] [--json]: says its progress, as
    create does"""
    name = parsed.positional[0]
    if not registry.NAME.fullmatch(name):
        die("No such VM: " + clean(name, False)[:40], error="vm_not_found", vm=clean(name, False)[:40])
    if parsed.values.get("confirm") != name:
        die(f"deleting only with --confirm {name}", error="confirmation_required", vm=name)
    data, archive, resumed = footprint.delete(name, "delete-data-disk" in parsed.values, say)
    say(f"{name} deleted")
    return Result({"vm": name, "data_disk": data, "archive": archive, "resumed": resumed})


# --- set-memory --------------------------------------------------------------

def set_memory(parsed):
    """agentbox set-memory <vm> <mib> [--json]: the VM's memory limit, from 1024 MiB up to
    the Host's memory; applies at the VM's next start, so a running VM at its next
    Restart or Reset. Refused while the VM is paused."""
    name = registry.check(parsed.positional[0])
    memory = _whole(parsed.positional[1], "memory limit (MiB)", MIN_MEMORY_MIB, _host_memory_mib(), "invalid_memory")
    # the registry lock: no regenerate defines the domain meanwhile; the lifecycle lock: no Pause,
    # start or Reset between the check and the new definition (vm_change)
    with vm_change.changing(name, registry_lock=True, lifecycle=True) as change:
        if states.has_pause(name):
            die(f"{name} is paused, its saved memory belongs to the previous memory limit: "
                f"first resume it (agentbox start {name}), then try again", error="vm_paused", vm=name)
        before = change.before["memory_mib"]
        rec = change.save({**change.before, "memory_mib": memory})
        with change.applying("memory_not_applied", f"memory limit {memory} MiB saved", "the VM was not defined again",
                             params={"memory_mib": memory}):
            defined = generate.domain(rec)
        changed = before != memory or defined is not None
        state, applies = change.applies(changed)
    what = f"{name}: memory limit " + (f"{before} -> {memory} MiB" if before != memory else f"{memory} MiB")
    if not changed:
        activity.unchanged()
        message = f"{name}: memory limit stays {memory} MiB"
    elif applies == "next_start":
        message = f"{what}, applies from the next start"
    else:
        message = (f"{what}, applies from the next Restart (agentbox restart {name}) or Reset; "
                   f"until then the running VM keeps its memory")
    return outcome(message, vm=name, memory_mib=memory, previous_mib=before, changed=changed, state=state,
                   applies=applies)


# --- set-container-image-cleanup ----------------------------------------------

def set_container_cleanup(parsed):
    """agentbox set-container-image-cleanup <vm> [on|off] [--days N] [--json]: the VM's
    Container image cleanup, on or off and after how many days an unused Container image
    goes (1 to 365). Whatever state the VM is in; takes effect the next time the cleanup
    runs. A call that changes nothing records nothing."""
    # the VM and on or off, or --days, or both (the declaration)
    if len(parsed.positional) == 2 and parsed.positional[1] not in ("on", "off"):
        die("expected on or off, not " + clean(parsed.positional[1], False)[:60], error="invalid_argument")
    name = registry.check(parsed.positional[0])
    on = parsed.positional[1] == "on" if len(parsed.positional) == 2 else None
    days = _cleanup_days(parsed.values["days"]) if "days" in parsed.values else None
    with vm_change.changing(name, registry_lock=True) as change:     # no regenerate reads a half-changed registry
        before_on, before_days = registry.cleanup(change.before)
        now = (before_on if on is None else on, before_days if days is None else days)
        changes = {}
        if on is not None and on != before_on:
            changes["container_image_cleanup"] = on
        if days is not None and days != before_days:
            changes["container_image_cleanup_days"] = days
        if changes:
            change.save({**change.before, **changes})
        else:
            activity.unchanged()
    activity.result(enabled="true" if now[0] else "false", days=now[1])
    changed = bool(changes)
    was = f"after {before_days} days" if before_on else f"off, {before_days} days"
    message = (f"{name}: Container image cleanup stays {_cleanup_text(*now)}" if not changed else
               f"{name}: Container image cleanup {_cleanup_text(*now)} (was {was})")
    return outcome(message, vm=name, container_image_cleanup=now[0], container_image_cleanup_days=now[1],
                   previous={"container_image_cleanup": before_on, "container_image_cleanup_days": before_days},
                   changed=changed)


# --- set-hold-time, unset-hold-time --------------------------------------------

def _hold_text(seconds):
    """A VM's own hold time as people read it, None meaning none (the Setting applies)."""
    if seconds is None:
        return f"the Setting {list_records.HOLD_KEY}"
    return "0 s (refused at once)" if seconds == 0 else f"{seconds} s"


def _change_hold(name, seconds):
    """Write the VM's own hold time (None: remove it); the outcome of set- and unset-hold-time."""
    with vm_change.changing(name, registry_lock=True) as change:     # no regenerate reads a half-changed registry
        before = registry.hold_seconds(change.before)
        if seconds == before:
            activity.unchanged()
        else:
            rec = {k: v for k, v in change.before.items() if k != list_records.HOLD_KEY}
            change.save(rec if seconds is None else {**rec, list_records.HOLD_KEY: seconds})
    changed = seconds != before
    message = (f"{name}: hold time stays {_hold_text(seconds)}" if not changed else
               f"{name}: hold time {_hold_text(seconds)} (was {_hold_text(before)}), "
               f"for connections the proxy holds from now on")
    return outcome(message, vm=name, hold_seconds=seconds, previous=before, changed=changed)


def set_hold_time(parsed):
    """agentbox set-hold-time <vm> <seconds> [--json]: the VM's own hold time, 0 to
    list_records.MAX_HOLD_SECONDS seconds (0 refuses at once), in place of the Setting
    hold_seconds. Whatever state the VM is in; its proxy picks it up without a restart. A call
    that changes nothing records nothing."""
    name = registry.check(parsed.positional[0])
    seconds = _whole(parsed.positional[1], "hold time (seconds)", 0, list_records.MAX_HOLD_SECONDS,
                     "invalid_hold_seconds")
    return _change_hold(name, seconds)


def unset_hold_time(parsed):
    """agentbox unset-hold-time <vm> [--json]: removes the VM's own hold time, so the Setting
    hold_seconds applies to it again. A VM without one changes nothing and records nothing."""
    return _change_hold(registry.check(parsed.positional[0]), None)


# --- VM variables ------------------------------------------------------------

def _change_env(name, edit):
    """Apply edit(env) -> new env to the VM's VM variables: everything is checked first,
    then the record is saved, then the file QEMU passes in is written and the VM defined again
    if its definition changed (a domain from before VM variables lacks the fw_cfg entry, and
    an upgrade runs no regenerate). A variable the record has already may have a name refused
    since (vmenv.refused): it stays, never passed on. Holds the registry lock (no regenerate
    writes the file or defines the VM meanwhile), the record's lock and the lifecycle lock (no
    start or Pause between the change and the answer saying when it applies), as set-memory
    does (vm_change). Returns (before, after, state, applies, defined), defined as generate.domain."""
    with vm_change.changing(name, registry_lock=True, lifecycle=True) as change:
        rec = change.before
        before = dict(rec.get("env", {}))
        secrets = registry.secrets(rec)
        after = vmenv.check(edit(dict(before)), kept=before, besides=len(secrets))
        for n in after:
            if n in secrets and n not in before:
                die(f"{n} is a secret of {name}, a name cannot be both (agentbox unset-secret {name} {n} "
                    f"removes the secret)", error="env_name_is_secret", vm=name, name=n)
        if after != before:
            rec = change.save({**rec, "env": after})
        with change.applying("env_not_applied", "VM variables saved", "the file the VM reads was not written"):
            written = generate.vm_env(rec)
        with change.applying("env_not_applied", "VM variables saved", "the VM was not defined again"):
            defined = generate.domain(rec)
        state, applies = change.applies(after != before or written or defined == "domain")
    return before, after, state, applies, defined


def _what(before, after):
    """What changed, for the message: the names set and the names removed."""
    changed = [n for n in after if before.get(n) != after[n]]
    removed = [n for n in before if n not in after]
    parts = ([", ".join(changed) + " set"] if changed else []) + ([", ".join(removed) + " removed"] if removed else [])
    return "VM variables " + "; ".join(parts) if parts else "VM variables written again"


def _applies_message(name, said, applies, defined, what):
    """The message of a change the VM gets at its next start (VM variables, secrets): said,
    then when it applies."""
    if defined == "domain-postponed":
        # its saved memory belongs to the old definition (generate.domain); regenerate defines it
        # once the VM runs again, as for every other change of its definition
        return (f"{said}; the VM is paused, so it is defined again only once it no longer has a Pause "
                f"(agentbox start {name}, then agentbox regenerate), and the {what} apply from the "
                f"next Restart or Reset after that")
    if applies is None:
        return said
    if applies == "next_start":
        return f"{said}, applies from the next start"
    return (f"{said}, applies from the next Restart (agentbox restart {name}) or Reset; "
            f"until then the VM keeps the {what} it started with")


def _env_answer(name, before, after, state, applies, defined, what):
    """The result of set-env and unset-env."""
    said = f"{name}: VM variables unchanged" if applies is None else f"{name}: {what}"
    if applies is None:
        activity.unchanged()
    return outcome(_applies_message(name, said, applies, defined, "VM variables"), vm=name, env=after,
                   changed=applies is not None, state=state, applies=applies)


def set_env(parsed):
    """agentbox set-env <vm> NAME=VALUE [NAME=VALUE ...] [--replace] [--json]: add or change VM
    variables; --replace makes these the whole list (none: no VM variables)."""
    name = registry.check(parsed.positional[0])
    given = vmenv.pairs(parsed.positional[1:])
    replace = "replace" in parsed.values
    result = _change_env(name, lambda env: dict(given) if replace else {**env, **given})
    return _env_answer(name, *result, _what(*result[:2]))


def unset_env(parsed):
    """agentbox unset-env <vm> NAME [NAME ...] [--json]: remove VM variables; names the VM
    does not have change nothing."""
    name = registry.check(parsed.positional[0])
    names = [vmenv.valid_name(n) for n in parsed.positional[1:]]
    result = _change_env(name, lambda env: {k: v for k, v in env.items() if k not in names})
    return _env_answer(name, *result, _what(*result[:2]))


def env(parsed):
    """agentbox env <vm> [--json]: the VM's VM variables, names and values, and the names of its
    secrets, never their values."""
    name = registry.check(parsed.positional[0])
    rec = registry.load(name)
    variables, secrets = rec.get("env", {}), registry.secrets(rec)
    return Result({"vm": name, "env": variables, "refused": vmenv.refused(variables), "secrets": secrets,
                   "secrets_refused": vmenv.refused(dict.fromkeys(secrets))}, _env_text)


def _env_text(found):
    name, variables, secrets = found["vm"], found["env"], found["secrets"]
    if not variables and not secrets:
        yield f"{name}: no VM variables and no secrets"
        return
    # one line each; the values are text without line breaks (vmenv.check_value)
    for n, v in variables.items():
        yield f"{n}={clean(v, False)}"
    for n in secrets:
        yield f"{n} (secret, its value is not shown)"
    for n in found["refused"]:
        yield (f"{name}: {n} is not passed on to the VM: a Safeguard or Agent Box itself sets or reads it "
               f"(agentbox unset-env {name} {n} removes it)")
    for n in found["secrets_refused"]:
        yield (f"{name}: the secret {n} is not passed on to the VM: a Safeguard or Agent Box itself sets or "
               f"reads it (agentbox unset-secret {name} {n} removes it)")


# --- Secrets per VM ----------------------------------------------------------

def _read_secret(name, secret, opts):
    """The value of a secret from stdin: on a terminal (without --no-prompt) one line typed
    without echo, else all of stdin; one line break at its end is not part of it (a value
    has none, vmenv.check_value). Read before any lock is taken."""
    limit = vmenv.MAX_VALUE + 2              # the value and a line break (\r\n)
    stdin = sys.stdin.buffer
    if "no-prompt" not in opts and sys.stdin.isatty():
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        quiet = termios.tcgetattr(fd)
        quiet[3] &= ~termios.ECHO
        try:
            # echo off before the prompt, so nothing typed after it shows
            termios.tcsetattr(fd, termios.TCSAFLUSH, quiet)
            print(f"The value of the secret {secret} for {name} (it is not shown), then Enter:", file=sys.stderr,
                  flush=True)
            data = stdin.readline(limit + 1)
        finally:
            termios.tcsetattr(fd, termios.TCSAFLUSH, before)
            print(file=sys.stderr, flush=True)
    else:
        data = stdin.read(limit + 1)
    data = data[:-2] if data.endswith(b"\r\n") else data[:-1] if data.endswith(b"\n") else data
    if len(data) > vmenv.MAX_VALUE:
        die(f"the value of {secret} is longer than {vmenv.MAX_VALUE} bytes", error="secret_too_large",
            name=secret, max_bytes=vmenv.MAX_VALUE)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        die(f"the value of {secret} is not valid UTF-8", error="invalid_secret_value", name=secret)


def _change_secrets(name, edit):
    """Apply edit(rec, names, values) -> (names, values) to the VM's secrets, under the locks
    of _change_env. A secret that is added goes into the file before its name goes into the
    record, one that is removed leaves the record first: whatever dies in between leaves at
    most a value no name in the record points to, which regenerate removes from the file
    (generate.vm_secrets). Then the VM is defined again if its definition changed (a domain
    from before secrets lacks their fw_cfg entry). Returns (names before, names after,
    written, defined, state), defined as generate.domain, state the VM's (states.status) under
    the locks."""
    path = footprint.vm_secrets_file(name)
    with vm_change.changing(name, registry_lock=True, lifecycle=True) as change:
        rec = change.before
        before = registry.secrets(rec)
        try:
            values = generate.read_secrets(name)
        except OSError as e:
            die(f"{name}: {e.filename}: {e.strerror}", error="action_failed", vm=name)
        after, values = edit(rec, before, values)
        new = {k: v for k, v in rec.items() if k != "secrets"}
        if after:
            new["secrets"] = after

        def write(saved):
            if saved:
                with change.applying("secret_not_applied", "secrets saved", "the file the VM reads was not written"):
                    return generate.fw_cfg_file(path, generate.secrets_file(new, values))
            try:
                return generate.fw_cfg_file(path, generate.secrets_file(new, values))
            except (Fail, OSError) as e:
                die(f"{name}: the file of the secrets was not written, nothing changed: {vm_change.why(e)}",
                    error="action_failed", vm=name)

        if set(after) - set(before):
            written = write(False)
            change.save(new)
        else:
            if after != before:
                change.save(new)
            written = write(after != before)
        with change.applying("secret_not_applied", "secrets saved", "the VM was not defined again"):
            defined = generate.domain(new)
        state = states.status(name)
    return before, after, written, defined, state


def _secret_answer(name, secrets, changed, defined, state, said):
    """The result of set-secret and unset-secret: names only, never a value."""
    applies = vm_change.applies(state, changed or defined == "domain")
    if applies is None:
        activity.unchanged()
    message = _applies_message(name, f"{name}: {said}" if applies else f"{name}: secrets unchanged", applies,
                               defined, "secrets")
    return outcome(message, vm=name, secrets=secrets, changed=applies is not None, state=state, applies=applies)


def set_secret(parsed):
    """agentbox set-secret <vm> NAME [--no-prompt] [--json]: add a secret or replace its value,
    read from stdin. Setting a value counts as a change even when it is the stored one, so no
    answer tells whether a value was the one stored."""
    name = registry.check(parsed.positional[0])
    secret = vmenv.check_name(parsed.positional[1], vmenv.SECRET)
    value = vmenv.check_value(secret, _read_secret(name, secret, parsed.values), vmenv.SECRET)

    def change(rec, names, values):
        if secret in rec.get("env", {}):
            die(f"{secret} is a VM variable of {name}, a name cannot be both (agentbox unset-env {name} {secret} "
                f"removes the variable)", error="secret_name_is_env", vm=name, name=secret)
        after = names if secret in names else [*names, secret]
        vmenv.check_count(len(after), len(rec.get("env", {})), vmenv.SECRET)
        return after, {**values, secret: value}

    _, after, _, defined, state = _change_secrets(name, change)
    return _secret_answer(name, after, True, defined, state, f"secret {secret} set")


def unset_secret(parsed):
    """agentbox unset-secret <vm> NAME [--json]: remove a secret, its name and its value; a name
    the VM does not have changes nothing."""
    name = registry.check(parsed.positional[0])
    secret = vmenv.valid_name(parsed.positional[1], vmenv.SECRET)
    before, after, written, defined, state = _change_secrets(
        name, lambda rec, names, values: ([n for n in names if n != secret],
                                          {k: v for k, v in values.items() if k != secret}))
    return _secret_answer(name, after, before != after or written, defined, state,
                          f"secret {secret} removed" if secret in before else "secrets written again")


DECLARATIONS = {
    "create": declare(create, "agentbox create <vm> [--image I] [--memory-mib N] [--data-disk-gib N] [--owner O]... [--container-image-cleanup on|off] [--container-image-cleanup-days N] [--copy-allowlist-from VM] [--copy-ssh-keys-from VM] [--json]",
                      options={"image": True, "memory-mib": True, "data-disk-gib": True, "owner": options.MANY,
                               "container-image-cleanup": True, "container-image-cleanup-days": True,
                               "copy-allowlist-from": True, "copy-ssh-keys-from": True, "json": False},
                      control_room=True, option_exit=1, says=True,
                      describe=lambda a: activity.said(
                          "Create the VM" + (f" with Image {activity.name(a.values.get('image'), settings.IMAGE)}"
                                             if activity.name(a.values.get("image"), settings.IMAGE) else ""),
                          image=activity.name(a.values.get("image"), settings.IMAGE)),
                      help=("\n"
                            "new VM; network and Orca port are picked automatically"),
                      arguments=("<vm>",)),
    "delete": declare(delete, "agentbox delete <vm> --confirm <vm> [--delete-data-disk] [--json]",
                      options={"confirm": True, "delete-data-disk": False, "json": False}, control_room=True,
                      option_exit=1, says=True,
                       describe=lambda a: activity.said("Delete the VM and its Data disk", delete_data_disk=True)
                       if "delete-data-disk" in a.values else activity.said("Delete the VM"),
                      help=("\n"
                            "delete a VM; its Data disk is archived, or deleted with --delete-data-disk"),
                      arguments=("<vm>",)),
    "set-memory": declare(set_memory, "agentbox set-memory <vm> <mib> [--json]", options={"json": False},
                           control_room=True, option_exit=1,
                           describe=lambda a: activity.said(f"Memory limit {a.positional[1]} MiB", mib=a.positional[1])
                           if len(a.positional) > 1 and re.fullmatch(r"[0-9]{1,9}", a.positional[1])
                           else activity.said("Change the memory limit"),
                          help=("memory limit (1024 MiB up to the Host's memory); applies\n"
                                "from the next start, for a running VM after a Restart"),
                          arguments=("<vm>", "<mib>")),
    "set-container-image-cleanup": declare(
        set_container_cleanup, "agentbox set-container-image-cleanup <vm> [on|off] [--days N] [--json]",
        options={"days": True, "json": False}, control_room=True, option_exit=1,
         describe=lambda a: activity.said("Set the Container image cleanup"),
        help=("\n"
              "the VM's Container image cleanup: on or off, and after\n"
              "how many days an unused Container image goes (1 to 365);\n"
              "whatever state the VM is in"),
        help_column=53,
        arguments={"--days": ("<vm>", "[on|off]"), None: ("<vm>", "on|off")}),
    "set-hold-time": declare(
        set_hold_time, "agentbox set-hold-time <vm> <seconds> [--json]", options={"json": False},
        control_room=True, option_exit=1,
        describe=lambda a: activity.said(f"Hold time {a.positional[1]} s", seconds=a.positional[1])
        if len(a.positional) > 1 and re.fullmatch(r"[0-9]{1,9}", a.positional[1])
        else activity.said("Set the hold time"),
        help=("\n"
              "the VM's own hold time (0 to 120 seconds, 0 refuses at once) in place of the\n"
              "Setting hold_seconds; its proxy picks it up without a restart"),
        arguments=("<vm>", "<seconds>")),
    "unset-hold-time": declare(
        unset_hold_time, "agentbox unset-hold-time <vm> [--json]", options={"json": False},
        control_room=True, option_exit=1, describe=lambda a: activity.said("Hold time from the Settings"),
        help="remove the VM's own hold time; the Setting\nhold_seconds applies",
        arguments=("<vm>",)),
    "set-env": declare(set_env, "agentbox set-env <vm> NAME=VALUE [NAME=VALUE ...] [--replace] [--json]",
                       options={"replace": False, "json": False}, control_room=True, option_exit=1,
                       describe=activity.describe_set_env,
                       help=("\n"
                             "add or change VM variables (--replace: these are all of them); names a Safeguard or\n"
                             "Agent Box reads are refused; applies from the next start, for a running VM after a Restart"),
                       arguments={"--replace": ("<vm>", "[NAME=VALUE ...]"), None: ("<vm>", "NAME=VALUE", "[NAME=VALUE ...]")}),
    "unset-env": declare(unset_env, "agentbox unset-env <vm> NAME [NAME ...] [--json]", options={"json": False},
                         describe=activity.describe_unset_env, option_exit=1,
                         help="remove VM variables; applies like set-env",
                         arguments=("<vm>", "NAME", "[NAME ...]")),
    "env": declare(env, "agentbox env <vm> [--json]", options={"json": False}, read_only=True,
                   option_exit=1,
                   help=("the VM's VM variables (environment variables for orca\n"
                         "serve, agents, terminals and shells) and the names of\n"
                         "its secrets"),
                   arguments=("<vm>",)),
    "set-secret": declare(set_secret, "agentbox set-secret <vm> NAME [--no-prompt] [--json]",
                          options={"no-prompt": False, "json": False}, control_room=True,
                          option_exit=1, hide_arguments=True,
                          describe=activity.describe_secret("Set the secret", "Set a secret"),
                          help=("\n"
                                "add a secret or replace its value, read from stdin (typed without echo on a terminal):\n"
                                "the VM gets it like a VM variable, the Host never shows or logs it; applies like set-env"),
                          arguments=("<vm>", "NAME")),
    "unset-secret": declare(unset_secret, "agentbox unset-secret <vm> NAME [--json]", options={"json": False},
                            control_room=True, option_exit=1, hide_arguments=True,
                            describe=activity.describe_secret("Remove the secret", "Remove a secret"),
                            help="remove a secret; applies like set-env",
                            arguments=("<vm>", "NAME")),
}
