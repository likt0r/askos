# One service on the Host holds every harness's model key, the OpenCode key beside the Claude token

Status: Proposed. The owner decided its shape and the first open questions on 2026-12-30 ("Decided by the owner"). The proposals ("Follows from it, or proposed") are open to refinement on #342, and the open question at the end waits for the owner. Nothing is implemented. Once accepted, this changes [ADR 0023](0023-the-claude-token-stays-on-the-host.md): its listener on `:9101` serves every route, not only the Anthropic route; its decision 1, the route's own user `agentbox-claude`, gives way to `agentbox-models`; its Activity identifier `agentbox-claude-<vm>` becomes `agentbox-models-<vm>`, and its refusal and error lines gain `route=`; and the 64 connections of its decision 9 are shared by every route. It also changes [ADR 0016](0016-vm-variables-are-checked-on-the-host-and-passed-as-an-fw-cfg-file.md)'s statement that `regenerate` and `set-env` write the variables file: it is also written before every start. The rest of both stays. ARCHITECTURE.md, GLOSSARY.md and docs/claims.md change with the code.

## Context

opencode in a VM needs an API key from opencode.ai (OpenCode Go, the subscription, or Zen, paid from a balance). On `main` the owner can only bring it in as a VM secret named `OPENCODE_API_KEY` (draft PR #83, which passed a checked key in through fw_cfg, was never merged). That puts the real key in the VM's environment, where every process can read it and send it out through any allowed service, and it works from anywhere until it is deleted in the opencode.ai console. [ADR 0023](0023-the-claude-token-stays-on-the-host.md) took the Claude token out of the VM for that reason: the VM gets a placeholder, and the Anthropic route on the Host swaps it for the real token.

The first version of this ADR proposed a second route of the same kind beside the Anthropic route, with a port (9102), a user and a program of its own. The owner chose one service instead: every harness (Claude Code, opencode, and those added later) reaches its model provider through one service, run as one user, on one port, with one route per provider, on one shared core.

Keeping opencode's sessions across Resets is a separate change (opencode's data and state directories, `~/.local/share/opencode` and `~/.local/state/opencode`, on the Data disk, logins removed at every start; #344). It does not depend on this ADR.

## What opencode does with a base URL and a placeholder

Tested on 2026-12-21 with opencode 1.19.6. Each run had a fresh `HOME` and the model catalogue copied into its cache. `OPENCODE_API_KEY` held a placeholder, and `OPENCODE_CONFIG_CONTENT` set `provider.opencode-go.options.baseURL` and `provider.opencode.options.baseURL` to a local Python server that logged every request and answered `401`. A refusing CONNECT proxy in `HTTPS_PROXY` logged every connection that bypassed the base URL.

**One base URL serves every model of a provider.** opencode uses the provider's `baseURL` option before the URL each model has in the catalogue (`options.baseURL || model.api.url`, read in the binary). opencode.ai serves its models through three APIs under different prefixes, so the request path alone shows which API a request belongs to:

| OpenCode Go models (examples) | SDK | Request to the base URL | Credential header | opencode.ai's prefix |
| :- | :- | :- | :- | :- |
| kimi-k3, deepseek-v4.1-flash | `@ai-sdk/openai-compatible` | `POST /chat/completions` | `Authorization: Bearer` | `/inference/go/openai/v1` |
| gpt-6-luna, grok-4.7 | `@ai-sdk/openai` | `POST /responses` | `Authorization: Bearer` | `/inference/go/openai/v1` |
| minimax-m3, qwen3.8-max | `@ai-sdk/anthropic` | `POST /messages` (`anthropic-version: 2023-06-01`) | `x-api-key` | `/inference/go/anthropic/v1` |
| gemini-4-argon | `@ai-sdk/google` | `POST /models/<model>:streamGenerateContent?alt=sse` | `x-goog-api-key` | `/inference/go/google/v1beta` |

Zen (provider `opencode`) has the same three APIs under `/inference/openai/v1`, `/inference/anthropic/v1` and `/inference/google/v1beta`; its one Mistral model also posts to `/chat/completions`. Which API a model uses is the catalogue's choice per provider and model (minimax-m3, say, uses `/messages` under Go but `/chat/completions` under Zen); the route needs no list of models, since the path alone names the API. Every request carried the placeholder, and none went anywhere else: the title of a session, made with a small Zen model, also went to the base URL. For the Google family the model is in the path; the body names none.

**opencode's own headers.** Every request carries `x-opencode-client`, `x-opencode-project`, `x-opencode-request`, `x-opencode-session` and `x-opencode-session-id`, and none of Claude Code's `x-stainless-*`. OpenCode Go needs `x-opencode-session`: without it, opencode.ai answers each of the four paths with `400 MissingSessionID` before it looks at the key (checked with a fake key). Zen does not need it.

**What bypasses the base URL**, through the Allowlist proxy as today: `models.opencode.ai` (the model catalogue, fetched without a key as far as the binary shows) and `registry.npmjs.org` (opencode's update and plugin checks). Neither carries the key.

**Where the base URL can come from.** opencode reads a managed configuration from `/etc/opencode` on Linux and merges it last, above `OPENCODE_CONFIG_CONTENT`, the user's and the project's own: its `baseURL` for `opencode-go` won over both in every trial. The Image can ship `/etc/opencode/opencode.json` with the two base URLs. Code in the VM can still define a provider of its own, or run opencode with `OPENCODE_TEST_MANAGED_CONFIG_DIR` pointing elsewhere, but the placeholder works nowhere else, as with Claude Code.

**A key from a login in the VM** (`opencode auth login`, `auth.json`) replaces the environment variable for that provider. It then reaches the route, which refuses it, because it is not the placeholder.

## Decided by the owner (2026-12-30)

1. **One service for every harness.** The requests of Claude Code, of opencode and of harnesses added later to their model providers go to one service of a VM's token service, run as one service user. It replaces the Anthropic route's program and user of its own.
2. **One port, one route per provider.** The service tells its routes apart by the request's path.
3. **One shared core.** The HTTP parsing, the forwarding and the removal of the real key are written once; a route adds only what belongs to its provider.
4. **The OpenCode route serves OpenCode Go and Zen.** The same key works for both, and opencode also uses Zen models on its own for titles.
5. **The managed config `/etc/opencode/opencode.json` is a plain default of the Image**, not a Safeguard, as [ADR 0023](0023-the-claude-token-stays-on-the-host.md) decided for `ANTHROPIC_BASE_URL`: an Image or a VM that sends opencode elsewhere leaks nothing, the placeholder only stops working there.
6. **`set-opencode-key` checks only that opencode.ai accepts the key**, with a model list, which uses no quota. It cannot tell whether the account has a Go subscription; a one-token request to a Go model, which would, is not sent.
7. **One Activity kind per route:** `claude` as today, and `opencode`. A refusal the service cannot place counts as the Anthropic route's (Port and routes, below). Activity and its filter stay as they are for Claude Code, and each harness is one filter.

## Follows from it, or proposed

### Names

- The service is a VM's **model routes**: one program, `/usr/libexec/agentbox-models`, and per VM a socket `agentbox-models-<vm>.socket` and a service `agentbox-models-<vm>@.service`, run as the system user `agentbox-models`, which logs under `agentbox-models-<vm>`. Its routes are the **Anthropic route** (as today) and the **OpenCode route**.
- `agentbox-models` replaces `agentbox-claude` as the one user that reads the Claude tokens, and is the one user that reads the OpenCode keys.

### What stays apart

- The GitHub part of the token service (`:9100`, user `agentbox-gh`) stays a program and a user of its own. Its App keys issue tokens for every repository of an Installation, which is worth more than any one model key, and it speaks a line protocol, not HTTP ([ADR 0023](0023-the-claude-token-stays-on-the-host.md)'s decision 2).

### Port and routes

- The service listens where the Anthropic route listens today: `<Host address on the VM network>:9101`, `Accept=yes`. No port is added: nftables, `host_firewall.VM_PORTS` and the port lists of ARCHITECTURE.md and the ADRs stay as they are.
- **The Anthropic route keeps its paths at the root** (`POST /v1/messages`, `POST /v1/messages/count_tokens`, `HEAD /api/hello`), and `ANTHROPIC_BASE_URL` stays `http://host.agentbox:9101`, so Claude Code in Images built before keeps working without a Build. The Anthropic route owns every path that no other route's prefix claims, as it did alone before; a path of the root it does not serve gets its `404`.
- **Every other route has a prefix of its own**, its provider's name. The OpenCode route serves `/opencode/go/…` and `/opencode/zen/…`; a later provider gets `/<name>/…`. Many providers serve the same paths (`/chat/completions`, `/responses`, `/messages`), so only the prefix keeps them apart.
- The service chooses the route by the target's first path segment, before any other check of the target and before it looks at any credential. A target whose first segment is `opencode` is the OpenCode route's, also when the core then refuses it as not canonical, and the refusal has the OpenCode route's error shape. Every other target, and a request whose request line cannot be read, is the Anthropic route's, which owns the root. The core's canonical-target check applies to every route before anything is forwarded.

### Placeholders and keys

- **One placeholder per route and VM.** The Claude placeholder stays as it is: `agentbox-claude-…`, fw_cfg `opt/agentbox/claude_placeholder`, `CLAUDE_CODE_OAUTH_TOKEN`. The OpenCode route gets `agentbox-opencode-…` (below). A route accepts only its own placeholder of this VM: the Claude placeholder on an OpenCode path, or the other way round, gets `401` (`wrong-placeholder`). So the Claude placeholder of older Images keeps working, each route's rule stands alone, and a placeholder found anywhere names what it was for. Both placeholders are in the same environment of the VM, so this separates the routes, not the processes.
- **One key file per route and VM**, read at each request and readable only by root and `agentbox-models`: the Claude token stays at `/etc/agentbox/claude/token-<vm>`, and the OpenCode key goes to `/etc/agentbox/opencode/key-<vm>`. Both directories have group `agentbox-models` and mode 0750.

### The shared core and a route's description

- **The core**, written once, does:
  - the HTTP/1.1 parsing, with the limits and timeouts of today's Anthropic route;
  - `400` for `CONNECT`, an `Upgrade` header, `Expect`, a body over the route's limit and an ambiguous request, as the Anthropic route refuses them today;
  - the canonical-target check and the choice of the route;
  - the slots;
  - the verified TLS connection to the route's upstream, with no redirect followed and no proxy taken from the environment;
  - dropping every request header the route does not name, among them hop-by-hop headers, `Proxy-*`, `Forwarded`, `X-Forwarded-*`, `Cookie` and `Accept-Encoding`, so the answer comes back uncompressed;
  - the answer chunk by chunk, each flushed as it arrives;
  - the removal of the exact bytes of the real key from headers and body, also across chunk boundaries;
  - the refusals and the Activity line.
- **A route describes** only what is its own:
  - its paths, and the upstream host and path each maps to;
  - its body limit (32 MB for both routes, Anthropic's limit for the Messages API);
  - which credential headers may carry its placeholder, and how the real key goes in;
  - the request headers it forwards and the answer headers it returns;
  - the shape of its error bodies;
  - its key file, its placeholder file and the forms of both;
  - what it answers itself (the Anthropic route's `HEAD /api/hello`).
- **A new harness** then needs a route description, its `set-…`/`remove-…` commands, a card on the Access tab and an ADR for its provider. It needs no new port, user, socket or firewall rule.
- **Where the code lives:** stdlib only ([ADR 0006](0006-agentbox-is-a-dependency-free-python-package.md)). The core and the route descriptions are modules of the `agentbox` package, root-owned under `/usr/lib/agentbox`, which the program imports under `python3 -I` as `bin/agentbox` does. `set-claude-token`, `set-opencode-key` and `sanitize` take a provider's key and placeholder forms from the same description; today `agentbox-claude-route` keeps a copy of `credentials.py`'s token form.
- **Slots:** at most 64 connections of one VM at once, across all routes, and the socket's `MaxConnections=65`, so that the one over the limit is let in and refused with `503`, which Activity shows, as today. The slot is taken before the request is read, so that refusal names no route and counts as the Anthropic route's (decision 7); its text says the limit holds for the VM's connections to every route. Each connection keeps the unit limits of today's Anthropic route (256 MB of memory, 8 tasks, 50 % of a CPU).

### The OpenCode route

- **The OpenCode key never enters the VM.**
  - `agentbox set-opencode-key <vm>` reads the key on stdin and checks its form against one pattern, the OpenCode route's key form, which `sanitize` redacts too (Redaction, below), so no key is stored that the redaction would miss. The pattern allows no character that could end a header line, at most 500 characters, and no Claude token or key (`sk-ant-`). It needs a shape `sanitize` can find without touching ordinary text: a fixed prefix that counts only at a word boundary, and a minimum length close to the real keys'. The keys the owner used in draft PR #83 started with `sk-`, but opencode.ai does not document the form, so the pattern is pinned with a real key when this is implemented, as narrow as the real keys allow; within it, the check with opencode.ai decides. Should real keys have no fixed prefix, this ADR is reopened, since `sanitize` could not find them.
  - It then asks opencode.ai for a model list with it, which uses no quota: first OpenCode Go's (`GET https://opencode.ai/inference/go/openai/v1/models`), and when that refuses the key, Zen's (`GET https://opencode.ai/inference/openai/v1/models`), so a key of an account without Go but with a Zen balance is taken too. A list accepts the key, `authentication_error` or `permission_error` from both refuses it, and any other answer stores nothing. Without a key both endpoints answer with their list, so the check means something only because the key goes with it. Whether both refuse the same keys is confirmed with real keys when this is implemented.
  - The key reaches curl on stdin, never on a command line. When opencode.ai refuses it or answers unexpectedly, at most 200 characters of the answer are shown, with the exact bytes of the key replaced, as `set-claude-token` does; the key never appears in output, an error message, a log or Activity.
  - The key goes to `/etc/agentbox/opencode/key-<vm>`, owner `agentbox-models` and mode 0400, in one rename. `agentbox remove-opencode-key <vm>` writes `none`.
  - The OpenCode route's files follow the Claude token's: `/etc/agentbox/opencode/placeholder-<vm>` and `key-<vm>` (`none` until a key is stored), both mode 0400 for `agentbox-models` and written when missing, and the placeholder's copy for QEMU at `/var/lib/agentbox/vm-opencode/<vm>.placeholder` (fw_cfg `opt/agentbox/opencode_placeholder`). Deleting a VM removes all three, and creating one counts them among an earlier VM's leftovers (`vms._leftovers`), so a new VM of the same name never takes over an earlier one's key.
  - Both take effect at the VM's next request, without a Restart, once the VM has started with its OpenCode placeholder. They are Activity entries of kind `credentials`, without the key.
  - `set-opencode-key` refuses, with a code of its own, a VM the key could not reach: an Update or a Reset runs no `apply()`.
    - A VM that has not moved yet (it still has `agentbox-claude-<vm>` units): the refusal names `sudo agentbox regenerate`.
    - A VM that has moved but whose domain is not yet defined with the OpenCode placeholder entry: that is a paused VM, whose new definition waits for the Pause to end (`domain-postponed`), and the refusal says to end the Pause first.

    On a VM whose domain has the entry but which runs since before it got it, it stores the key and says it applies once the VM starts anew: after a Restart, or after a Build and a Reset when the VM's Image was built by a Release before this change, whose `guest-setup` writes no `OPENCODE_API_KEY`. The update's notes tell the owner to run `sudo agentbox regenerate` and to Restart the VMs that use opencode.
  - The VM gets a placeholder `agentbox-opencode-<random>` through fw_cfg, made once per VM and kept until the VM is deleted. `generate.domain()` makes it, and its copy for QEMU, when either is missing, as `regenerate` does (`domain()` writes no fw_cfg file today), since `set-memory`, `set-env`, `set-secret` and the SSH commands define a domain without `regenerate`: a Host updated from a Release without it would otherwise name an fw_cfg file that does not exist, and QEMU would not start the VM (draft PR #83 met exactly this). `guest-setup` writes it as `OPENCODE_API_KEY` into `/run/agentbox/env` and `agent-env`. It reads the entry as it reads the Claude placeholder: a domain defined before the entry existed (one an update left without `regenerate`) has none, and the VM then starts without `OPENCODE_API_KEY` instead of failing. `OPENCODE_API_KEY` becomes a reserved name for VM variables and VM secrets.
  - The Image ships `/etc/opencode/opencode.json`, which sets the base URLs `http://host.agentbox:9101/opencode/go` (provider `opencode-go`) and `http://host.agentbox:9101/opencode/zen` (provider `opencode`).
- **What the route accepts.** The OpenCode placeholder of this VM, in exactly one of `Authorization: Bearer`, `x-api-key` or `x-goog-api-key`. A request with none of them, or another value, gets `401` (`wrong-placeholder`), as in the Anthropic route. A request with two of these headers, the same one twice, or the placeholder in one and anything in another, gets `400`: the route never decides between credentials. Then only:
  - `POST /opencode/go/chat/completions`, `/opencode/go/responses`, `/opencode/go/messages`, `/opencode/go/models/<model>:streamGenerateContent` and `/opencode/go/models/<model>:generateContent`, and the same under `/opencode/zen/`;
  - mapped to `https://opencode.ai/inference/go/openai/v1/…`, `…/anthropic/v1/…`, `…/google/v1beta/…` (and without `go/` for Zen).
  - In the Google paths the last segment is `<model>:streamGenerateContent` or `<model>:generateContent`, where `<model>` is 1 to 100 characters of `[A-Za-z0-9._-]` and neither `.` nor `..`. The core has already refused a target that is not canonical (`%` escapes, dot segments, an empty or repeated `/`, `\`). The upstream URL is built from the fixed prefix, the checked parts and the query, never from the raw target. Only the Google paths take a query, and only `alt=sse`, which opencode's Google requests need; the other families sent none in the tests. Any other query gets `400`.
  - Every other path or method under `/opencode/` gets `404`.
- **How a request goes upstream.**
  - The route reads the key file at each request; `none` is a `401` whose message names `agentbox set-opencode-key`.
  - The core opens its own TLS connection to `opencode.ai:443`, verified, and follows no redirect.
  - The credential header the request came with gets the real key; the other two are never sent.
  - Only the headers opencode.ai needs go on: `content-type`, `accept`, `user-agent`, `anthropic-*` (the Anthropic family) and the five headers opencode sends, named one by one: `x-opencode-client`, `x-opencode-project`, `x-opencode-request`, `x-opencode-session` (OpenCode Go routes by it) and `x-opencode-session-id`. So no other header opencode.ai might read for a choice under the owner's key is the VM's to set.
- **How the answer comes back.** The status, `content-type`, `retry-after` and `x-should-retry`, and opencode.ai's id of the request: `x-opencode-log-id`, which its answers carried on every path in a review's check (refusals only, as no real key was at hand), or `request-id` or `x-request-id` should a success answer carry one instead. Which one each family sends on success is recorded with a real key when this is implemented. The Activity line's `request-id=` takes the same value.
- **The route's own refusals** (no key, wrong placeholder, unknown path, …) are written in the error shape of the family the path belongs to, so opencode shows the text instead of raw JSON: `{"error": {"type", "message"}}` for the OpenAI paths, `{"type": "error", "error": {"type", "message"}}` for `/messages`, `{"error": {"code", "status", "message"}}` for the Google paths. A path under `/opencode/` the route does not know gets the OpenAI shape.
- **Redaction:** `sanitize.SECRET` learns the OpenCode placeholder's form (`agentbox-opencode-` and 43 characters of base64url, made like the Claude placeholder, and redacted from 40 characters on as `sanitize` does for that one) and the OpenCode key form, the same pattern `set-opencode-key` accepts. That pattern has a left boundary: `sk-` counts only where no letter, digit, `-`, `_` or `.` comes before it, since `redact()` runs over every Activity field, every live event and Build logs, and a bare `sk-` followed by 16 key characters would hide parts of names such as `task-scheduler-service.example.com` or `flask-sqlalchemy-utilities`. A test keeps such names whole. So neither shows in the journal, Activity or a Build log should something copy one there.
- **Control Room:** `PUT` and `DELETE /api/v1/vms/<vm>/opencode-key`, a card on the Access tab, and `opencode_key_since` in `describe`, as for the Claude token.

### Activity

- The service writes one line per request under `agentbox-models-<vm>`, never a key, a placeholder, a header value or a body. The route's name leads the line, which otherwise keeps the form of the Anthropic route's:
  - `[<vm>] claude POST /v1/messages 200 model=<model> <seconds>s <bytes>B request-id=<id>[ interrupted]`;
  - `[<vm>] opencode POST /opencode/go/chat/completions 200 model=<model> <seconds>s <bytes>B request-id=<id>[ interrupted]`, the model taken from the body, or from the path for the Google family;
  - `[<vm>] refused: <reason> route=<route>[ <name>=<value>...]: <text>`, with the reasons of the Anthropic route;
  - `[<vm>] error: route=<route> <type>`, a failure of the service's own, with the route of the request it served; one before any route is chosen counts as the Anthropic route's.
- A successful `HEAD /api/hello`, which the Anthropic route answers itself, stays unlogged, as [ADR 0023](0023-the-claude-token-stays-on-the-host.md) has it; its refusals and errors are logged.
- The form of the path the service logs, and `activity.py`'s parser, learn the route name, the `:` of the Google paths and paths of up to 160 characters. Today both take neither a `:` nor more than 64 characters, and the parser drops a line it cannot read, so a Google request with a long model name would be missing from Activity. The same goes for the `path=` value of a refusal line: `activity.REFUSAL`, which the GitHub token service's lines share, takes values of at most 64 characters without `:` today and learns the same. `route=` stays optional for the parser: a refusal or error line without it is the Anthropic route's, as every line written before the update is.
- An entry's Activity kind is its route's name (`claude`, `opencode`), as the owner decided; a refusal counts as the kind its `route=` names.
- `activity.py` takes a model routes entry only from where it can come, as it does for the Anthropic route today: under `agentbox-models-<vm>` only from the user `agentbox-models` in a unit `agentbox-models-<vm>@….service`. It keeps taking `agentbox-claude-<vm>` entries only from `agentbox-claude` in `agentbox-claude-<vm>@….service`, which covers the old units until a VM's move and the entries written before, which stay visible until the journal's retention drops them. `agentbox-models` joins the service users whose entries never count as the CLI's, and `opencode` joins the kinds the CLI never writes (`activity.CLI_KINDS` leaves it out, as it leaves out `claude`), so no entry under the Activity identifier can pass for a route's; a test checks `CLI_KINDS`. `watch.py`, which hands entries to the Control Room as they are written and admits the services' identifiers by their prefix, takes `agentbox-models-` beside `agentbox-claude-`, under the same rules.

### Moving the Anthropic route

- The package adds the user `agentbox-models`. `/etc/agentbox/claude` gets group `agentbox-models` and mode 0750, as `/etc/agentbox/opencode` does: in the RPM's `%attr` and in the `.deb`'s `postinst`, which today sets the group `agentbox-claude` at every update.
- The package's scriptlets never run `agentbox` (`rpm/agentbox-package`), so an update cannot rewrite a VM's units. Until its move (below), each VM keeps its `agentbox-claude-<vm>` socket and service, run as `agentbox-claude`. So that Claude Code keeps working in between, for one Release:
  - `/usr/libexec/agentbox-claude-route` stays, as a starter of the new program. Started through that path, the program serves only the Anthropic route, as the old program did: under the old unit's user, runtime directory and log identifier, and without reading anything of `agentbox-models` or of the OpenCode route. A test starts it so;
  - `agentbox-claude` is a member of the group `agentbox-models` (in the sysusers file both packages ship), so the old units still enter `/etc/agentbox/claude` after its group changed. They read no OpenCode key: those files are mode 0400 and belong to `agentbox-models`;
  - the Claude token and placeholder files keep their owner `agentbox-claude` until the VM's move. `set-claude-token` and `remove-claude-token` write the token file with the owner the VM's units read it as: `agentbox-claude` while it has the old units, `agentbox-models` after its move. They decide and write under the registry lock, which `apply()` holds for the move, so no move falls between their decision and their rename.
- **The move is a step of `generate.apply()`**, not of `regenerate` alone: `regenerate`, `setup`, `create`, `delete` and a change of the Settings all run `apply()`, and the first of them after the update moves every VM that still has `agentbox-claude-<vm>` units. No other step of `apply()` writes a VM's model routes units or changes the owner of its Claude files before that VM's move. Per VM, the move:
  1. stops the `agentbox-claude-<vm>` socket and the connections it serves, before anything else of the move, so no old process is left to find a file it can no longer read;
  2. gives the Claude token and placeholder files to `agentbox-models`;
  3. writes and starts the `agentbox-models-<vm>` socket and service;
  4. removes the old units.

  When a step fails, the VM's move stops there and the next `apply()` takes it up again from the start; until then the VM keeps whichever units listen. A stream that runs at that moment breaks off, and until the new socket listens a request finds no listener; Claude Code's next request reaches the new units. The OpenCode route comes with the new units only.
- Until the starter goes, the footprint knows both unit sets: deleting a VM stops and removes its `agentbox-claude-<vm>` units too, creating one counts them among an earlier VM's leftovers, and the package's list of generated units keeps their names. So no old socket goes on listening on `:9101` of an address a new VM's network gets.
- A later Release drops the starter and the old units' names, and removes the membership in its scriptlets (`gpasswd -d agentbox-claude agentbox-models`), since sysusers only adds a membership and never takes one away. Hosts are updated by hand and may skip a Release, so that Release refuses to install while `/etc/systemd/system` still holds an `agentbox-claude-*.socket`: the RPM's `%pre` and the `.deb`'s `preinst` check for one without running `agentbox`, and name `sudo agentbox regenerate` on the installed Release. `docs/releasing.md` says so, as it does for 0.11.0. The user `agentbox-claude` stays on the system (sysusers never removes a user), but nothing runs as it or belongs to it.
- **Two steps.**
  1. The Anthropic route becomes the first route of the model routes, on the shared core, with the new names and this move. Claude Code sees no change.
  2. The OpenCode route.

## What the service does not protect

- **One user holds every VM's key of every provider.** A flaw in the service's process exposes the Claude tokens and the OpenCode keys of every VM, and the keys of later providers. The GitHub App keys stay out of its reach.
- **The VM can still spend what the keys pay for**: the owner's Claude subscription, OpenCode Go limits or Zen balance, for as long as the routes exist, and send whatever it reads to Anthropic or opencode.ai. Only the keys themselves stay out.
- **The providers' APIs change.** A new API family of opencode.ai (a fourth prefix) gets `404` from the route until Agent Box learns it. The models using it fail in the VM with that message, and the others keep working.
- **A login in the VM** (`opencode auth login` with someone's opencode.ai key) still writes that key to `auth.json`, where every process in the VM can read it and send it out. The route refuses it, but it works anywhere else, as a `/login` does for Claude Code in [ADR 0023](0023-the-claude-token-stays-on-the-host.md). It does not outlive the next start: `opencode-forget` removes `auth.json` at every start (#344). Logins to other providers (Anthropic, OpenAI, OpenRouter, …) are untouched, as with Codex today.
- **Processes on the Host** can connect to the service's address. Without a placeholder they get nothing, as with the Anthropic route.

## Trade-offs

- **One user against a user per route.** A user per route would keep a flaw in one route's own code from reaching another provider's keys. With a shared core, most of the code the VM can reach is the same in every route: a flaw in the parser would be in every process, and each port would be open to the VM. Separate users would contain only flaws in a route's own description, at the cost of a user, a socket, a port and a firewall rule per provider, and an entry in the port lists of ARCHITECTURE.md and [ADR 0014](0014-the-proxy-is-transparent.md), [ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md), [ADR 0028](0028-a-mac-becomes-a-host-natively.md) and [ADR 0030](0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md). The owner took one service.
- **The Anthropic route at the root.** It keeps Claude Code in older Images working, at the cost of one route without a prefix. Every later route has a prefix, so none collides with it.

## Consequences

- Agent Box puts no real OpenCode key into a VM. A test reads the generated `agent-env` and the fw_cfg arguments, as for the Claude token.
- `OPENCODE_API_KEY` becomes reserved. A VM variable or VM secret of that name, which owners may use today, is kept in the record but no longer passed in (as for every name a later Release refuses), so the owner enters the key once more with `set-opencode-key`. Today only `generate.apply()` (`regenerate`, `setup`, `create`, `delete`, a change of the Settings) and the commands that change them rewrite the files QEMU reads for a VM's variables and secrets, and an update runs none of them. So that no VM boots with the old value after the update, this change adds a step before every `virsh start` of a VM, called together with `ssh_access.before_start` wherever that runs, so every start that calls it today gets it too (`start`, `wake`, Restart, Reset and the automatic Reset, `pair`, `import`, and the start on the old disk after a failed Update Reset, `reset_as_found`): it writes the fw_cfg files of the VM's variables and secrets as `regenerate` does (`generate.vm_env` and `generate.vm_secrets`: the variables from the record, the secrets' values from the secrets file, kept only for the names the record still has and the Release still allows, which drops `OPENCODE_API_KEY`), at every start, not only when a change is pending as the SSH step does, and when that fails the VM does not start. A VM variable of that name stays visible in the record until the owner unsets it. Nothing is migrated: the Host never shows a VM secret's value, and the key gets its check with opencode.ai.
- A VM that runs or is paused at the update keeps the environment it started with: a resume reads no fw_cfg file. A real key brought in as a VM secret named `OPENCODE_API_KEY` stays in such a VM until its next Restart or Reset. The update's notes tell the owner to Restart those VMs and to delete the old key in the opencode.ai console.
- **Free Zen models in a VM without a stored key.** Without a key, opencode offers only the `opencode` provider's free models (input price 0: `big-pickle`, `mimo-v2.6-flash-free`, `deepseek-v4.1-flash-free` in the catalogue of 2026-12-30) and sends them `public` as the key; today a VM uses them so, straight through the Allowlist. With the placeholder in every VM, opencode believes it has a key, offers every model and sends everything to the route. What the route does then without a stored key is the open question below.
- Images built before this have neither the managed config nor a `guest-setup` that writes the OpenCode placeholder: opencode in them loses its key at the next start once the name is reserved, until a new Build and a Reset. There is no compatibility shim, as in [ADR 0023](0023-the-claude-token-stays-on-the-host.md). Claude Code in them keeps working: same port, same paths, same placeholder.
- ARCHITECTURE.md (Credentials, the service users, Activity's table of identifiers, Where the files live, and the VMs section on the fw_cfg entries and when the files QEMU reads are written), `docs/control-room-api.md` (Activity's kinds and actions, the route lines, the new endpoints, `opencode_key_since` and the new error codes), README (the credential commands), GLOSSARY.md ("Anthropic route", and new: "model routes", "OpenCode route", "OpenCode key", "OpenCode placeholder") and docs/claims.md change with the code, among them the claim "The route runs per connection as `agentbox-claude`, its own user". No port list changes.
- When this is accepted, the status lines of ADR 0023 and ADR 0016 name what this changes.
- The Allowlist proxy no longer sees opencode's inference as connections to `opencode.ai`; Activity shows route lines instead.

## Considered Options

- **The key as a VM secret (`OPENCODE_API_KEY`)**: works today without code. Rejected for the reason [ADR 0023](0023-the-claude-token-stays-on-the-host.md) gives for the Claude token: the real key would be readable in the VM and valid anywhere.
- **The key in the VM through fw_cfg, checked by the Host** (draft PR #83): rejected for the same reason.
- **Per-model URLs in the managed config** instead of path mapping in the route: opencode would send each model to its own prefix. Rejected: the list would need every model of the catalogue, and a new model would bypass it.
- **A route per provider with a port, a user and a program of its own** (this ADR's first version): not taken by the owner; see Trade-offs.
- **One placeholder per VM for every route:** fewer files, but the Claude placeholder would change, so Claude Code in older Images would stop working. Not taken.

## Open question for the owner

1. **A VM without a stored OpenCode key** (raised in review, 2026-12-30).
   - (a) The OpenCode route forwards Zen requests with `public` in place of the placeholder, as opencode itself does without a key, so opencode.ai serves its free models as it does to a VM today and refuses the others. Go requests get `401` (no key), as before.
   - (b) The route refuses every request with `401` (no key); opencode in a VM needs a stored key, for the free models too.

   *Recommended: (a).* VMs keep the free models they have today, the owner's key plays no part in it, and it opens no new way out: the VM reaches `opencode.ai` through the Allowlist anyway. The route then has one rule more.
