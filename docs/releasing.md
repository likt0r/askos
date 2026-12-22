# Cutting a Release

A **Release** is a numbered version of Agent Box, `vMAJOR.MINOR.PATCH` (ADR 0009). The version
lives in one place, the file `VERSION` at the repository root. `agentbox version`, the Control
Room's `GET /api/v1/version` (field `release`) and the sidebar of the Control Room all report it;
the packages install the file beside the code.

release-it computes the next version from the Conventional Commits on `main` since the last tag
(`fix` is the next PATCH, `feat` the next MINOR, `feat!` or a `BREAKING CHANGE:` footer the next
MAJOR, but below 1.0.0 only the next MINOR, and it still lands in the notes under BREAKING
CHANGES; only commits of the other types make a PATCH, see [CONTRIBUTING.md](../CONTRIBUTING.md).
`1.0.0` is chosen with the `major` increment, only once every target platform demonstrably
works, ADR 0009; the rule is in [.release-it.mjs](../.release-it.mjs)), writes `VERSION` and
`CHANGELOG.md`, commits, tags and creates a **draft** GitHub release. The tooling needs Node and
runs only in CI or on a maintainer's machine, never on a Host (ADR 0003). The first Release was `0.1.0`.

## The Release button

On GitHub: *Actions → Release → Run workflow*, branch `main`. It asks for two things:

- **Dry run** (on by default): release-it shows the next version and its changelog in the log of
  the `release` job and changes nothing; no package is built. Start every Release with one.
- **Increment**: `auto` takes the version from the commits as above; `patch`, `minor` or `major`
  override them (`major` is the only way to 1.0.0).

The workflow ([.github/workflows/release.yml](../.github/workflows/release.yml)) refuses to run on
any other branch. Its jobs run one after another, in one workflow because a tag pushed with the
workflow's token starts no other workflow:

1. `release` runs release-it: it writes `VERSION` and `CHANGELOG.md`, commits them to `main` as
   `chore: release X.Y.Z`, tags `vX.Y.Z`, pushes both and creates the draft release with the
   changelog as its notes.
2. `ui` checks out the tag and builds the Control Room UI from its lockfile (ADR 0011), once, into
   `agentbox-ui-X.Y.Z.tar.gz`. Both packages take this tarball, and the release carries it
   (ADR 0031).
3. `rpm` checks out the tag, unpacks that UI and builds the RPM with `rpm/build.sh`, for the
   current and the previous Fedora release, as CI does on every push to `main` and every pull
   request that changes more than documentation. Then it installs the RPM in a fresh Fedora
   container and checks it with `rpm/install-test.sh`, which also requires the installed
   `agentbox version` to report the tag.
4. `deb` checks out the tag, unpacks the same UI and builds the `.deb` with `deb/build.sh` in an
   Ubuntu 26.04 container, as `deb.yml` does on every pull request that changes more than
   documentation, and checks it with `deb/install-test.sh`, which also requires the installed
   `agentbox version` to report the tag.
5. `attach` attaches the RPMs (`agentbox-X.Y.Z-1.fc44.noarch.rpm`, `…fc45…`), the `.deb`
   (`agentbox_X.Y.Z_amd64.deb`), the UI tarball and a `SHA256SUMS` file over all of them to the
   draft release. It refuses a release that is no longer a draft.

Only `release` and `attach` may write to the repository; `ui`, which installs the UI's npm
packages, and `rpm` and `deb` only read. Nothing in the workflow uses an npm cache, and every action is pinned to a
commit (Dependabot proposes updates as `ci:` pull requests).

When `ui`, `rpm`, `deb` or `attach` fails for a transient reason (a download, a runner), *Re-run failed
jobs* builds the same tag again. *Re-run all jobs* never helps: it starts with `release` on the commit
before `chore: release X.Y.Z`, and release-it stops because the tag exists. A Release whose RPM
cannot be built is never published, and neither is one whose run GitHub cannot re-run (a run that
ended in an internal error, with a job that was never created): delete its draft
(`gh release delete vX.Y.Z`), fix the cause on `main` and start the next Release. Its tag, its
`chore: release X.Y.Z` commit and its section in `CHANGELOG.md` stay, so the next Release counts
from that tag. release-it needs at least one commit since the tag (`requireCommits`), so a Release
that failed for a cause outside the repository needs one as well. The next draft's notes list only
the commits since the tag: add the failed Release's section from `CHANGELOG.md` to them before
publishing.

