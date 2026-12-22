# The OpenCode key stays on the Host, behind an OpenCode route of the token service

Status: Proposed. Nothing is implemented. The open questions at the end wait for the owner; ARCHITECTURE.md, GLOSSARY.md and docs/claims.md change with the code once this is accepted.

opencode in a VM needs an API key from opencode.ai (OpenCode Go, the subscription, or Zen, paid from a balance). On `main` the owner can only bring it in as a VM secret named `OPENCODE_API_KEY` (draft PR #83, which passed a checked key in through fw_cfg, was never merged). That puts the real key in the VM's environment, where every process can read it and send it out through any allowed service, and it works from anywhere until it is deleted in the opencode.ai console. [ADR 0023](0023-the-claude-token-stays-on-the-host.md) took the Claude token out of the VM for that reason. This ADR does the same for the OpenCode key, with the same design: a placeholder in the VM, and a route on the Host that swaps it for the real key.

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

## Decision

- **A third listener of the token service** (port as question 2 decides; proposed): `<Host address on the VM network>:9102`, `Accept=yes`, beside `:9100` (GitHub) and `:9101` (Anthropic). It runs once per connection as a system user (question 1), speaks HTTP/1.1, and knows the VM by the address it listens on. nftables and the Host's VM ports gain port 9102.
- **The OpenCode key never enters the VM.**
  - `agentbox set-opencode-key <vm>` reads the key on stdin and checks its form only as far as it must: characters that cannot end a header line, at most 500 of them, and no Claude token or key (`sk-ant-`). The keys the owner used in draft PR #83 started with `sk-`, but opencode.ai does not document the form, so the check with opencode.ai decides, not a prefix. The form is confirmed with a real key when this is implemented.
  - It then asks opencode.ai for a model list with it, which uses no quota: first OpenCode Go's (`GET https://opencode.ai/inference/go/openai/v1/models`), and when that refuses the key, Zen's (`GET https://opencode.ai/inference/openai/v1/models`), so a key of an account without Go but with a Zen balance is taken too. A list accepts the key, `authentication_error` or `permission_error` from both refuses it, and any other answer stores nothing. Without a key both endpoints answer with their list, so the check means something only because the key goes with it. Whether both refuse the same keys is confirmed with real keys when this is implemented.
  - The key reaches curl on stdin, never on a command line. When opencode.ai refuses it or answers unexpectedly, at most 200 characters of the answer are shown, with the exact bytes of the key replaced, as `set-claude-token` does; the key never appears in output, an error message, a log or Activity.
  - The key goes to `/etc/agentbox/opencode/key-<vm>` (beside the Claude token's `/etc/agentbox/claude/token-<vm>`), readable only by the route's user, in one rename. `agentbox remove-opencode-key <vm>` writes `none`.
  - Both take effect at the VM's next request, without a Restart. They are Activity entries of kind `credentials`, without the key.
  - The VM gets a placeholder `agentbox-opencode-<random>` through fw_cfg, made once per VM and kept until the VM is deleted. `generate.domain()` makes it when it is missing, as `regenerate` does, since `set-memory`, `set-env`, `set-secret` and the SSH commands define a domain without `regenerate`: a Host updated from a Release without it would otherwise name an fw_cfg file that does not exist, and QEMU would not start the VM (draft PR #83 met exactly this). `guest-setup` writes it as `OPENCODE_API_KEY` into `/run/agentbox/env` and `agent-env`. `OPENCODE_API_KEY` becomes a reserved name for VM variables and VM secrets.
  - The Image ships `/etc/opencode/opencode.json`, which sets the base URLs `http://host.agentbox:9102/go` (provider `opencode-go`) and `http://host.agentbox:9102/zen` (provider `opencode`).
- **What the route accepts.** The placeholder of this VM, in exactly one of `Authorization: Bearer`, `x-api-key` or `x-goog-api-key`. A request with none of them, or another value, gets `401` (`wrong-placeholder`), as in the Anthropic route. A request with two of these headers, the same one twice, or the placeholder in one and anything in another, gets `400`: the route never decides between credentials. Then only:
  - `POST /go/chat/completions`, `/go/responses`, `/go/messages`, `/go/models/<model>:streamGenerateContent` and `/go/models/<model>:generateContent`, with their query, and the same under `/zen/`;
  - mapped to `https://opencode.ai/inference/go/openai/v1/…`, `…/anthropic/v1/…`, `…/google/v1beta/…` (and without `go/` for Zen).
  - In the Google paths the last segment is `<model>:streamGenerateContent` or `<model>:generateContent`, where `<model>` is `[A-Za-z0-9._-]+` and neither `.` nor `..`. The target must be a canonical path: no `%` escapes, no dot segments, no empty or repeated `/`, no `\`; anything else is `400` before any mapping. The upstream URL is built from the fixed prefix and the checked parts only, never from the raw target.
  - Every other path or method gets `404`.
  - `CONNECT`, `Upgrade`, `Expect`, a body over 32 MB and an ambiguous request get `400`, as in the Anthropic route.
- **How a request goes upstream.**
  - The route reads the key file at each request; `none` is a `401` whose message names `agentbox set-opencode-key`.
  - It opens its own TLS connection to `opencode.ai:443`, verified, and follows no redirect.
  - The credential header the request came with gets the real key; the other two are never sent.
  - Only the headers opencode.ai needs go on: `content-type`, `accept`, `user-agent`, `anthropic-*` (the Anthropic family) and `x-opencode-*` (OpenCode Go routes by `x-opencode-session`). Hop-by-hop headers, `Proxy-*`, `Forwarded`, `X-Forwarded-*`, `Cookie`, `Accept-Encoding` and everything else are dropped.
- **How the answer comes back.** The status, `content-type`, `retry-after` and `x-should-retry` and whichever request id the answer carries (`request-id`, `x-request-id`; which ones opencode.ai sends per family is recorded when this is implemented); every chunk flushed as it arrives, so event streams stay event streams. The exact bytes of the real key are removed from headers and body, also across chunk boundaries.
- **The route's own refusals** (no key, wrong placeholder, unknown path, …) are written in the error shape of the family the path belongs to, so opencode shows the text instead of raw JSON: `{"error": {"type", "message"}}` for the OpenAI paths, `{"type": "error", "error": {"type", "message"}}` for `/messages`, `{"error": {"code", "status", "message"}}` for the Google paths. A path the route does not know gets the OpenAI shape.
- **One Activity line per request** under `agentbox-opencode-<vm>`, never the key, the placeholder, a header value or a body: `[<vm>] opencode POST /go/chat/completions 200 model=<model> <seconds>s <bytes>B request-id=<id>[ interrupted]`, in the form of the Anthropic route's line (whose parser in `activity.py` takes no `:` in a path today, so it learns the Google paths), the model taken from the body, or from the path for the Google family, and `[<vm>] refused: <reason>: <text>` with the reasons of the Anthropic route.
- **Redaction:** `sanitize.SECRET` learns the placeholder's form (`agentbox-opencode-` and 43 characters of base64url, made like the Claude placeholder, and redacted from 40 characters on as `sanitize` does for that one) and the form of OpenCode keys as confirmed with a real key (`sk-` followed by 16 or more key characters, if that holds), so neither shows in the journal, Activity or a Build log should something copy one there.
- **Control Room:** `PUT` and `DELETE /api/v1/vms/<vm>/opencode-key`, a card on the Access tab, and `opencode_key_since` in `describe`, as for the Claude token.

## What the route does not protect

- **The VM can still spend the owner's OpenCode Go limits or Zen balance** for as long as the route exists, and send whatever it reads to opencode.ai. Only the key itself stays out.
- **opencode.ai's API changes.** A new API family (a fourth prefix) gets `404` from the route until Agent Box learns it. The models using it fail in the VM with that message, and the others keep working.
- **A login in the VM** (`opencode auth login` with someone's opencode.ai key) still writes that key to `auth.json`, where every process in the VM can read it and send it out. The route refuses it, but it works anywhere else, as a `/login` does for Claude Code in [ADR 0023](0023-the-claude-token-stays-on-the-host.md). It does not outlive the next start: `opencode-forget` removes `auth.json` at every start (#344). Logins to other providers (Anthropic, OpenAI, OpenRouter, …) are untouched, as with Codex today.
- **The route's user holds every VM's OpenCode key.** A flaw in the route's process exposes them. With a user of its own (question 1), such a flaw does not reach the Claude tokens or the App keys.

## Consequences

- Agent Box puts no real OpenCode key into a VM. A test reads the generated `agent-env` and the fw_cfg arguments, as for the Claude token. A key someone brings in themselves is another matter (see below).
- `OPENCODE_API_KEY` becomes reserved. A VM variable or VM secret of that name, which owners may use today, is kept in the record but no longer passed in (as for every name a later Release refuses), so the owner enters the key once more with `set-opencode-key`. Today only `regenerate` and the commands that change them rewrite the files QEMU reads for a VM's variables and secrets, and an update runs neither, so this change also has them written before every start (`start` and `wake`), or the package's update runs `regenerate`: no VM may boot with the old value after the update. Which of the two is decided when this is implemented; a VM variable of that name stays visible in the record until the owner unsets it. Nothing is migrated: the Host never shows a VM secret's value, and the key gets its check with opencode.ai.
- Images built before this have neither the managed config nor a `guest-setup` that writes the placeholder: opencode in them loses its key at the next start once the name is reserved, until a new Build and a Reset. There is no compatibility shim, as in [ADR 0023](0023-the-claude-token-stays-on-the-host.md).
- ARCHITECTURE.md (the Host's ports on a VM network, which lists 53, 443, 9100 and 9101 today and gains the new port), its row in docs/claims.md, `host_firewall.VM_PORTS` and the port lists of [ADR 0014](0014-the-proxy-is-transparent.md), [ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md), [ADR 0028](0028-a-mac-becomes-a-host-natively.md) and [ADR 0030](0030-own-nft-rules-carry-every-port-rule-an-adapter-tells-the-host-firewall.md) change with the code, with the port question 2 decides.
- The Allowlist proxy no longer sees opencode's inference as connections to `opencode.ai`; Activity shows route lines instead.

## Considered Options

- **The key as a VM secret (`OPENCODE_API_KEY`)**: works today without code. Rejected for the reason [ADR 0023](0023-the-claude-token-stays-on-the-host.md) gives for the Claude token: the real key would be readable in the VM and valid anywhere.
- **The key in the VM through fw_cfg, checked by the Host** (draft PR #83): rejected for the same reason.
- **Per-model URLs in the managed config** instead of path mapping in the route: opencode would send each model to its own prefix. Rejected: the list would need every model of the catalogue, and a new model would bypass it.
- **One route for Anthropic and opencode.ai on `:9101`**: see question 2.

## Open questions for the owner

1. **The route's service user.** (a) A user of its own, `agentbox-opencode`; (b) the Anthropic route's `agentbox-claude`. *Recommended: (a)*, like [ADR 0023](0023-the-claude-token-stays-on-the-host.md)'s decision 1: a flaw in one route then reaches neither the other's keys nor the App keys.
2. **Port.** (a) A socket of its own on `:9102`; (b) `:9101`, the two routes told apart by path. *Recommended: (a)*: one upstream per process, and the placeholders can never be mixed up.
3. **Code.** (a) Factor the HTTP parsing, forwarding and token scrubbing of `agentbox-claude-route` into a module both routes import; (b) a second script, copied and adapted. *Recommended: (a)*: the parser is the security-critical part, and two copies would drift.
4. **Which providers.** (a) OpenCode Go and Zen; (b) only OpenCode Go. *Recommended: (a)*: the same key works for both, and opencode also uses Zen models on its own for titles.
5. **The managed config `/etc/opencode/opencode.json`.** (a) A plain default of the Image; (b) a Safeguard, checked after every Build. *Recommended: (a)*, as [ADR 0023](0023-the-claude-token-stays-on-the-host.md) decided for `ANTHROPIC_BASE_URL`: an Image or a VM that sends opencode elsewhere leaks nothing, the placeholder only stops working there.
6. **The check in `set-opencode-key`.** It cannot tell whether the account has a Go subscription, only that opencode.ai accepts the key. (a) Accept that; (b) also send a one-token request to a Go model, which uses a little quota. *Recommended: (a).*
7. **`MaxConnections`.** *Recommended: 64 slots served at once, and the socket's `MaxConnections=65`,* so that one connection over the limit is let in and refused with `503`, which Activity shows, as for the Anthropic route.
