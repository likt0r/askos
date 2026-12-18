"""Stand-in for /usr/bin/agentbox behind the command helper in tests/test_command_helper.py.

The helper runs `<program> <command> <what> [args]`, where the program the test hands it
(AGENTBOX_COMMAND_TEST_CLI) calls main(dir) with the test's directory: the helper passes it no
environment of the test. <command> is one of the Control Room's (the helper's list decides only
by it); <what> says what to do:

  dump              print, as JSON, what the child got: argv, environment, cwd, umask, open
                    descriptors, stdin and what it read from it, session and process group
  exit N            exit with N
  kill SIG          end by that signal
  out N             write N bytes of "x" on stdout
  err N CODE        write N bytes of stderr lines, then a --json failure with CODE, exit 1
  split             a two-byte character split across two writes, then an invalid byte
  cut               a two-byte character cut after its first byte, the last of stderr
  sleep S           sleep S seconds, then note "slept" in <dir>/done-<pid>
  hold              note its PID in <dir>/held, wait for <dir>/release, then write 4 MiB on stdout
                    and as much on stderr and note "done" in <dir>/done-<pid> (output after the
                    helper went away)
  group             start a child in its process group, note both PIDs in <dir>/group, wait
  stubborn          start a child in its process group that ignores TERM, note both PIDs in
                    <dir>/group, wait (TERM ends only this one)
  grow N [P [MS]]   write N bytes on stdout in pieces of P bytes (16 KiB) MS milliseconds apart
                    (1), noting the largest size its stdout file had in <dir>/largest
  tmp               a temporary file through tempfile, its path on stdout
  watch             (as watch) print an event, then read stdin until it ends
  flood             write lines on stdout without end
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time


def note(dir, name, text):
    with open(os.path.join(dir, name), "a") as f:
        f.write(text + "\n")


def main(dir):
    command, what, args = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "", sys.argv[3:]
    if what == "dump":
        data = sys.stdin.read()
        umask = os.umask(0)
        print(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "umask": umask,
                          "fds": sorted(int(fd) for fd in os.listdir("/proc/self/fd")),
                          "stdin": os.readlink("/proc/self/fd/0"), "data": data,
                          "session": os.getsid(0) == os.getpid(), "group": os.getpgid(0) == os.getpid()}))
    elif what == "exit":
        return int(args[0])
    elif what == "kill":
        os.kill(os.getpid(), getattr(signal, args[0]))
        time.sleep(10)
    elif what == "out":
        sys.stdout.write("x" * int(args[0]))
    elif what == "err":
        line = "agentbox: progress " + "." * 60 + "\n"
        n = int(args[0])
        sys.stderr.write((line * (n // len(line) + 1))[:n])
        sys.stderr.write(json.dumps({"error": args[1], "message": "it failed", "params": {}}) + "\n")
        return 1
    elif what == "split":
        os.write(1, b"caf\xc3")
        time.sleep(0.3)
        os.write(1, b"\xa9 \xff!\n")
    elif what == "cut":
        os.write(2, b"caf\xc3")
    elif what == "sleep":
        time.sleep(float(args[0]))
        note(dir, f"done-{os.getpid()}", "slept")
    elif what == "hold":
        note(dir, "held", str(os.getpid()))
        while not os.path.exists(os.path.join(dir, "release")):
            time.sleep(0.02)
        for _ in range(64):
            os.write(1, b"o" * 65536)
            os.write(2, b"e" * 65536)
        note(dir, f"done-{os.getpid()}", "done")
    elif what == "group":
        child = subprocess.Popen(["sleep", "60"])
        note(dir, "group", json.dumps([os.getpid(), child.pid]))
        child.wait()
    elif what == "stubborn":
        child = subprocess.Popen([sys.executable, "-c", "import signal, time\n"
                                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint(flush=True)\ntime.sleep(60)"],
                                 stdout=subprocess.PIPE)
        child.stdout.readline()         # its TERM ignored from here on
        note(dir, "group", json.dumps([os.getpid(), child.pid]))
        child.wait()
    elif what == "grow":
        piece = b"g" * (int(args[1]) if len(args) > 1 else 16384)
        pause = (int(args[2]) if len(args) > 2 else 1) / 1000
        largest = 0
        for _ in range(int(args[0]) // len(piece)):
            os.write(1, piece)
            largest = max(largest, os.fstat(1).st_size)
            time.sleep(pause)
        note(dir, "largest", str(largest))
    elif what == "tmp":
        fd, path = tempfile.mkstemp()
        os.close(fd)
        print(path)
    elif command == "watch":
        print(json.dumps({"event": "vms", "data": {"vms": [], "problems": []}}), flush=True)
        if what == "flood":
            while True:
                print(json.dumps({"event": "noise", "data": {"x": "y" * 1000}}), flush=True)
        sys.stdin.read()
    return 0
