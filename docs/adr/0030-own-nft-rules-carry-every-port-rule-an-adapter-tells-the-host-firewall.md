# Agent Box's own nft rules carry every port rule; an Adapter tells the Host firewall

Status: The decision ("Decided by the owner") was accepted by the owner on 2026-12-17 and 2026-12-18. The proposals ("Follows from it, or proposed") are open to refinement in #309. The owner confirmed five of them on 2026-12-18: the names, the firewalld zone, the update path, `Requires: firewalld`, and the ufw side in #309 with a CI job against real firewalls. Implemented in #309.

## Context

A Host keeps its ports in two places.

- **The VM networks** are closed by Agent Box's own nft table, `inet agentbox_vm`.
  - `regenerate` writes it to `/etc/agentbox/vm-input.nft` (`nft_rules` in `agentbox/generate.py`), and `agentbox-vmnet.service` loads it at boot. Its input chain hooks in at priority -5, before firewalld's chains.
  - firewalld must still be told: its zone `libvirt` opens 53, 443, 9100 and 9101 to the VM bridges ([ADR 0014](0014-the-proxy-is-transparent.md), `host_firewall.vm_ports`). An accept in Agent Box's table does not stop firewalld's own chain from rejecting the packet later.
- **Network mode's ports** are kept only by firewalld.
  - The Control Room listens on the bind address, and every Orca port (6801-7054) and SSH port (2201-2454) listens on every address, IPv4 and IPv6 (`hostsetup.port_listen`).
  - Rich rules in firewalld's default zone accept the home network on these ports and reject the rest over both families (`agentbox/firewall.py`). They also reject 6768-6800 and 16768, where the desktop Orca runtime listens.
  - `agentbox setup` sets these rules before any port listens on every address. It takes back what a switch replaced only once no port does (`_firewall` and `_take_back` in `agentbox/setup.py`, with the file `pending/home-network-rules.json`).
  - `regenerate` and `set-ssh` add the rules of the SSH ports ([ADR 0020](0020-ssh-into-a-vm-through-its-own-host-port.md)).

The second place does not carry over to other Hosts:

- **Ubuntu.** It has no firewalld. ufw may be active, or no firewall at all. A Host with no firewalld has no rule for Network mode.
- **An active Host firewall cannot be skipped.** A drop or reject in any nft base chain is final, whatever another table accepts. ufw's default policy drops incoming packets, so Agent Box's own table alone cannot make a port reachable while ufw is active. The same holds for firewalld.
- **firewalld's zones.** A rich rule applies only in its zone. A LAN interface in a zone other than the default one gets none of the rules in `agentbox/firewall.py`.

[ADR 0028](0028-a-mac-becomes-a-host-natively.md) names the firewall as one of the seams a Mac Host needs, and expects the same seams to serve Ubuntu Hosts.

## Decided by the owner (2026-12-17 and 2026-12-18)

- **Agent Box's own nft rules carry every security rule on every Linux Host.** A small **Adapter** works with whatever Host firewall is active: firewalld on Fedora, ufw on Ubuntu when it is active, nothing when none is. An active firewall cannot be skipped, because a drop in any nft base chain wins, so the Adapter must tell it.
- **Defence in depth:**
  - Network mode's port rules move into the own nft rules. They cover the Control Room's port, which binds the bind address only, and the Orca ports 6801-7054 and SSH ports 2201-2454, which listen on every address in Network mode. The rules accept loopback, accept the home network, reject everything else, and reject IPv6 explicitly.
  - These rules live **in their own table and unit**, ordered `Before=sockets.target`. The Orca and SSH socket units and `agentbox-web.service` depend on that unit.
  - **The Adapter opens ports only from the home network**, where the firewall can express that. It opens the VM ports on the VM bridges.
- **The Adapter keeps setup's note-and-take-back scheme** for what it adds, and reports what it found.
- **A `host_warnings` code** says when a firewall is active but not told, or when the own rules are not loaded.
- **Fedora first.** It is implemented and tested on Fedora before any Ubuntu work.

