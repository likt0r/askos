"""Changing a VM's record (agentbox/vm_change.py, #245): the order of the locks, the save, the
path of a change that is saved but not put to work, and when a change applies. The commands
that use it (set-memory, set-env, set-secret, SSH access, the Container image cleanup,
set-image, set-owners) are tested through the CLI in test_registry.py, test_vm_env.py,
test_vm_secrets.py, test_ssh_access.py, test_vms.py and test_images.py.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import io
import itertools
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbox import credentials, footprint, images, paths, registry, ssh_access, state_files, states  # noqa: E402
from agentbox import options, vm_change, vms  # noqa: E402
from agentbox.errors import Fail  # noqa: E402

RECORD = {"name": "work", "memory_mib": 4096}


class ChangingTest(unittest.TestCase):
    def setUp(self):
        self.events = []

        @contextlib.contextmanager
        def locked(path):
            self.events.append(("take", path))
            try:
                yield
            finally:
                self.events.append(("release", path))

        def load(name):
            self.events.append(("load", name))
            return dict(RECORD)

        for target, value in ((state_files, ("locked", locked)), (registry, ("load", load)),
                              (registry, ("save", lambda rec: self.events.append(("save", rec))))):
            patcher = mock.patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)

    def taken(self):
        return [path for what, path in self.events if what == "take"]

    def test_the_locks_are_taken_in_one_order_whichever_a_command_names(self):
        # the lifecycle lock before the Images': a Reset takes them so (lifecycle._reset)
        order = [paths.REGISTRY, footprint.record_file("work"), footprint.lifecycle_lock("work"), paths.IMAGES]
        for registry_lock, lifecycle, images in itertools.product((False, True), repeat=3):
            with self.subTest(registry_lock=registry_lock, lifecycle=lifecycle, images=images):
                self.events.clear()
                with vm_change.changing("work", registry_lock=registry_lock, lifecycle=lifecycle, images=images):
                    pass
                wanted = [p for p, on in zip(order, (registry_lock, True, lifecycle, images)) if on]
                self.assertEqual(self.taken(), wanted)
                # released in the opposite order
                self.assertEqual([p for what, p in self.events if what == "release"], wanted[::-1])

    def test_the_record_is_loaded_under_every_lock(self):
        with vm_change.changing("work", registry_lock=True, images=True, lifecycle=True) as change:
            self.assertEqual(change.before, RECORD)
        self.assertEqual([what for what, _ in self.events][:5], ["take"] * 4 + ["load"])

    def test_a_failure_inside_releases_every_lock(self):
        with self.assertRaises(Fail):
            with vm_change.changing("work", registry_lock=True, lifecycle=True):
                raise Fail("no", error="action_failed")
        self.assertEqual(len([e for e in self.events if e[0] == "release"]), 3)

    def test_only_a_record_that_differs_is_saved(self):
        with vm_change.changing("work") as change:
            self.assertEqual(change.save(dict(RECORD)), RECORD)
            self.assertFalse(change.changed)
            change.save({**RECORD, "memory_mib": 8192})
            change.save({**RECORD, "memory_mib": 8192})
            self.assertTrue(change.changed)
            self.assertEqual(change.record["memory_mib"], 8192)
        self.assertEqual([rec for what, rec in self.events if what == "save"], [{**RECORD, "memory_mib": 8192}])


class NotAppliedTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(registry, "load", lambda name: dict(RECORD))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.change = vm_change.Change("work")

    def failure(self, error, *args, **kw):
        with self.assertRaises(Fail) as caught:
            with self.change.applying(*args, **kw):
                raise error
        return caught.exception

    def test_a_failed_step_ends_with_the_callers_code_and_what_finishes_it(self):
        f = self.failure(Fail("virsh define: no\n", error="action_failed"), "memory_not_applied",
                         "memory limit 8192 MiB saved", "the VM was not defined again", params={"memory_mib": 8192})
        self.assertEqual(f.error, "memory_not_applied")
        self.assertEqual(f.message, "work: memory limit 8192 MiB saved, but the VM was not defined again: "
                                    "virsh define: no; agentbox regenerate finishes it")
        self.assertEqual(f.params, {"vm": "work", "memory_mib": 8192})

    def test_an_os_error_is_named_by_its_file(self):
        f = self.failure(PermissionError(13, "Permission denied", "/var/lib/agentbox/env/work"), "env_not_applied",
                         "VM variables saved", "the file the VM reads was not written")
        self.assertEqual(f.error, "env_not_applied")
        self.assertEqual(f.message, "work: VM variables saved, but the file the VM reads was not written: "
                                    "/var/lib/agentbox/env/work: Permission denied; agentbox regenerate finishes it")

    def test_another_finish_is_named(self):
        f = self.failure(Fail("no", error="action_failed"), "ssh_not_applied", "the change is saved", "not applied",
                         "agentbox set-ssh work off", {"finish": "agentbox set-ssh work off"})
        self.assertEqual(f.message, "work: the change is saved, but not applied: no; agentbox set-ssh work off "
                                    "finishes it")
        self.assertEqual(f.params, {"vm": "work", "finish": "agentbox set-ssh work off"})

    def test_a_step_that_succeeds_passes(self):
        with self.change.applying("env_not_applied", "VM variables saved", "the VM was not defined again"):
            done = True
        self.assertTrue(done)

    def test_other_errors_are_not_taken_for_a_failed_step(self):
        with self.assertRaises(KeyError):
            with self.change.applying("env_not_applied", "VM variables saved", "the VM was not defined again"):
                raise KeyError("bug")


class Taken(Exception):
    """Ends a command where it asks vm_change for its locks."""


class CommandLocksTest(unittest.TestCase):
    """Which locks each command asks vm_change for: those it took before the module, none more."""

    def locks(self, handler, positional, values=None):
        asked = []

        def changing(name, **flags):
            asked.append((name, flags))
            raise Taken()

        stdin = io.TextIOWrapper(io.BytesIO(b"value\n"))
        with mock.patch.object(vm_change, "changing", changing), \
                mock.patch.object(registry, "check", lambda name: name), \
                mock.patch.object(credentials, "check", lambda name: name), \
                mock.patch.object(vms, "_host_memory_mib", lambda: 65536), \
                mock.patch.object(sys, "stdin", stdin), self.assertRaises(Taken):
            # as the dispatcher hands them over, parsed (cli.py)
            handler(options.Parsed(list(positional) + [f"--{k}" for k in values or {}], list(positional),
                                   dict(values or {})))
        [(name, flags)] = asked
        self.assertEqual(name, "work")
        return {k for k, on in flags.items() if on}

    def test_each_command_takes_the_locks_it_needs(self):
        every = {"registry_lock", "lifecycle"}
        for handler, positional, *values, wanted in (
                (vms.set_memory, ("work", "2048"), every),
                (vms.set_env, ("work", "A=1"), every),
                (vms.unset_env, ("work", "A"), every),
                (vms.set_secret, ("work", "S"), {"no-prompt": True}, every),
                (vms.unset_secret, ("work", "S"), every),
                (ssh_access.set_ssh, ("work", "on"), every),
                (vms.set_container_cleanup, ("work", "off"), {"registry_lock"}),
                (images.set_image, ("work", "base"), {"images"}),
                (credentials.set_owners, ("work", "likt0r"), set())):
            with self.subTest(command=handler.__name__):
                self.assertEqual(self.locks(handler, positional, *values), wanted)


class AppliesTest(unittest.TestCase):
    def test_off_or_without_a_domain_at_the_next_start_else_at_the_next_restart(self):
        for state, wanted in ((states.SHUT_OFF, "next_start"), (states.MISSING, "next_start"),
                              (states.RUNNING, "next_restart"), (states.PAUSED, "next_restart")):
            with self.subTest(state=state):
                self.assertEqual(vm_change.applies(state, True), wanted)
                self.assertIsNone(vm_change.applies(state, False))

    def test_the_state_is_the_one_status_names(self):
        with mock.patch.object(registry, "load", lambda name: dict(RECORD)), \
                mock.patch.object(states, "status", lambda name: states.RUNNING):
            self.assertEqual(vm_change.Change("work").applies(True), (states.RUNNING, "next_restart"))


if __name__ == "__main__":
    unittest.main()
