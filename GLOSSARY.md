# Agent Box

A machine (the Host) that runs coding agents inside isolated VMs, with outbound traffic limited to an allowlist and short-lived credentials. The user operates it through Orca and the Control Room, from other laptops or on the Host itself.

**Control Room**:
The web interface on the Host for operating VMs, the allowlist, alerts and credentials (German UI: Leitstand).
_Avoid_: dashboard, admin panel, web UI

**Command helper**:
The root service through which the Control Room runs `agentbox` ([ADR 0029](docs/adr/0029-the-control-room-runs-agentbox-through-a-command-helper.md)). It takes one request per connection on a Unix socket that only `agentbox-web` may use, checks the command against its own list of the Control Room's commands, and refuses `--force`.
_Avoid_: root helper (that is `agentbox watch`), sudo helper, daemon

**Root helper**:
`agentbox watch`, the one root process that the Control Room's backend starts for all its clients, and whose events about the VMs and the Host it hands on (ARCHITECTURE.md, Control Room). Not the command helper.
_Avoid_: watcher, event daemon

**Settings**:
The one root-owned record (`/etc/agentbox/settings.json`) of what the owner can tune: Reset age, the time of the Maintenance window, rebuild day, Builds kept, defaults for new VMs, the System disk size (`system_disk_gib`), longest Open web, what an Alert with a strong Signal does (`alert_action`), default temporary-entry duration, young-domain threshold, feed interval, package minimum age, Orca version, automatic updates, Activity retention, session length and language (German UI: Einstellungen). Every value has a built-in default. The Control Room password and everything in the Host setup are not Settings; they change only on the Host.
_Avoid_: config, preferences, options

**Sign-in link**:
A link from `agentbox sign-in-link` on the Host that signs a browser in to the Control Room once, within two minutes, without the password; only root and the members of `libvirt` can make one (German UI: Anmeldelink).
_Avoid_: magic link, login token, one-time password

**Activity**:
The timeline of what happened on the Host and who caused it: sign-ins, actions, Allowlist changes, Alerts, GitHub tokens, credential changes, pairings, Builds and automatic Resets, kept for a configurable number of days (German UI: Aktivität).
_Avoid_: audit log, history, event log

**Actor**:
Who caused an Activity entry: a device and address in the Control Room, a timer, a connection to a VM's Orca port, `watch` for a VM it found Not responding and for a device that paired with a VM's Orca or is gone, `alert-watch` for a VM an Alert paused, or the user at the terminal.
_Avoid_: user, initiator, source

## Machines

**Host**:
The machine that runs the VMs, the proxy and the credential services: a home server or the user's own laptop.
_Avoid_: server, box, hypervisor

**VM**:
An isolated virtual machine in which agents work; the unit of separation, with its own network, credentials, GitHub owners and allowlist entries.
_Avoid_: context, environment, sandbox, container

**VM registry**:
The root-owned records on the Host that define which VMs exist, one per VM: name, network number, Orca port, Image, optional Build pin, memory limit, Data disk size, Container image cleanup, GitHub owners, VM variables, the names of its VM secrets, SSH access and creation date. Everything else about a VM is generated from its record.
_Avoid_: inventory, VM config

**VM variables**:
Environment variables of one VM, kept in its record and passed in at its next start, for `orca serve`, the agents and terminals it starts, and login shells (German UI: VM-Variablen). They are not secret; the Host refuses every name a Safeguard or Agent Box itself reads, so none switches a Safeguard off.
_Avoid_: env vars, environment, env

**VM secrets**:
Values of one VM that it gets like VM variables, for credentials a project needs there (an API key, a registry token), which the Host never shows or logs: the record holds only their names, the values live only in a file under `/var/lib/agentbox` that QEMU passes into the VM, and the Control Room can set, replace or remove one but never read it (German UI: Geheimnisse). They keep the value from the Host's outputs and logs, not from the agent in the VM.
_Avoid_: secret env vars, credentials (for these)

**SSH access**:
Whether a VM can be reached over SSH through its own SSH port on the Host, and with which SSH keys; off for a new VM. Only the user `agent` logs in, only with an SSH key, never with a password (German UI: SSH-Zugang).
_Avoid_: SSH login, remote shell, SSH server

**SSH key**:
A public key entered for one VM that may log in to it over SSH; each VM has its own, and removing one ends every open SSH session of the VM (German UI: SSH-Schlüssel).
_Avoid_: authorized key, public key (on its own)

**Image**:
A clean operating-system template, defined by a Containerfile shipped in the installed Release or by a Recipe, and built on the Host, from which a VM's System disk is created; each VM uses exactly one Image. Not a Container image.
_Avoid_: base disk, snapshot, template

