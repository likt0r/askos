"""The contract between the Activity entries the package records and the Control Room's words
for them (#246, ADR 0012): entries the package really records, read back through `agentbox
activity --json` as the Control Room gets them, are what the UI's sentences are tested with
(web/ui/test/activity-contract.test.ts). Each kind of entry is there once per form: its action,
outcome, error code, its parameters with the values the words choose from and the kind of every
other value (form()), the names of its error's parameters, and what it makes stale (stale.py).

Where the entries come from, never written by hand:
- commands: RUNS, each through the real CLI in one temporary root (outcome ok or failed, the
  parameters are the command's description of its arguments either way);
- events and the Control Room's sign-ins: the tests in HARVESTED, which make the real CLI and the
  real backend record them; the stand-in journald hands every entry they record over
  (AGENTBOX_TEST_HARVEST, fake_journald.py);
- the proxy's Alerts, the GitHub token service and the Anthropic route: LOG_LINES, lines as those
  services write them, through the package's own readers.

The committed file web/ui/test/fixtures/activity-entries.json holds them. When the forms the
package produces now differ from it, the test fails and says how to write it again:

    AGENTBOX_WRITE_FIXTURES=1 python3 -m unittest tests.test_activity_contract

The same goes for web/ui/test/fixtures/package-rules.json: the package's rules the UI copies
(registry.NAME, registry.reserved, credentials.OWNER, list_records.specificity), as verdicts on
sample values, and the table of stale.py, checked by vitest against web/ui/app/utils/vmRules.ts, access.ts and
resources.ts (whose test fakes send entries with the names of that table, as the Host does).

CI builds the UI separately (ADR 0011): both files are committed, not written by the UI's job.

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from journal_writers import claude_route, proxy, token_service, writer  # noqa: E402
from real_cli import journal_entry  # noqa: E402
from test_activity import JournalTest  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(REPO, "tests")
sys.path.insert(0, REPO)
from agentbox import activity, cli, credentials, host_units, list_records, maintenance, registry, stale  # noqa: E402

FIXTURES = os.path.join(REPO, "web", "ui", "test", "fixtures")
ENTRIES = os.path.join(FIXTURES, "activity-entries.json")
RULES = os.path.join(FIXTURES, "package-rules.json")
WRITE = "AGENTBOX_WRITE_FIXTURES"
HOW = f"{WRITE}=1 python3 -m unittest tests.test_activity_contract"

# Every command the dispatcher records, with the forms of its description's parameters.
RUNS = [
    ("allow", "work", "pypi.org", "--for", "1h"), ("allow", "all", "a.example", "--temporary", "--force"),
    ("allow", "work", "--regex", r"^x\.example$", "--confirm-pattern"), ("allow", "work", "b.example"),
    ("disallow", "work", "pypi.org"), ("disallow", "work", "--regex", r"^x\.example$"),
    ("extend", "all", "a.example", "--for", "8h", "--force"),
    ("make-permanent", "work", "b.example"), ("set-note", "work", "b.example", "--note", "n"),
    ("forbid", "work", "c.example", "--for", "1h"), ("forbid", "work", "d.example", "--temporary"),
    ("forbid-extend", "work", "c.example", "--for", "8h"), ("forbid-make-permanent", "work", "c.example"),
    ("forbid-set-note", "work", "c.example", "--note", "n"), ("unforbid", "work", "c.example"),
    ("open-web", "work", "30"), ("close-web", "work"),
    ("legitimate-add", "e.example", "--force"), ("legitimate-add", "--regex", r"^e\.example$"),
    ("legitimate-set-note", "e.example", "--note", "n"), ("legitimate-remove", "e.example"),
    ("watch-add", "f.example", "--category", "exfil", "--force"), ("watch-add", "--regex", r"^f\.example$"),
    ("watch-set-note", "f.example", "--note", "n"), ("watch-remove", "f.example"),
    ("mark-harmless", "g.example"), ("unmark-harmless", "g.example"),
    ("mark-seen", "work", "g.example"), ("mark-seen", "work"),
    ("start", "work"), ("wake", "priv"), ("pause", "work"), ("restart", "work"), ("reset", "work", "--no-start"),
    ("reset", "work"), ("focus", "work"), ("focus", "off"), ("create", "new1", "--image", "base"), ("create", "new2"),
    ("delete", "new1", "--confirm", "new1", "--delete-data-disk"), ("delete", "new2", "--confirm", "new2"),
    ("set-memory", "work", "8192"), ("set-memory", "work", "lots"),
    ("set-container-image-cleanup", "work", "off", "--days", "9"), ("set-container-image-cleanup", "work", "on"),
    ("set-container-image-cleanup", "work", "--days", "5"),
    ("set-hold-time", "work", "10"), ("set-hold-time", "work", "lots"), ("unset-hold-time", "work"),
    ("set-env", "work", "A=1", "B=2"), ("set-env", "work", "A=1", "--replace"), ("set-env", "work", "--replace"),
    ("unset-env", "work", "A"), ("set-secret", "work", "S", "--no-prompt"), ("unset-secret", "work", "S"),
    ("set-image", "work", "base", "--build", "20261101-120000"), ("set-image", "work", "base"),
    ("set-owners", "work", "likt0r"),
    # after set-owners: likt0r is a GitHub owner of work now
    ("allow-workflows", "work", "likt0r/askos", "10"), ("allow-workflows", "work", "someone/repo"),
    ("end-workflows", "work"),
    ("build", "base", "--reset", "work"), ("build", "--all"), ("update-now", "--reset", "work"), ("update-now",),
    ("observe", "work"), ("pair", "work"), ("unpair", "work", "dev1"),
    ("revoke-pairings", "work", "--confirm", "work"),
    ("set-claude-token", "work", "--no-prompt"), ("remove-claude-token", "work"),
    ("set-github-app", "123", "--no-prompt"), ("remove-github-app", "123"), ("sign-in-link",),
    ("set-settings", "builds_kept=3"), ("regenerate",), ("setup", "--mode", "nowhere"),
]

# Tests that make the real CLI or backend record the events (module -> Class.test).
HARVESTED = {
    "test_activity": (
        "RecordTest.test_code_parameters_and_error_code",
        "RecordTest.test_container_image_cleanup",
        "RecordTest.test_create_and_delete_name_the_vm",
        "RecordTest.test_error_parameters_have_the_care_of_the_commands",
        "RecordTest.test_hold_time",
        "RecordTest.test_kind_and_description_per_command",
        "RecordTest.test_memory_limit",
        "RecordTest.test_parameters_per_command",
        "RecordTest.test_vm_variables",
        "RetentionTest.test_invalid_settings_stop_regenerate_before_any_change",
        "SecretTest.test_a_value_mistyped_into_the_name_or_an_option_reaches_no_entry_and_no_output",
        "SecretTest.test_claude_token",
        "SecretTest.test_pairing_code",
        "SecretTest.test_refused_claude_token_echoed_back",
        "SecretTest.test_vm_secrets_by_name_without_their_value",
        "ResetCheckTest.test_reset_and_postponed_with_reason",
        "ResetCheckTest.test_resets_onto_a_newer_build_have_the_reason_update",
    ),
    "test_alert_watch": (
        "PauseTest.test_a_failed_pause_is_recorded",
        "PauseTest.test_a_strong_alert_pauses_only_its_vm_and_is_recorded",
    ),
    "test_allowlist": (
        "AllowTest.test_invalid_arguments",
        "AllowTest.test_strong_signals_are_refused_also_with_force",
        "ChangeTest.test_activity_of_each_command",
        "ChangeTest.test_extend_refuses_permanent_and_missing_entries",
        "ChangeTest.test_set_note",
        "ChangeTest.test_strong_signals_are_refused_to_extend_or_make_permanent_also_with_force",
        "DisallowTest.test_rejects_invalid_domains",
        "ExpireTest.test_removes_expired_entries_and_records_each",
    ),
    "test_build_vm_run": (
        "CountTest.test_the_check_a_build_runs_itself_keeps_the_counts_before",
        "DiskVmTest.test_a_rejected_build_stops_before_the_disk_vm",
    ),
    "test_container_images": (
        "FailureTest.test_one_vm_failing_does_not_stop_the_others",
    ),
    "test_control_room": (
        "SignInActivityTest.test_sign_out",
    ),
    "test_forbids": (
        "AllowLiftsTest.test_allow_for_a_vm_lifts_only_its_forbid_of_the_same_domain",
        "AllowLiftsTest.test_an_entry_for_all_vms_or_a_pattern_lifts_nothing",
        "BrokenAllowlistTest.test_a_forbid_is_stored_while_the_allowlist_cannot_be_read",
        "ChangeTest.test_extend_make_permanent_and_note",
        "ChangeTest.test_unforbid",
        "ForbidTest.test_invalid_arguments",
        "ForbidTest.test_it_takes_the_place_of_the_vms_own_entry",
        "ForbidTest.test_permanent_and_temporary",
        "ListAndExpireTest.test_the_timer_removes_expired_forbids_and_records_each",
    ),
    "test_github_app": (
        "RemoveGitHubAppTest.test_a_key_app_conf_does_not_name_is_removed_too",
        "RemoveGitHubAppTest.test_invalid_arguments_change_nothing",
        "SetGitHubAppTest.test_neither_key_nor_jwt_ever_shows",
    ),
    "test_import": (
        "ActivityEntryTest.test_every_import_is_recorded_with_folder_target_files_and_bytes",
    ),
    "test_images": (
        "PinTest.test_a_pinned_build_that_is_gone_stops_the_reset",
        "PinTest.test_a_vm_moves_to_another_image",
        "PinTest.test_only_builds_that_exist_and_passed_can_be_chosen",
        "StartTest.test_a_failed_start_takes_its_request_back_so_the_next_start_works",
        "StartTest.test_build_all_and_json",
        "StartTest.test_invalid_calls_are_refused",
        "UpdateTest.test_a_vm_that_changed_meanwhile_is_left_alone_and_the_others_reset",
        "UpdateTest.test_a_vm_whose_start_fails_after_the_new_disk_stays_off_and_says_so",
        "UpdateTest.test_only_vms_on_this_image_without_a_pin_can_be_picked",
        "UpdateTest.test_the_build_then_a_reset_of_the_vms_picked_onto_it",
    ),
    "test_lists": (
        "LegitimateTest.test_built_in_domains_stay",
        "LegitimateTest.test_feed_entries_below_a_legitimate_domain_of_the_host_still_count",
        "LegitimateTest.test_remove_and_notes",
        "MissingRecordTest.test_a_host_without_lists_lets_nothing_through_until_the_first_watch_add",
        "WatchlistTest.test_a_broken_entry_makes_the_record_unreadable_for_the_cli_and_the_classifier",
        "WatchlistTest.test_activity_of_each_command",
        "WatchlistTest.test_strong_entries_go_or_get_weaker_only_with_force",
        "WatchlistTest.test_without_a_readable_watchlist_the_allowlist_takes_entries_only_unchecked_with_force",
    ),
    "test_maintenance": (
        "FailingStepTest.test_every_step_fails_on_its_own",
        "OneWindowPerTurnTest.test_a_second_start_in_the_same_turn_is_skipped",
        "RebuildDayTest.test_a_day_that_only_became_the_rebuild_day_is_no_missed_one",
        "StepTest.test_json",
    ),
    "test_recipes": (
        "BuildTest.test_changed_safeguard_file_rejects_recipe_and_previous_build_stays",
        "CheckTest.test_absolute_member_name",
        "StorageTest.test_bad_names_and_release_image_names_are_refused",
        "StorageTest.test_remove_refused_while_any_build_run_holds_the_run_lock",
        "StorageTest.test_restore_moves_the_current_tar_into_versions_and_records_it",
        "StorageTest.test_restore_refused_once_the_release_ships_an_image_of_that_name",
    ),
    "test_regex_entries": (
        "AllowlistCliTest.test_a_stored_pattern_the_rules_refuse_allows_nothing_and_can_go",
        "AllowlistCliTest.test_confirmed_it_is_stored_and_listed_with_its_uses",
        "AllowlistCliTest.test_patterns_the_rules_refuse",
        "AllowlistCliTest.test_the_other_commands_take_the_same_pattern",
        "ListsCliTest.test_a_legitimate_pattern_lifts_only_weak_signals",
        "ListsCliTest.test_a_watchlist_pattern_and_check_domain_names_it",
    ),
    "test_setup": (
        "NewPasswordTest.test_activity_records_a_new_password_never_its_value",
    ),
    "test_sign_in_links": (
        "CommandTest.test_no_arguments",
        "ControlRoomLinkTest.test_a_link_signs_in_once_with_an_ordinary_session",
        "ControlRoomLinkTest.test_refused_links_count_towards_the_brake",
    ),
    "test_ssh_access": (
        "ActivityTest.test_failures_are_recorded",
        "CopyLiveTest.test_a_build_without_the_wrapper_keeps_the_change_and_says_ssh_missing",
        "CopyLiveTest.test_a_marker_that_cannot_be_written_changes_nothing",
        "CopyLiveTest.test_a_vm_that_is_off_never_starts_with_what_a_failed_write_left_in_its_file",
        "CopyLiveTest.test_a_vm_that_starts_anew_reads_it_from_fw_cfg",
        "CopyLiveTest.test_an_unknown_fingerprint_is_refused",
        "CreateCopyTest.test_an_unknown_vm_is_refused_before_anything_changes",
        "KeyRulesTest.test_duplicates_and_more_than_16_keys_are_refused",
    ),
    "test_versions": (
        "AutoUpdateTest.test_a_build_that_brought_it_meanwhile_leaves_nothing_to_build",
        "AutoUpdateTest.test_only_an_image_behind_is_built",
        "DigestTest.test_the_check_removes_retired_images_at_once",
        "UpdateNowTest.test_a_failed_build_resets_nothing",
        "UpdateNowTest.test_what_cannot_be_updated_is_refused",
    ),
    "test_watch": (
        "PairedDevicesTest.test_a_device_that_pairs_and_one_that_goes_are_recorded_once",
        "RespondingTest.test_a_clock_step_changes_neither_the_start_nor_the_state",
    ),
}

# Lines the proxy, the GitHub token service and the Anthropic route write (their readers in
# activity.py turn them into entries).
LOG_LINES = [
    ("agentbox-proxy-work", "[work] ALERT evil.example [exfil,young]", proxy("work")),
    # github-app/agentbox-gh-tokend main(): a token by its App, a refusal with its reason and params
    ("agentbox-gh-priv", "[priv] token for likt0r/askos until 2026-11-03T12:00:00Z by App 12345", token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'evil/repo': owner-not-allowed: evil is not a GitHub owner of the VM priv",
     token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'a/b': github-status status=404 app_id=12345: GitHub answered 404 "
                         "(GitHub App 12345)", token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'a/b': app-key app_id=12345: the key of GitHub App 12345 cannot sign "
                         "(missing or broken: agentbox set-github-app 12345)", token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'a/b': not-installed app_id=12345: GitHub App 12345 is no longer installed "
                         "on a/b", token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'a/b': not-installed: no GitHub App is installed on a/b",
     token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'not a repo': invalid-request: the request must be <owner>/<repo>",
     token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'a/b': vm-not-registered: the VM is not in the VM registry",
     token_service("priv")),
    # during a Workflow grant (ADR 0027): a token that may change workflows, an installation without them
    ("agentbox-gh-priv", "[priv] token for likt0r/askos until 2026-11-03T12:00:00Z by App 12345 with workflows",
     token_service("priv")),
    ("agentbox-gh-priv", "[priv] refused: 'likt0r/askos': workflows-not-granted app_id=12345: the installation of "
                         "GitHub App 12345 on likt0r has no workflows permission (enable Workflows: Read and write "
                         "in the App, then accept it on the installation)", token_service("priv")),
    ("agentbox-gh-priv", "[priv] error: 'likt0r/x': TimeoutError('timed out')", token_service("priv")),
    # github-app/agentbox-claude-route: a request, a refusal with its reason and params, an error
    ("agentbox-claude-priv", "[priv] claude POST /v1/messages 200 model=claude-opus-5-5 12.34s 45678B "
                             "request-id=req_011", claude_route("priv")),
    ("agentbox-claude-priv", "[priv] claude POST /v1/messages 529 model=- 0.50s 120B request-id=- interrupted",
     claude_route("priv")),
    ("agentbox-claude-priv", "[priv] refused: path-not-allowed method=GET path=/v1/models: the route forwards only "
                             "POST /v1/messages and /v1/messages/count_tokens", claude_route("priv")),
    ("agentbox-claude-priv", "[priv] refused: no-token: no Claude token is stored for the VM priv; on the Host: "
                             "agentbox set-claude-token priv", claude_route("priv")),
    ("agentbox-claude-priv", "[priv] error: ValueError", claude_route("priv")),
]

# Sample values for the rules the UI copies; the verdicts come from the package.
NAMES = ["work", "w", "wo", "a-b", "a_b", "Work", "1abc", "abcdefghijklmnop", "abcdefghijklmnopq", "off", "all",
         "new", "vms", "build", "v1", "v12", "v", "va", "events", "github-app", "login", "lab-2"]
OWNERS = ["likt0r", "a", "A-b-9", "a_b", "a.b", "x" * 39, "x" * 40, "", "-", "-abc", "abc-", "9x", "o w"]
# (domain, scope) of an Allowlist entry against a Forbid (the UI leaves patterns out, ADR 0024)
SPECIFIC = [((d, s), (fd, fs)) for d in ("example.org", "a.example.org", "b.a.example.org")
            for s in ("all", "work") for fd in ("example.org", "a.example.org") for fs in ("all", "work")]


def recorded_actions():
    """The actions the package records: the command declarations that describe themselves, the
    sign-ins, the Alerts, the GitHub token service's, and the action of every activity.record()
    call in agentbox/ (found in the source: two of them are f-strings)."""
    actions = {name for name, declaration in cli.DECLARATIONS.items() if declaration.describe}
    actions |= activity.SIGN_INS | {"alert"} | {a for a, _ in activity.GITHUB.values()}
    actions |= set(activity.CLAUDE_ACTIONS.values())
    folder = os.path.join(REPO, "agentbox")
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".py"):
            continue
        with open(os.path.join(folder, name)) as f:
            tree = ast.parse(f.read())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "record" and getattr(node.func.value, "id", None) == "activity"):
                continue
            action = node.args[1]
            if isinstance(action, ast.Constant):
                actions.add(action.value)
            elif isinstance(action, ast.Attribute) and getattr(action.value, "id", None) == "activity":
                actions.add(getattr(activity, action.attr))     # a constant of activity.py (alert.paused)
            elif ast.unparse(action) == "f'maintenance.{step}'":     # a step of the Maintenance window
                actions |= {f"maintenance.{step}" for step, _, _ in maintenance.STEPS}
            else:       # build.<status> of a Build that failed or was rejected (build_record.Failed)
                assert ast.unparse(action) == "f'build.{f.status}'", ast.unparse(action)
                actions |= {"build.failed", "build.rejected"}
    return actions


# A value the words choose from (a flag, a reason, a scope, a duration, a name) is part of an
# entry's form as it is; any other only by its kind (a whole number, a decimal, a time, anything
# else: a Build id, a digest, a path, free text), so the form stays the same from run to run but
# a number that turns into text with a unit changes it.
WORDED_VALUE = re.compile(r"true|false|[a-z][a-z0-9_-]{0,40}|[0-9]+(?:min|h|d)")
KINDS = (("<int>", re.compile(r"-?[0-9]+")), ("<decimal>", re.compile(r"-?[0-9]+\.[0-9]+")),
         ("<time>", re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z")))


def kind(v):
    if isinstance(v, str) and ", " in v:          # a list (Signals, names): each of its items
        return ", ".join(kind(item) for item in v.split(", "))
    if isinstance(v, str) and WORDED_VALUE.fullmatch(v):
        return v
    return next((name for name, pattern in KINDS if isinstance(v, str) and pattern.fullmatch(v)), "*")


def form(e):
    """What the UI's words depend on: the entry's action, outcome, error code, its parameters with
    their values (kind()), and the names of its error's parameters; and what it makes stale."""
    params = e.get("params") or {}
    return (e.get("code") or e["action"], e["outcome"], e.get("error"), sorted((n, kind(v)) for n, v in params.items()),
            sorted(e.get("error_params") or {}), e.get("stale"))