## Publishing the draft

CI never publishes a Release. A maintainer reads the draft under *Releases*: its notes, the two
RPMs, the `.deb`, the UI tarball and `SHA256SUMS`. Then *Publish release* on GitHub, or:

```
gh release edit vX.Y.Z --draft=false
```

## Installing a Release on a Host

A Release is delivered only as the RPM or `.deb` attached to its GitHub release, unsigned,
checked by its SHA256 (ADR 0009, ADR 0031); anyone can download it. On the Host, with `gh` logged
in as any GitHub account (or on another machine, copying the files to the Host afterwards).

On Fedora:

```
gh release download vX.Y.Z -R likt0r/askos -p '*.rpm' -p SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS                  # each file downloaded: OK
sudo dnf install ./agentbox-X.Y.Z-1.fc$(rpm -E %fedora).noarch.rpm
```

`rpm -E %fedora` is the Host's Fedora release, so dnf gets the RPM built for it.

On Ubuntu 26.04 LTS:

```
gh release download vX.Y.Z -R likt0r/askos -p '*.deb' -p SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS                  # each file downloaded: OK
sudo apt install ./agentbox_X.Y.Z_amd64.deb
```

A new Host is set up afterwards with `sudo agentbox setup`.

## Checking the whole Host on Ubuntu 26.04 by hand

The `.deb`'s tests in CI (`deb/install-test.sh`, `deb/upgrade-test.sh`, in `ubuntu:26.04`
containers) show that the package installs, updates and removes cleanly, and the Host steps a
container can show. No container starts libvirt, a build VM or a VM, so the whole Host is
checked by hand with [`deb/host-test.sh`](../deb/host-test.sh), on a throwaway VM: **before
each Release that changes the Host side** (anything under `agentbox/`, `vm/`, `rpm/`, `deb/`
or the AppArmor rule), so that a Release does not break an Ubuntu Host unnoticed (#318).

1. Make a fresh Ubuntu 26.04 LTS VM with nested KVM, the memory a Base Build needs (16 GiB,
   ADR 0025) and enough disk for it (46 GiB free with the default `system_disk_gib` of 30, its
   free-space rule). Snapshot it: the
   script expects a fresh Host and refuses one that is set up already.
2. Build the `.deb` of the commit in an Ubuntu 26.04 container ([deb/build.sh](../deb/build.sh),
   with the Control Room UI), copy it and `deb/host-test.sh` into the VM, and run it as root
   inside `tmux`, so that a dropped SSH session does not end it (the Base Build alone takes
   about 30 minutes, the whole run about an hour):

   ```
   tmux
   sudo deb/host-test.sh --throwaway-vm agentbox_X.Y.Z_amd64.deb
   ```

   `--throwaway-vm` confirms that the VM may be changed, rebooted and powered off; without it
   the script refuses, as it refuses anything but root on an Ubuntu 26.04 VM with `/dev/kvm`
   that is not set up yet.

   It installs the `.deb` with apt, runs `agentbox setup` in Local-only with ufw inactive and
   again with ufw active, runs a Base Build in build VMs (recording the AppArmor evidence around
   their virtiofsd and log sockets), creates and starts a VM and checks from inside it that DNS
   answers every name with the Host, that the proxy allows `github.com` and holds or refuses
   another name, that a direct IP is dropped and that a VM secret arrives; then Activity in its
   journald namespace, the Control Room on loopback only, `agentbox import`, QEMU reading a
   `0640` file of `agentbox-qemu`, the `libvirt-guests` and `nftables.service` facts, that the
   `nftables.service` drop-in brings both own tables back after a restart, a reload and a stop,
   a Host reboot and a Host poweroff. It stops at the first failed check.
3. **SSH into the VM keeps working.** Before it enables ufw, the script allows the TCP ports the
   VM's SSH server listens on (from `ssh.socket`, `sshd -T` and the listening sockets, since
   `sudo` drops `SSH_CONNECTION`), with the comment `agentbox host-test: SSH into this VM`. A VM
   without an SSH server is reached through its console.
