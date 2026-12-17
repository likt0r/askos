# Workflow rights only through a short grant the owner sets on the Host

Status: Accepted (#299), by the owner on 2026-12-17: the same GitHub App, a grant per VM and repository, 5 minutes by default. ARCHITECTURE.md's Credentials sections, GLOSSARY.md ("Workflow grant") and docs/claims.md change with the code.

## Context

The token service asks GitHub for every token with the same permissions: contents, issues and pull requests write, checks and statuses read. It never asks for `workflows`, so agents cannot change CI: GitHub refuses every push that touches `.github/workflows/`. That is on purpose. Malware that steals tokens and spreads (Shai-Hulud and its kind) uses workflows to run in CI with that repository's secrets and to plant itself in other branches.

But agents keep working on workflow files, and the owner then has to push those changes from somewhere else. The owner wants to let one VM do it for a short while.

## Decision

**A Workflow grant, set only on the Host.** `agentbox allow-workflows <vm> <owner>/<repo> [<minutes>]` (or the Control Room's `PUT /api/v1/vms/<vm>/workflow-grant`) writes `/etc/agentbox/github/workflows-<vm>.conf`: `UNTIL=<epoch seconds>` and `REPO=<owner>/<repo>`, owner root, group `agentbox-gh`, mode 0640, in one rename. The VM has no way to write it, and no wrapper or helper in the VM knows about it. A switch inside the VM would hand CI to the very code the box is guarding against.

**The same App asks for more, only then.** An installation token can ask for any subset of the permissions an installation has. So the App gets the Workflows permission (read and write) once and each installation accepts it. The token service adds `workflows: write` to what it asks for only while the grant covers the request. At all other times it asks for exactly what it asked for before. A second App just for workflows was considered and rejected. Both keys would sit on the Host anyway, so it would separate nothing. It would also break the rule that the first installed App issues the token, or need a mapping of owners to Apps that the Host deliberately does not have.

**What covers a request.** The owner check passes first. `UNTIL` must lie ahead and be at most an hour away, so a file written by hand cannot last for days. `REPO` must name exactly the repository asked for, case aside. A missing, unreadable or broken file is no grant, and the request goes on as before. The file is read at each request, like `app.conf`, so neither a timer nor a restart is needed. A grant that has run out is simply never read again.

**Short and narrow.** One repository per grant. 5 minutes by default, at most 60. A new grant replaces the VM's old one. `agentbox end-workflows <vm>` removes it, and deleting the VM removes it too.

**No silent fallback.** An installation that has not accepted the new permission makes GitHub answer 422. The token service then refuses with the new reason `workflows-not-granted` and the App's ID. It does not hand out a token without workflows, because then the push would fail later with a less clear message.

**Visible.** Setting and ending a grant are Activity entries of kind `credentials`. A token with workflows has a log line that ends in ` with workflows`. Activity shows it with the parameter `workflows`, `github-tokens` with `"workflows": true`, and the `github-token` event the same way. `describe` shows a running grant as `workflow_grant`.

## Consequences

- A token issued during the grant stays valid for its full hour. Code in the VM that keeps it can change the repository's workflows until it expires, after the grant has ended. GitHub revokes an installation token only when called with that token, and the Host stores no tokens. Storing them just to revoke them would put secrets on disk that do not need to be there. Git's credential helper and the `gh` wrapper fetch a fresh token for every use, so nothing in the Image keeps one. ARCHITECTURE.md lists this as a known weakness.
- Each GitHub App needs the Workflows permission, and each installation has to accept it once. Until then a grant leads to `workflows-not-granted`, while tokens outside a grant are unaffected.
- The App's installations now hold a permission that the token service asks for only during a grant. Whoever holds an App's key could ask for it at any time. That was already true of everything else the key can do, and the key never leaves the Host.
