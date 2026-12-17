# The Control Room runs agentbox through a root helper on a Unix socket, not through sudo

Status: Accepted by the owner on 2026-12-18. Not implemented; the work is tracked in #307. The research behind it, with its sources, is [docs/research/control-room-root-helper.md](../research/control-room-root-helper.md).

## Context

The Control Room's backend runs as the unprivileged user `agentbox-web` and changes the Host only by running `agentbox` as root ([ADR 0006](0006-agentbox-is-a-dependency-free-python-package.md)). Today it does that through sudo. Every action is one call of `sudo -n /usr/bin/agentbox <command> --actor=… …` (`web/agentbox-web`, `AGENTBOX`, `run`, and `Watch` for the long-running `agentbox watch`). Two independent fences limit what that call can do:

- One sudoers rule, `rpm/agentbox-web.sudoers`, uses a regular expression to pin the first argument to the 73 Control Room commands. This needs sudo 1.9.10 or later. The package requires that version and checks the rule with `visudo` at build time and again in `%post`.
- `agentbox` itself, which sudo started for `agentbox-web` (it reads `SUDO_USER`), refuses every other command, `--force`, and the options and arguments a command keeps for the CLI at the Host (`check_control_room` in `agentbox/cli.py`).

Tests hold the rule's list equal to the commands' declarations and to the calls in the backend (`tests/test_control_room_sudo.py`).

That rule does not carry over to other kinds of Host:

- **Ubuntu.** Since 25.10 Ubuntu's default sudo is sudo-rs. Its parser refuses any argument that starts with `^` ("regular expressions are not supported"). It accepts one line per command with `*` as the last argument.
- **macOS 13** ([ADR 0028](0028-a-mac-becomes-a-host-natively.md)) ships Apple's sudo 1.9.5p2, which has no regular expressions. macOS 14 and later ship 1.9.13p2 or later.
- **The backend itself.** sudo is setuid, so `agentbox-web.service` cannot have `NoNewPrivileges` or an empty capability set (`rpm/units/agentbox-web.service`: "sudo needs new privileges"). Every root `agentbox` the Control Room starts runs inside the web unit's cgroup and namespaces.

## Decision

The owner decided on 2026-12-18 (option C of the research) that the Control Room stops using sudo. A **root helper** listens on a Unix socket, the Control Room sends it one request per connection, and the helper runs `/usr/bin/agentbox`. Linux and macOS use the same design. What the owner gave as reasons, in substance:

- Ubuntu's default sudo-rs rejects today's rule, and macOS 13's sudo has no regular expressions.
- One privilege path serves every kind of Host instead of one sudoers dialect per OS.
- With setuid gone, the Control Room's own service can be hardened.

The details the owner agreed to:

- **One long-running helper**, part of the agentbox package, standard library only, started with `python3 -I`. It runs a thread per connection: `Accept=no` on Linux, and on macOS one daemon that gets or binds a listening socket.
- **The socket** lies in a root-owned `0755` directory that tmpfiles makes. The socket node is `root:agentbox-web`, mode `0660`. The Control Room's client refuses a socket node that root does not own.
- **The peer is checked by UID**, from `SO_PEERCRED` on Linux and `LOCAL_PEERCRED` on macOS. Both kernels record the UID at `connect()`. Every UID but `agentbox-web`'s is refused. The peer's PID never decides anything.
- **Two independent fences, as today.** The helper does not import the CLI. It checks the request's size and deadline, the shape of argv, `argv[0]` against its own small static list of Control Room commands, and argv for `--force` or `--force=…` with its own scan. A test holds the list equal to `cli.control_room_commands()`, as `test_control_room_sudo.py` does for the sudoers file today. `agentbox` then makes its own full check, unchanged.
- **The helper sets `SUDO_USER`, `SUDO_UID` and `SUDO_GID` itself**, to `agentbox-web`'s name and IDs, in an environment it builds from scratch. The six places that read them keep working unchanged:
  - `check_control_room` in `agentbox/cli.py`
  - the `build_vm` refusal in `agentbox/settings.py`
  - the actor at the terminal in `agentbox/activity.py`
  - setup's refusal of service users in `agentbox/hoststeps.py` and `agentbox/setup.py`
  - `callers.sudo_user` in `agentbox/callers.py`
- **Two classes of request:**
  - **The stream (`watch`).** Its stdin stays open until the client disconnects, and the helper kills it then. Its output has no cap.
  - **Every other command.** It gets its stdin data, then EOF, and finishes even when the client goes away. Running children have a cap, and so do mutating commands running at once. Output beyond its cap gives a stable error code; the helper does not silently kill a command that succeeds.
