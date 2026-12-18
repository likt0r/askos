"""The command helper (ADR 0029): the root service through which the Control Room runs agentbox.

agentbox-command.service runs it as root, started by /usr/libexec/agentbox-command with
`python3 -I`; systemd hands it the listening socket of agentbox-command.socket
(/run/agentbox-command/socket, root:agentbox-web, mode 0660). The Control Room's backend
(web/agentbox-web, the user agentbox-web) sends one request per connection, one line of JSON:

  {"v": 1, "argv": ["<command>", "--actor=…", ...], "stdin": "<text>" | null}

and the helper answers with JSON lines of one key each: {"out": text} and {"err": text} as the
command's output arrives, then one last line, {"exit": n}, {"error": "<code>"} or
{"error": "output_too_large", "exit": n}. A child a signal killed reports exit 128+n.

Before anything runs it checks, in this order: the peer's UID (SO_PEERCRED: agentbox-web's,
never a PID), the request's size and the deadline for reading it, the argv's shape, that
argv[0] is one of the Control Room's commands (COMMANDS, a list of its own: it imports no part of
the CLI; tests/test_control_room_commands.py holds it equal to cli.control_room_commands()) and
that no --force is in it. A refusal is answered with its code and nothing runs. agentbox then
makes its own full check (cli.check_control_room), for which the helper sets SUDO_USER, SUDO_UID
and SUDO_GID to agentbox-web's.

Each command runs as `/usr/bin/agentbox <argv>` in a session of its own, cwd /, umask 022, no
inherited descriptor, an environment built here from nothing (child_environment), stdin from a
memfd (or /dev/null). How long it may run and what it may print depends on its kind:

  stream  watch: stdin a pipe that stays open, output without a cap; killed (its process group)
          when the client goes away or stops reading; 2 at once
  read    the read-only commands: stdout and stderr through pipes; killed past CEILING_SECONDS
          (command_timeout); a restart of the helper may end them, which leaves nothing half done
  change  the rest: no time limit, and they finish whatever happens to the client or the helper:
          their stdout and stderr go into unlinked files on the state disk, so no write of theirs
          fails when the helper goes (agentbox-command.service has KillMode=process); at most
          CHANGES at once

stdout past STDOUT_BYTES is dropped (output_too_large, after the command finished); of stderr
the head and the tail are kept (the backend reads agentbox's --json failure from its last
line). Running children have a cap (CHILDREN), and so do connections that have not sent their
request yet (WAITING): beyond either, helper_busy.

The log (stdout, the journal of agentbox-command) has a line per request: the peer's UID and PID,
the command (a refused one only truncated and escaped), the child's PID when it starts, and a
second line when it ends, so a hung command shows as started and not ended. Never an argument
after the command, never stdin.

Test seams, read when it starts and only while AGENTBOX_ROOT is set (paths.tunable): the socket
it binds itself (AGENTBOX_COMMAND_TEST_SOCKET, else it needs systemd's), the peer UID it allows,
the caller it names in SUDO_* (<name>:<uid>:<gid>), the program it runs instead of
/usr/bin/agentbox, and each limit (AGENTBOX_COMMAND_*_BYTES, _SECONDS and the counts). The child then also gets AGENTBOX_ROOT and the
helper's PATH, which hold the fakes. A request sets none of this.
"""
import codecs
import json
import os
import pwd
import secrets
import selectors
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from . import paths

