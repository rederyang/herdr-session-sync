"""Install Herdr Session Sync or migrate the earlier Codex sidebar LaunchAgent."""

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import NamedTuple

HOME = Path.home()
DOMAIN = f"gui/{os.getuid()}"
SOURCE = Path(__file__).resolve().with_name("session_sync.py")
CONFIG = HOME / ".config/herdr/config.toml"
BACKUPS = HOME / ".local/state/herdr-session-sync/backups"
LAUNCHCTL = "/bin/launchctl"


class Service(NamedTuple):
    label: str
    plist: Path
    program: Path

    @property
    def job(self):
        return f"{DOMAIN}/{self.label}"


def service(project, script):
    label = f"local.{project}"
    return Service(label, HOME / "Library/LaunchAgents" / f"{label}.plist",
                   HOME / ".local/share" / project / script)


CURRENT = service("herdr-session-sync", "session_sync.py")
LEGACY = service("herdr-codex-sidebar", "sidebar.py")
ROWS = """
# >>> herdr-session-sync rows
[ui.sidebar.agents.rows_by_agent]
codex = [
  ["state_icon", "workspace", "$session_name"],
  ["agent", "$provider_short"],
]
# <<< herdr-session-sync rows
"""
WIDTH = """# >>> herdr-session-sync width
sidebar_width = 41
sidebar_max_width = 41
# <<< herdr-session-sync width
"""


def configure(text, remove=False):
    """Migrate exact managed snippets only. Reject edited sections instead of overwriting them."""
    previous_rows = ROWS.replace("$provider_short", "$provider")
    old_rows = previous_rows.replace("herdr-session-sync", "herdr-codex-sidebar")
    three_rows = old_rows.replace("\n]\n", '\n  ["$model", "$effort"],\n]\n')
    old_width = WIDTH.replace("herdr-session-sync", "herdr-codex-sidebar")
    for snippets in ((ROWS, previous_rows, old_rows, three_rows), (WIDTH, old_width)):
        for snippet in snippets:
            if snippet in text:
                text = text.replace(snippet, "", 1)
                break
    if re.search(r"^# (?:>>>|<<<) herdr-(?:codex-sidebar|session-sync) ", text, re.M):
        raise ValueError("Managed configuration changed. Preserve local edits before continuing.")
    if remove:
        return text
    ui = tomllib.loads(text).get("ui", {})
    if "rows_by_agent" in ui.get("sidebar", {}).get("agents", {}):
        raise ValueError("Existing rows_by_agent settings detected. Preserve local overrides first.")
    if not any(key in ui for key in ("sidebar_width", "sidebar_min_width", "sidebar_max_width")):
        section = re.search(r"(?m)^[ \t]*\[ui\][ \t]*(?:#[^\n]*)?\n", text)
        if section:
            text = text[:section.end()] + WIDTH + text[section.end():]
    return text + ROWS


