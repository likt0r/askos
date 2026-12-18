"""A VM's lifecycle: status, start, wake, Pause, Reset, Restart, Focus, the
Reset check of the Maintenance window and the Host as Observer of the VM's Orca.

Where the Bash version let a failing program (virsh, qemu-img, the Orca CLI) end
the command (`set -e`), the port passes that program's own error message through
unchanged and exits with its exit code, instead of adding an `agentbox:` line.
"""
import collections
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

from . import activity, footprint, guest, hostfacts, images, paths, programs, registry, responding, sanitize, settings
from . import ssh_access, state_files, states, virsh
from .commands import Result, declare, outcome
from .registry import check
from .errors import Fail, die

ORCA_TIMEOUT = 20


def exit_on_failure(r):
    """When the program failed, end the command like `set -e` ended the Bash version: the
    failed program's own error message on stderr, then its exit code."""
    if r.returncode != 0:
        raise Fail(r.stderr or "", r.returncode or 1, error="action_failed", raw=True)


# --- what the Host knows about a VM -----------------------------------------


def _awk_number(s):
    """A field as awk reads it as a number: its numeric prefix, else 0."""
    m = re.match(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s)
    return float(m.group(0)) if m else 0.0


def _backing(ctx, missing):
    """File name of the Image Build the System disk was created from; None if unreadable."""
    info = programs.disk_info(footprint.system_disk(ctx))
    backing = info.get("backing-filename", missing) if info is not None else None
    return os.path.basename(backing) if isinstance(backing, str) else None


def _disk_mtime(ctx):
    try:
        return int(os.stat(footprint.system_disk(ctx)).st_mtime)
    except OSError:
        return None


def _days(seconds):
    """Whole days, truncated toward zero like shell arithmetic."""
    d = abs(seconds) // 86400
    return d if seconds >= 0 else -d