**Recipe**:
An Image the owner defines on the Host instead of the Release: one tar file whose top-level `Containerfile` starts `FROM ${BASE}` and whose other files (scripts, units, binaries) are its build context. The owner writes it as a directory and packs it with `agentbox recipe-pack`; its Builds pass the same Safeguard check as every other derived Image; earlier versions are kept (German UI: Rezept).
_Avoid_: custom image, template, image definition

**Base image**:
The Image every other Image builds on; it carries the agents and all Safeguards, which the check of every Build holds derived Images to.
_Avoid_: root image, parent

**Safeguard**:
A protection the Base image sets up inside every VM: package minimum age and no install scripts, Git hooks only from the Image, the Host as the only resolver and no proxy variables, the guest-agent wrappers, Claude Code without the owner's claude.ai connectors, SSH only by key and only as `agent`. Every Build is checked for all of them and discarded if one is missing or weakened in a way the check knows; it catches mistakes, not an Image made to get past it.
_Avoid_: protection, hardening, policy

**Build**:
One built and checked version of an Image, named by the time it was made; the newest one is the Image's current Build, recent Builds are kept, and a VM can be pinned to an earlier one.
_Avoid_: image version, tag

**Build VM**:
A throwaway VM a Build runs in instead of the Host: started from the signed Fedora Cloud image with new, empty disks, with open egress but nothing of the Host, the home network or other VMs, nobody logging in, and gone when it ends. Not a VM of the registry: it has no Allowlist, no Data disk and no name of the owner's. Builds and the version check's package count run in build VMs while the Setting `build_vm` is on, its default; off, they run as root on the Host, except on Ubuntu, where they run only in build VMs ([ADR 0031](docs/adr/0031-ubuntu-26-04-becomes-a-host-before-the-mac.md)).
_Avoid_: builder, build container

**System disk**:
A VM's disposable disk, recreated on every Reset from its Image's current Build or the Build it is pinned to; its size is the Setting `system_disk_gib` the Build was made with (German UI: Systemplatte).
_Avoid_: root disk, OS disk

**Data disk**:
A VM's persistent disk holding repositories, Orca data, agent transcripts and the VM's containers with their Container images and volumes; survives every Reset and is archived when its VM is deleted, unless deleting it is asked for.
_Avoid_: home disk, volume

**Container image**:
An image a VM pulls or builds with Podman (`docker` in the VM) to run containers from, kept on its Data disk. Not an Image, which a VM's System disk is made from (German UI: Container-Image).
_Avoid_: docker image, podman image, image (on its own)

**Container image cleanup**:
The removal of a VM's Container images that no container uses and that were not used for a number of days set per VM; a Container image counts as used when it is pulled or built, when a container is created or started from it, and at every cleanup run that finds a container (running or stopped) using it. It can be turned off per VM and never removes containers or volumes (German UI: Container-Images aufräumen).
_Avoid_: prune, garbage collection, image cache

## Delivery

**Release**:
A numbered version of Agent Box itself, named by semantic versioning (`vMAJOR.MINOR.PATCH`), delivered as a package (an RPM on Fedora, a `.deb` on Ubuntu 26.04 LTS) that contains the CLI, the Control Room and the Image definitions. Not a Build, which is a version of an Image.
_Avoid_: version, package, build

**Host setup**:
The root-owned record of how a Host is installed and exposed: its mode, bind address, ports, home network and certificate name. Changed only on the Host, never in the Control Room, and distinct from Settings.
_Avoid_: config, installation settings

**Local-only**:
The mode in which the Control Room and the Orca ports are reachable only from the Host itself, with no firewall rules for any other network.
_Avoid_: offline, standalone

**Network mode**:
The mode in which the Control Room and the Orca ports are also reachable from a named home network.
_Avoid_: LAN mode, remote mode, server mode

**Host firewall**:
The firewall the Host's owner runs on the Host: firewalld, ufw or none. It is the owner's choice, not part of Agent Box, and it can only add drops to what Agent Box's own nft rules accept ([ADR 0030](docs/adr/0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md)).
_Avoid_: system firewall, OS firewall

**Adapter** (of the Host firewall):
The part of Agent Box that tells the active Host firewall to let the ports through that Agent Box's own rules accept: the VMs' ports on the VM bridges, the build network's DHCP, DNS and forwarding on its bridge, and in Network mode the Control Room's, Orca and SSH ports from the home network only. It never carries a security rule of its own ([ADR 0030](docs/adr/0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md)).
_Avoid_: firewall backend, firewall driver

**Own table**:
Agent Box's nft table of the Control Room's, Orca and SSH ports, `inet agentbox_ports`, loaded by `agentbox-ports.service` from `/etc/agentbox/ports.nft`: the VM networks' traffic left to `agentbox_vm`, loopback and each Network-mode Host setup's home network accepted, everything else rejected, IPv6 included; empty while the Host setup is Local-only and setup holds no Network-mode one to take back ([ADR 0030](docs/adr/0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md)). Not the VM networks' table (`inet agentbox_vm`).
_Avoid_: port firewall, Network-mode rules

