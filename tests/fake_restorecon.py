#!/usr/bin/env python3
"""Stand-in for `restorecon` in tests: records every call and succeeds, labelling nothing (a
build VM's run directory on a Fedora Host with SELinux, agentbox/build_vm_run.py), unless the
scenario's restorecon_fails says it could not relabel.

Environment:
  FAKE_DIR   calls are recorded in calls.jsonl as {"cmd": "restorecon", "argv": [...]}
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
