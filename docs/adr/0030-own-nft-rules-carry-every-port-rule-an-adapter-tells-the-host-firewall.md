# Agent Box's own nft rules carry every port rule; an adapter tells the host firewall

Status: The decision ("Decided by the owner") was accepted by the owner on 2026-12-17 and 2026-12-18. The proposals ("Follows from it, or proposed") are open to refinement in #309. Not implemented; the work is tracked in #309.

## Context

A Host keeps its ports in two places today.

- **The VM networks** are closed by Agent Box's own nft table, `inet agentbox_vm`. `regenerate` writes it to `/etc/agentbox/vm-input.nft` (`nft_rules` in `agentbox/generate.py`), and `agentbox-vmnet.service` loads it at boot. Its input chain hooks in at priority -5, before firewalld's chains. firewalld is still told: its zone `libvirt` must open 53, 443, 9100 and 9101 to the VM bridges ([ADR 0014](0014-the-proxy-is-transparent.md), `hoststeps.libvirt_zone`), because an accept in Agent Box's table does not stop firewalld's own chain from rejecting the packet later.
- **Network mode's ports** are kept only by firewalld. The Control Room listens on the bind address, and every Orca port (6801-7054) and SSH port (2201-2454) listens on every address, IPv4 and IPv6 (`hostsetup.port_listen`). Rich rules in firewalld's default zone accept the home network on these ports and reject the rest over both families (`agentbox/firewall.py`). They also reject 6768-6800 and 16768, where the desktop Orca runtime listens. `agentbox setup` sets them before any port listens on every address, and takes back what a switch replaced only once no port does (`_firewall` and `_take_back` in `agentbox/setup.py`, with the file `pending/home-network-rules.json`). `regenerate` and `set-ssh` add those of the SSH ports ([ADR 0020](0020-ssh-into-a-vm-through-its-own-host-port.md)).

The second place does not carry over to other Hosts:

- **Ubuntu.** It has no firewalld. ufw may be active, or no firewall at all. A Host with no firewalld has no rule for Network mode.
- **An active host firewall cannot be skipped.** A drop or reject in any nft base chain is final, whatever another table accepts. ufw's default policy drops incoming packets, so Agent Box's own table alone cannot make a port reachable while ufw is active. The same holds for firewalld.
- **firewalld's zones.** A rich rule applies only in its zone. A LAN interface in another zone than the default one gets none of today's rules.

[ADR 0028](0028-a-mac-becomes-a-host-natively.md) names the firewall as one of the seams a Mac Host needs, and expects the same seams to serve Ubuntu Hosts.

## Decided by the owner (2026-12-17 and 2026-12-18)

- **Agent Box's own nft rules carry every security rule on every Linux Host.** A small **adapter** works with whatever host firewall is active: firewalld on Fedora, ufw on Ubuntu when it is active, nothing when none is.
  - The owner asked why ufw should be left out, and why not do without firewalld on Fedora too. The answer they accepted: an active firewall cannot be skipped, because a drop in any nft base chain wins. So the adapter must tell it.
- **Defence in depth**, accepted after two reviews of the plan:
  - Network mode's port rules move into the own nft rules. They cover the Control Room's port, which binds the bind address only, and the Orca ports 6801-7054 and SSH ports 2201-2454, which listen on every address in Network mode. The rules accept loopback, accept the home network, reject everything else, and reject IPv6 explicitly.
  - These rules live **in their own table and unit**, ordered `Before=sockets.target`. The Orca and SSH socket units and `agentbox-web.service` depend on that unit.
  - **The adapter opens ports only from the home network** where the firewall can express that: firewalld rich rules with a source address, and `ufw allow from <net> to any port <p> proto tcp`. It opens the VM ports on the VM bridges: firewalld's zone `libvirt`, and `ufw allow in on abox-+ …`, a form tested on Ubuntu 26.04 on 2026-12-17.
  - So with an active host firewall, a missing own table still fails closed. With no host firewall the own table is the only layer, which is why it is ordered before the ports.
- **The adapter keeps setup's note-and-take-back scheme** for what it adds, and reports what it found.
- **A `host_warnings` code** says when a firewall is active but not told, or when the own rules are not loaded. The rules are checked in the kernel, as `build_vm_run.py` checks the build network's rules.
- **Fedora first.** It is implemented and tested on Fedora before any Ubuntu work.

## Follows from it, or proposed

Proposed in the plan and its reviews. The owner was given these and did not object, but did not state them. #309 may refine them.

