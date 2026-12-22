#!/usr/bin/env python3
"""Stand-in for `restorecon` in tests: records every call and labels each path as the policy
module's file context does (a build VM's run directory on a Fedora Host with SELinux,
agentbox/build_vm_run.py), in the extended attribute AGENTBOX_SELINUX_XATTR names in tests
instead of security.selinux.

Environment:
  FAKE_DIR                calls are recorded in calls.jsonl as {"cmd": "restorecon", "argv": [...]}
  AGENTBOX_SELINUX_XATTR  the attribute it writes the label to

scenario.json:
  restorecon_fails      true: it cannot relabel and fails
  restorecon_unchanged  true: it succeeds but leaves the label as it was, as restorecon does
                        when the loaded policy has no file context for the path
"""
import json
import os
import sys

DIR = os.environ["FAKE_DIR"]
with open(os.path.join(DIR, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"cmd": "restorecon", "argv": sys.argv[1:]}) + "\n")
try:
    with open(os.path.join(DIR, "scenario.json")) as f:
        scenario = json.load(f)
except FileNotFoundError:
    scenario = {}
if scenario.get("restorecon_fails"):
    sys.exit(f"restorecon: Could not set context for {sys.argv[-1]}:  Invalid argument")
if not scenario.get("restorecon_unchanged"):
    for path in sys.argv[1:]:
        os.setxattr(path, os.environ["AGENTBOX_SELINUX_XATTR"], b"system_u:object_r:qemu_var_run_t:s0\0")
