#!/usr/bin/env python3
"""Stand-in for the Adapter's read-only `ip -json -4 address show` query."""
import json
import os
import sys

DIR = os.environ["FAKE_DIR"]
with open(os.path.join(DIR, "calls.jsonl"), "a") as file:
    file.write(json.dumps({"cmd": "ip", "argv": sys.argv[1:]}) + "\n")
try:
    with open(os.path.join(DIR, "scenario.json")) as file:
        scenario = json.load(file)
except FileNotFoundError:
    scenario = {}
if sys.argv[1:] != ["-json", "-4", "address", "show"]:
    print(f"ip (fake): unsupported: {sys.argv[1:]}", file=sys.stderr)
    sys.exit(1)
if scenario.get("ip_error"):
    print("ip (fake): cannot read addresses", file=sys.stderr)
    sys.exit(1)
print(json.dumps(scenario.get("ip_addresses", [
    {"ifname": "eth0", "addr_info": [{"local": "192.0.2.8"}]}
])))