def _established(ip, port):
    """Established TCP connections from the Host to ip:port, or None when ss cannot tell."""
    try:
        r = subprocess.run(["ss", "-Htn", "state", "established", f"( dst {ip}:{port} )"],
                           capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.count("\n") if r.returncode == 0 else None


def gui_connections(ctx):
    """Established TCP connections to the VM's Orca (a laptop's GUI is attached),
    or None when ss cannot tell."""
    return _established(*registry.orca_address(ctx))


def ssh_connections(ctx):
    """Established TCP connections to port 22 of the VM (an SSH session is open: through its
    SSH port, or straight from the Host), or None when ss cannot tell."""
    return _established(registry.guest_ip(registry.load(ctx)), 22)


# --- Orca in the VM, reached from the Host as its own Paired device ---------

def orca_cli(ctx, *args, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
    env = dict(os.environ, ORCA_USER_DATA_PATH=footprint.observer_dir(ctx))
    try:
        return subprocess.run([paths.ORCA, *args], stdout=stdout, stderr=stderr, text=True,
                              errors="replace", env=env, timeout=ORCA_TIMEOUT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "")
    except OSError as e:
        return subprocess.CompletedProcess(args, 127, "", f"{paths.ORCA}: {e.strerror}\n")


def agent_states(ctx):
    """Agent states according to Orca (its hooks in Claude, Codex, OpenCode) as
    {state: count} sorted by state, e.g. {"waiting": 2, "working": 1}; empty
    when no agent runs; None when unknown (no Observer, Orca not answering).
    The VM names the states, so each name is cleaned like all text from a VM, on
    one line without leading or trailing blanks and at most sanitize.MAX_FIELD
    characters; one that is empty then counts as "?"."""
    if not os.path.isdir(footprint.observer_dir(ctx)):
        return None
    r = orca_cli(ctx, "worktree", "ps", "--json", "--environment", ctx, stderr=subprocess.DEVNULL)
    # A failing Orca CLI means unknown. (The Bash version printed "?" twice
    # here, which broke `status`, and the Reset check went on to reset.)
    if r.returncode != 0:
        return None
    try:
        wts = json.loads(r.stdout)["result"]["worktrees"]
        c = collections.Counter(_state_name(a.get("state", "?")) for w in wts for a in w.get("agents") or [])
        return dict(sorted(c.items()))
    except Exception:
        return None


def _state_name(state):
    return " ".join(sanitize.clean(str(state), False).split())[:sanitize.MAX_FIELD] or "?"


def agents_json(states):
    """The shape `status --json` has always had: counts as strings, {} when unknown."""
    return {k: str(v) for k, v in (states or {}).items()}


def agents_text(states):
    """The Bash form: "waiting=2 working=1", "" without agents, "?" when unknown."""
    return "?" if states is None else " ".join(f"{k}={v}" for k, v in states.items())


# --- actions -----------------------------------------------------------------

class OrcaSilent(Fail):
    """wake gave up: Orca in the VM did not answer within the time limit. started: the
    wake started the VM; entry: who recorded the Activity entry of the incident the failure
    belongs to: "own" this wake, "other" another wake or watch, "none" no incident (the
    failure was not counted), None when the wakes file failed."""

    def __init__(self, message, started, entry, vm):
        super().__init__(message, error="orca_unavailable", vm=vm)
        self.started, self.entry = started, entry


# the actor of a wake from a connection to the VM's Orca port, and to its SSH port (generate.units)
ORCA_ACTOR = re.compile(r"Orca \((.{1,64})\)")
SSH_ACTOR = re.compile(r"SSH \((.{1,64})\)")


def wake(ctx):
    """Start the VM if needed and wait until its Orca accepts connections; for a connection to
    its SSH port, then hand it a pending change of its SSH access (_ssh_pending), before the
    connection is forwarded. True when the VM had to be started. While a Reset, Restart, Pause or delete runs,
    wait for it; then act on the state it left. The lock is not held while waiting
    for Orca. The outcome goes to the VM's wakes file (responding.py)."""
    with state_files.vm_lock(ctx):
        started = not states.running(ctx)
        if started:
            resumed = states.has_pause(ctx)
            ssh_access.before_start(ctx)  # never with a file that holds a removed SSH key
            responding.clear(ctx)         # the failed wakes of its last start are over
            exit_on_failure(virsh.start(ctx))
            if not resumed:               # it started anew with the file written from the record
                ssh_access.drop_pending(ctx)
    start = responding.start(ctx)         # the start of the VM this wake waits for
    waiting = responding.clock()
    addr = responding.orca_address(ctx)
    deadline = time.monotonic() + responding.wake_seconds()
    while time.monotonic() < deadline:
        try:
            socket.create_connection(addr, timeout=1).close()
        except OSError:
            time.sleep(1)
            continue
        _bookkeeping(responding.wake_reached, ctx, start)
        _ssh_pending(ctx)
        return started
    entry = _bookkeeping(_gave_up, ctx, start, waiting)
    raise OrcaSilent(f"{ctx}: Orca in the VM does not answer", started, entry, ctx)


def _ssh_pending(ctx):
    """For a connection to the VM's SSH port: a change of its SSH access it has not taken yet (a
    key removed while it was paused) goes into it now, under its lifecycle lock; Orca answering
    means guest-setup has finished. When that fails, the connection is refused, so that no
    removed key logs in. Any other wake (a connection to the Orca port) leaves it alone: it
    neither waits for the guest agent nor holds the lock for it, and goes on. A Build without
    the wrapper never takes it: it keeps the keys it started with until its next start
    (ssh_access.apply_pending), and the connection goes on with a message."""
    if not SSH_ACTOR.fullmatch(activity.actor()) or not ssh_access.pending(ctx):
        return
    with state_files.vm_lock(ctx):
        try:
            ssh_access.apply_pending(ctx)
        except Fail as f:
            if f.error != "ssh_missing":
                raise
            print(f"agentbox: {f.message}", file=sys.stderr, flush=True)


def _bookkeeping(step, ctx, *args):
    """The wakes file and its Activity entry must not decide a connection's outcome; None
    when they failed."""
    try:
        return step(ctx, *args)
    except Fail as f:
        print(f"agentbox: {f.message}", file=sys.stderr, flush=True)
        return None
    except OSError as e:                 # e.g. the file's lock
        print(f"agentbox: {footprint.wakes_file(ctx)}: {e.strerror or e}", file=sys.stderr, flush=True)
        return None


def _gave_up(ctx, start, waiting):
    """Count the failed wake; who recorded its incident's Activity entry (OrcaSilent.entry).
    The first that finds the VM not responding records an entry that says what does not
    answer (#54); the other failures are none (priv: about 1,870 in one night). A VM
    stopped, paused or started again meanwhile is not one that does not answer."""
    if not states.running(ctx):
        return "none"
    m = ORCA_ACTOR.fullmatch(activity.actor())
    return responding.wake_failed(ctx, start, waiting, m.group(1) if m else None,
                                  lambda: responding.record_incident(ctx, guest.ping(ctx, responding.PING_SECONDS)))


def pause(ctx, say):
    with state_files.vm_lock(ctx):
        if not states.running(ctx):
            return
        exit_on_failure(virsh.pause(ctx))
        responding.clear(ctx)
    say(f"{ctx} paused")


def stop(ctx):
    """Discard a Pause, shut the VM down and force it off if it is still running
    after the time limit; once it is off, its failed wakes are over. The caller holds
    the VM's lifecycle lock."""
    virsh.drop_pause(ctx)
    if states.running(ctx):
        exit_on_failure(virsh.shutdown(ctx))
        for _ in range(paths.tunable("AGENTBOX_SHUTDOWN_SECONDS", 60)):
            if not states.running(ctx):
                break
            time.sleep(1)
        if states.running(ctx):
            exit_on_failure(virsh.force_off(ctx))
    responding.clear(ctx)


def _check_chain(ctx, base):
    """A VM running on another Build than the one its System disk was just created from
    writes that Build's data into the new disk and no longer boots after its next cold
    start (#52): force it off."""
    if not states.running(ctx):
        return
    running = virsh.running_system_backing(ctx)
    if running is None or os.path.basename(running) == os.path.basename(base):
        return
    virsh.force_off(ctx)
    die(f"{ctx}: the VM ran on another Build ({os.path.basename(running)}) than its System disk "
        f"({os.path.basename(base)}) and was forced off; agentbox reset {ctx} again", error="build_mismatch", vm=ctx)


def reset(ctx, start, say):
    """Replace the System disk with a fresh copy of the VM's Image: the Build it is
    pinned to, else the Image's current Build (the Data disk stays)."""
    with state_files.vm_lock(ctx):
        _reset(ctx, start, say)


def reset_as_found(ctx, say):
    """A Reset that leaves the VM as it found it (the Resets of an Update, images.py): under
    its lifecycle lock, whether it runs is read and the Reset starts it again if it ran. When
    the Reset fails or is interrupted (KeyboardInterrupt) before the System disk is touched,
    a VM that ran is started again on its old disk; when it is interrupted after the new disk
    was made, on the new one. Returns (whether it ran, the disk file of the Build used)."""
    progress = {}
    with state_files.vm_lock(ctx):
        ran = states.running(ctx)
        try:
            base = _reset(ctx, ran, say, progress)
        except (Fail, KeyboardInterrupt) as e:
            safe = "disk" not in progress or (isinstance(e, KeyboardInterrupt) and "fresh" in progress)
            if ran and safe and not states.running(ctx) and _may_start(ctx) \
                    and virsh.start(ctx).returncode == 0:
                ssh_access.drop_pending(ctx)
                say(f"{ctx} started again" + ("" if "fresh" in progress else " (System disk unchanged)"))
            raise
    return ran, os.path.basename(base)


def _may_start(ctx):
    """ssh_access.before_start for a start after a failure: whether the VM may start; when it
    may not, why goes to stderr and the failure that came first is the one raised."""
    try:
        ssh_access.before_start(ctx)
    except Fail as f:
        print(f"agentbox: {f.message}", file=sys.stderr, flush=True)
        return False
    return True


def _own_system_disk(disk):
    """The System disk QEMU's: its user, and that user's own group (libvirt's dynamic ownership
    sets both while a VM runs). As root only; a missing user or group is no error here."""
    if os.geteuid() != 0:
        return
    facts = hostfacts.of(paths.DISTRIBUTION)
    try:
        shutil.chown(disk, facts["qemu_user"], facts["qemu_group"])
    except (OSError, LookupError):
        pass


def _reset(ctx, start, say, progress=None):
    """reset() for a caller that holds the VM's lifecycle lock; the disk file of the Build
    the System disk now comes from. `progress` gets "disk" once the System disk is being
    replaced and "fresh" once it is."""
    progress = {} if progress is None else progress
    stop(ctx)
    disk = footprint.system_disk(ctx)
    sys.stdout.flush()
    # no Build goes (images.prune) between choosing it and creating the disk on it
    with state_files.locked(paths.IMAGES):
        base = images.disk_for(registry.load(ctx))
        # a VM started meanwhile (not by agentbox, which waits for the lock) keeps using
        # the old disk's chain: never write a new header under it
        off, st = states.off(ctx)
        if not off:
            die(f"{ctx}: the VM is not off ({st}), the System disk stays unchanged", error="vm_not_off", vm=ctx,
                state=st)
        progress["disk"] = True
        programs.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", base, disk], None,
                     what="qemu-img create", vm=ctx)
    progress["fresh"] = True
    _own_system_disk(disk)
    say(f"{ctx}: fresh System disk ({os.path.basename(base)})")
    if start:
        try:
            ssh_access.before_start(ctx)
        except Fail as f:
            die(f"{ctx}: fresh System disk, but {f.message.removeprefix(f'{ctx}: ')}", error="reset_start_failed",
                vm=ctx)
        r = virsh.start(ctx)
        if r.returncode == 0:
            ssh_access.drop_pending(ctx)         # it started anew with the file written from the record
            say(f"{ctx} started")
        _check_chain(ctx, base)
        if r.returncode != 0:
            die(f"{ctx}: fresh System disk, but the start fails: {programs.summary(r)}", error="reset_start_failed",
                vm=ctx)
    return base


# --- commands ----------------------------------------------------------------

def _result(ctx):
    """The result of a lifecycle command: with --json the VM and its state afterwards, which
    only the JSON reads, and what it said as "message"; in text mode what it said."""
    return Result(lambda: {"vm": ctx, "state": states.status(ctx)})


def status(parsed):
    """agentbox status [--json]: the VMs, and what the Host lacks for its maintenance
    (maintenance.warnings): with --json under "host_warnings", only when there is something
    (no VM name has an underscore), in text after the table. Each reads only what it shows;
    the table's rows are printed as they are known."""
    from . import maintenance           # maintenance imports this module
    warnings = maintenance.warnings()

    def data():
        out = {}
        for ctx in registry.names():
            st = states.status(ctx)
            rss = virsh.memory_rss_kib(ctx)
            try:
                rss_kb = int(rss[0]) if rss and rss[0] else 0
            except ValueError:
                rss_kb = 0
            base = _backing(ctx, "") or ""
            since = _disk_mtime(ctx) or 0
            found = agent_states(ctx) if st == states.RUNNING else {}
            out[ctx] = {"state": st, "rss_kb": rss_kb, "base": base, "system_disk_since": since,
                        "agents": agents_json(found),
                        "agents_unknown": found is None,
                        "open_until": state_files.open_until(ctx),
                        "claude_token_since": state_files.claude_token_since(ctx),
                        "gui_connections": gui_connections(ctx)}
        if warnings:
            out["host_warnings"] = warnings
        return out

    def text(_):
        vms = registry.names()
        row = "{:<%d} {:<12} {:<10} {:<24} {:<8} {}" % max([6, *map(len, vms)])
        yield row.format("VM", "STATE", "RAM", "BASE-DISK", "SYS-AGE", "AGENTS")
        for ctx in vms:
            sys.stdout.flush()              # the rows before, while this one is read
            st = states.status(ctx)
            mem = "".join("%.1f GB" % (_awk_number(f) / 1048576) for f in virsh.memory_rss_kib(ctx))
            base = _backing(ctx, "-")
            now = int(time.time())
            mtime = _disk_mtime(ctx)
            age = _days(now - (mtime if mtime is not None else now))
            agents = agents_text(agent_states(ctx)) if st == states.RUNNING else "-"
            yield row.format(ctx, st, mem or "-", "-" if base is None else base, f"{age} days", agents or "none")
        sys.stdout.flush()                  # the last row, before the warnings are read
        for w in warnings:
            yield f"\nWarning: {w['message']}"
    return Result(data, text)


def start_cmd(parsed, say):
    """agentbox start <vm> [--json]: start without waiting for Orca. A VM resumed from its
    Pause (or one that runs) gets a pending change of its SSH access at once; one that starts
    anew reads it from fw_cfg, written first while a change is pending (ssh_access.before_start).
    When the VM does not take it, a message says so and the marker stays for the next connection
    (wake)."""
    ctx = check(parsed.positional[0])
    with state_files.vm_lock(ctx):
        if not states.running(ctx):
            resumed = states.has_pause(ctx)
            ssh_access.before_start(ctx)
            responding.clear(ctx)
            exit_on_failure(virsh.start(ctx))
            if not resumed:
                ssh_access.drop_pending(ctx)
        try:
            ssh_access.apply_pending(ctx)
        except Fail as f:
            print(f"agentbox: {f.message}", file=sys.stderr, flush=True)
    say(f"{ctx} is running")
    return _result(ctx)


def wake_cmd(parsed):
    """agentbox wake <vm> [--json]: start and wait until Orca answers. It says nothing: with
    --json its result as the others' (_result), without a message."""
    ctx = check(parsed.positional[0])
    # every Orca connection wakes the VM; only a wake that started it is Activity, and a
    # VM that does not answer once per incident (_gave_up), not once per connection. A
    # wake that started the VM and gave up is recorded as failed unless it recorded the
    # incident's entry itself (ADR 0007: who caused the start), and so is every wake that
    # gave up when the wakes file failed (as before it existed).
    try:
        started = wake(ctx)
    except OrcaSilent as e:
        if e.entry == "own" or (e.entry is not None and not e.started):
            activity.own_entry()
        raise
    if not started:
        activity.unchanged()
    return Result(lambda: {"vm": ctx, "state": states.status(ctx), "message": None})


def pause_cmd(parsed, say):
    """agentbox pause <vm> [--json]"""
    ctx = check(parsed.positional[0])
    pause(ctx, say)
    return _result(ctx)


def reset_cmd(parsed, say):
    """agentbox reset <vm> [--no-start] [--json]"""
    ctx = check(parsed.positional[0])
    reset(ctx, "no-start" not in parsed.values, say)
    return _result(ctx)


def restart_cmd(parsed, say):
    """agentbox restart <vm> [--json]: reboot, keeping the System disk."""
    ctx = check(parsed.positional[0])
    with state_files.vm_lock(ctx):
        stop(ctx)
        ssh_access.before_start(ctx)
        exit_on_failure(virsh.start(ctx))
        ssh_access.drop_pending(ctx)
    say(f"{ctx} restarted")
    return _result(ctx)


def focus_cmd(parsed, say):
    """agentbox focus <vm|off> [--json]: pause every other VM."""
    target = parsed.positional[0]
    if target != "off":
        check(target)
    others = [] if target == "off" else [vm for vm in registry.names() if vm != target]
    for other in others:
        pause(other, say)
    if target == "off":
        say("all VMs wake up again when needed")
    return Result(lambda: {"focus": target, "others": [{"vm": o, "state": states.status(o)} for o in others]})


def reset_check(say, warn):
    """The Reset check, the last step of the Maintenance window (maintenance.py): Reset VMs
    whose System disk is reset_age_days (Settings) old, and with auto_update on (#114) those
    whose Image has a newer current Build than their System disk (not those pinned to a
    Build), but only when they are idle; when in doubt (Orca not answering) postpone. Each VM
    on its own: one failing does not keep the others from being checked. Returns (one result
    per VM, the exit code of the first failure or 0); what it did goes to say(line), each
    failure to warn(line), and each VM's lines are the "message" of its result."""
    results = []
    failed = 0
    now = int(time.time())
    records, problems = registry.scan()
    for name, problem in problems:
        warn(f"agentbox: {problem}")
        results.append({"vm": name, "action": "failed", "reason": "error", "update": None,
                        "message": f"agentbox: {problem}"})
        _record_check(name, "failed", "error", None, problem, "action_failed")
        failed = failed or 1
    for ctx in (r["name"] for r in records):
        lines = []
        update = failure = None
        try:
            with state_files.vm_lock(ctx):
                values = settings.load()        # broken Settings fail each VM, in Activity
                update = _update_due(ctx) if values["auto_update"] else None
                action, reason = _check_one(ctx, now, _collected(say, lines), values["reset_age_days"], update)
        except Fail as f:
            # one VM failing must not keep the others from being checked
            failed = failed or f.exit
            text = f.message.strip() if f.raw else f"agentbox: {f.message}"
            if text:
                warn(text)
            lines.append(text)
            action, reason, failure = "failed", "error", f
        results.append({"vm": ctx, "action": action, "reason": reason,
                        "update": "-".join(update) if update else None,
                        "message": "\n".join(lines) if lines else None})
        _record_check(ctx, action, reason, update, lines[-1] if lines else "", failure and failure.error,
                      failure and failure.params)
    return results, failed


def _collected(say, lines):
    """say, keeping the lines said in `lines` as well."""
    def said(line):
        lines.append(line)
        say(line)
    return said


CHECK_REASONS = {"idle": "idle", "stopped": "the VM was off", "gui-connected": "a device is connected",
                 "ssh-connected": "an SSH session is open", "gui-unknown": "connected devices unknown",
                 "agents-working": "agents are working", "agents-unknown": "agent status unknown"}


def _record_check(ctx, action, reason, update, message, error=None, error_params=None):
    """Automatic Resets, postponed ones with their reason, and failures (with their error
    code) in Activity; VMs that were left alone are not. Parameters: the reason, and
    for a Reset onto a newer Build of the VM's Image (update: its Image and Build) the image
    and build. A done one then has the reason "update", a postponed one keeps why it was
    postponed (the VM's page words that)."""
    what = f"Automatic Reset onto Build {update[0]}-{update[1]}" if update else "Automatic Reset"
    build = {"image": update[0], "build": update[1]} if update else {}
    if action == "reset":
        activity.record("reset", "reset.automatic", f"{what} ({CHECK_REASONS[reason]})", ctx,
                        params={"reason": "update" if update else reason, **build})
    elif action == "postponed":
        activity.record("reset", "reset.postponed", f"{what} postponed ({CHECK_REASONS[reason]})",
                        ctx, params={"reason": reason, **build})
    elif action == "failed":
        activity.record("reset", "reset.failed",
                        f"{what} failed: {message.removeprefix('agentbox: ')}", ctx, "failed",
                        params={"reason": reason, **build}, error=error, error_params=error_params)


def _update_due(ctx):
    """(Image, Build) when the VM's Image has a newer current Build than the one its System
    disk came from, and the VM takes it at a Reset (no Build pin); else None, also when that
    is not known."""
    rec = registry.load(ctx)
    return images.behind(rec, _backing(ctx, "") or None, images.current(rec["image"]))


def _check_one(ctx, now, say, age_days, update):
    """What the daily check does with one VM: (action, reason). Due by age, or for an update
    (the newer Build it would take, else None)."""
    mtime = _disk_mtime(ctx) if os.path.isfile(footprint.system_disk(ctx)) else None
    if mtime is None:
        return "skipped", "no-system-disk"
    if update is None and _days(now - mtime) < age_days:
        return "skipped", "recent"
    what = f"Reset onto the new Build {update[0]}-{update[1]}" if update else "Reset"
    if not states.running(ctx):
        _reset(ctx, False, say)
        return "reset", "stopped"
    gui = gui_connections(ctx)
    if gui is None:
        say(f"{ctx}: {what} postponed (GUI connections unknown)")
        return "postponed", "gui-unknown"
    if gui > 0:
        say(f"{ctx}: {what} postponed (GUI connected)")
        return "postponed", "gui-connected"
    ssh = ssh_connections(ctx)
    if ssh is None:
        say(f"{ctx}: {what} postponed (SSH sessions unknown)")
        return "postponed", "gui-unknown"
    if ssh > 0:
        say(f"{ctx}: {what} postponed (SSH session open)")
        return "postponed", "ssh-connected"
    agents = agents_text(agent_states(ctx))
    if agents == "?" or "working=" in agents:
        say(f"{ctx}: {what} postponed (agents: {agents})")
        return "postponed", "agents-unknown" if agents == "?" else "agents-working"
    _reset(ctx, True, say)
    return "reset", "idle"


def observe(parsed):
    """agentbox observe <vm> [--json]: pair the Host with the VM's Orca as Observer."""
    ctx = check(parsed.positional[0])
    wake(ctx)
    d = footprint.observer_dir(ctx)
    try:
        state_files.directory(d, 0o700)
    except OSError as e:
        die(f"{d}: {e.strerror}", error="action_failed", vm=ctx)
    # the Host's device is in the VM's list before its own data directory names it the Observer:
    # watch compares nothing meanwhile (pairings.watched)
    with state_files.locked(footprint.paired_devices_file(ctx)):
        orca_cli(ctx, "environment", "rm", "--environment", ctx,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        code = guest.find_code(ctx)
        r = orca_cli(ctx, "environment", "add", "--name", ctx, "--pairing-code", code,
                     stdout=subprocess.DEVNULL, stderr=None)
    exit_on_failure(r)
    found = agent_states(ctx)
    return outcome(f"{ctx}: the Host observes Orca in the VM. Agents: {agents_text(found)}", vm=ctx,
                   agents=agents_json(found), agents_unknown=found is None)


DECLARATIONS = {
    "status": declare(status, "agentbox status [--json]", options={"json": False}, read_only=True),
    "start": declare(start_cmd, "agentbox start <vm> [--json]", options={"json": False},
                      control_room=True,
                      describe=lambda a: activity.said("Start"),
                     says=True, arguments=("<vm>",)),
    "wake": declare(wake_cmd, "agentbox wake <vm> [--json]", options={"json": False},
                    describe=lambda a: activity.said("Wake"),
                    arguments=("<vm>",)),
    "pause": declare(pause_cmd, "agentbox pause <vm> [--json]", options={"json": False},
                      control_room=True, describe=lambda a: activity.said("Pause"),
                     says=True, arguments=("<vm>",)),
    "reset": declare(reset_cmd, "agentbox reset <vm> [--no-start] [--json]",
                     options={"no-start": False, "json": False}, control_room=True,
                      describe=lambda a: activity.said("Reset without start", no_start=True)
                      if "no-start" in a.values else activity.said("Reset"),
                     help="fresh System disk from the VM's Image",
                     says=True, arguments=("<vm>",)),
    "restart": declare(restart_cmd, "agentbox restart <vm> [--json]", options={"json": False},
                        control_room=True, describe=lambda a: activity.said("Restart"),
                       says=True, arguments=("<vm>",)),
    "focus": declare(focus_cmd, "agentbox focus <vm|off> [--json]", options={"json": False},
                      control_room=True,
                      describe=lambda a: activity.said("Focus off", off=True) if a.positional and a.positional[0] == "off"
                      else activity.said(f"Focus on {a.positional[0] if a.positional else ''}",
                                         target=activity.name(a.positional[0] if a.positional else "")),
                     help="pause every other VM",
                     says=True, arguments=("<vm|off>",)),
    "observe": declare(observe, "agentbox observe <vm> [--json]", options={"json": False},
                        kind="pairing", describe=lambda a: activity.said("Pair the Host as Observer"),
                       help="pair the Host with Orca in the VM (for agent status)",
                       arguments=("<vm>",)),
}
