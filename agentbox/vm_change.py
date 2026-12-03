"""Changing a VM's record and putting the change to work (#245).

Every command that changes a VM's record does it through changing(): it takes the locks the
command names, always in this one order, so two commands never wait on each other:

1. the registry lock (paths.REGISTRY): no create, delete or regenerate reads a half-changed
   registry, or writes what the VM reads and defines the VM again, meanwhile;
2. the record's lock (footprint.record_file): no other command writes the record back;
3. the VM's lifecycle lock (state_files.vm_lock): no start, Pause or Reset between the change
   and the answer saying when it applies;
4. the Images' lock (paths.IMAGES): no prune between a check of a Build and the save.

The same order holds outside this module: a Reset takes the Images' lock while it holds the
lifecycle lock (lifecycle._reset), recipe-remove the registry lock before the Images'. Each
lock is its path's own (state_files.lock_file): a VM named like a file of the Host (versions,
maintenance) shares no lock with that file.
The record's lock is always taken; create, delete and regenerate take the registry lock first
as well. Inside, the command changes the record (Change.save), puts the change to work (write
what the VM reads, define it again) within Change.applying, which ends a step that fails after
the save with the command's own *_not_applied code and what finishes it, and asks
Change.applies when the change reaches the VM.
"""
import contextlib

from . import footprint, paths, registry, state_files, states
from .errors import Fail, die

REGISTRY_LOCK, LIFECYCLE_LOCK, IMAGES_LOCK = "registry", "lifecycle", "images"


def _lock(name, which):
    if which == REGISTRY_LOCK:
        return state_files.locked(paths.REGISTRY)
    if which == IMAGES_LOCK:
        return state_files.locked(paths.IMAGES)
    return state_files.vm_lock(name)


@contextlib.contextmanager
def changing(name, *, registry_lock=False, lifecycle=False, images=False):
    """The locks for a change of VM name's record, in the order of this module's docstring: the
    registry lock with registry_lock, the record's lock always, the VM's lifecycle lock with
    lifecycle, the Images' lock with images. Yields a Change of the record as it is now, loaded
    under them."""
    with contextlib.ExitStack() as held:
        if registry_lock:
            held.enter_context(_lock(name, REGISTRY_LOCK))
        held.enter_context(state_files.locked(footprint.record_file(name)))
        if lifecycle:
            held.enter_context(_lock(name, LIFECYCLE_LOCK))
        if images:
            held.enter_context(_lock(name, IMAGES_LOCK))
        yield Change(name)


def why(e):
    """The words of a step's failure, a Fail or an OSError, for a message."""
    return e.message.strip() if isinstance(e, Fail) else f"{e.filename}: {e.strerror}"


def not_applied(name, saved, failed, e, code, finish="agentbox regenerate", params=None):
    """End the command: the change is saved (saved: what, with "saved"), but a step that puts it
    to work failed (failed: which, e: how); finish finishes it. code: the command's own
    *_not_applied code, params: the failure's parameters besides the VM."""
    die(f"{name}: {saved}, but {failed}: {why(e)}; {finish} finishes it", error=code, vm=name, **(params or {}))


def applies(state, changed):
    """When a change of what the VM reads at its start reaches it, from its state (states.status's
    word): next_start when it is off or libvirt has no domain, next_restart when it runs or is
    paused (it keeps what it started with), None when nothing changed."""
    return None if not changed else "next_start" if states.starts_anew(state) else "next_restart"


class Change:
    """A change of VM name's record, under the locks of changing(). before: the record as it
    was; record: as it is saved now."""

    def __init__(self, name):
        self.name = name
        self.before = registry.load(name)
        self.record = self.before

    def save(self, rec):
        """Save rec when it differs from the record saved now; returns it."""
        if rec != self.record:
            registry.save(rec)
            self.record = rec
        return rec

    @property
    def changed(self):
        """Whether the record saved differs from the one before."""
        return self.record != self.before

    @contextlib.contextmanager
    def applying(self, code, saved, failed, finish="agentbox regenerate", params=None):
        """A step that puts the saved change to work: its Fail or OSError ends the command with
        not_applied (code, saved, failed, finish and params as there)."""
        try:
            yield
        except (Fail, OSError) as e:
            not_applied(self.name, saved, failed, e, code, finish, params)

    def applies(self, changed):
        """(state, applies) of the VM now: states.status's word, and applies() of it."""
        state = states.status(self.name)
        return state, applies(state, changed)