def harvest(directory):
    """The journald entries the tests in HARVESTED record, each module's tests in a process of its
    own, at the same time."""
    def run(module):
        path = os.path.join(directory, f"{module}.jsonl")
        names = [f"{module}.{t}" for t in HARVESTED[module]]
        r = subprocess.run([sys.executable, "-m", "unittest", *names], cwd=TESTS, capture_output=True, text=True,
                           env={**os.environ, "AGENTBOX_TEST_HARVEST": path}, timeout=240)
        if r.returncode:
            raise AssertionError(f"{module}: the tests that record its entries failed:\n{r.stderr[-3000:]}")
        try:
            with open(path) as f:
                return [json.loads(line)["entry"] for line in f]
        except FileNotFoundError:
            return []
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        return [e for entries in pool.map(run, sorted(HARVESTED)) for e in entries]


def rules():
    """The package's verdicts on the sample values (package-rules.json)."""
    return {
        "vm_names": {n: {"valid": bool(registry.NAME.fullmatch(n)), "reserved": bool(registry.reserved(n))}
                     for n in NAMES},
        "reserved": sorted(registry.RESERVED),
        # what an Activity entry makes stale (stale.py): the UI's tests send entries as the Host does
        "stale": {"resources": sorted(stale.RESOURCES), "actions": {k: list(v) for k, v in sorted(stale.ACTIONS.items())},
                  "kinds": {k: list(v) for k, v in sorted(stale.KINDS.items())}},
        "github_owners": {o: bool(credentials.OWNER.fullmatch(o)) for o in OWNERS},
        # the entry wins over the Forbid only when it is more specific (a full tie goes to the Forbid)
        "specificity": [{"entry": {"domain": d, "scope": s}, "forbid": {"domain": fd, "scope": fs},
                         "entry_wins": list_records.specificity(False, d, s)
                         > list_records.specificity(False, fd, fs)}
                        for (d, s), (fd, fs) in SPECIFIC],
    }