## Follows from it, or proposed

#309 may refine these. Points marked "confirmed by the owner" are decided.

- **Two layers.** The Adapter opens nothing beyond the home network. So a missing Own table still fails closed where the Host firewall's policy drops what is not opened. With no Host firewall the Own table is the only layer, which is why it is ordered before the ports.
- **Names**, confirmed by the owner on 2026-12-18.
  - The Own table is `inet agentbox_ports`, its file `/etc/agentbox/ports.nft`, and its unit `agentbox-ports.service`, shipped in the RPM.
  - The warning codes are `port_rules_not_loaded`, `host_firewall_not_told` and `host_firewall_unknown` (below).
  - No unit of a VM can take the unit's name: a VM's units are named `agentbox-<kind>-<vm>` (`footprint.UNIT_TEMPLATES`).
  - The Adapter is a module of its own, for example `agentbox/host_firewall.py`.
- **The rules** are one nft transaction (`table`, `delete table`, then the table), as `nft_rules` writes the VM networks'. nft applies a file whole or not at all: a reload that fails leaves the table that was loaded, and a reload that succeeds has no gap.
  - **The port set** is the union of every recorded and noted Host setup's Control Room port, 6768-7054, 16768 and 2201-2454. The input chain hooks in before firewalld's and ufw's chains, at priority -5 as `agentbox_vm` does, and sends that port set to a chain that does this, in order:
    1. `iifname { "abox-*", "aboxbuild" } return`. Traffic from the VM networks and the build network stays `agentbox_vm`'s to decide (`registry.bridge`, `build_vm_run.BRIDGE`). Without this rule, a Control Room port of 53, 443, 9100 or 9101 would reject every VM's traffic to the Host. #308 (ADR 0029) proposes refusing a Control Room port below 1024, which would remove that case, but the chain does not depend on it.
    2. `iifname "lo" accept`.
    3. `ct state established,related accept`. Replies to the Host's own outbound connections are not rejected when their local port happens to be in the set, for example an ephemeral port equal to a Control Room port of 32768 or above.
    4. Accepts each home network over IPv4 only on its own Host setup's Control Room port, 6801-7054 and 2201-2454.
    5. `meta nfproto ipv6 reject`.
    6. Rejects the rest.
  - So the home network cannot reach 6768-6800 and 16768, which the rich rules also reject.
  - **The recorded and noted Host setups.** The set is the recorded Host setup plus every Host setup that setup has noted and not yet taken back. Each brings its mode, Control Room port and home network.
    - The table is empty only while the recorded Host setup is Local-only and nothing is noted. So Local-only keeps "no firewall rules for any other network".
    - A switch from Network mode keeps the old rules until setup takes them back. `regenerate`, a reload and a reboot never drop a rule that setup still holds.
- **Noted items.** `pending/home-network-rules.json` holds a JSON list of firewalld rich-rule strings. It becomes Adapter-neutral, holding two kinds of item:
  - Host setups, as their mode, Control Room port and home network, for the Own table;
  - the Adapter's openings, each with the firewall it went to (`firewalld` with its zone, or `ufw`) and its rule.

  A file that is a JSON list of strings is read as the firewalld rich rules it names, in the default zone, and never fails with a traceback.
- **The unit.**
  - `Type=oneshot`, `RemainAfterExit=yes`, and `ExecStart=` and `ExecReload=` both run `nft -f` on the file.
  - **No `ExecStop`.** A stop, an update or the package's removal leaves the table in the kernel. `agentbox-vmnet.service` deletes its table on stop, which here would open the ports. The package relies on that unit never being stopped (`rpm/agentbox.spec`, `%preun`; [docs/releasing.md](../releasing.md), "What stays").
  - `DefaultDependencies=no` and `After=local-fs.target`. With the default dependencies, `Before=sockets.target` would be an ordering cycle through `basic.target`. For the same reason the unit is ordered after neither `firewalld.service` nor `nftables.service`: both keep the default dependencies and start after `basic.target`.
  - It is in neither the stop list nor the restart list of the spec.
  - After a removal, the table and the unit's link in `sockets.target.wants` stay; the link dangles. [docs/releasing.md](../releasing.md) lists both under "What stays", as it lists `agentbox-vmnet`'s.
  - The socket units of the Orca and SSH ports and `agentbox-web.service` have `Requires=` and `After=` on it in both modes. A failed load fails their start, and stopping the unit stops them first.
  - #309 checks on Fedora whether firewalld's start and reload leave the table, as they leave `agentbox_vm`.
