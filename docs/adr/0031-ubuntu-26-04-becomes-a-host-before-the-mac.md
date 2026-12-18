# Ubuntu 26.04 LTS becomes a Host, before the Mac

Status: The decision ("Decided by the owner") was accepted by the owner on 2026-12-17 and 2026-12-18. The proposals ("Follows from it, or proposed") are open to refinement in the tickets of #311. The owner confirmed three of them on 2026-12-18: the group of QEMU's files on Ubuntu, Fedora's keys in the `.deb`, and the manual test of the whole Host. Nothing is implemented; the steps are tracked in #311.

## Context

Agent Box runs on a Fedora x86_64 Host only, and ships as a Fedora RPM ([ADR 0009](0009-agent-box-ships-as-a-fedora-rpm.md)). #192 collected the Fedora, x86_64 and libvirt assumptions in single places: `agentbox/hostfacts.py`, `agentbox/paths.py`, `agentbox/domain_args.py`, `agentbox/virsh.py` and `rpm/agentbox-package`. [ADR 0028](0028-a-mac-becomes-a-host-natively.md) decided that a Mac becomes a Host natively. It left Debian and Ubuntu Hosts out: they keep systemd, journald, nftables and libvirt. The Mac Host waits for hardware for its test (#303).

On 2026-12-17 Agent Box (Release 0.14.0) was installed on Ubuntu 26.04.1 LTS in a nested-KVM VM. With local changes for each gap below, these worked in Local-only:
- setup;
- a Base Build in build VMs;
- creating and starting a VM, whose DNS answered every name with the Host;
- the proxy allowing an Allowlist entry and holding or refusing other names, and refusing direct IPs;
- Activity in its journald namespace;
- the Control Room on loopback;
- `agentbox import`;
- a reboot, and libvirt-guests shutting the VMs down.

The gaps found:

- **sudo.** Ubuntu's default sudo is sudo-rs, which rejects the Control Room's sudoers rule. [ADR 0029](0029-the-control-room-runs-agentbox-through-a-command-helper.md) (#307) replaces the rule with a command helper.
- **The firewall.** Ubuntu has no firewalld. ufw, when active, drops the VMs' traffic to the Host. [ADR 0030](0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md) (#309) moves every port rule into Agent Box's own nft rules, with an Adapter that tells ufw. It leaves the build network under ufw, and a drop-in for `nftables.service`, to the Ubuntu tickets.
- **AppArmor.**
  - libvirt confines each VM's QEMU with a profile that `virt-aa-helper` writes from the domain. That helper refuses any file under `/etc` in its code (`valid_path`, its `restricted[]` list). So a VM whose Claude placeholder and VM secrets fw_cfg files lie under `/etc/agentbox/secrets` does not start. With the files under `/var/lib/agentbox` it did.
  - A build VM's QEMU could not reach virtiofsd's socket under `/run/agentbox/build-vm/` until one rule in the abstraction every libvirt profile includes allowed it.
  - Builds on the Host (`build_vm=false`) fail under Ubuntu's `bwrap-userns-restrict` profile, which denies the mount bootc-image-builder's osbuild needs on the Host.
- **The Host's facts.**
  - QEMU runs as `libvirt-qemu`, whose group is `kvm`, not `qemu`.
  - Fedora's keys lie under `/usr/share/distribution-gpg-keys/fedora`.
  - The reboot check is `/var/run/reboot-required`, not `dnf needs-restarting`.
  - libvirt-guests reads `/etc/default/libvirt-guests`, a file of the libvirt package, not `/etc/sysconfig/libvirt-guests`.
- **Packaging.** Every dependency has an Ubuntu package except firewalld. The Control Room UI exists only inside the RPM.

## Decided by the owner (2026-12-17 and 2026-12-18)

- **An Ubuntu Host comes before the Mac Host.**
- **Ubuntu 26.04 LTS only**, as a support choice.
- **The privilege path is ADR 0029's command helper, and the firewall is ADR 0030's model.**
- **The VM secrets and the Claude placeholder fw_cfg files move from `/etc/agentbox` to `/var/lib/agentbox`, on every Host, with no migration.**
- **On Ubuntu, Builds run only in build VMs.** This amends [ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md):
  - On Ubuntu setup never writes `build_vm=false`.
  - On an unfit Host, Builds fail with `build_vm_no_kvm` or `build_vm_memory`.
  - `agentbox set-settings build_vm=false` refuses there, also as root on the CLI, with the stable code `build_vm_required` ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)).

