"""What an Activity entry makes stale in the Control Room (#219): the names of the resources its
views read again after the entry, by the entry's action and kind.

The Control Room learns over the live stream that something changed; the entry names what, and
the Control Room reads those resources again. The names are the Control Room's own resources
(web/ui/app/utils/resources.ts): only the name, never a VM or an Image; the Control Room takes
those from the entry (its VM, the Image its `name` names) where the resource needs one.

Every action the package records has a row here, an empty one where it makes nothing stale,
unless its kind has one for all its actions (KINDS: the Allowlist's, whose actions are many and
grow). tests/test_activity_contract.py fails for an action without one, and for a name the
Control Room does not have. activity.py adds the names to every entry it reads (`stale`), the
recorded ones and those it reads from the services' log lines, older entries too.
"""

# The resources an entry may name (the Control Room's names).
RESOURCES = frozenset({
    "images", "containerfile", "githubApp", "settings", "allowlist", "vmAllowlist", "forbids", "alerts",
    "watchlist", "legitimate", "harmless", "domainCheck", "pairings",
})

# Which VMs use and pin each Image and Build, the GitHub Apps and which VMs' owners miss one, the
# Allowlist (a new VM may copy another's entries, takes over none left under its name and no
# Forbids; deleting a VM drops its entries), a VM's Alerts (deleting it drops what was seen) and
# its Paired devices (a new VM under a deleted one's name has none of its devices)
_VM_COMES_OR_GOES = ("images", "githubApp", "allowlist", "vmAllowlist", "forbids", "alerts", "pairings")
# the Watchlist and the Feeds, the Legitimate domains, the Harmless marks: the domain check says
# something else then, and a Harmless mark makes Alerts of its destination go or come back
_WATCHLIST = ("watchlist", "domainCheck")
_LEGITIMATE = ("legitimate", "domainCheck")
_HARMLESS = ("harmless", "domainCheck", "alerts")
# a Recipe defines an Image: it comes, changes or goes without a Build, and so does the text of
# its Containerfile
_RECIPE = ("images", "containerfile")

ACTIONS = {
    # VMs
    "create": _VM_COMES_OR_GOES, "delete": _VM_COMES_OR_GOES,
    "start": (), "wake": (), "pause": (), "restart": (), "focus": (), "import": (),
    "set-memory": (), "set-env": (), "unset-env": (), "set-secret": (), "unset-secret": (),
    "set-container-image-cleanup": (), "container-image-cleanup.removed": (), "container-image-cleanup.failed": (),
    "set-hold-time": (), "unset-hold-time": (),
    "ssh.enabled": (), "ssh.disabled": (), "ssh.key-added": (), "ssh.key-removed": (),
    "wake.not-responding": (),
    # Resets: the System disk's Build (`used_by`, `pinned_by` of the Images)
    "reset": ("images",), "reset.automatic": ("images",), "reset.update": ("images",),
    "reset.postponed": (), "reset.failed": (),
    # Images: the end of a Build needs no name, its `build` event marks the Images stale
    "build": (), "build.ok": (), "build.failed": (), "build.rejected": (), "build.automatic": (),
    "build.skipped": (), "build.unneeded": (),
    "set-image": ("images",), "update-now": ("images",),
    "recipe.set": _RECIPE, "recipe.restore": _RECIPE, "recipe.remove": _RECIPE,
    # the Maintenance window: the version check says what a Build would update; the Feeds
    "maintenance.versions": ("images",), "maintenance.feeds": _WATCHLIST,
    "maintenance.rebuild": (), "maintenance.reset-check": (), "maintenance.skipped": (),
    # the Watchlist, the Legitimate domains, the Harmless marks, a VM's Alerts marked seen
    "watch-add": _WATCHLIST, "watch-remove": _WATCHLIST, "watch-set-note": _WATCHLIST,
    "legitimate-add": _LEGITIMATE, "legitimate-remove": _LEGITIMATE, "legitimate-set-note": _LEGITIMATE,
    "mark-harmless": _HARMLESS, "unmark-harmless": _HARMLESS,
    "mark-seen": ("alerts",),
    # GitHub Apps, owners and credentials
    "set-github-app": ("githubApp",), "remove-github-app": ("githubApp",), "set-owners": ("githubApp",),
    "set-claude-token": (), "remove-claude-token": (), "sign-in-link": (),
    # a Workflow grant: the VM list (describe's workflow_grant) comes with the live stream
    "allow-workflows": (), "end-workflows": (),
    # a VM's Paired devices
    "observe": ("pairings",), "unpair": ("pairings",), "revoke-pairings": ("pairings",), "pair": (),
    "pairing.device-added": ("pairings",), "pairing.device-removed": ("pairings",),
    # the Settings
    "set-settings": ("settings",),
    # the Host
    "setup": (), "regenerate": (),
    # sign-ins, Alerts (their `alert` event marks the VM's lists), GitHub tokens (their
    # `github-token` event), the Anthropic route
    "signin": (), "signin.failed": (), "signin.link": (), "signin.link-refused": (), "signin.locked": (),
    "signout": (),
    "alert": (), "alert.paused": (),
    "github.token": (), "github.refused": (), "github.error": (),
    "claude.request": (), "claude.refused": (), "claude.error": (),
}

# Kinds whose every action makes the same stale: every change of an Allowlist entry or a Forbid,
# from the Control Room, the CLI or the expiry timer.
KINDS = {
    "allowlist": ("allowlist", "vmAllowlist", "forbids"),
}


def names(entry):
    """The names of the resources an entry (as activity.py reads it) makes stale, in order."""
    found = KINDS.get(entry.get("kind"), ()) + ACTIONS.get(entry.get("code") or entry.get("action"), ())
    return list(dict.fromkeys(found))
