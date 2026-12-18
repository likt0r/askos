# A command helper for the Control Room on Linux and macOS (research)

Researched on 2026-12-17 for the question: should the Control Room stop using `sudo` and talk to
a small root service, the command helper, over a Unix socket (option C), and how would that look on Fedora, Ubuntu and
a native macOS Host ([ADR 0028](../adr/0028-a-mac-becomes-a-host-natively.md))? Every claim has
a source. Repo files are cited as `path:line`. Source code on GitHub/GitLab is cited at the commit
read that day. **Unverified** marks anything not traced to a primary source.

What was decided is in [ADR 0029](../adr/0029-the-control-room-runs-agentbox-through-a-command-helper.md), with the units `agentbox-command.socket` and `.service`. This file says "the helper" for
the command helper throughout; "root helper" is the name of `agentbox watch` (GLOSSARY). Where
it differs from the proposals below, the ADR holds; each such place carries a note
"Superseded by ADR 0029".

## Summary and recommendation

**One design works on both platforms:** a command helper, written as part of the `agentbox` package
(standard library only, `python3 -I`, [ADR 0006](../adr/0006-agentbox-is-a-dependency-free-python-package.md)),
listening on a Unix stream socket. For every connection it:

1. gets the peer's UID from the kernel: `SO_PEERCRED` on Linux, `LOCAL_PEERCRED` on macOS. Both
   are snapshots taken at `connect()`, and both can be read with Python's `socket.getsockopt`;
2. refuses every UID except `agentbox-web`'s;
3. reads one bounded JSON request (argv, stdin);
4. checks the command against `control_room_commands()` and refuses `--force`, using the same
   code that `agentbox` uses (`agentbox/cli.py:58-92`);
   _Superseded by ADR 0029: the helper does not import the CLI; it keeps its own static list,
   held equal to `control_room_commands()` by a test, and its own `--force` scan._
5. runs `/usr/bin/agentbox` with a fixed environment and a marker that names the Control Room as
   the caller (this replaces `SUDO_USER`);
   _Superseded by ADR 0029: no new marker; the helper sets `SUDO_USER`, `SUDO_UID` and
   `SUDO_GID` itself, so the six readers (§6) stay as they are._
6. streams stdout, stderr and the exit code back as JSON lines.

`agentbox` keeps its own second check, as it does today.

What differs per platform is only how the helper gets its socket and what can confine it:

- **Linux.** A systemd socket unit with `ListenStream=/run/…/helper.sock`, `SocketGroup=agentbox-web`
  and `SocketMode=0660` (or `SocketUser=agentbox-web` with `0600`; _decided in ADR 0029:
  `root:agentbox-web` `0660` in a root-owned `0755` directory_), and `Accept=no`. The helper
  takes fd 3 from `LISTEN_FDS`, as `proxy/agentbox-proxy:954-958` already does. Give the helper unit
  only the hardening that the root `agentbox` already runs under today, inside
  `agentbox-web.service`: `ProtectHome`, `PrivateTmp`, `ProtectKernelTunables` and
  `ProtectControlGroups`. The big gain is on the other side: without a setuid `sudo`,
  `agentbox-web.service` can get `NoNewPrivileges=yes` and an empty `CapabilityBoundingSet=`.
- **macOS.** A plain LaunchDaemon plist in `/Library/LaunchDaemons`, installed by an ordinary
  installer package. Its `Sockets` key uses `SockPathName`, `SockPathMode`, `SockPathOwner` and
  `SockPathGroup`. The helper gets the socket with `launch_activate_socket()` through `ctypes`.
  The fallback is a `KeepAlive` daemon that binds the socket itself. You don't need `SMAppService`
  (it needs an app bundle) or `SMJobBless` (deprecated; needs signed bundles). launchd has no
  equivalent of systemd's sandbox options, so on a Mac the helper's narrow code is the only
  boundary.

**Short-term option for Ubuntu (option B):** sudo-rs cannot parse the regex, but it does accept one
rule line per command with `*` as the last argument (`/usr/bin/agentbox start *`). It compares
arguments element by element, so this is even stricter than classic sudo's joined-string match.
That would unblock Ubuntu without new code. It does not help macOS 13 (whose sudo 1.9.5p2 has no
regex) and it keeps the setuid dependency.
_Not taken (ADR 0029): the owner chose option C now, for every kind of Host._

## 1. Linux: the helper itself

