"""The Container image cleanup of the VMs (ADR 0017): `agentbox cleanup-container-images`,
run every hour by agentbox-container-image-cleanup.timer (rpm/units).

Each VM's record says whether its cleanup is on (container_image_cleanup) and after how many
days (container_image_cleanup_days); a record without them means on and 7 days. The command
goes through the VM registry and skips, without an Activity entry, the VMs whose cleanup is
off and those that do not run (off, paused, missing in libvirt; a VM being deleted has no
record here any more). It never starts or wakes a VM. For each other VM it takes the VM's
lifecycle lock without waiting (a VM whose lock is held, by a Reset, a Pause or an import, is
skipped this hour) and holds it while the guest agent runs agentbox-container-images in the
Image (`prune <days>`), as it runs the journal wrapper (ADR 0004). The wrapper drops to the
agent and removes the Container images no container uses that were not used for that many
calendar days; it never removes containers or volumes. The run has 5 minutes.

What comes back from the VM is untrusted: only a small JSON object with two whole numbers
(removed, freed_bytes) is taken from it, and nothing else it prints, its error output
neither, reaches the output or Activity. Anything else is container_image_cleanup_failed.

Activity: container-image-cleanup.removed for a VM where something was removed,
container-image-cleanup.failed with the error code for one that failed, nothing for a run
that removed nothing or a VM that was skipped. A failure is recorded only when it differs
from the VM's previous run: the first one, one with another error code, or one after a run
that succeeded. The error code of a VM's failing run is kept in
footprint.container_image_cleanup_file until a run succeeds (removed something or nothing);
a skipped VM leaves it as it is, and delete removes it with the VM. The JSON output reports
every run. The command records these entries itself; the dispatcher records nothing for it
(activity.own_entry()). One VM failing never stops the others, and the command fails only
when the VM registry cannot be read.
"""
import os
import sys

from . import activity, footprint, guest, paths, registry, state_files, states, times
from .commands import declare, json_line
from .errors import Fail, die
from .sanitize import clean

WRAPPER = "/usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-container-images"
LIMIT = 300                   # seconds for the wrapper in one VM (it stops itself a little before)
MAX_ANSWER = 1024             # characters of the wrapper's answer taken at all
MAX_NUMBER = 1 << 63


def _missing(ctx):
    die(f"{ctx}: the VM's Build has no Container image cleanup yet; build its Image and reset the VM first "
        f"(agentbox build <image> --reset {ctx})", error="container_image_cleanup_missing", vm=ctx)


def _failed(ctx, why):
    die(f"{ctx}: the Container image cleanup in the VM failed ({why})", error="container_image_cleanup_failed", vm=ctx)


def _run(ctx, days):
    """Run the wrapper in the VM: its answer, once it ended within the limit and well."""
    limit = paths.tunable("AGENTBOX_CONTAINER_IMAGE_CLEANUP_SECONDS", LIMIT)
    code, out, _, _ = guest.execute(ctx, WRAPPER, ["prune", str(days)], limit, missing=lambda: _missing(ctx),
                                    answer=MAX_ANSWER)
    if code == WRAPPER_STARTING:        # guest-setup has not prepared the agent's home yet (#142)
        return STARTING
    if code == 124:
        die(f"{ctx}: the Container image cleanup in the VM takes longer than {limit} s", 5,
            error="vm_query_timeout", vm=ctx, seconds=limit)
    if code != 0:
        _failed(ctx, f"exit {code}" if type(code) is int else "no exit code")
    if out is None:
        _failed(ctx, "unexpected answer")
    return out


def _answer(ctx, out):
    """(removed, freed_bytes) from the wrapper's answer, which comes from the VM: untrusted."""
    numbers = guest.numbers(out, ("removed", "freed_bytes"), MAX_NUMBER)
    if not numbers:
        _failed(ctx, "unexpected answer")
    return numbers[0], numbers[1]


STARTING = object()          # _run: the VM is still starting
WRAPPER_STARTING = 75        # the wrapper's exit code for it


def _being_deleted(ctx):
    """Whether a delete of the VM has begun (it does not take the lifecycle lock)."""
    return os.path.exists(footprint.delete_marker(ctx)) or not os.path.exists(footprint.record_file(ctx))