STREAM, READ, CHANGE = "stream", "read", "change"
# The commands the Control Room runs, and their kind: equal to the declarations with
# control_room, stream (watch) and read_only (tests/test_command_helper.py)
COMMANDS = {
    "activity": READ,
    "add-ssh-key": CHANGE,
    "alerts": READ,
    "allow": CHANGE,
    "allow-workflows": CHANGE,
    "allowlist": READ,
    "blocked": READ,
    "build": CHANGE,
    "build-log": READ,
    "check-domain": READ,
    "check-regex": READ,
    "close-web": CHANGE,
    "containerfile": READ,
    "create": CHANGE,
    "delete": CHANGE,
    "describe": READ,
    "disallow": CHANGE,
    "end-workflows": CHANGE,
    "extend": CHANGE,
    "focus": CHANGE,
    "forbid": CHANGE,
    "forbid-extend": CHANGE,
    "forbid-make-permanent": CHANGE,
    "forbid-set-note": CHANGE,
    "forbids": READ,
    "github-app": READ,
    "github-tokens": READ,
    "harmless": READ,
    "images": READ,
    "legitimate": READ,
    "legitimate-add": CHANGE,
    "legitimate-remove": CHANGE,
    "legitimate-set-note": CHANGE,
    "logs": READ,
    "make-permanent": CHANGE,
    "mark-harmless": CHANGE,
    "mark-seen": CHANGE,
    "open-web": CHANGE,
    "pair": CHANGE,
    "pairings": READ,
    "pause": CHANGE,
    "remove-claude-token": CHANGE,
    "remove-github-app": CHANGE,
    "remove-ssh-key": CHANGE,
    "reset": CHANGE,
    "restart": CHANGE,
    "revoke-pairings": CHANGE,
    "set-claude-token": CHANGE,
    "set-container-image-cleanup": CHANGE,
    "set-env": CHANGE,
    "set-github-app": CHANGE,
    "set-hold-time": CHANGE,
    "set-image": CHANGE,
    "set-memory": CHANGE,
    "set-note": CHANGE,
    "set-owners": CHANGE,
    "set-secret": CHANGE,
    "set-settings": CHANGE,
    "set-ssh": CHANGE,
    "settings": READ,
    "ssh-config": READ,
    "start": CHANGE,
    "unforbid": CHANGE,
    "unmark-harmless": CHANGE,
    "unpair": CHANGE,
    "unset-hold-time": CHANGE,
    "unset-secret": CHANGE,
    "update-now": CHANGE,
    "watch": STREAM,
    "watch-add": CHANGE,
    "watch-remove": CHANGE,
    "watch-set-note": CHANGE,
    "watchlist": READ,
}

CONTROL_ROOM_USER = "agentbox-web"
VERSION = 1
# the system's programs, root's first (Fedora's secure_path)
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"
MAX_ARGS = 512

# The limits, each with its test seam (paths.tunable: only while AGENTBOX_ROOT is set)
REQUEST_BYTES = paths.tunable("AGENTBOX_COMMAND_REQUEST_BYTES", 64 * 1024)      # the request line
REQUEST_SECONDS = paths.tunable("AGENTBOX_COMMAND_REQUEST_SECONDS", 5)          # to read it
# the read-only commands' run time, a little above the backend's longest wait for one (120 s)
CEILING_SECONDS = paths.tunable("AGENTBOX_COMMAND_CEILING_SECONDS", 130)
WRITE_SECONDS = paths.tunable("AGENTBOX_COMMAND_WRITE_SECONDS", 10)             # a client that does not read
STDOUT_BYTES = paths.tunable("AGENTBOX_COMMAND_STDOUT_BYTES", 16 * 1024 * 1024)
STDERR_HEAD_BYTES = paths.tunable("AGENTBOX_COMMAND_STDERR_HEAD_BYTES", 16 * 1024)
STDERR_TAIL_BYTES = paths.tunable("AGENTBOX_COMMAND_STDERR_TAIL_BYTES", 48 * 1024)
# a mutating command's stderr file: read this much, it starts again (OutputFile)
STDERR_FILE_BYTES = paths.tunable("AGENTBOX_COMMAND_STDERR_FILE_BYTES", 16 * 1024 * 1024)
CHILDREN = paths.tunable("AGENTBOX_COMMAND_CHILDREN", 16)       # running children, streams aside
CHANGES = paths.tunable("AGENTBOX_COMMAND_CHANGES", 4)          # of them mutating ones
STREAMS = paths.tunable("AGENTBOX_COMMAND_STREAMS", 2)
WAITING = paths.tunable("AGENTBOX_COMMAND_WAITING", 16)         # connections before their request
# TERM, then KILL this much later; a read's pipes after its child ended (a grandchild may hold them)
KILL_SECONDS = 5
DRAIN_SECONDS = 2
POLL_SECONDS = 0.05         # a mutating command's output files


def log(line):
    print(f"agentbox-command: {line}", flush=True)


class Refusal(Exception):
    """A request answered with this code before anything ran; label: what the log names."""

    def __init__(self, code, label=None):
        super().__init__(code)
        self.code, self.label = code, label


