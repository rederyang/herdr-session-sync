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
import sidebar


class FakeHerdr:
    def __init__(self):
        self.items = []
        self.updates = []

    def add(self, sid, agent="codex"):
        item = {"pane_id": f"w1:p{len(self.items)}", "agent": agent, "tokens": {}}
        if sid:
            item["agent_session"] = {"kind": "id", "agent": agent, "value": sid}
        self.items.append(item)
        return item

    def panes(self):
        return self.items

    def publish(self, pane_id, tokens):
        pane = next(p for p in self.items if p["pane_id"] == pane_id)
        for k, value in tokens.items():
            if value is None:
                pane["tokens"].pop(k, None)
            else:
                pane["tokens"][k] = value
        self.updates.append((pane_id, tokens))


class TestSidebar(unittest.TestCase):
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
        self.sync = sidebar.Sync(self.herdr, self.root)

    def test_distinguish_forks_and_ignore_other_agents(self):
        fork = self.herdr.add("two")
        other = self.herdr.add("one", "claude")
        self.pane["tokens"]["elsewhere"] = "keep"
        self.assertEqual(self.sync.tick()["published"], 2)
        self.assertEqual(self.pane["tokens"]["provider"], "cloud")
        self.assertEqual(self.pane["tokens"]["elsewhere"], "keep")
        self.assertEqual(fork["tokens"]["provider"], "gateway")
        self.assertEqual(other["tokens"], {})

    def test_no_idle_rewrites_and_refresh_ttl(self):
        with patch.object(sidebar.time, "monotonic", side_effect=[0, 1, sidebar.REFRESH_SECONDS + 1]):
            self.assertEqual(self.sync.tick()["published"], 1)
            self.assertEqual(self.sync.tick()["published"], 0)
            self.assertEqual(self.sync.tick()["published"], 1)
        self.assertLess(sidebar.REFRESH_SECONDS * 1000, sidebar.TTL_MS)
        self.pane["tokens"].clear()
        self.assertEqual(self.sync.tick()["published"], 1)

    def test_rename_model_and_effort_change(self):
        self.sync.tick()
        self.db.execute("UPDATE threads SET name='新名称', model='model-c', reasoning_effort='low' WHERE id='one'")
        self.db.commit()
        self.sync.tick()
        self.assertEqual(self.pane["tokens"], dict(session_name="新名称", provider="cloud",
                                                  model="model-c", effort="low"))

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
        self.assertEqual(self.pane["tokens"], {"provider": "cloud", "model": "model-a"})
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
        self.assertEqual(sidebar.clean(" 你好\n\t 世界\x1b"), "你好 世界")
        self.assertEqual(len(sidebar.clean("字" * 120)), 80)
        (self.root / "state_10.sqlite").touch()
        self.assertEqual(sidebar.index_path(self.root).name, "state_10.sqlite")

    def test_wire_format(self):
        with patch.object(sidebar.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            reader = sock.makefile.return_value.__enter__.return_value
            reader.readline.return_value = json.dumps({"id": sidebar.SOURCE, "result": {}}).encode()
            sidebar.Herdr(self.root / "fake.sock").publish("w1:p2", {"provider": "test"})
            message = json.loads(sock.sendall.call_args.args[0])
            self.assertEqual(message["method"], "pane.report_metadata")
            self.assertEqual(set(message["params"]), {"source", "pane_id", "ttl_ms", "tokens"})
            reader.readline.return_value = b'{"error":{"code":"not_found"}}'
            with self.assertRaises(sidebar.Unavailable):
                sidebar.Herdr(self.root / "fake.sock").panes()


class TestInstall(unittest.TestCase):
    original = 'onboarding = false\n[ui]\nagent_panel_sort = "spaces"\n\n[theme]\nname = "test"\n'

    def test_exact_layout_and_reversible_configuration(self):
        new = install.configure(self.original)
        self.assertEqual(install.configure(new), new)
        self.assertEqual(install.configure(new, remove=True), self.original)
        ui = tomllib.loads(new)["ui"]
        self.assertEqual(ui["sidebar"]["agents"]["rows_by_agent"]["codex"], [
            ["state_icon", "workspace", "$session_name"],
            ["agent", "$provider"],
        ])
        self.assertEqual(ui["agent_panel_sort"], "spaces")
        self.assertEqual(tomllib.loads(new)["theme"]["name"], "test")

    def test_three_row_upgrade_and_removal(self):
        new = install.configure(self.original)
        old = new.replace('  ["agent", "$provider"],\n',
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
        self.assertEqual(job["ProgramArguments"][-2:], [str(install.PROGRAM), "--watch"])

    def test_install_rolls_back_if_launch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.toml"
            config.write_text(self.original)
            def fake_run(*args, **kwargs):
                if "bootstrap" in args:
                    raise subprocess.CalledProcessError(1, args)
            with patch.multiple(install, CONFIG=config, PLIST=root / "job.plist",
                                PROGRAM=root / "service/sidebar.py"), \
                 patch.object(install, "loaded", return_value=False), \
                 patch.object(install, "run", side_effect=fake_run), \
                 patch.object(install.shutil, "which", return_value="/fake/herdr"):
                with self.assertRaises(subprocess.CalledProcessError):
                    install.apply()
                self.assertEqual(config.read_text(), self.original)
                self.assertFalse(install.PLIST.exists())
                self.assertFalse(install.PROGRAM.exists())


if __name__ == "__main__":
    unittest.main()