4. The reboot and the poweroff continue the run by themselves through a systemd unit that runs
   once at the next boot (`agentbox-host-test-resume.service`); after the poweroff, start the
   VM again by hand. The continued run writes to the same log; follow it with
   `sudo tail -f /var/lib/agentbox-host-test/host-test.log` or
   `journalctl -fu agentbox-host-test-resume.service`.
5. Network mode is checked last: the Control Room is reached from a home network and refused
   from another, with ufw active and then by the Own table alone (ufw off for that moment).
   Both networks are network namespaces on the same VM (`hthome-<run>`, `htout-<run>`), not two
   machines; `--home-network` and `--bind` choose the addresses.
6. The result is the log's last line and the file `result` in the state directory: `PASSED`
   (exit 0) only when every step ran and passed. `--no-reboot` leaves the reboot and the
   poweroff out, for a quicker run while debugging; its result is `INCOMPLETE` (exit 3) and the
   summary lists the skipped steps, so it is never a record. A failed check ends with
   `host-test: FAIL:` and what was expected and found (exit 1); a failed run removes the
   resume unit and its network namespaces, and its last lines say what it left (ufw's rules
   after the drop-in check, Network mode). After a failure, start again from the snapshot.
7. Record the result in the pull request: the summary of the steps, the versions of Ubuntu,
   libvirt, QEMU and AppArmor, and what the AppArmor evidence
   (`/var/lib/agentbox-host-test/apparmor-evidence.txt`) answers. The log and the evidence stay
   on the VM. README.md names Ubuntu 26.04 LTS as a Host on the strength of such a recorded run.

The state directory (`--state`, default `/var/lib/agentbox-host-test`) must be an absolute path
that does not exist yet, or one an earlier run of the script made: the script never changes the
mode of a directory it did not make. It makes it `0711`, so the owner reaches the SSH key and the
import folder that agentbox, run through sudo, reads with the owner's rights; the files with
secrets in it are `0600`. The script runs only as root on Ubuntu 26.04 in a VM, and
changes that VM: never run it on a real Host or laptop.

## Updating a Host

A newer Release is downloaded and checked the same way and installed over the old one:

```
sudo dnf upgrade ./agentbox-X.Y.Z-1.fc$(rpm -E %fedora).noarch.rpm   # Fedora
sudo apt install ./agentbox_X.Y.Z_amd64.deb                          # Ubuntu 26.04 LTS
agentbox version                                          # agentbox X.Y.Z
```

An update replaces the package's files under `/usr` and nothing of the Host's (ADR 0009,
ADR 0031). The
Host setup, Settings, the VM registry, the Allowlist, Watchlist and Legitimate domains, the
Control Room's password and certificate, the GitHub App, Images, Builds and disks in
`/etc/agentbox` and `/var/lib/agentbox` stay byte for byte; no unit is enabled or disabled,
and no `agentbox` command runs.

- **systemd reads the package's units again** (and, on Ubuntu, the `nftables.service` drop-in)
  before anything restarts, so what restarts runs under the new Release's units.
- **No VM is started, stopped, paused, reset or defined again.** The next Build (`agentbox
  build`, or the weekly rebuild) uses the new Release's Containerfiles, and a VM gets that
  Build at its next Reset. A Build that runs during the update copied the Containerfiles it
  builds from when it started.
- **The Control Room, the Alert watch, the expiry timer** of temporary Allowlist entries **and
  the timer of the Container image cleanup** restart if they run.
- **The command helper restarts, its socket does not.** A command it runs for the Control Room
  at the time, a `create` say, finishes; the Control Room's request for it gets no answer
  (`helper_no_answer`), and its result shows in Activity.
