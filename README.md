# Agent Box

Run coding agents (Claude Code, Codex, OpenCode) on a home server without handing them
your machine, your network or your long-lived credentials.

Each agent works inside its own VM. A VM can only reach the internet through an
allowlist proxy on the Host, gets GitHub tokens that are valid for one repository and
one hour, and has a system disk that is thrown away on every reset. You drive the
agents from your laptop with [Orca](https://onorca.dev) and operate the box itself
from the Control Room in your browser.

The terms used here (Host, VM, Reset, Allowlist entry, Alert, …) are defined in
[GLOSSARY.md](GLOSSARY.md). How the pieces fit together is in
[ARCHITECTURE.md](ARCHITECTURE.md); the reasons behind the larger decisions are in
[docs/adr/](docs/adr/).

## What it protects against

Agent Box shrinks the blast radius of coding agents: each works in its own VM with only the
access its work needs.

- **Work and private kept apart**: different VMs, nothing shared between them but what both are
  given (the Allowlist entries a new Host starts with, an entry for every VM, the same GitHub
  owner, imported folder, Image, paired laptop or Claude account) and the Host's services every
  VM reaches
- **Least privilege**: allowlisted destinations, GitHub tokens for one repository and one hour
- **Rogue or manipulated agents** (prompt injection from a repo, issue or web page, or an agent
  that goes wrong)
- **Supply-chain attacks through packages** in the daily work in a VM (install scripts stealing
  tokens): a minimum package age, the VM bounding what malicious code reaches, and detection of
  known malware and exfiltration destinations at the proxy; building an Image is guarded by the
  minimum package age and pins, and runs in throwaway build VMs, not as root on the Host (unless
  the Setting `build_vm` is off on Fedora: on Ubuntu Builds run only in build VMs)
- **Credentials leaked by accident**: what a VM holds is narrow and, where it can be, short-lived

It trusts the machine it runs on, whoever administers it (not someone who only gets hold of that
access, such as a stolen Control Room session) and what they write into its Images (not the
packages a Build installs); it does not try to protect against a hostile admin, theft
of the machine or targeted attacks on the person running it. Where its protection stops short,
limit by limit, is in [What it does not protect
against](ARCHITECTURE.md#what-it-does-not-protect-against); to report a security hole privately,
see [SECURITY.md](SECURITY.md).

## Requirements

- Fedora, the current or the previous release (tested on Fedora 44), or Ubuntu 26.04 LTS (the
  whole Host checked by `deb/host-test.sh`), on a machine with KVM (AMD-V/VT-x enabled in the
  firmware): a home server, or the laptop you work on
- Enough memory for the VMs you want to run (each VM needs roughly 1 GB on top of
  what its projects use); for Builds in build VMs 16 GiB in all, with 8 GiB free while a
  Build runs (below that, Builds run as root on the Host on Fedora; on Ubuntu they fail, see
  [Builds in build VMs](#builds-in-build-vms))
- Free disk space for a Build under `/var/lib/agentbox`: 46 GiB with the default
  `system_disk_gib` of 30 (42 GiB for the first build VM, which builds the image, and 46 GiB
  for the second, which makes the disk; one runs at a time), and more as that Setting is
  raised: its value plus 16 GiB (see [Settings](#settings))
- Orca on your laptops, and on the Host (`/opt/Orca`) for the Observer, which reads the agents'
  status (the Images take Orca from its GitHub release, not from the Host)
- A GitHub App you own (see below) and a Claude subscription or API account
- In Network mode, the Host reachable from your laptops (home network or VPN)
- Ports 53 (TCP and UDP) and 443 (TCP) not held on all of the Host's addresses by another
  service: the VMs' resolver and proxy listen on the Host's address in each VM network

## Installing

Agent Box is delivered as **Releases**: one RPM per Fedora release ([ADR
0009](docs/adr/0009-agent-box-ships-as-a-fedora-rpm.md)) and a `.deb` for Ubuntu 26.04 LTS
([ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)). A Release is attached
to its GitHub release, unsigned, with a `SHA256SUMS` file, and anyone can download it. With `gh`
logged in as any GitHub account, on the Host.

On Fedora:

```sh
gh release download vX.Y.Z -R likt0r/askos -p '*.rpm' -p SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS                  # each file downloaded: OK
sudo dnf install ./agentbox-X.Y.Z-1.fc$(rpm -E %fedora).noarch.rpm
agentbox version
```

On Ubuntu 26.04 LTS (the `.deb`):

```sh
gh release download vX.Y.Z -R likt0r/askos -p '*.deb' -p SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS                  # each file downloaded: OK
sudo apt install ./agentbox_X.Y.Z_amd64.deb
agentbox version
```

Installing creates the service users and the directories, and opens, enables and starts
nothing. `sudo agentbox setup` then sets the Host up in one of two
modes:

```sh
sudo agentbox setup                                       # Local-only, the default
sudo agentbox setup --mode network --bind 192.0.2.8 --home-network 192.0.2.0/24   # Network mode
```

It writes the **Host setup** (`/etc/agentbox/host.json`), asks for the Control Room password
twice (at least 16 characters), creates the certificate and does the Host steps listed in
[ARCHITECTURE.md](ARCHITECTURE.md#setting-a-host-up): groups, the lists a new Host starts
with, the Host firewall and Agent Box's own port rules, the units, and the Control Room. Then:

```sh
sudo agentbox set-github-app <APP_ID> < key.pem   # a GitHub App (see below), checked with GitHub first
sudo agentbox build base                     # the first Build of the Base image, from the installed Release (10–20 min)
journalctl -fu agentbox-build@base           #   follow it until it says the Build is the current one
sudo agentbox create priv --owner <owner>    # a VM: network, Orca port, disks (see below)
sudo agentbox pair priv                      # start it and print its Pairing code
```

### Local-only and Network mode

| | Local-only (default) | Network mode |
| --- | --- | --- |
| Control Room | `https://127.0.0.1:8800` | `https://<bind>:8800` |
| Orca ports (6801–7054) | `127.0.0.1` only | every address, but the firewall lets only the home network through |
| SSH ports (2201–2454) | `127.0.0.1` only | every address, but the firewall lets only the home network through |
| Firewall | Agent Box's Own table is empty; the Host firewall is told only about the VMs' ports on their bridges | Agent Box's Own table accepts loopback and the home network on the Control Room's port, 6801–7054 and 2201–2454, and rejects everything else there and on 6768–7054 and 16768, IPv6 included; the Host firewall is told to match for the home network, and about the VMs' ports on their bridges |
| Pairing codes name | `127.0.0.1` | the bind address |
| Sign-in links name | `127.0.0.1` | the bind address |
| For | a laptop that is its own Host | a home server driven from laptops in the home network (or a VPN into it) |

Options of `agentbox setup`:

- `--mode local|network`; in Network mode also `--bind ADDRESS` (the Host's IPv4 address in the
  home network) and `--home-network CIDR` (e.g. `192.0.2.0/24`)
- `--web-port N`: the Control Room's port, 8800 by default, 1024 or higher: the Control Room
  runs without capabilities
- `--cert-name NAME`: the name the browser uses for the Host, put into the certificate
- `--owner-user USER`: the person who uses the Host, by default the user who ran `sudo`. They
  go into the group `libvirt` (control of every VM), and the Builds take Orca's Node runtime
  from their home; a service or system account is refused
- `--password-file FILE` or `--password-stdin` instead of the prompt, for scripted installs
- `--new-password`: set a new Control Room password (with `--password-file`/`--password-stdin`
  or the prompt); without it a password there stays, also with `--force`
- `--force`: replace an existing Host setup; the password stays
- `--json`

The Host setup and the password change only on the Host, never in the Control Room. Running
`sudo agentbox setup` again without options keeps both and does the Host steps again, changing
only what differs (after an update, or when a run stopped). To switch modes, run it with
`--force` and the new options: the Orca and SSH ports of the VMs and the firewall rules follow at once,
and the password stays as it is; a new one needs `--new-password`. An existing certificate
stays; delete `cert.pem` and `key.pem` in `/etc/agentbox/web` first if its names no longer fit.

### Signing in to the Control Room

The Control Room asks for its password. On the Host, `agentbox sign-in-link` prints a link that
signs a browser in without it, once and within two minutes:

```sh
xdg-open "$(agentbox sign-in-link)"      # the link alone on stdout; --json: url, expires, mode
```

Only root and the members of `libvirt` can run it (they control every VM anyway); a new member
gets a link only after `agentbox setup` and logging in again, which lets them record it in
Activity: without its Activity entry no link is made. The link
names the Control Room's address for the mode, in Network mode the bind address, and carries
its token after `#`, which the browser never sends to a server; the Host keeps only a hash of
it. Opening it gives an ordinary session as long as `session_hours`; a link that was used,
expired or is unknown is refused like a wrong password and counts towards the brake of five
failed sign-ins in 15 minutes. Activity records who made the link and the device and address
that used it, never the token. The password stays the other way in. A link is a session for
whoever opens it first, so do not paste it where others can read it.

Setup enables `libvirt-guests.service`, so a shutdown or reboot of the
Host shuts the VMs down instead of killing them: running VMs get a clean shutdown, all at
once, and are forced off after 60 seconds; Paused VMs keep their Pause; no VM starts at
boot, each starts on its first Orca connection as before. Do not stop or restart
`libvirt-guests.service` by hand: that shuts all running VMs down. On Fedora setup writes its
settings; on Ubuntu they are the libvirt package's defaults, which setup leaves alone.

### Updating

A newer Release is downloaded and checked the same way and installed over the old one:

```sh
sudo dnf upgrade ./agentbox-X.Y.Z-1.fc$(rpm -E %fedora).noarch.rpm   # Fedora
sudo apt install ./agentbox_X.Y.Z_amd64.deb                          # Ubuntu 26.04 LTS
agentbox version
```

An update never starts, stops, pauses or resets a VM and leaves the Host setup, Settings, the
VM registry, the lists, the certificate and the GitHub App as they are; the next Build uses the
new Release's Containerfiles, and a VM gets that Build at its next Reset. Automatic updates of
Agent Box itself are off (those of the agent tools in the Images are on, see [Tool
versions](#tool-versions)). What restarts and what does not, and how to remove Agent Box: [Updating a
Host](docs/releasing.md#updating-a-host) in docs/releasing.md.

### Unsupported platforms

- **Debian, Ubuntu releases other than 26.04 LTS and other distributions:** there is no package
  for them; each would add to the testing ([ADR
  0009](docs/adr/0009-agent-box-ships-as-a-fedora-rpm.md),
  [ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)).
- **macOS as the Host:** a Mac cannot be a Host today: the Host needs KVM, libvirt, systemd,
  nftables and a Host firewall that Agent Box's Adapter knows, none of which macOS has. A native Mac Host, with macOS's own services
  in their place, is decided and not built ([ADR
  0028](docs/adr/0028-a-mac-becomes-a-host-natively.md),
  [#302](https://github.com/likt0r/askos/issues/302)). A Mac works as a laptop that drives a
  Host in Network mode, with Orca and a browser.

### GitHub App

Create an app under *Settings → Developer settings → GitHub Apps* with webhooks off and
these repository permissions: Contents, Issues, Pull requests (read and write),
Checks and Commit statuses (read), Metadata (read). Nothing else. Install it on the
accounts and organisations whose repositories agents may work on, then set the
GitHub owners per VM: `sudo agentbox set-owners priv <owner>...`. Builds do not need the
App: they take the Containerfiles of the installed Release (see Images and Builds below).
For an organisation admin to install it from the link `agentbox github-app` shows, the App
must be installable by any account (*Where can this GitHub App be installed?*).

A Host can hold several Apps. Use one App per trust boundary: for example an App owned by an
organisation and installable only there, whose key its admins may hold, plus a personal App
for your private repositories. One App installed on both would let anyone with its key reach
the private repositories. Add each with `sudo agentbox set-github-app <APP_ID> < key.pem`.
There is nothing to map: for a repository, the token service asks the Apps in ascending App
ID and the first one installed there issues the token. If an App answers with anything but
"not installed" (an error, a revoked key), the request is refused rather than tried with the
next App. `agentbox github-app` lists every App with its installations and install link.

To rotate an App's key, generate a new private key on GitHub and run
`sudo agentbox set-github-app <APP_ID> < new-key.pem` with that App's ID. It signs a JWT with
the new key and asks GitHub for the App first; only if GitHub accepts it is that App's key
replaced (the other Apps stay), and the token service uses it from its next request on. Then
delete the old key on GitHub and the downloaded file. `sudo agentbox remove-github-app <APP_ID>`
removes an App and its key from the Host.

**Workflow changes.** Tokens never get the Workflows permission on their own, so GitHub refuses
an agent's push that touches `.github/workflows/`. To let one VM change one repository's
workflows for a few minutes, give each App the repository permission *Workflows* (read and
write) once, accept the new permission on each installation, then run
`sudo agentbox allow-workflows priv <owner>/<repo> [<minutes>]` (5 minutes by default, at most
60) or use the Access tab of the Control Room. `sudo agentbox end-workflows priv` ends it early.
A token issued during the grant stays valid for its hour
([ADR 0027](docs/adr/0027-workflow-rights-only-through-a-short-grant-on-the-host.md)).

Coming from a release with a single App: its key file `/etc/agentbox/github/app.pem` is no
longer read. Add the App again with `sudo agentbox set-github-app <APP_ID> < key.pem`, then
delete the old file: `sudo rm /etc/agentbox/github/app.pem`.

### Pairing Orca

```sh
sudo agentbox pair priv     # prints an orca://pair?... code
```

Add it as a new environment in Orca on your laptop. The code gives full access to the
VM, so only use it on your own devices. The Control Room reveals it only after an explicit
confirmation (`confirm: true` in the API).

Keep Orca on the laptop at the version in the VM's Image, and at least at 1.4.232: older
versions show a VM's dev servers in the built-in browser as pages of the laptop (see [Viewing a
dev server](#viewing-a-dev-server)). Every Build takes the newest Orca release that is at least
`package_min_age_days` old, or the one `orca_version` pins (see [Settings](#settings)); the
Control Room shows the Orca of each Image and VM and the one the next Build would take (see
[Tool versions](#tool-versions)). Updating Orca on the laptops and on the Host stays yours.

### Managing pairings

```sh
sudo agentbox pairings priv [--json]                  # Paired devices: paired / last seen, Observer marked
sudo agentbox revoke-pairings priv --confirm priv     # new Orca identity: every device must pair again
```

Orca (checked in its 2026 desktop build) has no CLI or RPC command to list or remove
Paired devices; only its desktop GUI does. Agent Box therefore reads Orca's device registry
(`orca-devices.json` in its data directory in the VM) through a fixed wrapper in the Image
(`agentbox-devices`, run by the guest agent, no shell, tokens never leave the VM). **Orca
does not support removing a single device to Agent Box**: `agentbox unpair <vm> <device>`
only says so (and refuses the Observer). Use `revoke-pairings` instead: it stops Orca
in the VM, deletes its device registry and key, and starts it again, so Orca has a new
identity and every device (also those only reading) must pair again with a new code.
Running agent terminals may be interrupted by the restart. The Host re-pairs itself as
Observer automatically when it was one (otherwise `agentbox observe <vm>`).

## Day to day

```sh
agentbox status                     # VMs, memory, agents; warns when the Maintenance window's timer is missing
agentbox create lab --owner likt0r --copy-allowlist-from priv   # a new VM
agentbox delete lab --confirm lab   # delete a VM, its Data disk is archived
agentbox set-memory lab 32768       # memory limit in MiB, from the VM's next start or Restart
agentbox set-container-image-cleanup lab off   # or on, and --days 14 (1 to 365)
agentbox set-hold-time lab 0        # its own hold time (0 to 120 s; 0 refuses at once); unset-hold-time lab: the Setting
agentbox set-env lab DATABASE_URL=postgres://db.example/app   # a VM variable, from the next start or Restart
agentbox env lab                    # the VM's VM variables and the names of its secrets
agentbox set-secret lab NPM_TOKEN   # a secret, its value typed without echo (or on stdin)
agentbox add-ssh-key lab ~/.ssh/id_ed25519.pub   # an SSH key for the VM (or on stdin)
agentbox set-ssh lab on             # SSH access: ssh -p 22NN agent@127.0.0.1 (agentbox ssh lab)
agentbox remove-ssh-key lab SHA256:…   # takes the key out at once, ends every SSH session
agentbox blocked priv               # what a VM tried to reach and was refused, or the proxy holds
agentbox allow priv docs.rs         # add an Allowlist entry for one VM
agentbox forbid priv ads.example --for 7d   # refuse it at once for a week: no hold, no notification
agentbox allow all crates.io --for 8h --note "Rust crates"   # for all VMs, for 8 hours
agentbox allow priv --regex '^mirror[0-9]+\.vendor\.example$'  # a Regex entry: shows what it would allow
agentbox allow priv --regex '^mirror[0-9]+\.vendor\.example$' --confirm-pattern   # ... and adds it
agentbox allowlist priv             # what applies to a VM: remaining time, uses in 24 h, note
agentbox extend priv docs.rs --for 1h   # a temporary entry runs an hour longer
agentbox disallow priv docs.rs      # remove it; open tunnels to it are closed
agentbox open-web priv 30           # open web for 30 minutes
agentbox alerts priv                # suspicious destinations a VM tried
agentbox mark-seen priv             # its Alerts so far count as seen
agentbox check-domain example.com   # a domain's Signals and why
agentbox watchlist                  # the hand-maintained Watchlist and the Feeds' state
agentbox watch-add drop.example --category exfil --source "incident 11/2026"   # a new Watchlist entry
agentbox watch-remove drop.example --force   # remove one (strong categories only with --force)
agentbox watch-add --regex '^npm-[a-z]+\.(com|net)$' --category phishing   # a family of lookalikes
agentbox check-regex harmless --regex '^ci[0-9]+\.example$' ci7.example   # can it be an entry, does it match
agentbox legitimate                 # the Legitimate domains, the Host's and the built-in ones
agentbox legitimate-add pnpm.io --note "pnpm registry"   # no pattern Signals or Feed hits for it
agentbox mark-harmless foo.example  # a false positive: no more Alerts or Pauses (blocking stays)
agentbox reset priv                 # fresh system disk, data disk kept
agentbox import priv ~/projects/foo # copy a folder into the VM, unpacked: ~/code/foo there
agentbox import priv ~/projects/foo clients/foo-new   # ... to ~/code/clients/foo-new
agentbox images                     # Images, their Builds, which VM uses and is pinned to which, tool versions
agentbox containerfile rust         # the Containerfile of an Image in the installed Release (its next Build)
systemctl start agentbox-versions   # check now what a new Build would bring (the Maintenance window does it daily)
systemctl list-timers agentbox-maintenance   # when the next Maintenance window runs (maintenance_time)
journalctl -u agentbox-maintenance  # what the last Maintenance windows did, step by step
agentbox update-now --reset priv    # Update now: check, build every Image with an update, then reset priv
agentbox build base                 # rebuild the Base image now (--all: every Image)
agentbox build base --reset priv    # Update: rebuild, then reset priv onto the new Build if it succeeded
agentbox build-log base             # the running or newest Build's log (--json --after-cursor C)
agentbox set-image priv base --build 20261101-1530   # back to an earlier Build at the next Reset
agentbox set-image priv rust        # another Image, always its current Build, at the next Reset
agentbox set-claude-token priv      # store a token from `claude setup-token`, checked first
agentbox remove-claude-token priv   # priv's next request to Anthropic is refused
agentbox github-app                 # where each GitHub App is installed, owners without one, install links
agentbox github-tokens priv         # repositories priv got tokens for, refused requests
agentbox allow-workflows priv likt0r/askos 10   # for 10 minutes priv's tokens for it may change workflows
agentbox end-workflows priv         # end that Workflow grant now
agentbox set-github-app 123456 < key.pem   # add an App or replace its key, checked with GitHub first
agentbox remove-github-app 123456   # the token service no longer uses this App
agentbox pair priv                  # current Orca pairing code (starts the VM if needed)
agentbox pairings priv              # the VM's Paired devices
agentbox logs priv                  # the VM's journal, current boot, last 200 entries
agentbox logs priv --unit agentbox-orca.service --since -1h
agentbox logs priv --priority err --grep timeout --boot all --json
agentbox activity                   # Activity: sign-ins, actions, Alerts, GitHub tokens, Builds, Resets
agentbox activity --kind alert,github --vm priv --since -7d --search likt0r
```

`agentbox logs` filters: `--unit`, `--priority`, `--since`/`--until` (`-30min`, `-2h`,
`today`, `2026-10-29 10:00`), `--boot current|all`, `--grep`, `--lines` (1–5000),
`--after-cursor` (continue after the `cursor` of an earlier `--json` answer).

Allowlist entries apply to one VM (`allow <vm> …`) or to all VMs (`allow all …`) and cover
subdomains. Without `--for` an entry is permanent; `--for 15min|1h|8h|7d` makes it a
Temporary allowlist entry (`--temporary`: the default duration, one hour), `--note TEXT`
says why it is there. Allowing a domain that is already allowed never shortens its entry.
`extend <vm|all> <domain> --for D` adds time to a temporary entry, `make-permanent` drops its
expiry, `set-note` changes the note, `disallow` removes it. Strong Signals always block a
destination, whatever allows it: the proxy checks every connection, also for a domain entry
([ADR 0021](docs/adr/0021-strong-signals-always-block.md)), and closes open tunnels to a
destination that gains one (a Feed update, a new Watchlist entry). So `allow`, `extend` and
`make-permanent` refuse a destination with strong Signals, also with `--force`, and say how to
lift the Signal instead (below); `agentbox check-domain <domain>` shows where each comes from.
While the Watchlist cannot be read, they take a destination only with `--force`, unchecked: which
Signals are strong is unknown then, and the proxy lets nothing through until it is fixed. The
Control Room never passes `--force`. A destination that is not allowed is not refused at
once: the proxy holds the connection for up to `hold_seconds` (30 s by default, or the VM's own,
`agentbox set-hold-time <vm> <seconds>`, also on the VM's page), the Control Room notifies you
(“<vm> wants <domain>”), and “Allow…” in the VM's blocked list, which a click on the notification
opens with the destination's Allow dialog, or `agentbox allow`, lets the waiting connection
through; `agentbox blocked <vm>` marks it `HELD until …`.
A program with a shorter timeout of its own gives up earlier and gets through when it tries
again. Destinations with strong Signals or on the Watchlist are never held, and in Open web
nothing is. A destination you do not want gets a **Forbid** instead: “Forbid…” next to “Allow…”,
or `agentbox forbid <vm> <domain> [--for D|--temporary] [--note TEXT]`, refuses it and its
subdomains for that VM at once, with no hold and no notification, also in Open web, for the
durations an entry has or permanently ([ADR 0024](docs/adr/0024-the-more-specific-of-an-allowlist-entry-and-a-forbid-wins.md)).
`agentbox forbids [<vm>]` lists them with the connections refused in 24 hours; `forbid-extend`,
`forbid-make-permanent`, `forbid-set-note` and `unforbid` change or remove one, as for an entry,
and once it expires or is removed the destination is held and notified again. Of a Forbid and
an Allowlist entry the more specific one wins: a domain over a pattern, a longer domain over its
parent, at the same domain one VM's over all VMs'. So `forbid priv gist.github.com` keeps priv
from it although `github.com` is allowed for all VMs, and an entry `api.gist.github.com` would let
that one host through again. Forbidding replaces the VM's own entry of the same domain, and
allowing a domain for one VM lifts its Forbid of that domain. A new Host starts with entries for all VMs
(`proxy/allowlist.json`), among them `claudeusercontent.com`, so claude.ai artifacts load in every VM
without Open web; a subdomain the threat-intelligence Feed lists there stays blocked, with an
Alert.

An Alert with a strong Signal also pauses the VM within seconds
([ADR 0022](docs/adr/0022-a-root-watcher-pauses-a-vm-on-a-strong-alert.md)): an agent that
tried to reach a known exfiltration or malware host is likely following planted instructions.
`agentbox-alert-watch.service` (root, enabled by `agentbox setup`) reads the proxies' Alerts and
pauses only the VM whose own proxy raised it; weak Signals (young domains, `payload`, odd
names) never pause. It is an ordinary Pause: `agentbox status` shows the VM as paused,
`agentbox describe` and the Control Room as paused by an Alert, with the destination; Activity
records it (`alert.paused`), and `agentbox start <vm>` or the next Orca connection resumes it;
look at what the agent was doing first, since the next attempt pauses it again. `sudo agentbox
set-settings alert_action=none` turns the Pause off (the destination stays blocked); a Harmless
mark stops the Alert of a false positive and so its Pause.

An entry can also be a pattern, a **Regex entry**: `--regex PATTERN` in place of the domain,
in every command of the four lists (Allowlist, Watchlist, Legitimate domains, Harmless marks),
also to remove or change it ([ADR 0013](docs/adr/0013-regex-entries-in-every-list.md)). It
matches the whole host name (`re.fullmatch`, lowercase), not subdomains of its own accord. A
pattern has at most 200 printable ASCII characters without spaces and no uppercase letters,
backreferences, lookarounds or quantifiers inside a repeated group (for
`^([a-z0-9-]+\.)+example\.org$` take a domain entry, or `^[a-z0-9.-]+\.example\.org$`), and must match none of a
fixed sample of unrelated hosts (`.*\.com` is refused; on the Watchlist it is fine, a broad
pattern there only raises false Alerts). Like a domain entry, a regex Allowlist entry never
allows a destination with strong Signals and nothing while the Watchlist cannot be read;
`--force` does not apply to it. `allow --regex` first lists the hosts of the
scope's proxy log of the last 7 days the pattern would allow and adds it only with
`--confirm-pattern`; `agentbox check-regex` tells whether a pattern can be an entry of a list
and which hosts it matches. A regex Legitimate domain lifts only weak Signals. A stored
pattern the rules refuse (a hand edit, or stricter rules in a later Release) counts as nothing,
on the Watchlist makes the proxy let nothing through, and is listed with the reason until you remove it. In the Control
Room, the add form of each list switches between *Domain* and *Regex*; a test field checks a
pattern as adding it would and says whether a host matches it. For the Allowlist the same check
shows the preview, and the entry is added only after the confirmation, which a changed pattern
or scope takes back. Regex entries are marked as such and show their pattern verbatim.
When a temporary entry expires, new connections are refused but tunnels already open keep
running; a timer removes expired entries every minute and records each in Activity
(`agentbox-allowlist-expire.timer`). Removing an entry, or the end of Open web, closes the
tunnels that nothing else allows any more
([ADR 0005](docs/adr/0005-ending-access-closes-only-disallowed-tunnels.md)); a strong Signal the
destination gains, or a Watchlist that cannot be read, closes them as well.

The hand-maintained Watchlist and the Legitimate domains are records on the Host
(`/etc/agentbox/watchlist.json`, `legitimate.json`), edited with the CLI or in the Control
Room's Watchlist view, and every change is recorded in Activity
([ADR 0009](docs/adr/0009-watchlist-and-legitimate-domains-live-on-the-host.md)).
`watch-add <domain> --category C` takes `exfil`, `c2`, `tunnel`, `paste`, `phishing`,
`blockchain` (strong) or `payload` (weak), plus `--source` (the incident) and `--note`;
`watch-set-note` and `legitimate-set-note` change notes. A Legitimate domain gets no pattern
Signals except the blockchain pattern (`rpc.`, `mainnet`, `infura`, …), and Feed hits for it and its
subdomains do not count — except the built-in user-content hosts (`github.io`,
`githubusercontent.com`, `claudeusercontent.com`), whose subdomains serve what anyone publishes:
Feed hits on those count, whatever Legitimate entry covers them (also the `claudeusercontent.com`
entry a Host set up earlier has from its starting list). The Feeds are stored as fetched, so this
takes effect, and ends, at once. Lifting a strong Signal is the only way to let its destination
through, so changes that would lift strong Signals need `--force`, and only the CLI on the Host
passes it:
- removing a Watchlist entry of a strong category, or lowering it to `payload`;
- adding a Legitimate domain that has strong Signals itself or has threat-intelligence entries
  at or below it (also ones a Legitimate domain of the Host lifts now), or any while the
  threat-intelligence list has not been fetched yet.

Nothing lifts the blockchain pattern, a raw IP or a metadata address, nor a Feed hit below a
built-in user-content host: a false positive there stays blocked in every VM until the Feed drops
it ([ARCHITECTURE.md](ARCHITECTURE.md#what-it-does-not-protect-against)).

The built-in Legitimate domains (registries and vendors such as `github.com`) cannot be
removed. The Release's `proxy/allowlist.json`, `proxy/watchlist.json` and
`proxy/legitimate.json` only fill a new Host: the first `agentbox setup` writes each one where
the Host has no record of that list. Later changes to them do not reach an existing Host, and a
record a Host set up already lost is not refilled from them: `agentbox setup` warns about it on
every run (restore it from a backup).

While the Watchlist cannot be read (`watchlist.json` broken, also in a single entry, or
missing), the proxy lets nothing through,
Allowlist entries included, closes every tunnel, and `open-web` is refused: every VM stands
still until the file is fixed, and then works again without a restart. `agentbox watchlist` and
the Control Room's Watchlist view say why. A missing `watchlist.json` is created again only by
`watch-add --force` on the Host, the admin's repair path: it lets the proxy pass connections
again, so the Control Room cannot.

`agentbox create <name>` takes `--image` (an Image with a Build, `base` by default), `--memory-mib` (default
26624, at most the Host's memory), `--data-disk-gib` (default 300), `--owner` (repeatable)
`--container-image-cleanup on|off` and `--container-image-cleanup-days` (defaults from the Settings: on, 7),
`--copy-allowlist-from <vm>` (a one-time copy of that VM's own Allowlist entries;
deleting a VM removes its own entries) and `--copy-ssh-keys-from <vm>` (a one-time copy of
that VM's SSH keys; SSH access stays off, see [SSH into a VM](#ssh-into-a-vm)). Names are 2 to 16 characters of `a-z`, `0-9` and `-`,
start with a letter and cannot be changed later; words the CLI or the Control Room use
themselves (`off`, `all`, `status`, `login`, `settings`, `v1`, …) are refused. The VM gets the
lowest free network number and the Orca port 6800 + that number. It is not started:
`agentbox pair <name>` starts it and prints the Pairing code.

`agentbox import <vm> <folder> [<target>]` copies a folder of the Host into a VM, unpacked, to
`~/code/<target>` there (on the Data disk, so it stays after a Reset; default target: the
folder's name; missing parents are created), for instance a repository with work in progress
that should go on in the VM ([ADR
0015](docs/adr/0015-folders-go-into-a-vm-as-a-read-only-tar-disk.md)). Of a Git repository it
takes the whole `.git` (branches, stashes, unpushed commits) and every file Git does not
ignore (`git ls-files --cached --others --exclude-standard`), so `node_modules`, `.venv` or an
ignored `.env` stay on the Host; of a folder without Git everything. A linked worktree (`.git`
is a file) is refused: import its main repository. Symbolic links stay links; links leading
out of the folder and special files are skipped and named. Under `sudo` the folder is read
with your rights, not root's. An existing target is refused and nothing is overwritten; hooks
in `.git/hooks` (also of nested repositories and submodules) other than the `*.sample` files
are removed. A VM that is off is started, a paused one is refused. The Host packs the folder
into a tar file, attaches it to the VM as a read-only disk for as long as the VM unpacks it
and deletes it afterwards. The source stays on the Host: delete it yourself once the VM has
it. VMs whose Build predates the command need a new Build and a Reset first (`agentbox build
base --reset <vm>`). There is no free-space check in the VM and no scan for secrets: what the
folder holds, the VM gets.

`agentbox set-container-image-cleanup <name> [on|off] [--days N]` turns the VM's Container image
cleanup on or off and sets its days (1 to 365), in any state of the VM; `describe` shows both. A
record without them means on and 7 days.

A reboot inside a VM (`sudo reboot` in a terminal there) turns the VM off instead of booting
it again: the next Orca or SSH connection, `agentbox start` or `agentbox pair` starts it, and
`agentbox status` shows it as shut off until then. The VM reads its SSH keys, VM variables,
secrets and Claude placeholder from the Host only when it starts, so a reboot that kept it
running would bring back what it started with, a key removed meanwhile among it; a start
always reads the current ones. A VM that was running when `agentbox regenerate` defined it
again after an update of Agent Box gets this from its next start; until then a reboot inside
it still boots it again.

`agentbox set-memory <name> <mib>` changes the memory limit later, within the same bounds
as `create` (1024 MiB up to the Host's memory). It writes the record and the VM's libvirt
definition at once and says when the limit applies: a VM that is off gets it at its next
start; a running VM keeps running with its current memory until its next Restart or Reset
(`agentbox restart <name>`), or until a reboot inside it turns it off (above). A paused VM is
refused, because its saved memory belongs to the old definition: start it first. The Control
Room changes it in the VM's Configuration tab (`PUT /api/v1/vms/<name>/memory`).

`agentbox set-env <name> NAME=VALUE [NAME=VALUE ...]` adds or changes **VM variables**:
environment variables for `orca serve`, the agents and terminals it starts, and login shells
in that VM (a `DATABASE_URL`, a tool's mode). `--replace` makes the given ones the whole list
(`set-env <name> --replace` alone removes them all), `agentbox unset-env <name> NAME ...`
removes some, `agentbox env <name>` shows them. They are not secret: `describe`, the Control
Room and Activity show them. Like the memory limit they apply when the VM starts next; a
running or paused VM keeps the variables it started with until its next Restart or Reset (a
running one until a reboot in it). Names a Safeguard or Agent Box itself reads are refused
(`npm_config_ignore_scripts`, `PATH`, `NODE_OPTIONS`, `LD_*`, `AGENTBOX_*`, everything in the
Image's `DefaultEnvironment`, ...), so a VM variable never switches a Safeguard off; other
names, `npm_config_registry`, `UV_INDEX_URL` or proxy variables such as `HTTPS_PROXY` among
them, are fine. At most 64 variables,
names of `A-Z`, `a-z`, `0-9` and `_` up to 64 characters, values up to 4 KiB without line
breaks. The Control Room edits them as a table in the VM's Configuration tab
(`PUT /api/v1/vms/<name>/env`, which replaces the whole list; requests there are limited to
8 KiB).

`agentbox set-secret <name> NAME` adds a **VM secret** or replaces its value: a credential the
project needs in that VM (an API key for a staging service, a registry token, a database
password). The VM gets it like a VM variable, from its next start or Restart, but the Host
never shows or logs the value: it is read from stdin (typed without echo on a terminal, or
piped in), never from an argument, so it stays out of shell history and `ps`; `describe`,
`agentbox env`, the Control Room and Activity name the secret only. The record holds the
names, the values live only in `/var/lib/agentbox/vm-secrets/<name>.secrets`.
`agentbox unset-secret <name> NAME` removes one. Secrets follow the name rules of VM variables,
the 64 count both together, and no name is both a VM variable and a secret. The Control Room
lists them as `••••` in the VM's Configuration tab and can set, replace or remove one, never read it
(`PUT` and `DELETE /api/v1/vms/<name>/secrets/<NAME>`). A secret protects the value on the
Host, not from the agent in the VM: code there can read it, and send it out only where the
Allowlist lets it. The Claude token is different: it never enters the VM.

`agentbox delete <name> --confirm <name>` stops the VM and removes everything the Host
had for it. The System disk is deleted; the Data disk is moved to
`/var/lib/agentbox/archive/<name>-data-<time>.qcow2`, or deleted with `--delete-data-disk`.
An interrupted delete is finished by running it again. To bring an archived Data disk back,
create the VM again and, before its first start, move the archived file over
`/var/lib/agentbox/vms/<name>-data.qcow2`.

In the Control Room API, `POST /api/v1/vms` takes `name`, `image`, `memory_mib`,
`data_disk_gib`, `github_owners` and `copy_allowlist_from`; `DELETE /api/v1/vms/<name>` needs
`{"confirm": "<name>"}` and takes `"delete_data_disk": true`. Both answer with the JSON of
`agentbox create|delete --json`.

Pairings in the API: `GET /api/v1/vms/<name>/pairings` answers with the JSON of `agentbox
pairings --json`; `POST /api/v1/vms/<name>/pairings/revoke` needs `{"confirm": "<name>"}`;
`POST /api/v1/vms/<name>/pairings/remove` takes `{"device": "<id>"}` and is always refused (see
above); `POST /api/v1/vms/<name>/pairing-code` reveals the Pairing code only with
`{"confirm": true}`.

Credentials are read from stdin by the CLI and from the request body by the Control Room,
and never shown again: not in output, error messages, logs or Activity.
`agentbox set-claude-token <vm>` takes the token from `claude setup-token`, checks it with
one minimal request to Anthropic and replaces the VM's token only if Anthropic accepts it.
The token stays on the Host and never enters the VM: the VM's Claude Code sends its requests
to the Anthropic route of the token service on the Host (`http://host.agentbox:9101`) with a
placeholder that works nowhere else, and the route adds the real token on its own TLS
connection to `api.anthropic.com` ([ADR 0023](docs/adr/0023-the-claude-token-stays-on-the-host.md)).
A new token is used from the VM's next request on, without a restart; a request already
streaming finishes with the old one. `agentbox remove-claude-token <vm>` removes it the same
way, so the VM's next request is refused; Anthropic is not asked, so revoke the token there
too if it should stop working everywhere. Activity shows one line per request (model,
duration, size, Anthropic's request ID) and every refusal. `agentbox set-github-app <APP_ID>` takes an
App's private key (`.pem`) the same way, adding the App or replacing its key.
`agentbox github-app` lists every App's installations with the VMs whose GitHub owners rely
on each, the owners of VMs where no App is installed, and each App's link for installing it.
An App GitHub cannot be asked for (a revoked key, an error) is listed with its error and counts
as installed nowhere: its owners show as missing until it is fixed, and the token service
refuses there too. `agentbox github-tokens <vm>` lists, per
repository, the tokens the VM got and its refused requests with the reason; it takes
`--since`, `--until` and `--lines` (default 1000) like `activity`. In the Control Room API,
`PUT /api/v1/vms/<vm>/claude-token` takes `{"token": "..."}` (`DELETE` removes it), `PUT /api/v1/github-app` takes
`{"app_id": "123456", "private_key": "-----BEGIN ..."}`, and they, `GET /api/v1/github-app` and
`GET /api/v1/vms/<vm>/github-tokens?since=-7d&lines=200` answer with the JSON of the command.

The Allowlist in the Control Room API: `GET /api/v1/allowlist` lists every entry
(`?vm=<vm>`: those that apply to a VM, `?vm=all`: those for all VMs) as `agentbox allowlist
--json` does, with `scope`, `expires`, `remaining`, `expired`, `note`, `added`, `added_by` and
`uses_24h`. `POST /api/v1/allowlist` takes `scope` (a VM or `all`), `domain`, `duration`
(`15min`, `1h`, `8h`, `7d`, `default` for the default temporary duration, or `permanent`, the
default) and `note`; this is also how a blocked domain is allowed from a VM's blocked list.
Under `/api/v1/allowlist/<scope>/<domain>`, `POST .../extend` takes `duration`,
`POST .../make-permanent` takes nothing, `PUT .../note` takes `note`, and `DELETE` removes the
entry. Destinations with strong Signals are refused with the reason (HTTP 409,
`domain_suspicious`): no entry lets them through, only lifting the Signal on the Host does.

### SSH into a VM

A VM has no SSH access until you turn it on, on the Host or in the Control Room's Access tab of
the VM ([ADR 0020](docs/adr/0020-ssh-into-a-vm-through-its-own-host-port.md)). There you add a key
by its `.pub` file or as pasted text, remove one, copy the keys of another VM once ("Copy keys
from VM", also in the dialog that creates a VM), and copy the connection help: the `known_hosts`
line, the block and the command, as `agentbox ssh-config` prints them for that VM. On the Host:

```sh
sudo agentbox add-ssh-key lab ~/.ssh/id_ed25519.pub   # or: ... add-ssh-key lab < key.pub, --name NAME
sudo agentbox add-ssh-key lab --mine                  # your own ~/.ssh/*.pub, after you confirm them
sudo agentbox add-ssh-key lab --from priv             # a one-time copy of priv's SSH keys
sudo agentbox set-ssh lab on                          # the SSH port 2200 + network number opens
sudo agentbox ssh lab                                 # port, host key fingerprint, known_hosts line, keys
agentbox ssh-config > ~/.ssh/agentbox.conf            # a block per VM with SSH access: ssh lab.agentbox
agentbox ssh-config --known-hosts > ~/.ssh/known_hosts.agentbox     # their host keys
ssh lab.agentbox                                      # wakes the VM if it is off
sudo agentbox remove-ssh-key lab SHA256:…             # the key stops working, every SSH session ends
```

Put `Include agentbox.conf` once at the top of `~/.ssh/config`, before any `Host` line (an
`Include` further down counts only for the `Host` block it stands in). Run both `ssh-config`
lines again after turning SSH access on for another VM. After an update, `sudo agentbox regenerate` writes the public host keys of VMs that had SSH access before. Each block names the VM
`<vm>.agentbox` and sets `HostName`, `Port`, `User agent`, `ForwardAgent no`, `ForwardX11 no`,
`StrictHostKeyChecking yes` and `UserKnownHostsFile ~/.ssh/known_hosts.agentbox`, so `ssh`
talks only to the host key the Host made and offers the VM neither your agent nor your
display (the first value `ssh` finds wins, so `ssh -A`, `ssh -X` or an earlier
`Host *` with `ForwardAgent yes` overrides it: keep `Include` at the top). The host key is keyed on `HostKeyAlias <vm>.agentbox`, not on the address and port:
after switching the Host between Local-only and Network mode only `HostName` changes, so run
the first line again and keep `known_hosts.agentbox`. `ssh-config lab` gives only `lab`'s block,
`--json` the same parts for a script. `ssh-config` runs for root and the members of `libvirt`;
it writes nothing, Agent Box never writes into your home. From another machine in Network
mode, copy both outputs into the same two files there (`HostName` is then the Host's address
in the home network). Tools that take neither the config file nor an alias reach the SSH port
directly, `ssh -p 2203 -o HostKeyAlias=lab.agentbox agent@127.0.0.1`.

Each VM has its own SSH port, 2200 + its network number (`agentbox ssh` names it), reachable
where its Orca port is: on `127.0.0.1` in Local-only, also from the home network in Network mode
(see [the two modes](#local-only-and-network-mode)). The Own table and the Adapter's openings
for the SSH ports are loaded by `agentbox regenerate` and before `set-ssh` opens one, so an
update needs no `setup` for them.
A connection wakes the VM like an Orca connection
and is recorded as its Actor `SSH (<address>)`. You log in as `agent`, the user Orca and the
agents run as, only with a key; `ssh -L` works, remote and agent forwarding do not. A session,
and a single command (`ssh lab.agentbox 'cargo build'`), has the variables the Image sets for
every service in the VM (`RUSTUP_HOME`, `JAVA_HOME`, `PLAYWRIGHT_BROWSERS_PATH`, ...). Allowed
keys: Ed25519, ECDSA, their security-key forms (`sk-…`) and RSA of 3072 to 16384 bits, one line
of a `.pub` file without options (`command=`, `from=`), at most 16 per VM; the comment becomes
the key's name unless `--name` gives one. `add-ssh-key lab FILE` reads FILE with your rights,
not root's (as the user who ran `sudo`), so a file you cannot read is refused even under `sudo`,
and only a regular file: a FIFO or a folder is refused at once.

Keys belong to one VM: a key that may enter `lab` does not enter `priv` until you add it there
too. Two ways save typing it again. `add-ssh-key lab --from priv` copies every key of `priv`
into `lab` once; nothing links them afterwards, so a key you add to or remove from `priv`
later stays in `priv` (`create lab --copy-ssh-keys-from priv` does the same for a new VM).
`add-ssh-key lab --mine` reads your own `~/.ssh/*.pub` with your rights, not root's (the
`~/.ssh` of the user who ran `sudo`, as `agentbox import` reads a folder), shows the keys it
found and adds them after you answer `y`; `--yes` adds them without asking, and without a
terminal or with `--json` it needs `--yes`. Both add each key as `add-ssh-key` adds one, by the
same rules and the same limit of 16: a key refused (an RSA key under 3072 bits, a DSA key, a
file you cannot read) or one the VM has already is named with the reason and left out, the
others go in, and each key added is an entry in Activity.

The host key is made by the Host once per VM and
stays the same across every Reset, so `ssh` never asks you to answer "yes" or warns about a
changed host key. Every change applies at once: a running VM takes a new key, a removed key or
SSH access turned off without a Restart, a paused VM when it resumes, a VM that is off at its
next start. A reboot inside a VM turns it off (from its next start after `regenerate` defined
it again, above), so a key removed while it ran cannot come back with that reboot: the next
start reads the current keys. Removing a key ends every open SSH session of the VM (the Host
cannot tell which session used which key), and so does `set-ssh <name> off`, which also closes
the port at once and keeps the keys. A VM whose Build lacks the wrapper that applies a change
in the VM (`agentbox-ssh`) cannot take one while it runs: the command saves it and fails with
`ssh_missing`, and the VM keeps its keys until a Reset onto a newer Build. A running VM that
does not take a change (its guest agent does not answer, for instance) gets it later: the
command saves it and fails with `ssh_pending`, and each SSH connection hands it over first and
is refused until the VM takes it; Orca connections go on. Turning SSH access on or off and
adding or removing a key are recorded in Activity, a change saved but not applied yet as that
change with why it waits; each connection is not.
An open SSH session postpones the automatic Reset of its VM like a connected Orca client
(reason `ssh-connected`), and `agentbox describe` lists it among the VM's devices, marked SSH.
Deleting the VM deletes its keys and host key.

### Viewing a dev server

A dev server an agent starts in a VM (`npm run dev`, `nuxt dev`, …) is opened in Orca's
built-in browser on the laptop: in the worktree's Ports panel, **Open in Browser** on the
port, or `http://localhost:<port>` in a new browser tab of the VM's workspace. The page is
shown on the laptop, but Orca carries its connections through the pairing connection and
`orca serve` makes them inside the VM, so `localhost` is the VM and no port of the VM is
opened on the Host. The laptop's own browser cannot reach it. Orca's setting *Remote server
workspaces* stays on *This device* (the default); rendering on the server is not available
with `orca serve`.

Whatever the page loads from the internet (fonts, CDNs, APIs) is fetched by the VM through
the proxy, so the Allowlist applies as to everything else: only HTTPS to allowed domains
gets through, and what is missing shows up in `agentbox blocked <vm>` and needs an Allowlist
entry or Open web.

This needs Orca 1.4.232 or later on the laptop. Older versions show these tabs as pages of
the laptop, where `localhost` is the laptop ("Can't reach 127.0.0.1:3000"), and their Ports
panel offers only the system browser. A tab opened before the update stays that way; open
it again.

### Containers in a VM

Agents run containers with the agent's rootless Podman. `docker` is Podman under that name
(`podman-docker`), so `docker run` and `docker build` are `podman run` and `podman build`.
`podman compose` and `docker compose` both run [Docker Compose](https://docs.docker.com/compose/)
(the `docker-compose` CLI plugin), which builds and starts containers through the agent's
Podman socket. Tools that use the Docker API reach that socket through `DOCKER_HOST`, which
is set for services and shells. Short image names such as `postgres:16-alpine` resolve to
docker.io, as with Docker (`/etc/containers/registries.conf.d/50-agentbox.conf`), not to
Fedora's registries first.

The agent's Podman storage lives on the VM's Data disk, so Container images, containers and
volumes survive a Reset; containers that ran before it come back stopped, and `docker compose
up` reuses what is there instead of downloading every Container image again. The Data disk
keeps the agents' transcripts too, so opencode's sessions survive a Reset; its logins do not
and are removed at every start.

Containers and builds need no settings. They resolve names through the VM's resolver, the
Host, so every connection they open goes to the Host's proxy like the rest of the VM's, and
the Allowlist applies as to everything else. There are no proxy variables in the VM, so
compose services call each other by name over plain HTTP (`http://api:8080`) as they do
anywhere else, and Compose builds, `podman build` and image builds through the Docker API
(docker-py, Testcontainers) reach the internet the same way.

Only TLS to port 443 gets through, so a Dockerfile must fetch packages over HTTPS from
allowlisted mirrors. A blocked destination shows as a refused TLS handshake (`curl` reports
`tlsv1 alert access denied`) and in `agentbox blocked <vm>`. A connection to any other port
of the Host is refused at once (`Connection refused`), and so is plain HTTP to any destination,
since every name resolves to the Host. That hits Debian's and Ubuntu's default `http://` apt
sources. Switch them before the first `apt-get`, in a base image that already has
`ca-certificates` (`node`, `python` and `buildpack-deps` do, `debian` does not):

```Dockerfile
RUN sed -i 's|http://|https://|g' /etc/apt/sources.list.d/* /etc/apt/sources.list 2>/dev/null; \
    apt-get update
```

Every hour the Host runs the **Container image cleanup** in each running VM that has it on (7
days by default): it removes the Container images no container uses, running or stopped, that
were not pulled, built or used to create or start a container for more than that many
calendar days. A Container image the cleanup has not seen used counts as used when it first
sees it, and one a container uses counts as used at every run, so it stays for that many days
after its last container is removed. It never removes containers or volumes. Runs that
removed something or failed are in Activity; a VM that keeps failing the same way is recorded
once, not every hour.

### Browser tests in a VM

The Base image carries [Playwright](https://playwright.dev/) with its Chromium (and Chromium's
headless shell) and Firefox, read-only under `/usr/lib/ms-playwright`; WebKit is not included.
Every service and login of the VM has `PLAYWRIGHT_BROWSERS_PATH=/usr/lib/ms-playwright`, so
Playwright finds those browsers, and `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1`, so a project's
`npm install` does not try to download others. The browsers' system libraries come from
Fedora, with Liberation and Noto Color Emoji fonts; Firefox has no FFmpeg, so it plays no
H.264 or AAC media.

The image has one Playwright version: the one `playwright_version` pins (see
[Settings](#settings)), else the newest at least `package_min_age_days` old when it was built,
as the agents. A project pins `@playwright/test` to exactly that version: another version wants
other browser builds, and Playwright's download CDN stays off the Allowlist, so `npx playwright
install` fails in a VM. `agentbox images` and the Control Room show the version in each Build
(Playwright, next to the agents). Without a pin an Update brings a newer one into the VMs like
the agents, and the project's pin has to follow it; with `playwright_version` set, the version
changes only when you change the Setting.

```sh
# on the Host, optional: keep Playwright at this version from the next Build on
sudo agentbox set-settings playwright_version=1.65.1
# in the project, in the VM: the version agentbox images shows
npm install --save-dev --save-exact @playwright/test@1.65.1
# assumes projects named chromium and firefox in the project's playwright.config
npx playwright test --project=chromium --project=firefox
```

### Images and Builds

An **Image** is defined in this repository, ships with each Release and is built on the Host
from the installed Release's files (`/usr/share/agentbox/vm`). Editing happens here, through
reviewed commits, never in the Control Room; a change reaches a Host with the next Release it
installs, and its VMs with their next Reset after a Build. The owner can also define Images on
their own Host, without a Release, as **Recipes** (below).

- `vm/Containerfile` is the **Base image**: Fedora bootc with the agents, Orca, Playwright with
  Chromium and Firefox, and every **Safeguard** (`vm/files/`, and `package-safeguards`, which
  writes the package minimum age for npm, pnpm, Bun and uv).
- `vm/images/<name>/Containerfile` is another Image (name: `a-z`, `0-9`, `-`, at most 32
  characters). Its directory is the build context, and it starts from the Base image's
  current Build:

  ```Dockerfile
  ARG BASE
  FROM ${BASE}
  RUN dnf -y install --setopt=install_weak_deps=False clang lld && dnf clean all
  ```

A **Recipe** is an Image the owner writes on the Host ([ADR 0018](docs/adr/0018-recipes-define-images-on-the-host.md)):
a directory with a top-level `Containerfile` that starts `FROM ${BASE}`, as above, and any
other files it copies in (scripts, units, binaries). `agentbox recipe-pack` packs it into a
tar without root, and `sudo agentbox recipe-set` stores it under `/etc/agentbox/recipes`,
keeping the last 10 versions (`agentbox recipe-versions`, `recipe-restore`):

```sh
agentbox recipe-pack ./dms | sudo agentbox recipe-set dms
sudo agentbox build dms
sudo agentbox set-image work dms        # from its next Reset
```

The name must not be one of the Release's Images. A Recipe's Build goes through the same
check as every other Image; podman reads the tar as its build context, and the Host never
unpacks it. `agentbox recipes` lists them, `recipe-show` shows their files, and
`recipe-remove` removes one that no VM uses (its Builds stay).

A **Build** runs as the systemd unit `agentbox-build@<image>.service`; its journal is its
log (`agentbox build-log <image>`, or `journalctl -u agentbox-build@<image>`). It takes
the installed Release's Containerfiles and guest files, records which Release they came
from (`agentbox images` and the Control Room show it), builds the container image with
podman (from the pinned digest of `quay.io/fedora/fedora-bootc:44`; `package_min_age_days`,
`orca_version` and `playwright_version` of the Settings go into the Base image), checks every
Safeguard in the built filesystem, makes the disk with bootc-image-builder (by its pinned
digest, with the untouched fedora-bootc the Image is built on as its buildroot, so the
`bootc` that installs the Image is not the Image's) and only then makes it the Image's
current Build. A Build that fails or whose check finds a Safeguard
missing or weakened is discarded: the previous Build stays in use, and the failure is in
the log and in Activity (kind `build`). Builds run one at a time; `agentbox build --all`
(and the Maintenance window on `rebuild_day` of the Settings) builds the Base image first,
then every other Image on it.

#### Builds in build VMs

What a Build runs (package scriptlets, install scripts, downloads, a Recipe's `RUN` lines) is
not trusted, so with the Setting `build_vm` on, the default, it runs in two throwaway **build
VMs** instead of as root on the Host
([ADR 0025](docs/adr/0025-builds-run-in-a-throwaway-build-vm.md)): the first, with internet
access but nothing of the Host, your home network or the other VMs to reach, runs `podman
build`; the Host imports and checks the image it hands out; the second, without any network,
makes the disk from exactly the image the Host checked. Each starts from Fedora's signed Cloud
image (fetched and checked by the version check) with new, empty disks and is gone afterwards.
The daily count of package updates runs in a build VM too. Their caps follow the Setting
`system_disk_gib`: the image archive at most that, the disk 4 GiB more, each output filesystem
2 GiB more, and a build VM starts only with 10 GiB besides (see [Settings](#settings)).
A build VM needs KVM and 8 GiB of
free memory while it runs, so `sudo agentbox setup` turns `build_vm` off on a Fedora Host
without KVM or with less than 16 GiB of memory, and says so; on Ubuntu it never turns it off,
and warns instead that Builds will fail there. A Build that cannot start a build VM (no KVM,
not enough free memory, no checked image even after the version check ran for it) fails with
that reason; it never falls back to the Host. Steps of such a Build: `build`, `import`, `check`,
`disk`, `done`.

Turning `build_vm` off is only for root at the Host (`sudo agentbox set-settings
build_vm=false`) on Fedora; the Control Room can turn it on but not off. On Ubuntu nobody can
turn it off (`build_vm_required`, [ADR
0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)): Builds run only in build
VMs there. While it is off on Fedora, Builds run as root on the Host, and `agentbox status` and
the Control Room's System page say so until it is on again; on Ubuntu they say that Builds fail
until it is on.

The check verifies, in every Build: npm's global configuration ignores install scripts and
has `min-release-age` (and npm is at least version 12), uv, pnpm and Bun have the same
minimum age, Git takes hooks only from the Image and its `pre-push` hook refuses `main` and
`master`, the VM's only resolver is the Host and no service carries proxy variables, the
guest-agent wrappers are in place, Claude Code fetches none of the owner's claude.ai
connectors (`ENABLE_CLAUDEAI_MCP_SERVERS=false` for every service and shell), and no
environment variable switches any of this off. A derived Image must also be built on the
Base Build, leave every Safeguard file, the Git hooks and the guest-agent wrappers exactly
as the Base has them, and may add files where environment or configuration is read only if
they do not mention a Safeguard. The check reads the files from the Host and never runs
anything from the Image
([ADR 0008](docs/adr/0008-safeguards-checked-from-the-host-after-every-build.md)).

Builds are `/var/lib/agentbox/images/<image>-<build>.qcow2` (build ids are the time,
`YYYYMMDD-HHMMSS`), and `<image>.qcow2` points to the current one. The newest `builds_kept`
per Image are kept, and so is any Build a VM's System disk is backed by or a VM is pinned
to. Each VM names its Image and, optionally, a Build it is pinned to: `agentbox set-image
<vm> <image> [--build B]` changes both, and they take effect at the VM's next Reset, never
in the middle of work. Builds made by the former `vm/build-disk.sh`
(`base-YYYYMMDD-HHMM.qcow2` and the link `base.qcow2`) are Builds of the Base image as they
are; System disks keep their backing files. A derived Image needs one Base Build made by
`agentbox build`.

The Control Room shows each Image's definition on the System page: its Containerfile, linked
on GitHub at the Release tag (or, for a Build from before, the commit) its current Build came
from, and on request its text from the installed Release (`agentbox containerfile <image>`),
which the next Build takes. Nothing is fetched for it; without a known Release or commit the
path stays plain text.

In the Control Room API: `GET /api/v1/images` answers with `agentbox images --json` (each
Image's Builds with status, tool versions, `used_by`, `pinned_by`, and a running Build
with its step, and what is `available`); `GET /api/v1/images/<image>/log?build=&after_cursor=&lines=`
with the Build's log; `POST /api/v1/builds` takes `{"image": "<image>"}` or `{"image": "all"}`;
`PUT /api/v1/vms/<vm>/image` takes `{"image": "...", "build": null or "<build>"}`. Live progress
comes as `build` and `build-log` events on `GET /api/v1/events`; the log endpoint fills gaps.

#### Tool versions

Every Build records the versions of Orca, Claude Code, codex, opencode, Playwright and the
Fedora release it contains, read from its files after the Safeguard check (unknown when they
cannot be read, and for Builds made before). Where they come from: Orca is the RPM of its GitHub
release (`stablyai/orca`), the newest that is no draft or prerelease and was published at least
`package_min_age_days` ago, or the one `orca_version` pins; the Build container downloads it
over HTTPS only and installs it only when its SHA-256 matches the one GitHub lists for it, and
does the same for the Node runtime of Orca's server, checked against the checksums that Orca
release pins (`vm/build/orca-release`). Any mismatch fails the Build. The npm tools are the
newest versions published at least `package_min_age_days` ago (npm `--before` in
`vm/Containerfile`), Playwright exactly the version `playwright_version` pins when it is set
(which has to be that old too); the packages are Fedora's at the time of the Build.

Once a day, in the Maintenance window (below; at once: `sudo systemctl start
agentbox-versions`) the Host checks what a new Build would
bring: for the npm tools the version the Build would pick now, from the npm registry (for
Playwright the pinned one, if set); for Orca the release the Build would take now, from GitHub
(by the same rule, or the pinned one); for the Base image the number of Fedora package updates for its
current Build, counted with `dnf check-update` in a container from it (in a build VM while
`build_vm` is on, always on Ubuntu; while a Build runs or waits to run, the count is unknown until the next
check, and a check a Build starts itself keeps the counts before). It also pins the
digests of the two images a Build takes from quay.io, `quay.io/fedora/fedora-bootc:44` and
`quay.io/centos-bootc/bootc-image-builder:latest`: a Build never pulls them by their tags.
bootc-image-builder's is the digest its tag pointed to `package_min_age_days` ago;
fedora-bootc's is the tag's current digest, because quay.io no longer serves one the tag has
left, and it moves daily. A new digest is no update and starts no Build: the next Build (the
weekly rebuild, or an update of Orca, the agents or the packages) takes it. The
questions to the npm registry, GitHub and quay.io run as the unprivileged service user
`agentbox-feeds` (`agentbox fetch-versions`); root only checks its answer, pulls the new
digests and pins them, and counts the packages (`agentbox check-versions`). `agentbox images` and the
Control Room (System page, and each VM's page for the Build it runs) show the versions next
to what is available and mark an Image a new Build would update. A check that fails shows
"unknown" and never blocks a Build or a Reset.

An **Update** brings new versions into VMs: a Build of the Image, and when it succeeds, a
Reset of the VMs you pick onto it (`sudo agentbox build base --reset priv --reset work`, or
Update on the Image in the Control Room, which asks first). Sessions in those VMs end, their
Data disks stay; a VM pinned to a Build cannot be picked, and a failed Build resets nothing.
Each step (the Build, each Reset) is in Activity. Nothing is ever updated inside a running
VM: the next Reset would undo it, and it would skip the Safeguard check of a Build.

**Automatic updates** (`auto_update`, on by default): when the version check of the
Maintenance window finds an update for an Image (a tool a new Build would change, or package
updates), it starts the Build at once instead of waiting for the weekly rebuild, in the unit
`agentbox-build@update`; when the Base image has one, every Image is built on the new Base
Build. The minimum age and the pins of Orca and Playwright still decide what is installed; a pinned version is no update unless the Build has another one. Changing `orca_version`, `playwright_version` or `package_min_age_days` re-runs the version check (via `regenerate`), which with `auto_update` on can start a Build at that time of day; Resets still happen only in the Maintenance window. A Build that runs already (the run lock is held) or
an update that runs keeps it from starting; the next day's check tries again. The window waits
until those Builds have finished; its Reset check then also resets every VM whose Image has a
newer current Build than its System disk,
however young the disk, with the same rules as the Reset by age: only when no Orca client is
connected, no SSH session is open and no agent works, else it is postponed to the next night; a VM pinned to a Build
is left alone. Activity shows the start (`build.automatic`), each Build and each automatic
Reset with the reason `update`. With `auto_update=false` new versions come with the weekly
rebuild and VMs get them at their Reset by age, as before.

**Update now** (`sudo agentbox update-now [--reset <vm>]...`, or Update now on the System
page of the Control Room, which asks first in the dialog of an Update) does all of it at
once: the version check (the fetch as `agentbox-feeds` through its unit, then the root
part), a Build of every Image with an update (none when nothing is new), and, when every
Build succeeded, a Reset of the VMs you picked onto the newest Build of their Image. Sessions
in them end, their Data disks stay; a VM pinned to a Build cannot be picked, and a failed
Build resets nothing. Progress: `journalctl -fu agentbox-build@update`.

### Maintenance window
The Host's daily maintenance runs once a day at one time, `maintenance_time` of the Settings
(02:00 by default): `agentbox-maintenance.timer` starts `agentbox-maintenance.service`
(`agentbox maintenance`), which runs these steps one after another, each once the one before
it has finished:

1. fetch the Feeds (`agentbox-feeds.service`);
2. the version check (`agentbox-versions.service`); with `auto_update` it starts the Builds of
   every Image with an update, and the window waits until they are done;
3. on `rebuild_day` the weekly Build of every Image (`agentbox-build@all`), again waiting until
   it is done;
4. the Reset check: Resets by age, and with `auto_update` idle VMs moved onto their Image's
   newer Build, only when they are idle, as always.

So the Reset check never moves a VM onto a Build that is still being made, and a failed Build,
which never becomes the current one, moves no VM. A step that fails is in Activity (actor
`timer`) and the window goes on with the next one; each step that ran leaves an entry when it ends, so
Activity shows the window's order: the Builds' entries (`build.*`) come before `maintenance.versions`
and `maintenance.rebuild`, the Resets' before `maintenance.reset-check`. A window missed while the Host was off runs once after it
starts (`Persistent=true`), and the timer runs one window per turn of `maintenance_time`: a second
start in the same turn does nothing and leaves `maintenance.skipped` in Activity. A window caught up
hours late counts for the turn it catches up, so the next turn runs at its time, also across
midnight; `sudo agentbox maintenance` by hand always runs one and does not count. The weekly rebuild
is caught up: when the window of `rebuild_day` did not start it (the Host was off, or the Build
could not start), the next window starts it, once, whatever day that is; the one after that waits
for the next `rebuild_day`. A day that only became `rebuild_day` because you changed the setting
is not caught up.
Agent Box never wakes a sleeping Host for it: that is the Host's business (an autosuspend that
reads the timer, for instance). The Feeds also keep their own timer, ten minutes after boot
and then every `feed_interval_hours`, for a Host that is awake for long. The [Container image
cleanup](#containers-in-a-vm) is no step of the window: its own timer runs it every hour.
`sudo agentbox reset-check` runs the Reset check alone, by hand. Should the window's timer be
missing, `agentbox status` and the Control Room's System page say so; `sudo agentbox regenerate`
writes it.

### Activity
`agentbox activity` shows the newest entries first; filters: `--kind` (`signin`, `action`,
`allowlist`, `alert`, `github`, `pairing`, `build`, `reset`, `settings`, `credentials`, several
separated by commas),
`--vm`, `--since`/`--until` (as for `logs`), `--search` (text, any case), `--lines`
(1–5000, default 200). Activity is kept for 90 days; to change that, see Settings below
(`sudo agentbox set-settings activity_retention_days=30`).

### Settings
`agentbox settings` shows every setting with its value; defaults are marked, and settings that
take effect later (the package minimum age at the next Build, session length at the next
sign-in, ...) say so. `sudo agentbox set-settings KEY=VALUE...` changes one or more; every
value is validated first and nothing is saved when one is invalid (`VALUE` `default` goes
back to the built-in default and removes the key from the file, also when it holds the
default value, so a later change of the built-in default applies). Saving a changed value
regenerates what depends on it, so no restart by hand is needed: the timer of the Maintenance
window (`maintenance_time`; a new time waits for its next turn instead of starting a window at
once) and of the Feeds (`feed_interval_hours`), the Feeds service (`young_domain_days`), the
version check (`package_min_age_days`, `orca_version`, `playwright_version`; a change checks
at once) and the
retention of Activity. Without `/etc/agentbox/settings.json`
every setting has its default; a broken file is an error naming the file and the value. A
file from before the Maintenance window that still holds `reset_time` gives a
`maintenance_time` two hours before it (when the version check ran then), and `rebuild_time`
no longer counts; the next change writes the file without both.

| Key | Default | Allowed |
| --- | --- | --- |
| `maintenance_time` | 02:00 | HH:MM, when the daily [Maintenance window](#maintenance-window) starts |
| `reset_age_days` | 7 | 1–365, age of the System disk for the automatic Reset |
| `auto_update` | true | true, false: Images with an update are built after the version check of the Maintenance window, and once they are done its Reset check moves idle VMs onto the new Build (see [Tool versions](#tool-versions)) |
| `rebuild_day` | sun | mon…sun, the day the Maintenance window builds every Image; when that day's window did not, the next window does, once |
| `builds_kept` | 3 | 1–20, Builds kept per Image (from the next Build) |
| `build_vm` | true | true, false: Builds and the daily package count run in throwaway build VMs (see [Builds in build VMs](#builds-in-build-vms)); false runs them as root on the Host, which Ubuntu does not allow (Builds run only in build VMs there, [ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)). `agentbox setup` sets it to false on a Fedora Host without KVM or 16 GiB of memory, and never on Ubuntu. Only `sudo agentbox set-settings build_vm=false` at the Host on Fedora turns it off, never the Control Room (from the next Build) |
| `system_disk_gib` | 30 | 20–500: the System disk of every VM (the OS, the agent's home until the next Reset, `/var`; repositories, Container images and caches are on the Data disk). Every Build's root filesystem is this big, and the caps of the build VMs follow from it: the image archive at most this, the disk 4 GiB more, each output filesystem 2 GiB more, and a build VM needs 10 GiB besides (46 GiB free for a Build at 30). Applies at the next Build; VMs get the new size at their next Reset |
| `default_memory_mib`, `default_data_disk_gib`, `default_image` | 26624, 300, base | defaults of `create` |
| `default_container_image_cleanup`, `default_container_image_cleanup_days` | true, 7 | true, false and 1–365: the Container image cleanup a new VM starts with (for new VMs) |
| `open_web_max_minutes` | 240 | 1–1440, longest Open web |
| `hold_seconds` | 30 | 0–120, how long the proxy holds a connection to a destination that is not allowed, so you can allow it meanwhile (see [Day to day](#day-to-day)); 0 refuses it at once |
| `alert_action` | pause | pause, none: what an Alert with a strong Signal does to its VM; `pause` pauses it within seconds (weak Signals never do), `none` only blocks the destination (see [Day to day](#day-to-day)) |
| `temporary_entry_default` | 1h | 15min, 1h, 8h, 7d (`allow --temporary`, and `duration: default` in the API) |
| `young_domain_days` | 14 | 7, 14, 21, 28, 35 (days of the newly-registered list) |
| `feed_interval_hours` | 12 | 1–168 |
| `package_min_age_days` | 2 | 1–30 (applies at the next Build), also for the Orca release a Build takes |
| `orca_version` | empty | empty: every Build takes the newest Orca release at least `package_min_age_days` old; a version such as `1.4.250` pins that release, for when a newer one causes trouble (`orca_version=` or `orca_version=default` goes back; applies at the next Build) |
| `playwright_version` | empty | empty: every Base Build takes the newest version of the npm package `playwright` at least `package_min_age_days` old; a version such as `1.65.1` pins that version, which has to be that old as well, so the `@playwright/test` a project pins does not move with an update (see [Browser tests in a VM](#browser-tests-in-a-vm); `playwright_version=` or `playwright_version=default` goes back; applies at the next Build) |
| `activity_retention_days` | 90 | 1–3650 |
| `session_hours` | 12 | 1–168 (next sign-in) |
| `default_language` | browser | browser, en, de: the Control Room's language after sign-in in a browser whose language switch is on Automatic (at once in the browser that saves it, elsewhere at the next sign-in or page load); `browser` is the browser's language, English if it offers neither. It does not apply on the sign-in page |

The Control Room API has `GET /api/v1/settings` and `PATCH /api/v1/settings` with a JSON object of
changes (only these keys; anything else is refused). Password, home network and ports are
not Settings and cannot be changed from the browser.

Every command also takes `--json`, and `--actor TEXT` before the command or right after it
names who caused it in Activity (the Control Room passes the browser's device and address,
timers pass `timer`; without it, the user who ran `sudo`). Commands other than `logs`, `pair`,
`sign-in-link` and `ssh-config` need root; those four also run for the members of `libvirt`.

The Control Room offers the same in the browser. Its UI talks to the API `/api/v1`,
described with its errors and live events in
[docs/control-room-api.md](docs/control-room-api.md); `agentbox describe [<vm>] --json`
shows a VM as the Control Room does, and `agentbox watch` is the root helper whose events
the backend streams to every browser.

## Tests

The tests need no root, libvirt or VM. From the repo root:

```bash
python3 tests/run_parallel.py                  # all tests, one worker per CPU
python3 tests/run_parallel.py -v test_vms      # one module (or class), with the time per test class
python3 -m unittest discover -s tests          # fallback: the same tests one after another
```

## Status

Working on one Host. VMs are described in a registry instead of a fixed pair (`work`,
`priv`) and are created and deleted with the CLI or the Control Room API. Images other than
the Base image can be added in `vm/images/`; every Build is checked for the Safeguards and
built weekly from the installed Release. The Control Room's
backend collects the Host's readings (CPU, GPU, memory, NVMe temperatures, memory per VM) with
30 minutes of history and streams them live, together with VM state, Activity, Alerts, GitHub
tokens, Build progress, a needed Host reboot, notifications and the installed UI's version.
Its UI is built with Nuxt UI, in English and German (source in `web/ui/`, built in CI and not
committed, see [web/ui/README.md](web/ui/README.md)); each Release brings its build. See the ADRs and
ARCHITECTURE.md for what is in place.