# --- platform: the listening socket and the peer (macOS: #302) ---------------------------

def listening_socket(test_path):
    """The socket systemd passes (fd 3; LISTEN_FDS and LISTEN_PID checked); only with the test
    seams one bound here at test_path. None: neither."""
    if "LISTEN_FDS" in os.environ:
        if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
            return None
        sock = socket.socket(fileno=3)
        os.set_inheritable(sock.fileno(), False)
        return sock if sock.family == socket.AF_UNIX else None
    if not test_path:
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(test_path)
    sock.listen(64)
    return sock


def peer(conn):
    """(pid, uid) of the process at the other end of a Unix socket."""
    pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return pid, uid


def stdin_file(data):
    """A descriptor holding all of data, rewound: a memfd (macOS: an unlinked file), so the
    child reads it whole even if the helper goes."""
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("agentbox-command-stdin", os.MFD_CLOEXEC)
    else:
        fd = os.dup(tempfile.TemporaryFile().fileno())
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


# --- the request -----------------------------------------------------------------------

def child_environment(caller):
    """The whole environment of a child: nothing from a request or the helper's own environment,
    but with the test seams AGENTBOX_ROOT and the helper's PATH (the fakes). caller: (name, uid,
    gid) of agentbox-web, which agentbox reads as the user who ran sudo."""
    name, uid, gid = caller
    env = {"PATH": PATH, "HOME": "/root", "LOGNAME": "root", "USER": "root", "LANG": "C.UTF-8",
           "TMPDIR": paths.COMMAND_TMP, "SUDO_USER": name, "SUDO_UID": str(uid), "SUDO_GID": str(gid)}
    if paths.ROOT:
        env.update(AGENTBOX_ROOT=paths.ROOT, PATH=os.environ.get("PATH", PATH))
    return env


def read_request(conn):
    """The request line, within REQUEST_SECONDS and REQUEST_BYTES."""
    deadline, data = time.monotonic() + REQUEST_SECONDS, b""
    while b"\n" not in data:
        if len(data) > REQUEST_BYTES:
            raise Refusal("request_too_large")
        left = deadline - time.monotonic()
        if left <= 0:
            raise Refusal("request_timeout")
        conn.settimeout(left)
        try:
            chunk = conn.recv(65536)
        except socket.timeout:
            raise Refusal("request_timeout")
        if not chunk:
            raise Refusal("bad_request")
        data += chunk
    line = data.split(b"\n", 1)[0]
    if len(line) > REQUEST_BYTES:
        raise Refusal("request_too_large")
    return line


def utf8(text):
    """Whether text goes out as UTF-8 (json.loads lets lone surrogates through)."""
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def check(line):
    """(argv, stdin) of a request line, or Refusal: its shape, a command of COMMANDS, no --force."""
    try:
        request = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refusal("bad_request")
    if not isinstance(request, dict) or set(request) != {"v", "argv", "stdin"} \
            or type(request["v"]) is not int or request["v"] != VERSION:
        raise Refusal("bad_request")
    argv, stdin = request["argv"], request["stdin"]
    if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGS \
            or not all(isinstance(a, str) and "\0" not in a and utf8(a) for a in argv) \
            or not (stdin is None or isinstance(stdin, str) and utf8(stdin)):
        raise Refusal("bad_request")
    if argv[0] not in COMMANDS:
        raise Refusal("control_room_refused", ascii(argv[0][:40]))
    if any(a == "--force" or a.startswith("--force=") for a in argv):
        raise Refusal("control_room_refused", argv[0])
    return argv, stdin


# --- output ------------------------------------------------------------------------------

def decoder():
    return codecs.getincrementaldecoder("utf-8")("replace")