def _failure_is_news(ctx, error):
    """Keep error as the VM's last outcome; whether it differs from the previous run's.
    A file that cannot be read or written counts as news: a failure is recorded too often
    rather than never."""
    path = footprint.container_image_cleanup_file(ctx)
    news = state_files.json_object(path, {}).get("error") != error
    if news:
        try:
            state_files.write_json(path, {"error": error}, 0o600, indent=None)
            if _being_deleted(ctx):          # the delete may have removed the VM's files already
                state_files.remove(path, fail=False)
        except (Fail, OSError) as e:
            print(f"agentbox: {e.message if isinstance(e, Fail) else e}", file=sys.stderr, flush=True)
    return news


def _succeeded(ctx):
    """A run that succeeded ends the VM's series of failures."""
    try:
        state_files.remove(footprint.container_image_cleanup_file(ctx), fail=False)
    except OSError as e:
        print(f"agentbox: {e}", file=sys.stderr, flush=True)


def _result(ctx, outcome, reason=None, removed=None, freed=None, error=None):
    return {"vm": ctx, "outcome": outcome, "reason": reason, "removed": removed, "freed_bytes": freed,
            "error": error}


def _one(rec, say):
    """Clean up one VM: its line of the JSON output."""
    ctx = rec["name"]
    enabled, days = registry.cleanup(rec)
    if not enabled:
        say(f"{ctx}: skipped, the Container image cleanup is off")
        return _result(ctx, "skipped", "off")
    if not states.running(ctx):
        say(f"{ctx}: skipped, the VM is not running")
        return _result(ctx, "skipped", "not_running")
    with state_files.locked_unless_held(footprint.lifecycle_lock(ctx)) as taken:   # vm_lock, never waiting
        if not taken:
            say(f"{ctx}: skipped, another action holds the VM; the next hour tries again")
            return _result(ctx, "skipped", "locked")
        if not states.running(ctx):             # stopped while the lock was taken
            say(f"{ctx}: skipped, the VM is not running")
            return _result(ctx, "skipped", "not_running")
        try:
            out = _run(ctx, days)
            if out is STARTING:
                say(f"{ctx}: skipped, the VM is still starting; the next hour tries again")
                return _result(ctx, "skipped", "starting")
            removed, freed = _answer(ctx, out)
        except Fail as f:
            if _being_deleted(ctx):
                say(f"{ctx}: skipped, the VM is being deleted")     # delete does not take the lock
                return _result(ctx, "skipped", "not_running")
            print(f"agentbox: {f.message}", file=sys.stderr, flush=True)
            if _failure_is_news(ctx, f.error):
                activity.record("action", "container-image-cleanup.failed",
                                f"Container image cleanup failed: {f.message}", ctx, "failed",
                                params={"days": days}, error=f.error, error_params=f.params)
            return _result(ctx, "failed", error=f.error)
        _succeeded(ctx)
    if not removed:
        say(f"{ctx}: nothing to remove")
        return _result(ctx, "nothing", removed=0, freed=freed)
    text = f"removed {removed} Container image{'s' if removed != 1 else ''} ({times.size(freed)}) not used for " \
           f"more than {days} days"
    say(f"{ctx}: {text}")
    activity.record("action", "container-image-cleanup.removed", f"Container image cleanup {text}", ctx,
                    params={"removed": removed, "freed_bytes": freed, "days": days})
    return _result(ctx, "removed", removed=removed, freed=freed)


def cleanup(args):
    """agentbox cleanup-container-images [--json] (hourly timer)"""
    activity.own_entry()              # one entry per VM that removed something or failed, below
    for a in args:
        if a != "--json":
            die("unknown option: " + clean(a, False)[:60], 2, error="invalid_argument", option=clean(a, False)[:60])
    as_json = "--json" in args
    records, problems = registry.scan()
    for name, problem in problems:
        print(f"agentbox: {problem}", file=sys.stderr, flush=True)

    def say(line):
        if not as_json:
            print(line, flush=True)

    results = []
    for rec in records:
        try:
            results.append(_one(rec, say))
        except (Fail, OSError) as e:          # this VM only: the others go on
            error = e.error if isinstance(e, Fail) else "action_failed"
            print(f"agentbox: {e.message if isinstance(e, Fail) else e}", file=sys.stderr, flush=True)
            results.append(_result(rec["name"], "failed", error=error))
    if as_json:
        print(json_line({"vms": results}))


DECLARATIONS = {
    "cleanup-container-images": declare(cleanup, "agentbox cleanup-container-images [--json]",
                                        options={"json": False}, own_entries=True,
                                        help=("(timer, hourly) in each running VM with the Container\n"
                                              "image cleanup on, remove the Container images no\n"
                                              "container uses that were not used for its days")),
}
