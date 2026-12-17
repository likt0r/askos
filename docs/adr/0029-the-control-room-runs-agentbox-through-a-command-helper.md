# The Control Room runs agentbox through a command helper on a Unix socket, not through sudo

Status: The decision ("Decided by the owner") was accepted by the owner on 2026-12-18. The proposals ("Follows from it, or proposed in review") are open to refinement in #307, and the point on the Control Room's port awaits the owner's confirmation. Not implemented; the work is tracked in #307. The research behind it, with its sources, is [docs/research/control-room-command-helper.md](../research/control-room-command-helper.md).

## Context

The Control Room's backend runs as the unprivileged user `agentbox-web` and changes the Host only by running `agentbox` as root ([ADR 0006](0006-agentbox-is-a-dependency-free-python-package.md)). It does that through sudo. Every action is one call of `sudo -n /usr/bin/agentbox <command> --actor=… …` (`web/agentbox-web`, `AGENTBOX`, `run`, and `Watch` for the long-running `agentbox watch`). Two independent fences limit what that call can do:

- One sudoers rule, `rpm/agentbox-web.sudoers`, uses a regular expression to pin the first argument to the 73 Control Room commands. This needs sudo 1.9.10 or later. The package requires that version and checks the rule with `visudo` at build time and again in `%post`.
- `agentbox` itself, which sudo started for `agentbox-web` (it reads `SUDO_USER`), refuses every other command, `--force`, and the options and arguments a command keeps for the CLI at the Host (`check_control_room` in `agentbox/cli.py`).

Tests hold the rule's list equal to the commands' declarations and to the calls in the backend (`tests/test_control_room_sudo.py`).

That rule does not carry over to other kinds of Host:

- **Ubuntu.** Since 25.10 Ubuntu's default sudo is sudo-rs. Its parser refuses any argument that starts with `^` ("regular expressions are not supported"). It accepts one line per command with `*` as the last argument.
- **macOS 13** ([ADR 0028](0028-a-mac-becomes-a-host-natively.md)) ships Apple's sudo 1.9.5p2, which has no regular expressions. macOS 14 and later ship 1.9.13p2 or later.
- **The backend itself.** sudo is setuid, so `agentbox-web.service` runs without `NoNewPrivileges` and without a capability limit (`rpm/units/agentbox-web.service`: "sudo needs new privileges"). Every root `agentbox` the Control Room starts runs inside the web unit's cgroup and namespaces.

## Decided by the owner (2026-12-18)

- **Option C of the research.** The Control Room stops using sudo. A root service, the **command helper**, listens on a Unix socket. The Control Room sends it one request per connection, and the command helper runs `/usr/bin/agentbox`. "The helper" in this record always means the command helper.
- **One design for Linux and macOS**, with **one long-running helper**.
- **The socket** is `root:agentbox-web`, mode `0660`, in a root-owned `0755` directory. The Control Room's client refuses a socket node that root does not own.
- **The peer is checked by UID**, never by PID.
- **The helper does not import the CLI.** It keeps its own static list of Control Room commands, which a test holds equal to `cli.control_room_commands()`, and its own scan for `--force`.
- **The helper sets `SUDO_USER`, `SUDO_UID` and `SUDO_GID` itself**, so the six places that read them keep working unchanged:
  - `check_control_room` in `agentbox/cli.py`
  - the `build_vm` refusal in `agentbox/settings.py`
  - the actor at the terminal in `agentbox/activity.py`
  - setup's refusal of service users in `agentbox/hoststeps.py` and `agentbox/setup.py`
  - `callers.sudo_user` in `agentbox/callers.py`