- **Loading.** Setup, `regenerate` and `set-ssh` always run `systemctl reload-or-restart agentbox-ports.service`, whether or not `ports.nft` changed.
  - It starts the unit when it is inactive and reloads it otherwise. Since the unit has `ExecReload=`, it never restarts it.
  - Each load is atomic and idempotent. So a reload that failed, or a table that `nftables.service` flushed, is loaded again by the next command.
  - A load that fails stops the command before any socket is written, restarted or enabled.
- **The order of setup's steps** keeps the three promises of [Host access](../../ARCHITECTURE.md#host-access) for both layers. Those promises are: the rules come before any port listens on every address; a run that stops keeps them; they are taken back only once no port listens on every address.
  1. The step that enables `agentbox-vmnet.service` writes `ports.nft` from the recorded Host setup plus everything noted, loads it, and enables `agentbox-ports.service`. On a first setup the table is empty. So a setup that stops at any later step leaves a file for the next boot.
  2. The step "Firewall for the home network" works in this order:
     1. It notes the new Host setup, the openings the Adapter is about to add, and what the replaced Host setup had that the new one does not.
     2. It writes and loads the table for the recorded Host setup plus everything noted.
     3. Only then does it let the Adapter add its openings.

     All of this happens before `regenerate`.
  3. `regenerate` writes the table from the recorded Host setup plus everything noted, and loads it, before any unit.
  4. The last step keeps the guard for a VM being deleted. It takes back each noted opening from the firewall the item names, not from the one detected now. A firewalld that is installed but not running is changed through `firewall-offline-cmd`, so its permanent rich rules do not outlive the switch. It then writes and loads the table for the recorded Host setup alone, and clears what was noted.

  `set-ssh` loads the table and the Adapter's SSH openings before it enables an SSH socket.
