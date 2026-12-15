"""A VM's journal through its guest agent (ADR 0004).

journalctl runs inside the VM via guest-exec, through a wrapper in the Image
that only starts journalctl with a time limit (no shell). The Host neither
reads the VM's disk nor freezes it.

Exit codes: 2 invalid option, 3 VM not running, 4 guest agent not answering,
5 time limit, 6 journalctl failing in the VM, 7 no pairing code.
"""
import base64
import datetime
import json
import math
import os
import re
import time

from . import paths, state_files, states, times, virsh
from .commands import Result, declare
from .registry import check
from .errors import Fail, die
from .sanitize import clean, entry, pairing_codes

JOURNAL = "/usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-journal"
VM_TIMEOUT = 20                      # time limit of the wrapper inside the VM
HOST_TIMEOUT = VM_TIMEOUT + 10
LAST_ASK = 0.5                       # seconds before the limit of a run in the VM: its last question
PRIORITIES = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
CHECKS = {
    "unit": lambda v: re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,127}", v),
    "priority": lambda v: v in PRIORITIES or re.fullmatch(r"[0-7]", v),
    "since": times.TIME.fullmatch,
    "until": times.TIME.fullmatch,
    "boot": lambda v: v in ("current", "all"),
    "grep": lambda v: 0 < len(v) <= 200 and clean(v, False) == v,
    "lines": lambda v: re.fullmatch(r"\d{1,4}", v) and 1 <= int(v) <= 5000,
    "after-cursor": lambda v: re.fullmatch(r"[A-Za-z0-9=;_-]{1,512}", v),
}
# What orders journal records, and within what its numbers compare: the
# sequence number journald counts up across its files (and boots), the time
# since boot, the wall-clock time (which can go back).
ORDER = (("__SEQNUM", "__SEQNUM_ID"), ("__MONOTONIC_TIMESTAMP", "_BOOT_ID"), ("__REALTIME_TIMESTAMP", None))


def to_vm_time(v):
    """Absolute time (Host local time) goes to the VM as UTC; relative stays as is."""
    local = times.date_time(v)
    if local is None:
        return v
    return local.astimezone().astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _command(ctx, cmd, seconds=10, timeout=None):
    """This command for the guest agent. One that carries data for the VM (guest-exec's
    input-data) never reaches virsh as an argument (virsh.agent_command): what a wrapper reads on
    its standard input can be a secret."""
    carries = "input-data" in (cmd.get("arguments") or {})
    return virsh.agent_command(ctx, json.dumps(cmd), carries, seconds, timeout=timeout)


def agent(ctx, cmd, seconds=10, timeout=None):
    r = _command(ctx, cmd, seconds, timeout)
    if r.returncode != 0:
        die(f"{ctx}: the guest agent does not answer (" + clean(r.stderr.strip(), False)[:200] + ")", 4,
            error="guest_agent_unavailable", vm=ctx)
    try:
        return json.loads(r.stdout)["return"]
    except (ValueError, KeyError, TypeError):
        die(f"{ctx}: unexpected answer from the guest agent", 4, error="guest_agent_unavailable", vm=ctx)


def ping(ctx, seconds=3):
    """Whether the guest agent answers a guest-ping within `seconds` (#54: a VM whose
    Orca does not answer either did not boot, or runs without Orca). virsh itself gets a
    few seconds more, not its usual limit: the ping runs under the wakes file's lock and in
    watch's round of looks (responding.py), so a hanging libvirtd holds up nobody for long."""
    r = _command(ctx, {"execute": "guest-ping"}, max(1, seconds), timeout=max(1, seconds) + 3)
    if r.returncode != 0:
        return False
    try:
        answer = json.loads(r.stdout)
    except ValueError:
        return False
    return isinstance(answer, dict) and "return" in answer


