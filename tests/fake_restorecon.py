#!/usr/bin/env python3
"""Stand-in for `restorecon` in tests: records every call and succeeds, labelling nothing (a
build VM's run directory on a Fedora Host with SELinux, agentbox/build_vm_run.py).

Environment:
  FAKE_DIR   calls are recorded in calls.jsonl as {"cmd": "restorecon", "argv": [...]}
"""
import json
import os
import sys

with open(os.path.join(os.environ["FAKE_DIR"], "calls.jsonl"), "a") as f:
    f.write(json.dumps({"cmd": "restorecon", "argv": sys.argv[1:]}) + "\n")
