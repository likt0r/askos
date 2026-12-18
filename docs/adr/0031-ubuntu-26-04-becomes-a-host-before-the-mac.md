# Ubuntu 26.04 LTS becomes a Host, before the Mac

Status: The decision ("Decided by the owner") was accepted by the owner on 2026-12-17 and 2026-12-18. The proposals ("Follows from it, or proposed") are open to refinement in the tickets of #311. Nothing is implemented; the steps are tracked in #311.

## Context

Agent Box runs on a Fedora x86_64 Host only, and ships as a Fedora RPM ([ADR 0009](0009-agent-box-ships-as-a-fedora-rpm.md)). #192 collected the Fedora, x86_64 and libvirt assumptions in single places: `agentbox/hostfacts.py`, `agentbox/paths.py`, `agentbox/domain_args.py`, `agentbox/virsh.py` and `rpm/agentbox-package`. [ADR 0028](0028-a-mac-becomes-a-host-natively.md) decided that a Mac becomes a Host natively. It left Debian and Ubuntu Hosts out: they keep systemd, journald, nftables and libvirt. The Mac Host waits for hardware for its test (#303).

On 2026-12-17 Agent Box (Release 0.14.0) was installed on Ubuntu 26.04.1 LTS in a nested-KVM VM. With local patches, Local-only mode worked end to end:
- setup;
- a Base Build in build VMs;
- creating and starting a VM, whose DNS answered every name with the Host;
- the proxy allowing an Allowlist entry and holding or refusing other names, and refusing direct IPs;
- Activity in its journald namespace;
- the Control Room on loopback;
- `agentbox import`;
- a reboot, and libvirt-guests shutting the VMs down.

The patches showed what differs:

- **sudo.** Ubuntu's default sudo is sudo-rs, which rejects the Control Room's sudoers rule. [ADR 0029](0029-the-control-room-runs-agentbox-through-a-command-helper.md) (#307) replaces the rule with a command helper.
- **The firewall.** Ubuntu has no firewalld. ufw, when active, drops the VMs' traffic to the Host. [ADR 0030](0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md) (#309) moves every port rule into Agent Box's own nft rules, with an Adapter that tells ufw. It leaves the build network under ufw, and a drop-in for `nftables.service`, to the Ubuntu tickets.
- **AppArmor.**
  - libvirt confines each VM's QEMU with a profile that `virt-aa-helper` writes from the domain. That helper refuses any file under `/etc` in its code (`valid_path`, its `restricted[]` list). So a VM whose Claude placeholder and Secrets fw_cfg files lie under `/etc/agentbox/secrets` does not start. With the files under `/var/lib/agentbox` it did.
  - A build VM's QEMU could not reach virtiofsd's socket under `/run/agentbox/build-vm/` until one rule allowed it.
  - Builds on the Host (`build_vm=false`) fail under Ubuntu's `bwrap-userns-restrict` profile, which denies bootc-image-builder's osbuild its mount.
- **The Host's facts.**
  - QEMU runs as `libvirt-qemu`, group `kvm`, not `qemu`.
  - Fedora's keys lie under `/usr/share/distribution-gpg-keys/fedora`.
  - The reboot check is `/var/run/reboot-required`, not `dnf needs-restarting`.
  - libvirt-guests reads `/etc/default/libvirt-guests`, a file of the libvirt package, not `/etc/sysconfig/libvirt-guests`.
- **Packaging.** Every dependency has an Ubuntu package except firewalld. The Control Room UI exists only inside the RPM.

## Decided by the owner (2026-12-17 and 2026-12-18)

- **An Ubuntu Host comes before the Mac Host.** The Mac Host (#302) continues once hardware for its test is available.
- **Ubuntu 26.04 LTS only.** This is a support choice: one version keeps the test matrix small. Ubuntu 24.04 would still have classic sudo, so sudo is not the reason.
- **The privilege path is ADR 0029's command helper**, the same as on Fedora. No sudoers rule, no sudo dialect per distribution.
- **The firewall is ADR 0030's model**: Agent Box's own nft rules, and the Adapter for ufw when it is active.
- **The Secrets and the Claude placeholder fw_cfg files move from `/etc/agentbox` to `/var/lib/agentbox`, on every Host.**
  - The VM variables and SSH access already lie there.
  - No local AppArmor rule can lift `virt-aa-helper`'s refusal of `/etc`.
  - One place on every Host keeps the code and the docs single.
  - The alpha rule holds: no migration. An update drops every VM's Secret values, and the release notes tell the owner to set them again. The Claude placeholder needs nothing, since `regenerate` writes its fw_cfg copy from the placeholder in `/etc/agentbox/claude`.
- **On Ubuntu, Builds run only in build VMs.** This amends [ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md):
  - On Ubuntu setup never writes `build_vm=false`.
  - On an unfit Host, Builds fail with `build_vm_no_kvm` or `build_vm_memory`. Nothing falls back to the Host, as ADR 0025 already requires.
  - `agentbox set-settings build_vm=false` refuses there, also as root on the CLI, with a new stable code ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)).

The reasons, as the plan put to the owner gave them:

- The Mac Host needs hardware that is not there yet. Ubuntu needs none of it, and its gaps are known from a working install.
- An Ubuntu Host keeps every Linux mechanism Agent Box rests on. What it needs (the command helper, the firewall Adapter, the Host's facts) also serves the Mac Host's seams (ADR 0028).
- Builds on the Host are what the build VMs exist to avoid. On Ubuntu they would need Agent Box to weaken an AppArmor profile Ubuntu ships for the whole Host.

## Follows from it, or proposed

Proposed in the plan and the tickets of #311. The owner agreed to the plan but did not state each of these; the tickets may refine them.

- **A `.deb` next to the RPM** (#317), built from the same tag. This amends ADR 0009's "ships as a Fedora RPM". It ships in the same release with the RPMs and is covered by `SHA256SUMS`.
  - Both packages run the same package logic, `rpm/agentbox-package` (#200), from their maintainer scripts. The files they share (units, sysusers, tmpfiles) come from one place.
  - The dependencies are mapped one to one; firewalld and sudo have no counterpart.
  - `systemd-sysusers` and `systemd-tmpfiles --create` run from `postinst`, and `python3 -m compileall` stands in for `%py_byte_compile`.
- **The Host's facts per distribution** (#313), chosen at runtime from `/etc/os-release`: `ID=ubuntu` gives Ubuntu's, anything else Fedora's, so a Fedora Host is unchanged.
  - QEMU's user is `libvirt-qemu` on Ubuntu.
  - The group that may read the fw_cfg files and the SSH host key, and connect to a build VM's virtiofsd socket, must have no member but QEMU's user. On Fedora that is `qemu`. On Ubuntu QEMU's group `kvm` does not qualify, since people join it to use `/dev/kvm`. Proposed: a group of Agent Box's own with `libvirt-qemu` as its only member. This awaits the owner's answer on #311.
  - Fedora's keys come from `distribution-gpg-keys`. The reboot check reads `/var/run/reboot-required` and its `.pkgs`, and the install hint says `apt install`.
- **libvirt-guests through a systemd drop-in** on every Host, if `libvirt-guests.sh` takes its settings from the environment on both distributions. Otherwise each distribution keeps the file its unit reads (#313). A drop-in leaves Ubuntu's `/etc/default/libvirt-guests`, a file of the libvirt package, alone.
- **AppArmor rules as files of Agent Box's own** (#314), shipped in the `.deb`: one rule for the build VMs' virtiofsd sockets, in `abstractions/libvirt-qemu.d/` if 26.04's libvirt includes that directory. The `local/` files belong to the owner and the libvirt package.
- **The Control Room UI tarball as a release asset.** CI builds the UI once from the lockfile ([ADR 0011](0011-the-control-room-ui-is-built-in-ci.md)) and both packages take the same tarball, which the release carries too.
- **CI builds and tests the `.deb`** on every pull request, in `ubuntu:26.04` containers, with an install test and an update and removal test like the RPM's (#317).
- **A test of the whole Host on Ubuntu 26.04** (#318): a script that repeats the install of 2026-12-17 with the package alone. Proposed as a documented manual check before a Release, since a full Build needs more disk than a GitHub-hosted runner has. Whether that is enough is the owner's question on #311.
- **ufw and the build network** (#316): openings for DHCP and DNS on the bridge `aboxbuild`, and `ufw route allow in on aboxbuild` for its NAT egress. The build network's own chains still decide what a build VM reaches. Also the drop-in for `nftables.service` that ADR 0030 proposes.

## Trade-offs

These are considered here, not given as the owner's reasons.

- **Two packages to test and release.** ADR 0009 deferred a deb for this reason. #192 and #200 have since put the distribution's assumptions in single places, and the command helper and the Adapter remove the two largest differences. What stays is a second CI job and a second release asset.
- **One Ubuntu release.** An owner on Ubuntu 24.04 or 26.10 has no supported way. The next LTS needs a decision of its own.
- **Secrets lost on update.** Every owner who set Secrets must set them again after the Release that moves the file. The alternative, a one-time move in the code, is the kind of upgrade shim the alpha rule rules out.
- **Unfit Ubuntu Hosts cannot build.** A Host without KVM or 16 GiB of memory runs no Builds at all on Ubuntu, where Fedora would run them on the Host. Without a Build it has no Image, so it cannot run a VM.
- **Ubuntu's `distribution-gpg-keys` is frozen** at the version 26.04 shipped. When `fedora-bootc` moves to a Fedora release whose key that package lacks, the build VMs' image check fails on Ubuntu. Whether the `.deb` carries the keys itself is open (#311).
- **The `kvm` group.** Proposing a group of Agent Box's own means adding `libvirt-qemu`, a user of the libvirt package, to it.

## Considered Options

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
- On every Host, the Secrets file and the Claude placeholder's fw_cfg copy lie under `/var/lib/agentbox`. The update that moves them drops the Secret values.
- On Ubuntu, `build_vm` cannot be off, as ADR 0028 already found for a Mac Host.
- README.md says an Ubuntu Host is decided and not built. Until #317 and #318 land, Ubuntu is not supported.
- [ADR 0009](0009-agent-box-ships-as-a-fedora-rpm.md), [ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md) and [ADR 0028](0028-a-mac-becomes-a-host-natively.md) carry an amendment. ARCHITECTURE.md and [docs/claims.md](../claims.md) change with the tickets that change the code.
