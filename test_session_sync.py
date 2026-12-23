"""Local tests. No real LaunchAgent, sockets, configuration or session data required."""

import json
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install
import session_sync


class FakeHerdr:
    def __init__(self):
        self.items = []
        self.updates = []
        self.renames = []
        self.labels = {}

    def add(self, sid, agent="codex", tab=None):
        tab = tab or f"w1:t{len(self.items)}"
        self.labels.setdefault(tab, str(len(self.items) + 1))
        item = {"pane_id": f"w1:p{len(self.items)}", "tab_id": tab, "agent": agent, "tokens": {}}
        if sid:
            item["agent_session"] = {"kind": "id", "agent": agent, "value": sid}
        self.items.append(item)
        return item

    def snapshot(self):
        return {"panes": self.items, "tabs": [
            {"tab_id": k, "label": v} for k, v in self.labels.items()
        ]}

    def rename(self, tab_id, title):
        self.renames.append((tab_id, title))
        self.labels[tab_id] = title

    def publish(self, pane_id, tokens):
        pane = next(p for p in self.items if p["pane_id"] == pane_id)
        for k, value in tokens.items():
            if value is None:
                pane["tokens"].pop(k, None)
            else:
                pane["tokens"][k] = value
        self.updates.append((pane_id, tokens))


