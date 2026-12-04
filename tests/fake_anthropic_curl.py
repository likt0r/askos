#!/usr/bin/env python3
"""Stand-in for `curl` asking Anthropic's Messages API (agentbox/credentials.py: the check of a
Claude token) in tests.

Environment:
  FAKE_DIR   calls are recorded in calls.jsonl as {"cmd": "curl", "argv", "stdin", "url",
             "max_time", "headers", "data"}, the headers of `-H @-` read from stdin; the answer
             is anthropic.json there

anthropic.json:
  answer     printed on stdout as it is (default "")
  exit       exit code (default 0; curl's 28 for a time limit, 7 for no connection)
"""
import json
import os
import sys

DIR = os.environ["FAKE_DIR"]


def main(argv):
    stdin = sys.stdin.read()
    headers, data, url, max_time, i = [], None, None, None, 0
    while i < len(argv):
        a = argv[i]
        if a == "-H":
            v = argv[i + 1]
            headers += [line for line in stdin.splitlines() if line] if v == "@-" else [v]
            i += 2
        elif a == "-d":
            data, i = argv[i + 1], i + 2
        elif a == "-m":
            max_time, i = argv[i + 1], i + 2
        elif a.startswith("-"):
            i += 1
        else:
            url, i = a, i + 1
    with open(os.path.join(DIR, "calls.jsonl"), "a") as f:
        f.write(json.dumps({"cmd": "curl", "argv": argv, "stdin": stdin, "url": url, "max_time": max_time,
                            "headers": headers, "data": data}) + "\n")
    try:
        with open(os.path.join(DIR, "anthropic.json")) as f:
            s = json.load(f)
    except FileNotFoundError:
        s = {}
    sys.stdout.write(s.get("answer", ""))
    return s.get("exit", 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