def _within(deadline):
    """The guest agent's limit (whole seconds, for virsh) and virsh's (seconds) of a call that must
    end by this time.monotonic() deadline; None when it has passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    return max(1, min(10, math.ceil(left))), left


def execute(ctx, wrapper, argv, wait, *, missing=None, answer=None, stdin=None):
    """Run a wrapper of the Image in the VM through the guest agent (guest-exec) and wait for it
    to end, asking after 0.2 s at first and every 2 s at most, and once more LAST_ASK before the
    limit: (exit code, stdout, stderr, truncated). `wait` seconds is the limit of the whole run,
    guest-exec and every question included: each virsh call gets only the time left, so a guest
    agent that answers slowly (root in the VM can make it) cannot make it longer. A wrapper stopped
    by a signal, or one that has not ended by that last question, gives exit code 124, so does a
    call of the guest agent the limit cut.

    missing: called when the VM's Build has no such wrapper (and expected to raise);
    without it, that is a guest agent that does not answer. answer: stdout is the wrapper's
    answer of at most that many characters, decoded strictly (base64, UTF-8); None instead
    of it when it is anything else, longer or truncated, and stderr is not read (None).
    Without answer both are decoded leniently, undecodable UTF-8 replaced. A wrapper the Host
    stopped waiting for has no output: (124, "", "", False). stdin: bytes the wrapper reads on
    its standard input (guest-exec's input-data), which never become a process argument."""
    deadline = time.monotonic() + wait
    gone = (124, "", "", False)
    limits = _within(deadline)
    if limits is None:
        return gone
    given = {"input-data": base64.b64encode(stdin).decode()} if stdin is not None else {}
    r = _command(ctx, {"execute": "guest-exec", "arguments": {
        "path": wrapper, "arg": argv, **given, "capture-output": True}}, *limits)
    if r.returncode != 0:
        if time.monotonic() >= deadline:
            return gone
        if missing and "No such file or directory" in r.stderr:
            missing()
        die(f"{ctx}: the guest agent does not answer (" + clean(r.stderr.strip(), False)[:200] + ")", 4,
            error="guest_agent_unavailable", vm=ctx)
    try:
        pid = json.loads(r.stdout)["return"]["pid"]
    except (ValueError, KeyError, TypeError, RecursionError):
        pid = None
    if type(pid) is not int:
        die(f"{ctx}: unexpected answer from the guest agent", 4, error="guest_agent_unavailable", vm=ctx)
    pause = 0.2
    last = False
    while True:
        limits = _within(deadline)
        if limits is None:
            return gone
        try:
            res = agent(ctx, {"execute": "guest-exec-status", "arguments": {"pid": pid}}, *limits)
        except Fail:
            if time.monotonic() >= deadline:
                return gone
            raise
        if isinstance(res, dict) and res.get("exited") is True:
            break
        left = deadline - time.monotonic()
        if last or left <= 0:
            return gone
        # the pause before the limit ends LAST_ASK before it: one more question with the
        # time left sees a wrapper that ended in that pause
        nap = min(pause, left - LAST_ASK)
        if nap < pause:
            last = True
        if nap > 0:
            time.sleep(nap)
        pause = min(pause * 2, 2)
    code = 124 if res.get("signal") is not None else res.get("exitcode")
    truncated = bool(res.get("out-truncated") or res.get("err-truncated"))
    if answer is not None:
        data = res.get("out-data", "")
        try:
            if not isinstance(data, str) or len(data) > answer * 2 or res.get("out-truncated"):
                raise ValueError
            out = base64.b64decode(data, validate=True).decode("utf-8")
            if len(out) > answer:
                raise ValueError
        except (ValueError, TypeError):
            out = None
        return code, out, None, truncated
    try:
        out = base64.b64decode(res.get("out-data", "")).decode("utf-8", "replace")
        err = base64.b64decode(res.get("err-data", "")).decode("utf-8", "replace")
    except (ValueError, TypeError):
        die(f"{ctx}: unexpected answer from the guest agent", 4, error="guest_agent_unavailable", vm=ctx)
    return code, out, err, truncated


def numbers(out, keys, below):
    """The whole numbers 0 <= n < below under these keys of a wrapper's JSON answer, which
    comes from the VM: untrusted. None when it is anything else."""
    try:
        found = json.loads(out)
        found = [found[k] for k in keys]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return found if all(type(n) is int and 0 <= n < below for n in found) else None


def run_in_vm(ctx, argv, wrapper=JOURNAL, limit=VM_TIMEOUT):
    """Run a wrapper of the Image in the VM (journalctl by default) with these
    arguments; returns (stdout, truncated)."""
    if not states.running(ctx):
        die(f"{ctx}: the VM is not running (agentbox start {ctx})", 3, error="vm_not_running", vm=ctx)
    code, out, err, truncated = execute(ctx, wrapper, argv, limit + 10)
    if code == 124:
        hint = ", narrow the filters" if wrapper == JOURNAL else ""
        die(f"{ctx}: query in the VM stopped after {limit} s{hint}", 5, error="vm_query_timeout", vm=ctx,
            seconds=limit)
    # journalctl --grep without a match ends with 1 and no output
    if code != 0 and not (code == 1 and not out.strip() and not err.strip() and wrapper == JOURNAL):
        program = "journalctl" if wrapper == JOURNAL else os.path.basename(wrapper)
        die(f"{ctx}: {program} fails in the VM: " + (clean(err.strip(), False)[:300] or f"exit {code}"), 6,
            error="vm_journal_failed" if wrapper == JOURNAL else "action_failed", vm=ctx)
    return out, truncated


def _number(v):
    return int(v) if isinstance(v, str) and re.fullmatch(r"[0-9]{1,20}", v) else None


def records(out):
    """The records of `journalctl --output=json` output, oldest first.

    journalctl does not always write them in that order: in the VM it wrote the
    newest match first with --grep and --lines. So they are sorted by the first
    field of ORDER that every record has, where its numbers are comparable: of
    one sequence (or boot); left as written when no field fits, and where two
    records tie. The fields come from the VM: a compromised one can fake the
    order as it can fake the records.
    """
    found = []
    for line in out.splitlines():
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):       # RecursionError: nested too deep
            continue
        if isinstance(e, dict):
            found.append(e)
    for key, scope in ORDER:
        keys = [_number(e.get(key)) for e in found]
        if None in keys or scope and len({json.dumps(e.get(scope)) for e in found}) > 1:
            continue
        return [e for _, e in sorted(zip(keys, found), key=lambda p: p[0])]
    return found


