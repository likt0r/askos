# The Control Room runs agentbox through a command helper on a Unix socket, not through sudo

Status: Accepted by the owner on 2026-12-18. Not implemented; the work is tracked in #307. The research behind it, with its sources, is [docs/research/control-room-root-helper.md](../research/control-room-root-helper.md).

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

- **Option C of the research.** The Control Room stops using sudo. A root service, the **command helper**, listens on a Unix socket. The Control Room sends it one request per connection, and the command helper runs `/usr/bin/agentbox`.
- **One design for Linux and macOS**, with **one long-running helper**.
- **The socket** is `root:agentbox-web`, mode `0660`, in a root-owned `0755` directory. The Control Room's client refuses a socket node that root does not own.
- **The peer is checked by UID**, never by PID.
- **The helper does not import the CLI.** It keeps its own static list of Control Room commands and its own scan for `--force`. `agentbox`'s own check stays behind it, so there are two independent fences, as with sudo today.
- **The helper sets `SUDO_USER`, `SUDO_UID` and `SUDO_GID` itself**, so the six places that read them keep working unchanged:
  - `check_control_room` in `agentbox/cli.py`
  - the `build_vm` refusal in `agentbox/settings.py`
  - the actor at the terminal in `agentbox/activity.py`
  - setup's refusal of service users in `agentbox/hoststeps.py` and `agentbox/setup.py`
  - `callers.sudo_user` in `agentbox/callers.py`
- **`watch` is killed when its client disconnects. Every other command finishes.** Running children have a cap, and so do mutating commands running at once.
- **Output beyond its cap gives a stable error code** ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)).
- **`sudo_failed` stays** for the CLI's own refusals, such as a root-only command run without root. New codes go into the backend's table, [docs/control-room-api.md](../control-room-api.md) and both UI locales.
- **`NoNewPrivileges` for the helper** comes only after a test shows that SELinux still lets its children work under it. **`agentbox-web.service` gets `NoNewPrivileges=yes` and no capabilities** once sudo is gone.
- **The macOS details stay open** until the hardware test (#303):
  - the name of the Control Room's service user on macOS, and how its UID is chosen;
  - launchd socket activation through `ctypes` (`launch_activate_socket`), or a daemon that binds its own socket in a root-owned directory;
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
- **Connections.** On Linux the helper takes the listening socket from systemd (`Accept=no`, `LISTEN_FDS` and `LISTEN_PID` checked) and runs a thread per connection. It reads the peer's UID with `SO_PEERCRED`, or `LOCAL_PEERCRED` on macOS. The socket's directory is made by tmpfiles.
- **Commands it knows.** The helper's list marks each command as the stream (`watch`, the only Control Room command declared `stream=True`) or as mutating (`read_only` false: 52 of the 73). A test holds the list, both flags included, equal to the declarations.
- **Limits:**
  - `watch` streams have a cap of their own, 2, apart from the cap on other running children.
  - Connections that have not yet sent their request have a cap.
  - The request has a size limit and a deadline.
  - A client that stops reading gets a write timeout. Past it, a command's further output is dropped and the command goes on; a `watch` stream is killed.
  - Output beyond its cap is answered with `output_too_large` and the command's exit code.
  - A connection that ends without an exit or error line is a failure with a code of its own, never success.
- **No wall-clock ceiling for commands other than `watch`.** Killing a `create` halfway leaves half a VM behind.
- **Updates.** An update restarts only `agentbox-command.service`, never its socket. The service has `KillMode=process`, so commands running at the time finish. Their output therefore never goes into a pipe whose reader can vanish. `agentbox-web.service` orders itself after the socket.
- **Hardening.** The helper's unit starts with the options under which root `agentbox` already runs inside `agentbox-web.service` today: `ProtectHome`, `PrivateTmp`, `ProtectKernelTunables` and `ProtectControlGroups`. `agentbox-web.service` also gets `RestrictSUIDSGID=yes`.
- **The `SUDO_*` names stay**, although sudo does not set them for the Control Room.
- **New codes**, for example `helper_unavailable`, `request_too_large`, `output_too_large`, `helper_busy` and `helper_no_answer`. The helper's refusal of a command or of `--force` reuses `control_room_refused`.

## Trade-offs

These were put to the owner, or raised in review. They are considered here, not given as the owner's reasons.

- **New root code that parses input from a service on the network.** sudo's matching has been reviewed for a long time. The command helper is new code and must stay small and be tested like the proxy. The checks it makes before anything runs are the size, deadline, argv shape, command list and `--force`. `agentbox`'s own check remains behind them.
- **What sudo gives for free.** sudo logs every allowed and denied command to syslog, and the helper must write that line itself. sudo also opens a PAM session, which nothing here needs.
- **A root process that runs all the time**, instead of a sudo process per call. While `watch` is open, one runs anyway.
- **No ceiling on a command's run time.** A mutating command that hangs holds its slot among the mutating commands until the owner acts. A kill halfway through a `create`, Reset or Build would leave half a state behind, which is worse.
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
- ARCHITECTURE.md (Control Room, Settings, Where the files live, the threat model) and the rows of [docs/claims.md](../claims.md) that quote the sudo rule describe the sudo rule until #307 replaces it. That PR rewrites them. [ADR 0018](0018-recipes-define-images-on-the-host.md) carries an amendment.