- **The Adapter.**
  - It detects one of these states:
    - `firewalld`: firewalld is running;
    - `firewalld` offline: firewalld is enabled but not running;
    - `ufw`: ufw is active;
    - `none`;
    - `unknown`.
  - **firewalld offline** gets its openings through `firewall-offline-cmd`, and they are noted. So the next start of firewalld has them. A firewalld that is neither running nor enabled counts as `none`.
  - **ufw inactive** gets no rules. If the owner switches ufw on later, the ports fail closed until `regenerate` tells ufw, and `host_firewall_not_told` names it meanwhile.
  - **`unknown`** is detected best-effort. It has two cases:
    - a firewall the Adapter cannot read: `firewall-cmd`, `ufw status` or `nft list ruleset` fails, or answers in a form it does not know;
    - an input base chain with a drop policy that none of these owns:
      - Agent Box's tables (`agentbox_vm`, `agentbox_ports`);
      - firewalld's table;
      - libvirt's and netavark's (podman's) tables;
      - in tables that iptables-nft shares (`ip filter`, `ip6 filter`), the chains of ufw (`ufw-*`) and docker (`DOCKER*`), and docker's own tables with its nftables backend.

    #309 names the tables and chains as the real programs make them, and tests them with the fake nft. Detection misses a chain with an accept policy whose last rule drops, and rules in legacy iptables, which nft does not list.
  - It tells each firewall it found. It changes nothing for `unknown` and calls nothing for `none`.
  - The setup step that opens the zone `libvirt` becomes "Host firewall" and says what it found. That step and `regenerate` run whether or not firewalld runs.
- **firewalld** keeps the rich-rule strings that `agentbox/firewall.py` writes, rejects included. The rejects also cover a zone whose target accepts.
  - The rules go into the zone of the interface that holds the bind address, or the default zone when no zone names that interface. The owner confirmed this on 2026-12-18.
    - While firewalld runs, the zone comes from `firewall-cmd --get-zone-of-interface`.
    - While it is stopped, the zone comes from `firewall-offline-cmd --get-zone-of-interface`, or else the default zone. A zone that NetworkManager assigns at runtime is not in that configuration, so it is missed then.
  - Where that zone is the default one, which is the usual case, an updated Host keeps the rules it has. Elsewhere the rules already in the default zone stay there, and they accept only the home network.
- **ufw**, which in #309 is complete in code and tested with a fake `ufw`, though no Host runs it until the Ubuntu tickets. The owner confirmed on 2026-12-18 that it lands in #309, although it is Ubuntu work inside "Fedora first".
  - `ufw allow from <home network> to any port <p> proto tcp`, with ranges written `6801:7054`.
  - For the VMs, `ufw allow in on abox-+ to any port <p> proto <tcp|udp>` for 67/udp, 53/udp, 53/tcp, and 443, 9100 and 9101 over TCP. That form was tested on Ubuntu 26.04 on 2026-12-17.
  - Each rule carries a comment naming Agent Box, and is noted and taken back as the rich rules are.
  - The build network's bridge `aboxbuild` does not match `abox-+`. With ufw active, a build VM loses DHCP and DNS to the Host, and ufw's forward policy (drop by default) cuts its NAT egress. The Ubuntu tickets cover both.
    - _Amended by #316 (2026-12-18):_ with ufw active, the Adapter opens 67/udp, 53/udp and 53/tcp on `aboxbuild` and adds `ufw route allow in on aboxbuild` while `build_vm` is on, and takes them back when the build network goes. The build network's forward chain still decides what a build VM reaches. Its drops include the Host setup's home network ([ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md)'s amendment).
- **Warnings** in `host_warnings` and the `services` event:
  - `port_rules_not_loaded`: in Network mode, the table in the kernel is not what the file says.
    - It is checked in the kernel, as `build_vm_run.rules_problem` checks the build network's chains: the check lists the table with `nft list table` and compares normalised listings.
    - Normalising is needed because nft sorts and merges port sets, prints the priority as `filter - 5`, and prints `meta nfproto ipv6 reject` as `reject with icmpv6 port-unreachable`.
    - Where nft cannot be asked (no root), this code is not reported, and nothing else is reported in its place. `agentbox status` needs root, so this matters only for callers that run without it.
  - `host_firewall_not_told`: an active firewall lacks an opening, read from its running state.
  - `host_firewall_unknown`: detection found `unknown`.

  Each goes into the API docs and both UI locales ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)). Host warnings pass through the backend as they are and are not in its error table. `agentbox watch` asks for warnings on every poll, so the firewall part may be cached for about a minute.
- **The update to this Release**, confirmed by the owner on 2026-12-18.
  - The unit is shipped. What an updated Host lacks is `/etc/agentbox/ports.nft`, which only `setup` or `regenerate` writes. The update restarts `agentbox-web.service`, which then requires `agentbox-ports.service`, whose start fails without the file.
  - So the Control Room is unreachable after the update, also on loopback. Either of these fixes it: `sudo agentbox setup`, or `sudo agentbox regenerate` followed by `sudo systemctl restart agentbox-web.service`. An owner who reaches the Control Room over the network must log in at the Host to run them.
  - The firewalld rules the Host has hold meanwhile. The Orca and SSH ports keep working, since their units change only at the next `regenerate`.
  - There is no compatibility shim: this is alpha, and breaking it is accepted. [docs/releasing.md](../releasing.md) and the Release's notes say so plainly.
  - `rpm/agentbox-package` cannot write the file in `%posttrans`. The update's restart is deferred to systemd's transaction file trigger. That trigger runs at priority 900900, and rpm runs triggers above 100000 before the standard scriptlets, so the restart comes before `%posttrans`.
  - `%post` would come early enough, but writing the file needs the Host setup and the noted items read and the rules built, which is agentbox's own code. The package script rules out running agentbox inside a transaction.