## Follows from it, or proposed

### Reasons and readings (this record's, not the owner's words)

- The Mac Host (#302) needs hardware for its test that is not there yet, and continues once it is. Ubuntu needs none of it, and its gaps are known from a working install.
- One Ubuntu release keeps the test matrix small. Ubuntu 24.04 would still have classic sudo, so sudo is not the reason for 26.04.
- An Ubuntu Host keeps every Linux mechanism Agent Box rests on. What it needs (the command helper, the firewall Adapter, the Host's facts) also serves the Mac Host's seams (ADR 0028). With the command helper there is no sudoers rule and no sudo dialect per distribution.
- Builds on the Host are what the build VMs exist to avoid. On Ubuntu they would need Agent Box to weaken an AppArmor profile Ubuntu ships for the whole Host.
- For the fw_cfg files: no local AppArmor rule can lift `virt-aa-helper`'s refusal of `/etc`. The VM variables and SSH access already lie under `/var/lib/agentbox`, and one place on every Host keeps the code and the docs single.

### Proposed

The tickets of #311 may refine these. Points marked "confirmed by the owner" are decided.

- **The update that moves the VM secrets** (#312). Under the alpha rule no code knows the old paths.
  - After the update, the VMs get no secret values until the owner sets them again.
  - The old files stay where they are, with the values in plain text: `/etc/agentbox/secrets/env-<vm>` and `claude-placeholder-<vm>`. `delete` leaves them.
  - The commit that moves them carries a `BREAKING CHANGE:` footer, from which the Release's notes are made (`.release-it.mjs`, CHANGELOG.md), and docs/releasing.md says the same: the VM secrets must be set again; then the owner must delete the old files, but only once every paused VM has been woken, since a paused VM's saved state names the old files and its QEMU reads them when it wakes. The command: `sudo find /etc/agentbox/secrets \( -name 'env-*' -o -name 'claude-placeholder-*' \) -delete`.
  - `/etc/agentbox/secrets` and the SSH host key there keep their owner and modes.
  - The Claude placeholder needs nothing more: `regenerate` writes its fw_cfg copy from the placeholder in `/etc/agentbox/claude`.
- **Unfit Ubuntu Hosts, precisely.** Setup warns on a Host without `/dev/kvm`, or with too little memory (less than 15 GiB of `MemTotal`, about a 16 GiB machine). A Build fails with `build_vm_no_kvm` without `/dev/kvm`, and with `build_vm_memory` when less than the build VM's 8 GiB is available (`MemAvailable`) as it starts. A stored `build_vm: false` makes a Build fail with the new code. Nothing falls back to the Host, as ADR 0025 already requires (#315).
- **A `.deb` next to the RPM** (#317), built from the same tag. This amends ADR 0009's "ships as a Fedora RPM". It ships in the same release with the RPMs and is covered by `SHA256SUMS`.
  - `Architecture: amd64`, not `all`: the code is Python, but the Host's facts name x86_64 only and the package depends on `qemu-system-x86`.
  - Both packages run the same package logic, `rpm/agentbox-package` (#200), from their maintainer scripts; it has no `sudoers-check` since #307. That script never runs agentbox and never enables, starts or opens anything. A step outside that rule, such as an AppArmor reload if one is needed, is a step of the `.deb`'s own `postinst`. The files both packages ship (units, sysusers, tmpfiles) come from one place.
  - The dependencies are mapped one to one, plus `apparmor`; firewalld and sudo have no counterpart. `systemd-sysusers` and `systemd-tmpfiles --create` run from `postinst`, and `python3 -m compileall` stands in for `%py_byte_compile`.
- **The Host's facts per distribution** (#313). `paths.py` reads `/etc/os-release` through `paths.host` and passes its `ID` to `hostfacts.py`, which stays a leaf. `ID=ubuntu` gives Ubuntu's facts, anything else Fedora's, so a Fedora Host is unchanged.
  - QEMU's user is `libvirt-qemu` on Ubuntu.
  - QEMU's group splits in two:
    - **QEMU's own group** owns a VM's System disk (`lifecycle.py`). It is `qemu` on Fedora and `kvm` on Ubuntu, as libvirt's dynamic ownership sets it.
    - **The group that reads QEMU's files** owns the fw_cfg files (`generate.fw_cfg_file`), the SSH host key, and a build VM's run directory and virtiofsd socket (`build_vm_run.py`). It must have no member but QEMU's user. It is `qemu` on Fedora. On Ubuntu `kvm` does not qualify, since people join it to use `/dev/kvm`. Confirmed by the owner on 2026-12-18: a group of Agent Box's own with `libvirt-qemu` as its only member, made by a sysusers file only the `.deb` ships (a shared file would create a `libvirt-qemu` user on Fedora). Setup warns when the group has another member, or a user has it as primary group.
  - On Ubuntu, setup warns and `host_warnings` carries a code of its own when libvirt does not confine QEMU with AppArmor: the AppArmor module is not enabled (`/sys/module/apparmor/parameters/enabled`), or libvirt's security model is not `apparmor` (`virsh capabilities`, `<secmodel><model>`). One shared group cannot separate one VM's QEMU from another's; only AppArmor does there (#313).
  - Fedora's keys come with the `.deb` itself (see below), under `/usr/share/agentbox/fedora-keys`. The reboot check reads `/var/run/reboot-required` and its `.pkgs`, and the install hint says `apt install`.
- **libvirt-guests through a systemd drop-in** on every Host, if `libvirt-guests.sh` takes its settings from the environment on both distributions. Otherwise Fedora keeps writing `/etc/sysconfig/libvirt-guests`, and on Ubuntu, where `/etc/default/libvirt-guests` is a dpkg conffile of the libvirt package that Agent Box never edits, the owner decides (#313).
- **AppArmor for the build VMs' virtiofsd sockets** (#314), in this order of preference:
  1. none, if Ubuntu 26.04's `virt-aa-helper` already adds a domain's virtiofs `<source socket>` to that domain's own profile. Upstream it adds filesystem sources only for path-driver filesystems, so this is likely not the case;
  2. otherwise a static AppArmor seclabel for the build VMs only, with a profile of Agent Box's own that includes libvirt's abstraction and adds the paths a build VM needs (its disks, run directory and socket);
  3. otherwise the narrowest path rule in a file of Agent Box's own that libvirt's abstraction includes (`abstractions/libvirt-qemu.d/`, which upstream libvirt includes; checked for 26.04 in #314).

  The `local/` files belong to the owner and the libvirt package.
- **Fedora's keys in the `.deb`**, confirmed by the owner on 2026-12-18: the `.deb` carries Fedora's release keys itself, so a Release that moves `fedora-bootc` to a newer Fedora release does not wait for Ubuntu's `distribution-gpg-keys`.
- **The Control Room UI tarball as a release asset.** CI builds the UI once from the lockfile ([ADR 0011](0011-the-control-room-ui-is-built-in-ci.md)) and both packages take the same tarball, which the release carries too.
- **CI builds and tests the `.deb`** on every pull request, in `ubuntu:26.04` containers, with an install test and an update and removal test like the RPM's (#317).
- **A test of the whole Host on Ubuntu 26.04** (#318): a script that repeats the install of 2026-12-17 with the package alone. Confirmed by the owner on 2026-12-18: a documented manual check before each Release. A full Build needs more disk than a GitHub-hosted runner has (#320), which stays open for now.
- **ufw and the build network** (#316): openings for DHCP and DNS on the bridge `aboxbuild`, and `ufw route allow in on aboxbuild` for its NAT egress. The build network's own chains still decide what a build VM reaches. Also the drop-in for `nftables.service` that ADR 0030 proposes.

## Trade-offs

These are considered here, not given as the owner's reasons.

- **Two packages to test and release.** ADR 0009 deferred a deb for this reason. #192 and #200 put the distribution's assumptions in single places, and the command helper and the Adapter remove the two largest differences. What stays is a second CI job and a second release asset.
- **One Ubuntu release.** An owner on Ubuntu 24.04 or 26.10 has no supported way. The next LTS needs a decision of its own.
- **The update that moves the VM secrets.** Every owner who set VM secrets must set them again. Until the owner deletes the old files, their values stay in plain text under `/etc/agentbox/secrets`, readable by root and QEMU's group as before, and `delete` of a VM leaves them. So on an updated Host, "delete removes the VM's secrets" (ARCHITECTURE.md, VMs; docs/claims.md) holds only once the owner has deleted the old files. A one-time move in the code would avoid both, but it is the kind of upgrade shim the alpha rule rules out.
- **Unfit Ubuntu Hosts.** A Host without KVM runs no Builds at all on Ubuntu, where Fedora would run them on the Host. Without a Build it has no Image, so it cannot run a VM. A Host with less than 16 GiB builds only while 8 GiB are available.
- **Ubuntu's `distribution-gpg-keys` is frozen** at the version 26.04 shipped. Without Fedora's keys in the `.deb` (above), the build VMs' image check fails on Ubuntu when `fedora-bootc` moves to a Fedora release whose key that package lacks. Carrying the keys makes the package a source of Fedora's keys, updated with each Release.
- **The group of QEMU's files.** A group of Agent Box's own means adding `libvirt-qemu`, a user of the libvirt package, to it.
- **Per-VM separation for the virtiofsd sockets.** On Fedora, sVirt gives each QEMU a label of its own, so no other VM's QEMU can open a build VM's socket. On Ubuntu every QEMU runs as `libvirt-qemu`, so file permissions do not separate them. If the AppArmor rule has to go into the shared abstraction (the third choice above), every libvirt-confined QEMU on the Host may connect to a build VM's virtiofsd socket while it exists: agent VMs and the owner's own VMs. A QEMU that a VM has escaped into could then try to reach a build VM's output directory. #314 records what remains in ARCHITECTURE.md, "The boundary of a VM".
- **One VM's QEMU from another's.** On Ubuntu, what keeps one VM's QEMU from reading another VM's fw_cfg files (its VM secrets) and disks is the per-domain AppArmor path rules `virt-aa-helper` writes, and nothing else: every QEMU runs as `libvirt-qemu` in the same group, and sVirt's per-VM labels do not exist there. If AppArmor is off or libvirt uses another security driver, nothing separates them; the setup warning and `host_warnings` code above make that visible, they do not prevent it.

## Considered Options

- **An ACL instead of a group for QEMU's files on Ubuntu** (`root:root` 0600 plus `setfacl -m u:libvirt-qemu:r`): not taken, open for the owner. It needs no group of Agent Box's own and no change to `libvirt-qemu`'s groups, but it depends on ACL support of the filesystem under `/var/lib/agentbox`, adds `setfacl` and `getfacl` to the tools, and splits the code from Fedora, where the group stays. A file that is copied or restored without ACLs loses QEMU's access silently.

- **The Mac first**: not taken. It waits for hardware, and its seams are larger: a runner, pf, launchd and a log.
- **Ubuntu 24.04 and 26.04**: not taken. Two releases double the matrix; 24.04's classic sudo would not matter once the command helper exists.
- **Debian too**: not taken for now. Its packages and AppArmor defaults differ in details nobody tested; it can follow on the same `.deb` logic.
- **An AppArmor override for `/etc`**: not possible. `virt-aa-helper` refuses `/etc` in its code, before any rule is read.
- **Moving the fw_cfg files on Ubuntu only**: not taken. Two places per file would need per-distribution paths in `footprint.py`, its tests and the docs, for no gain on Fedora.
- **Builds on the Host on Ubuntu**, by relaxing `bwrap-userns-restrict` or allowing unprivileged user namespaces: not taken. It weakens a Host-wide protection, which is the owner's choice and not this project's, to keep a way ADR 0025 already treats as second best.
- **An apt repository or a PPA**: not now. The `.deb` is a release asset, as the RPM is until COPR (#5).

## Not part of this

- Debian, Ubuntu releases other than 26.04 LTS, and Ubuntu derivatives.
- aarch64 (step 2 of #302).
- macOS (#302, ADR 0028).

## Consequences

- Agent Box will ship for two Linux distributions. Each Release is tested on both, in containers on every pull request, and the whole Host on Ubuntu as #318 decides.
- On every Host, the VM secrets file and the Claude placeholder's fw_cfg copy lie under `/var/lib/agentbox`. On a Host updated across that change, the old files keep their values under `/etc/agentbox/secrets`, and no code deletes them, until the owner does.
- On Ubuntu, `build_vm` cannot be off, as ADR 0028 already found for a Mac Host.
- README.md says an Ubuntu Host is decided and not built. Ubuntu stays not supported until #318's check of the whole Host passes.
- [ADR 0009](0009-agent-box-ships-as-a-fedora-rpm.md), [ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md) and [ADR 0028](0028-a-mac-becomes-a-host-natively.md) carry an amendment. ARCHITECTURE.md, GLOSSARY.md ("VM secrets": the values lie in `/var/lib/agentbox`) and [docs/claims.md](../claims.md) change with the tickets that change the code.
