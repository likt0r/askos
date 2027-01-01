# VM variables are checked on the Host with the safeguard check's own patterns and reach the VM as an fw_cfg file

A project often needs environment variables in its VM that are not secret: a `DATABASE_URL` for a dev server, a tool's mode, a test flag. The owner decided (#29) that each VM gets **VM variables**: `"env"` in its registry record, set with `agentbox set-env` / `unset-env` or a table in the Control Room, for `orca serve`, the agents and terminals it starts, and login shells.

The core of it is that a VM variable must never switch a Safeguard off. The safeguard check ([ADR 0008](0008-safeguards-checked-from-the-host-after-every-build.md)) reads every Build, but a variable set at runtime never passes through it, and `/run/agentbox/env` (the `EnvironmentFile` of `orca serve`) overrides both systemd's `DefaultEnvironment` and the unit's `Environment=`. So the Host checks every name when it is set, and refuses:

- the names the safeguard check refuses or flags itself (`safeguards.OVERRIDES`, `safeguards.MENTIONS`), apart from its proxy names: the patterns have one source, so a variable that check learns to look for is refused here too;
- what those patterns miss, in either case as npm reads its variables: `npm_config_before` (npm around the minimum release age);
- what bash sets itself: its readonly variables (`SHELLOPTS`, `BASHOPTS`, `UID`, `EUID`, `PPID`, `BASH_VERSINFO`), on which `export` in `agent-env` fails in every login shell, `GROUPS`, which ignores assignments, and `IFS`, which would change the word splitting of every login-shell script after `agent-env`. A test holds the list to what a bare bash declares readonly;
- what Agent Box sets for the VM or what every process or shell reads first (`PATH`, `HOME`, `XDG_RUNTIME_DIR`, `LD_*`, `NODE_OPTIONS`, `BASH_ENV`, `ENV`, `CLAUDE_CODE_OAUTH_TOKEN`, `AGENTBOX_*`, `ORCA_PORT`, `PAIRING_ADDRESS`);
- every variable of the Image's `DefaultEnvironment` (`agentbox.conf` and the `agentbox-packages.conf` that `package-safeguards` writes). A test parses both and fails when one of their variables is not reserved, so a new one cannot be forgotten.

Only what a Safeguard or Agent Box itself reads is blocked, no broad prefixes such as `npm_config_*` or `UV_*`: the owner sets these variables to configure exactly such tools. Proxy variables (`HTTPS_PROXY`, `NO_PROXY`, `npm_config_proxy`, Java's proxy options in `JAVA_TOOL_OPTIONS`, ...) are allowed too (owner decision): the VM carries none, its proxy is transparent ([ADR 0014](0014-the-proxy-is-transparent.md)) and the VM reaches nothing but the Host's resolver, proxy and token service, so a proxy variable can at most send a tool somewhere it gets no answer, and switches no Safeguard off. The Build check still refuses them in an Image's `DefaultEnvironment`, which `MENTIONS` catches with `_proxy`; the name check leaves exactly those proxy alternatives of the pattern out.

The values reach the VM like its Claude token: as a file QEMU passes in as the fw_cfg entry `opt/agentbox/env` (`/var/lib/agentbox/vm-env/<vm>.env`, `root:qemu`, mode 0640), one line `NAME=<base64 of the value>` per variable, or `none` without any. `regenerate` and `set-env` write it when it changed; the domain names the file once and is not defined again for a change of the variables. `set-env` and `unset-env` still define the VM again when its definition differs from the saved one, as `set-memory` does, so a domain from before this decision gets the entry without a `regenerate`. In the VM, `guest-setup` hands the entry to `/usr/lib/agentbox/fwcfg-env`, which checks only the form of each name again (refused names never reach the file: the Host leaves them out when it writes it), decodes with `base64 -d`, evaluates nothing, and writes the variables quoted into `/run/agentbox/env` and `/run/agentbox/agent-env`, before the fixed values of Agent Box, so those win.

_Amended by [ADR 0032](0032-one-shared-service-holds-the-model-keys-of-all-harnesses.md) (accepted 2026-12-31, #342, not implemented yet):_ the files of a VM's variables and secrets are also written before every start, whether or not a change is pending, in a step of their own, so a name a later Release reserves, such as `OPENCODE_API_KEY`, never reaches a VM that starts after an update.

## Consequences

- A change applies at the VM's next start (Restart or Reset), as the memory limit does; a paused VM is not refused, since a change of the variables leaves its definition as it is. Only a domain that still lacks the entry waits for the VM to have no Pause, then for `regenerate`.
- The first `regenerate` after the update defines every VM again, once, for the new entry (a paused one when it runs again); so does the first `set-env` or `unset-env` of a VM. A domain that lacks the entry gives the VM no variables, not an error.
- A name refused by a later release (the safeguard check learns a pattern, Agent Box sets a new variable) does not break a record that has it: a broken record would stop `regenerate` and `create` for every VM. The record keeps the variable, the file never carries it, `agentbox env` and `describe` mark it as not passed on, and `unset-env` removes it.
- The name check, the limits and the file format work on any list of names and values, and `fwcfg-env` on any entry: secrets per VM (#30) can come as a second entry without changing them.
- The patterns know the Safeguards they were written for. A variable can still point a tool at another configuration file (`npm_config_userconfig`, `XDG_CONFIG_HOME` for Git and uv), as a repository's own `.npmrc` can.
- `fwcfg-env` is a Safeguard file: a derived Image must keep it as the Base image has it, like `guest-setup`.

## Considered Options

- Values inline in virt-install's `--sysinfo`: rejected, virt-install splits that string at commas, and a value may hold any character.
- A list of reserved names of its own, apart from `safeguards.py`: rejected, the two would drift; the safeguard check's patterns are the definition of what weakens a Safeguard.
- Blocking whole prefixes (`npm_config_*`, `UV_*`, `GIT_*`): rejected, it would forbid the variables owners need most.
- `systemctl set-environment` in `guest-setup`, so services started apart from `orca serve` (the user manager, rootless Podman) see the variables too: not done. `orca serve` and everything it starts inherit them from its `EnvironmentFile`, shells from the profile; containers never inherit the host's environment, and changing the manager's environment would reach every later service of the VM, which nothing needs.
