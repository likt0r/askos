#!/usr/bin/env python3
"""Stand-in for `agentbox` in tests of the Control Room backend (web/agentbox-web), for what
the real CLI does not do there: the `agentbox watch` stream and injected answers. Every other
call runs the real CLI (test_control_room.RealCliTest, #264).

Environment:
  FAKE_AGENTBOX_DIR   the directory of the files below

`agentbox watch` (the backend starts it once, with its own stdin pipe): each start is counted in
watch-starts.jsonl. It prints the lines of watch.jsonl that exist (and those added later) and
then waits until the server closes its stdin; watch.json may say {"exit": N} to end at once after
printing (a watch that dies), {"stderr": "..."} to print on stderr first, and {"start_seconds": S}
to take that long to start, before it counts its start (a watch still starting).

Any other call gets the answer injected in response.json (RealCliTest.respond: a crash, an
answer that is no JSON, a code the real CLI cannot give here, a secret echoed by mistake):
  stdout     printed on stdout (default: nothing)
  stderr     printed on stderr (default: nothing)
  exitcode   exit status (default 0)
Without one, the call is none a test expects: it is noted in agentbox-calls.jsonl, for the
tests that check that no call happens, and fails.
"""
import json
import os
import sys
import threading
import time

DIR = os.environ["FAKE_AGENTBOX_DIR"]


def watch():
    try:
        with open(os.path.join(DIR, "watch.json")) as f:
            conf = json.load(f)
    except FileNotFoundError:
        conf = {}
    time.sleep(conf.get("start_seconds", 0))
    with open(os.path.join(DIR, "watch-starts.jsonl"), "a") as f:
        f.write(json.dumps({"time": time.time()}) + "\n")
    if conf.get("stderr"):
        print(conf["stderr"], file=sys.stderr, flush=True)
    path, sent = os.path.join(DIR, "watch.jsonl"), 0

    def send():
        nonlocal sent
        try:
            with open(path) as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            return
        for line in lines[sent:]:
            print(line, flush=True)
        sent = len(lines)
    send()
    if "exit" in conf:
        return conf["exit"]
    gone = threading.Event()
    threading.Thread(target=lambda: (sys.stdin.read(), gone.set()), daemon=True).start()
    while not gone.wait(0.05):
        send()
    return 0


def main(args):
    if args == ["watch"]:
        return watch()
    try:
        with open(os.path.join(DIR, "response.json")) as f:
            r = json.load(f)
    except FileNotFoundError:
        with open(os.path.join(DIR, "agentbox-calls.jsonl"), "a") as f:
            f.write(json.dumps(args) + "\n")
        print("fake_agentbox: no answer injected for this call", file=sys.stderr)
        return 1
    if r.get("stdout"):
        print(r["stdout"])
    if r.get("stderr"):
        print(r["stderr"], file=sys.stderr)
    return r.get("exitcode", 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