def atomic(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        stage = Path(directory) / path.name
        stage.write_bytes(data)
        stage.chmod(mode)
        os.replace(stage, path)


def run(*args, **opts):
    return subprocess.run(args, check=True, timeout=15, **opts)


def validate(herdr, config):
    tomllib.loads(config.decode())
    with tempfile.TemporaryDirectory() as directory:
        trial = Path(directory) / "config.toml"
        trial.write_bytes(config)
        run(herdr, "config", "check", env=dict(os.environ, HERDR_CONFIG_PATH=str(trial)))


def launch_config():
    return plistlib.dumps({
        "Label": CURRENT.label,
        "ProgramArguments": [sys.executable, "-I", "-B", str(CURRENT.program), "--watch"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 10,
    })


def loaded(svc):
    return subprocess.run([LAUNCHCTL, "print", svc.job], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=10).returncode == 0


def stop(svc):
    if loaded(svc):
        run(LAUNCHCTL, "bootout", svc.job)
        for _ in range(50):
            if not loaded(svc):
                return
            time.sleep(0.1)
        raise RuntimeError(f"Timed out stopping {svc.label}")


def start(svc):
    run(LAUNCHCTL, "bootstrap", DOMAIN, svc.plist)
    if not loaded(svc):
        raise RuntimeError(f"Failed to load {svc.label}")


def reload_if_running(herdr):
    if CONFIG.with_name("herdr.sock").is_socket():
        run(herdr, "server", "reload-config")


def backup(previous, preview):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=BACKUPS, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    for path, data in previous.items():
        if data is not None:
            (folder / path.name).write_bytes(data)
    if preview and CONFIG.with_name("herdr.sock").is_socket():
        env = dict(os.environ, HERDR_SOCKET_PATH=str(CONFIG.with_name("herdr.sock")),
                   CODEX_HOME=str(HOME / ".codex"))
        result = run(sys.executable, "-I", "-B", SOURCE, "--preview", env=env, capture_output=True)
        changes = json.loads(result.stdout)["changes"]
        (folder / "tab-changes.json").write_text(json.dumps(changes, indent=2, ensure_ascii=False) + "\n")
        print(f"Pending tab titles: {len(changes)}")
    print(f"Backup: {folder}")


def apply(remove=False):
    herdr = shutil.which("herdr")
    if not herdr:
        raise RuntimeError("Herdr is not on PATH")
    services = (LEGACY, CURRENT)
    files = (CONFIG, *(p for svc in services for p in (svc.plist, svc.program)))
    previous = {}
    for path in files:
        if path.is_symlink():
            raise ValueError(f"Refusing to replace symlink {path}")
        previous[path] = path.read_bytes() if path.exists() else None
    active = [svc for svc in services if loaded(svc)]
    for svc in services:
        if previous[svc.plist] is not None:
            plist = plistlib.loads(previous[svc.plist])
            if plist.get("Label") != svc.label or str(svc.program) not in plist.get("ProgramArguments", []):
                raise ValueError(f"Unrecognized LaunchAgent {svc.label}. No changes made.")
        elif svc in active or previous[svc.program] is not None:
            raise ValueError(f"Unrecognized service or program for {svc.label}. No changes made.")

    original = previous[CONFIG] or b""
    new = configure(original.decode(), remove=remove).encode()
    if remove and all(previous[s.plist] is None for s in services) and new == original:
        print("Already uninstalled.")
        return
    validate(herdr, new)
    program = SOURCE.read_bytes()
    compile(program, str(SOURCE), "exec")
    config_mode = CONFIG.stat().st_mode & 0o777 if CONFIG.exists() else 0o600
    backup(previous, preview=not remove)
    for path, data in previous.items():
        if (path.read_bytes() if path.exists() else None) != data:
            raise RuntimeError(f"{path} changed during validation")
    try:
        for svc in active:
            stop(svc)
        if original != new:
            atomic(CONFIG, new, config_mode)
        for svc in services:
            if remove or svc == LEGACY:
                svc.plist.unlink(missing_ok=True)
                svc.program.unlink(missing_ok=True)
        if not remove:
            atomic(CURRENT.program, program)
            atomic(CURRENT.plist, launch_config())
            run("/usr/bin/plutil", "-lint", CURRENT.plist)
        reload_if_running(herdr)
        if not remove:
            start(CURRENT)
    except BaseException:
        if loaded(CURRENT):
            stop(CURRENT)
        for path, data in previous.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, data, config_mode if path == CONFIG else 0o600)
        for svc in active:
            if not loaded(svc):
                start(svc)
        reload_if_running(herdr)
        raise

    for svc in services:
        directory = svc.program.parent
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    if remove:
        print("Removed service and sidebar overrides. Saved tab labels and backups retained.")
    else:
        print(f"Loaded {CURRENT.job}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uninstall", action="store_true", help="Remove the service and managed TOML")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        apply(args.uninstall)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
