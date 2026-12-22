# Architecture

Terms follow [GLOSSARY.md](GLOSSARY.md). Decisions with lasting consequences are recorded in
[docs/adr/](docs/adr/).

## Threat model

Agent Box shrinks the blast radius of coding agents: each agent works in a VM with only the
access its work needs, so that what goes wrong in one VM stays in it. It is built for:

1. **Keeping work and private apart.** Work and private projects, or any two the owner keeps
   apart, run in different VMs; nothing of one reaches the other unless both are given the
   same: every VM starts with the Allowlist entries a new Host has, most of which take uploads
   ([Egress](#egress)), and the owner can give two VMs an entry for every VM, the same GitHub
   owner, folder, Image (every Image sits on the Base Build), paired laptop or Claude account;
   and every VM reaches the same services on the Host
   ([The boundary of a VM](#the-boundary-of-a-vm))
   ([ADR 0001](docs/adr/0001-vm-is-the-unit-of-separation.md)).
2. **Least privilege for agents.** An agent gets what its work needs and no more: the
   destinations on its Allowlist, GitHub tokens for one repository and one hour, nothing of
   the Host but what the owner brings in (`agentbox import`), and no credential of the owner:
   its VM's Claude token stays on the Host, and the agent can only use it through the Anthropic
   route of its token service.
3. **Rogue or manipulated agents.** An agent follows instructions planted in a repository,
   issue or web page, or simply goes wrong, and tries to read credentials, reach other
   machines, send data out or destroy work.
4. **Supply-chain attacks through packages** in the daily work in a VM. A dependency runs code
   at install, build or run time that steals tokens and spreads (Shai-Hulud, s1ngularity,
   chalk/debug, axios, TanStack, keyv). Against it stand the package minimum age and no install
   scripts ([Packages](#packages)), the VM that bounds what such code reaches, and detection:
   the proxy knows malware, phishing and exfiltration destinations (the Watchlist and its
   Feeds), keeps those with strong Signals blocked, raises an Alert and pauses the VM
   ([Detection](#detection)). In the Build of an Image only the package minimum age and the pins
   stand against such code, and it runs in throwaway build VMs there, or as root on the Host
   while the Setting `build_vm` is off (on Fedora only: on Ubuntu Builds run only in build
   VMs, [ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md))
   ([Agent Box's own code](#agent-boxs-own-code)).
5. **Credentials leaked by accident.** A token ends up in a commit, a log, an issue or a web
   page. What a VM holds is narrow and, where it can be, short-lived.

Trusted, and so not defended against
([ADR 0019](docs/adr/0019-the-host-and-what-its-owner-writes-are-trusted.md)):

- **The Host and whoever administers it**: root, the members of `libvirt` and the owner
  signed in to the Control Room. They control every VM anyway. Someone who only gets hold of
  such access, such as a stolen Control Room session, is not trusted; what stands against
  them is listed under [The Host](#the-host).
- **What goes into an Image by the owner's hand**: the Release's Containerfiles, which the
  owner installs with the Release, and the owner's Recipes are written, or reviewed, in good
  faith. The Safeguard check after every Build is
  written against mistakes and convenient edits in them, not against an Image its author made
  to get past it. Code that runs during a Build is not trusted: a package or a download there
  is a supply-chain attack (4) and can undermine a Safeguard in a way the check does not see
  ([Inside a VM](#inside-a-vm)); a Recipe an agent wrote and nobody reviewed is a rogue agent's
  work (3).

Out of scope as well: theft of the Host, targeted attacks against its owner, attacks on the
laptops that drive the agents.

Where the layers below stop short of these goals is listed in [What it does not
protect against](#what-it-does-not-protect-against); how to report a hole privately is in
[SECURITY.md](SECURITY.md).

## Overview

```mermaid
flowchart LR
  subgraph laptops["Laptops (Network mode: home network or WireGuard)"]
    orca["Orca app"]
    browser["Browser"]
  end
  subgraph host["Host"]
    gui["Orca port per VM<br/>wakes the VM on connect"]
    cr["Control Room<br/>HTTPS :8800, password"]
    cli["agentbox CLI (root)"]
    proxy["Resolver and Allowlist proxy per VM<br/>:53 and :443 on the VM network"]
    gh["GitHub token service per VM<br/>:9100 on the VM network"]
    key[("GitHub App keys<br/>readable only by agentbox-gh")]
    route["Anthropic route per VM<br/>:9101 on the VM network"]
    ctoken[("Claude tokens<br/>readable only by agentbox-claude")]
    subgraph vmnet["Isolated network per VM (10.77.N.0/24)"]
      vm["VM<br/>orca serve, agents, Docker"]
    end
  end
  internet(("Internet"))
  github(("GitHub"))
  anthropic(("api.anthropic.com"))

  orca --> gui --> vm
  browser --> cr --> cli
  vm -- "every name resolves to the Host;<br/>TLS, destination from the handshake" --> proxy -- "allowlisted domains only" --> internet
  vm -- "owner/repo" --> gh --> key
  gh -- "1-hour token, one repo" --> github
  vm -- "Claude Code with the VM's placeholder" --> route --> ctoken
  route -- "the real token, own verified TLS" --> anthropic
```

## Layers

### Host access
- SSH: key only, one admin user, no forwarding. The desktop can be turned off; the Host
  boots to a text console and the disk passphrase is entered over a remote keyboard. This is
  how the owner set up their Host; `agentbox setup` leaves sshd and the disk alone (see [The
  Host](#the-host) below).
- How far the Orca ports (one per VM), the SSH ports (one per VM with SSH access) and the
  Control Room reach is the mode of the **Host setup** (`/etc/agentbox/host.json`, written only
  by `agentbox setup` on the Host, never by the Control Room). **Local-only**, the default: they
  listen on the loopback address only. **Network mode**: the Control Room listens on the bind
  address, the Orca and SSH ports on every address. Every port rule is in Agent Box's own
  nft table **`inet agentbox_ports`** (`/etc/agentbox/ports.nft`, loaded by
  `agentbox-ports.service`): traffic from the VM networks (`abox-*`) and the build network
  (`aboxbuild`) returns to `agentbox_vm` first, then loopback and established, related
  traffic are accepted, each recorded or still noted Network-mode Host setup accepts its own
  home network on its Control Room port, 6801–7054 and 2201–2454, and everything else on
  the covered ports is rejected, IPv6 explicitly. The covered ports also include 6768–6800
  and 16768, where the desktop Orca runtime listens. One accept rule per Host setup means a
  different home network never reaches another setup's Control Room port. The table is empty only while
  the recorded Host setup is Local-only and nothing is noted.
  A small **Adapter** tells the active Host firewall what these rules accept: the VM services
  on the VM bridges, in Network mode the home network on those ports, and the build network's
  DHCP, DNS and forwarding on its bridge. It carries no
  security rule of its own. For firewalld it writes the rich rules (accepts and rejects) of
  `agentbox/firewall.py` into the zone of the interface that holds the bind address, or the
  default zone when no zone names it; when firewalld is enabled but stopped it uses
  `firewall-offline-cmd`. For an active ufw it writes `allow` rules for the same sources and
  ports, and for the build network's bridge `aboxbuild` its DHCP and DNS openings and a `route
  allow` for its NAT egress; an inactive ufw gets none. With no Host firewall it calls nothing,
  and with one it cannot read it changes nothing and says so.
  The build network's openings are noted like the home network's and taken back when the
  network goes (`build_vm` off).
  `agentbox setup` notes a new Host setup, the Adapter openings it is about to add and those
  of a replaced Host setup that the new one does not need before it writes and loads the
  table and only then lets the Adapter open them. It writes and loads the table at the early
  Host-steps checkpoint too, so a later stop leaves the file for the next boot. It takes the
  old openings and Host setups back only once the Orca and SSH port sockets and the Control
  Room listen where the new Host setup says; a run that stops before keeps them until a run
  again gets there, and that run leaves exactly what the recorded Host setup needs, also when
  the stopped run had added those of a home network it never recorded. On a switch to
  Local-only the rules stay while a VM being deleted (`agentbox delete` stopped before its
  units went) may still listen on every address: `setup` stops and names the delete to finish.
  `regenerate` and `set-ssh` load the table on every run, also when its file is unchanged, and
  add the Adapter's SSH openings before any SSH socket moves to every address. A failed load
  stops setup, `regenerate` and `set-ssh` before any socket is written, rebound or enabled.
  The Orca and SSH socket units and the Control Room's unit require `agentbox-ports.service`,
  which is ordered before `sockets.target`. It has no `ExecStop`: a stop, an update or the
  package's removal leaves the table in the kernel until the Host restarts.
  `agentbox status` and the `services` event warn with `port_rules_not_loaded` when Network
  mode's table in the kernel differs from its file (not where `nft` cannot be asked), with
  `host_firewall_not_told` when an active Host firewall lacks an opening, and with
  `host_firewall_unknown` when the Adapter cannot read it.
- **SSH access** to a VM ([ADR 0020](docs/adr/0020-ssh-into-a-vm-through-its-own-host-port.md)) is
  off for a new VM and changed only by the owner, on the Host or in the Control Room: `agentbox
  set-ssh <vm> on|off` turns it on or
  off, `agentbox add-ssh-key <vm> [--name N] [FILE]` adds an SSH key (one line of a `.pub` file,
  from stdin without a file; its comment is its name unless `--name` gives one), `agentbox
  remove-ssh-key <vm> <fingerprint>` removes one by its SHA256 fingerprint, and `agentbox
  ssh <vm>` shows it: on or off, the SSH port, the fingerprint of the host key with a
  `known_hosts` line, the keys, and whether the VM has yet to take a change. Keys reach another
  VM only by an explicit copy ([ADR 0001](docs/adr/0001-vm-is-the-unit-of-separation.md)):
  `agentbox add-ssh-key <vm> --from <other>` (and `agentbox create <vm> --copy-ssh-keys-from
  <other>`) copies the other VM's keys once, and no link stays between the two. `agentbox
  add-ssh-key <vm> --mine` reads `~/.ssh/*.pub` of the user who ran `sudo` (else of the caller)
  in a child process with that user's rights, as `import` packs a folder, so root reads nothing
  for it that this user could not read; it shows the keys it found and adds them only after a
  confirmation at a terminal (`--yes` instead). `agentbox add-ssh-key <vm> FILE` reads FILE the
  same way, in a child process with the rights of the user who ran `sudo` (else of the caller), so
  a file only root can read is refused as unreadable; FILE and each file of `--mine` are opened
  without blocking and read only when they are regular files, so a FIFO is refused, not waited
  on. Each key of a copy or of `--mine` goes through
  the checks and limits of one key; a key refused or entered already is named and left out
  while the others go in, and every key added is its own `ssh.key-added` entry. While SSH access
  is on, the VM's SSH port, 2200 + its network number (2201–2454), listens where its Orca port
  does: on `127.0.0.1` in Local-only, on every address behind the rules of the home network in
  Network mode; each connection runs `wake` with the Actor `SSH (<address>)` and then forwards
  to port 22 of the VM, as the Orca port does, so `ssh -p 2201 agent@127.0.0.1` wakes a VM
  that is off. Turning SSH access off removes the port at once and keeps the keys. The Host
  checks every key before it stores it: Ed25519, ECDSA (P-256, P-384, P-521), their
  security-key forms (`sk-…`) or RSA of 3072 to 16384 bits; its base64 must decode to a key of
  the same type that OpenSSH takes (an ECDSA point on its curve, the numbers of an RSA key in
  their shortest form); no options before the key (`command=`, `from=`: only the VM would
  enforce them); at most 16 per VM, together within the 64 KiB the VM reads, and none twice,
  by the SHA256 fingerprint the Host computes itself. A change applies at once: a running VM
  takes it through a guest-agent wrapper, a paused VM when it resumes, a VM that is off at its
  next start ([VMs](#vms)). From a VM's next start after its domain got `on_reboot=destroy`, a
  reboot inside it leaves it off, so it boots with the current keys at its next start, never
  with those of its last start. Removing a key and turning SSH access off end every open SSH
  session of the VM: the Host cannot tell which session used which key, so every running
  connection unit of the SSH port stops, before any step that can fail (turning it off closes
  the port first). The same call again ends them also when the record no longer changes, as
  after a call that failed halfway: `set-ssh <vm> off` always, and `remove-ssh-key` of a key
  no longer in the record while the VM has a pending change, which it then hands over. Each
  change is recorded in Activity (`ssh.enabled`, `ssh.disabled`, `ssh.key-added` and
  `ssh.key-removed` with the key's fingerprint and name), each connection is not. The Control
  Room's SSH section on the VM page runs the same commands, also the copy from another VM
  (`--from`, and `--copy-ssh-keys-from` in its create dialog); it passes a key only as its text on
  stdin, and agentbox refuses a FILE, `--mine` and `--yes` from the Control Room before anything
  runs, so it reads no file on the Host for it, the Host user's `~/.ssh` included.
- **Names for SSH**: `agentbox ssh-config [<vm>...]` prints a `~/.ssh/config` block per VM with
  SSH access (of those named, else of all): `Host <vm>.agentbox`, `HostName` `127.0.0.1` in
  Local-only and the Pairing address in Network mode, `Port`, `User agent`, `HostKeyAlias
  <vm>.agentbox`, `ForwardAgent no`, `ForwardX11 no`, `StrictHostKeyChecking yes` and
  `UserKnownHostsFile ~/.ssh/known_hosts.agentbox`; with `--known-hosts` the `known_hosts`
  lines of their host keys instead, under the alias, which `agentbox ssh` shows as well.
  `known_hosts` names the alias, not the address and port, so switching the Host between
  Local-only and Network mode changes `HostName` only and needs no new `known_hosts` line.
  Agent Box never writes into a home: the owner redirects the output into files and includes
  the block. Root and the members of `libvirt` may run it, like `pair` and `sign-in-link`; it
  reads only what everyone may read, the records, the Host setup and the public halves of the
  host keys. The Control Room's connection help is its output for the VM (`--json`: the block,
  the `known_hosts` line and the command `ssh <vm>.agentbox`), not a second version of it.
- The Host applies security updates daily (dnf5-automatic, set up by the owner, not by Agent
  Box) and never reboots on its own.
  Agent Box itself is updated only by the owner, with `dnf upgrade` of a Release
  ([docs/releasing.md](docs/releasing.md)).
- Everything that changes VMs, the Allowlist or credentials goes through the `agentbox`
  CLI: a root-owned Python package using only the standard library
  ([ADR 0006](docs/adr/0006-agentbox-is-a-dependency-free-python-package.md)), started with
  `python3 -I`. It validates every argument itself; `logs`, `pair` and `sign-in-link` also run
  without root for members of the `libvirt` group. Every command has a `--json` form, and every
  command that changes something is recorded in **Activity** (see below).

### VMs
- One KVM VM per unit of separation ([ADR 0001](docs/adr/0001-vm-is-the-unit-of-separation.md),
  [ADR 0002](docs/adr/0002-vms-instead-of-containers.md)). Each has its own kernel, so a
  kernel exploit inside a VM does not reach the Host.
- Each VM is one record in the **VM registry** (`/etc/agentbox/vms/<name>.json`, root-owned);
  it holds, among others, the VM's memory limit, Data disk size, Container image cleanup
  (on or off, and its days), its own hold time ([Network](#network)), and its SSH access with its
  SSH keys.
  `agentbox regenerate` derives everything else from it: the libvirt network and the domain
  (through virt-install), the proxy, token-service and Orca-port units, the SSH port's units
  while the VM has SSH access, the nftables rules, the storage pool of the disks, the Data
  disk, the Claude-token placeholder, the file of its VM variables, the placeholder of its
  secrets file and the file of its SSH
  access (with the host key, made once while the VM has SSH access and has none). Running it again changes nothing; a changed definition applies at the
  VM's next start, and not while the VM is paused. A VM network whose resolver differs from
  the current definition is defined again and, when active, stopped and started, since
  libvirt's dnsmasq reads its options only when the network starts; a VM running on it has no network until its next
  Restart (libvirt does not reconnect a running VM to a restarted network), which
  `regenerate` says. It also opens the VMs' ports on their bridges in the Host firewall (as
  setup does, step 6) and loads the Own table on every run, adding the Adapter's SSH openings
  in Network mode ([Host access](#host-access)), before any unit is written and before any VM
  network comes up. It works with no Host firewall, an active ufw, or firewalld running or
  enabled but stopped. A socket whose unit text changed is restarted after systemd read it, so
  it listens on its new address (systemd keeps an active socket where it was); the proxy,
  which holds its listening socket, is stopped first and starts again with the next
  connection. Network numbers and names are fixed once a VM exists. A broken record
  stops `regenerate`; `status` and the daily Reset check carry on with the other VMs.
- `agentbox create` adds a record with the lowest free network number (Orca port 6800 + N),
  no Allowlist entries of its own (optionally a one-time copy of another VM's own entries,
  [ADR 0001](docs/adr/0001-vm-is-the-unit-of-separation.md)), no SSH access and no SSH keys
  (optionally a one-time copy of another VM's keys) and a System disk, then runs
  `regenerate`. It refuses names the CLI or the Control Room use themselves and anything an
  earlier VM of that name left behind (Data disk, Claude token, VM variables, secrets, SSH host key,
  SSH access, Observer, domain, network), so nothing carries over between VMs, except on a
  Host updated from a Release that kept the files QEMU reads for a VM's secrets and its Claude
  placeholder under `/etc`: there the files of that Release stay until the owner deletes them
  ([docs/releasing.md](docs/releasing.md)). The VM starts on its first `agentbox pair` or Orca
  connection.
- A VM has as many vCPUs as the Host has, but at most 24; more than the Host has would only
  slow it down.
- `agentbox set-memory` changes a VM's memory limit (1024 MiB up to the Host's memory, as
  in `create`): it writes the record and defines the domain again (the `regenerate` step for
  that VM), holding the registry lock, the record's lock and the VM's lifecycle lock, so no
  Pause comes between its check and the new definition (in that order, as `delete` does, the
  one order every command that changes a VM's record keeps: `agentbox/vm_change.py`; so
  while it waits for a Reset or Pause of the VM to finish, create, delete and `regenerate`
  wait as well). libvirt keeps a new definition of a
  running VM for its next start, so the VM keeps running with its memory until a Restart or
  Reset, or until a reboot inside it ends QEMU and leaves it off. Nothing is changed
  live: QEMU cannot raise a running VM's maximum (`virsh setmaxmem --live`), and lowering it
  with the balloon (`setmem --live`) would take memory away from working agents. A paused VM
  is refused, since its saved memory belongs to the old definition; started again, it can be
  changed. The command says which applies (next start or next Restart) and is recorded in
  Activity like every change.
- **VM variables** ([ADR 0016](docs/adr/0016-vm-variables-are-checked-on-the-host-and-passed-as-an-fw-cfg-file.md))
  are environment variables of one VM (`"env"` in its record), for what a
  project needs in the VM and that is not secret (a `DATABASE_URL`, a tool's mode): `agentbox
  env`, `set-env <vm> NAME=VALUE... [--replace]`, `unset-env`, and a table on the VM's page
  in the Control Room. They reach `orca serve`, the agents and terminals it starts (all
  inherit its environment) and login shells. A change applies at the VM's next start, so a
  running or paused VM keeps the variables it started with until a Restart or Reset, or a
  running one until a reboot inside it switches it off. The command holds the
  registry lock, the record's lock and the VM's lifecycle lock, as `set-memory` does (in the
  order of `agentbox/vm_change.py`), checks
  everything first and changes nothing on any error; it saves the record, then writes the
  file the VM reads at boot, then defines the VM again when its definition changed (a run
  that dies in between is finished by `regenerate`). That is the case for a domain defined
  before VM variables, which lacks the file's fw_cfg entry: an upgrade runs no `regenerate`,
  so `set-env` and `unset-env` define it, and a failed definition keeps the variables saved
  and says `agentbox regenerate` finishes it (`env_not_applied`). A paused VM is not refused;
  if its definition changed, it is defined again only once it no longer has a Pause (by
  `regenerate`, like every changed definition), and the command says so. At most
  64 variables (together with the secrets), names `^[A-Za-z_][A-Za-z0-9_]*$` up to 64
  characters, values up to 4 KiB of UTF-8 without control characters other than tab (so no NUL and no line break). VM
  variables never switch a Safeguard off: the Host refuses every name a Safeguard or Agent
  Box itself reads (see Images and Builds).
  A record keeps a variable whose name a later release refuses, so the record stays valid (a
  broken one would stop `regenerate` and `create` for every VM), but the VM never gets it: the
  file the VM reads leaves it out, `agentbox env` and `describe` mark it as not passed on, and
  `set-env` still refuses the name, while `unset-env` removes it.
  In Activity, a list of VM variables too long for an entry says how many it leaves out, and
  the description names the variables before it shows any value.
  `systemctl set-environment` is not used, so services started apart from `orca serve` (the
  user manager `user@1000`, rootless Podman) do not see them; containers never inherit them
  anyway.
- **VM secrets** are values of one VM that a project needs and that are credentials (an API key
  for a staging service, a registry token, a database password): the VM gets them like VM
  variables, the Host never shows or logs them. `agentbox set-secret <vm> NAME` reads the value
  from stdin, typed without echo on a terminal (`--no-prompt` for the Control Room), never from
  an argument, so it stays out of shell history and `ps`; `unset-secret <vm> NAME` removes one.
  They take the locks, the name rules and the limits of VM variables, apply at the next start
  like them, and the 64 names count VM variables and secrets together; no name is both, so
  `set-env` refuses a secret's name (`env_name_is_secret`) and `set-secret` a VM variable's
  (`secret_name_is_env`). The record holds only their names (`"secrets"`); the values are only
  in `/var/lib/agentbox/vm-secrets/<vm>.secrets` (see Credentials).
  A value is never shown or logged on the Host: `describe`, `agentbox env` and the Control Room
  name the secrets only, the Control Room can set, replace or remove one but never read it,
  Activity entries carry the name only, and no message repeats a value.
  Setting a value always counts as a change, so no answer tells whether it was the one stored.
  A secret that is added goes into the file before its name goes into the record, and one that
  is removed leaves the record first, so a run that dies in between leaves at most a value no
  name points to, which the next `regenerate` takes out of the file. `regenerate` creates the
  file as `none` when it is missing, like the Claude token's file, and never writes a
  value from the record, which has none. A secret whose name a later release refuses stays in
  the record, as such a VM variable does, but the file the VM reads loses its value.
- `agentbox delete` needs the name typed again (`--confirm`). It moves the record into a
  marker under `/var/lib/agentbox/pending`, so nothing wakes or regenerates the VM, then
  stops the VM and removes its domain (with any Pause), network, units, Claude token, VM
  variables, secrets, SSH host key, Observer directory and its own Allowlist entries; its SSH keys go
  with its record, also when its Data disk is archived, except on a Host updated from a Release
  that kept the files QEMU reads for a VM's secrets and its Claude placeholder under `/etc`:
  there the files of that Release stay until the owner deletes them
  ([docs/releasing.md](docs/releasing.md)). The System disk is deleted, the Data disk archived
  under `/var/lib/agentbox/archive` unless deleting it is asked for. The VM's nftables rule
  stays until its network is gone; running `delete` again finishes an interrupted run.
  Create, delete and `regenerate` hold one lock, so two creates never get the same network.
- Each VM uses one **Image** (see Images and Builds below): the **Base image**, a Fedora
  bootc image built from `vm/Containerfile` with agents, Orca, Node, Bun, uv, Rust, Podman
  with Docker Compose, Playwright with Chromium and Firefox and every **Safeguard**, or an
  Image built on it.
- sshd runs only in a VM with SSH access and at least one SSH key. fedora-bootc enables
  `sshd.service` with OpenSSH's password login on; the Base image disables it, keeps it off at first boot (`10-agentbox.preset`) and fixes its
  configuration (`/etc/ssh/sshd_config.d/10-agentbox.conf`): SSH only by key and only as
  `agent`, a Safeguard (see Images and Builds). It masks Fedora's `sshd@.service`, whose command
  line adds keys from `~/.ssh`, and systemd's `systemd-ssh-generator`, which would offer it on a
  local socket. It masks `sshd-keygen@.service` as well, so no host key is made in the VM: the
  host key comes from the Host. At every boot, last, once the home is set up, `guest-setup` runs
  `/usr/lib/agentbox/fwcfg-ssh`, which writes the host key (mode 0600) and the SSH keys
  (`authorized_keys`, 0644) into the root-owned `/run/agentbox/ssh`, both whole, and starts sshd
  only when the entry carries SSH access and at least one key. It checks the form of each key
  again and leaves out a line that is none (ADR 0019); a failure leaves the VM without SSH, not
  without Orca.
- **System disk** is a copy-on-write layer over a **Build** of the VM's Image and is replaced
  on every **Reset**; its virtual size is that Build's disk, the root filesystem of the Setting
  `system_disk_gib` it was made with and /boot, so a VM's System disk changes size only with a
  Reset onto a Build made with another value.
  **Data disk** keeps repositories, Orca's identity and pairings, agent transcripts (Claude
  Code's `~/.claude/projects`, codex's `~/.codex/sessions`, opencode's sessions and chosen
  model in `~/.local/share/opencode` and `~/.local/state/opencode`), build
  caches and the agent's Podman storage ([ADR 0017](docs/adr/0017-containers-live-on-the-data-disk.md)):
  the VM's containers with their Container images and volumes survive a Reset and come back
  stopped, and nothing else of Podman's user configuration is kept. Agent settings and hooks
  are not kept, so nothing planted there survives a Reset. The agent's home is on the System
  disk and lasts until the next Reset; at every start `guest-setup`, as root, binds the lasting
  parts from the Data disk into it, and before it touches a path there it removes any link the
  agent left on that path (`/usr/lib/agentbox/home-paths`), so root follows none of them, and
  whatever stands where a directory or file of its own belongs. Nothing of the agent's runs
  meanwhile: `guest-setup` starts before the agent's user manager (and cron and at, should an
  Image have them), and the guest-agent wrappers that run as the agent run only once it has
  finished (`agentbox-inbox` waits up to 60 s, the Container image cleanup skips the VM for
  that hour). Logins made in the VM land next to opencode's sessions on the Data disk
  (`auth.json` from `opencode auth login`, `mcp-auth.json` with MCP servers' OAuth tokens,
  the login tables of `opencode.db`); `guest-setup` deletes them at every start, keeping the
  sessions, so none outlives the next one, like a Codex login, which stays on the System
  disk. So do approvals saved as "always" (`opencode.db`'s `permission` table and each
  session's own rules) and the commands opencode runs when it creates a worktree
  (`project.commands`, `workspace.extra`), like agent settings; triggers and views, which
  opencode never makes, are dropped first, so none can put the rows back. Each step stands
  alone, and the database is checked afterwards: when any of it is still there (a planted
  constraint made a step fail, the file is no database or no regular file), `opencode.db` is set
  aside as `opencode.db.unclean`, replacing whatever stands there, or removed when it cannot be
  moved, and opencode starts with a new one, without the sessions. Table and column names count
  in any case, generated columns included. Before the deletes it turns `secure_delete` on and
  after them checkpoints and truncates the WAL, so freed pages and old WAL frames do not keep
  the removed rows; a WAL that cannot be fully checkpointed, or an SQLite that does not switch
  `secure_delete` on, sets the database aside the same way. Whatever fails is reported, and a run past 60 seconds is
  ended: neither stops the start. When a login file or the database could be neither removed nor
  set aside, so that a login may remain, it exits 1 and `guest-setup` says so as well. This covers
  `opencode.db` only, not a database opencode is pointed at otherwise (`OPENCODE_DB`, another
  release channel).
- A VM learns its name, Orca port, Pairing address, Claude placeholder, VM variables, secrets and
  SSH access from the Host at boot (QEMU fw_cfg); its Claude token never enters it (see
  Credentials). The placeholder (`/var/lib/agentbox/vm-claude/<vm>.placeholder`, entry
  `opt/agentbox/claude_placeholder`), the VM variables and the secrets are files QEMU reads (`root`, the group
  that reads QEMU's files: `qemu` on Fedora, `agentbox-qemu` on Ubuntu; mode 0640, in directories of that group
  with mode 0750), never values in virt-install's `--sysinfo`, which it splits at commas. They lie under
  `/var/lib/agentbox`, like the file of the VM's SSH access, in one place on every Host: libvirt's AppArmor
  confinement of a VM's QEMU on Ubuntu lets it read no file under `/etc`
  ([ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)). The VM variables
  are `/var/lib/agentbox/vm-env/<vm>.env`, entry `opt/agentbox/env`, one line
  `NAME=<base64 of the value>` per variable, or `none` without any (QEMU refuses empty
  fw_cfg files). `guest-setup` hands them on with `/usr/lib/agentbox/fwcfg-env` at every
  boot, before `orca serve` starts: it checks the form of each name again (the Host already
  left out every refused name), decodes the value with
  `base64 -d`, evaluates nothing, leaves a bad line out with a message in the journal, and
  writes the variables quoted into `/run/agentbox/env` (the unit's `EnvironmentFile`) and
  `/run/agentbox/agent-env` (sourced by `/etc/profile.d/agentbox.sh` for shells), before
  the fixed values of Agent Box, which so win. A domain defined before the entry existed has
  none, which counts as no variables.
  The secrets are `/var/lib/agentbox/vm-secrets/<vm>.secrets`, entry `opt/agentbox/secrets`, in
  the same format, and `guest-setup` hands them on the same way right after the VM variables, into the
  same two files only: `/run/agentbox/env` (mode 0600) and `/run/agentbox/agent-env` (0640,
  group `agent`), never into a file anyone else may read or into the Image.
  SSH access is `/var/lib/agentbox/vm-ssh/<vm>.ssh` (also that group, 0640), entry
  `opt/agentbox/ssh`: `none` without SSH access, else a line `host_key <base64 of the host
  key>` and a line `key <type> <base64>` per SSH key. The host key is an Ed25519 key the Host
  makes once, when SSH access is first turned on or a first key is added (its secret from
  `openssl`, written in OpenSSH's own format), and keeps in
  `/etc/agentbox/secrets/ssh-host-key-<vm>` (`root`, the group that reads QEMU's files, 0640), the one
  file QEMU reads for a VM under `/etc`, with its public half in
  `/etc/agentbox/ssh-host-keys/<vm>.pub` (0644, for `ssh-config`), which `regenerate` writes
  again when it is missing; a Reset leaves both, so `ssh` sees the same host key after every
  Reset. `set-ssh`, `add-ssh-key` and `remove-ssh-key` define a domain from
  before the entry again, as `set-env` does; without the entry a VM has no SSH access, and so
  does a VM whose Build has no `fwcfg-ssh` until a Reset onto a newer Build.
- QEMU reads the fw_cfg files only when its process starts, so a reboot inside the VM ends
  that process (`on_reboot=destroy`, as `on_poweroff` and `on_crash`): a reboot that kept it
  would boot with the files of the VM's last start, so an SSH key removed while it ran could
  log in again, and old VM variables, secrets and placeholder came back. Such a VM is off,
  as after a shutdown from inside, and Agent Box does not start it again by itself: the next
  connection to its Orca or SSH port, `agentbox start` or `pair` starts it anew, and it reads
  the current files. `status` says shut off, the Control Room stopped. Activity has no
  entry for the reboot itself (the Host does not watch the guest's own shutdowns), only the
  `wake` or `start` that starts it again. Like every changed definition, `on_reboot=destroy`
  applies from the VM's next start: a VM that was running when `regenerate` defined its
  domain again still boots again at a reboot inside it until it has been started anew.
  Nothing of Agent Box reboots a VM from inside: the Base image masks bootc's
  `bootc-fetch-apply-updates.timer`, which would pull another image and reboot into it (an
  Update is a Reset onto a new Build); a default of the Base image, not a Safeguard.
- The Host never mounts a VM's disks. It reads a VM's journal (`agentbox logs`, and the
  Pairing code for `agentbox pair`) by having the VM's guest agent run `journalctl` inside
  the VM, without a shell and under a time limit, through a wrapper in the Image that starts
  nothing else. The Host's limit covers the whole run, starting the wrapper and every question
  whether it has ended, so a guest agent that answers slowly cannot make it longer. SELinux
  lets the guest agent run it only from its unconfined-hook directory
  with `virt_qemu_ga_run_unconfined` on, which `guest-setup` sets at boot; this widens
  nothing beyond the VM. Only fixed, validated filters reach the
  VM; everything that comes back is treated as untrusted: control characters are removed
  and Pairing codes hidden. The Host puts the records in order itself (journald's sequence
  number, else time since boot, else wall-clock time, else as written): with a search,
  `journalctl` in the VM writes the newest first. A compromised VM can forge its own logs
  and their order, so evidence of what a VM did on the network comes from the Host's proxy
  and token-service logs.
- Paired devices (`agentbox pairings`, `revoke-pairings`) are read and revoked the same way,
  through a second fixed wrapper in the Image (`agentbox-devices`: `list` and `revoke-all`
  only). Orca offers no CLI/RPC for devices (only its desktop GUI): they live in
  `orca-devices.json` in its data directory, its identity in `orca-e2ee-keypair.json`. `list`
  prints id, name, scope and times, never tokens; the Observer is the device the Host's own
  Orca data directory names as its paired device. Removing a single device would mean editing
  the registry under a running Orca (which overwrites it), so it is not offered. `revoke-all`
  stops Orca, deletes both files and starts it: a new identity, every device must pair again;
  the Host then re-pairs as Observer with the new Pairing code, which it never prints or logs.
  Revoking needs `--confirm <vm>`; the Control Room's pair action needs `confirm: true`.
  A device pairs inside Orca, so the Host learns of it from `agentbox watch`: every 15 s, with the
  agents, it reads the list of each running VM whose Orca answers and compares it with the one it
  saw last (`/var/lib/agentbox/paired-devices-<vm>.json`, kept across restarts of `watch` and
  starts of the VM). A device that paired or is gone is recorded in Activity (see
  [Activity](#activity)), also one that paired or went while the VM was stopped or before the
  first look in its start: a connection to Orca wakes the VM, so whoever has a Pairing code can
  start it and pair at once, and Orca keeps its devices across starts. Only the first look at a
  VM with no list seen yet (a new VM, or one `watch` has never looked at) keeps what it sees and
  records nothing. A look that fails records nothing and keeps what was seen. A look waits at
  most 30 s for the guest agent (the wrapper's 20 s and 10 s more), however slowly it answers.
- `agentbox import <vm> <folder> [<target>]` copies a folder of the Host into a VM, unpacked
  under `~/code` on its Data disk ([ADR
  0015](docs/adr/0015-folders-go-into-a-vm-as-a-read-only-tar-disk.md)). The Host packs it
  with `tarfile` into `/var/lib/agentbox/transfers/<vm>-<id>.tar`, with the rights of the user
  who ran `sudo` (in a root shell: of the folder's owner), so a user can send only what they
  could read themselves: of a Git repository the whole `.git` and every file `git ls-files
  --cached --others --exclude-standard` lists, so ignored files stay out; of a folder without
  Git everything; a linked worktree is refused. Symbolic links stay links, links leading out
  of the folder and special files are skipped and named, and the archive carries no owner and
  no setuid bits. The tar file is attached to the running VM as a raw read-only disk with the
  serial `agentbox-inbox`, without a filesystem, and the guest agent runs a third fixed
  wrapper in the Image (`agentbox-inbox receive <device> <target>`). It opens the disk as
  root, drops to the user `agent` before it reads it and unpacks with `tarfile`'s `data`
  filter, so nothing lands outside the target and no device file or setuid bit arrives; the
  target must be a new directory under `~/code` (missing parents are created and removed again
  after a failure, an existing one is refused, nothing is overwritten), and hooks in
  `.git/hooks` (also of nested repositories and submodules) other than the samples are
  removed. Only a JSON result with two whole numbers (files, bytes) comes back and is checked
  as untrusted. The disk is detached and the tar file deleted after success and after every
  failure; a disk an interrupted import left behind is detached before the next one attaches,
  and each import holds a lock on its tar file, so the next one deletes the files of imports
  that were killed hard. A VM that is off is started as `pair` starts it, a paused one is
  refused, and a VM whose Build lacks the wrapper fails with `inbox_missing`. Every import is
  recorded in Activity with folder, target, files and bytes.
- The **Container image cleanup** keeps a VM's Data disk from filling up with Container images
  nobody uses any more ([ADR 0017](docs/adr/0017-containers-live-on-the-data-disk.md)). Each
  record says whether it is on (`container_image_cleanup`) and after how many days
  (`container_image_cleanup_days`, 1 to 365); a record without them means on and 7 days.
  Inside the VM a user service of the agent (`agentbox-container-image-usage.service`, running
  whether the cleanup is on or off) follows `podman events` and keeps, per Container image, the
  time it was last used: pulled, built, or a container created or started from it. It keeps
  them in a file in the agent's Podman storage, so they survive a Reset with the Container
  images. Every hour `agentbox-container-image-cleanup.timer` (shipped in the RPM, `Persistent`,
  so a Host that slept or was off catches up) runs `agentbox cleanup-container-images`, which
  goes through the VM registry. The cleanup runs only in running VMs: it skips VMs whose
  cleanup is off and VMs that are off, paused or missing in libvirt, and never starts or wakes
  one. For each other VM it takes the VM's lifecycle lock without waiting (a VM whose lock is
  held is skipped for this hour) and holds it while the guest agent runs a fourth fixed wrapper
  in the Image (`agentbox-container-images prune <days>`), with a limit of 5 minutes. The
  wrapper drops to the user `agent` before it does anything and removes, through the agent's
  rootless Podman, only Container images that no container uses, running or stopped, and whose
  last use is more than that many calendar days ago; a Container image without a recorded use
  counts as used when the wrapper first sees it. Every run also sets the last use of each
  Container image a container uses, running or stopped, to the time of the run, in the same
  file the usage recorder writes, so a Container image stays for that many days after the last
  run that saw its last container. It never removes a container or a volume, and
  removes only with `podman rmi`, never by force, so Podman itself refuses a Container image a
  container took meanwhile. Only a JSON result with two whole numbers (Container images
  removed, bytes freed) comes back; anything else from the VM, its error output included, is
  `container_image_cleanup_failed` and reaches neither the output nor Activity. A VM whose
  Build lacks the wrapper fails with `container_image_cleanup_missing`, a run past its limit
  with `vm_query_timeout`, and one VM failing never stops the others. A run that removed
  something is recorded in Activity (`container-image-cleanup.removed`, with the number, the
  bytes and the days), a failed one with its error code (`container-image-cleanup.failed`), a
  run that removed nothing or a VM that was skipped not at all. A failure is recorded only when
  it differs from the VM's previous run: the first one, one with another error code than the
  last, or one after a run that succeeded (removed something or nothing); the same failure in
  consecutive runs is recorded once, and a VM skipped in between does not end the series. The
  `--json` output still reports every run. While a VM's runs fail, the Host keeps the last
  error code in `/var/lib/agentbox/container-image-cleanup-<vm>.json`; a run that succeeds
  removes it, and so does deleting the VM.
- A change of SSH access reaches a running VM through a fifth fixed wrapper in the Image
  (`agentbox-ssh apply`), which `set-ssh`, `add-ssh-key` and `remove-ssh-key` run through the
  guest agent while they hold the VM's lifecycle lock, whenever what the VM holds changes. It
  takes the same content as the fw_cfg entry on stdin, never in an argument, checks it again
  with the checks of `fwcfg-ssh` (it loads that file, so both check alike, ADR 0019), replaces
  the host key and `authorized_keys` in `/run/agentbox/ssh` whole (or removes both without SSH
  access) and starts sshd (SSH access on and at least one key) or stops it. sshd reads the key
  file at every login, so a removed key logs in no more. It waits up to 30 s for `guest-setup`,
  which writes the same files at a start from what QEMU read then. Only `{"keys": N, "sshd":
  true|false}` comes back, and it must be exactly what the Host sent; anything else, a failure
  or a VM that does not answer fails the command with the change saved. Such a change, and one
  whose step on the Host failed, is recorded in Activity as the change made, with the key,
  failed with `ssh_pending` (the VM has not taken it yet) or `ssh_not_applied` (with the
  command that finishes it), as `set-env` records `env_not_applied`. Every such change,
  whatever the VM's state, first writes a pending marker (`/var/lib/agentbox/pending/ssh-<vm>`),
  before the change is saved (when it cannot be written, nothing changes); it goes once the
  fw_cfg file is written and a VM that is not off has taken the change. A paused VM, and a
  running VM that did not take the change, keep it: `start` (resuming a Pause) and the `wake`
  of a connection to the SSH port (once Orca answers, before the connection is forwarded) hand
  the change over under the lifecycle lock, and while that fails a connection to the SSH port
  is refused. A connection to the Orca port leaves the change alone and goes on, without
  waiting for the guest agent. While the marker is there, every start of the VM (`start`,
  `wake` for any connection, a Restart, a Reset, `import` and `pair`) and every handover first
  write the fw_cfg file from the record, under the lifecycle lock, and while that fails the VM
  does not start and the change is not handed over: no VM boots with a removed key that a
  failed write left in the file. A VM that starts anew reads the fw_cfg file, so `start`,
  `wake`, a Restart, a Reset, `import` and `pair` drop the marker once they started it anew (also one
  shut down or rebooted from inside or forced off without `stop`). A VM whose Build lacks the wrapper
  keeps the saved change for its next start and the command fails with `ssh_missing`: until a
  Reset onto a newer Build that VM keeps the keys it started with.
- VMs are reset automatically once their System disk is seven days old, and with automatic
  updates (`auto_update`) once their Image has a newer current Build than the one their
  System disk came from (not when pinned to a Build), but only when no Orca client is
  connected, no SSH session is open and no agent is working (read from Orca as the Observer).
  An established connection from the Host to port 22 of the VM counts as an open SSH session,
  as one to its Orca port counts as a connected Orca client, and the Reset is postponed with
  its own reason, `ssh-connected`; when `ss` cannot tell, it is postponed as for unknown
  devices (`gui-unknown`).
  They are paused automatically only by an Alert with a strong Signal ([Detection](#detection));
  when the Host sleeps, the VMs sleep with it.
- What libvirt and systemd say about the state of a VM, its network and a unit is read in one
  module, [agentbox/states.py](agentbox/states.py), which names it in these terms: libvirt's
  `idle` and `blocked` count as running and `status` calls both running, as the Control Room
  does; a VM with a Pause (a managed save) is paused; the Control Room shows a domain libvirt
  reports as paused (suspended in memory, which Agent Box never does) as suspended, while
  `status` keeps libvirt's other words; a Build's unit counts as running while it is still
  stopping, a connection to a VM's Orca port no longer counts once it is closing.
- Each VM has a lifecycle lock (`/var/lib/agentbox/locks/lifecycle-<vm>.lock`). What
  stops a VM and needs it to stay off holds it for its whole length: Reset (also the
  automatic one, which holds it from its checks on, and the one in `create`), Restart,
  Pause (also one by an Alert, see [Detection](#detection)) and the stop and undefine of `delete`. `agentbox import` holds it from the attach of
  its disk to the deletion of its tar file, so no Reset or Pause comes in between; the
  Container image cleanup holds it while its wrapper runs in the VM, and so do the SSH commands while
  they change the VM's SSH access. What starts a VM (`start`, `wake` from a
  connection to its Orca or SSH port, `pair`) holds it only around "check the state, start"
  and around handing over a pending change of SSH access; `wake`
  does not hold it while it waits for Orca. So a connection during a Reset waits and then
  finds the VM running on its new System disk (or off after `--no-start`, and starts it).
  Without it, a wake on 2026-11-04 started `priv` on its old System disk while the Reset
  wrote the new one: libvirt fixes a disk's backing chain when it starts the VM, so QEMU
  kept the old Build under a disk whose header named the new one, and after the next cold
  start the VM no longer booted (#52). Reset therefore also checks, right before
  `qemu-img create`, that the domain is shut off (or not defined yet), else it stops and
  leaves the disk alone; it fails when the start afterwards fails (also "already active");
  and after the start it compares the backing file of the running System disk (`virsh
  dumpxml`) with the Build it just used, and forces the VM off and fails when they differ.
- When the Host shuts down or reboots, the VMs are shut down, not killed. `agentbox setup`
  enables libvirt's own `libvirt-guests.service` (settings: on Fedora `/etc/sysconfig/libvirt-guests`,
  which setup writes; on Ubuntu `/etc/default/libvirt-guests`, the libvirt package's, which Agent Box
  does not edit, so the service keeps its defaults there).
  It shuts all running VMs down at once with the same `virsh shutdown` a Reset uses and
  waits up to 60 seconds; systemd then forces off any VM still running. libvirt orders
  every VM's `machine-qemu-*.scope` before `virt-guest-shutdown.target`, which
  libvirt-guests requires, so systemd ends no VM before libvirt-guests is done. Without
  it, systemd killed QEMU right at the start of the shutdown. Paused VMs are not running,
  so they keep their Pause. Nothing starts at boot (`ON_BOOT=ignore`); a VM starts on its
  first Orca connection or `agentbox pair`, as before. Once the shutdown is queued,
  systemd starts no Orca connection unit (they conflict with `shutdown.target`), so no
  `wake` brings a VM back. Stopping or restarting `libvirt-guests.service` by hand shuts
  all running VMs down.
- A VM that libvirt reports as running is not necessarily usable: after the Host's reboot
  on 2026-11-04 `priv` hung in the dracut emergency shell, every connection to its Orca port
  waited 120 s in `wake` and failed (about 1,870 times overnight), and the Control Room
  showed it as running (#54). Such a VM is now **Starting** while its QEMU process started
  less than the wake time limit ago and its Orca has not answered (accepted a connection on
  its port) since, and **Not responding** once Orca has not answered for that long (a look
  after the limit failed too; `watch` looks again when a start's limit runs out); a
  `guest-ping` tells whether the system did not boot or runs without Orca. The QEMU process
  is the one in libvirt's pid file (`/run/libvirt/qemu/agentbox-<vm>.pid`), not any process
  that names itself so; its start is read from `/proc` and identified by the boot id and
  its start in clock ticks. Times are compared on that clock (since the Host's boot), so
  setting the wall clock changes neither the start nor a state; it includes the time the
  Host slept, so a VM that was booting when the Host went to sleep can be **Not
  responding** after it wakes until Orca answers. What is known about the VM's current start
  is kept in `/var/lib/agentbox/wakes-<vm>.json`, which `wake` and `watch` write under its
  lock: the last time Orca answered (a wake reached it, or `watch` saw it; written when it
  is news, and at most every half time limit while Orca keeps answering), the first failure
  after that (`watch`'s first failed look, or when a `wake` that gave up began to wait),
  whether that incident has its Activity entry, and the wakes that gave up. `describe` asks
  once and `watch` every 15 s with the agents; both judge from their own last look and that
  file, so they agree but for how fresh their look is, and a `watch` started later knows
  what the one before found. Once Orca answered, one failed look does not switch a VM: the
  time limit must have passed from the first failure after the answer to a later failed
  look. A VM whose Orca has not answered since its start counts from its start when it was
  found silent within the time limit after it (`watch` looks at a VM as it starts, a `wake`
  that started it waits from then); one failed look at a VM nobody watched start (it ran
  before an update, or its wakes file is gone) is not enough. A `wake` that gives up waited
  the whole time limit in vain, so it counts as Orca not answering for that long. Each such wake (also the
  one in `agentbox observe`) is counted (time and remote address of the last) for the VM's
  current start, unless the VM stopped or started again, or Orca answered another wake or
  `watch`, while it waited; a wake that reaches Orca, a start, and Restart, Reset, Pause and
  delete once the VM is off clear the count. A VM that stops on its own keeps the count of
  its last start until it starts again.

### Network
- A VM's network reaches only the Host's resolver, proxy and token service on that network
  ([ADR 0014](docs/adr/0014-the-proxy-is-transparent.md)): ports 53, 443, 9100 (GitHub tokens)
  and 9101 (the Anthropic route) of the Host's address on it. It has no route to the internet,
  no IPv6, and cannot reach the home network or other VMs (nftables on the Host). The
  resolver is libvirt's dnsmasq on that network: it answers every name with the Host's
  address on it and forwards nothing (the dnsmasq options `address=/#/<host>`, `local=/#/`,
  `no-hosts` and `no-resolv` in the network's definition); any other record type (AAAA,
  HTTPS) gets an empty answer. So whatever a VM connects to, it connects to the Host, and
  the proxy there takes the real destination from the TLS handshake.
  A connection to any other port of the Host's address is refused at once (a TCP reset, ICMP
  port unreachable for UDP), so a program fails without waiting for a timeout; packets to
  other addresses and IPv6 are dropped. Nothing is forwarded from or to a VM network: Agent
  Box's chain `vm_forward` drops it before libvirt's own rules and any Host firewall's see it.
- The build VMs' network `agentbox-build` (bridge `aboxbuild`, `10.77.0.0/24`, NAT, IPv4 only)
  gives a build VM open egress, without the proxy or an Allowlist
  ([ADR 0025](docs/adr/0025-builds-run-in-a-throwaway-build-vm.md)): the VM network rules let it
  reach the Host only for DHCP (to `10.77.0.1` or broadcast) and DNS on `10.77.0.1`, drop what it sends over IPv6, to
  the Host setup's home network, whatever network that is, or to multicast and every range
  IANA's special-purpose registry marks not globally reachable (private, shared, link-local,
  loopback, documentation, benchmarking and reserved addresses: the VMs, every address of the
  Host), and forward nothing to a build VM that it did not ask for. Its bridge is outside the `abox-*` names of the VM networks' rules. With an active ufw
  the Adapter lets the bridge's DHCP and DNS reach the Host and lets ufw forward from it
  (`route allow`); what a build VM reaches is still the build network's chains' to decide,
  since their drop comes first. While those chains are not loaded (`agentbox-vmnet.service`
  stopped, or the moment of its restart, or of a flush by `nftables.service` before the
  drop-in loads them again), libvirt's rules, and ufw's route rule where ufw is active, forward
  whatever a build VM sends, new connections included: a build VM's start checks the chains in
  the kernel, but a running Build is not checked again. A build VM's start
  defines and starts the network when it is not there and refuses one of that name that is not
  it (another bridge, more than its one IPv4 address `10.77.0.1/24`, no NAT); no VM can be named
  `build`. It exists only while the Setting `build_vm` is on: `regenerate` (also after
  `set-settings`) removes it while it is off, once no Build or count holds the run lock, and
  takes the ufw openings back with it.
- Containers in a VM are behind the same limits. They run on rootless Podman: `docker` is
  Podman under that name, and `podman compose` and `docker compose` run Docker Compose, which
  builds and starts containers through the agent's Podman socket. `guest-setup` writes the
  Host's address on the VM's network into `/etc/resolv.conf` as the VM's only nameserver
  (NetworkManager keeps out of it, `dns=none`). Containers resolve through it too: pasta
  forwards their queries to it, and aardvark, the resolver of compose networks, forwards to it
  the names it does not know. So containers and builds reach the outside through the proxy
  like the rest of the VM, and need no settings: no service, shell, container or build in the
  VM carries a proxy variable.
- From the home network a VM is reachable only through its Orca port and, while it has SSH
  access, its SSH port ([Host access](#host-access)); no other port of a VM is forwarded. Dev servers inside a VM are viewed in Orca's built-in browser: the page is
  shown on the laptop, but Orca carries its connections through the pairing connection
  (`network.browserTunnel`) and `orca serve` makes them inside the VM. `localhost` is the VM,
  and whatever the page loads from the internet goes through the proxy and the Allowlist
  like any other traffic of the VM. This needs Orca 1.4.232 or later on the laptop (checked
  in Orca's code): older clients route a tab through the VM only when the VM's Orca offers
  browser streaming, which a headless `orca serve` never does, so they show it as a page of
  the laptop.
- The proxy listens on port 443 of the Host's address in the VM's network, where the
  resolver sends every connection. It reads the TLS ClientHello a connection starts with
  and takes the destination from its server name (SNI; a ClientHello may span several
  records and TCP segments, in at most 16,389 bytes, one record of the longest length
  TLS allows), checks it against the **Allowlist**, resolves
  the name itself, refuses destinations that resolve to non-public addresses, and connects
  to port 443 there, passing the ClientHello on first; the client's own destination is
  always the Host and is ignored. What is no TLS handshake, or a ClientHello without a
  server name, is refused and logged with the client's address (`BLOCKED <address> (not a
  TLS handshake)`, `(no server name)`). A ClientHello with an Encrypted Client Hello
  extension is decided by its outer server name like any other: browsers send that
  extension in every handshake (GREASE) with the real destination outside it. A refused connection gets a fatal TLS alert
  (`access_denied` for a blocked destination, `unrecognized_name` without a server name,
  `internal_error` when the destination cannot be reached), so the client reports why;
  bytes that are no TLS get nothing. The proxy speaks no TLS itself: of a connection it
  sees the server name and nothing else.
- The Allowlist is one root-owned file, `/etc/agentbox/allowlist.json`, that the proxy reads
  directly and re-reads when it changes. Each **Allowlist entry** has a domain (covering its
  subdomains) or a pattern (a **Regex entry**, below), a scope (`all` or one VM), an optional
  expiry (15 minutes, 1 hour, 8 hours or 7 days; a **Temporary allowlist entry**), a note, and
  who added it when. Only the
  `agentbox` CLI writes it (`allow`, `disallow`, `extend`, `make-permanent`, `set-note`);
  a broken file, also one with a single broken or second entry (the proxy checks the
  entries as the CLI does, `agentbox/list_records.py`), leaves the proxy with the entries it
  read before, and a proxy that starts with one allows nothing until it is fixed. A missing
  file allows nothing; a new Host starts with the Release's (below).
- **Strong Signals always block**
  ([ADR 0021](docs/adr/0021-strong-signals-always-block.md)): the proxy classifies every
  destination on every connection and blocks one with a strong **Signal** whatever would allow
  it, a domain entry, a Regex entry or Open web (`BLOCKED <host> (suspicious: <signals>)`);
  weak Signals only raise Alerts. While the hand-maintained Watchlist cannot be read, nothing
  passes, Allowlist entries included: which Signals are strong is unknown then (`BLOCKED <host>
  (Watchlist unreadable)`), and once it is fixed, entries work again without a restart. A
  proxy without the classifier lets nothing through either.
- `allow`, `extend` and `make-permanent` refuse a destination with strong Signals, also with
  `--force` (`domain_suspicious`), and say how to lift the Signal instead: remove or lower its
  Watchlist entry, or add a Legitimate domain, each with `--force` on the CLI
  ([Detection](#detection)); the Control Room refuses them with the same reason. So the
  Allowlist holds no entry that cannot work when it is made. While which Signals are strong
  cannot be told (the Watchlist cannot be read, or the classifier does not answer), they refuse
  every destination without `--force`; with it they store the entry unchecked, which the proxy
  checks once it can. The Control Room never passes `--force`.
- **Regex entries** ([ADR 0013](docs/adr/0013-regex-entries-in-every-list.md)): every list
  (the Allowlist, the Watchlist, the Legitimate domains, the Harmless marks) can hold a
  regular expression in place of a domain (`regex` instead of `domain` in a record, the line
  `regex <pattern>` among the Harmless marks, `--regex PATTERN` on the CLI). It matches with
  `re.fullmatch` against the lowercased host name without its trailing dot, only hosts of at
  most 253 printable ASCII characters, and covers no subdomains of its own accord. The rules
  live in the list records (`agentbox/list_records.py`, `pattern_problem`), which the proxy,
  the classifier and agentbox import alike, so all judge a pattern alike when it is added and whenever a list is read: at
  most 200 printable ASCII characters without spaces, it compiles, no uppercase letters,
  backreferences or lookarounds, no quantifier or alternative inside a repeated group, at
  most two quantifiers in a row that can take the same characters (the host comes from the
  VM, so no host may make a pattern backtrack for long), and, except on the Watchlist, it
  matches none of a fixed sample of unrelated hosts (`BREADTH_SAMPLE`: `.*\.com` is refused).
  Patterns are compiled whenever a list is read again, not per connection. Like every entry,
  a regex Allowlist entry never allows a destination with strong Signals and allows nothing
  while the Watchlist cannot be read (above); `--force` does not apply to it, since its hosts are
  not checked when it is added. `allow --regex` first
  shows which hosts of the scope's proxy log of the last 7 days (`ALLOWED` and `BLOCKED`
  lines) the pattern would allow, each with whether strong Signals keep it blocked, and adds
  it only with `--confirm-pattern`; `agentbox check-regex` answers the same for a pattern
  without adding it, and whether given hosts match. Scope, expiry, notes, uses and closing
  tunnels work as for a domain entry. The preview reads at most the newest 200,000 log lines
  and says first, with how far back it reaches, when a VM filled its log beyond them. A stored
  pattern the rules refuse (a hand edit, or a later Release with stricter rules or a larger
  sample) counts as nothing while the other entries keep working: it allows, silences or lifts
  nothing; on the Watchlist it makes the proxy let nothing through until it is removed. The CLI
  lists it with the reason (`refused`) and removes it by its pattern.
- **Open web** lets a VM reach any public domain that no **Forbid** of the VM wins for, for a
  limited time. Destinations with strong
  **Signals** stay blocked, which includes **Watchlist** entries of a strong category and
  those of the threat-intelligence list; a `payload` entry only raises an Alert. While the
  hand-maintained Watchlist cannot be read, Open web lets nothing through.
- A **Hold** gives the owner a moment to allow a destination while the program waits
  ([#39](https://github.com/likt0r/askos/issues/39)): a connection to a destination that
  nothing allows, with no strong Signal and not on the Watchlist (no Signal of a Watchlist
  category, a weak `payload` hit included), is held for up to the VM's hold time instead of being
  refused at once: its own (`agentbox set-hold-time`, in its record of the VM registry), else the
  Setting `hold_seconds` (default 30 s); 0 refuses at once. The proxy decides again
  at every check (once a second): an Allowlist entry added meanwhile, or Open web, lets the
  held connection through (`ALLOWED`). It logs `HELD <host> (up to <seconds> s)` once per host
  while connections to it are held, at most 10 new lines a minute per VM (a VM trying endless
  names holds them all, but only the first ten of a minute announce themselves; their `BLOCKED`
  or `ALLOWED` lines are unchanged), the Control Room notifies about it at once, at most 3 a
  minute per VM, and the destination shows in the VM's blocked list from that moment, with its
  "Allow…". A click on the notification opens that list with the destination's Allow dialog open,
  where the owner picks the duration and confirms; the notification itself allows nothing, and the
  domain its link names, which comes from the VM, only picks a row of the list (no row, no dialog).
  The caps are per VM: a VM that tries many names in one minute uses up its own announcements,
  and its later holds of that minute show only in its blocked list, once refused. Destinations
  with strong Signals or on the Watchlist are never held and are refused at once, so a phishing
  domain never invites a click; a strong Signal gained during the hold, or a Watchlist that
  becomes unreadable, refuses the held connection at once. When the time runs out, the client
  gives up or sends more than 4096 bytes while it waits (a TLS client only waits for the answer
  to its ClientHello), the connection is refused as without a hold (`BLOCKED <host> (not on the
  Allowlist)`); a client with a shorter timeout of its own gives up earlier and tries again once
  the destination is allowed. In Open web nothing is held: everything without a strong Signal or a
  Forbid passes. At most 32 connections of a VM are held at once, and more are refused at once; a held
  connection costs the proxy's event loop nothing, it sleeps between its checks. The proxy reads
  the hold time itself, the VM's own from its record (`/etc/agentbox/vms/<vm>.json`, which its
  user may read, as the token service reads its VM's) and `hold_seconds` from `settings.json`,
  each when the file changes, so a change applies without a restart, and a file it cannot use
  leaves the hold time it had. `agentbox unset-hold-time` removes the VM's own, and the Setting
  applies again.
- A **Forbid** settles a destination the owner does not want for one VM
  ([ADR 0024](docs/adr/0024-the-more-specific-of-an-allowlist-entry-and-a-forbid-wins.md)): it
  covers its domain and the subdomains, and where it wins (below) the proxy refuses the destination
  at once, `BLOCKED <host> (forbidden)`, with no hold and so no notification, also in Open web; a
  held connection a Forbid comes to win for meanwhile is refused at once. When it expires or is
  removed, the destination is unknown again: held and notified. Forbids are one root-owned file, `/etc/agentbox/forbids.json`, in the Allowlist's
  record format (a domain, the VM as its scope, an optional expiry of the Allowlist's durations, a
  note, who added it when), which only the CLI writes (`forbid`, `unforbid`, `forbid-extend`,
  `forbid-make-permanent`, `forbid-set-note`) and the proxy re-reads when it changes; a broken file,
  or one it cannot read, leaves the proxy with the Forbids it read before, and a proxy that has not
  read it since it started refuses at once whatever no Allowlist entry allows (`BLOCKED <host>
  (forbids unreadable)`) until it can; a file it could not read is tried again at every check, and
  a missing file is no Forbids. `forbid` also works while the Allowlist cannot be read: the
  Forbid is stored, and the VM's own entry of the domain, which it cannot remove then, loses the tie
  to it. `agentbox expire-allowlist` removes expired Forbids too. **The more specific of an Allowlist entry and a Forbid wins**: of the
  entries in force and the Forbids in force that match a destination for the VM, any named domain
  ranks above any pattern, of two domains the longer (more labels) above its parent, and at the same
  domain one VM's above all VMs' (`list_records.specificity`); the proxy compares the most specific
  entry with the most specific Forbid, and a full tie, which only a hand edit can make, goes to the
  Forbid. So a Forbid of `gist.github.com` for a VM beats an entry `github.com`, an entry
  `api.gist.github.com` beats that Forbid, and a Forbid of `x.example` for a VM beats an entry
  `x.example` for all VMs. The same domain for the same VM is never both allowed and forbidden: a
  Forbid takes the place of the VM's own entry of that domain, and `allow` for one VM, `extend` and
  `make-permanent` of such an entry lift the VM's Forbid of that domain, each recorded in Activity;
  nothing else is removed, since what an entry for all VMs, a parent domain or a pattern meets is
  more specific and keeps winning; `allow`, `extend` and `make-permanent` name the VMs whose more
  specific Forbid still wins over the entry (`forbidden_for`). In the Control Room "Forbid…" sits next to "Allow…" in the VM's blocked list, with the
  same durations, and the VM's Web tab lists its Forbids to extend, make permanent, note or remove.
- Tunnels follow [ADR 0005](docs/adr/0005-ending-access-closes-only-disallowed-tunnels.md):
  the proxy remembers what allowed each tunnel (entries, or only Open web) and checks once
  a second whether access was withdrawn. An entry that disappears before its expiry was
  removed on purpose (also by a Forbid that takes its place); Open web ends when it is closed or
  runs out. The tunnels these
  allowed are closed unless another valid entry (or Open web still open) allows their
  destination. When the Forbids change, a tunnel closes whose destination a Forbid now wins for
  that is more specific than any that covered it before, whether an entry or Open web allowed it
  (`CLOSED <host> (forbidden)`). An expired entry stops new connections only; tunnels it allowed keep
  running, also after `agentbox expire-allowlist` (a timer, every minute) removes it and
  records the expiry in Activity. A tunnel whose destination gains a strong Signal (a Feed
  update, a new Watchlist entry) is closed within the same check, after an Alert (`CLOSED <host>
  (suspicious: <signals>)`), and while the Watchlist cannot be read every tunnel is closed
  (`CLOSED <host> (Watchlist unreadable)`; [ADR 0021](docs/adr/0021-strong-signals-always-block.md)).
  The proxy classifies its open tunnels again only when a file the Signals come from changed.
- Every connection is logged per VM, into the journald namespace of Activity:
  `ALLOWED <host> (allowlist <domain> <scope>)`, `(allowlist regex <pattern> <scope>)` or
  `(open web)` (of several entries the most specific domain, else a pattern),
  `BLOCKED <host> (<reason>)` (`suspicious: <signals>` for strong Signals, whatever would
  allow the destination, `Watchlist unreadable` while the Watchlist cannot be read, `forbidden`
  where a Forbid of the VM wins, `forbids unreadable` before the proxy could read the Forbids),
  `ALERT <host> [<signals>]`, `HELD <host> (up to <seconds> s)` for a destination it holds (each
  held connection ends with its own `ALLOWED` or `BLOCKED` line), `CLOSED <host> (<reason>)`
  for a tunnel the proxy closed, and
  `BLOCKED <client address> (not a TLS handshake)` or `(no server name)` for a connection
  it took no destination from. `agentbox allowlist` counts each entry's uses of the last 24
  hours from the `ALLOWED` lines.

### Detection
`proxy/agentbox-suspicious` classifies each destination by:
- the Watchlist, matched by host suffix: entries kept by hand on the Host
  (`/etc/agentbox/watchlist.json`, each with a category that becomes its Signal and its
  source incident; a Regex entry matches by pattern) and the HaGeZi threat-intelligence list
  (Signal `threat`: malware, phishing, command-and-control),
- the HaGeZi list of newly registered domains (Signal `young`: registered in the last
  14 days, a weak Signal because many new domains are harmless),
- lookalikes of registry and vendor names (`npm-cache.com`, `pypi-get.com`, `npmjs.help`)
  and typos within edit distance 2 for names of at least five characters (`npnjs.com`;
  shorter names such as `pypa` are too often real words),
- raw IPs, in every form a resolver reads as an address (`16909060`, `0x01020304`, `1.2.3`,
  a name whose last label is all digits or `0x` and hex digits), cloud metadata addresses,
- blockchain RPC endpoints (used as command channels by GlassWorm and keyv), also below
  Legitimate domains,
- random-looking labels and unusual TLDs (weak signals).

agentbox asks the classifier only through `agentbox/classifier.py`, which starts it and checks
each kind of JSON answer once: one of the wrong shape ends the command with
`agentbox-suspicious: invalid answer`.

**Legitimate domains** (registries, vendors, distributions; no hosting services such as
`amazonaws.com` or `vercel.app`) get no pattern Signals except the blockchain pattern, and
Feed hits for one or a subdomain of it do not count, so a broken feed cannot stop normal work
there. Three of the built-in ones are hosts of arbitrary user content,
`github.io`, `githubusercontent.com` and `claudeusercontent.com` (anyone's GitHub Pages site,
GitHub's raw-content hosts, the artifacts anyone shares from claude.ai): they keep the pattern
Signals off the brand as well, but Feed hits on their subdomains count, so a known phishing or
payload site there stays blocked, also below an Allowlist entry such as `claudeusercontent.com`
(see [What it does not protect against](#what-it-does-not-protect-against)). The domains themselves keep
their treatment, as do
the brands' own domains such as `github.com`, `claude.ai`, `claude.com` and `anthropic.com`. No
Legitimate entry lifts those Feed hits again, also not one of the Host at or below a
user-content host (however specific), so one from before this rule stops suppressing them: the
list a new Host started with brought `claudeusercontent.com` as an entry of the Host, which
stays in its `legitimate.json` but lifts nothing below it. Built-in domains cannot be removed,
so no Host can switch the rule off. The classifier
lifts them when it classifies; `agentbox-feeds` stores the Feeds as fetched, so a removed
Legitimate domain counts again at once, and a Feed entry above one (`vendor.example` above
`cdn.vendor.example`) still counts for its other subdomains. Watchlist
entries kept by hand apply to Legitimate domains as well. Some Legitimate domains are built
into the classifier (`GENUINE`), the rest are kept on the Host
(`/etc/agentbox/legitimate.json`). A Legitimate domain that is a Regex entry lifts only weak
Signals (the young Feed, unusual TLDs, random-looking labels, many labels): which strong ones
a pattern would lift cannot be checked when it is added, so it needs no `--force` and never
makes a destination with strong Signals reachable.

Both hand-kept lists are records on the Host, like the Allowlist
([ADR 0009](docs/adr/0009-watchlist-and-legitimate-domains-live-on-the-host.md)):
- They are root-owned, written only by `agentbox` (`watch-add`, `watch-remove`,
  `legitimate-add`, …), and every change is an Activity entry.
- The classifier re-reads a record when it changes. For the Signals a broken record keeps
  its last good state. A Watchlist that cannot be read (`watchlist.json` broken, also in a
  single entry such as an unknown category, or missing) makes the proxy let nothing through, Allowlist entries included, also when it still holds an
  older state: it logs `BLOCKED <host> (Watchlist unreadable)` and closes every tunnel
  ([Network](#network)). The Watchlist commands and `open-web` refuse
  with the reason until it is fixed, and `agentbox watchlist` shows it in place of the
  entries; only `watch-add --force` on the CLI creates a missing one (it lets the proxy pass
  connections again, so the Control Room cannot), and `agentbox setup` does not refill it from
  the Release. A broken record of the Legitimate domains, also in a single entry, only adds
  Signals, so the proxy keeps its last good state (without one, only the built-in domains count);
  the self-test fails on it, and `agentbox` refuses the Legitimate-domain commands with the
  reason. A missing one is empty: only the built-in domains count until `legitimate-add` creates
  it.
- A change that would make a destination with strong Signals reachable needs `--force`, which
  the Control Room never passes: lifting the Signal is the only way to let such a destination
  through. That covers removing or weakening a strong
  Watchlist entry, and adding a Legitimate domain with strong Signals of its own (a Feed entry
  above it included) or threat-intelligence entries at or below it, also those a Legitimate
  domain of the Host lifts now (that one can go again), or any while the threat-intelligence
  list has not been fetched.
- The Release brings the records a new Host starts with: `proxy/allowlist.json`,
  `proxy/watchlist.json` and `proxy/legitimate.json` in the repository (in the RPM under
  `/usr/share/agentbox/lists`), each entry `added_by` `release`. `agentbox setup` writes each one
  only on a first setup, while there is no Host setup (`/etc/agentbox/host.json`), and only where
  the Host has no record of that list, with the time of that setup as when its entries were
  added; it never overwrites a record. After that only `agentbox` changes them, and changes to the
  Release's lists no longer reach the Host. A record a Host set up already lost stays missing,
  and setup says so on every run: the Release's list would be stale, and its Watchlist would let
  the proxy pass connections again. The Release's Allowlist allows every VM the code hosts, AI
  providers, package registries and distributions the agents need; its Watchlist holds domains
  used in incidents (exfiltration, C2, phishing, payloads; the incident or report as the entry's
  source) and common services for those categories; its Legitimate domains are only domains
  whose operator controls them itself, no hosts for arbitrary user content (`amazonaws.com`,
  `pages.dev`, `vercel.app`, `jsdelivr.net`, …), and none of the built-in ones. Hosts set up
  before these records keep the entries they took over from the text lists of that time,
  `added_by` `migration`.

The feeds come from HaGeZi's repositories on GitHub
([ADR 0004](docs/adr/0004-own-security-services.md)): `wildcard/tif-onlydomains.txt` of
`hagezi/dns-blocklists` (about 1.8 million domains) and `domains/nrd7.txt` plus
`domains/nrd14-8.txt` of `hagezi/nrd` (about 5 million), each rebuilt once a day and
licensed GPL-3.0 (the Host only downloads and uses them). `agentbox-feeds.timer` runs
`agentbox-feeds` every `feed_interval_hours` (12 by default) as the unprivileged user `agentbox-feeds`: HTTPS with
certificate check, at most 256 MiB per file (also unpacked), header and line checks, then
an atomic replace in `/var/lib/agentbox/feeds`. A list that fails any check keeps the
previous one; every run writes one journal line (`journalctl -t agentbox-feeds`) and the
state of each list (`status.json`, shown by `agentbox check-domain` and `agentbox watchlist`). The proxy never asks
anything over the network. The lists are stored sorted and searched through `mmap` with
binary search, so all proxies share one copy in the page cache (about 120 MB) instead of
each loading it: measured on the Host, a proxy keeps about 5 MB of its own memory and
needs about 0.1 ms per destination.

Hits raise an **Alert**, shown in the Control Room; Alerts can be marked as seen
(`agentbox mark-seen`) so that only new ones stand out. `agentbox check-domain` shows a
domain's Signals and the reason for each: an English text, and for the Control Room a stable
code with its parameters (the Watchlist entry or pattern and its source, the Feed entry, the
imitated brand or name, ...), which it words in its language
(`docs/control-room-api.md`), and the Harmless mark and Legitimate domain that cover it,
domain or pattern.
A **Harmless mark** (`agentbox mark-harmless`,
root-owned `/etc/agentbox/harmless`, a domain per line or `regex <pattern>`) stops Alerts for
a false positive and its subdomains (or the hosts its pattern matches), but nothing else: a
destination with strong Signals stays blocked, whatever would allow it, so marking a domain
harmless never opens a way out. Signals
that do not depend on the name (raw IP, metadata address) still raise Alerts.

**An Alert with a strong Signal pauses its VM**
([ADR 0022](docs/adr/0022-a-root-watcher-pauses-a-vm-on-a-strong-alert.md)), while
`alert_action` of the Settings is `pause` (the default; `none` turns it off): every attempt to
reach a destination with a strong Signal is blocked and pauses the VM within seconds, also one
whose open tunnel such a Signal closes. Weak Signals never pause a VM. A Harmless mark, which
silences the Alert of a false positive, silences its Pause as well, and the destination stays
blocked.
- `agentbox alert-watch` does it, as root in `agentbox-alert-watch.service`, which `agentbox
  setup` enables. It follows the proxies' `ALERT` lines in the journald namespace of Activity;
  the proxy, which handles all of a VM's traffic, never calls it and has no way to root.
- Only the VM's own proxy can pause it: an Alert counts only when journald's own fields name
  `agentbox-proxy-<vm>.service` and the user `agentbox-proxy` for the identifier
  `agentbox-proxy-<vm>` (see [Activity](#activity)) and the line names the same VM. Others are
  counted and left out.
- It is an ordinary Pause: under the VM's lifecycle lock, which it waits for (a Reset, Restart,
  start or delete that holds it finishes first), and only when the VM then runs; a VM that is off,
  paused already or no longer registered stays as it is and nothing is recorded. Each VM waits on
  its own, so a held lock delays no other VM. `agentbox start`, a connection to its Orca or SSH
  port, a Restart or a Reset ends it as any other.
- A Pause made is recorded in Activity as `alert.paused` (kind `alert`, actor `alert-watch`) with
  the host and the Signals, one that failed with outcome `failed`. Until the Pause ends,
  `describe`, `watch` and the Control Room show the VM as paused by that Alert, and the Control
  Room notifies of it.
- Of a line the watcher takes the VM's name and, as text for the entry and the mark, the host and
  the Signals; it runs nothing it reads. An Alert older than ten minutes pauses nothing; a
  watcher started again goes on after the last Alert line it read.

`agentbox setup` runs a self-test of the detection before it changes anything
(`agentbox-suspicious --self-test`): it starts the proxy of the installed Release on a socket
with the Host's lists plus test entries and small test lists (for each list its record, on a
first setup without one the Release's; a record a Host set up already lost, empty), sends TLS ClientHellos and checks the Alerts and blocks it logs, without
resolving any name. Besides its own test entries it checks one real Watchlist entry of the
Host, so a list that does not load is noticed, and that a broken Watchlist lets nothing through.
Its cases use names under `.example` besides the built-in Legitimate domains, and a Host
entry covering one of them is expected as well, so ordinary entries cannot fail it. One case
is a Feed hit on a `github.io` subdomain, another on a `claudeusercontent.com` subdomain, both
counting as user content (above). It covers
one Regex entry per list, in lists of only its own test entries: a Watchlist pattern raises its Signal, a Legitimate pattern
lifts a weak Signal but not a strong one, a Harmless pattern stops an Alert, and an Allowlist
pattern lets through neither a destination with strong Signals nor anything while the
Watchlist cannot be read. Two domain entries on the Allowlist of those cases let through neither
a Feed hit below one of them nor anything while the Watchlist cannot be read. A
failure stops setup and the installation.

The approach sees host names only: abuse of allowed services such as GitHub is not
visible here and is limited by token scope (see [Egress](#egress) and [What detection
sees](#what-detection-sees) below).

### Credentials
- **GitHub:** a GitHub App issues installation tokens valid for one repository and one hour,
  with contents, issues and pull requests write, checks and statuses read, and no
  administration rights, so agents cannot create repositories. They get no workflows right
  either, so agents cannot change CI, except during a **Workflow grant** the owner sets on the
  Host ([ADR 0027](docs/adr/0027-workflow-rights-only-through-a-short-grant-on-the-host.md)).
  The App keys are readable only by the `agentbox-gh` system user. A VM asks the token service
  over its network; each VM may only get tokens for the **GitHub owners** in its registry record. Git uses a
  credential helper, `gh` a wrapper, both fetching a fresh token per use. The token service
  is the Apps' only use: Builds take the installed Release's files and ask GitHub nothing
  (see Images and Builds).
- **Several GitHub Apps:** the Host keeps any number of Apps, one per trust boundary (an
  organisation's App whose key its admins may hold, a personal App for private repositories).
  `/etc/agentbox/github/app.conf` (group `agentbox-gh`, mode 0640) names them, one
  `APP_ID=<id>` line each, and `app-<id>.pem` (owner `agentbox-gh`, mode 0400) is each App's
  key. There is no mapping from GitHub owners to Apps: only once the owner check passed does
  the token service ask the Apps in ascending App ID for `GET /repos/{owner}/{repo}/installation`,
  and the first App installed there issues the token; its log line names that App. A 404 from
  one App means it is not installed there and the next one is asked; no App installed is
  `not-installed`. Any other answer from GitHub (an error status, a key GitHub refuses) ends the
  request with `github-status`, so a passing failure of one App never lets another App issue
  the token. A key that cannot sign (its file missing or broken) ends it as well, with
  `app-key`; every refusal that stops at an App names its App ID.
- **Workflow grant:** `agentbox allow-workflows <vm> <owner>/<repo> [<minutes>]` (5 minutes by
  default, at most 60), on the Host or through the Control Room, lets the VM's tokens for that
  one repository change its GitHub Actions workflows for that long. The grant is
  `/etc/agentbox/github/workflows-<vm>.conf` (group `agentbox-gh`, mode 0640, one rename),
  `UNTIL=<epoch seconds>` and `REPO=<owner>/<repo>`; nothing in the VM can write it. The token
  service reads it at each request and asks GitHub for `workflows: write` beside the usual
  permissions only while `UNTIL` lies ahead, at most an hour away, and only for exactly that
  repository, after the owner check; a missing or broken file is no grant, and normal tokens
  never depend on it. Such a token's log line ends in `with workflows`, which Activity and
  `github-tokens` show. The App needs the Workflows permission (read and write) and each
  installation must accept it; until then GitHub answers 422 and the request is refused with
  `workflows-not-granted` and the App ID, never answered with a token without workflows. The
  token service tells that 422 by GitHub's message, which names the permissions; another 422
  (a repository the installation cannot reach) stays `github-status`.
  `agentbox end-workflows <vm>` removes the file, so the next token has no workflows right;
  deleting the VM removes it as well. A token issued during the grant stays valid for its
  hour: the end of a grant stops only new tokens with workflows.
- **Claude:** one **Claude token** per VM from `claude setup-token`, stored on the Host; it never
  enters the VM ([ADR 0023](docs/adr/0023-the-claude-token-stays-on-the-host.md)). The token
  file `/etc/agentbox/claude/token-<vm>` (owner `agentbox-claude`, mode 0400, in a directory of
  group `agentbox-claude` and mode 0750) holds the token or `none`. The VM gets a
  **placeholder** instead, `agentbox-claude-` and 32 random bytes, made once by `regenerate` and
  kept until the VM is deleted, and `guest-setup` writes it as `CLAUDE_CODE_OAUTH_TOKEN` with
  `ANTHROPIC_BASE_URL=http://host.agentbox:9101` into `/run/agentbox/env` and `agent-env`, only
  when the placeholder entry exists; both names are reserved for VM variables and secrets. Claude
  Code then sends its requests to the **Anthropic route** of the VM's token service, on the
  Host's address on the VM's network, port 9101, plain HTTP on the bridge only that VM is on.
  The route runs per connection as `agentbox-claude`, its own user, so a flaw in it reaches
  neither the GitHub App keys nor a flaw in the GitHub part the Claude tokens. Tokens from
  `claude setup-token` cannot load an organisation's managed settings, and
  cannot fetch the account's claude.ai connectors (Gmail, Drive, Calendar, ...): those would
  let an agent read and write the owner's data through Anthropic's hosts, which are on every
  Allowlist, and the proxy would see nothing but an allowed connection to them. A `/login`
  with the owner's claude.ai account inside the VM would bring them in, so the Image also
  sets `ENABLE_CLAUDEAI_MCP_SERVERS=false` for every service and shell, and each Build is
  checked for it (a Safeguard, see Images and Builds). That variable is a default and does
  not stop code in the VM. Such code can start Claude Code with the variable changed, or
  switch it back in Claude Code's user or project settings (`env` in `~/.claude/settings.json`
  or in a repository's `.claude/settings.json`). Either way, it would still need a claude.ai
  login in the VM. The Image also sets `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, a plain
  default and no Safeguard, so Claude Code sends no bootstrap or update requests of its own and
  every request that carries the placeholder goes through the route.
- **The Anthropic route** accepts only a request whose `Authorization` is `Bearer` and the VM's
  placeholder, without `x-api-key`, so it never forwards a login or key brought into the VM.
  It forwards `POST /v1/messages` and `POST /v1/messages/count_tokens` with their query, answers
  `HEAD /api/hello` itself with 204, and refuses every other path or method with 404, and
  `CONNECT`, an `Upgrade` header, `Expect`, a body over 32 MB and an ambiguous request (both
  `Content-Length` and `Transfer-Encoding`, a repeated `Host`, `Authorization` or
  `Content-Length`, a target that is not a canonical path) with 400; it closes the connection
  after a refusal. It reads the token file at each request, so a token set or removed counts
  from the VM's next request on; a file without a token is a 401 that names `agentbox
  set-claude-token`. It opens its own TLS connection to `api.anthropic.com:443` with the
  system's CAs, the certificate and the name verified and no proxy from the environment, and
  follows no redirect; a TLS failure is a 502, never retried. `Authorization` becomes the real
  token, and only `anthropic-*`, `x-claude-code-*`, `x-stainless-*`, `content-type`, `accept`,
  `user-agent` and `x-app` go on, so hop-by-hop headers, `Proxy-*`, `Forwarded`,
  `X-Forwarded-*`, `Cookie` and `Accept-Encoding` never do and the answer comes back
  uncompressed. Of the answer only its status, `content-type`, `request-id`, `retry-after`,
  `x-should-retry` and `anthropic-ratelimit-unified-*` come back. The body goes to the VM chunk
  by chunk as it arrives, nothing buffered, so an event stream reaches it event by event, and the exact bytes of the
  real token are taken out of every header and of the body, also when they arrive split across
  chunks. A VM gets at most 64 connections at once; the socket lets one more in, which the
  route refuses with 503 so that Activity shows it.
- **VM secrets** (see VMs): credentials a project needs in one VM, set with `agentbox
  set-secret` or in the Control Room. Their values are kept only in
  `/var/lib/agentbox/vm-secrets/<vm>.secrets` (`root`, the group that reads QEMU's files, mode 0640,
  in a directory of the same owner and group with mode 0750), and reach the VM at boot like its VM variables. A secret
  protects the value from being shown and logged on the Host; it does not protect it from the
  agent in the VM, which reads it and can send it out only through the Allowlist
  ([Credentials in a VM](#credentials-in-a-vm)).
- No package-publishing tokens exist anywhere on the box.

Replacing a credential never breaks a working one:
- `agentbox set-claude-token` checks the form (`sk-ant-`, only the characters such tokens
  have; API keys are refused because the route sends the token as Claude Code sends an OAuth token),
  then sends one minimal Messages API request with it. Anthropic documents no endpoint for
  checking these OAuth tokens, so the documented error type decides: an authentication,
  permission or billing error refuses the token; an answer, or an error that only comes once
  the token was accepted (invalid request, not found, rate limit), accepts it; anything else
  (no answer, overloaded, a page from a proxy) proves nothing and stores nothing. The new
  token replaces the old one in one rename, owner `agentbox-claude` and mode 0400, and the
  route uses it from the VM's next request on, without a restart; a request already running
  finishes with the token it started with. `agentbox remove-claude-token` writes `none` the
  same way, so the VM's next request is refused; it asks Anthropic nothing, and the token stays
  valid there until it expires or is revoked.
- `agentbox set-github-app` reads the App's private key from stdin, lets openssl parse it
  (unencrypted RSA only), signs a JWT with it and asks GitHub `GET /app`, whose answer must
  name the given App ID. Only then is the App's key written to `app-<id>.pem` (owner `agentbox-gh`, mode 0400), and
  then `app.conf` names the App, each in one rename; the other Apps stay as they are, so
  replacing one App's key never touches another's. The token service starts a process per
  request and reads the files then, so it uses the new key or App from the next request on,
  without a restart. `agentbox remove-github-app <id>` takes the App out of `app.conf` first,
  then deletes its key; it asks GitHub nothing.
- `agentbox github-app` signs a JWT with each stored key and lists every App's installations
  (`GET /app/installations`) next to the GitHub owners of every VM: which VMs rely on each
  installation, which owners no App is installed on (those VMs get no tokens there), and each
  App's link for installing it (`https://github.com/apps/<slug>/installations/new`). An App
  whose key or answer is no use is listed with its error, the others as usual; it counts as
  installed nowhere, so its owners show as missing until it is fixed (the token service
  refuses there as well).
- `agentbox github-tokens <vm>` reads the token service's log the way Activity does and
  lists the repositories a VM got tokens for and the requests it was refused, with reasons.
  The token service logs one English line per request, never the token; a refusal names a
  stable reason (`owner-not-allowed`, `not-installed`, ...) that the Control Room words.

Keys reach openssl through a pipe, JWTs and tokens reach curl on stdin, the value of a VM
secret reaches agentbox on stdin, and a guest-agent command that carries data for a wrapper
in a VM (the VM's SSH host key for `agentbox-ssh`)
reaches virsh on stdin, as a command of its interactive shell, so no secret is ever a process
argument. Error messages never repeat input, and the Control Room removes
whatever it was sent as a secret from anything it answers or logs, should agentbox ever echo it.

### Packages
The Build installs the agents (Claude Code, codex, opencode), Playwright and the package
managers with npm `--before`, so it takes the newest versions published at least
`package_min_age_days` of the Settings ago (two days by default), Playwright exactly the version
`playwright_version` pins when it is set (which has to be that old too), and Orca from the
newest GitHub release at least that old unless `orca_version` pins one (Images, below).
Inside the Image: npm ignores install scripts, npm, pnpm, Bun and uv refuse versions younger
than that (written into the Base image at each Build by `package-safeguards`), and Git
ignores hooks from repositories in favour of a
global `pre-push` hook that refuses pushes to `main`/`master` (a brake against mistakes, not
a hard barrier). Docker images come through the proxy from Docker Hub, GHCR and Quay. Every
Build is checked for these Safeguards before a VM can use it (below).

### Images and Builds
Images of a Release are defined in the repository, ship with each Release and are built on the Host from
the installed Release's files (`VM_SOURCE`, see Where the files live;
[ADR 0010](docs/adr/0010-images-are-built-from-the-installed-release.md)), checked from the
Host after every Build
([ADR 0008](docs/adr/0008-safeguards-checked-from-the-host-after-every-build.md)). A push to
`main` changes no Build; installing a new Release does, from its next Build on:
- `vm/Containerfile` is the Base image (build context: `VM_SOURCE`, laid out as the
  repository: `vm/` and the guest tools of `github-app/`). Every other Image is
  `vm/images/<name>/Containerfile` (build context: its directory) and starts `FROM ${BASE}`,
  the Base image's current Build, which podman passes as a build argument.
- A **Recipe** is a derived Image the owner writes instead of the Release
  ([ADR 0018](docs/adr/0018-recipes-define-images-on-the-host.md)): one plain tar whose top-level
  `Containerfile` starts `FROM ${BASE}` and whose other members are the build context.
  `agentbox recipe-pack` packs the owner's directory reproducibly: sorted members, uid/gid 0,
  uname/gname root, mtime 0, directories 0755, executable files 0755 and other files 0644.
  Its current root-owned `0600` tar is `/etc/agentbox/recipes/<name>/recipe.tar` in `0700` directories. Only
  root through the declared CLI commands writes it; nothing a VM can reach reads or writes it.
  Every save moves the previous tar to `versions/<time>.tar` (also `0600`) and keeps the newest
  ten versions. Saving an identical tar makes no version. Saves, restores and removals record
  Activity with the actor and tar SHA-256. A Recipe name cannot be `base`, `all`, `update` or an
  Image of the installed Release; if a later Release takes the name, the Release wins and the
  Recipe is reported as a problem and not built. A removed Recipe's Builds stay, but removal is
  refused while a VM uses its Image or a Build of it runs.
- A Build runs as `agentbox-build@<image>.service` (`agentbox-build@all` builds the Base image
  and then every other Image on the new Base Build), generated by `regenerate`; its journal is
  its log ([ADR 0004](docs/adr/0004-own-security-services.md)). `agentbox build` starts the
  unit (the Control Room's `POST /api/v1/builds` calls it), naming who asked in a request file
  for the Activity entry; the Maintenance window (see Maintenance window) starts
  `agentbox-build@all` on `rebuild_day`. Builds run one at a time (a lock); an interrupted one
  is marked failed by the next.
- Steps: `agentbox` copies `VM_SOURCE` once for the whole run, so a package update during
  `build --all` cannot mix two Releases, and names the installed Release (`VERSION`) in each
  Build's record. `agentbox` fetches nothing and no GitHub token is involved. It reads the
  pinned digests (see Pinned digests below) once for the whole run. Then podman
  builds the container image (`--no-cache`, so agents and packages are fresh; the Base image
  with `--pull=missing` and the build arguments `FEDORA_BOOTC` (the pinned
  `quay.io/fedora/fedora-bootc@sha256:…`, which `vm/Containerfile` starts `FROM`; without it
  the Build fails), `PACKAGE_MIN_AGE_DAYS`, `ORCA_VERSION` and `PLAYWRIGHT_VERSION` of
  the Settings, nothing mounted from the Host). The run also takes each Recipe's checked tar once, as one snapshot
  for all its Builds. For a Recipe, `agentbox` checks that tar again and passes it to podman
  with `--pull=missing --no-cache --build-arg BASE=<Base Build> -t <tag> -` on stdin, never as
  a path and never unpacked on the Host. `agentbox` then checks the Safeguards unchanged, including
  the comparison with the Base Build, reads the versions of the tools from the same mounted files,
  and records the Recipe's SHA-256 in the Build. bootc-image-builder, by its pinned digest
  (`--pull=missing`, never a tag), makes the qcow2 with `--build-container` set to the
  pristine `fedora-bootc` digest the Image is built on (a derived Image: its Base Build's),
  named by its platform image's digest: the pinned digest names a manifest list, and
  bootc-image-builder looks a list's entry up in the local store by the image's `Digest`, which
  podman set to the list's, so the disk step takes a digest of the same repository podman
  records for the image (`RepoDigests`) that skopeo, reading the Host's store, finds to be no
  list, and fails when there is none.
  That image, not the Image, is osbuild's buildroot: the `bootc` that runs `bootc install
  to-filesystem`, the Python that runs osbuild's stages and the tools that make the
  partitions and filesystems come from it; only bootc-image-builder's configuration
  directories of the Image (`/usr/lib/bootc/install`, `/usr/lib/ostree`) are copied into it.
  bootc-image-builder's own image cannot be that buildroot, although it brings a `bootc` (the
  one #144 first named): it has neither `xfsprogs` (`mkfs.xfs` for the root filesystem) nor
  `grub2-tools`, which the disk step needs there; so the buildroot is the fedora-bootc the Image
  itself starts from, as it left quay.io.
  What still runs from the Image is under [Agent Box's own code](#agent-boxs-own-code). The link
  `images/<image>.qcow2` moves to `images/<image>-<build>.qcow2` in one rename. Each step is
  recorded in the Build's record under `/var/lib/agentbox/builds`, with the package minimum
  age, the pins of Orca and Playwright, the Setting `system_disk_gib` (`system_disk_gib`) and
  the digests of fedora-bootc (`fedora_bootc_digest`) and bootc-image-builder
  (`builder_digest`) it was built with (a derived Image has its Base Build's age, pins and
  fedora-bootc; its System disk is the run's `system_disk_gib`).
- **Pinned digests** (#144, `agentbox/digests.py`): a Build takes two images from quay.io,
  `quay.io/fedora/fedora-bootc:44` (what the Base image starts from, and the disk step's
  buildroot) and `quay.io/centos-bootc/bootc-image-builder:latest` (the disk step), and
  never by their tags: it uses the digests pinned in `/var/lib/agentbox/digests.json`
  (root's), which only the version check moves (below). The check takes, from quay.io's
  history of the tag (every digest it pointed to, since when and until when):
  bootc-image-builder's digest the tag pointed to `package_min_age_days` ago, as npm
  `--before` takes a version; fedora-bootc's current digest, with no minimum age, because
  quay.io keeps a digest of `fedora/fedora-bootc` only while a tag points to it and the tag
  moves every day, so no older digest can be pulled (Fedora's packages, which the Build
  installs with dnf on top, have no minimum age either). Root pulls a new digest by its digest
  (`podman pull quay.io/<repository>@sha256:…`, which checks the content against it) and pins
  it only after the pull succeeded; a pinned image missing from the Host's container storage
  is pulled again by the next check. A failed fetch or pull leaves the pin as it is. Root pins
  a fedora-bootc digest only when the pulled image's os-release names Fedora of the release
  its tag names (`VERSION_ID` 44, taken from the tag in `agentbox/digests.py`, so the code
  names the release once): the repository holds 43, 45 and rawhide as well, and the fetch, not
  root, chose the digest; an image of another release is removed again and the pin stays. The digest
  a pin replaces is retired: the version check removes its image right after it pinned, and
  every Build run before its Builds, both under the run lock (`podman rmi`), unless the current
  Base Build is built on it (its derived Images' disk steps still use it). An image podman
  could not remove stays retired, and the next check or run tries again. The check does not
  wait for the run lock: while a Build runs, the retired images stay until the next check or
  run. So the Host keeps at most two fedora-bootc images, the pin and the one the current Base
  Build is built on, 1-2 GB each, and one bootc-image-builder, besides what podman could not
  remove yet; pinned daily, fedora-bootc means a pull of that size every day.
  With a digest not pinned yet that a run needs (a new Host; fedora-bootc only when the run
  builds the Base image, since a derived Image takes its Base Build's), the run first runs the
  version check as Update now does, and fails when that pins none. So it does when the image of
  such a pin is not in the Host's container storage (`podman image exists`; after `podman
  system prune`, say, and quay.io no longer serves an old fedora-bootc digest), and fails when
  the image is still not there. A run without the Base image fails at once, before it builds
  anything, when the fedora-bootc its Base Build is built on (its disk steps' buildroot) is not
  there: quay.io no longer serves that digest once the tag moved on, so the run says to build
  the Base image again. Such a run records one failed Build at the step `pins`, as one without
  the Release's files does at `source`. A new digest is no update:
  it starts no Build, and the next Build (the weekly rebuild on `rebuild_day`, or an update of
  Orca, the agents or the packages) takes it.
- **The build VMs' image** (#144, [ADR 0025](docs/adr/0025-builds-run-in-a-throwaway-build-vm.md),
  `agentbox/build_vm.py`): with the Setting `build_vm` on, Builds run in throwaway build VMs,
  which boot it (below). It is the Fedora Cloud Base
  Generic qcow2 of the release fedora-bootc's tag names (44), as Fedora publishes and signs it
  with the release under `releases/44/Cloud/x86_64/images/`; nothing is built or changed on
  the Host to make it. Fedora does not update that image during the release, so it is renewed
  only when the release changes, with a Release of Agent Box that moves the tag. The version
  check finds it (below): the unprivileged fetch downloads it with its signed `CHECKSUM` only
  when its name differs from the image in use. Root has `gpgv` check the CHECKSUM's signature,
  run as `agentbox-gpgv`, a service user of its own that nothing else runs as (so no other
  process can trace it), not root, on copies root wrote, with the Host's own key of the release
  (`/etc/pki/rpm-gpg/RPM-GPG-KEY-fedora-44-primary`, package `fedora-gpg-keys`; on Ubuntu
  `/usr/share/agentbox/fedora-keys/RPM-GPG-KEY-fedora-44-primary`, the keys the .deb carries)
  as the only key;
  compares the SHA-256 the signed text names for exactly that file with the image as root copies
  it; and reads the copy's header with `qemu-img info -f qcow2` (the format named, never
  guessed; 1 GiB of address space and 30 s of CPU): a qcow2 that names a backing file or an
  external data file, which would make QEMU read files of the Host, and one that is encrypted,
  marked corrupt or larger than 20 GiB is refused. Only then root keeps the copy as
  `/var/lib/agentbox/build-vm/images/<name>` and records it in `build-vm/image.json`; a refused
  image leaves the one in use as it is. The image it replaces is removed once no Build runs (the
  run lock, not waited for), else by the next check. A new image is no update: it starts no
  Build.
- **The build VMs** (#144, [ADR 0025](docs/adr/0025-builds-run-in-a-throwaway-build-vm.md),
  `agentbox/build_vm_run.py`) run a Build instead of the Host: two per Build, one after the
  other. Builds run in them while the Setting `build_vm` is on, its built-in default
  ([Settings](#settings)); with it off they run on the Host as described above, except on
  Ubuntu, where they run only in build VMs
  ([ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)): a stored off fails
  a Build with `build_vm_required`, where the way is chosen. A Build run
  reads it once at its start, like the other Settings it takes, so a change applies from the
  next run, and its record keeps it (`build_vm`, also in `GET /images`). Turning it off is root's
  on the CLI only (`sudo agentbox set-settings build_vm=false`), on Ubuntu nobody's: the
  Control Room shows it and turns it on, never off. The first, online, runs `podman build` and hands out an image archive;
  the Host imports it and checks it; only then the second, offline, makes the disk from the image
  the Host checked, and the Host takes that disk only as a new file of its own. Such a Build
  records the steps `build` (the first build VM), `import`, `check`, `disk` (the second build VM
  and taking its disk) and `done`. Each step of the run's Builds that runs Image code (the
  container build with the import, the disk) goes the way it chose, on the Host or in build VMs,
  as a version check's package count goes the way that check chose (`agentbox/build_ways.py`).
  - **What runs in the first**: `podman build --pull=never --no-cache` with the build arguments the
    Host gives `podman build` on the Host (the pinned fedora-bootc, under a local name in the
    VM, `package_min_age_days`, `orca_version` and `playwright_version` of the Settings; `BASE`
    for a derived Image), from the same build context, a Recipe's tar as it is (the Host still
    never unpacks it), then `podman save --format oci-archive` into its output directory. The
    images it builds on go in from the Host's storage (`skopeo copy` to an OCI archive): it pulls
    nothing from a registry for them.
  - **The import** (`agentbox/archive_import.py`):
    root imports the image with `skopeo copy oci:<directory>
    containers-storage:localhost/agentbox/<image>:<build>`, under the name the Host chose for the
    Build, never one the archive names: `podman load` takes the name from the archive, so a
    crafted archive could retag the current Base Build, the pinned fedora-bootc or any other image
    in the Host's storage. skopeo never reads the archive. Root reads it first, in a child process
    (1 GiB of address space, 30 minutes of CPU), and refuses an archive that is not one OCI image:
    more than one image, a blob the archive does not hold, a descriptor that names URLs (skopeo
    would fetch that layer from there, from the Host), a media type that is not an OCI manifest's,
    config's or layer's, more than 128 layers, more than 10,000 entries, an entry that is sparse
    or no regular file or directory, or anything but NUL bytes after the tar's end (where Python's
    and Go's tar readers could part ways). Then root writes the image's files itself into a new
    directory under `/var/lib/agentbox/build-vm`: its own `oci-layout` and an `index.json` naming
    only the manifest it checked, and the manifest, config and layers copied out of the archive,
    nothing else; skopeo copies from that directory, so it reads only the files root extracted and
    checked. skopeo then runs in a network namespace of its own (`unshare --net`), so nothing an
    archive names makes root on the Host send a request anywhere. The directory, with skopeo's
    `--tmpdir` in it, is root's and deleted after the import, and by the next run if a run is
    killed. The import starts only with room for the blobs there, as root extracts them, three
    times the layers' size in the Host's container storage and 10 GiB besides on each; while
    skopeo runs, root reads the free space of both every 2 seconds and kills skopeo when either
    falls below 10 GiB (a layer that unpacks to far more than its size), and the Build fails at
    `import`. What the killed skopeo left of the image goes with the failed Build, and
    containers/storage deletes a layer left incomplete when it next opens the store. skopeo and
    containers/storage check every blob against the manifest's digest, as for every pull, and
    apply the layers as root; nothing from the image runs. The archive and its output filesystem
    are deleted right after. The Safeguard check, the tool versions and a derived Image's
    comparison with the Base Build then run on the imported image as they run on the Host's own
    Builds; a rejected Build ends there, before any disk step.
  - **What runs in the second**: it has no network device at all (`--network none`), and the
    build network is neither checked nor started for it. The image the Host checked (from the
    Host's storage, not the first build VM's archive), bootc-image-builder and the fedora-bootc
    the Image is built on go in on its input disk under local names, the two pinned ones by
    their platform images as the Host's own disk step names the buildroot. It runs
    bootc-image-builder `--privileged --pull=never` with `label=type:unconfined_t` and the VM's
    container storage, `--type qcow2 --rootfs xfs --build-container` naming the fedora-bootc
    handed in and the same `config.toml` as the Host, and copies `disk.qcow2` into its output
    directory, within 2 hours. The Image's own `bootupctl` runs there, as root in a VM that can
    send nothing anywhere.
  - **The disk** (`agentbox/disk_take.py`):
    root reads the header of the `disk.qcow2` it handed out with `qemu-img info -f
    qcow2` (the format named, never guessed; 1 GiB of address space and 30 s of CPU) and refuses a
    qcow2 that names a backing file or an external data file, one that is encrypted, marked
    corrupt or larger than the disk cap of the Setting `system_disk_gib` (that plus 4 GiB), as
    a file or as a virtual size, a refusal that names the Setting. The rewrite starts only with room under
    `/var/lib/agentbox/images` for as much as the VM's file and 10 GiB besides. `qemu-img convert
    -f qcow2 -O qcow2` then writes a new qcow2 from it, opened through a `json:` filename with
    `"backing": null`. It parses what a VM wrote, so it runs as `agentbox-buildvm`, not root
    (`setpriv`), without network (`unshare --net`), with at most 4 GiB of address space, and may
    write a file no larger than the disk's virtual size and 1 GiB of metadata, nor than the room
    there less 10 GiB; root opens both files and hands them over as file descriptors, so that user
    needs no access to the directories they lie in. Root reads the new file's header as it read
    the VM's, and only then it moves to `images/<image>-<build>.qcow2` in one rename: the Build's
    disk is a file qemu-img wrote, with no backing file and no data file, holding the guest's
    blocks and no header field a VM chose. `"backing": null` keeps a backing file from being
    opened, but qemu-img still opens a data file the header names; the check refuses one, and
    nothing changes the read-only output in between. The disk and its output filesystem are
    deleted after it.
  - **The VM**: a transient domain (`virsh create`, never defined) from virt-install's
    `--print-xml`, destroyed on power-off, reboot and crash, with 8 GiB of memory, as many vCPUs
    as the Host has but at most 8, no balloon, no graphics, no console and no guest agent
    channel. Its disks are new, root's and `0600` when made (libvirt hands them to QEMU's user
    while the VM runs), and deleted after it, whatever happened: a copy of the checked image
    grown to 20 GiB, with no backing file (libvirt hands every file of a disk's chain to QEMU's
    user and leaves a backing file so), an empty sparse scratch disk of 40 GiB for its container
    storage, which the driver labels for SELinux as `/var/lib/containers` (`restorecon -R`), the
    input disk (one raw, read-only tar: `job.json`, the first's build context, the images) and the
    NoCloud seed (`cidata`, written with `xorrisofs`). The seed holds the installed Release's
    `vm/build-vm/user-data`, which creates no user, masks sshd and the guest agent, installs
    and upgrades nothing and powers the VM off when the driver `build-vm-run` (also from the
    seed) ends, also after a failure.
  - **What comes out**: its output directory is the root of a filesystem of its own, so what
    the VM writes there is bounded however fast it writes: an ext4 of the pass's cap and 2 GiB
    more, with one inode per MiB and a 64 MiB journal (almost the whole 2 GiB stays free, so a
    file up to its cap fits) in a sparse image file, made by root and loop-mounted
    `nosuid,nodev,noexec`; a build VM starts only with room for all of it and 10 GiB besides
    under `/var/lib/agentbox/build-vm`, checked before anything is written and again after
    each thing handed in. The caps follow the Setting `system_disk_gib` of the Build's run,
    read once at its start (and kept in its record): the first build VM's image archive at
    most `system_disk_gib` GiB (an image larger than its root filesystem cannot become a
    disk), the disk.qcow2 the second hands out at most that plus 4 GiB (/boot and qcow2
    metadata), as a file and as a virtual size (the Build's disk rewritten from it: at most its
    virtual size and 1 GiB of metadata, the rewrite's limit). At the default 30 GiB that is 42 GiB of room for the first build VM and
    46 GiB for the second.
    It is served over virtiofs by a virtiofsd Agent Box starts, not libvirt's, which runs as
    root: a transient unit of the service user `agentbox-buildvm`, whose socket systemd makes
    (`root`, the group that reads QEMU's files, `0660`) and hands over, in virtiofsd's own sandbox as the root of a user
    namespace that maps only `agentbox-buildvm`, every guest uid and gid squashed onto it, so
    every file a build VM writes is that user's on the Host. After the teardown the domain must
    be gone and virtiofsd's units inactive, else the Build fails and nothing of the output is
    taken. Then root takes the directory back, mounts the filesystem read-only and opens
    exactly `result.json` and `image.oci.tar` (the first build VM) or `disk.qcow2` (the second)
    in it, never through a link: regular files of `agentbox-buildvm` with one link, at most
    64 KiB, and the pass's cap. A failed VM's reason comes from `result.json`, as text. The
    filesystem is unmounted and deleted once the Host took the file, and after a failure. On
    a Fedora Host with SELinux the transient unit runs virtiofsd in the domain
    `agentbox_virtiofsd_t`, and `restorecon` labels the build VM's run directory
    `qemu_var_run_t`, both from the policy module of Agent Box's own
    ([The boundary of a VM](#the-boundary-of-a-vm)); a `restorecon` that fails stops the build
    VM where SELinux enforces and is only said where it is permissive.
  - **Its log**: the virtio-serial channel `org.agentbox.build-log` reaches the Build run line
    by line; each line, cleaned like any text from a VM (control characters out, at most
    4 KiB), goes with `vm: ` in front into the Build's journal, so `agentbox build-log`,
    `agentbox watch` and the Control Room show it, and podman's `STEP` lines there are the
    Build's progress. A VM that writes faster than the Host reads waits. Of 64 MiB of log per
    build VM, each line counting 64 bytes more (so empty lines count too), the rest is not
    kept: one note says so, its `STEP` lines still count.
  - **Limits**: the VM is destroyed and the Build fails when it writes no line within
    10 minutes of its start, runs longer than 4 hours (the first build VM) or 2 hours (the
    second) or leaves less than 10 GiB free under
    `/var/lib/agentbox/build-vm`. Its output directory is measured every 2 seconds through directory
    file descriptors, links not followed; more than 10,000 files and directories in it,
    directories deeper than 32, or a walk that cannot finish fail the Build as well. Stopping
    the Build destroys it and stops its virtiofsd before the Build is marked failed: the Build
    unit's `TimeoutStopSec` covers every wait of that teardown and a minute more, so systemd
    does not kill the run first. The next Build run removes whatever a killed run left. A Host
    without KVM (`build_vm_no_kvm`), with less than 8 GiB of memory available
    (`build_vm_memory`), with SELinux enabled but without the policy module `agentbox` in the
    loaded policy (`selinux_module_missing`, which the kernel tells from the module's context
    written to `/sys/fs/selinux/context`), or, for the first build VM, without the build network's rules loaded in
    the kernel (as `nft list chain` shows them), or one where libvirt refuses the VM, fails the
    Build with that reason, its code in the Build's Activity entry: it never falls back to the
    Host. A run with `build_vm` on that finds no checked image first runs the version check, as
    for a missing pin, and fails at the step `pins` (`build_vm_no_image`) when there is still
    none.
  - **The package count**: with `build_vm` on, the version check's daily count of Fedora package
    updates runs in a build VM of its own, never on the Host (on Ubuntu with the Setting
    off the count fails with `build_vm_required`, ADR 0031): online like the first build VM of
    a Build, with the Image's current Build handed in under its own name, it runs `dnf -q
    check-update` in a container from it as the Host would (no capabilities, `no-new-privileges`,
    a read-only root) and hands out what dnf wrote, `check-update.txt` (at most 1 MiB, in an
    output filesystem of 256 MiB), which the Host counts as it counts dnf's output on the Host;
    the VM's limit is 15 minutes. The count takes the Build run lock without waiting, so only
    one build VM runs at a time: while a Build runs, the count is unknown for that check. Every
    Build run holds the lock `build-wanted` shared while it waits for the run lock, taken before
    it blocks, and lets it go once it holds the run lock; the kernel drops it with a run stopped
    or killed while it waits, so no claim outlives its Build. While any Build run waits, the check
    starts no count (the rest are unknown for that check), and a count that sees one (between the
    steps of its preparation, every 2 seconds while skopeo hands in the image or the input disk
    is written, and while its VM runs) stops, ends its VM and leaves the count unknown, so a
    count holds up a Build for no longer than a step of seconds (copying the 0.6 GB image, a
    qemu-img, mkfs.ext4 or the seed) and its teardown. While the count holds the run lock it
    holds the lock `build-count` too, so the Maintenance window and the removal of a Recipe do
    not take it for a Build. The version check a Build run starts itself, holding the lock (a
    missing pin or build VM image), counts nothing and keeps the counts of the check before.
  - **The network** `agentbox-build` exists only while `build_vm` is on: a build VM's start
    defines and starts it when it is not there, and `regenerate` (also after `set-settings`)
    removes it while `build_vm` is off, but not while the run lock is held (a Build or a count may
    still use it; the next `regenerate` removes it). It is best effort: when libvirt fails there,
    `set-settings` and `regenerate` say so and fail nothing, and the next one tries again.
    With an active ufw, the Adapter opens the build network's DHCP and DNS on the bridge and
    lets ufw forward from it (`route allow`), noted like the home network's openings and taken
    back with the network; the build network's own chains still decide what a build VM reaches.
- What the Base image downloads, it downloads inside the Build container, where Fedora's
  packages, the npm tools and Orca are chosen, fetched and checked; no root process on the
  Host parses what the internet answers (#113). Orca comes from its GitHub release
  (`stablyai/orca`) through `vm/build/orca-release`, which the Containerfile copies in and
  runs: it asks GitHub's API for the releases and takes exactly `orca_version` of the Settings
  when that is set, else the highest version that is no draft and no prerelease and was
  published at least `package_min_age_days` ago (the npm tools' rule); it downloads that
  release's `orca-ide-<version>.x86_64.rpm` with curl over HTTPS only (redirects too), with
  time limits and at most 1 GiB, from a URL it builds from the version, and checks it against
  the SHA-256 GitHub lists for the asset (`digest`). `dnf` installs it with its dependencies to
  `/opt/Orca`, which in a bootc image lies under `/var` and so outside the Image's `/usr`; it is
  moved to `/usr/lib/orca`, where `agentbox-orca.service` starts it and `agentbox` reads its
  version. Orca's server (`orca serve`) runs on a Node runtime Orca pins and otherwise
  downloads at its first start: the RPM carries the pin
  (inlined in its server launcher `resources/orcad-template/orcad.js`: the Node version, the
  archive and its SHA-256, the SHA-256 and size of `bin/node`; `bin/node`'s SHA-256 again in
  `resources/orcad-template/targets/linux-x64-glibc/.runtime-node`), and the same script
  downloads that archive from `nodejs.org`, as Orca would, checks it against the pin and puts
  the checked `bin/node` into `/usr/lib/agentbox/orca-runtimes/node-<SHA-256>/`, from where
  `guest-setup` copies it into the agent's home at boot (where Orca looks for it). Any
  failure, a missing asset, a checksum that does not match, an answer that cannot be read,
  fails the Build. A Host from before keeps its `/etc/agentbox/build.conf` (Orca's Node
  runtime from the owner's home, `ORCA_RUNTIMES`); nothing reads it any more.
- Playwright comes the same way (#162): the npm package `playwright` at the newest version at
  least `package_min_age_days` old (npm `--before`), or exactly `playwright_version` of the
  Settings when that is set (npm `--before` takes it only when it is that old too, as npm in
  the VM would for the project's `@playwright/test`), then `playwright install chromium firefox`
  downloads Chromium, its headless shell, Firefox and Playwright's FFmpeg into
  `/usr/lib/ms-playwright`, checked as Playwright checks them (HTTPS from Playwright's CDN, the
  size the server announces); WebKit is not included. Their libraries are Fedora packages,
  mapped from Playwright's own lists (its `install-deps` knows only apt), with
  `install_weak_deps=False`. `vm/build/playwright-check` then starts Chromium's headless shell,
  Chromium and Firefox headless and reads a page back from each, after Playwright's own check
  of the libraries they need; any failure fails the Build. The browsers are part of the Image
  under `/usr`, read-only in the VM, and every service (systemd's `DefaultEnvironment`) and
  login (`/etc/environment`) has `PLAYWRIGHT_BROWSERS_PATH=/usr/lib/ms-playwright`
  and `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1`. Playwright's CDN is not on the Allowlist, so a VM
  downloads no other browser builds: a project uses the `@playwright/test` version of its
  Build, which the Build records with the other tools' versions.
- The image-wide variables (`PATH`, `RUSTUP_HOME`, `JAVA_HOME`, `PLAYWRIGHT_BROWSERS_PATH`,
  `DOCKER_HOST`, the package minimum age for uv and pnpm, `ENABLE_CLAUDEAI_MCP_SERVERS`, ...)
  live in one place, systemd's `DefaultEnvironment`: `vm/files/usr/lib/systemd/system.conf.d/agentbox.conf`
  and the `agentbox-packages.conf` that `package-safeguards` writes. Every service has them,
  `orca serve`, the agents and the terminals it starts among them. sshd builds a fresh
  environment for each login. For `ssh <vm> 'cmd'` Fedora's bash reads `/etc/bashrc`, which runs
  `/etc/profile.d/*.sh`, so the VM's own values (VM variables, secrets, the Claude placeholder
  from `/run/agentbox/agent-env`) arrive through `agentbox.sh` as in a login shell; the image-wide
  variables are in no profile script, so the Build
  writes the merged `DefaultEnvironment`, read as systemd reads it, into `/etc/environment`
  (`vm/build/login-environment`, after `package-safeguards`), which PAM's `pam_env` gives every
  login, SSH sessions and commands included. A value `pam_env` would read differently (empty,
  with a quote, backslash, `#`, `$` or control character, or surrounding blanks) fails the Build.
  `/etc/profile.d/agentbox.sh` sets only what differs by shell: `DOCKER_HOST`, the agent's Podman
  only for the agent, and `ENABLE_CLAUDEAI_MCP_SERVERS` again for shells whose environment was
  rebuilt. A derived Image keeps `/etc/environment` as the Base Build has it; it can give logins
  more variables in `/etc/security/pam_env.conf`.
- The safeguard check (`agentbox/safeguards.py`) mounts the built image (`podman image mount`)
  and reads files; nothing from the Image runs, and links are resolved inside the Image. It
  parses regular files only; a file it verifies that is larger than 1 MiB fails the check. It
  verifies npm's global configuration (`ignore-scripts=true`, `min-release-age`, npm 12 or
  later), the minimum age for uv (`uv.toml` and `UV_EXCLUDE_NEWER`), pnpm and Bun, the Git
  hooks path and `pre-push` hook, the resolver (`guest-setup`'s nameserver line, `dns=none`,
  no `DNS=` or `FallbackDNS=` for systemd-resolved), no proxy variable or option in systemd's
  `DefaultEnvironment`, four of the guest-agent wrappers (`agentbox-journal`,
  `agentbox-devices`; `agentbox-inbox` must drop to the agent and unpack with the `data`
  filter, `agentbox-container-images` must drop to the agent and remove only with
  `podman rmi`, never by force and never a container or volume), that Claude Code fetches no
  claude.ai connectors (`ENABLE_CLAUDEAI_MCP_SERVERS=false`
  in systemd's `DefaultEnvironment`, which reaches `orca serve`, the agents and terminals it
  starts, and exported last by `/etc/profile.d/agentbox.sh` for shells; see Credentials for
  why), and that the merged `DefaultEnvironment` sets no variable that switches a Safeguard
  off. It reads sshd's configuration from its files as sshd reads them, never by running
  `sshd -T` from the Image: the main file with each `Include` where it stands, its files in
  name order, the first value of a keyword winning and `AllowUsers` and `HostKey` adding up.
  Only files in `/etc` and `/usr`, where the agent cannot write at runtime, count: an
  `Include` or a link that leads elsewhere fails the check, and so does a `Match` block. The
  values must be: no password or keyboard-interactive login, `publickey` only, no root login,
  `AllowUsers agent`, the key file and every host key in the root-owned `/run/agentbox/ssh`
  (never `~/.ssh`), no `AuthorizedKeysCommand` or `TrustedUserCAKeys`, `AllowTcpForwarding
  local`, no agent, X11, stream-local or tunnel forwarding, no `GatewayPorts`, no
  `PermitUserEnvironment`, `UsePAM yes` (PAM gives logins the image-wide variables). sshd must not start by itself: `sshd.service` and `sshd.socket` must
  not be enabled, the presets must disable both (systemd applies them again at a VM's first
  boot), and `sshd@.service` and `systemd-ssh-generator` must stay masked. `/etc/sysconfig/sshd`
  must add no `OPTIONS` to sshd's command line. Like the rest of the check, this catches
  mistakes and convenient edits, not an Image made to get past it
  ([ADR 0019](docs/adr/0019-the-host-and-what-its-owner-writes-are-trusted.md)). A derived
  Image must also be built on the Base Build's layers, keep every Safeguard file, the Git
  hooks and the guest-agent wrappers identical to the Base Build's manifest, and add or
  change files where environment or configuration is read (Claude Code's managed
  settings in `/etc/claude-code` among them, read as decoded JSON like Claude Code reads
  them; one that does not parse fails) only without mentioning a Safeguard. A failed check
  discards the Build.
- A VM variable (see VMs) is set at runtime and never passes through this check, and
  `/run/agentbox/env` overrides systemd's `DefaultEnvironment` for `orca serve`. So the Host
  checks every name when it is set: it refuses names the check's own patterns know apart from
  proxy names (the variables that switch a Safeguard off and anything mentioning one, in
  either case:
  `GIT_CONFIG*`, `UV_NO_CONFIG`, `*IGNORE_SCRIPTS`, `*RELEASE_AGE`, `UV_EXCLUDE_NEWER`,
  `*HOOKS_PATH`, `*CLAUDEAI*`), what those patterns miss, also in either case
  (`npm_config_before`, which takes npm around the minimum release age), what Agent Box sets
  for the VM or every process reads first (`PATH`, `HOME`, `XDG_RUNTIME_DIR`, `LD_*`, `NODE_OPTIONS`, `BASH_ENV`,
  `ENV`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `AGENTBOX_*`, `ORCA_PORT`, `PAIRING_ADDRESS`) and every
  variable of the Image's `DefaultEnvironment`, held to those files by a test. Neither may a
  VM variable be one bash sets itself (its readonly variables `SHELLOPTS`, `BASHOPTS`, `UID`,
  `EUID`, `PPID`, `BASH_VERSINFO`, on which `export` fails in every login shell, `GROUPS`, and `IFS`, which
  would change the word splitting of every login-shell script after it). Broad prefixes
  such as `npm_config_*` or `UV_*` stay allowed: only what a Safeguard or Agent Box itself
  reads is blocked. Proxy variables and options (`HTTPS_PROXY`, `NO_PROXY`,
  `npm_config_proxy`, Java's proxy properties in `JAVA_TOOL_OPTIONS`, ...) stay allowed too,
  although the check refuses them in an Image: the VM reaches nothing but the Host (see
  Network), so a proxy variable switches no Safeguard off.
- Anything failing (the Release's files, podman, the check, the disk) leaves the previous
  Build current, deletes what the Build made and records `build.failed` or `build.rejected` in
  Activity with the reason; `build.ok` records a new current Build. The Build's log stays in
  the journal.
- A VM's record names its Image and an optional Build pin; `agentbox set-image` changes them
  and Reset reads them, so a change applies at the next Reset. After each Build the newest
  `builds_kept` Builds of the Image stay, and every Build that is current, a System disk's
  backing file or a VM's pin; nothing is deleted while a System disk cannot be read. Reset
  and pruning hold one lock, so a Build never goes between choosing it and creating a disk
  on it. Only the Base image's current container image is kept in podman's storage.
- Builds of the former `vm/build-disk.sh` (`base-YYYYMMDD-HHMM.qcow2` and `base.qcow2`) fit
  this layout and count as Builds of the Base image; nothing is moved, System disks keep
  their backing files. Derived Images need a Base Build made by `agentbox build`.
- Every Build records the versions of its tools (`agentbox/versions.py`), read like the
  Safeguards from the mounted filesystem, never by running anything from it: Orca's from the
  `package.json` in `/usr/lib/orca/resources/app.asar` (installed from its release), Claude
  Code's, codex's, opencode's and Playwright's from their `package.json` under
  `/usr/lib/node_modules`, and the Fedora release from `os-release`. What cannot be read is
  unknown and fails nothing; Builds made before recorded only the agents.
- What a new Build would bring is checked once a day on the Host, in two parts, so that
  nothing from the internet is parsed as root. The Maintenance window (daily, see Maintenance
  window; and `regenerate` at once when one of its services changed) starts
  `agentbox-versions.service` (generated by `regenerate`), which first pulls in
  `agentbox-versions-fetch.service`:
  - The fetch, `agentbox fetch-versions`, runs as the service user `agentbox-feeds` with no
    capabilities, a read-only system, no `/home`, and `/etc/agentbox`, the VMs' and Builds'
    directories, libvirt's and podman's state made inaccessible; it gets
    `package_min_age_days` from its unit and writes only its StateDirectory,
    `/var/lib/agentbox/available/available.json` and the download of the build VMs' image in
    `available/build-vm/`. For each npm tool it reads the package's
    full metadata from the registry (`registry.npmjs.org`, through `curl -q`, HTTPS only, at
    most 64 MiB) and picks what npm `--before` would: the `latest` tag when it is at least
    `package_min_age_days` old, else the newest such release, deprecated ones last. For Orca
    it asks GitHub's API for Orca's releases (`api.github.com`) and picks by the rule of
    `vm/build/orca-release` (the tests hold the two to the same choice), only a release whose
    x86_64 RPM GitHub lists with a SHA-256; nothing is downloaded. For Playwright with
    `playwright_version` set it takes exactly that version, if the registry has it and it is
    at least `package_min_age_days` old. Like the minimum age it gets `orca_version` and
    `playwright_version` from its unit; it records the pins it used. For fedora-bootc and
    bootc-image-builder it asks quay.io's API for the tag's history
    (`quay.io/api/v1/repository/<repository>/tag/?specificTag=<tag>`, in pages of 100) and
    picks the digest by the rule under Pinned digests, by the entries' own times in whatever
    order they come. It reads page after page until one covers the time asked for, and at most
    five; a longer history is an error that says how many entries were read, and the pin stays.
    Nothing is pulled here. For the build VMs' image it reads Fedora's list of its releases
    (`https://fedoraproject.org/releases.json`) for the one `Cloud_Base` `x86_64` entry of the
    release whose link is a Generic `.qcow2` directly in that release's
    `Cloud/x86_64/images/` directory, and, when the image's name differs from the image in use
    (root's `build-vm/image.json`, which its unit binds read-only), downloads the image and that
    directory's `Fedora-Cloud-<release>-<compose>-x86_64-CHECKSUM` with `curl -q` over HTTPS
    only, redirects too, the image at most 2 GiB in at most 40 minutes. It checks the download
    against the SHA-256 and size releases.json lists, which catches a broken download, not a
    changed one: releases.json is not signed. Once the image is in use, it deletes its download.
    It writes its file before the image and again after it, so an image download that fails,
    or that the unit's time limit of one hour ends, costs only the image's answer.
  - The root part, `agentbox check-versions`, reads that file as untrusted input: never
    through a link, a regular file of at most 64 KiB, JSON of the expected shape, written in
    the last three days; every version and the pins of Orca and Playwright are checked again
    against the patterns the Builds use and an error must be one the fetch reports; a digest
    must be `sha256:` and 64 hex digits, the time its tag moved to it no later than the fetch,
    and bootc-image-builder's at least `package_min_age_days` before it, by root's own Settings,
    never the file's. That time is the fetch's claim, which root cannot verify; the repository
    is root's own, the pull checks the content against the digest, and a fedora-bootc of
    another release than its tag's is not pinned. Anything
    else is unknown (so is Orca in a file or `versions.json` from before #113, which named the Host's `/opt/Orca` and
    the newest release instead). It pulls and pins the digests (Pinned digests above), without
    a lock a Build waits for: a Build reads the pins once at its start. It checks the build VMs'
    image the fetch downloaded (The build VMs' image above), only one whose name is that of the
    release's image, and reads the fetch's files through directories it opens one by one from
    `/var/lib/agentbox`, none through a link, regular files only, the CHECKSUM at most 64 KiB
    and the image at most 2 GiB; it takes the signed text only from gpgv's exit 0 with one
    signature, a `VALIDSIG` and none of `BADSIG`, `ERRSIG`, `EXPSIG`, `EXPKEYSIG`, `REVKEYSIG`
    and `ERROR`, since gpgv writes the text of a bad signature too and exits 0 for one by an
    expired or revoked key, and hashes the image while it copies it, so what it compares is
    what it keeps. gpgv runs without any network, in a network namespace of its own that root
    enters with `unshare --net` before `setpriv` drops to `agentbox-gpgv`, and with at most
    512 MiB of address space, four processes of its user, files of 1 MiB and 30 s of CPU,
    ended after a minute. A failure of the Host's own once the checks passed (a full disk, a
    record it cannot write) fails only the image's answer; the rest of the check is written. Which compose of the release the image is
    (`1.7` in `Fedora-Cloud-Base-Generic-44-1.7.x86_64.qcow2`) comes from the fetch and is
    checked only against the name's pattern: a fetch that was taken over could offer an older
    compose of the same release signed with the same key (its Beta's, say), and root would take
    it like the released one. It adds, for each Image
    whose current Build's container image is kept (the Base image), the Fedora package updates
    counted with `dnf check-update` in a container from that Build: with `build_vm` on in a
    build VM of its own ([Images and Builds](#images-and-builds), "The package count"), which
    takes the Build run lock without waiting and gives way to a Build; with it off on the Host
    (podman, out to the Fedora mirrors), named `agentbox-check-<image>`, with no capabilities,
    `no-new-privileges` and a read-only root, and ended after five minutes. It alone writes
    `/var/lib/agentbox/versions.json`, in one rename. The count on the Host takes no lock a
    Build waits for: a Build removes container images with `podman rmi --force`, which ends a
    count still running from one, and that count is then unknown. Checks run one at a time.
  Whatever fails stays unknown (`null`), is said once on stderr and never blocks a Build or a
  Reset; the check records no Activity of its own, only the start of an automatic update
  (below).
- An **Update** brings new versions to VMs: a Build of one Image and, once it is the Image's
  current Build, a Reset of the VMs the owner picked onto it (`agentbox build <image> --reset
  <vm>...`, `POST /api/v1/builds` with `reset`, the Update button of an Image in the Control
  Room, whose confirmation says that sessions in those VMs end and their Data disks stay).
  `build` accepts only VMs that use the Image without a Build pin (their Reset would not bring
  the new Build) and names them in the request file next to the actor; the Build's unit
  resets them after the Build, outside the run lock (`lifecycle.reset_as_found`): under each
  VM's lifecycle lock it reads whether the VM runs, resets it onto the Image's current Build
  at that moment (normally the new one; the entry names the Build used), and starts it again
  if it ran. A Reset that fails or is stopped before the System disk is touched starts a VM
  that ran again on its old disk; otherwise the entry says whether the VM runs or stays off.
  Each Reset, done, failed or never begun, is an Activity entry `reset.update` with the actor
  who asked; a failed Build resets nothing and says so for each VM, and so does a unit stopped
  during the Resets for those not reset yet. A VM that changed its Image or got a pin meanwhile is left alone. There
  is no update inside a running VM: the next Reset would undo it, and it would bypass the
  Safeguard check of the Build.
- An **update of every Image** (#114) runs as `agentbox-build@update.service` (`build-run
  update`, the template of the Builds, so its Builds have their log and live progress like
  any other). Under the run lock it decides which Images to build (`images.update_images`):
  those whose `update` is true and that the installed Release or an active Recipe defines; when the Base image is
  one of them, every Image, built on the new Base Build as `build --all` does. Deciding under
  the lock means a Build that ran while it waited counts: what it brought is not built again,
  and with nothing left it builds nothing (`build.unneeded`). Its Builds are recorded with the
  reason `update`. Two things start it:
  - **Automatic updates** (`auto_update` of the Settings, on by default): after the daily
    check, `check-versions` starts it at once when an Image has an update, with the request
    file of a Build (actor `timer`, nothing to reset), and records `build.automatic` with the
    reason `update` and what would change. It never waits: while the run lock is held (a
    Build runs) or the update's unit runs, it does not start one and the next check tries
    again (recorded as `build.skipped`, reason `update`; an active `agentbox-build@` unit counts as busy, even before it holds the lock), so Builds never run two at once and the check is never held up. Changing `orca_version`, `playwright_version` or `package_min_age_days` re-runs the check via `regenerate`, so with `auto_update` an update can start at that time of day (Resets still only in the Maintenance window). The Reset
    check of the Maintenance window, which begins only once those Builds have finished, then also resets each VM whose Image has a newer current Build than the Build its
    System disk came from (`images.behind`; read from the disk's backing file under the VM's
    lifecycle lock; a VM pinned to a Build, or whose disk came from another Image, is left
    alone), with the rules and the Activity entries of the Reset by age: only when idle, else
    postponed to the next night (`reset.postponed` with why); a done one is
    `reset.automatic` with the reason `update`, both name the new Build. `describe` marks
    such a VM `reset_due`. With `auto_update` off, the check only checks and the Reset check
    goes by age alone, as before.
  - **Update now** (`agentbox update-now [--reset <vm>]...`, `POST /api/v1/updates`, the
    Update now button of the System page with the confirmation of an Update): the request
    file names the actor, the VMs and the Image each used when picked (any Image, no Build
    pin), and that the versions are checked first: the unit starts the fetch's unit
    (`systemctl start agentbox-versions-fetch.service`, which waits for it; the fetch runs as
    `agentbox-feeds` as every day) and then runs the root part itself, which starts no
    automatic update. Then the Builds under the run lock as above, and when every Build
    succeeded, the Resets of the VMs picked onto the current Build of their Image, as the
    Resets of an Update (`reset.update`, `lifecycle.reset_as_found`, outside the run lock; a
    VM that changed its Image or got a pin meanwhile is left alone). A failed Build, or an
    update stopped before the Resets, resets nothing and says so for each VM.
  `agentbox images` (`updating`) says while that unit runs, also while it still checks; the
  Control Room also follows the unit in the `services` event and reloads the Images when it
  ends. An Image cannot be named `all` or `update`.
- `agentbox images` and `GET /api/v1/images` show both: each Build's `tools` and the tools a new
  Build would change (`updates`: an npm tool with a newer version, Orca with another one,
  which a pinned `orca_version` may make an older one, Playwright with another one while
  `playwright_version` pins it, so never one beyond the pin; a pinned digest another than the
  Build's is none), each Build's `fedora_bootc_digest` and `builder_digest`, per Image the package updates of
  its current Build and whether a new Build would bring anything (`update`), and what the
  check found (`available`, with the pins of the Settings; Orca or Playwright there is unknown
  while the last check took it with another pin, until the check a changed pin starts; and
  `available.digests`, the pinned digests the next Build uses, with the time each tag moved to
  it). The
  Control Room shows them on the System page for each Image's current Build, and on a VM's
  page for the Build its System disk came from.
- The Control Room reads `GET /api/v1/images` and a Build's log with `GET
  /api/v1/images/<image>/log?after_cursor=`. It shows the installed Release the next Build takes
  and, for each Build, the Release it came from; Builds made before ADR 0010 have no Release in
  their record and show the commit of `main` they came from instead. While a Build runs,
  `agentbox watch` follows its unit's journal and the Build records and the stream carries
  `build` (status and step) and `build-log` (new lines) events; the log endpoint fills gaps.
  In the step `build` a Build's record also holds podman's latest `STEP n/m: <command>` line
  (`progress`, cleaned and redacted as the log is), which the Control Room shows as a bar and
  the command under it.
- Each Image's definition (#67): `agentbox images` names its Containerfile (`containerfile`,
  the path in the repository) and links it on GitHub at what its current Build came from
  (`containerfile_url`: the tag `v<release>` of the Build's Release, or the commit and
  repository a record from before ADR 0010 names; none for a checkout's `0.0.0` or when neither
  is recorded), and names the repository the Releases come from (`version.REPOSITORY`).
  `agentbox containerfile <image>` (`GET /api/v1/images/<image>/containerfile`) reads the
  Containerfile of the installed Release, which the next Build takes: a regular file under
  `VM_SOURCE`, never through a link, at most 64 KiB, returned as text without control
  characters and with anything that looks like a token or key hidden. The Control Room links
  both, shows the text on request and says when the current Build came from another Release.
  Nothing is fetched from GitHub for either, and no token is involved; the text has its own
  endpoint so that `GET /api/v1/images`, read on every Build event, stays small. For a Recipe,
  `recipe` is true, `in_release` false, `containerfile` names the current tar and
  `containerfile_url` null, and `agentbox containerfile` reads the text from that checked tar.

### Control Room
A small Python standard-library service running as an unprivileged user, `agentbox-web`, with
no capabilities and `NoNewPrivileges`; every action is one call of `agentbox <command> …` with
fixed arguments, the command first, naming the browser's device (from its User-Agent) and
address as the actor right after it, which the backend hands to the **command helper**
([ADR 0029](docs/adr/0029-the-control-room-runs-agentbox-through-a-command-helper.md)). The helper is a root service,
`agentbox-command.service`, started by `agentbox-command.socket` on the Unix socket
`/run/agentbox-command/socket` (`root:agentbox-web`, mode `0660`, in a directory only root may
write). The backend refuses a socket node, a directory or a server that is not root's
(`helper_unavailable`). The helper serves only `agentbox-web`'s UID, which it reads with
`SO_PEERCRED` (`peer_refused` for any other), takes one request per connection, at most 64 KiB
of JSON within 5 s, runs `/usr/bin/agentbox` with exactly that argv and an environment of its
own that names `agentbox-web` in `SUDO_USER`, `SUDO_UID` and `SUDO_GID`, and passes its output
and exit code back. The commands the Control Room may run are declared beside their handlers in
`agentbox/`; tests hold that set equal to the commands the backend runs and to the helper's own
list, which does not import the CLI. The helper runs `agentbox` only with one of these commands
as the first argument and never with `--force` (`control_room_refused`). It matches argv element
by element, so a first argument such as `start setup` is no command of its list, and agentbox
knows no such command either. Run by the helper for `agentbox-web`, agentbox itself also runs
only these commands, and refuses every other command, `--force` and the options and arguments a
command keeps for the CLI at the Host (of `add-ssh-key` everything but the VM, `--name` and
`--from`: the key comes on stdin) before anything runs (`control_room_refused`). So even a
taken-over backend cannot run `setup`, `import` or `regenerate`, read a file on the Host through
`add-ssh-key`, or lift strong Signals, and agentbox's own check holds should the helper's ever be
got around. This holds until the Control Room uploads Recipes: a Recipe can then reach root on
the Host through its Build ([The Host](#the-host),
[ADR 0019](docs/adr/0019-the-host-and-what-its-owner-writes-are-trusted.md)). HTTPS with a
self-signed certificate, a password with scrypt, sessions in
memory, a login brake after five failures, CSRF protection via a custom header and
`SameSite=Strict`. Sign-ins (successful, failed, refused by the brake) and sign-outs are
Activity entries with address and device. Pairing codes, tokens
and passwords never appear in logs.

The command helper limits what it runs at once: 16 commands, of them at most 4 that change
something and, apart from those, 2 `watch` streams, and 16 connections that have not yet sent
their request; past a cap it answers `helper_busy`. A command's stdout is passed on up to
16 MiB: past it the rest is dropped and the answer is `output_too_large` with the command's
exit code, once the command has finished. Of stderr it keeps the first 16 KiB and the last
48 KiB, so agentbox's `--json` failure in its last lines still reaches the backend. A read-only
command other than `watch` is killed after 130 s (`command_timeout`), after the backend has
answered its own `504 timeout` at 120 s; a command that changes something has no ceiling, since
a kill halfway through a `create` would leave half a VM. A command whose client goes away or
stops reading finishes, its further output dropped; `watch` is killed with its process group.
Commands that change something write their output into unlinked files in
`/var/lib/agentbox/command-output`, which the helper truncates past the cap (an earlier helper's
commands' files after a restart nobody truncates), and read stdin from
a memfd; every command's temporary files go to `/var/lib/agentbox/command-tmp` (`TMPDIR`), since
the helper's private `/tmp` goes when it stops. So such a command outlives a restart of the
helper: an update restarts `agentbox-command.service` (`KillMode=process`), never its socket.
The new helper does not count what an earlier one started. A connection that ends without an
answer is `helper_no_answer`: the command may have happened or may still be running.

The helper logs every command's start with its PID, its end, and every refusal with its code.
A command that hangs shows in `journalctl -u agentbox-command` as started and not ended, and
among the processes `systemctl status agentbox-command` lists. Root ends it with
`kill -- -<pgid>`, where the process group is the command's PID (every command runs in a session
of its own), then `kill -KILL -- -<pgid>` if it is still there after a few seconds, and cleans up
what it left as after any interrupted command. A helper that fails more than 5 times in 10 s
stays down with its socket (systemd's start limit), and the backend answers
`helper_unavailable`; root runs `systemctl reset-failed agentbox-command.socket
agentbox-command.service` and `systemctl start agentbox-command.socket`. A helper that crashes
that often has a fault to fix, not one to restart around.

Besides the password, a **sign-in link** signs a browser in. `agentbox sign-in-link` runs only
for root and the members of `libvirt`, who control every VM anyway; the Control Room cannot run
it. It prints a link to the Control Room's address for the Host setup's mode, in Network mode
the bind address, with a random token in its fragment (`/sign-in#link=<token>`), never in a
query string, so the token reaches no server log. The token is valid once and for two minutes.
The Host keeps only its SHA-256: one file per link, named by the hash and holding the expiry, in
`/run/agentbox-sign-in-links`, a directory of `agentbox-web` and the group `libvirt` with mode
1730 (the members of `libvirt` can add a file but not list them, and remove or replace only their own; nobody else reaches them), made
by the package at every boot. Activity records the link's creation with the Host user, never the
token. A link is shown only once that entry is recorded: whom the journal refuses (a member of
`libvirt` not yet in `agentbox-journal`, until `agentbox setup` and a new login) gets an error
and no link. The sign-in page takes the token out of the address and sends it once in the body of
`POST /api/v1/session`; the backend removes the link's file before the link counts, so of two
uses at most one signs in, and refuses a used, expired or unknown token like a wrong password:
after a second, counted towards the brake, recorded in Activity with address and device. A link
that works gives an ordinary session, as long as `session_hours` of the Settings.

The backend reads the Host setup (address and port) and the Settings with agentbox's own
readers and never guesses past a file they refuse. It does not start with one (one line
`agentbox-web: Host setup <path>: <reason>` or `agentbox-web: Settings <path>: <reason>`), and
a request that finds the Settings refused while it runs (a sign-in, `GET /session`) is answered
`503 settings_unreadable`, the reason logged, and then the backend ends. Either way it exits
with status 78 (`EX_CONFIG`), which `agentbox-web.service` does not restart
(`RestartPreventExitStatus=78`): the unit stays failed, with the reason in its journal, until
the file is fixed and the service started again. A missing `settings.json` is the defaults.

Host readings come without privileges, every five seconds, from the kernel and `nvidia-smi`
(`web/agentbox-readings`): CPU load (`/proc/stat`, `/proc/loadavg`), CPU temperature (hwmon
`k10temp`, `zenpower` or `coretemp`), memory and swap (`/proc/meminfo`), swap activity (`pswpin` and `pswpout` in
`/proc/vmstat`, MiB/s between two samples, `pending` on the first), GPU temperature,
load, memory and power (`nvidia-smi`), NVMe temperatures (hwmon `nvme`), and memory per VM
(resident memory of the VM's QEMU process, the number `virsh dommemstat` reports). CPU power
comes from the powercap energy counter, which current kernels let only root read; like any
reading that cannot be read, it is reported as unavailable, never estimated. The backend
keeps 30 minutes of history and marks readings at or above a threshold (built-in defaults
until Settings make them configurable). `GET /api/v1/host` returns readings, thresholds and
history.

`GET /api/v1/events` is the backend's single Server-Sent Events stream.
Every connection starts with a `hello` event (`resumed`: whether the events missed since the
browser's `Last-Event-ID` follow) and, when not resumed, the latest state: `host` (readings),
`version` (the installed UI), `watch` (whether the root helper runs), `state` (every VM),
`host-reboot` and `services`. Events after that carry ids `<stream>-<n>`, where the stream
part changes on every restart of the backend. The last 256 events can be replayed after a
reconnect; a client that falls further behind is disconnected and starts fresh. An idle
stream gets a comment every 15 s, a stream ends with its session, and at most eight streams
run at once.

Everything the unprivileged backend cannot see comes from one root helper, `agentbox watch`,
which the backend starts once through the command helper for all clients and starts again when it ends (1 s
to 60 s apart). It writes one JSON line per event, and changes nothing but what it learns
about a VM's answers (the VM's wakes file) and the Paired devices it saw last, and records
Activity only for a VM it finds not responding and for a device that paired with a VM's Orca or
is gone (see Activity): VM objects
(`agentbox describe --json`: state, agents, whether the VM answers and its failed wakes,
System disk and its Build, Image and pin, SSH access, devices on the Orca port and the SSH
port from the `agentbox-gui-<vm>@` and `agentbox-ssh-<vm>@` instances, by address and kind)
when one changes, polled every 3 s (agents and whether Orca
answers every 15 s) rather than taken from libvirt's events, because most of the object is
not libvirt's; Activity, Alerts, held destinations and GitHub tokens from following the journald namespace
`agentbox`; Build records and the build unit's journal; the Host's agentbox units; and
whether updates need a reboot (every six hours: `dnf -q --disablerepo=* needs-restarting` on Fedora,
`/var/run/reboot-required` and its `.pkgs` on Ubuntu). It cleans
entries like `agentbox activity` does and passes every string through the token, key and
Pairing-code patterns once more. It ends when the backend closes its stdin. The backend
turns Alerts, held destinations (once a minute per VM and destination, however often
the VM tries again, and at most three a minute per VM), refused GitHub tokens, failed or rejected Builds, a needed reboot and
temperatures reaching their threshold into `notification` events (kind, severity, VM, short
English text); which of them a browser shows is its own choice.

The API `/api/v1/...` serves the UI (reference:
[docs/control-room-api.md](docs/control-room-api.md)); any other path under `/api/` is not
found. Each request is at most one `agentbox` call; errors come as
`{"error": {"code", "message", "detail"}}` with a stable code, an English message and
agentbox's own text only as detail. agentbox names the code where the failure arises and,
called with `--json`, writes it as a JSON object on stderr; the backend maps it to the HTTP
status with a table, never by the wording, and only the UI translates
([ADR 0012](docs/adr/0012-the-server-speaks-english-with-stable-codes.md)). The UI is a static
Nuxt build ([ADR 0003](docs/adr/0003-no-node-on-the-host.md)) of the source in `web/ui/` (developed and
tested with Vitest in a VM, [web/ui/README.md](web/ui/README.md)), generated into `web/ui/dist/`.
That build is not committed: CI builds it from the lockfile, for the tests of every pull
request and as an artifact only for a Release
([ADR 0011](docs/adr/0011-the-control-room-ui-is-built-in-ci.md)). The RPM ships it in
`/usr/share/agentbox/web/ui/`. The backend serves it with the SPA fallback to `index.html`, long
caching for the hashed files under `/_nuxt/` and `/_fonts/`, and a Content-Security-Policy
of `'self'` plus the sha256 hashes of the inline scripts and styles of that `index.html`,
computed when it is loaded; a changed `index.html` is a new version, sent to open pages as a
`version` event. Without an installed build every page answers `503` with a short note that
the UI is not installed; the API keeps working. The backend also serves the Activity timeline
(`GET /api/v1/activity` with the filters of `agentbox activity`) and credentials:
`PUT /api/v1/vms/<vm>/claude-token`, `PUT /api/v1/github-app` (App ID and private key: adds the
App or replaces its key), `GET /api/v1/github-app` (every App's installations and missing
GitHub owners) and `GET /api/v1/vms/<vm>/github-tokens`. Tokens and keys travel only in the
request body and on to `agentbox` on stdin. Images and Builds: `GET /api/v1/images`,
`GET /api/v1/images/<image>/log`, `POST /api/v1/builds` and `PUT /api/v1/vms/<vm>/image`.

### Maintenance window
The Host's daily maintenance runs at one time of day, `maintenance_time` of the Settings
(`agentbox/maintenance.py`, #49). `agentbox-maintenance.timer` (generated by `regenerate`,
`OnCalendar=*-*-* <maintenance_time>`) starts `agentbox-maintenance.service`, which runs
`agentbox --actor=timer maintenance`: four steps one after another, each only once the one
before it has finished, in this order: the Feeds (`systemctl start agentbox-feeds.service`, as
`agentbox-feeds`), the version check (`agentbox-versions.service`, see Images and Builds), on
`rebuild_day` the weekly Build of every Image (`agentbox-build@all`), and the Reset check
(`lifecycle.reset_check`, the rules of Reset by age and of automatic updates, only when idle).
After the version check and after the rebuild the window waits until no Build runs or is about
to: the run lock is free, no unit of a Build is active and no request file waits for its unit
(`images.building`). So the Reset check begins only after every Build started in the same window
has finished, and a failed Build, which never becomes the current one, moves no VM. A step that
fails is recorded in Activity (`maintenance.<step>`, actor `timer`, outcome `failed`) and the
window goes on with the next step; a step whose Builds failed counts as failed, and every step
that ran is recorded, so the timeline shows the window's order: an entry is written when its
step ends, so the Builds' own entries (`build.*`) come before `maintenance.versions` and
`maintenance.rebuild` (the weekly rebuild has no start entry), and the Resets' (`reset.*`)
before `maintenance.reset-check`; `maintenance.feeds` comes first. The wait after the version
check and after the rebuild comes also when that step failed, since it may have started a Build
before it failed. Which Builds are the step's: those of its unit (`agentbox-build@update` for the
version check, `agentbox-build@all` for the rebuild) begun since the step began whose request
the window's side made (actor `timer` for the version check's automatic update, the window's own
actor for the rebuild; the Build record keeps the actor of its request), so an owner's Update now
that fails while the window waits does not fail the step; and a run of that unit since the step
began that failed before it began any Build (systemd's `Result`, no Build record) fails the step
too (`images.failed_since`, `images.unit_failed_since`). What this cannot tell apart: a run of
the unit by someone else that fails before it begins a Build while the window waits counts as
the window's, and an owner's "check now" (`agentbox-versions.service`, actor `timer` as well)
whose automatic update runs during the window's version check counts as the window's update.
The timer is `Persistent`: a window missed while the Host was off runs once after boot, not
once per missed day. The weekly rebuild is caught up: when the window of a `rebuild_day` did
not start it (the Host was off, or the Build could not start), the next window starts it,
once, whatever day that is, and the one after that waits for the next `rebuild_day`. A day
that only became `rebuild_day` by a change of the setting is no missed one: `set-settings`
records the date of a change of `rebuild_day`, and a past `rebuild_day` counts as missed only
when it lies after the last weekly rebuild and after that change (the date of the last weekly
rebuild a window started, of the last change of `rebuild_day` and when the timer's last window
began are in `/var/lib/agentbox/maintenance.json`). It has no `WakeSystem=`: waking a sleeping
Host is the Host's business. Two windows never run at once (a lock), and the timer runs one
window per turn of `maintenance_time`: a window it starts does nothing when a window it started
already began at or after the latest turn (the latest time at `maintenance_time` that is not
after now), that is, this turn ran already (two timers, a re-trigger); it records
`maintenance.skipped` (reason `already-ran`) instead, and `--json` prints `{"steps": [],
"already_ran": true}` (`already_ran` is `false` when the window ran). A catch-up hours late
counts for the turn it catches up, so the next regular turn runs, also across midnight (a
window of 23:00 caught up at 00:30, then the next at 23:00). `agentbox maintenance` by hand
always runs and does not count for the timer. The weekly rebuild is judged by date alone, not
by the clock time the window begins at. The Feeds keep their own timer (boot plus 10 minutes, then every
`feed_interval_hours`) for a Host that is awake for long. The Container image cleanup is no
step of the window: its own timer runs it every hour (see VMs). `agentbox reset-check` runs
the Reset check alone, by hand, whoever calls it. While the window's timer is missing on a
Host whose timers `regenerate` wrote before, `agentbox status` (text, and `host_warnings` with
`--json`) and the Control Room's System page (the `services` event's `warnings`) say so, with
the code `maintenance_timer_missing`, and that `sudo agentbox regenerate` creates it.

### Settings
One root-owned, world-readable record, `/etc/agentbox/settings.json`, with every default built
in (`agentbox/settings.py`); a missing file means all defaults and a broken one is an error
naming file and value. `agentbox set-settings` validates all given values, saves nothing
when one is invalid, and otherwise saves and, when a value changed, runs the same
generation as `agentbox regenerate`, so what depends on a setting follows without a
restart by hand. `default` removes the key, also one stored with the default value.
Regenerate writes from the Settings the Activity journald retention
(`activity_retention_days`), `agentbox-maintenance.timer` (the Maintenance window at
`maintenance_time`; a changed time waits for its next turn instead of catching up a missed
run: the timer is stopped, its stamp set to now and started again) with its service, the
unit of the Builds, the version check's units, whose fetch
gets `package_min_age_days`, `orca_version` and `playwright_version` as environment variables
(a change starts a
check at once, which with `auto_update` may start an update), and `agentbox-feeds.timer` (`feed_interval_hours`) with the two services; the Feeds service
gets `young_domain_days` as an environment variable, because `agentbox-feeds` runs as an
unprivileged user and fetches only as many newly-registered bands. A changed unit is
reloaded and its timer restarted (a restarted Feeds timer fetches the lists at once). The
other readers take the file at the moment they need it: `create` (defaults for new VMs),
`agentbox alert-watch` (`alert_action`, at every Alert with a strong Signal; a file agentbox
refuses counts as `pause`, the stricter choice),
`open-web` (longest Open web), the proxies (`hold_seconds`, read again when the file changes,
with `agentbox/list_records.py`, for a VM without a hold time of its own; a file they cannot use
leaves the hold time they had), the
Maintenance window (`rebuild_day`; its Reset check
`reset_age_days`, `auto_update`), `check-versions` (`auto_update`) and the Control Room
(`session_hours`, read at every sign-in, 12 hours without the file or the key;
`default_language`, read at every `GET` and `POST /session` and passed to the UI, which
applies it before a page shows, likewise `browser`; a file agentbox refuses stops the Control
Room instead of giving it the defaults, which can be wider than what the owner set, see
Control Room), the Builds
(`package_min_age_days`, `orca_version`, `playwright_version`, `builds_kept`, `build_vm`,
`system_disk_gib`), the
version check's package count (`build_vm`), `agentbox status` and the `services` event
(`build_vm`) and temporary Allowlist entries
(`temporary_entry_default`). The Control Room API (`GET`/`PATCH /api/v1/settings`) passes every change to `agentbox set-settings`, accepts
only the known keys, and so cannot change the password, the home network or the ports, which
are not Settings.
`build_vm` (on by default, [ADR 0025](docs/adr/0025-builds-run-in-a-throwaway-build-vm.md)):
Builds and the version check's package count run in throwaway build VMs
([Images and Builds](#images-and-builds)); off, as root on the Host, except on Ubuntu, where
Builds run only in build VMs
([ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)) and a stored off
fails them with `build_vm_required`. `agentbox setup` writes it
off on a Fedora Host without KVM or with less than 16 GiB of memory, while no value is stored,
and never on Ubuntu, where it warns instead ([Setting a Host up](#setting-a-host-up)). Only
root on the CLI turns it off, and on Ubuntu nobody does (`set-settings build_vm=false` refuses
with `409 build_vm_required`): the Control Room
may turn it on, but its `PATCH` refuses `false` (`409 setting_cli_only`), and `agentbox
set-settings` itself refuses it when the command helper runs it for the Control Room, so a stolen session
cannot make the next Build, a Recipe's included, run as root on the Host. While it is off,
`agentbox status` (`host_warnings` with `--json`, and in text after the table) and the
`services` event's `warnings` carry `builds_on_host` on Fedora, and the Control Room's System page shows
a lasting notice that Builds run as root on the Host, with the command that turns the build VMs
on; it goes only when the Setting is on. On Ubuntu they carry `build_vm_required` instead:
Builds fail there rather than run on the Host.
`system_disk_gib` (30 by default, 20 to 500): the size of a VM's System disk, the OS, the
agent's home until the next Reset and `/var` (repositories, Container images and caches are on
the Data disk, [ADR 0017](docs/adr/0017-containers-live-on-the-data-disk.md)). Each Build's
root filesystem is that big, and the caps of its build VMs follow from it ([Images and
Builds](#images-and-builds)). A Build run reads it once at its start, so a change applies from
the next Build, and a VM gets the new size at its next Reset, from the Build it resets onto:
its System disk is a copy-on-write layer over that Build, of its virtual size.
Changing Settings is recorded in Activity as kind `settings`. A
`settings.json` that still holds `reset_time` (from before the Maintenance window) reads as
`maintenance_time` two hours before it, when the version check ran, and `rebuild_time` is
ignored; the next write leaves both out, and `set-settings` refuses them as unknown.

### Activity
One timeline of what happened on the Host and who caused it, kept in journald
([ADR 0004](docs/adr/0004-own-security-services.md),
[ADR 0007](docs/adr/0007-activity-in-its-own-journald-namespace.md)):
- The CLI's dispatcher records every command that changes something, centrally, so a new
  command is covered without doing anything; only read-only commands are listed as
  exceptions. Each entry has time, **Actor**, VM, kind, action, outcome and a short
  description, as structured fields under the identifier `agentbox-activity`. The action is
  the entry's stable code (`AGENTBOX_CODE` marks entries recorded with one,
  [ADR 0012](docs/adr/0012-the-server-speaks-english-with-stable-codes.md)); its parameters
  (domain, scope, duration, Build, flags such as `no_start`) are fields of their own,
  `AGENTBOX_PARAM_<NAME>`, and a failure adds its error code and that error's parameters
  (`AGENTBOX_ERROR`, `AGENTBOX_ERROR_PARAM_<NAME>`). Other fields (exit code, address,
  device) are no parameters and never collide with them. The Control Room words each entry
  from code and parameters in its language; the English description is the fallback for an
  action it does not know, and older entries, with German text and no code, show theirs. The actor
  comes from the global option `--actor`, before the command or right after it: the Control
  Room passes device and address after the command, the Maintenance window passes `timer`, a connection to a VM's Orca port that wakes it passes
  `Orca (<address>)`, one to its SSH port `SSH (<address>)`; without it, it is the user who ran `sudo`. `watch` records its
  entries with the actor `watch`. Setting or removing a Claude token,
  GitHub owners or the GitHub App is of kind `credentials`, described without the secret.
- Other events are recorded where they happen: sign-ins by the Control Room, each step of the
  Maintenance window (`maintenance.<step>`) and the automatic
  Resets and postponed ones (with the reason) of its Reset check by `maintenance` (`reset-check`
  runs that check on its own, see Maintenance window), the start of an automatic
  update (`build.automatic`) by `check-versions`, the Container image cleanup of a VM that
  removed something or failed (the same failure in consecutive runs once) by
  `cleanup-container-images` (actor `timer`), the outcome of
  each Build and the Resets of
  an Update (`reset.update`, with the actor who asked) by the Build's unit,
  expired Temporary allowlist
  entries (`allowlist.expired`) and Forbids (`allowlist.forbid-expired`) by `expire-allowlist`, the
  Forbid an Allowlist entry for a VM lifts (`allowlist.forbid-lifted`) and the entry a Forbid takes the
  place of (`allowlist.entry-forbidden`) by the command that does it, a Pause by an Alert with a strong Signal
  (`alert.paused`, kind `alert`, actor `alert-watch`) by `alert-watch`, a VM that stopped responding
  (`wake.not-responding`, with what does not answer) once per incident, by whichever finds
  it first: a `wake` that gives up, or `watch` (actor `watch`), also when no Orca client
  connects. An incident lasts from the VM's start or from Orca's last answer (to a wake or
  to `watch`) until Orca answers again or the VM starts again; the wakes file's lock and
  its record of the entry keep it to one entry, so a hung VM with Orca clients that keep
  connecting is one entry, not one per connection. A wake that started the VM and gave up
  is recorded as a failed `wake` unless it recorded the incident's entry itself: when
  another wake or `watch` did, or there is no incident (the VM stopped or started again
  while it waited), its own entry says who caused the start. So is every wake that gives up
  while the wakes file cannot be written, as before it existed; `watch` then records no
  entry, since it could not tell that it recorded one already.
- A device that paired with a VM's Orca or is gone from its Paired devices
  (`pairing.device-added`, `pairing.device-removed`, kind `pairing`, actor `watch`) is recorded
  by `watch` with its next look at the VM, usually within a round (15 s), with the device's id, name and
  scope, never a Pairing code or token: one entry per device, at most ten per VM and look, the
  rest with the next look. The Observer has none (`observe` is its entry), also when it pairs
  again under a new id. A Revoke pairings records no device gone (its own entry says that every
  device is): the revoke and `observe` hold a lock while they change the devices, `watch` does
  not look at that VM meanwhile, and after a revoke it compares with no device, so a device that
  pairs right after it is recorded. The set seen is written before the entries, so a device is
  recorded once, and none while that file cannot be written; a device whose entry the journal
  does not take is written back as before, so the next look records it (unless that write fails
  too: `watch` then says the devices are unknown, and that entry is lost).
- `agentbox activity` merges those entries with Alerts from the proxy log, GitHub tokens
  issued or refused from the token service's log and the requests of the Anthropic route (kind
  `claude`), filtered by kind, VM, time and text. The route logs one line per request, never
  the token, the placeholder, a header value or a body: `claude.request` with the method, path,
  status, model, duration, size and Anthropic's `request-id`, or `claude.refused` with a stable
  reason (`no-token`, `wrong-placeholder`, `path-not-allowed`, `upgrade`, `too-large`,
  `invalid-request`, `upstream-tls`, `upstream-error`, `too-many-connections`). `HEAD /api/hello`
  is not logged.
- Everything lives in the journald namespace `agentbox`: the CLI and the Control Room write
  to it, the proxy, the token service and its Anthropic route run in it (`LogNamespace=`). It keeps entries for
  a configurable number of days (90 by default, `activity_retention_days` of the Settings,
  applied by `agentbox regenerate`), independent of the
  Host's own logs. Recorded entries count only from that namespace.
- Who may write is decided when writing. The namespace's sockets (`stdout`, `socket`,
  `dev-log` under `/run/systemd/journal.agentbox/`) belong to root and the group
  `agentbox-journal`, mode 0660; the default journal's stay world-writable.
  The package creates the group and brings a drop-in for `systemd-journald@agentbox.socket`
  and a tmpfiles entry that makes `/run/systemd/journal.agentbox` `root:systemd-journal`, as
  journald's `RuntimeDirectory=` wants it: a directory owned otherwise (`root:root`, as
  socket activation creates it at boot) would make systemd chown it and the sockets in it to
  `systemd-journal` when journald first starts, and the group is gone.
  `agentbox setup` sets its members to those of `libvirt` (who manage every VM anyway, so
  `agentbox pair` without root can record) and repairs a running Host in place (directory,
  sockets, then a restart of the proxies and the Control Room, whose log streams were lost; a
  restart that failed is tried again by the next run). Admins need both
  groups; every run of setup makes the members match, and a new membership
  counts from the next login. The Control Room gets the group with
  `SupplementaryGroups=`; the proxies, token services and Anthropic routes get it as `Group=`, because
  systemd connects a service's stdout and stderr with its user and primary group,
  before it adds supplementary groups, and sends them to `/dev/null` if that fails.
  Someone else's command still runs and says that it was not recorded. Readers never ask
  about groups, so an entry that was allowed when it was written stays in the history.
- Each writer may write only its own kinds of entries, so that a compromised service,
  above all a proxy, cannot fake others. Every reader (`agentbox activity`, `alerts`,
  `blocked`, `github-tokens`, the Allowlist's uses, `agentbox watch`) checks the fields
  journald adds itself, `_UID` from the kernel and `_SYSTEMD_UNIT` from the sender's
  cgroup:

  | Identifier | Written by |
  |---|---|
  | `agentbox-activity` | the CLI (root or a member of `agentbox-journal`): its commands and events, never sign-ins, Alerts or GitHub tokens; `agentbox-alert-watch.service` as root: the Pauses its Alerts made (`alert.paused`), the only entries of kind `alert` here; `agentbox-web.service` as `agentbox-web`: sign-ins and sign-outs without a VM, nothing else; never the proxy, token service or Anthropic route users |
  | `agentbox-proxy-<vm>` | `agentbox-proxy-<vm>.service` as `agentbox-proxy` |
  | `agentbox-gh-<vm>` | `agentbox-ghvm-<vm>@<connection>.service` as `agentbox-gh` |
  | `agentbox-claude-<vm>` | `agentbox-claude-<vm>@<connection>.service` as `agentbox-claude` |

  CLI entries count from any `_UID` and without a unit: journald reads the unit from
  `/proc` and misses it when the CLI has already ended. The services' logs are also read
  from the default journal, so readers ask `journalctl` only for entries of their users
  (`_UID=` matches). Entries left out never push real ones out of a view limited by
  `--lines`, and are counted, once per call on stderr; `agentbox watch` counts each one
  under these identifiers that it leaves out, once per poll, in the Control Room's log.
- Descriptions come from validated arguments and error messages, never from input or
  output of a command; every value is reduced to one line, and Pairing codes and anything
  that looks like a token or key are hidden, on the way in and on the way out.

## Setting a Host up

A Host is installed from the RPM or the .deb of a Release and set up with `sudo agentbox
setup` ([ADR 0009](docs/adr/0009-agent-box-ships-as-a-fedora-rpm.md),
[ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md); the commands are in
[README.md](README.md#installing)). Installing the package opens, enables and writes nothing. `sudo
agentbox setup` writes the **Host setup** (mode, bind address, Control Room port, home network,
certificate name, owner user; the port is 1024 or higher, since the Control Room runs without
capabilities) and does the Host steps, in this order
([agentbox/setup.py](agentbox/setup.py), [agentbox/hoststeps.py](agentbox/hoststeps.py)):

1. **Self-test of the detection** (see Detection), with each list as it will apply. It fails
   on a broken list of the Host, and setup stops before anything changes.
2. **Directories**: `/var/lib/agentbox` with `images` and `vms` (the package brings them); one
   setup makes goes without copy-on-write (`chattr +C`, which matters on btrfs only).
3. **Groups**: the owner user in `libvirt`; the members of `agentbox-journal` set to those of
   `libvirt` (see Activity). The owner user is `--owner-user`, else the user who ran `sudo`,
   and is kept in the Host setup. It has to be a person's account (a uid from `UID_MIN` of
   `/etc/login.defs`, a login shell, none of the package's service users): `libvirt` controls
   every VM.
4. **Host facts**: on Ubuntu, a warning when the release is not 26.04 LTS; on every Host,
   one when the group that reads QEMU's files has a member besides QEMU's user or is another
   user's primary group, and on Ubuntu also when AppArmor does not confine QEMU (the module
   not enabled, or no `apparmor` security model in `virsh capabilities`). On Fedora with
   SELinux enabled and `build_vm` on, it warns when the loaded policy lacks the SELinux policy
   module `agentbox`, without which every Build fails. `agentbox status`
   and the Control Room's System page carry them as `host_warnings`
   (`qemu_files_group_shared`, `apparmor_not_confining`, `selinux_module_missing`).
5. **Lists**: on a first setup (no Host setup yet, also after a first run that stopped before
   writing it) the Allowlist, Watchlist and Legitimate domains of the Release, each only where
   the Host has no record of it; on a Host set up already a missing record stays missing, with a
   warning (see Detection); an empty list of Harmless marks.
6. **Host firewall**: the Adapter detects a running firewalld, an enabled but stopped one,
   an active ufw or none, says what it found, and opens the VM services on the VM bridges
   (ports 53, 443, 9100 and 9101; for firewalld in the zone of the VM bridges, `libvirt`, with
   the service `ssh` removed). It changes nothing for a firewall it cannot read.
7. **Network and port rules**: `/etc/agentbox/ports.nft` written from the recorded Host setup
   and everything noted, loaded with `systemctl reload-or-restart agentbox-ports.service`,
   and that unit enabled; `agentbox-vmnet.service` enabled, so the rules that let a VM reach
   only the resolver, the proxy and the token service on its network load at every boot, and
   started when its rules exist (on a new Host `regenerate` writes and loads them). On a first
   setup the table is empty, and a run that stops at any later step leaves the file for boot.
8. **`libvirt-guests`**: on Fedora `/etc/sysconfig/libvirt-guests` written, the service enabled
   and started, never restarted; on Ubuntu nothing written (`/etc/default/libvirt-guests` is
   the libvirt package's) and setup says that the service keeps its defaults (see VMs).
9. **Expiry of Temporary allowlist entries**: `agentbox-allowlist-expire.timer` enabled and
   started.
10. **Container image cleanup**: `agentbox-container-image-cleanup.timer` enabled and started.
11. **Pause on Alerts**: `agentbox-alert-watch.service` enabled and started (see Detection).
12. **Build VMs**: while the Settings hold no `build_vm`, a Host without KVM (`/dev/kvm`) or
    with less than 16 GiB of memory (`MemTotal` below 15 GiB: a machine of 16 GiB shows less,
    what firmware and the kernel keep; also when it cannot be read) gets `build_vm: false`
    written on Fedora, and setup says why and that Builds run as root on the Host; on Ubuntu
    setup writes nothing there
    ([ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)) and warns that
    Builds will fail for that reason, since Builds run only in build VMs on Ubuntu. Any other
    Host keeps the built-in default, on, and setup changes nothing. A stored value is never
    changed; a stored off is a warning on every run (see [Settings](#settings)), on Ubuntu that
    Builds fail until it is on, with the command that turns it on; on Ubuntu a stored on on a
    Host without what build VMs need is warned about as well. Before `regenerate`, which
    removes the build VMs' network while it is off.
13. **Certificate and password** of the Control Room: the certificate unless there is one; the
    password, a new one only with `--new-password` (see below).
14. **Firewall for the home network**: in Network mode, before any port listens on every
    address, the Adapter's openings for the home network on the Control Room's, the Orca and
    the SSH ports; none in Local-only. The new Host setup, the openings about to be added and
    those of a Host setup `--force` replaces that the new one does not have are noted under
    `/var/lib/agentbox/pending` first. Then `ports.nft` is written for the recorded Host setup
    plus everything noted and loaded; only then does the Adapter add its openings.
15. **`regenerate`**: the Host setup written, then the VMs' networks, units, disks and
    definitions from the VM registry. It writes and loads `ports.nft` from the recorded Host
    setup plus everything noted, adds the Adapter's SSH openings and, while `build_vm` is on,
    the build network's ufw openings, before it writes any socket unit. It loads the VM network
    rules before it brings up a VM network, so steps 6 and 7 and the rules are in place before
    any VM can start.
16. **Activity journal**: the namespace's runtime directory owned as journald owns it, its
    running sockets with group and mode of the drop-in, in place; the proxies and the Control
    Room restart when a socket's group changed, and in the next run when that restart failed
    (see Activity).
17. **Feeds**: the first fetch started at once, while none has run yet.
18. **Control Room**: the command helper's `agentbox-command.socket`, then `agentbox-web.service`,
    enabled and started; the latter restarted after a new Host
    setup, also by the run that goes on after one that stopped before this step.
19. **Firewall rules taken back**: only now that `regenerate` has moved the Orca and SSH port
    sockets and the Control Room has restarted, every noted Adapter opening the recorded Host
    setup does not need is removed from the firewall and zone its item names, then `ports.nft`
    is written for the recorded Host setup alone and loaded, and last the noted file is
    cleared. So on a switch to Local-only no port listens on every address without its rules.
    A Host firewall the Adapter cannot read keeps its noted openings for a later run, but the
    table still goes back to the recorded Host setup. A connection the replaced home network
    opened before stays up as established until it closes.
    A run that stops before leaves them in place, and running setup again takes back what the
    Host setup it finds recorded does not need: the old rules after a switch, or the new home
    network's after a run that stopped before writing it. A rule `agentbox setup` did not add
    and no replaced Host setup had stays. In Local-only nothing is removed while a VM being
    deleted still has its Orca or SSH port unit, which `regenerate` does not rebind: setup
    stops there and names the `agentbox delete` to finish first.

Every step changes only what differs from how it should be and says what it changed
(`--json`: `steps`), so a second run changes nothing; records of the Host (Settings, the VM
registry, the lists, the certificate, the GitHub App) are never overwritten. On a Host that has
a Host setup, `agentbox setup` without options keeps it and the password and does the steps
again (after an update, or to finish a run that stopped); any other option needs `--force`,
which replaces the Host setup and keeps a password that is there, asking for one only without
it, as on a first run. A new password is set with `--new-password`, with
`--password-file`/`--password-stdin` or the prompt, with or without `--force`; a password
source without `--new-password` is refused on a Host that has a password. Activity records a
new password, never its value. Setup is the owner's command at the Host: run through `sudo` by
a service or system user it refuses before anything runs. A step that fails stops setup with
a message naming it (`setup stopped at <step>`). Every file is replaced whole, and the Host
setup is written only after the steps before it succeeded, so running setup again goes on from
there.

Setup restarts no proxy: the proxies keep running the code they started with until they
restart, and an update of the RPM that changes their code restarts those that run
([docs/releasing.md](docs/releasing.md)).

## Where the files live

Every path to a file of Agent Box comes from one module,
[agentbox/paths.py](agentbox/paths.py), whose docstring holds this layout; the paths of
one VM's files are built from it in [agentbox/footprint.py](agentbox/footprint.py), which
also removes them when the VM is deleted, and the names of the Host's own systemd units, those
the packages ship and those `agentbox regenerate` writes, come from
[agentbox/host_units.py](agentbox/host_units.py). What a Release
installs lies under the prefix `/usr`, where the RPM and the .deb put it
([ADR 0009](docs/adr/0009-agent-box-ships-as-a-fedora-rpm.md),
[ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)), so the units and the
command helper name the installed Release's files. A checkout
names the same files, not its own; its CLI therefore refuses every command that changes
the Host unless `AGENTBOX_ROOT` is set, since the units it wrote would name files that
need not be there or belong to another Release.

| Kind | Installed at | `paths` |
| --- | --- | --- |
| CLI starter (`python3 -I`) | `/usr/bin/agentbox` | `CLI` |
| CLI package and `VERSION` | `/usr/lib/agentbox/` | `VERSION` |
| Proxy, classifier, Feeds, token service, Anthropic route | `/usr/libexec/agentbox-{proxy,suspicious,feeds,gh-tokend,claude-route}` | `PROXY`, `SUSPICIOUS`, `FEEDS_PROGRAM`, `TOKEND`, `CLAUDE_ROUTE` |
| Control Room backend and its readings | `/usr/libexec/agentbox-{web,readings}` | `WEB_BACKEND` |
| Command helper (`python3 -I`) | `/usr/libexec/agentbox-command` | `COMMAND_HELPER` |
| What the package's maintainer scripts run (the VM disk directories without copy-on-write, the proxies' restart, the units `agentbox regenerate` wrote) | `/usr/libexec/agentbox-package` | `PACKAGE_SCRIPT` |
| Control Room UI | `/usr/share/agentbox/web/ui/` | `WEB_UI` |
| Containerfile and guest files ([ADR 0010](docs/adr/0010-images-are-built-from-the-installed-release.md)): `vm/…` and `github-app/…` as in the repository | `/usr/share/agentbox/vm/` | `VM_SOURCE` |
| Lists a new Host starts with (Allowlist, Watchlist, Legitimate domains) | `/usr/share/agentbox/lists/` | `SEED_LISTS` |
| On Ubuntu, the AppArmor rule for the build VMs' virtiofsd socket ([The boundary of a VM](#the-boundary-of-a-vm)); the repository has it as `apparmor/libvirt-qemu.d/agentbox` | `/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox` | |
| On Fedora, the SELinux policy module `agentbox` for the build VMs' virtiofsd ([The boundary of a VM](#the-boundary-of-a-vm)), compiled from `selinux/agentbox.te` and `.fc` when the RPM is built; the RPM's `%post` installs it into the targeted policy (`semodule`) and its `%postun` removes it with the package, while targeted is the Host's policy type (docs/releasing.md) | `/usr/share/selinux/packages/targeted/agentbox.pp` | |
| Units that come with the package (Control Room, command helper and its socket, VM network rules, Alert watch, expiry timer, Container image cleanup timer, journald socket drop-in) | `/usr/lib/systemd/system/` | |
| The `nftables.service` drop-in (Ubuntu package, #316) | `/usr/lib/systemd/system/nftables.service.d/agentbox.conf` | |
| Service users and groups | `/usr/lib/sysusers.d/agentbox.conf` | |
| On Ubuntu, `libvirt-qemu` into the group that reads QEMU's files (only the .deb ships it) | `/usr/lib/sysusers.d/agentbox-qemu.conf` | |
| Fedora's release keys (Ubuntu package; `RPM_GPG`) | `/usr/share/agentbox/fedora-keys/` | `RPM_GPG` |
| Units generated by `agentbox regenerate` | `/etc/systemd/system/` | `SYSTEMD` |

The Host's records and state stay where they are: `/etc/agentbox` (`CONF`) and
`/var/lib/agentbox` (`STATE`); the build VMs' image, their disks and output directories lie in
`/var/lib/agentbox/build-vm` (`BUILD_VM`, root's, `0711` so that QEMU reaches a build VM's disks,
nothing listable), their sockets in `/run/agentbox/build-vm`, the locks of
agentbox calls in `/var/lib/agentbox/locks` (among them `build-run`, `build-wanted` and
`build-count`, see Images and Builds), and the version check reads the
Host's Fedora keys from
`/etc/pki/rpm-gpg` on Fedora and `/usr/share/agentbox/fedora-keys` on Ubuntu (`RPM_GPG`, the
keys the .deb carries);
`agentbox import` keeps its tar file in
`/var/lib/agentbox/transfers` (`TRANSFERS`) while it is attached to the VM; the Control Room's
sign-in links lie in `/run/agentbox-sign-in-links` (`SIGN_IN_LINKS`), and the command helper's
socket in `/run/agentbox-command` (`COMMAND_SOCKET`), which the package's tmpfiles entries make at
every boot; the command helper's temporary files and output files lie in
`/var/lib/agentbox/command-tmp` and `/var/lib/agentbox/command-output` (`COMMAND_TMP`,
`COMMAND_OUTPUT`, root's, `0700`; what a command left in `command-tmp` goes after 10 days). The
files QEMU reads for a VM when it starts lie under
`/var/lib/agentbox` too, one directory for each fw_cfg entry, owned by `root` and the group that reads QEMU's files
(`qemu` on Fedora, `agentbox-qemu` on Ubuntu) with mode 0750, and the file in it mode 0640: `vm-env/<vm>.env` (the VM variables), `vm-secrets/<vm>.secrets` (the
values of the VM secrets), `vm-claude/<vm>.placeholder` (the Claude placeholder) and
`vm-ssh/<vm>.ssh` (SSH access) ([VMs](#vms)). The one such file under `/etc/agentbox` is the
SSH host key, `secrets/ssh-host-key-<vm>`, with the same owner, group and modes.
An update of the package replaces only the package's files: it
restarts the Control Room, the command helper (never its socket), the Alert watch, the expiry timer, the Container image cleanup timer and, when their code changed, the VMs' proxies,
and never a VM; removing it also disables and deletes the units `agentbox regenerate` wrote,
and leaves the records, the state and the VMs ([docs/releasing.md](docs/releasing.md)). The
.deb's one conffile is the AppArmor rule above: `apt remove` keeps it and `apt purge` removes
it, while the package's other files go either way. The .deb's `postinst` reloads the libvirt
profiles that include that rule after an install or update, and its `postrm` after a purge,
once the rule is gone (`apparmor_parser -r`); neither restarts libvirtd.

Files `agentbox` opens or runs itself are moved under `AGENTBOX_ROOT` in tests; paths it
names for others (in units, for the command helper) are the Host's even there. The programs in
`libexec` that load one another (the proxy and the
Feeds the classifier, its self-test the proxy, the backend its readings) look next to
themselves, so they work the same in a checkout. The programs that import the package find
it on their own: `bin/agentbox`, `agentbox-web` and `agentbox-command`, and the proxy and the classifier, which
import only its leaf modules `list_records` and `proxy_log` (the format of the proxy's log
lines, which agentbox reads back), look next to themselves in a checkout and otherwise in
`lib/agentbox` under their own prefix.

## What it does not protect against

The layers above narrow what a manipulated agent or a malicious package can do from inside a
VM; they do not make a VM harmless. These are the limits known so far, one per bullet: the
mechanism, where it stops, and what limits the damage where anything does. A limit listed here
is known and no vulnerability; a way past a mechanism that this list does not name is one, and
[SECURITY.md](SECURITY.md) says how to report it privately. Outside the [threat
model](#threat-model) altogether: what it trusts (the Host, its admins and what the owner
writes into its Images), theft of the Host, targeted attacks against its owner, attacks on the
laptops.

### Egress

- **Abuse of an allowed service.** The proxy decides by the server name of the TLS handshake and
  passes whatever the connection then carries ([Network](#network)). A domain entry on the
  Allowlist covers every subdomain, a Regex entry every host its pattern matches, and the
  entries a new Host starts with (`proxy/allowlist.json`) include GitHub, the AI providers, the
  package registries and the container registries, all of which take uploads from anyone with an
  account: a commit, an issue, a package, an image, a file. Token scope limits only the tokens
  the box issues; a credential an attacker plants in a repository or an issue works from the VM
  as from anywhere. Mitigation: few Allowlist entries, for one VM where only one needs them,
  temporary where a task needs them once.
- **GitHub with the VM's own tokens.** The token service gives a VM a token for any repository
  of its GitHub owners that one of the Host's GitHub Apps is installed on, as often as it asks;
  each token is valid for that one repository and one hour, with contents, issues and pull
  requests write ([Credentials](#credentials)), and during a Workflow grant also workflows
  write for its one repository. Data can leave in commits, issues and pull
  requests there, and an agent can overwrite a branch that no branch protection or ruleset
  guards (private repositories on GitHub Free have none); the `pre-push` hook that refuses
  `main` and `master` only stops mistakes ([Packages](#packages)). Mitigation: GitHub owners per
  VM; each App installed only on the repositories agents need; branch protection or rulesets on
  GitHub.
- **A Workflow grant outlives itself by up to an hour.** A token issued with workflows during
  the grant is valid for its full hour; code in the VM that keeps it can change that
  repository's workflows until it expires, also after the grant ended
  ([Credentials](#credentials)). Git's credential helper and the `gh` wrapper fetch a fresh
  token for every use, so nothing in the Image keeps one. Mitigation: short grants, for one
  repository; GitHub can revoke such a token only with the token itself, which the Host never
  stores.
- **A Regex entry can be broader than it looks.** The breadth check refuses a pattern only when
  it matches one of a fixed sample of unrelated hosts (`BREADTH_SAMPLE`): a broad pattern that
  misses the sample passes. The preview before `--confirm-pattern` lists only the hosts of the
  scope's proxy log of the last 7 days, not the ones a VM has not tried yet
  ([Network](#network), [ADR 0013](docs/adr/0013-regex-entries-in-every-list.md)). Mitigation: a
  regex Allowlist entry never allows a destination with strong Signals, checked on every
  connection, and allows nothing while the Watchlist cannot be read; a domain entry where one
  will do.
- **A VM can make its own proxy match slowly.** The VM chooses the host names its proxy matches
  against the patterns of every list that applies to it. The rules for patterns keep a host
  crafted to make one backtrack to about 60 to 150 ms for a pattern at the limit of the rules
  (typical patterns take well under a millisecond), and the number of patterns has no cap
  ([ADR 0013](docs/adr/0013-regex-entries-in-every-list.md)). The proxy matches in its event
  loop, so this slows only that VM's proxy, but the time is spent on the Host. Mitigation: the
  rules for patterns; few patterns.
- **False positives below a user-content host cannot be lifted.** Strong Signals block a
  destination whatever would allow it, and no Legitimate entry lifts a Feed hit below `github.io`,
  `githubusercontent.com` or `claudeusercontent.com` ([Detection](#detection),
  [ADR 0021](docs/adr/0021-strong-signals-always-block.md)). A Feed entry on a host there that is
  in fact harmless, such as `objects.githubusercontent.com`, blocks it in every VM (GitHub release
  downloads, in that example) until the Feed drops it; no Allowlist entry lets it through. No
  mitigation in Agent Box: there is no escape hatch for now; the Feeds are rebuilt once a day.
- **Domain fronting, connection coalescing and Encrypted Client Hello.** The proxy resolves the
  name itself, so a VM cannot pick the address, but it checks the server name of the TLS
  handshake only; what goes on inside the connection it cannot see ([Network](#network)). An
  allowed domain served by a shared CDN (e.g. `registry.npmjs.org`) can carry traffic to other
  sites on that CDN. HTTP/2 connection coalescing is the same: every name resolves to the Host's
  one address, so a browser may send requests for another host its certificate covers over a
  connection open to an allowed one, without a new server name for the proxy to see or log. A
  client that brings its own ECH key (the resolver never answers the HTTPS records that carry
  one) could hide its real destination behind an allowed outer name served by the same provider,
  the way domain fronting does. No mitigation: the proxy does not decrypt TLS.
- **Only TLS with a server name, on port 443, leaves a VM.** Plain HTTP, other ports and TLS
  without a server name get nowhere, and an IP literal as the name is a raw IP, a strong
  Signal. A VM's UDP reaches only DHCP and the resolver on the Host's address on its network,
  so there is no HTTP/3 (QUIC); clients fall back to TCP ([Network](#network)). A tool that
  needs any of this has no way out, which is the intent; what reaches the proxy shows up as a
  blocked connection of the VM's address.
- **Open web.** For its duration a VM can send data to any public destination without strong
  Signals, which includes every destination nobody has listed yet ([Network](#network)).
  Mitigation: its time limit (`open_web_max_minutes`, 240 by default); strong Signals stay
  blocked; when it ends, the tunnels only it allowed are closed
  ([ADR 0005](docs/adr/0005-ending-access-closes-only-disallowed-tunnels.md)).
- **An expired Temporary allowlist entry leaves its tunnels open.** The expiry stops new
  connections only; a tunnel the entry allowed runs on, without an idle or lifetime limit, also
  after the timer removed the entry ([Network](#network),
  [ADR 0005](docs/adr/0005-ending-access-closes-only-disallowed-tunnels.md)). Mitigation:
  `agentbox disallow` before the expiry closes them; after it, a restart of the VM's proxy
  (`agentbox-proxy-<vm>.service`) or a Restart of the VM ends them.

### What detection sees

- **Names only, and only names someone has listed.** The classifier judges the server name of
  each connection ([Detection](#detection)); it does not see what is sent, so a channel through
  an allowed service raises nothing. The Feeds know what HaGeZi has listed and the Host has
  fetched (in the [Maintenance window](#maintenance-window) and every `feed_interval_hours`, 12
  by default): a destination on no list, registered before the newly-registered window
  (`young_domain_days`, 14 by default), with an inconspicuous name has no Signal at all. The
  `young` Signal, random-looking labels and unusual TLDs are weak: they raise Alerts and block
  nothing, not even in Open web. Feed hits at or below a Legitimate domain do not count (for a
  regex one, only the young Feed's), except on subdomains of the built-in user-content hosts
  (`github.io`, `githubusercontent.com`, `claudeusercontent.com`). Mitigation: the
  hand-maintained Watchlist, whose Regex entries can cover a family of names, for what an
  incident brings to light.
- **Alerts stop nothing.** A weak Signal only raises an Alert, also for a destination an
  Allowlist entry or Open web lets through; only strong Signals block ([Network](#network)). No
  Alert pauses, resets or cuts off a VM on its own ([VMs](#vms)); someone has to look.
  Mitigation: Alerts in the Control Room; `agentbox disallow` closes an entry's tunnels.

### Credentials in a VM

- **The VM can use the owner's Claude subscription.** The Claude token never enters the VM:
  it stays on the Host, and the VM has only a placeholder that the Anthropic route of its own
  token service accepts ([Credentials](#credentials),
  [ADR 0023](docs/adr/0023-the-claude-token-stays-on-the-host.md)). But any process in the VM
  can send prompts through the route for as long as a token is stored, use up the plan's
  limits, and send whatever it reads to Anthropic, which every Allowlist allows. A leak is the
  placeholder, which works nowhere but on that VM's network. Requests that bypass the base URL
  (Claude Code's bootstrap request, should the Image's default be changed) carry the
  placeholder to `api.anthropic.com` and are refused there. A `/login` with someone's
  claude.ai account still works through the Allowlist; the route refuses that login's token,
  so Claude Code then needs the base URL removed, which code in the VM can do. The account's
  claude.ai connectors stay out of the VM only as long as nobody logs in to claude.ai there:
  the token cannot fetch them, and `ENABLE_CLAUDEAI_MCP_SERVERS=false`, a Safeguard, is a
  default that code in the VM can switch back ([Credentials](#credentials)). Mitigation:
  Activity shows every request of the route with its model and size, and `agentbox
  remove-claude-token` cuts the VM off from its next request on.
- **GitHub tokens can be taken out of the VM.** Any process in the VM can ask the token service,
  as Git's credential helper and the `gh` wrapper do; the service knows the VM only by the
  network a request comes from ([Credentials](#credentials)). A token taken out works anywhere
  until it expires. Mitigation: one repository, one hour, no workflows or administration
  permission.
- **VM secrets are in the VM, readable by its code.** A secret is kept from being shown or
  logged on the Host, not from the VM: every agent and terminal there has it in its
  environment ([VMs](#vms), [Credentials](#credentials)). Code in
  the VM can read it and send it out through any allowed service, and it then works wherever
  the service it belongs to accepts it, until it is revoked there; `agentbox set-secret`
  replaces the value the VM gets at its next start and revokes nothing. Mitigation: secrets are
  per VM, so a VM has only the ones set for it; the Allowlist limits where it can send them.
- **Credentials you bring into a VM yourself** get none of this: a Codex or OpenCode login, an
  API key in a project's `.env`. Every agent in the VM can read them, and those on the Data disk
  outlive a Reset (an OpenCode login only until the next start); [Credentials](#credentials)
  covers GitHub, Claude and VM secrets only.
  Mitigation: keep them out of VMs; no package-publishing token exists on the box unless one is brought in.

### Inside a VM

- **The package minimum age is a delay, not a check.** npm, pnpm, Bun and uv in the VM, and the
  Build for the agents and Orca, take only versions at least `package_min_age_days` old (2 by
  default), and npm in the VM runs no install scripts ([Packages](#packages)); the Build installs
  the agents with their install scripts, as root in its container. A malicious version nobody
  notices for longer gets in, and so does malicious code that runs when a package is used, not
  installed. Fedora's packages in a Build, and other package managers in the VM (cargo, Gradle,
  container images, for example), have no minimum age.
- **The Safeguards are configuration inside the VM.** They hold for a package or an agent that
  goes by the defaults, not against code that already runs there: it can loosen them for itself,
  for example with a repository's own `.npmrc`, `pyproject.toml` or `.git/config`, or `env` in
  Claude Code's settings ([Packages](#packages), [Credentials](#credentials)). So can a VM
  variable that points a tool at another configuration file (`npm_config_userconfig`,
  `npm_config_globalconfig`, `XDG_CONFIG_HOME`, which moves where Git and uv look for the user's
  configuration): those names are not refused ([VMs](#vms)). The check of every Build is
  written against mistakes and convenient edits in what the owner writes ([Images and
  Builds](#images-and-builds)); an Image its author made to get past it is outside the [threat
  model](#threat-model). Code that runs during a Build is not: a package or a download there
  could undermine a Safeguard in a way the check does not look for (a wrapper earlier on
  `PATH`, a service that rewrites a file at boot), and a Build reaches the internet without an
  Allowlist; how far it reaches on the Host is under [Agent Box's own
  code](#agent-boxs-own-code). Mitigation, for what it plants in the VM: what a VM can reach
  ([Egress](#egress)) and hold ([Credentials in a VM](#credentials-in-a-vm)) is decided outside
  it, on the Host.
- **Repositories in one VM are not isolated from each other.** Every agent in a VM runs as the
  same user on the same Data disk
  ([ADR 0001](docs/adr/0001-vm-is-the-unit-of-separation.md)), so an agent that goes wrong can
  change or delete the work of every repository there, unpushed commits included; Agent Box
  keeps no snapshot or backup of the Data disk. Mitigation: sensitive projects in their own VM;
  push often, and protect branches on GitHub.
- **A Reset does not clean the Data disk.** It replaces the System disk only ([VMs](#vms)). What
  an agent leaves on the Data disk is there for the next session: changes in the repositories
  (their code, a `CLAUDE.md`, a project's `.claude/settings.json`, `.npmrc` or `.git/config`),
  build caches (`target/`, `node_modules` in worktrees) that can carry tampered output, the VM's
  containers with their Container images and volumes, which come back stopped
  ([ADR 0017](docs/adr/0017-containers-live-on-the-data-disk.md)), Claude Code's per-project
  memory, kept with the transcripts under `~/.claude/projects`, and opencode's data directory
  `~/.local/share/opencode`: its sessions, and the Git directories of its snapshots and its
  worktrees, whose own configuration (a filter, say) runs when opencode next uses them, as a
  repository's `.git/config` does; only logins, saved approvals and start commands go at
  each start ([VMs](#vms)).
  Mitigation: a VM deleted with its Data disk (`--delete-data-disk`) and created again starts
  clean.

### The boundary of a VM

- **SSH into a VM.** The VM's sshd enforces login only as `agent`, only by key and only `ssh
  -L` ([VMs](#vms)), but its configuration lives in the VM: code with root there can change
  it, so only the client finally refuses `-R` and `-A`, which open a path from the VM to the
  laptop or home network past the proxy
  ([ADR 0020](docs/adr/0020-ssh-into-a-vm-through-its-own-host-port.md)). Every local process
  on the Host reaches port 22 of a VM directly, past its SSH port (the nftables rules of the VM
  networks limit only traffic from a VM); it still needs a key. Any connection to the SSH port
  wakes the VM before sshd checks a key. Removing a key ends the sessions that came through the
  SSH port, not one a local process opened to port 22 directly, and it is the VM's own
  `agentbox-ssh` that takes the key out of the key file: code with root in the VM can keep a
  removed key valid, or a Build without the wrapper (`ssh_missing`) keeps the keys it started
  with until its next start. Mitigation: SSH access is off until the owner turns it
  on for one VM, and only the keys in its record reach it; turning SSH access off closes the
  SSH port on the Host, which no code in the VM can reopen.
- **Hypervisor, KVM and the CPU.** A VM's own kernel keeps a kernel exploit inside it
  ([VMs](#vms), [ADR 0002](docs/adr/0002-vms-instead-of-containers.md)); a bug in KVM, in QEMU
  and its virtual devices, or in the CPU (side channels such as Spectre) can cross that
  boundary. libvirt confines each VM's QEMU process with SELinux (sVirt) where SELinux enforces,
  as on Fedora by default; on Ubuntu, where sVirt's per-VM labels do not exist, it confines each
  with AppArmor, by the profile `virt-aa-helper` writes for its domain from its XML. Agent Box
  writes no profile of its own. On Fedora its SELinux policy module `agentbox`
  (`selinux/agentbox.te` and `.fc`, which the RPM compiles and installs) lets a build VM's QEMU
  reach its virtiofsd: the build VMs' virtiofsd runs in a domain of its own,
  `agentbox_virtiofsd_t`, which only systemd enters, through the transient unit's
  `SELinuxContext=`, and the one rule the module adds for a VM's QEMU (`svirt_t`) is that it
  may connect to that domain's sockets; it may not connect to those of `unconfined_service_t`,
  which virtiofsd would run as otherwise. The module labels each build VM's run directory
  `/run/agentbox/build-vm/<id>` and its sockets `qemu_var_run_t`, libvirt's label for QEMU's
  own runtime files. Every VM's QEMU is `svirt_t`, and a socket of no category does not
  separate them, so every VM's QEMU may reach a build VM's socket while it exists, as on
  Ubuntu. `agentbox_virtiofsd_t` is unconfined, as `unconfined_service_t` is: virtiofsd's own
  sandbox and its unprivileged user confine it, not SELinux. On Ubuntu every QEMU runs as one user, so those per-domain
  AppArmor path rules are all that separates one VM's QEMU from another's: what keeps one from
  reading another VM's fw_cfg files (its VM secrets) is them alone. The rule of Agent Box's own,
  `/run/agentbox/build-vm/*/virtiofs.sock rw,` in
  `/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox`, lets a build VM's QEMU reach its
  virtiofsd socket; libvirt's abstraction includes it in every profile, so every confined QEMU
  on the Host may reach a build VM's socket while it exists. Mitigation: the Host's updates of
  kernel, QEMU and firmware ([The Host](#the-host)).
- **The services a VM reaches run on the Host.** A VM reaches the proxy, the token service and
  its Anthropic route on its network, all Agent Box's own Python, and libvirt's dnsmasq, its
  resolver and DHCP server ([Network](#network)). A hole in one of them runs code on the Host:
  the proxies of all VMs run as one user, `agentbox-proxy`, the token services as `agentbox-gh`,
  the one user that reads the GitHub Apps' keys, whose code gets tokens for every repository of
  every installation of every App, not only for one VM's GitHub owners, and the Anthropic routes
  as `agentbox-claude`, the one user that reads every VM's Claude token. Processes on the Host
  can connect to a route's address too, but get nothing without that VM's placeholder, which
  only root, QEMU and `agentbox-claude` read. Mitigation: small services of
  our own instead of large general ones ([ADR 0004](docs/adr/0004-own-security-services.md)),
  without privileges, with `NoNewPrivileges` and a read-only system (`ProtectSystem=strict`);
  the token service starts per request and reads one line, the route per connection and
  speaks a small, strict part of HTTP/1.1.
- **Services of the Host on ports 53 and 443.** One that listens on all of the Host's addresses
  keeps the resolver or the proxy from binding the Host's address in a VM network, so Agent Box
  refuses to set up the networks while it runs: `regenerate`, `setup`, `create`, `delete` and a
  change of the Settings stop before anything changes and name the port. A service bound to
  other addresses is no obstacle, and nftables keeps the VMs from it ([Network](#network)).
- **The Host runs Orca's client against each VM.** To read the agents' status as the Observer,
  `agentbox` runs the Host's Orca (`/opt/Orca`, installed by the owner, not part of a Release)
  as root against the VM's `orca serve`: `agentbox watch` every 15 seconds for each running VM
  whose Orca answers, the daily Reset check ([Maintenance window](#maintenance-window)) and
  `agentbox status` ([VMs](#vms), [Control Room](#control-room)). A compromised VM controls that
  server, so a hole in Orca's client is a way from a VM to root on the Host. Mitigation: Orca on
  the Host kept up to date.

### The Host

- **Agent Box does not harden the Host.** SSH, the Host's updates, disk encryption and who can
  log in are the owner's ([Host access](#host-access)). `agentbox setup` takes `ssh` out of
  the VM networks' firewall zone and, in Network mode, its Own nft table lets only the home
  network reach the Control Room, the Orca ports and the SSH ports, with the Host firewall
  told to match ([Setting a Host up](#setting-a-host-up)). Root on the Host
  has every VM and every credential; the owner's account is in `libvirt`, which controls every
  VM and makes it a Host admin in effect. Mitigation: what hardens any Fedora machine, as on the
  owner's Host: SSH by key only, daily updates, an encrypted disk.
- **The port rules have known limits** ([ADR 0030](docs/adr/0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md)).
  In Network mode the Own table rejects the Control Room's, Orca and SSH ports from every
  interface except loopback, the VM bridges and the home network: a container on the Host
  cannot reach them through libvirt's `virbr0` or podman's and docker's bridges, whose zones
  might accept them. A Host firewall that does not drop what is not opened is no second layer
  for these ports (ufw with its incoming policy set to allow, for instance), so a missing Own
  table would leave them open beyond the home network; the two warnings are the only
  detection. And `nftables.service`, where the owner enables it with a configuration starting
  `flush ruleset`, removes the Own table at boot after the sockets already listen, until it is
  loaded again, and a connection opened in that window stays accepted as established until it
  closes: `port_rules_not_loaded` is the only detection, and the next setup, `regenerate` or
  `set-ssh` repairs it. A drop-in for it (`rpm/nftables.service.d/agentbox.conf`, shipped by
  the Ubuntu package, #317) loads `ports.nft`, and `vm-input.nft` while
  `agentbox-vmnet.service` runs, as the next command of each of its starts, reloads and stops,
  so these end only once the tables are back and fail when a load fails. That narrows the
  window to the moment between the stock command and the drop-in's, without closing it: a
  connection opened in that moment stays accepted as established too, and a build VM may open
  new ones anywhere ([Network](#network)). The same flush removes ufw's and libvirt's rules,
  which the drop-in does not load again: that conflict is between the owner's configuration and
  their firewall.
- **The Control Room is one password away from every VM.** A session can do what the Control
  Room offers: reveal Pairing codes, open the web, allow destinations without strong Signals,
  replace credentials, start a Build and reset a VM onto it, delete a VM with its Data disk,
  change the Settings a Build is checked against (a shorter package minimum age, an older Orca)
  ([Control Room](#control-room)). Once the Control Room uploads Recipes
  ([ADR 0018](docs/adr/0018-recipes-define-images-on-the-host.md)), it can write one as well:
  the Safeguard check is written against mistakes, not against a Recipe made to get past it
  ([threat model](#threat-model)), and a tool the Recipe plants runs as root on the Host in the
  disk step ([Agent Box's own code](#agent-boxs-own-code)). From then on a stolen session is
  root on the Host: nothing below holds against it, `--force` included, and neither the kept
  Recipe versions nor Activity are a record, since root can change both. It has one password
  (at least 16 characters, scrypt), no second factor, a brake of five failed sign-ins per
  address in 15 minutes, and a self-signed certificate the browser can check only if the owner
  compares or installs it. Who can try: in Local-only anyone who can use the Host, in Network
  mode the whole home network. A sign-in link is no way around the password for them: only root
  and the members of `libvirt` can make one, and they control every VM anyway; its token is
  random, works once within two minutes, and a wrong one counts towards the same brake. Whoever
  opens a link first gets the session, so a link copied elsewhere (a chat, a shared clipboard)
  is a session for whoever reads it in those two minutes. `--force` keeps a stolen session from
  lifting strong Signals, as long as it cannot write a Recipe.
  Code that runs as the Control Room's service user gets no further than the Control Room: the
  command helper runs `agentbox` as root for it only with the Control Room's own commands, and
  both the helper and agentbox refuse it every other command and `--force`
  ([Control Room](#control-room));
  within those commands it can do whatever they can. Mitigation: Local-only, the default; a
  long password; in Network mode, a home network you trust (or a VPN into it).
- **A paired device has the VM.** Orca gives a Paired device full access to its VM, past every
  layer here, and so does a Pairing code to whoever gets it ([VMs](#vms),
  [Pairing Orca](README.md#pairing-orca)); attacks on the laptops are outside the threat model.
  Mitigation: `agentbox watch` records a device that pairs in Activity, usually within a round
  (not one that pairs before its first look at the VM); `agentbox revoke-pairings` gives
  the VM's Orca a new identity, and every device must pair again. The list `watch` compares
  comes from the VM (`orca-devices.json`, which anything in the VM can rewrite), so a process
  in the VM can hide a device's entry, or delay it: `watch` records at most ten changes per
  look, newest pairing first by the time the VM gives.
- **Activity is only as trustworthy as its writers** ([Activity](#activity)). Root and members
  of `agentbox-journal` (the members of `libvirt`, Host admins in effect) can write any command
  entry. A compromised proxy or token service can still write false lines for its own VM, and
  the Control Room false sign-ins with any actor and description. Entries such a service writes
  beyond its own are left out, but every read then goes through all of them, which a flood can
  slow down to the 120 s limit; a flood by any writer can also make journald delete older
  entries early through its size limits. Readers know the services by the uids of their users;
  the package creates them once and keeps them, but a user deleted and created again with
  another uid would hide its earlier lines. Evidence of what a VM did on the network comes from
  the Host's proxy and token-service logs, never from the VM's own journal.

### Agent Box's own code

- **Releases are unsigned.** A Release is an RPM or a .deb attached to its GitHub release, with a
  `SHA256SUMS` file from the same place ([docs/releasing.md](docs/releasing.md),
  [ADR 0009](docs/adr/0009-agent-box-ships-as-a-fedora-rpm.md)): the check catches a broken
  download, not a release changed by someone who can write to the repository. The package runs
  as root on the Host. Mitigation: none yet; ADR 0009's signed packages through COPR are to
  follow.
- **What a Build runs** (podman, bootc-image-builder) comes from the installed Release's
  Containerfiles and from Recipes the owner writes ([Images and Builds](#images-and-builds)).
  The [threat model](#threat-model) trusts what these say: branch protection on `main` and
  installing only reviewed code keep agents' branches out of Release Images, and a Recipe is the
  owner's reviewed input, not an agent's. What a stolen Control Room session builds is under
  [The Host](#the-host). The code a Build runs is not trusted (package scriptlets, downloads,
  install scripts), and it runs with the internet open and no Allowlist.
  **With `build_vm` on** (the default, [ADR 0025](docs/adr/0025-builds-run-in-a-throwaway-build-vm.md)),
  it runs in throwaway build VMs behind KVM, as agents do: `podman build` in an online one with
  nothing of the Host, the home network or the VMs to reach, the disk step, the Image's
  `bootupctl` included, in an offline one, each started from the checked Fedora Cloud image with
  new, empty disks; the version check's package count runs in one too. What root runs on what
  they hand out are parsers: skopeo and containers/storage importing the image (in a network
  namespace of its own, from the files root checked and took out of the archive), `podman image
  mount` and the Safeguard check, and qemu-img reading the disk's header, bounded; qemu-img
  rewrites the disk as `agentbox-buildvm`, without network. Root on the Host a Build then
  reaches only through an escape from KVM and QEMU, through virtiofsd (sandboxed, as
  `agentbox-buildvm`) or through a flaw in those parsers. It still reaches the Image it makes
  and so the VMs reset onto it (behind their Allowlists), and the online build VM can send out
  what it holds: the Release's files, the Recipe, the images handed in, no credential. A stolen
  Control Room session cannot turn `build_vm` off.
  **With `build_vm` off** (setup's choice on a Fedora Host without KVM or 16 GiB of memory, or
  root's there; on Ubuntu Builds run only in build VMs, ADR 0031),
  Builds run as root on the Host, and `agentbox status` and the System page say so for as long
  as it is off: the code runs in a rootful container on the Host, and a container escape there
  is root on the Host, which ADR 0002 keeps agents away
  from by giving them VMs. The disk step goes further: bootc-image-builder runs privileged and
  unconfined. Its buildroot is the pristine fedora-bootc, so the Image's `bootc`, Python and
  filesystem tools no longer run there, but bootc (since 1.13, by design, to install the
  bootloader the Image ships) runs the Image's own `bootupctl` chroot'ed into the installed
  Image, as root, and with it whatever that runs (`grub2-install` for BIOS boot): a tool a
  Build planted there can still run as root on the Host without any escape. bootc offers no
  way to use another `bootupctl`. Before that, bootc-image-builder runs `bootc install
  print-configuration`, `bootc container inspect` and `lsinitrd` of the Image in a container
  of its own inside the privileged one, as podman runs a Build's `RUN` lines. Both images
  come from quay.io by pinned digest ([Pinned digests](#images-and-builds)): bootc-image-builder
  only once its digest is `package_min_age_days` old (by the time its tag moved to it, which
  the unprivileged fetch reports and root cannot verify), fedora-bootc
  (`quay.io/fedora/fedora-bootc:44`, which brings dnf with its repositories and keys) pinned
  on the day its tag moves, with no minimum age. pnpm and Bun have
  no minimum age in a Build (theirs is set for the VM's services and the agent's home), Fedora's
  packages none at all; the package count runs `dnf` of the Base Build in a rootful container
  on the Host. A Recipe an agent drafted and the owner saved unread reaches as far.
  Mitigation, either way: the owner reads a Recipe before saving it; the minimum age where a
  Build installs through npm or uv, and for Orca and bootc-image-builder; fedora-bootc and
  bootc-image-builder by digest; the Release's Containerfile pins the JDK and Orca's Node
  runtime by SHA-256 and cargo-ndk by version, a Recipe what its author pins; Fedora's packages
  are signed, with the keys that come in the base image. Checking the build VMs'
  image, root reads the header of a qcow2
  downloaded from Fedora's mirrors with `qemu-img info`, bounded, after the signature and the
  SHA-256 matched; `gpgv` parses the CHECKSUM as `agentbox-gpgv`, unprivileged.

### What no test covers

- **The real Host firewall only in CI.** The normal suite round-trips the Own table through a
  real `nft` in an unprivileged namespace. A separate CI job on GitHub's Ubuntu runner loads it
  through the shipped `agentbox-ports.service` and sends real packets from a home-network and
  an outside network namespace, over IPv4 and IPv6, with no Host firewall, with firewalld and
  with ufw from Ubuntu's packages, also with the Own table removed. No test checks Fedora's
  firewalld version, nor that starting, restarting or reloading firewalld leaves the table:
  that is a manual check on a Fedora Host.
- **No test runs a VM.** The tests run the real CLI, proxy, token service, Anthropic route and Control Room
  against fake external programs (`virsh`, `virt-install`, `qemu-img`, `podman`, `firewall-cmd`,
  `systemctl`, `curl` for GitHub and Anthropic) and a local TLS server standing in for
  `api.anthropic.com`, and CI installs and updates the RPM in a Fedora
  container and the .deb in an Ubuntu one ([CONTRIBUTING.md](CONTRIBUTING.md)). No test boots a VM (fw_cfg, the guest agent,
  the Safeguards at work), loads the VM networks' nftables rules into a kernel (that a VM
  reaches nothing but the resolver, the proxy and the token service), runs a Build with podman
  and bootc-image-builder (that `--build-container` makes the pristine fedora-bootc osbuild's
  buildroot, and what bootc still runs from the Image, is known from their source and
  documentation, not from a test), asks quay.io or pulls by digest (a fake plays quay.io's tag API), downloads the build VMs'
  image or checks a real Fedora signature or qcow2 header (fakes play `gpgv`, `setpriv` and
  `qemu-img`; a test runs the Host's own `gpg` and `gpgv`, when there are, on a throwaway key),
  boots a build VM (that libvirt and SELinux, with the policy module `agentbox` loaded, let
  QEMU use the socket of an unprivileged virtiofsd and the log channel's socket: the
  installation test reads the module's rules only from the policy `semodule` compiles in a
  container, where SELinux is disabled; that virtiofsd's sandbox works as `agentbox-buildvm`
  with its uid and gid maps on the loop-mounted output filesystem (whose SELinux labels it must
  accept), that `restorecon` labels the scratch disk as podman needs it,
  that the Fedora Cloud image runs `build-vm-run` from its seed with podman, btrfs and virtiofs,
  that bootc-image-builder makes a disk in the offline build VM from the images handed in under
  local names (loop devices in the guest, `--build-container` by a local name, nothing pulled),
  that skopeo imports an OCI layout under the name given and without network, that the archive
  `podman save` writes passes root's check (OCI media types, every blob in it, nothing after
  its tar's end), that qemu-img as `agentbox-buildvm` reads and writes the files root hands it as
  `/dev/fd/N`, and that the build network's rules hold in the kernel; the check and rewrite of a
  disk with a backing file or a data file run with the Host's own qemu-img where there is one
  (as the test's own user, `unshare` and `setpriv` played by fakes); fakes play `systemd-run`, `xorrisofs`, `skopeo`, `qemu-img`, `virsh create` and the VM, which
  runs the real driver against a fake podman),
  shuts down or reboots a Host with `libvirt-guests`, or lets the proxy
  resolve a real name (the proxy's tests give it the addresses a name resolves to, and allowed
  tunnels go to a local server instead). What GitHub and Anthropic enforce, such as a token's
  scope, is checked only as the request Agent Box sends.
- **A whole Ubuntu Host only by hand.** [`deb/host-test.sh`](deb/host-test.sh)
  ([docs/releasing.md](docs/releasing.md)), run as root on a fresh Ubuntu 26.04 VM with nested
  KVM before each Release that changes the Host side, is the only check of the Host on Ubuntu
  beyond the `.deb`'s container tests: it installs the package, sets the Host up with ufw
  inactive and active, runs a Base Build in real build VMs (recording the AppArmor evidence
  around their virtiofsd and log sockets), boots a VM and checks its resolver, proxy, direct-IP
  drop, VM secrets, Activity, Control Room and `import`, that the `nftables.service` drop-in
  restores both own tables, then reboots and powers off the Host (libvirt-guests, the VM
  network rules) and checks Network mode from a home network and from outside it, in two
  network namespaces on that VM.
