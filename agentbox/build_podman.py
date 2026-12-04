"""podman as a Build runs it on the Host (images.py, build_ways.py): `run` with its output in
the Build's journal or captured, and `build`, podman build with its output passed on line by
line and its STEP lines (step_line, Steps) the running Build's progress in its record.
"""
import re
import subprocess
import sys
import threading

from . import build_record
from .build_record import Failed
from .sanitize import clean, redact

# the line podman build writes as it begins an instruction of the Containerfile ("[1/2] " in
# front in a multi-stage one, whose stages count on their own)
STEP_LINE = re.compile(r"(?:\[(\d{1,4})/(\d{1,4})\] )?STEP (\d{1,4})/(\d{1,4}): ?(.*)")
COMMAND_MAX = 200                 # characters of a step's command a running Build carries


def run(*args, capture=False, timeout=600, what=None, input=None):
    """podman with its output in the Build's journal (or captured); Failed when it fails."""
    sys.stdout.flush()
    binary = isinstance(input, (bytes, bytearray))
    try:
        r = subprocess.run(["podman", *args], input=input, stdout=subprocess.PIPE if capture else None,
                           stderr=subprocess.PIPE if capture else None, text=not binary,
                           errors=None if binary else "replace", timeout=timeout)
    except FileNotFoundError:
        raise Failed("podman is missing")
    except subprocess.TimeoutExpired:
        raise Failed(f"{what or 'podman ' + args[0]}: time limit exceeded")
    if r.returncode != 0:
        detail = clean((r.stderr or "").strip(), False)[-200:] if capture else ""
        raise Failed(f"{what or 'podman ' + args[0]} failed (exit {r.returncode})" + (f": {detail}" if detail else ""))
    return r.stdout if capture else None


def step_line(line):
    """{"step": n, "steps": m, "command"} of a line of podman build that begins step n of m of
    the Containerfile ("STEP 7/19: RUN dnf ..."), else None. The command is the Build's output,
    untrusted: one line without control characters, redacted as the build log is (tokens, keys
    and Pairing codes hidden), at most COMMAND_MAX characters."""
    m = STEP_LINE.fullmatch(line.rstrip("\r\n"))
    if not m or not 1 <= int(m[3]) <= int(m[4]):
        return None
    command = redact(m[5])
    if len(command) > COMMAND_MAX:
        command = command[:COMMAND_MAX - 1] + "\u2026"
    return {"step": int(m[3]), "steps": int(m[4]), "command": command}


class Steps:
    """podman's own STEP lines of one podman build. A RUN step's output can print anything,
    a line like "STEP 9999/9999: ..." too, so a STEP line counts only as the next one podman
    writes: step 1 first, then step n+1 of the same count in the same stage, or step 1 of the
    next stage of a multi-stage Containerfile ("[i/k] STEP n/m: ...", the same k). Any other
    STEP line is output of a step; at most it names the step that comes next."""

    def __init__(self):
        self.at = None               # (stage, stages, step, steps) of the last one taken

    def take(self, line):
        """The progress (step_line) when `line` is podman's next STEP line, else None."""
        found = step_line(line)
        if found is None:
            return None
        m = STEP_LINE.fullmatch(line.rstrip("\r\n"))
        stage, stages = (int(m[1]), int(m[2])) if m[1] else (None, None)
        if stage is not None and not 1 <= stage <= stages:
            return None
        n, total = found["step"], found["steps"]
        if self.at is None:
            ok = n == 1 and stage in (None, 1)
        else:
            last_stage, last_stages, last, last_total = self.at
            ok = (stage, stages) == (last_stage, last_stages) and total == last_total and n == last + 1 \
                or stage is not None and stages == last_stages and stage == last_stage + 1 and n == 1
        if not ok:
            return None
        self.at = (stage, stages, n, total)
        return found


def build(*args, rec, input=None):
    """podman build with its output passed on to the Build's journal line by line, the latest
    STEP line of it in the running Build's record (`progress`); Failed when it fails."""
    sys.stdout.flush()
    try:
        proc = subprocess.Popen(["podman", "build", *args], stdin=subprocess.PIPE if input is not None else None,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        raise Failed("podman is missing")

    def relay():
        # reads to the end whatever happens: podman would wait on a full pipe
        begins, steps, failed = True, Steps(), False
        for chunk in iter(lambda: proc.stdout.readline(65536), b""):
            try:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            except (OSError, ValueError):
                pass
            line, begins = begins, chunk.endswith(b"\n")     # whether the chunk begins a line
            try:
                found = steps.take(chunk.decode("utf-8", "replace")) if line else None
                if found:
                    rec["progress"] = found
                    build_record.save(rec)
            except Exception as e:    # the progress is lost, never the output: keep draining
                if not failed:
                    failed = True
                    print(f"agentbox: the Build's progress could not be saved: {e}", file=sys.stderr, flush=True)

    def feed():
        try:
            proc.stdin.write(input)
            proc.stdin.close()
        except OSError:
            pass

    threads = [threading.Thread(target=relay, daemon=True)]
    if input is not None:
        threads.append(threading.Thread(target=feed, daemon=True))
    for t in threads:
        t.start()
    try:
        code = proc.wait(timeout=4 * 3600)
    except subprocess.TimeoutExpired:
        code = None
    finally:                      # also on an interruption (KeyboardInterrupt, _terminate)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for t in threads:         # a process podman left behind may hold the pipe open
            t.join(timeout=30)
    if code is None:
        raise Failed("podman build: time limit exceeded")
    if code != 0:
        raise Failed(f"podman build failed (exit {code})")