- **Names.**
  - The table is `inet agentbox_ports`, its file `/etc/agentbox/ports.nft`, and its unit `agentbox-ports.service`, shipped in the RPM.
  - No unit of a VM can take that name: a VM's units are named `agentbox-<kind>-<vm>` (`footprint.UNIT_TEMPLATES`).
  - The adapter is a module of its own, for example `agentbox/host_firewall.py`.
- **The rules**, in one nft transaction (`table`, `delete table`, then the table), as `nft_rules` writes the VM networks'. A reload therefore has no gap.
  - The input chain hooks in before firewalld's and ufw's chains, at priority -5 as `agentbox_vm` does. It sends the Control Room's port, 6768-7054, 16768 and 2201-2454 to a chain that does this, in order:
    1. `iifname "lo" accept`;
    2. accepts the home network over IPv4 on the Control Room's port, 6801-7054 and 2201-2454;
    3. `meta nfproto ipv6 reject`;
    4. rejects the rest.
  - So the home network still cannot reach 6768-6800 and 16768, as today.
  - In Local-only the table is empty. Nothing listens beyond loopback, and Local-only keeps "no firewall rules for any other network".
- **The unit.**
  - `Type=oneshot`, `RemainAfterExit=yes`, and `ExecStart=` and `ExecReload=` both run `nft -f` on the file.
  - **No `ExecStop`.** A stop, an update or the package's removal leaves the table in the kernel. Changes go through `reload`, never `restart`. `agentbox-vmnet.service` deletes its table on stop, which here would open the ports, and the package relies on that unit never being stopped (`rpm/agentbox.spec`, `%preun`; [docs/releasing.md](../releasing.md), "What stays").
  - `DefaultDependencies=no` and `After=local-fs.target`. With the default dependencies, `Before=sockets.target` would be an ordering cycle through `basic.target`. For the same reason it is not `After=firewalld.service`, since firewalld starts after `basic.target`.
  - It is in neither the stop list nor the restart list of the spec.
  - The socket units of the Orca and SSH ports and `agentbox-web.service` have `Requires=` and `After=` on it in both modes. A failed load fails their start. Stopping the unit stops them first.
  - Whether firewalld's start or reload leaves the table is checked on Fedora as part of #309. It leaves `agentbox_vm` today.
- **The home networks in the table** are those of the recorded Host setup plus those setup has noted and not yet taken back. So `regenerate`, a reload and a reboot never drop a rule that setup still holds.
- **The order of setup's steps** keeps the three promises of [Host access](../../ARCHITECTURE.md#host-access) for both layers. Those promises are: the rules come before any port listens on every address; a run that stops keeps them; they are taken back only once no port listens on every address.
  1. The step "Firewall for the home network" first notes what it will add and what the replaced Host setup had that the new one has not, as today.
  2. It then writes and loads the own table for the new Host setup plus everything noted, then lets the adapter add its openings. All of this happens before `regenerate`.
  3. `regenerate` writes the table from the recorded Host setup plus the noted networks, before any unit.
  4. The last step, under today's guard for a VM being deleted, has the adapter remove what is no longer needed and writes the table for the recorded Host setup alone.

  `set-ssh` loads the table and the adapter's SSH openings before it enables an SSH socket, as it adds the rich rules today.
- **The adapter.**
  - It detects one of four states: `firewalld` (running), `ufw` (active), `none`, or `unknown`. `unknown` is a firewall it cannot read, or an input base chain with a drop policy in a table that belongs to neither Agent Box, firewalld nor ufw.
  - It tells each active firewall it knows. It changes nothing for `unknown` and calls nothing for `none`. The setup step that opens the zone `libvirt` today becomes "Host firewall" and says what it found.
  - That step and `regenerate` **no longer need firewalld running**. A firewalld that is installed but stopped is `none`. If it starts later, the warning below names it until `regenerate` tells it.
- **firewalld** keeps today's rich-rule strings, unchanged, rejects included. An updated Fedora Host keeps the rules it has, and nothing an earlier Release added is left behind for `_take_back` to miss. The rejects also cover a default zone whose target accepts.
- **ufw:**
  - `ufw allow from <home network> to any port <p> proto tcp`, with ranges written `6801:7054`.
  - For the VMs, `ufw allow in on abox-+ to any port <p> proto <tcp|udp>` for 67/udp, 53/udp, 53/tcp, and 443, 9100 and 9101 over TCP.
  - Each rule carries a comment naming Agent Box, and is noted and taken back as the rich rules are.
  - In #309 the ufw side is complete in code and tested with a fake `ufw`. No Host runs it until the Ubuntu tickets.
  - The build VMs' NAT network meets ufw's forward policy, which drops by default. That is for the Ubuntu tickets.