def split_utf8(text, limit):
    """(the longest head of text whose UTF-8 is at most limit bytes, the rest), cut between characters."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, ""
    cut = limit
    while cut > 0 and data[cut] & 0xC0 == 0x80:
        cut -= 1
    return data[:cut].decode("utf-8"), data[cut:].decode("utf-8")


class Forward:
    """Output passed on as it arrives under key ("out", "err"), decoded; with cap, at most that
    many bytes of it (too_large: there was more)."""

    def __init__(self, run, key, cap=None):
        self.run, self.key, self.left, self.too_large = run, key, cap, False
        self.decoder = decoder()

    def feed(self, data):
        if self.left is not None:
            if len(data) > self.left:
                data, self.too_large = data[:self.left], True
            self.left -= len(data)
        self.send(self.decoder.decode(data))

    def end(self):
        self.send(self.decoder.decode(b"", final=True))

    def skip(self, n):
        """n bytes it never got (OutputFile.read): past a cap, they count as too large."""
        if n and self.left is not None:
            self.too_large = True

    def send(self, text):
        if text:
            self.run.send({self.key: text})


class HeadAndTail:
    """stderr of a command that is not a stream: its first STDERR_HEAD_BYTES and last
    STDERR_TAIL_BYTES, decoded, with a line between them saying how much was left out."""

    def __init__(self):
        self.decoder, self.head, self.head_left, self.tail, self.left_out = decoder(), "", STDERR_HEAD_BYTES, "", 0

    def feed(self, data):
        self.add(self.decoder.decode(data))

    def add(self, text):
        if self.head_left:
            head, text = split_utf8(text, self.head_left)
            self.head += head
            self.head_left = 0 if text else self.head_left - len(head.encode("utf-8"))
        if not text:
            return
        data = (self.tail + text).encode("utf-8")
        cut = max(0, len(data) - STDERR_TAIL_BYTES)
        while cut < len(data) and data[cut] & 0xC0 == 0x80:
            cut += 1
        self.left_out += cut
        self.tail = data[cut:].decode("utf-8")

    def skip(self, n):
        """n bytes it never got (OutputFile.read): the tail so far goes with them, left out."""
        self.head_left = 0
        self.left_out += len(self.tail.encode("utf-8")) + n
        self.tail, self.decoder = "", decoder()

    def end(self):
        self.add(self.decoder.decode(b"", final=True))
        gap = f"\n[agentbox-command: {self.left_out} bytes of stderr left out]\n" if self.left_out else ""
        return self.head + gap + self.tail


class OutputFile:
    """A file a mutating child writes its stdout or stderr into (O_APPEND), unlinked once open:
    its writes succeed whether or not the helper still runs. The helper reads what it wrote and
    truncates the file once it has read `bytes` of it; the child's next write lands at the start
    again. With lossless (stderr, whose tail counts), only when it has read all there is, or
    once the file holds twice `bytes`; else (stdout, past its cap then) at once. What the child
    wrote that the helper has not read then is left out, and so is, uncounted, a write that lands
    between the helper's look at the file and its truncate. So a writer faster than the reads does not grow
    the file without end either. Not RLIMIT_FSIZE: the child's own children, which write VM
    disks, would inherit it."""

    def __init__(self, bytes, lossless):
        self.bytes, self.lossless = bytes, lossless
        path = os.path.join(paths.COMMAND_OUTPUT, secrets.token_hex(16))
        self.child = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW
                             | os.O_CLOEXEC, 0o600)
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        except BaseException:
            os.close(self.child)
            raise
        finally:
            os.unlink(path)
        self.read_bytes = 0

    def read(self, sink):
        """What was written since, as far as the file reached when it looked, into sink."""
        left = os.fstat(self.fd).st_size - self.read_bytes
        while left > 0:
            data = os.read(self.fd, min(65536, left))
            if not data:
                break
            self.read_bytes += len(data)
            left -= len(data)
            sink.feed(data)
        if self.read_bytes >= self.bytes:
            unread = max(0, os.fstat(self.fd).st_size - self.read_bytes)
            if self.lossless and unread and self.read_bytes + unread <= 2 * self.bytes:
                return
            os.ftruncate(self.fd, 0)
            os.lseek(self.fd, 0, os.SEEK_SET)
            self.read_bytes = 0
            sink.skip(unread)

    def close(self):
        for fd in (self.child, self.fd):
            if fd is not None:
                os.close(fd)
        self.child = self.fd = None


# --- a command ---------------------------------------------------------------------------

class Run:
    """One command for one connection: started, its output passed on, its end answered."""

    def __init__(self, helper, conn, who, argv, stdin):
        self.helper, self.conn, self.who, self.argv, self.stdin = helper, conn, who, argv, stdin
        self.kind = COMMANDS[argv[0]]
        self.send_lock, self.client_gone = threading.Lock(), False
        self.reap_lock, self.reaped, self.exited = threading.Lock(), False, threading.Event()
        self.code, self.timed_out, self.terminating, self.process = None, False, False, None

    def send(self, obj):
        """One answer line; False once the client is gone or took none within WRITE_SECONDS.
        Then a stream ends; any other command goes on, its further output dropped."""
        line = json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.send_lock:
            if self.client_gone:
                return False
            try:
                self.conn.sendall(line)
                return True
            except OSError:
                self.client_gone = True
        if self.kind == STREAM:
            self.terminate()
        return False

    def kill(self, sig):
        """sig to the child's process group (its PID: it leads a session of its own), only while
        the child is not reaped, so never to a group ID used again since."""
        with self.reap_lock:
            if not self.reaped:
                try:
                    os.killpg(self.process.pid, sig)
                except ProcessLookupError:
                    pass

    def terminate(self):
        """End the command: TERM now, KILL after KILL_SECONDS. The request is recorded and the TERM
        sent under reap_lock, the lock wait() holds from its decision to the reap, so a request is
        either before that decision (wait() then sends the group its final KILL before it reaps the
        leader) or after the reap (then there is no group ID left to signal safely, and it records
        nothing). Never one recorded and then not acted on."""
        with self.reap_lock:
            if self.reaped:
                return
            self.terminating = True
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        timer = threading.Timer(KILL_SECONDS, self.kill, (signal.SIGKILL,))
        timer.daemon = True
        timer.start()

    def wait(self):
        """Until the child exits; then it is reaped and its exit noted (128+n for signal n)."""
        os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT)
        with self.reap_lock:
            if self.terminating:
                # what of its group outlived the TERM goes now: the unreaped child still holds the
                # group's ID, which the KILL timer may no longer use once it is reaped
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            code = self.process.wait()
            self.reaped = True
        self.code = code if code >= 0 else 128 - code
        self.exited.set()

    def ceiling(self):
        if not self.exited.is_set():
            self.timed_out = True
            self.terminate()

    def run(self):
        files, stdin_fd = [], None
        if self.kind == STREAM:
            stdin = subprocess.PIPE
        elif self.stdin is None:
            stdin = subprocess.DEVNULL
        else:
            stdin = stdin_fd = stdin_file(self.stdin.encode("utf-8"))
        try:
            if self.kind == CHANGE:
                for bytes, lossless in ((STDOUT_BYTES, False), (STDERR_FILE_BYTES, True)):
                    files.append(OutputFile(bytes, lossless))
                out, err = files[0].child, files[1].child
            else:
                out = err = subprocess.PIPE
            self.process = subprocess.Popen([self.helper.cli, *self.argv], stdin=stdin, stdout=out, stderr=err,
                                            cwd="/", env=self.helper.env, close_fds=True, start_new_session=True)
        except BaseException:
            for f in files:
                f.close()
            raise
        finally:
            if stdin_fd is not None:
                os.close(stdin_fd)
        for f in files:
            os.close(f.child)
            f.child = None
        command, pid = self.argv[0], self.process.pid
        log(f"{self.who}: {command} started, pid {pid}")
        threading.Thread(target=self.wait, name=f"wait-{pid}", daemon=True).start()
        timer = None
        if self.kind == READ:
            timer = threading.Timer(CEILING_SECONDS, self.ceiling)
            timer.daemon = True
            timer.start()
        if self.kind == STREAM:
            threading.Thread(target=self.until_client_goes, name=f"client-{pid}", daemon=True).start()
        try:
            if self.kind == STREAM:
                err = Forward(self, "err")
                self.pipes(Forward(self, "out"), err)
                err.end()
                last = {"exit": self.code}
            else:
                out = Forward(self, "out", STDOUT_BYTES)
                err = HeadAndTail()
                if self.kind == CHANGE:
                    self.files(files, out, err)
                else:
                    self.pipes(out, err)
                text = err.end()
                if text:
                    self.send({"err": text})
                if self.timed_out:
                    last = {"error": "command_timeout"}
                elif out.too_large:
                    last = {"error": "output_too_large", "exit": self.code}
                else:
                    last = {"exit": self.code}
        finally:
            if timer:
                timer.cancel()
            for f in files:
                f.close()
            if self.process.stdin:
                self.process.stdin.close()
        self.send(last)
        log(f"{self.who}: {command} ended, pid {pid}, "
            + (f"error {last['error']}" if "error" in last else f"exit {last['exit']}"))

    def pipes(self, out, err):
        """Pass on what the child writes into its pipes, until both end and the child exited, or
        once they stayed quiet DRAIN_SECONDS after it exited (a process it left behind may hold
        them), WRITE_SECONDS more at most (a slow client may have held up the passing on)."""
        selector = selectors.DefaultSelector()
        selector.register(self.process.stdout, selectors.EVENT_READ, out)
        selector.register(self.process.stderr, selectors.EVENT_READ, err)
        drained_by = latest = None
        try:
            while selector.get_map():
                read = False
                for key, _ in selector.select(timeout=0.5):
                    data = os.read(key.fd, 65536)
                    if data:
                        key.data.feed(data)
                        read = True
                    else:
                        selector.unregister(key.fileobj)
                if self.exited.is_set():
                    now = time.monotonic()
                    if latest is None:
                        drained_by, latest = now + DRAIN_SECONDS, now + DRAIN_SECONDS + WRITE_SECONDS
                    elif read:
                        drained_by = min(now + DRAIN_SECONDS, latest)
                    if now > drained_by:
                        break
            self.exited.wait()
            out.end()
        finally:
            selector.close()
            self.process.stdout.close()
            self.process.stderr.close()

    def files(self, files, out, err):
        """Pass on what the child writes into its output files, until it exited."""
        while True:
            exited = self.exited.wait(POLL_SECONDS)
            files[0].read(out)
            files[1].read(err)
            if exited:
                files[0].read(out)
                files[1].read(err)
                out.end()
                return

    def until_client_goes(self):
        """A stream's client sends nothing after its request: the end of its input, or an error
        reading it, means it went away, and the child's process group is killed (closing
        watch's stdin alone would leave a stuck watch)."""
        while not self.exited.is_set():
            try:
                if self.conn.recv(4096):
                    continue
            except socket.timeout:
                continue
            except OSError:
                pass
            with self.send_lock:
                self.client_gone = True
            self.terminate()
            return