## VM lifecycle

**Pause**:
Saving a VM's memory to disk so it resumes exactly where it stopped.
_Avoid_: freeze, suspend, managedsave

**Restart**:
Rebooting a VM while keeping its System disk.
_Avoid_: reboot

**Reset**:
Replacing a VM's System disk with a fresh copy of its Image's Build; the Data disk is kept. A changed Image or Build pin takes effect here.
_Avoid_: wipe, rebuild, reprovision

**Update** (of an Image):
A new Build of an Image followed, once it succeeded, by a Reset of the VMs the owner picked onto it; a failed Build resets nothing. The way new versions of the agents, Orca and the packages reach VMs, never an update inside a running VM (German UI: Aktualisieren). Not installing a new Release, which is updating Agent Box itself. With automatic updates (a Setting, on by default) the version check of the Maintenance window builds every Image with an update at once and, once those Builds are done, its Reset check moves idle VMs onto them; **Update now** runs the check, those Builds and the Resets of the VMs picked at once (German UI: Jetzt aktualisieren).
_Avoid_: upgrade, refresh

**Maintenance window**:
The Host's daily maintenance at one time of day (a Setting), one step after another, each once the one before it has finished: fetching the Feeds, the version check with the Builds of an automatic Update, the weekly Build of every Image on the rebuild day (or, when that day's window did not start it, in the next window, once), and the Reset check, which resets idle VMs that are due. A step that fails is in Activity and the next one still runs; a window missed while the Host was off runs once after it starts, and its timer runs one window per turn of its time of day (a catch-up hours late counts for the turn it catches up, a window by hand never counts). Agent Box never wakes a sleeping Host for it (German UI: Wartungsfenster).
_Avoid_: maintenance timer, nightly job, cron

**Focus**:
Pausing all other VMs so one VM gets the Host's resources.
_Avoid_: exclusive mode

**Not responding**:
The state of a VM that libvirt reports as running but whose Orca has not answered for longer than the wake time limit (120 s): its system did not boot (the guest agent does not answer either), or it runs without Orca. Until that limit has passed after its start, such a VM is **Starting** (German UI: Antwortet nicht, Startet).
_Avoid_: hung, dead, unhealthy, booting

## Network

**Allowlist**:
The set of domains VMs may reach through the proxy.
_Avoid_: whitelist, base list

**Allowlist entry**:
One domain or pattern on the Allowlist (a domain including its subdomains), valid either for all VMs or for one VM (its scope), with a note and who added it when (German UI: Freigabe). It never lets a destination with strong Signals through, and nothing while the Watchlist cannot be read.
_Avoid_: exception, rule, base list entry

**Regex entry**:
An entry of the Allowlist, the Watchlist, the Legitimate domains or the Harmless marks whose value is a regular expression instead of a domain, matched against the whole host name (no subdomains of its own accord). On the Allowlist adding it shows what it would allow and needs a confirmation; as a Legitimate domain it lifts only weak Signals (German UI: Regex-Eintrag).
_Avoid_: wildcard, glob, pattern rule

**List record**:
The file on the Host that holds one list, `{"entries": [...]}`: the Allowlist, the Forbids, the Watchlist or the Legitimate domains. A broken or duplicate entry makes the whole record broken, with the same text for agentbox, the proxy and the classifier, which read it with the same code (`agentbox/list_records.py`).
_Avoid_: list file, store, database

**Temporary allowlist entry**:
An Allowlist entry with an expiry time (15 minutes, 1 hour, 8 hours or 7 days, extendable), after which it allows no new connections and disappears on its own; connections already open keep running (German UI: vorübergehende Freigabe).
_Avoid_: snooze, pass, temporary exception

**Open web**:
A time-limited mode in which a VM may reach any public domain except suspicious and forbidden ones.
_Avoid_: unblock, web mode

**Hold**:
The proxy keeping a connection to a destination that is not allowed waiting for up to the VM's hold time, its own (`set-hold-time`) or else the Setting `hold_seconds` (default 30 s), so the owner can allow it while the program waits, from the notification's Allow dialog; never for destinations with strong Signals or on the Watchlist, and not in Open web (German UI: gehalten).
_Avoid_: queue, pending request, park

**Forbid**:
A domain (with its subdomains) that the proxy refuses one VM at once, for one of the durations of a Temporary allowlist entry or permanently: no Hold, no notification, also in Open web. Of a Forbid and an Allowlist entry the more specific one wins: a named domain over a pattern, a longer domain over its parent, at the same domain one VM's over all VMs'. The same domain for the same VM is never both allowed and forbidden: the newer replaces the older (German UI: Verbot).
_Avoid_: block, deny rule, blacklist entry

