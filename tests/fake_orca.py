#!/usr/bin/env python3
"""Stand-in for the Orca CLI (orca-ide) in tests, driven by scenario.json.

Environment:
  FAKE_DIR             directory holding scenario.json; calls are recorded in calls.jsonl
                       as {"cmd": "orca", "argv": [...], "user_data": ORCA_USER_DATA_PATH}
  ORCA_USER_DATA_PATH  set by agentbox: the Observer's data directory

scenario.json:
  orca   per environment (VM name), e.g.
           {"work": {"worktrees": [{"agents": [{"state": "working"}]}]}}
         or {"work": {"exit": 1}} (Orca not answering) or {"work": {"stdout": "..."}};
         "add_exit": exit code of `environment add` (default 0)

While FAKE_DIR/guest-devices.json exists (the VMs' Paired devices, fake_virsh.py), `environment add`
pairs as a new device there, then names it in orca-environments.json of the data directory, as
Orca does: the VM knows the device before the Host names it as its Observer (FAKE_VIRSH_HOLD
`devices` holds the call in between, fake_virsh.py).

  orca-ide worktree ps --json --environment <vm>
  orca-ide environment rm --environment <vm>
  orca-ide environment add --name <vm> --pairing-code <code>
"""
import json
import os
import sys
import time

DIR = os.environ["FAKE_DIR"]


def pair(vm):
    registry = os.path.join(DIR, "guest-devices.json")
    if not os.path.exists(registry):
        return
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fake_virsh
    device = f"observer-{time.time_ns()}"
    with fake_virsh.changing(DIR):
        with open(registry) as f:
            devices = json.load(f)
        devices.setdefault(vm, []).append({"id": device, "name": "titan", "scope": "runtime",
                                           "paired_ms": time.time_ns() // 10**6, "last_seen_ms": 0})
        fake_virsh.save("guest-devices.json", devices, DIR)
    fake_virsh.hold("devices")
    with open(os.path.join(os.environ["ORCA_USER_DATA_PATH"], "orca-environments.json"), "w") as f:
        json.dump({"environments": [{"id": "e1", "name": vm, "pairedDeviceId": device}]}, f)


def main(args):
    with open(os.path.join(DIR, "calls.jsonl"), "a") as f:
        f.write(json.dumps({"cmd": "orca", "argv": args, "user_data": os.environ.get("ORCA_USER_DATA_PATH")}) + "\n")
    try:
        with open(os.path.join(DIR, "scenario.json")) as f:
            orca = json.load(f).get("orca") or {}
    except FileNotFoundError:
        orca = {}
    if args[:3] == ["worktree", "ps", "--json"]:
        env = orca.get(args[args.index("--environment") + 1], {})
        if env.get("exit"):
            print("Error: environment is not reachable", file=sys.stderr)
            return env["exit"]
        if "stdout" in env:
            print(env["stdout"])
            return 0
        print(json.dumps({"id": "1", "ok": True, "result": {"worktrees": env.get("worktrees", [])}}))
        return 0
    if args[:2] == ["environment", "rm"]:
        print("Removed environment")
        return 0
    if args[:2] == ["environment", "add"]:
        code = orca.get("add_exit", 0)
        if code:
            print("Error: pairing failed: invalid pairing code", file=sys.stderr)
            return code
        pair(args[args.index("--name") + 1])
        print("Added environment")
        return 0
    print("orca (fake): unexpected arguments", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