class ContractTest(JournalTest):
    """The committed fixtures are what the package records and decides now."""

    def setUp(self):
        super().setUp()
        self.orca_listens()

    def commands(self):
        entries = []
        env = {"AGENTBOX_PAIR_SECONDS": "1"}
        for argv in RUNS:
            before = len(self.entries())
            self.run_agentbox(*argv, stdin="value\n", **env)
            entries += self.entries()[before:]
        return entries

    @staticmethod
    def writer(e):
        """The trusted fields journald adds for the writer that may write the entry (activity.trusted):
        a Pause by an Alert comes from root in the watcher's unit."""
        fields = writer(e.get("SYSLOG_IDENTIFIER", "agentbox-activity"), e.get("AGENTBOX_KIND"))
        return {**fields, "_SYSTEMD_UNIT": host_units.ALERT_WATCH} if e.get("AGENTBOX_KIND") == "alert" else fields

    def timeline(self, recorded):
        """The entries as `agentbox activity --json` hands them to the Control Room, one per form."""
        now = int(time.time() * 10**6)
        journal = [{**e, "__REALTIME_TIMESTAMP": str(now - i), "__CURSOR": f"c{i}", "_BOOT_ID": "b1",
                    **self.writer(e)} for i, e in enumerate(recorded)]
        journal += [{**journal_entry(ident, message, 60), "__CURSOR": f"l{i}", **fields}
                    for i, (ident, message, fields) in enumerate(LOG_LINES)]
        self.journal(journal)
        result = JournalTest.timeline(self, "--lines", "5000")
        self.assertFalse(result["truncated"])
        forms = {}
        for e in result["entries"]:
            forms.setdefault(json.dumps(form(e)), e)
        tmp = re.compile(r"/(?:var/)?tmp/[\w.-]+")
        return [json.loads(tmp.sub("/tmp/test", json.dumps({**forms[k], "actor": "test"}))) for k in sorted(forms)]

    def check(self, path, data, same):
        if os.environ.get(WRITE):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(data, f, indent=1, ensure_ascii=False, sort_keys=True)
                f.write("\n")
            return
        try:
            with open(path) as f:
                committed = json.load(f)
        except FileNotFoundError:
            self.fail(f"{os.path.relpath(path, REPO)} is missing; {HOW} writes it")
        same(committed, data)

    def test_the_committed_entries_are_the_forms_the_package_records(self):
        """Also: every action says what it makes stale (stale.py)."""
        with tempfile.TemporaryDirectory() as directory:
            recorded = self.commands() + harvest(directory)
        entries = self.timeline(recorded)
        codes = {e.get("code") for e in entries}
        self.assertEqual(recorded_actions() - codes, set(), "actions the package records without an entry here")
        self.every_action_says_what_it_makes_stale(entries)

        def same(committed, now):
            had, has = {json.dumps(form(e)) for e in committed}, {json.dumps(form(e)) for e in now}
            self.assertEqual((sorted(has - had), sorted(had - has)), ([], []),
                             f"the forms of the entries changed (new, gone); {HOW} writes the file again")
        self.check(ENTRIES, entries, same)

    def every_action_says_what_it_makes_stale(self, entries):
        """stale.py has a row for every action the package records (or its kind one for all its
        actions), none for an action it does not record, and only names of the list."""
        unnamed = sorted({e["code"] for e in entries if e["code"] not in stale.ACTIONS and e["kind"] not in stale.KINDS})
        self.assertEqual(unnamed, [], "actions without a row in agentbox/stale.py")
        self.assertEqual(sorted(set(stale.ACTIONS) - recorded_actions()), [], "rows of actions the package does not record")
        names = {n for row in (*stale.ACTIONS.values(), *stale.KINDS.values()) for n in row}
        self.assertEqual(sorted(names - stale.RESOURCES), [])
        self.assertTrue(all(isinstance(e.get("stale"), list) for e in entries))

    def test_the_committed_rules_are_the_packages(self):
        def same(committed, now):
            self.assertEqual(committed, now, f"the package's rules changed; {HOW} writes the file again")
        self.check(RULES, rules(), same)


if __name__ == "__main__":
    unittest.main()