def filters(values):
    """The filters of `agentbox logs` (its options as parsed) with their defaults."""
    return {"boot": "current", "lines": "200", **{k: v for k, v in values.items() if k != "json"}}


def _logs_prefix(raw):
    """Check and clean the VM name before an option error can use it as a prefix."""
    return f"{check(raw[0])}: " if raw else ""


def _logs_text(entries):
    """logs for people: a line per entry."""
    for e in entries:
        t = times.parse(e["time"])
        when = t.astimezone().strftime("%b %d %H:%M:%S") if t else "?"
        pid = f"[{e['_pid']}]" if e["_pid"] else ""
        yield f"{when} {e['_host'] or '-'} {e['identifier'] or '-'}{pid}: {e['message'] or ''}"


def logs(parsed):
    """agentbox logs <vm> [filters] [--json]"""
    ctx = check(parsed.positional[0])
    opts = filters(parsed.values)
    argv = ["--output=json", "--all"]
    if opts["boot"] == "current":
        argv.append("--boot=0")
    for k in ("unit", "priority", "since", "until", "grep", "after-cursor"):
        if k in opts:
            v = to_vm_time(opts[k]) if k in ("since", "until") else opts[k]
            argv.append(f"--{k}={v}")
    limit = int(opts["lines"])
    # after a cursor every newer entry in order, capped on the Host
    if "after-cursor" not in opts:
        argv.append(f"--lines={limit}")
    out, truncated = run_in_vm(ctx, argv)
    entries = [entry(e) for e in records(out)]
    if len(entries) > limit:
        entries, truncated = entries[:limit], True
    public = [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]
    return Result({"vm": ctx, "entries": public, "cursor": public[-1]["cursor"] if public else None,
                   "truncated": truncated},
                  lambda _: _logs_text(entries),
                  warning="agentbox: output truncated, narrow the filters" if truncated else None)


def boot_codes(ctx):
    """Every pairing code Orca printed in the current boot, oldest first (raises Fail on errors)."""
    out, _ = run_in_vm(ctx, ["--output=json", "--boot=0", "--unit=agentbox-orca.service",
                             "--grep=orca://pair", "--lines=50"])
    return pairing_codes(records(out))


def newest_code(ctx, exclude=()):
    """The newest pairing code Orca printed in the current boot (not one of `exclude`), or None."""
    codes = [c for c in boot_codes(ctx) if c not in exclude]
    return codes[-1] if codes else None


def find_code(ctx, exclude=()):
    """Pairing code of a VM, starting it if needed. Orca writes the code to its
    journal on start; until then (and while the guest agent does not answer yet)
    ask again, for about a minute, longer after a cold start."""
    budget = paths.tunable("AGENTBOX_PAIR_SECONDS", 60)
    from . import responding, ssh_access     # both import this module
    with state_files.vm_lock(ctx):       # not in the middle of a Reset (#52)
        if not states.running(ctx):
            resumed = states.has_pause(ctx)
            ssh_access.before_start(ctx)     # never with a file that holds a removed SSH key
            responding.clear(ctx)        # the failed wakes of its last start are over
            if virsh.start(ctx).returncode == 0 and not resumed:
                ssh_access.drop_pending(ctx)     # it started anew with the file written from the record
            budget += 120                # boot, guest agent and Orca need time
    deadline = time.time() + budget
    err = ""
    while True:
        try:
            code = newest_code(ctx, exclude)
            err = ""
        except Fail as f:
            code, err = None, f.message
        if code:
            return code
        if not time.time() + 5 < deadline:
            break
        time.sleep(5)
    die(f"{ctx}: no Pairing code found (Orca may still be starting)" + (f"; last: {err}" if err else ""),
        error="pairing_code_unavailable", vm=ctx)


def pair(parsed):
    """agentbox pair <vm> [--json]"""
    ctx = check(parsed.positional[0])
    code = find_code(ctx)
    return Result({"vm": ctx, "code": code}, code)


from . import activity
DECLARATIONS = {
    "logs": declare(logs, "agentbox logs <vm> [--unit U] [--priority P] [--since T] [--until T] [--boot current|all] [--grep TEXT] [--lines N] [--after-cursor C] [--json]",
                    options={**CHECKS, "json": False}, needs_root=False, read_only=True, control_room=True, prefix=_logs_prefix, positional=False,
                    option_offset=1,
                    help=("\n"
                          "the VM's journal"),
                    arguments=("<vm>",)),
    "pair": declare(pair, "agentbox pair <vm> [--json]", options={"json": False}, needs_root=False,
                    control_room=True, kind="pairing",
                    describe=lambda a: activity.said("Show the Pairing code"),
                    help="show the current Orca Pairing code (starts the VM if needed)",
                    arguments=("<vm>",)),
}