- **`watch` is killed when its client disconnects. Every other command finishes.** Running children have a cap, and so do mutating commands running at once.
- **Output beyond its cap gives a stable error code** ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)).
- **`sudo_failed` stays** for the CLI's own refusals, such as a root-only command run without root.
- **`NoNewPrivileges` for the helper** comes only after a test shows that SELinux still lets its children work under it. **`agentbox-web.service` gets `NoNewPrivileges=yes` and no capabilities** once sudo is gone.
- **The macOS details stay open** until the hardware test (#303):
  - the name of the Control Room's service user on macOS, and how its UID is chosen;
  - launchd socket activation through `ctypes` (`launch_activate_socket`), or a launchd job that binds its own socket in a root-owned directory;
  - which `python3` a Mac Host uses.

The reasons, as the research and the plan put to the owner gave them:

- Ubuntu's default sudo-rs rejects today's rule, and macOS 13's sudo has no regular expressions.
- One privilege path serves every kind of Host, instead of one sudoers dialect per OS.
- Without setuid, the Control Room's own service can be hardened.

## Follows from it, or proposed in review

Proposed in the research, the plan and the review of this record. The owner was given these and did not object, but did not state them. #307 may refine them.

- **Names.** The units are `agentbox-command.socket` and `agentbox-command.service`. `agentbox watch` keeps the name "root helper" that ARCHITECTURE.md, the API docs and the UI give it.
  - No other unit name collides. `activity.SERVICE_UNIT` matches only the proxy, token service and Anthropic route units.
  - A VM named `command` has the libvirt domain `agentbox-command`. That is libvirt's name, not a unit's.
- **The program.** It is part of the agentbox package, standard library only, and starts with `python3 -I`.
- **Connections.**
  - On Linux the helper takes the listening socket from systemd (`Accept=no`, `LISTEN_FDS` and `LISTEN_PID` checked) and runs a thread per connection. Without `LISTEN_FDS` it exits, unless the test seams are on (see Test seams).
  - It reads the peer's UID with `SO_PEERCRED`, or `LOCAL_PEERCRED` on macOS, before the connection counts for anything.
  - The package's tmpfiles entry makes the socket's directory. A `RuntimeDirectory=` would not do: systemd removes it when the service stops, and the socket with it.
  - The client checks three things: that root owns the directory and that neither group nor others can write it; that the node is a socket owned by root; and, after connecting, that the server's UID is 0 (`SO_PEERCRED`, or `LOCAL_PEERCRED` on macOS).
- **Test seams**, of the helper and of the client alike, are read only while `AGENTBOX_ROOT` is set, as the CLI's are (`paths.tunable`). This includes the helper's limits (ceiling, timeouts, caps and counts), so that tests can exercise them. In production the helper's environment is its unit's, which only root writes. Tests may run as root, in VMs and containers, so the seams do not depend on the UID.
- **Two independent fences, as with sudo today.** `agentbox`'s own check (`check_control_room`) stays behind the helper's.
- **Commands it knows.** The helper's list marks each command as the stream (`watch`, the only Control Room command declared `stream=True`) or as mutating (`read_only` false: 52 of the 73). The test that holds the list equal to the declarations compares both flags as well.
- **Limits:**
  - `watch` streams have a cap of their own, 2, apart from the cap on other running children.
  - Connections that have not yet sent their request have a cap. Beyond it the helper sends `{"error": "helper_busy"}` where it can, then closes.
  - The request has a size limit and a deadline.
  - A client that stops reading gets a write timeout. Past it, a command's further output is dropped and the command goes on; a `watch` stream is killed.
- **Output beyond its cap:**
  - stdout past its cap is dropped, and the answer is `output_too_large` with the command's exit code.
  - Of stderr the helper keeps the head and the tail, since the backend reads agentbox's `--json` failure from its last lines.
- **Run time:**
  - Read-only commands other than `watch` have a ceiling a little above 120 s, for example 130 s. 120 s is the longest the backend waits for one: `run`'s default, which `describe`, `activity`, `check-regex` and `github-app` also pass.
    - So the backend answers first, with its own `504 timeout`, and the helper kills the read shortly after, answering `command_timeout` to a client that is still there.
    - Killing a read is harmless.
  - Mutating commands have no ceiling, since killing a `create` halfway leaves half a VM behind.
  - The helper logs every command's start, with its PID, and its end. A hung command therefore shows in `journalctl -u agentbox-command` as started and not ended, and among the processes `systemctl status agentbox-command` lists.
  - The owner ends a hung command as root with `kill -- -<pgid>` (TERM to its process group, which is its PID, since every child gets a session of its own), then `kill -KILL -- -<pgid>` if it is still there after a few seconds. Afterwards the owner cleans up what it left, as after any interrupted command.
  - A child killed by a signal reports exit `128+n`.
- **`helper_no_answer`.** A connection that ends without an exit or error line is a failure with this code, never success. It means the outcome is unknown and the command may still be running, for example after a restart of the helper. The API docs and the UI say so.
- **Updates.** An update restarts only `agentbox-command.service`, never its socket. The service has `KillMode=process` and `Restart=on-failure`, so commands running at the time finish.
  - The new helper does not know the left-over children and does not count them against its caps. At start it logs that earlier children, if any, are untracked.
  - `Restart=on-failure` keeps systemd's default start limit (5 starts in 10 s). Past it, the service and its socket fail, the client gets `helper_unavailable`, and the owner runs `systemctl reset-failed agentbox-command.socket agentbox-command.service` and starts the socket again. A helper that crashes that often has a fault to fix, not to restart around.
  - Mutating commands write their output into files instead of pipes, because a pipe's reader can vanish. The files lie in a root-only directory on the state disk (`/var/lib/agentbox`), not in `PrivateTmp` or a tmpfs. They are unlinked once open, and the helper truncates them past the cap, so each holds at most about its cap. After a restart nobody truncates them, but no mutating Control Room command streams, and each writes little.
  - Read-only commands use pipes, and a restart may end them.
  - stdin goes in through a memfd, or an unlinked file on macOS, so a helper that dies cannot cut it short.
  - The helper's unit has `PrivateTmp`, and a private `/tmp` goes when the service stops, even under a running `create`. So the children get `TMPDIR` on the state disk, for example `/var/lib/agentbox/command-tmp` (root, `0700`, made by tmpfiles). The CLI's temporary files come from Python's `tempfile` without `dir=` (`agentbox/virsh.py`, `agentbox/build_vm.py`, `agentbox/archive_import.py`, `agentbox/build_vm_run.py`), and `tempfile` honours `TMPDIR`.
  - `agentbox-web.service` orders itself after the socket.
- **Hardening.** The helper's unit starts with the options under which root `agentbox` already runs inside `agentbox-web.service` today: `ProtectHome`, `PrivateTmp`, `ProtectKernelTunables` and `ProtectControlGroups`. `agentbox-web.service` also gets `RestrictSUIDSGID=yes`.
- **The Control Room's port is 1024 or higher, awaiting the owner's confirmation.** With no capabilities, `agentbox-web.service` cannot bind a port below 1024. Today the Host setup accepts any port from 1 to 65535 (`agentbox/hostsetup.py`), and the default is 8800. The proposed way is that the Host setup refuses a `web_port` below 1024. The alternative is to keep `CAP_NET_BIND_SERVICE` for that unit, which departs from "no capabilities".
- **The `SUDO_*` names stay**, although sudo does not set them for the Control Room.
- **New codes** go into the backend's table, [docs/control-room-api.md](../control-room-api.md) and both UI locales ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)). One for every refusal and failure, for example:
  - `bad_request`: malformed JSON or argv, or an unknown `v`;
  - `request_too_large`;
  - `request_timeout`: the request was not read within its deadline;
  - `peer_refused`: a wrong UID. The helper logs it; the peer itself is never the Control Room;
  - `helper_busy`;
  - `command_timeout`: the read-only ceiling. It is apart from the backend's own `504 timeout`;
  - `output_too_large`: carries the exit code, and its message says that the command finished with that code;
  - on the client side, `helper_unavailable` and `helper_no_answer`.

  The helper's refusal of a command or of `--force` reuses `control_room_refused`.

## Trade-offs

These were put to the owner, or raised in review. They are considered here, not given as the owner's reasons.

- **New root code that parses input from a service on the network.** sudo's matching has been reviewed for a long time. The command helper is new code and must stay small and be tested like the proxy. The checks it makes before anything runs are the size, deadline, argv shape, command list and `--force`. `agentbox`'s own check remains behind them.
- **What sudo gives for free.** sudo logs every allowed and denied command to syslog, and the helper must write that line itself. sudo also opens a PAM session, which nothing here needs.
- **A root process that runs all the time**, instead of a sudo process per call. While `watch` is open, one runs anyway.
- **No ceiling on a mutating command's run time.** A mutating command that hangs holds its slot among the mutating commands until the owner finds and ends it, as above. A kill halfway through a `create`, Reset or Build would leave half a state behind, which is worse. Read-only commands have a ceiling, since killing them leaves nothing half done.
- **What the helper gains:**
  - argv is matched element by element. sudo matches the arguments joined with spaces, so a first argument `start setup` passes its rule; the helper's list gives no such ambiguity.
  - The package depends on no particular sudo: sudo.ws, sudo-rs, or Apple's 1.9.5p2 to 1.9.17p2.
  - Root work runs in the helper's unit, apart from the web unit's cgroup.
  - The web unit runs without setuid.
- **The helper's list is a second list of the commands**, as the sudoers file is. The test that holds it equal keeps them from drifting. Calling the CLI's check from the helper would give one list but one fence.
- **Linux sandboxing versus one code path.** `Accept=yes` would give each connection a process and sandbox of its own, but only on Linux. `Accept=no` is the same code as on macOS, and it is testable without systemd, as the proxy is. On a Mac the helper's narrow code is the only boundary, since launchd has no sandbox options like systemd's.
- **The trust model stays as it is** ([ADR 0019](0019-the-host-and-what-its-owner-writes-are-trusted.md)). Code running as `agentbox-web` reaches the Control Room's commands and never `--force`, as it does through sudo.

## Considered Options

- **Option B: one sudo-rs line per command** (`/usr/bin/agentbox start *`, in a `Cmnd_Alias`). sudo-rs matches argv as a vector, so this is stricter than today's rule, and it would unblock Ubuntu without new code. Not taken, because:
  - It does not help macOS 13.
  - It keeps the setuid dependency, so `agentbox-web` still runs without `NoNewPrivileges`.
  - Classic sudo matches `*` against the joined string, and `watch`, called without arguments, would need a `""` line there. Whether one file passes both `visudo` implementations is unverified.
- **Classic sudo on Ubuntu** (`update-alternatives --set sudo /usr/bin/sudo.ws`): not taken. It changes the Host's sudo for every user. Ubuntu plans sudo-rs as the only sudo in its main archive from 26.10 (a plan, not a confirmed state). The switch does nothing for macOS 13.
- **polkit and pkexec**: not taken.
  - pkexec is itself setuid root, so the backend would still run without `NoNewPrivileges`.
  - It needs polkitd and rules in a second language (JavaScript), and an action file per command to match the first argument.
  - Talking to polkit directly needs a D-Bus client, which Python's standard library does not have.
  - macOS has no polkit.
- **systemd-run / run0**: not taken. run0 needs no setuid, but it authorizes through polkit with the right "manage units", not "run `agentbox start`". Whether a polkit rule can pin the command line is unverified, and run0 exists on Linux only.

## Consequences

- The Control Room has one privilege path on Fedora, Ubuntu and a Mac. No sudoers file has to be kept in step with the commands.
- `agentbox-web.service` runs without setuid. A compromised backend can connect to the socket and send what the helper's and `agentbox`'s fences allow, and nothing more.
- Activity entries that root `agentbox` writes for the Control Room come from `agentbox-command.service`, not from `agentbox-web.service`. Their actor, from `--actor`, is the same.
- ARCHITECTURE.md (Control Room, Settings, Where the files live, the threat model) and the rows of [docs/claims.md](../claims.md) that quote the sudo rule describe the sudo rule until #307 replaces it. That PR rewrites them. [ADR 0009](0009-agent-box-ships-as-a-fedora-rpm.md) and [ADR 0018](0018-recipes-define-images-on-the-host.md) carry an amendment.