- **Warning codes** in `host_warnings` and the `services` event, for example:
  - `port_rules_not_loaded`: in Network mode, the table in the kernel (`nft list table`) is not what the file says;
  - `host_firewall_not_told`: an active firewall lacks an opening, read from its running state;
  - `host_firewall_unknown`.

  Each goes into the API docs and both UI locales ([ADR 0012](0012-the-server-speaks-english-with-stable-codes.md)). Host warnings pass through the backend as they are and are not in its error table. `agentbox watch` asks for warnings on every poll, so the firewall part may be cached for about a minute.
- **The update to this Release.**
  - `agentbox-web.service` then requires a unit whose file only `setup` or `regenerate` writes, since the package's scriptlets never run agentbox. So the Control Room stays stopped until `sudo agentbox setup` runs. The earlier Release's firewalld rules hold meanwhile.
  - There is no compatibility shim: this is alpha, and breaking it is accepted. [docs/releasing.md](../releasing.md) says so.
- **Tests**:
  - The rules are loaded into a real nft in an unprivileged namespace and listed back, as `tests/test_build_vm_run.py` does for the build network, and checked by the same code as the warning.
  - Each rewritten claim's test checks both layers.
  - `Requires: firewalld` stays in the spec until the Ubuntu packaging.

## Trade-offs

These were put to the owner, or raised in review. They are considered here, not given as the owner's reasons.

- **Two layers where a firewall is active.** On Fedora, Network mode's ports are kept twice: by the own table and by firewalld's rich rules. Either one missing still keeps the ports to the home network. Setup, `regenerate` and the take-back keep both in step.
- **One layer where none is active.** Then the own table is all there is. Its ordering before the sockets, the `Requires=` and the missing `ExecStop` are what keep a port from listening on every address with no rule in front of it. The kernel check makes a table that is gone visible.
- **The own table as a single point**, as the first plan had it, with the adapter opening the ports for everyone. The reviews showed that every stop, failed start, update or boot window of that unit would then leave the Control Room, every Orca port and every SSH port open to every network. Today the same event drops only the VM networks' rules. Defence in depth answers that.
- **An update needs `setup`** before the Control Room starts again. The alternative, a unit that starts the Control Room without the rules when their file is missing, fails open.
- **More firewalls than the adapter knows.** A Host whose firewall is neither firewalld nor ufw, or a ruleset that `iptables` or `nftables.service` loads, gets a warning, not an opening.

## Considered Options

- **firewalld alone, as today, and ufw rules for Ubuntu:** not taken. Each firewall would carry its own copy of every rule, and a Host with no firewall would have none.
- **Own rules only, with the active firewall left out:** not possible. A drop in its base chain wins over an accept in Agent Box's table, so the VMs would lose their way out and the Control Room would be unreachable.
- **Turning the host firewall off, or replacing it:** not taken. It changes the Host's protection for everything else on it, which is the owner's choice and not this project's.
- **Own rules with an adapter that opens the ports for everyone:** the first plan. It was rejected after the reviews, as above.
- **Keeping the rules in `agentbox_vm`:** not taken. That table is deleted whenever `agentbox-vmnet.service` stops or restarts, and that unit is ordered after firewalld, after sockets listen.

## Known limits

- **firewalld's rich rules go into the default zone**, as today. On a LAN interface in another zone they open nothing, and the Control Room and the Orca and SSH ports are unreachable from the home network, which fails closed. `host_firewall_not_told` cannot see this, since the rules are present.
- **The home network is IPv4**, as the Host setup has always required (`hostsetup.parse`). Over IPv6 these ports are reachable only on loopback.

## Consequences

- Network mode keeps its ports to the home network on any Linux Host, with or without a host firewall.
- The adapter becomes the firewall seam that [ADR 0028](0028-a-mac-becomes-a-host-natively.md) names for a Mac Host. pf on a Mac is not part of it.
- These keep describing firewalld's rich rules until #309 replaces them, and that PR rewrites them:
  - ARCHITECTURE.md (Host access, VMs, Setting a Host up, The Host, What no test covers);
  - README.md;
  - [docs/releasing.md](../releasing.md);
  - the rows of [docs/claims.md](../claims.md) that quote the rich rules and setup's handling of them.
- [ADR 0014](0014-the-proxy-is-transparent.md) and [ADR 0020](0020-ssh-into-a-vm-through-its-own-host-port.md) carry an amendment.