- **The proxies of the VMs restart only when the update changes their code** (`agentbox-proxy`,
  the classifier `agentbox-suspicious` it loads, or the package's leaf modules `list_records` and `proxy_log` both import). Their sockets
  stay open, so a VM loses only its open connections; new ones wait for the restart. A proxy
  that does not run stays stopped. If the restart fails, the next update tries it again
  (until the Host restarts, which starts the proxies with the new code anyway).
- **The token service, the Anthropic route, the Orca port and the SSH port of each VM** start a process per connection, and the
  Maintenance window, the Feeds and the Builds a new run each time: each takes the new Release
  from its next start.
- **The units and VM networks `agentbox regenerate` wrote, and the Host firewall openings
  of the Adapter,** stay as they are until it runs again (`sudo agentbox regenerate`, or
  `sudo agentbox setup`, which keeps the Host setup and does the Host steps again). Either
  command loads the Own table and tells the active Host firewall; it works with firewalld
  running, firewalld enabled but stopped (changed offline), ufw active or no firewall. It
  brings each VM network to the current definition; a VM running on a network it had to
  restart has no network until its next Restart, and `regenerate` names it. A socket whose
  unit changed is restarted on its new address, a VM's proxy stopped first.

`rpm/upgrade-test.sh` and `deb/upgrade-test.sh` check the rest of this in CI: each updates an
older Release on a Host in use to the package of the pull request, reinstalls it, removes it
and (for the `.deb`) purges it.

### Updating to the Release with the Own table and the command helper

An updated Host lacks `/etc/agentbox/ports.nft`, which only `setup` or `regenerate` writes, and
`agentbox-command.socket`, which only `setup` enables. The update restarts
`agentbox-web.service`, which requires `agentbox-ports.service`, and that unit fails to start
without the file: **the Control Room stays unreachable after the update, also on loopback**,
until this runs at the Host (once; it fixes both):

```
sudo agentbox setup
```

`sudo agentbox regenerate && sudo systemctl restart agentbox-web.service` brings the Own table
back too, but not the command helper's socket, so the Control Room would run no command
(`helper_unavailable`); a Control Room port below 1024 is refused by setup, which asks for
one of 1024 or higher. An owner who reaches the Control Room only over the network logs in at the
Host, over SSH or its console, to run it. Meanwhile the earlier Release's firewalld rules stay,
and the Orca and SSH ports keep working, since their units change only at the next
`regenerate`. There is no compatibility shim: Agent Box is alpha, and this break is accepted.
The Release's notes say so too.

### From a Host set up before 0.11.0

Since 0.12.0 a Release no longer carries the state from before the records over (#252). A Host
whose last `sudo agentbox setup` ran on a Release before 0.11.0 updates to 0.11.0 first and runs
`sudo agentbox setup` there: it turns the text lists, `allowlist-<vm>` and `github/owners-*`
into records and stops the timers from before the Maintenance window. Then it updates to 0.12.0
or later. A Host is ready for that when `/etc/agentbox` holds `allowlist.json`,
`watchlist.json` and `legitimate.json`, and `systemctl list-timers 'agentbox-*'` shows no
`agentbox-weekly`, `agentbox-rebuild` or `agentbox-versions` timer.

Every Release's setup since 0.3.0 turned the text lists and `github/owners-*` into records, and
since 0.7.0 it also stopped the old timers; 0.12.0 does neither. A Host whose last setup ran
before 0.7.0 keeps `agentbox-weekly.timer`, which fails, since its command is gone; one that goes
straight to 0.12.0 from a Release before 0.7.0 also keeps `agentbox-rebuild.timer` and
`agentbox-versions.timer` running beside the Maintenance window, so Builds and version checks
run twice (the updates of 0.7.0 to 0.11.0 removed those two). A Host whose lists are still text files (no setup ran since
they were written) has no Allowlist and no Watchlist record: its proxies let nothing through,
and `agentbox setup` does not seed them, since the Host is set up. Its text files are then its
only lists and stay as they are: installing 0.11.0 again (`sudo dnf downgrade
./agentbox-0.11.0-1.fc$(rpm -E %fedora).noarch.rpm`), running `sudo agentbox setup` and
updating again turns them into records. On a Host that took a setup since, what is left over
(`*.migrated`) is read by nothing and can be deleted by hand.

### VM secrets after an update from a Release that kept them under `/etc`

The values of a VM's secrets (`/var/lib/agentbox/vm-secrets/<vm>.secrets`) and the copy of its
Claude placeholder that QEMU reads (`/var/lib/agentbox/vm-claude/<vm>.placeholder`) lie under
`/var/lib/agentbox`, like the VM's VM variables and its SSH access: on Ubuntu, libvirt confines
a VM's QEMU with AppArmor and lets it read no file under `/etc` (ADR 0031). A Release before
this one kept both files under `/etc/agentbox/secrets`. An update moves nothing there and
nothing of Agent Box reads, moves or deletes those files, so on such a Host:

- After this update no VM gets its secret values. Set them again with `sudo agentbox set-secret
  <vm> NAME` or in the Control Room.
- Then you must delete the old files, which still hold the values in plain text and which
  `delete` leaves. Do it only once no VM is paused (wake every paused VM first, then run
  `sudo agentbox regenerate`):

  ```
  sudo find /etc/agentbox/secrets \( -name 'env-*' -o -name 'claude-placeholder-*' \) -delete
  ```

  (`sudo rm /etc/agentbox/secrets/env-*` does not work: your shell cannot read the directory to
  expand the pattern.)

Why in that order: QEMU reads these files when its process starts. A VM that was paused before
the update carries the old paths in its saved state, and the QEMU process that wakes it reads
them again, so the old files have to stay until that VM has been woken. The next `sudo agentbox
regenerate` defines every VM again once, with the new paths (a VM that is still paused only once
its Pause ended); until then a VM that is paused again keeps the old paths.
A VM that ran across the update has the same: its running definition still names the old paths,
so restart it before the old files go, or a Pause of it carries them into its saved state. The SSH
host key `/etc/agentbox/secrets/ssh-host-key-<vm>` and the directory `/etc/agentbox/secrets` stay where
they are.

### Automatic updates

They are off, and nothing can turn them on yet. A Release exists only as a file attached to its
GitHub release: there is no repository for dnf or apt to update
from, so neither dnf nor `dnf5-automatic` (which applies Fedora's updates on the Host) nor apt
ever updates Agent Box, and every update is the `dnf upgrade` or `apt install` above, run by the
owner. Once
Releases are published through COPR (#5), a Host that enables that repository gets them
like any other package, and `dnf5-automatic` could install them too. Whether it does stays
the owner's choice (ADR 0009): the package runs as root on the Host.

## Removing Agent Box

```
sudo dnf remove agentbox       # Fedora
sudo apt remove agentbox       # Ubuntu 26.04 LTS
```

Removal stops and disables the Control Room, the command helper and its socket, the Alert
watch, the expiry timer and the timer of the Container image cleanup, and stops, disables and
deletes the units `agentbox regenerate` wrote to `/etc/systemd/system`: each VM's proxy, token
service, Anthropic route, Orca port and SSH port, the Maintenance window, the Feeds, the version check and the Builds. So nothing is left enabled
that would run a removed program, and the VMs lose their way out with their proxies. Then
the package's files go, and on Fedora its SELinux policy module `agentbox` leaves the targeted
policy (`semodule -r`), so no build VM's QEMU may connect to a virtiofsd any more. selinux-policy's
macro does that only while targeted is the Host's policy type (`SELINUXTYPE` in
`/etc/selinux/config`); after a switch to another type the module stays in the targeted store,
and `sudo semodule -s targeted -r agentbox` removes it.

What stays:

- everything in `/etc/agentbox` and `/var/lib/agentbox`: the Host setup, Settings, the VM
  registry, the lists, the Control Room's password and certificate, the GitHub App, Images,
  Builds, the VMs' disks and archived Data disks;
- the VMs with their libvirt domains, networks and storage pool (a running VM keeps running,
  without a proxy); to remove them too, run `sudo agentbox delete <name> --confirm <name>` for
  each before removing the package;
- the rules of `agentbox-vmnet` and of `agentbox-ports`, which keep the VM networks and the
  Host-access ports closed until the Host restarts, the link of the first in
  `multi-user.target.wants` (installing again closes the VM networks at boot) and the
  dangling link of the second in `sockets.target.wants`;
- what the other Host steps of `agentbox setup` changed outside these directories: the Host
  firewall openings of the Adapter and the VM networks' zone, `libvirt-guests` and its
  configuration on Fedora (on Ubuntu `/etc/default/libvirt-guests` stays the libvirt
  package's, which Agent Box never edits), the owner's groups; and the service users and groups, and Activity
  (`journalctl --namespace=agentbox`).

The `.deb`'s AppArmor rule (`/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox`, #314) is a
conffile, a package file and not the Host's: `apt remove` keeps it, so a later install does not
lose it, and `apt purge agentbox` removes it and replaces the libvirt profiles loaded for
running VMs, so they no longer hold the rule (`apparmor_parser -r`, never a restart of
libvirtd). Everything above stays with either.

After installing a Release again, `sudo agentbox setup` keeps the Host setup and the password
and does the Host steps again: it writes and enables the units of the VMs, the Maintenance
window, the Feeds and the Builds from the Host's records as they were, and starts the Control
Room, the Alert watch, the expiry timer and the timer of the Container image cleanup.

## A canary from a branch

A **canary** is an RPM of one commit that no Release has cut, to try an unmerged change on a
Host before a Release: what CI cannot show, SELinux behaviour for one. On a maintainer's machine
with podman (no root, never on a Host, since it builds the Control Room UI, ADR 0003), from the
checked-out commit:

```
rpm/canary.sh [--fedora N]... <out-dir>
```

`--fedora` is repeatable and defaults to this machine's release (`rpm -E %fedora`). The script
builds the UI in a Node 22 container as CI does, then the RPM with `rpm/build.sh` in a Fedora
container, and prints each RPM's path and SHA256 and the install line. Only the committed state
of `HEAD` is built, its `VERSION` too: the script warns when the working tree has uncommitted changes.
A `VERSION` with a pre-release suffix (`0.16.0-rc.1`) is refused: a canary of it would sort above
the Release `0.16.0`. `rpm/canary.sh --print-version` prints the version and builds nothing.

The version is the next PATCH of `VERSION` with a pre-release suffix,
`MAJOR.MINOR.PATCH+1-canary.<UTC yyyymmddHHMM>.g<short sha>`; `0.15.0` gives
`0.15.1-canary.202612221140.g365f4bb`, in the RPM `0.15.1~canary.202612221140.g365f4bb`. In rpm's
ordering `~` sorts before everything, so a canary is above the Release it came from (`dnf upgrade`
takes it), below every later Release, patch or minor (that Release replaces it with a plain
`dnf upgrade`), and above an earlier canary.

```
sudo dnf upgrade ./agentbox-0.15.1~canary.<stamp>.g<sha>-1.fc$(rpm -E %fedora).noarch.rpm
```

To go back, `sudo dnf downgrade ./agentbox-X.Y.Z-1.fc$(rpm -E %fedora).noarch.rpm` with the
Release's RPM (see "Installing a Release on a Host"), or wait for the next Release and upgrade.
A canary is unsigned, never attached to a GitHub release and never published.

## On a maintainer's machine

The button is the way to cut a Release. release-it also runs locally, for a dry run or when CI
is not available:

```
npm ci                 # once, in the repository root: release-it and its plugins, exact versions
npm run release:dry    # shows the next version and the changelog, changes nothing
npm run release        # on main, with GITHUB_TOKEN set: bump, commit, tag, push, draft release
```

With only commits that raise no version, release-it finds none and stops;
`npm run release -- patch` makes the PATCH the button would. A local run builds no RPM.

`npm audit` reports a denial-of-service in `basic-ftp`, pulled in through release-it's proxy
support. release-it only talks to GitHub here and never uses FTP, and the suggested fix is a
downgrade to release-it 15, so it is left as it is until release-it itself updates.