# --- the service -------------------------------------------------------------------------

class Helper:
    def __init__(self, sock, peer_uid, caller, cli):
        self.sock, self.peer_uid, self.cli = sock, peer_uid, cli
        self.env = child_environment(caller)
        self.lock = threading.Lock()
        self.waiting = self.children = self.changes = self.streams = 0

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError as e:            # out of descriptors, for one: wait a little
                log(f"accept failed: {e.strerror or e}")
                time.sleep(0.1)
                continue
            try:
                self.admit(conn)
            except Exception as e:
                log(f"connection dropped: {type(e).__name__}")
                conn.close()

    def admit(self, conn):
        """The peer's UID first, before the connection counts for anything; then the cap on
        connections waiting for their request; then a thread of its own."""
        pid, uid = peer(conn)
        who = f"uid {uid} pid {pid}"
        if uid != self.peer_uid:
            return self.turn_away(conn, who, "peer_refused")
        with self.lock:
            busy = self.waiting >= WAITING
            if not busy:
                self.waiting += 1
        if busy:
            return self.turn_away(conn, who, "helper_busy")
        try:
            threading.Thread(target=self.connection, args=(conn, who), daemon=True).start()
        except RuntimeError:
            with self.lock:
                self.waiting -= 1
            self.turn_away(conn, who, "helper_busy")

    @staticmethod
    def turn_away(conn, who, code):
        """The code where the connection takes it at once (best effort), then closed."""
        log(f"{who}: refused, {code}")
        conn.setblocking(False)
        try:
            conn.send(json.dumps({"error": code}).encode() + b"\n")
        except OSError:
            pass
        hang_up(conn)

    def take(self, kind):
        """A place among the running children of this kind, or helper_busy."""
        with self.lock:
            if kind == STREAM:
                if self.streams >= STREAMS:
                    raise Refusal("helper_busy")
                self.streams += 1
                return
            if self.children >= CHILDREN or kind == CHANGE and self.changes >= CHANGES:
                raise Refusal("helper_busy")
            self.children += 1
            if kind == CHANGE:
                self.changes += 1

    def give_back(self, kind):
        with self.lock:
            if kind == STREAM:
                self.streams -= 1
            else:
                self.children -= 1
                if kind == CHANGE:
                    self.changes -= 1

    def give_back_at_end(self, pid, kind):
        try:
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        except ChildProcessError:
            pass                            # reaped already
        self.give_back(kind)

    def connection(self, conn, who):
        try:
            try:
                line = read_request(conn)
            finally:
                with self.lock:
                    self.waiting -= 1
            argv, stdin = check(line)
            kind = COMMANDS[argv[0]]
            self.take(kind)
            run, held = Run(self, conn, who, argv, stdin), False
            try:
                conn.settimeout(WRITE_SECONDS)
                run.run()
            except Exception as e:
                if run.process is None:
                    raise
                # it started: how it ends is unknown, so no answer (helper_no_answer), and its
                # place stays taken until it ends; a stream is not left running
                log(f"{who}: {argv[0]} failed after it started, pid {run.process.pid}, "
                    f"{type(e).__name__}: {e}")
                if kind == STREAM:
                    run.terminate()
                held = True
                threading.Thread(target=self.give_back_at_end, args=(run.process.pid, kind), daemon=True).start()
            finally:
                if not held:
                    self.give_back(kind)
        except Refusal as r:
            log(f"{who}: " + (f"{r.label} " if r.label else "") + f"refused, {r.code}")
            self.answer(conn, {"error": r.code})
        except Exception as e:
            log(f"{who}: failed, {type(e).__name__}: {e}")
            self.answer(conn, {"error": "action_failed"})
        finally:
            hang_up(conn)

    @staticmethod
    def answer(conn, obj):
        try:
            conn.settimeout(WRITE_SECONDS)
            conn.sendall(json.dumps(obj).encode() + b"\n")
        except OSError:
            pass