- **Error codes** ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)). `sudo_failed` stays for the CLI's own refusals, such as a root-only command run without root. The helper's new codes, such as `helper_unavailable` and `request_too_large`, go into the backend's table, [docs/control-room-api.md](../control-room-api.md) and both UI locales. The helper's refusal of a command or of `--force` reuses `control_room_refused`.
- **Hardening.** The helper's unit starts with the options under which root `agentbox` already runs inside `agentbox-web.service` today: `ProtectHome`, `PrivateTmp`, `ProtectKernelTunables` and `ProtectControlGroups`. `NoNewPrivileges` comes only after a test on Fedora shows that SELinux still lets the helper's children (`virsh`, `nft`, podman) work under it. Once sudo is gone, `agentbox-web.service` gains `NoNewPrivileges=yes` and an empty capability set.
- **An update does not kill a running `create`.** The helper's `KillMode` and how an update restarts it are chosen so that commands running at the time finish.
- **What goes**: the sudoers file, its `visudo` checks in the spec's `%check` and in `agentbox-package sudoers-check`, and `Requires: sudo`.

Open, to be settled at the hardware test on a Mac (#303):

- the name of the Control Room's service user on macOS, and how its UID is chosen;
- launchd socket activation through `ctypes` (`launch_activate_socket`), or a daemon that binds its own socket in a root-owned directory;
- which `python3` a Mac Host uses to run the helper and `agentbox`.

## Trade-offs

These were put to the owner before they decided. They are considered here, not given as the owner's reasons.

- **New root code that parses input from a service on the network.** sudo's matching has been reviewed for a long time. The helper is new code and must stay small and be tested like the proxy. The checks it makes before anything runs are the size, deadline, argv shape, command list and `--force`. `agentbox`'s own check remains behind them.
- **What sudo gave for free.** sudo logged every allowed and denied command to syslog, and the helper must write that line itself. sudo also opened a PAM session, which nothing here needs.
- **A root process that runs all the time**, instead of a sudo process per call. While `watch` is open, one runs anyway.
- **Gained:**
  - argv is matched element by element. The ambiguity of sudo joining the arguments with spaces, where a first argument `start setup` still matches the rule, is gone.
  - The package no longer depends on which sudo the OS ships: sudo.ws, sudo-rs, or Apple's 1.9.5p2 to 1.9.17p2.
  - Root work runs in the helper's unit, not in the web unit's cgroup.
  - The web unit can drop setuid.
- **The helper's list is a second list of the commands**, as the sudoers file is today. The test that holds it equal keeps them from drifting. Calling the CLI's check from the helper would give one list but one fence.
- **Linux sandboxing versus one code path.** `Accept=yes` would give each connection a process and sandbox of its own, but only on Linux. `Accept=no` is the same code as on macOS, and it is testable without systemd, as the proxy is. On a Mac the helper's narrow code is the only boundary, since launchd has no sandbox options like systemd's.
- **The trust model does not change** ([ADR 0019](0019-the-host-and-what-its-owner-writes-are-trusted.md)). Code running as `agentbox-web` reaches the Control Room's commands and never `--force`, as it does through sudo today.

## Considered Options

- **Option B: one sudo-rs line per command** (`/usr/bin/agentbox start *`, in a `Cmnd_Alias`). sudo-rs matches argv as a vector, so this is stricter than today's rule, and it would unblock Ubuntu without new code. It was not taken because:
  - It does not help macOS 13.
  - It keeps the setuid dependency, so `agentbox-web` still cannot have `NoNewPrivileges`.
  - Classic sudo matches `*` against the joined string, and `watch`, called without arguments, would need a `""` line there. Whether one file passes both `visudo` implementations is unverified.
- **Classic sudo on Ubuntu** (`update-alternatives --set sudo /usr/bin/sudo.ws`): rejected. It changes the Host's sudo for every user. Ubuntu has announced a plan for sudo-rs to be the only sudo in its main archive from 26.10 (a plan, not a confirmed state), and the switch does nothing for macOS 13.
- **polkit and pkexec**: rejected.
  - pkexec is itself setuid root, so the backend still could not have `NoNewPrivileges`.
  - It needs polkitd and rules in a second language (JavaScript), and an action file per command to match the first argument.
  - Talking to polkit directly needs a D-Bus client, which Python's standard library does not have.
  - macOS has no polkit.
- **systemd-run / run0**: rejected. run0 needs no setuid, but it authorizes through polkit with the right "manage units", not "run `agentbox start`". Whether a polkit rule can pin the command line is unverified, and run0 exists on Linux only.

## Consequences

- One privilege path for the Control Room on Fedora, Ubuntu and a Mac. No sudoers file is left to keep in step with the commands.
- `agentbox-web.service` loses setuid. A compromised backend can then do no more than connect to the socket and send what the helper's and `agentbox`'s fences allow.
- Activity entries that root `agentbox` writes for the Control Room come from the helper's unit instead of `agentbox-web.service`. The actor, from `--actor`, is unchanged.
- ARCHITECTURE.md (Control Room, Settings, Where the files live, the threat model) and the rows of [docs/claims.md](../claims.md) that quote the sudo rule describe it until #307 replaces it. That PR rewrites them. [ADR 0018](0018-recipes-define-images-on-the-host.md) is amended.
- ARCHITECTURE.md and the UI already call `agentbox watch` "the root helper". The implementation names one or the other differently, so that the term keeps one meaning.
- The environment variables `SUDO_USER`, `SUDO_UID` and `SUDO_GID` keep their names, though sudo no longer sets them for the Control Room.