## Detection

**Alert**:
A single event in which a VM tried to reach a suspicious destination; the owner can mark Alerts as seen so only new ones stand out (German UI: Verdacht). An Alert with a strong Signal also pauses the VM, unless the Setting `alert_action` is `none`.
_Avoid_: finding, incident, IOC

**Signal**:
A reason a destination counts as suspicious, such as exfil, threat, lookalike or young (German UI: Merkmal). Strong Signals always block a destination, whatever would allow it: an Allowlist entry or Open web; only lifting the Signal lets it through. Weak Signals only raise Alerts.
_Avoid_: tag, trait

**Watchlist**:
Known suspicious destinations, maintained by hand on the Host (each entry with a category that becomes its Signal) and from the HaGeZi threat-intelligence feed, each covering its subdomains; they raise Alerts, and those with strong Signals stay blocked. While the part kept by hand cannot be read, nothing passes the proxy (German UI: Verdachtsliste).
_Avoid_: blocklist, denylist

**Feed**:
An external list fetched on the Host, by its own timer and in every Maintenance window, and looked up locally: HaGeZi's threat-intelligence list (part of the Watchlist) and its list of newly registered domains (the young Signal).
_Avoid_: blocklist, IOC source

**Legitimate domain**:
A well-known domain of a registry, vendor or distribution, kept on the Host or built into the classifier; it gets no pattern Signals except the blockchain pattern, and Feed hits for it and its subdomains do not count — except the built-in user-content hosts (`github.io`, `githubusercontent.com`, `claudeusercontent.com`), whose subdomains serve what anyone publishes: Feed hits on those count. It allows nothing by itself.
_Avoid_: trusted domain, safelist, whitelist

**Harmless mark**:
The owner's judgement that a destination is a false positive: it no longer raises Alerts, but stays blocked wherever its Signals say so (German UI: harmlos).
_Avoid_: exception, ignore, whitelist

## Orca

**Pair**:
Connecting a device to a VM's Orca runtime using a Pairing code.
_Avoid_: register, add environment

**Paired device**:
A device (laptop, or the Host itself) that is paired with a VM. Orca cannot remove a single one for Agent Box; all are revoked together (**Revoke pairings**: the VM's Orca gets a new identity and every device must pair again).
_Avoid_: client, environment

**Observer**:
The Host itself as a Paired device, used only to read agent status. Listed among the Paired devices but never removable; re-paired automatically after Revoke pairings.
_Avoid_: monitor, watcher

## GitHub

**GitHub owner**:
A GitHub account or organisation for whose repositories a VM may obtain tokens.
_Avoid_: org, allowed accounts

**GitHub App**:
An App the Host's token service signs in as to issue GitHub tokens; a Host keeps any number of them, one per trust boundary (an organisation's, a personal one). Each App's ID and private key exist only on the Host and are stored only after GitHub accepted them. For a repository, the first App (in ascending App ID) installed on it issues the token.
_Avoid_: bot, OAuth app, integration

**Workflow grant**:
For a few minutes (5 by default, at most 60), the GitHub tokens one VM gets for one repository may also change that repository's GitHub Actions workflows; only the owner sets it, on the Host or in the Control Room, never the VM. Outside a grant no token has that right (German UI: Workflow-Freigabe).
_Avoid_: workflow token, second token, workflow mode

**Installation**:
A GitHub App installed on one account or organisation; a VM gets tokens only for GitHub owners with an Installation of one of the Apps. A GitHub owner of a VM that no App is installed on is a missing Installation (German UI: fehlende Installation).
_Avoid_: grant, org access

## Claude

**Claude token**:
A VM's long-lived token from `claude setup-token`, stored on the Host and replaced only by one Anthropic accepts. It never enters the VM: the VM's Anthropic route adds it to the VM's requests on the Host, from the next request after it was set or removed.
_Avoid_: API key, login, subscription

**Anthropic route**:
The part of a VM's token service on port 9101 of the Host's address on the VM's network that Claude Code in the VM sends its requests to. It accepts only the VM's Claude placeholder, forwards the Messages API to `api.anthropic.com` with the real Claude token on its own verified TLS connection, and logs one line per request in Activity (kind `claude`).
_Avoid_: proxy, gateway, broker

**Claude placeholder**:
What a VM has in place of its Claude token, as `CLAUDE_CODE_OAUTH_TOKEN`: `agentbox-claude-` and random characters, made once per VM and kept until it is deleted. Only that VM's Anthropic route accepts it; anywhere else it is worth nothing.
_Avoid_: fake token, session token