- **For the Ubuntu tickets:** a drop-in for `nftables.service` that reloads the ports unit after nftables.service changes the ruleset (below). For example, `ExecStartPost=`, an added `ExecReload=` line and `ExecStopPost=`, each `systemctl --no-block reload agentbox-ports.service`.
  - _Amended by #316 (2026-12-18):_ the drop-in loads the files itself instead: each of these hooks runs `nft -f /etc/agentbox/ports.nft` when the file exists, and `nft -f /etc/agentbox/vm-input.nft` while `agentbox-vmnet.service` runs or starts, so the inet `agentbox_vm` table with the build network's chains comes back too. `--no-block` would only queue a job: the nftables service's start, reload or stop would end before the tables were back, and a failed load would go unseen. A blocking `systemctl` there could wait on a job ordered against nftables.service. The hook only asks systemctl for a state, and a failed load fails it.
- **Tests**:
  - The rules are loaded into a real nft in an unprivileged namespace and listed back, as `tests/test_build_vm_run.py` does for the build network, and checked by the same code as the warning. One case uses a Control Room port of 443.
  - That each reject ends the packet is asserted from the listing: the chain's last rule is a reject, with nothing after it. A veth pair between two user namespaces could also show it with real packets.
  - The shipped units pass `systemd-analyze verify`, a test that skips itself where that program is absent.
  - Each rewritten claim's test checks both layers.
  - A CI job of its own runs against real firewalls, confirmed by the owner on 2026-12-18. The normal suite keeps the fakes, since it runs without root or services.
    - It runs on GitHub's Ubuntu runner, with root and systemd: once with firewalld installed and running, once with ufw active.
    - Agent Box sets up Network mode, and real packets come from two network namespaces, one in the home network and one outside it, over IPv4 and IPv6. The first reaches the ports, the second is rejected.
    - It repeats with the Own table stopped, which shows what the Host firewall alone still keeps out.
    - It tests firewalld from Ubuntu's package, not Fedora's build: the same code, not the same version.
- `Requires: firewalld` stays in the spec until the Ubuntu package. The owner confirmed this on 2026-12-18.

## Trade-offs

These are considered here, not given as the owner's reasons.

- **Two layers where a firewall is active.** On Fedora, Network mode's ports are kept twice: by the Own table and by firewalld's rich rules, whose rejects come before the zone's own ports. Either one missing still keeps the ports to the home network. Setup, `regenerate` and the take-back keep both in step. With a Host firewall whose policy does not drop, there is one layer (see Known limits).
- **One layer where none is active.** Then the Own table is all there is. The table's ordering before the sockets, the `Requires=` and the missing `ExecStop` keep Agent Box's own units from opening a port with no rule in front of it. Another program that flushes the ruleset is not covered (see Known limits). The kernel check makes a table that is gone visible.
- **An Own table with an Adapter that opens the ports to everyone.** It is simpler: the Adapter adds one opening per port and needs no source address. But every stop, failed start, update or boot window of the table's unit would leave the Control Room, every Orca port and every SSH port open to every network. With the rich rules, the same event drops only the VM networks' rules. Defence in depth avoids it.
- **An update needs `setup`**, or `regenerate` and a restart of the Control Room, before the Control Room starts again. The alternative, a unit that starts the Control Room without the rules when their file is missing, fails open.
- **More firewalls than the Adapter knows.** A Host whose firewall is neither firewalld nor ufw, or a ruleset that `iptables` or `nftables.service` loads, gets a warning at best, not an opening.

## Considered Options

