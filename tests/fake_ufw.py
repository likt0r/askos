#!/usr/bin/env python3
"""Stand-in for `ufw` in Host firewall Adapter tests.

Environment: FAKE_DIR (calls in calls.jsonl, state in ufw.json, scenario.json).

scenario.json:
  ufw_active       whether `ufw status` starts active (default false)
  ufw_rules        initial rules, as shlex-joined strings beginning with "allow" or "route allow"
  ufw_status_error make `ufw status` fail
  ufw_delete_error make every delete fail
  ufw_status_raw   print this status verbatim instead of rendering the rules

Only the status, allow, route allow and their delete forms that agentbox.host_firewall uses are
implemented, in ufw's grammar.
"""
import fcntl
import json
import os
import shlex
import sys
import tempfile

DIR = os.environ["FAKE_DIR"]
with open(os.path.join(DIR, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"cmd": "ufw", "argv": sys.argv[1:]}) + "\n")
try:
    with open(os.path.join(DIR, "scenario.json")) as f:
        scenario = json.load(f)
except FileNotFoundError:
    scenario = {}


def save(state):
    fd, tmp = tempfile.mkstemp(dir=DIR, prefix=".ufw.")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, os.path.join(DIR, "ufw.json"))


def interface_after(words, direction):
    """The interface of `in on X` or `out on X`, None without that direction."""
    if direction not in words:
        return None
    rest = words[words.index(direction) + 1:]
    return rest[rest.index("on") + 1] if "on" in rest else None


def parts(rule):
    words = shlex.split(rule)
    comment = " ".join(words[words.index("comment") + 1:]) if "comment" in words else ""
    tail = f" # {comment}" if comment else ""
    if words[:1] == ["route"]:
        # as ufw lists a route rule: To  ALLOW FWD  From, the interfaces on their sides
        inside, outside = interface_after(words, "in"), interface_after(words, "out")
        to = "Anywhere" + (f" on {outside}" if outside else "")
        source = "Anywhere" + (f" on {inside}" if inside else "")
        return to, "ALLOW FWD", source + tail
    port = words[words.index("port") + 1]
    proto = words[words.index("proto") + 1]
    interface = words[words.index("on") + 1] if "on" in words else None
    source = words[words.index("from") + 1] if "from" in words else "Anywhere"
    to = f"{port}/{proto}" + (f" on {interface}" if interface else "")
    action = "ALLOW IN" if "in" in words[:words.index("to")] else "ALLOW"
    return to, action, source + tail


def status(state):
    if "ufw_status_raw" in scenario:
        print(scenario["ufw_status_raw"], end="")
        return
    print("Status: active" if state["active"] else "Status: inactive")
    if state["active"]:
        print("\nTo                         Action      From")
        print("--                         ------      ----")
        for rule in state["rules"]:
            to, action, source = parts(rule)
            print(f"{to:<28} {action:<11} {source}")


with open(os.path.join(DIR, "ufw.lock"), "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        with open(os.path.join(DIR, "ufw.json")) as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {"active": scenario.get("ufw_active", False),
                 "rules": list(scenario.get("ufw_rules", []))}
    argv = sys.argv[1:]
    if argv == ["status"]:
        if scenario.get("ufw_status_error"):
            print("ERROR: could not read rules", file=sys.stderr)
            sys.exit(1)
        status(state)
        sys.exit(0)
    # ufw 0.36's grammar (ufw(8)): `ufw [delete] allow ...` and `ufw route [delete] allow ...`;
    # `ufw delete route ...` is not a command, ufw refuses it
    routed = argv[:1] == ["route"]
    words = argv[1:] if routed else argv
    deleting = words[:1] == ["delete"]
    words = words[1:] if deleting else words
    if words[:1] != ["allow"]:
        print(f"ERROR: Invalid syntax (fake ufw: unsupported {argv})", file=sys.stderr)
        sys.exit(1)
    rule = shlex.join(["route", *words] if routed else words)
    if deleting:
        if scenario.get("ufw_delete_error"):
            print("ERROR: Could not delete rule", file=sys.stderr)
            sys.exit(1)
        if rule not in state["rules"]:
            print("Could not delete non-existent rule")       # as ufw says it: exit 0
            sys.exit(0)
        state["rules"].remove(rule)
        save(state)
        print("Rule deleted")
    elif rule in state["rules"]:
        print("Skipping adding existing rule")
    else:
        state["rules"].append(rule)
        save(state)
        print("Rule added")