class TestSync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / "state_5.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE threads(id PRIMARY KEY, name, model_provider, model, reasoning_effort)")
        self.db.executemany("INSERT INTO threads VALUES(?,?,?,?,?)", [
            ("one", "shared name", "cloud", "model-a", "high"),
            ("two", "shared name", "gateway", "model-b", "max"),
        ])
        self.db.commit()
        self.herdr = FakeHerdr()
        self.pane = self.herdr.add("one")
        self.sync = session_sync.Sync(self.herdr, self.root)

    def test_distinguish_forks_and_ignore_other_agents(self):
        fork = self.herdr.add("two")
        other = self.herdr.add("one", "claude")
        self.pane["tokens"]["elsewhere"] = "keep"
        self.assertEqual(self.sync.tick()["published"], 2)
        self.assertEqual(self.pane["tokens"]["provider"], "cloud")
        self.assertEqual(self.pane["tokens"]["elsewhere"], "keep")
        self.assertEqual(fork["tokens"]["provider"], "gateway")
        self.assertEqual(other["tokens"], {})

    def test_provider_first_word(self):
        for sep in ("-", "_", ".", "/", ":", " ", "+", "——"):
            with self.subTest(sep=sep):
                raw = f"__Edge42{sep}second{sep}third"
                tokens = session_sync.session(None, raw, None, None).tokens
                self.assertEqual(tokens["provider"], raw)
                self.assertEqual(tokens["provider_short"], "Edge42")
        for value in (None, "", "   ", "----"):
            with self.subTest(value=value):
                self.assertIsNone(session_sync.session(None, value, None, None).tokens["provider_short"])

    def test_provider_column_limit_includes_ellipsis(self):
        for value, expected in (
            ("Ab12", "Ab12"), ("abcdefgh-next", "abcdefgh"),
            ("abcdefghi", "abcdefg…"), ("e\u0301quipe.dev", "équipe"),
            ("一二三四_team", "一二三四"), ("一二三四五", "一二三…"),
            ("abcdefg世界", "abcdefg…"), ("abcde界go", "abcde界…"),
        ):
            with self.subTest(value=value):
                self.assertEqual(session_sync.provider_short(value), expected)

    def test_upgrade_existing_tokens_and_switch_provider(self):
        self.db.execute("UPDATE threads SET model_provider='api-1.region' WHERE id='one'")
        self.db.commit()
        self.pane["tokens"].update(session_name="shared name", provider="api-1.region",
                                   model="model-a", effort="high")
        self.assertEqual(self.sync.tick()["published"], 1)
        self.assertEqual(self.pane["tokens"]["provider_short"], "api")
        self.assertEqual(self.pane["tokens"]["provider"], "api-1.region")
        self.assertEqual(self.sync.tick()["published"], 0)
        self.db.execute("UPDATE threads SET model_provider='api-2.region' WHERE id='one'")
        self.db.commit()
        self.assertEqual(self.sync.tick()["published"], 1)
        self.assertEqual(self.pane["tokens"]["provider"], "api-2.region")
        self.assertEqual(self.pane["tokens"]["provider_short"], "api")
        self.assertEqual(self.herdr.labels["w1:t0"], "shared name")

    def test_same_name_on_two_tabs_no_suffix(self):
        self.herdr.add("two")
        self.herdr.add("other", "claude")
        self.assertEqual(self.sync.tick()["renamed"], 2)
        self.assertEqual(self.herdr.labels, {"w1:t0": "shared name", "w1:t1": "shared name", "w1:t2": "3"})
        self.assertEqual(self.sync.tick()["renamed"], 0)
        self.assertEqual(self.sync.tick(check=True)["tabs_in_sync"], 2)

    def test_tab_follows_rename_manual_edit_and_session_change(self):
        self.sync.tick()
        self.herdr.labels["w1:t0"] = "manual"
        self.sync.tick()
        self.assertEqual(self.herdr.labels["w1:t0"], "shared name")
        title = "项目  测试 🐢 " + "长" * 100
        self.db.execute("UPDATE threads SET name=? WHERE id='one'", (title,))
        self.db.commit()
        self.sync.tick()
        self.assertEqual(self.herdr.labels["w1:t0"], title)
        self.assertEqual(len(self.pane["tokens"]["session_name"]), 80)
        self.pane["agent_session"]["value"] = "two"
        self.sync.tick()
        self.assertEqual(self.herdr.labels["w1:t0"], "shared name")

    def test_skip_mixed_agents_and_multiple_sessions(self):
        other = self.herdr.add("two", tab="w1:t0")
        self.assertEqual(self.sync.tick()["tabs_skipped"], 1)
        self.assertEqual(self.herdr.renames, [])
        other["agent_session"]["value"] = "one"
        other["agent"] = "claude"
        self.assertEqual(self.sync.tick()["tabs_skipped"], 1)
        other["agent"] = "codex"
        other.pop("agent_session")
        self.assertEqual(self.sync.tick()["tabs_skipped"], 1)
        self.assertFalse(self.herdr.renames)
        other["agent"] = None
        self.assertEqual(self.sync.tick()["renamed"], 1)

    def test_unnamed_or_missing_session_leaves_label_alone(self):
        self.db.execute("UPDATE threads SET name=NULL WHERE id='one'")
        self.db.commit()
        self.herdr.add(None)
        self.herdr.add("missing")
        self.assertEqual(self.sync.tick()["tabs_skipped"], 3)
        self.assertFalse(self.herdr.renames)

    def test_preview_does_not_mutate_sidebar_or_titles(self):
        plan = self.sync.tick(preview=True)
        self.assertEqual(plan["changes"], [
            dict(tab="w1:t0", session="one", before="1", after="shared name")
        ])
        self.assertEqual(self.sync.tick(check=True)["tabs_pending"], 1)
        self.assertFalse(self.herdr.updates or self.herdr.renames)

    def test_no_rename_if_agent_moved_between_snapshots(self):
        snapshot = self.herdr.snapshot

        def later():
            self.pane["tab_id"] = "w1:t9"
            return snapshot()

        calls = iter([snapshot, later])
        with patch.object(self.herdr, "snapshot", side_effect=lambda: next(calls)()):
            self.assertEqual(self.sync.tick()["renamed"], 0)
        self.assertFalse(self.herdr.renames)

    def test_failed_rename_does_not_block_other_tab(self):
        self.herdr.add("two")
        with patch.object(self.herdr, "rename", side_effect=[session_sync.Unavailable(), None]):
            status = self.sync.tick()
            self.assertEqual(status["renamed"], 1)
            self.assertEqual(status["tabs_pending"], 1)

    def test_no_idle_rewrites_and_refresh_ttl(self):
        with patch.object(session_sync.time, "monotonic", side_effect=[0, 1, session_sync.REFRESH_SECONDS + 1]):
            self.assertEqual(self.sync.tick()["published"], 1)
            self.assertEqual(self.sync.tick()["published"], 0)
            self.assertEqual(self.sync.tick()["published"], 1)
        self.assertLess(session_sync.REFRESH_SECONDS * 1000, session_sync.TTL_MS)
        self.pane["tokens"].clear()
        self.assertEqual(self.sync.tick()["published"], 1)

    def test_rename_model_and_effort_change(self):
        self.sync.tick()
        self.db.execute("UPDATE threads SET name='新名称', model='model-c', reasoning_effort='low' WHERE id='one'")
        self.db.commit()
        self.sync.tick()
        self.assertEqual(self.pane["tokens"], dict(session_name="新名称", provider="cloud",
                                                  provider_short="cloud", model="model-c", effort="low"))

    def test_unbound_and_reused_pane(self):
        self.sync.tick()
        self.pane.pop("agent_session")
        self.assertEqual(self.sync.tick()["waiting"], 1)
        self.assertFalse(self.pane["tokens"])
        self.pane["agent_session"] = {"kind": "id", "agent": "codex", "value": "two"}
        self.sync.tick()
        self.assertEqual(self.pane["tokens"]["provider"], "gateway")
        self.pane["agent"] = "claude"
        self.sync.tick()
        self.assertFalse(self.pane["tokens"])

    def test_missing_session_and_missing_fields(self):
        self.sync.tick()
        self.db.execute("UPDATE threads SET name=NULL, reasoning_effort=NULL WHERE id='one'")
        self.db.commit()
        self.sync.tick()
        self.assertEqual(self.pane["tokens"], {"provider": "cloud", "provider_short": "cloud",
                                               "model": "model-a"})
        self.pane["agent_session"]["value"] = "unknown"
        self.assertEqual(self.sync.tick()["missing"], 1)
        self.assertFalse(self.pane["tokens"])

    def test_never_overwrite_conflicting_token(self):
        self.pane["tokens"]["model"] = "another-reporter"
        self.assertEqual(self.sync.tick()["conflicts"], 1)
        self.assertFalse(self.herdr.updates)

    def test_read_only_check(self):
        index = self.root / "state_5.sqlite"
        before = index.read_bytes()
        self.assertEqual(self.sync.tick(check=True)["in_sync"], 0)
        self.assertFalse(self.herdr.updates)
        self.sync.tick()
        self.assertEqual(self.sync.tick(check=True)["in_sync"], 1)
        self.assertEqual(before, index.read_bytes())

    def test_display_text_and_index_versions(self):
        self.assertEqual(session_sync.clean(" 你好\n\t 世界\x1b"), "你好 世界")
        self.assertEqual(len(session_sync.clean("字" * 120)), 80)
        (self.root / "state_10.sqlite").touch()
        self.assertEqual(session_sync.index_path(self.root).name, "state_10.sqlite")

    def test_wire_format(self):
        with patch.object(session_sync.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            reader = sock.makefile.return_value.__enter__.return_value
            reader.readline.return_value = json.dumps({"id": session_sync.SOURCE, "result": {}}).encode()
            session_sync.Herdr(self.root / "fake.sock").publish("w1:p2", {"provider": "test"})
            message = json.loads(sock.sendall.call_args.args[0])
            self.assertEqual(message["method"], "pane.report_metadata")
            self.assertEqual(set(message["params"]), {"source", "pane_id", "ttl_ms", "tokens"})
            name = 'Demo "日本語" $(test)'
            session_sync.Herdr(self.root / "fake.sock").rename("w1:t2", name)
            message = json.loads(sock.sendall.call_args.args[0])
            self.assertEqual(message["method"], "tab.rename")
            self.assertEqual(message["params"], dict(tab_id="w1:t2", label=name))
            reader.readline.return_value = b'{"error":{"code":"not_found"}}'
            with self.assertRaises(session_sync.Unavailable):
                session_sync.Herdr(self.root / "fake.sock").snapshot()


class TestInstall(unittest.TestCase):
    original = 'onboarding = false\n[ui]\nagent_panel_sort = "spaces"\n\n[theme]\nname = "test"\n'

    def test_exact_layout_and_reversible_configuration(self):
        new = install.configure(self.original)
        self.assertEqual(install.configure(new), new)
        self.assertEqual(install.configure(new, remove=True), self.original)
        ui = tomllib.loads(new)["ui"]
        self.assertEqual(ui["sidebar"]["agents"]["rows_by_agent"]["codex"], [
            ["state_icon", "workspace", "$session_name"],
            ["agent", "$provider_short"],
        ])
        self.assertEqual(ui["agent_panel_sort"], "spaces")
        self.assertEqual(tomllib.loads(new)["theme"]["name"], "test")

    def test_three_row_upgrade_and_removal(self):
        new = install.configure(self.original)
        previous = new.replace("$provider_short", "$provider")
        self.assertEqual(install.configure(previous), new)
        self.assertEqual(install.configure(previous, remove=True), self.original)
        old_two = previous.replace("herdr-session-sync", "herdr-codex-sidebar")
        self.assertEqual(install.configure(old_two), new)
        self.assertEqual(install.configure(old_two, remove=True), self.original)
        old = old_two.replace('  ["agent", "$provider"],\n',
                          '  ["agent", "$provider"],\n  ["$model", "$effort"],\n')
        self.assertNotEqual(old, new)
        self.assertEqual(install.configure(old), new)
        self.assertEqual(install.configure(old, remove=True), self.original)

    def test_existing_settings(self):
        cfg = "[ui]\nsidebar_width = 28\n"
        self.assertTrue(install.configure(cfg).startswith(cfg))
        with self.assertRaises(ValueError):
            install.configure(cfg + "[ui.sidebar.agents.rows_by_agent]\ncodex = [['agent']]\n")
        with self.assertRaises(ValueError):
            install.configure(install.configure(cfg).replace("$provider", "$custom"), remove=True)

    def test_launch_agent(self):
        job = plistlib.loads(install.launch_config())
        self.assertTrue(job["KeepAlive"])
        self.assertEqual(job["ProgramArguments"][-2:], [str(install.CURRENT.program), "--watch"])

    def _migration(self, fail_start):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.toml"
            original = install.configure(self.original).replace("$provider_short", "$provider")
            original = original.replace("herdr-session-sync", "herdr-codex-sidebar")
            config.write_text(original)
            with patch.object(install, "HOME", root):
                old = install.service("herdr-codex-sidebar", "sidebar.py")
                new = install.service("herdr-session-sync", "session_sync.py")
            old.program.parent.mkdir(parents=True)
            old.plist.parent.mkdir(parents=True)
            old.program.write_text("previous version")
            old.plist.write_bytes(plistlib.dumps({"Label": old.label, "ProgramArguments": [str(old.program)]}))
            jobs = {old.job}

            def fake_run(*args, **kwargs):
                if "bootout" in args:
                    jobs.remove(args[-1])
                if "bootstrap" in args:
                    self.assertFalse(jobs)
                    if fail_start and args[-1] == new.plist:
                        raise subprocess.CalledProcessError(1, args)
                    jobs.add(new.job if args[-1] == new.plist else old.job)

            with patch("builtins.print"), patch.multiple(install, CONFIG=config, CURRENT=new, LEGACY=old, BACKUPS=root / "backups"), \
                 patch.object(install, "loaded", side_effect=lambda svc: svc.job in jobs), \
                 patch.object(install, "run", side_effect=fake_run), \
                 patch.object(install.shutil, "which", return_value="/fake/herdr"):
                if fail_start:
                    with self.assertRaises(subprocess.CalledProcessError):
                        install.apply()
                    self.assertEqual(jobs, {old.job})
                    self.assertEqual(config.read_text(), original)
                    self.assertTrue(old.plist.exists())
                    self.assertEqual(old.program.read_text(), "previous version")
                    self.assertFalse(new.plist.exists() or new.program.exists())
                else:
                    install.apply()
                    self.assertEqual(jobs, {new.job})
                    self.assertEqual(config.read_text(), install.configure(self.original))
                    self.assertFalse(old.plist.exists() or old.program.exists())
                    self.assertEqual(new.program.read_bytes(), install.SOURCE.read_bytes())
                    self.assertEqual(next((root / "backups").glob("*/sidebar.py")).read_text(), "previous version")
                    install.apply()
                    self.assertEqual(jobs, {new.job})
                    install.apply(remove=True)
                    self.assertFalse(jobs)
                    self.assertFalse(new.plist.exists() or new.program.exists())
                    self.assertEqual(config.read_text(), self.original)

    def test_migrate_update_and_uninstall(self):
        self._migration(False)

    def test_migration_rolls_back_if_launch_fails(self):
        self._migration(True)


if __name__ == "__main__":
    unittest.main()