**Socket activation.**
- [systemd.socket(5)](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html):
  - `ListenStream=` with a path starting with `/` creates an `AF_UNIX` file socket.
  - `SocketUser=`/`SocketGroup=` set the node's owner (added in v214). Without them, the node
    belongs to root.
  - `SocketMode=` defaults to `0666` and `DirectoryMode=` to `0755`.
  - `Accept=yes` spawns one instance of a template `foo@.service` per connection and passes only
    the connection socket. `Accept=no` (the default) passes the listening socket to a single
    service.
  - The page says `Accept=yes` "simplifies the implementation" and "enables stronger security
    (since the various sandboxing options can be used to isolate parallel connections)".
    `MaxConnections=` (default 64) caps the instances, and `MaxConnectionsPerSource=` counts by
    source UID for `AF_UNIX`.
- [sd_listen_fds(3)](https://www.freedesktop.org/software/systemd/man/latest/sd_listen_fds.html):
  the fds start at 3 (`SD_LISTEN_FDS_START`). A process may use them only if `$LISTEN_PID` equals
  its own PID, and since v259 also `$LISTEN_PIDFDID`.
- The proxy reads only `LISTEN_FDS == "1"` and skips the PID check (`proxy/agentbox-proxy:954-955`).
  The helper should check `LISTEN_PID` too.
- Podman ships the same pattern for its API: `ListenStream=%t/podman/podman.sock`,
  `SocketMode=0660`, `DirectoryMode=0700`
  ([podman.socket:5-8](https://github.com/podman-container-tools/podman/blob/38b856bc543d3145f9bc99d6630e65acf8ef4575/contrib/systemd/system/podman.socket#L5-L8)).

**`Accept=yes` or `Accept=no`.** The helper is a relay either way: it must keep `agentbox`'s
stdout, stderr and exit code apart, so it cannot simply `exec` `agentbox` on the connection. That
leaves two choices:

- `Accept=no` plus one process that runs a thread per connection. This is the same code on macOS,
  where launchd hands over a listening socket (§3), and it can be tested without systemd, as the
  proxy is.
- `Accept=yes`. This gives each connection its own process and sandbox, but works on Linux only.

Recommendation: `Accept=no`, with a connection cap enforced by the helper.

**Peer identity.**
- [unix(7)](https://man7.org/linux/man-pages/man7/unix.7.html): `SO_PEERCRED` returns the peer's
  pid, uid and gid "in effect at the time of the call to connect(2), listen(2), or socketpair(2)".
- It returns one gid only. A supplementary-group check would need `SO_PEERGROUPS`, which Python
  does not expose (checked on Python 3.14.11 locally). So **check the UID**.
- Python exposes `socket.SO_PEERCRED`
  ([socketmodule.c:8347-8348](https://github.com/python/cpython/blob/277c57dec13dc6f6dfd0d9d374501b4156e193c5/Modules/socketmodule.c#L8347-L8352));
  parse the result with `struct.unpack("3i", …)`.
- `SO_PEERPIDFD` returns a pidfd for the peer process. It arrived with commit
  [7b26952a91cf](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=7b26952a91cf65ff1cc867a2382a8964d8c0ee7d)
  ("direct analog of SO_PEERCRED"). I checked with GitHub's compare API that `v6.5` contains the
  commit and `v6.4` does not, so it is **Linux 6.5**. Its value is 77 on asm-generic architectures
  ([socket.h:136](https://github.com/torvalds/linux/blob/f6d1bb828be5f391126146200bc99f4b4ad0fee3/include/uapi/asm-generic/socket.h#L135-L136)).
- **Python has no `SO_PEERPIDFD` constant.** It is absent in 3.14.11 here and absent from CPython
  `main` `socketmodule.c`. Using it would mean the literal 77, plus `os.pidfd_open`-style handling.
  The helper does not need a PID to decide, only for log lines.
- systemd 258 added `PassPIDFD=` (systemd.socket(5)). It is not needed here.

**What the helper's sandbox breaks.**
- Everything `agentbox` runs directly inherits the helper's namespaces: a child stays in its
  parent's mount namespace unless it uses `CLONE_NEWNS`
  ([clone(2)](https://man7.org/linux/man-pages/man2/clone.2.html)).
- Units that `agentbox` starts through `systemctl` (Builds, timers) are forked by the service
  manager and do not inherit it. `run0`'s page states the same principle for transient services
  (§2).
- An existing fact settles the safe set: today `sudo` runs root `agentbox` *inside*
  `agentbox-web.service`. That unit has `ProtectHome=yes`, `PrivateTmp=yes`,
  `ProtectKernelTunables=yes` and `ProtectControlGroups=yes`, and no capability limit
  (`rpm/units/agentbox-web.service:13-17`). So every Control Room command already works under
  those four options.

Options in the generated units (`agentbox/generate.py:40-44, 714-722, 799-821`) that would break,
with the reason from
[systemd.exec(5)](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html):

| Option | Effect on the helper |
|---|---|
| `PrivateNetwork=yes` | Its own network namespace, so `nft` would change the wrong ruleset ("will disconnect all socket families from the host, including AF_NETLINK"). Breaks. |
| `RestrictNamespaces=yes` | Blocks `unshare(2)`/`setns(2)`. `agentbox` runs `unshare --net` (`agentbox/archive_import.py:85`, `agentbox/build_vm.py:370`). Breaks wherever a Control Room command reaches that code. |
| `CapabilityBoundingSet=` (empty) / narrow | Root `agentbox` needs `CAP_NET_ADMIN` (nft), `CAP_SYS_ADMIN` (unshare, mounts), `CAP_SETUID`/`CAP_SETGID` (`setpriv`), `CAP_DAC_OVERRIDE`, `CAP_CHOWN`… Breaks unless carefully listed. |
| `ProtectSystem=full`/`strict` | `/etc` (or everything) becomes read-only. `agentbox` writes `/etc/agentbox` and generated units, so this needs a `ReadWritePaths=` list that would drift. |
| `PrivateDevices=yes` | Minimal `/dev`, drops `CAP_MKNOD`/`CAP_SYS_RAWIO`, and "may not be used for services which shall be able to install mount points in the main mount namespace". Risky. |
| `ProtectKernelModules=yes` | Blocks explicit module loading. Automatic loading "might still happen". nft's autoload behaviour is **unverified**. |
| `NoNewPrivileges=yes` | The helper needs no setuid. Whether SELinux domain transitions under NNP still work for `virsh`/`nft` on Fedora is **unverified**. Test before enabling. |

**sudo-rs and option B.**
- sudo-rs's own sudoers page: a command may list exact arguments, `""` for none, or `*` as the last
  argument for "zero or more subsequent arguments". "Wildcards in command line arguments are not
  supported" ([sudoers.5.md:151, 322](https://github.com/trifectatechfoundation/sudo-rs/blob/86f38748ccf4cb3097d5b95fc0c54b0f9948126f/docs/man/sudoers.5.md#L151)).
- The parser rejects an argument starting with `^` with "regular expressions are not supported",
  turns a final `*` into a prefix match, and rejects `?*[` elsewhere
  ([tokens.rs:198-229](https://github.com/trifectatechfoundation/sudo-rs/blob/86f38748ccf4cb3097d5b95fc0c54b0f9948126f/src/sudoers/tokens.rs#L198-L229)).
- Matching is `args.starts_with(vec)` or `args == vec` on the **argv vector**
  ([mod.rs:677-688](https://github.com/trifectatechfoundation/sudo-rs/blob/86f38748ccf4cb3097d5b95fc0c54b0f9948126f/src/sudoers/mod.rs#L677-L688)).
  So 73 lines of the form `/usr/bin/agentbox <cmd> *` (in a `Cmnd_Alias`) pin argv[1] exactly.
  The joined-string ambiguity described at `ARCHITECTURE.md:1681-1682` does not arise.
- sudo-rs sets `SUDO_USER`/`SUDO_UID`
  ([environment.rs:56-63](https://github.com/trifectatechfoundation/sudo-rs/blob/86f38748ccf4cb3097d5b95fc0c54b0f9948126f/src/sudo/env/environment.rs#L56-L63)),
  so `check_control_room` keeps working. It logs to syslog
  ([sudoers.5.md:23](https://github.com/trifectatechfoundation/sudo-rs/blob/86f38748ccf4cb3097d5b95fc0c54b0f9948126f/docs/man/sudoers.5.md#L23)).
- Classic sudo matches `*` in arguments against the arguments joined with spaces ("Wildcards can
  match any character, including white space",
  [sudoers(5)](https://www.sudo.ws/docs/man/sudoers.man/)). There, `start *` does not match a bare
  `start`, so `watch` (called without arguments) would need a `""` line.
- **Unverified:** whether one file passes both `visudo -c` implementations.

**Ubuntu.**
- sudo-rs is the default "starting with Ubuntu 25.10". Earlier releases keep sudo.ws, and "sudo.ws
  remain[s] available" ([Ubuntu docs](https://ubuntu.com/server/docs/reference/other-tools/sudo-rs/)).
- Classic sudo stays installed as `/usr/bin/sudo.ws`/`/usr/sbin/visudo.ws`. You switch with
  `update-alternatives --set sudo /usr/bin/sudo.ws`
  ([Ubuntu Discourse, 2025-09-02](https://discourse.ubuntu.com/t/sudo-rs-is-now-default-for-questing-quokka/66497)).
- The same post plans "26.10 when sudo-rs is the only sudo provider in the main archive". That is
  a plan, not a confirmed state.

## 2. Linux alternatives, briefly

- **pkexec / polkit.**
  - pkexec selects an action by `org.freedesktop.policykit.exec.path`, and can also match
    `exec.argv1` (the first argument). It resets the environment and sets `PKEXEC_UID`
    ([pkexec(1)](https://www.freedesktop.org/software/polkit/docs/latest/pkexec.1.html)).
  - Rules are JavaScript in `/etc/polkit-1/rules.d`
    ([polkit(8)](https://www.freedesktop.org/software/polkit/docs/latest/polkit.8.html)).
  - pkexec is itself a SUID-root program
    ([Qualys, CVE-2021-4034](https://www.qualys.com/2022/01/25/cve-2021-4034/pwnkit.txt)), so
    `agentbox-web` still could not have `NoNewPrivileges`.
  - It needs polkitd, a second policy language and a per-command action file (73 of them for
    `exec.argv1`). macOS has no polkit.
  - Using polkit over D-Bus directly needs a D-Bus client, and Python's standard library has none
    ([module index](https://docs.python.org/3/py-modindex.html)). Does not fit.
- **systemd-run / run0.**
  - run0 uses no setuid. It authorizes through polkit `org.freedesktop.systemd1.manage-units` and
    runs the command in "a fresh, isolated service forked off by the service manager"
    ([run0(1)](https://www.freedesktop.org/software/systemd/man/latest/run0.html), options from
    v256).
  - The grant is "manage units", not "run `agentbox start`". Narrowing it needs a polkit JS rule
    that inspects the unit details; whether that can pin the command line is **unverified**.
  - Linux only; not suitable as the shared design.
- **Cockpit**, a Python project with the same need, starts its root bridge through `sudo` or
  pkexec
  ([superuser.py](https://github.com/cockpit-project/cockpit/blob/f4bfe6a3d29bda073bc9fe774f0f9c574f83f8dc/src/cockpit/superuser.py#L27-L60)).
  That is today's model, so it inherits the same sudo-rs problem.

## 3. macOS: the helper

**LaunchDaemon and socket activation.**
- Apple's guide puts daemon plists in `/Library/LaunchDaemons`, says they must be root-owned and
  not group- or world-writable, and says a daemon must not daemonize. It also says to use the
  `UserName`/`GroupName` keys rather than setting IDs in code
  ([Creating Launch Daemons and Agents](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html),
  archived, updated 2016-09-13).
- launchd.plist(5) (read from a copy of Apple's man page dated "Darwin, 30 July, 2019",
  [mirror](https://leancrew.com/all-this/man/man5/launchd.plist.html); **check `man launchd.plist`
  on a Mac**):
  - `Sockets` jobs "must check-in to get a copy of the file descriptors using the
    launch_activate_socket(3) API".
  - `SockPathName` implies a Unix socket.
  - `SockPathOwner`/`SockPathGroup` take numeric IDs.
  - `SockPathMode` must be written in decimal ("Property lists don't support octal").
  - `UserName`/`GroupName` apply only in the system domain.
  - `inetdCompatibility` passes the socket on stdio, but "For new projects, this key should be
    avoided".
- `launch_activate_socket(const char *name, int **fds, size_t *cnt)`, available since macOS
  10.10. It returns `ENOENT`, `ESRCH` (the caller is not managed by launchd) or `EALREADY`
  ([Apple docs](https://developer.apple.com/documentation/xpc/launch_activate_socket)).
- From Python: `ctypes` can load libSystem. On macOS, `ctypes.util.find_library` resolves names
  through `dyld_find`, which checks the dyld shared cache
  ([util.py:107-118](https://github.com/python/cpython/blob/277c57dec13dc6f6dfd0d9d374501b4156e193c5/Lib/ctypes/util.py#L107-L118),
  [dyld.py:10,134](https://github.com/python/cpython/blob/277c57dec13dc6f6dfd0d9d374501b4156e193c5/Lib/ctypes/macholib/dyld.py#L10)).
  The returned array must be freed with `free()`. **Unverified on a real Mac.**
- Fallback without `ctypes`: a `RunAtLoad`/`KeepAlive` daemon binds the socket itself in a
  root-owned directory.

**SMAppService / SMJobBless.**
- `SMAppService` (macOS 13+) registers daemons whose plist is in "the calling app's
  `Contents/Library/LaunchDaemons` directory"
  ([daemon(plistName:)](https://developer.apple.com/documentation/servicemanagement/smappservice/daemon(plistname:))).
  The daemon does not start "until an admin approves the LaunchDaemon"
  ([register()](https://developer.apple.com/documentation/servicemanagement/smappservice/register())).
  So it needs an app bundle.
- `SMJobBless` has been deprecated since macOS 13 and requires that "Xcode must sign both the
  calling app and target executable tool", with code-signing requirements in both Info.plists
  ([SMJobBless](https://developer.apple.com/documentation/servicemanagement/smjobbless(_:_:_:_:))).
- Apple still describes plists that installers write into `/Library/LaunchDaemons` as the pre-13
  way, and documents how macOS 13+ shows them: "Every app that supports a … LaunchDaemon has a
  corresponding switch in the Login Items panel". An unsigned legacy daemon is listed by "the
  executable name from the Program or ProgramArguments key"
  ([Updating helper executables](https://developer.apple.com/documentation/servicemanagement/updating-helper-executables-from-earlier-versions-of-macos)).
  - Consequence: a plain package can install the daemon.
  - Caveat (inference, **unverified**): System Settings may show `python3` and offer the user a
    switch that turns the helper off.
- Notarization covers "flat installer packages", and Gatekeeper checks it when software is first
  installed
  ([Notarizing](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution)).
  Whether `sudo installer -pkg` of an unnotarized package is blocked is **unverified**.

**Sandboxing.** The launchd.plist(5) copy has no sandbox key, only resource-limit keys,
`ProcessType` and similar. App Sandbox entitlements need a signed bundle. I did not research
`sandbox-exec` (**unverified**). ADR 0028 already lists hardening on a Mac as open.

**Peer identity (XNU source,
[f6217f8](https://github.com/apple-oss-distributions/xnu/tree/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea)).**
- `bsd/sys/un.h:85-93` defines:
  - `SOL_LOCAL 0`
  - `LOCAL_PEERCRED 0x001`
  - `LOCAL_PEERPID 0x002`
  - `LOCAL_PEEREPID 0x003`
  - `LOCAL_PEERUUID 0x004`
  - `LOCAL_PEERTOKEN 0x006`
- `struct xucred` is `{u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[NGROUPS]}`
  (`bsd/sys/ucred.h:203-211`), with `NGROUPS` = 16 (`bsd/sys/syslimits.h:104`). Group lists are
  therefore truncated, which is one more reason to check the UID.
- `LOCAL_PEERCRED` is copied "from its process structure at the time of connect()"
  (`bsd/kern/uipc_usrreq.c:1427-1434`), so it is a stable snapshot.
- `LOCAL_PEERPID` returns the peer socket's `last_pid` (`uipc_usrreq.c:851-873`): the last
  process to use the socket, not necessarily the one that connected.
- `LOCAL_PEERTOKEN` looks up that `last_pid` *at query time* and asks that process for its audit
  token (`uipc_usrreq.c:900-930`). It is not a connect-time snapshot.
- `connect()` checks `KAUTH_VNODE_WRITE_DATA` on the socket file (`uipc_usrreq.c:1345`), so file
  permissions do apply on macOS. unix(7) warns that portable code should not rely on them.
- libvirt reads the same options this way, rejecting `cr_version != XUCRED_VERSION` and
  `cr_ngroups` outside 1..NGROUPS
  ([virnetsocket.c:1467-1531](https://gitlab.com/libvirt/libvirt/-/blob/e9ab469d0b9ca9c6e9b90a886566bac8e1cfdd6e/src/rpc/virnetsocket.c#L1467-L1531)).
- **In Python:**
  - CPython exports `socket.LOCAL_PEERCRED` when the header defines it
    ([socketmodule.c:8350-8351](https://github.com/python/cpython/blob/277c57dec13dc6f6dfd0d9d374501b4156e193c5/Modules/socketmodule.c#L8350-L8352)),
    and CPython builds with `_DARWIN_C_SOURCE`
    ([configure.ac:286-288](https://github.com/python/cpython/blob/277c57dec13dc6f6dfd0d9d374501b4156e193c5/configure.ac#L286-L288)),
    which `un.h` requires. Presence on a real Mac is **unverified**.
  - `SOL_LOCAL` and `LOCAL_PEERPID` are not exported, so use the literals 0 and 2:
    `sock.getsockopt(0, socket.LOCAL_PEERCRED, 76)`, then `struct.unpack("IIh16I", …)`.
  - `getpeereid()` is not in Python (absent from `socketmodule.c`).
  - The audit token needs `ctypes` plus libbsm, and is not needed here.

**macOS's own sudo as a fallback.** These are Apple's open-source sudo versions per macOS release
([distribution-macOS](https://github.com/apple-oss-distributions/distribution-macOS) submodule
`sudo` at each tag, version from `configure.ac` in
[apple-oss-distributions/sudo](https://github.com/apple-oss-distributions/sudo)). Regular
expressions arrived in sudo 1.9.10
([NEWS:1010,1061](https://github.com/sudo-project/sudo/blob/8f971e17101d935cc59e137b46b77d8b075e2ef0/NEWS#L1061-L1066)).

| macOS | Apple tag | sudo | regex rule |
|---|---|---|---|
| 13.0, 13.5 | sudo-97.40.2, sudo-97.100.3 | 1.9.5p2 | no |
| 14.0, 14.6, 15.0, 15.6, 26.0 | sudo-106 … sudo-114.0.2 | 1.9.13p2 | yes |
| 26.1 – 26.5 | sudo-114.40.5 … sudo-114.100.11 | 1.9.17p2 | yes |

Apple's sudoers has `#includedir /private/etc/sudoers.d`
([files/sudoers:64](https://github.com/apple-oss-distributions/sudo/blob/sudo-114.100.11/files/sudoers#L64)).
So on macOS 14+ the current rule would likely work. That is **unverified**, because Apple
patches sudo (library validation, MDM; see `sudo.plist`).

## 4. Users on macOS

- `dscl . create /Users/<name> …` creates records and sets `IsHidden 1`
  ([Apple Support 102099](https://support.apple.com/en-us/102099), archived). The fields
  `UniqueID`, `PrimaryGroupID`, `UserShell /usr/bin/false` and `NFSHomeDirectory /var/empty`
  follow the same command form.
- The underscore convention for service accounts (`_www`, …) and the UID ranges come from
  secondary sources only: role accounts via `sysadminctl -addUser _name -UID n -roleAccount` must
  start with `_`, with a UID of 200–400 on older macOS and 450–499 on newer ones
  ([ss64](https://ss64.com/mac/sysadminctl.html), [mkuser](https://github.com/freegeek-pdx/mkuser)).
  **Unverified: run `sysadminctl` with no arguments on each supported release.**
- The plist's `SockPathOwner`/`SockPathGroup` are numeric (§3), so the installer must create the
  user before writing the plist. The helper should look the UID up by name when it starts rather
  than hard-code it.

## 5. The protocol

How comparable projects do it:

| Project | Transport and access | Note |
|---|---|---|
| Docker | REST over a Unix socket, "traditional Unix permission checks" ([docs](https://docs.docker.com/engine/security/)) | "only trusted users should be allowed to control your Docker daemon" |
| Podman | REST over a socket-activated unit, mode 0660 | podman.socket, above |
| libvirt | RW socket at mode 0700, or polkit with `auth_unix_rw` ([auth](https://libvirt.org/auth.html)) | Peer identity via `SO_PEERCRED` plus process start time, to guard against PID reuse ([virnetsocket.c:1409-1448](https://gitlab.com/libvirt/libvirt/-/blob/e9ab469d0b9ca9c6e9b90a886566bac8e1cfdd6e/src/rpc/virnetsocket.c#L1409-L1448)) |
| Tailscale | HTTP LocalAPI on a Unix socket; peer creds through `SO_PEERCRED` on Linux and `LOCAL_PEERCRED`+`LOCAL_PEERPID` on macOS ([peercred](https://github.com/tailscale/peercred/blob/35a0c7bd7edcd37323f9dc391a826dca04242346/peercred_darwin.go#L38-L47)) | "Only root is a local admin… tailscaled cannot tell whether they have authenticated to sudo, only that a rule exists" ([actor.go:244-248](https://github.com/tailscale/tailscale/blob/c3c5be122050b78df50791ef909b62ac9c762bf0/ipn/ipnserver/actor.go#L208-L250)) |
| Cockpit | Length-prefixed frames on stdio ([protocol.md:35-39](https://github.com/cockpit-project/cockpit/blob/f4bfe6a3d29bda073bc9fe774f0f9c574f83f8dc/doc/protocol.md#L35-L39)) | |

The Control Room needs none of HTTP, channels or multiplexing. It has one client UID and one fixed
vocabulary. A minimal design (my proposal, not taken from a source):

- **One request per connection.** The client sends one line of UTF-8 JSON:
  `{"v": 1, "argv": ["start", "--actor=…", "dev", "--json"], "stdin": "…" | null}`.
  - Limit the line to 64 KiB. Today the backend accepts request bodies of at most 8 KiB
    (`web/agentbox-web:107`), and every argument and stdin value comes from one body.
  - Give the client 5 s to send it.
  - argv: at most about 64 elements, all strings, no NUL bytes.
  - Refuse an unknown `v`.
- **Response: JSON lines, one key each.** `{"out": "…"}` and `{"err": "…"}` as output arrives, and
  finally `{"exit": n}`, or `{"error": code}` when the helper itself refuses.
  - The same framing serves short commands and `watch`. `watch` already writes one JSON line per
    event and ends when its stdin closes; `_stdin_closes` treats a pipe or a socket alike
    (`agentbox/watch.py:45, 426-442`).
  - `build-log` is a one-shot `run_json` call in the backend (`web/agentbox-web:2068`), so it
    needs no streaming.
  - Cap stdout and stderr (for example 16 MiB and 64 KiB). Kill the child on overflow.
    _Superseded by ADR 0029: no kill. Past its cap stdout is dropped, the command finishes, and
    the answer is `output_too_large` with its exit code; of stderr the head and the tail are
    kept, since the backend reads agentbox's `--json` failure from its last lines._
- **Time limits.** Today the client chooses timeouts of up to 600 s (`web/agentbox-web:1485`). The
  helper should enforce its own ceiling for everything except `watch`.
  _Superseded by ADR 0029: a ceiling for read-only commands only (a little above 120 s, the longest the backend
  waits for one); mutating commands get none, since a kill halfway through a `create` leaves
  half a state, and a hung one holds its slot until the owner ends it._
  - When the client disconnects, the helper closes the child's stdin. Whether it should also kill
    a mutating command is an open point.
    _Superseded by ADR 0029: `watch` is killed on disconnect; every other command finishes._
- **Error codes** ([ADR 0012](../adr/0012-the-server-speaks-english-with-stable-codes.md)): the
  helper's own refusals need stable codes, for example `helper_unavailable` (in place of the
  backend's `sudo_failed` for sudo's own refusal, `web/agentbox-web:973, 1150`; the CLI also
  names `sudo_failed` itself when a root-only command runs without root, `agentbox/cli.py:206`,
  `agentbox/callers.py:67`), `request_too_large` and `control_room_refused` (reused). `agentbox`'s own `--json` error object is passed through unchanged in `err`.

## 6. Security notes

- **What the helper must check, in order:**
  1. the peer UID equals `agentbox-web`'s, from `SO_PEERCRED`/`LOCAL_PEERCRED`. Also keep the
     socket's own file mode and owner (Linux and XNU both check write permission on connect);
  2. the request size, the deadline for reading it, and the argv shape;
  3. `argv[0]` is in `control_room_commands()`;
  4. no `--force`/`--force=…`, and only the options each command allows for the Control Room.

  Checks 3 and 4 call the same functions as `check_control_room` (`agentbox/cli.py:58-92`). That
  removes the duplicated list in the sudoers file and its test (`tests/test_control_room_sudo.py`).
  `agentbox` checks again itself.
  _Superseded by ADR 0029: check 3 uses the helper's own static list (a test holds it equal to
  the declarations), check 4 is the helper's own scan for `--force` only; the per-command options
  stay `agentbox`'s check. Two independent fences, as sudoers and `agentbox` are today._
- **The caller marker.** Today six places read the variables sudo sets: `check_control_room`
  and `activity.terminal_user()` trust `SUDO_USER` (`agentbox/cli.py:69`,
  `agentbox/activity.py:125`), and so do the `build_vm` refusal (`agentbox/settings.py:303`) and
  setup (`agentbox/hoststeps.py:112-115`, which also reads `SUDO_UID`, and
  `agentbox/setup.py:252`); `callers.sudo_user()` reads `SUDO_UID` and `SUDO_GID`
  (`agentbox/callers.py:33-36`). A new marker would have to replace all six. The helper must start `agentbox`
  with an environment it builds from scratch (fixed `PATH`, no inherited variables) and set its
  own marker. That is safe because only root can start root `agentbox`.
- **TOCTOU and PID reuse.** Decide only on the UID, which is captured at `connect()` on both
  kernels. Do not use the PID for decisions:
  - Linux's pid is a snapshot that can be recycled once the process exits. Use `SO_PEERPIDFD`
    (6.5+) if a process check is ever needed. libvirt adds the start time for the same reason.
  - macOS's `LOCAL_PEERPID`/`LOCAL_PEERTOKEN` follow `last_pid` at query time.
- **Logging.** sudo logs every allowed and denied command to syslog by default (`log_allowed` and
  `log_denied` "on by default", [sudoers(5)](https://www.sudo.ws/docs/man/sudoers.man/); sudo-rs
  also logs to syslog). The helper should write one line per request to the journal (Linux) or the
  chosen log (macOS; which log a Mac Host uses is open, ADR 0028): peer UID and PID, command, exit code. Never argv values beyond the command,
  and never stdin.
  - Activity is unchanged: the backend passes `--actor=<device, address>` right after the command
    (`web/agentbox-web:1214-1215`), and `agentbox` records it (`agentbox/cli.py:195-209`).
- **What is lost compared with sudo:**
  - sudo's long-reviewed matching and PAM session.
  - The syslog line, which must be rebuilt in the helper.
  - New root code that parses input from a service on the network (the Control Room listens on
    loopback, or in Network mode on the home network; it is not meant to face the internet). It
    must stay small and be tested like the proxy.
  - A root process that runs permanently while `watch` is open.
- **What is gained:**
  - `agentbox-web.service` can drop the comment "sudo needs new privileges"
    (`rpm/units/agentbox-web.service:13`) and get `NoNewPrivileges=yes`,
    `CapabilityBoundingSet=` and `RestrictSUIDSGID=yes`. (ADR 0029: the first two decided by the
    owner, `RestrictSUIDSGID=yes` proposed.)
  - Root work runs in the helper's unit, apart from the web unit's cgroup and namespaces.
  - argv is matched as a vector.
  - The command list has one source.
    _Superseded by ADR 0029: the helper keeps its own list, held equal to the declarations by a
    test, so that it stays a fence independent of `agentbox`'s own check._
  - There is no dependency on which sudo the OS ships (sudo-rs, sudo.ws, Apple's 1.9.5p2 to
    1.9.17p2). The package drops `BuildRequires`, `Requires` and `Requires(post): sudo >= 1.9.10`
    (`rpm/agentbox.spec:29-35, 63-64`).
- **The trust model does not change**
  ([ADR 0019](../adr/0019-the-host-and-what-its-owner-writes-are-trusted.md)). Code running as
  `agentbox-web` still reaches exactly the Control Room commands and never `--force`.
  `ARCHITECTURE.md:1675-1690`, `ARCHITECTURE.md:2416-2418` and the rows of `docs/claims.md:356-359`
  describe the sudo rule and must be rewritten in the PR that replaces it.

## Open points for the owner

As they stand after ADR 0029. "Owner" means decided by the owner on 2026-12-18; "proposed" means
proposed in review, not stated by the owner.

| # | Question | State |
|---|---|---|
| 1 | Option C now, or option B (per-command sudo-rs lines) for Ubuntu first and C later? | Owner: option C now |
| 2 | `Accept=no` with one helper process for both platforms, or `Accept=yes` on Linux? | Owner: one long-running helper; `Accept=no` proposed |
| 3 | Socket ownership: `SocketUser=agentbox-web` with `0600`, or `root:agentbox-web` with `0660`? | Owner: `root:agentbox-web` `0660` in a root-owned `0755` directory; the client refuses a node not owned by root |
| 4 | Kill the running `agentbox` on disconnect or at a ceiling, or let it finish? | Owner: `watch` is killed on disconnect, every other command finishes; proposed: a ceiling a little above 120 s for read-only commands only, none for mutating ones |
| 5 | New error codes; rename `sudo_failed`? | Owner: `sudo_failed` stays for the CLI's own refusals, new codes for the helper |
| 6 | Hardening beyond the four options proven today | Owner: helper `NoNewPrivileges` only after an SELinux test; `agentbox-web.service` `NoNewPrivileges=yes` and no capabilities |
| 7a | macOS: the service user's name and UID policy | Open until the hardware test (#303) |
| 7b | macOS: launchd socket activation through `ctypes`, or a daemon that binds its own socket | Open until #303 |
| 7c | macOS: which `python3` the Host uses | Open until #303 |

## To verify on a real Mac

- `socket.LOCAL_PEERCRED` exists in the Python that the Host will use. Also: which Python that is
  (`/usr/bin/python3` is a Command Line Tools shim, **unverified**), and whether it runs `-I`
  cleanly from launchd.
- `ctypes` → `launch_activate_socket("Listener", …)` returns the socket. Check `SockPathMode`
  (decimal), `SockPathOwner`/`SockPathGroup` and `UserName` from `man launchd.plist` on that
  release.
- `getsockopt(0, LOCAL_PEERCRED, 76)` returns the client UID across `fork`/`exec` in the client,
  and `cr_version == 0`.
- Whether a plain or unnotarized `.pkg` that installs the plist with `installer -pkg` triggers a
  Background Items notification, how System Settings lists the helper, and whether the user can
  switch it off.
- `sysadminctl -roleAccount` UID range and the `_` prefix on each supported macOS.
- Apple's sudo on macOS 14+ accepts today's regex rule from `/private/etc/sudoers.d` (the fallback).