- **firewalld alone, and ufw rules for Ubuntu:** not taken. Each firewall would carry its own copy of every rule, and a Host with no firewall would have none.
- **Own rules only, with the active firewall left out:** not possible. A drop in its base chain wins over an accept in Agent Box's table, so the VMs would lose their way out and the Control Room would be unreachable.
- **Turning the Host firewall off, or replacing it:** not taken. It changes the Host's protection for everything else on it, which is the owner's choice and not this project's.
- **Own rules with an Adapter that opens the ports to everyone:** not taken, for the trade-off above.
- **Keeping the rules in `agentbox_vm`:** not taken. That table is deleted whenever `agentbox-vmnet.service` stops or restarts, and that unit is ordered after firewalld, after the sockets listen.

## Known limits

- **firewalld's zones.** The Own table keeps every network but the home network out, whatever zone the LAN interface is in. The home network reaches the ports only if that interface's zone lets it, and the Adapter adds its rules to that zone. Fedora Workstation's zone `FedoraWorkstation` accepts TCP and UDP 1025-65535, so there the home network reaches these ports even without the Adapter's rules. A zone that rejects them needs those rules.
- **A Host firewall that does not drop** what is not opened is no second layer for these ports. Examples are ufw with its incoming policy set to allow, or a firewall that opens 6801-7054 or 2201-2454 to everyone. A missing Own table then leaves the ports open beyond the home network. `port_rules_not_loaded` and `host_firewall_not_told` are the only detection.
- **Other bridges on the Host are rejected.** In Network mode the table rejects the Control Room's, Orca and SSH ports from every interface except loopback, the VM bridges and the home network.
  - That includes libvirt's `virbr0` and podman's and docker's bridges, whose firewalld zones may accept them (zone `libvirt`, docker's zone with target `ACCEPT`).
  - A container on the Host cannot reach the Control Room or an Orca port through such a bridge. The Release's notes say so.
- **`nftables.service` flushes the whole ruleset.**
  - It does so when it stops or reloads (`nft flush ruleset`), and at start too when its configuration begins with `flush ruleset`. Ubuntu's stock `/etc/nftables.conf` does, as checked in an Ubuntu 26.04 VM.
  - Each of these removes this table, as it removes `agentbox_vm` and firewalld's. The next command that loads the table repairs it, as does `systemctl reload agentbox-ports.service`.
  - **At boot** it opens a window. nftables.service starts after `basic.target`, so after the sockets listen. On a Host where it is enabled, with such a configuration and no Host firewall, the flush removes the table, and the ports listen on every address with no rule in front of them until the table is loaded again.
  - On Ubuntu 26.04 nftables.service is disabled by default, so the window exists only where the owner enabled it. `port_rules_not_loaded` is the only detection. The drop-in proposed for the Ubuntu tickets closes the window.
    - _Amended by #316 (2026-12-18):_ the drop-in narrows the window rather than closing it. Its load is the next command after the stock one, so the tables are gone only between the two. A connection opened in that moment stays accepted as established until it closes.
- **The home network is IPv4**, as the Host setup requires (`hostsetup.parse`). Over IPv6 these ports are reachable only on loopback.

## Consequences

- Network mode keeps its ports to the home network on any Linux Host, with or without a Host firewall, within the limits above.
- The Adapter becomes the firewall seam that [ADR 0028](0028-a-mac-becomes-a-host-natively.md) names for a Mac Host. pf on a Mac is not part of it.
- These describe firewalld's rich rules. The PR of #309 must rewrite them:
  - ARCHITECTURE.md (Host access, VMs, Setting a Host up, The Host, What no test covers);
  - README.md;
  - [docs/releasing.md](../releasing.md);
  - the rows of [docs/claims.md](../claims.md) that quote the rich rules and setup's handling of them.
- GLOSSARY.md has "Host firewall", "Adapter" and "Own table".
- [ADR 0014](0014-the-proxy-is-transparent.md) and [ADR 0020](0020-ssh-into-a-vm-through-its-own-host-port.md) carry an amendment.