def hang_up(conn):
    """The connection closed so that the client reads what it was sent first: what it sent and
    nobody read (a request turned away) would make the close a reset, which drops the answer.
    The end of its input also wakes a stream's reader of it (Run.until_client_goes)."""
    try:
        conn.shutdown(socket.SHUT_WR)
        conn.setblocking(False)
        for _ in range(16):
            if not conn.recv(65536):
                break
    except OSError:
        pass
    try:
        conn.shutdown(socket.SHUT_RD)
    except OSError:
        pass
    conn.close()


def test_caller():
    """(name, uid, gid) from AGENTBOX_COMMAND_TEST_CALLER, only with the test seams; else None."""
    if not paths.ROOT:
        return None
    name, _, ids = os.environ.get("AGENTBOX_COMMAND_TEST_CALLER", "").partition(":")
    uid, _, gid = ids.partition(":")
    return (name, int(uid), int(gid)) if name and uid.isdigit() and gid.isdigit() else None


def seam(name):
    """A test seam's value, only while AGENTBOX_ROOT is set; else None."""
    return os.environ.get(name) or None if paths.ROOT else None


def main():
    os.umask(0o022)
    caller = test_caller()
    if caller is None:
        try:
            user = pwd.getpwnam(CONTROL_ROOM_USER)
        except KeyError:
            print(f"agentbox-command: no user {CONTROL_ROOM_USER}", file=sys.stderr)
            return 1
        caller = (user.pw_name, user.pw_uid, user.pw_gid)
    peer_uid = seam("AGENTBOX_COMMAND_TEST_PEER_UID")
    peer_uid = int(peer_uid) if peer_uid and peer_uid.isdigit() else caller[1]
    sock = listening_socket(seam("AGENTBOX_COMMAND_TEST_SOCKET"))
    if sock is None:
        print("agentbox-command: no listening socket from systemd (agentbox-command.socket)", file=sys.stderr)
        return 1
    for directory in (paths.COMMAND_TMP, paths.COMMAND_OUTPUT):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    helper = Helper(sock, peer_uid, caller, seam("AGENTBOX_COMMAND_TEST_CLI") or paths.CLI)
    log("ready; commands an earlier helper started, if any, run on untracked")
    helper.serve()
