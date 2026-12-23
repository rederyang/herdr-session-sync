"""Install or remove the per-user macOS Herdr sidebar service."""

import argparse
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

LABEL = "local.herdr-codex-sidebar"
DOMAIN = f"gui/{os.getuid()}"
JOB = f"{DOMAIN}/{LABEL}"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
SOURCE = Path(__file__).resolve().with_name("sidebar.py")
PROGRAM = Path.home() / ".local/share/herdr-codex-sidebar/sidebar.py"
CONFIG = Path.home() / ".config/herdr/config.toml"
LAUNCHCTL = "/bin/launchctl"
ROWS = """
# >>> herdr-codex-sidebar rows
[ui.sidebar.agents.rows_by_agent]
codex = [
  ["state_icon", "workspace", "$session_name"],
  ["agent", "$provider"],
]
# <<< herdr-codex-sidebar rows
"""
# Accept the exact three-row layout from earlier installations on update or removal.
LEGACY_ROWS = ROWS.replace("\n]\n", '\n  ["$model", "$effort"],\n]\n')
WIDTH = """# >>> herdr-codex-sidebar width
sidebar_width = 41
sidebar_max_width = 41
# <<< herdr-codex-sidebar width
"""


def configure(text, remove=False):
    """Manage only our own snippets. Keep unrelated TOML and comments verbatim."""
    rows = LEGACY_ROWS if LEGACY_ROWS in text else ROWS
    base = text.replace(rows, "", 1).replace(WIDTH, "", 1)
    if re.search(r"^# (?:>>>|<<<) herdr-codex-sidebar ", base, re.M):
        raise ValueError("Managed configuration changed. Preserve local edits before continuing.")
    if remove:
        return base
    ui = tomllib.loads(base).get("ui", {})
    overrides = ui.get("sidebar", {}).get("agents", {})
    if "rows_by_agent" in overrides:
        raise ValueError("Existing rows_by_agent settings detected. Merge the Codex rows manually.")
    # Keep manual width settings. Otherwise allow a 36-column label plus gutter and scrollbar.
    if not any(key in ui for key in ("sidebar_width", "sidebar_min_width", "sidebar_max_width")):
        section = re.search(r"(?m)^[ \t]*\[ui\][ \t]*(?:#[^\n]*)?\n", base)
        if section:
            base = base[:section.end()] + WIDTH + base[section.end():]
    return base + ROWS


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
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-I", "-B", str(PROGRAM), "--watch"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 10,
    })


def loaded():
    return subprocess.run([LAUNCHCTL, "print", JOB], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=10).returncode == 0


def stop():
    if loaded():
        run(LAUNCHCTL, "bootout", JOB)
        for _ in range(50):
            if not loaded():
                return
            time.sleep(0.1)
        raise RuntimeError("The previous LaunchAgent is still stopping")


def reload_if_running(herdr):
    if CONFIG.with_name("herdr.sock").is_socket():
        run(herdr, "server", "reload-config")


def apply(remove=False):
    herdr = shutil.which("herdr")
    if not herdr:
        raise RuntimeError("Herdr is not on PATH")
    for path in (CONFIG, PLIST, PROGRAM):
        if path.is_symlink():
            raise ValueError(f"Refusing to replace symlink {path}")
    previous = {path: path.read_bytes() if path.exists() else None for path in (CONFIG, PLIST, PROGRAM)}
    active = loaded()
    if previous[PLIST] is not None:
        plist = plistlib.loads(previous[PLIST])
        if plist.get("Label") != LABEL or str(PROGRAM) not in plist.get("ProgramArguments", []):
            raise ValueError("Unrecognized LaunchAgent. No changes made.")
    elif active or previous[PROGRAM] is not None:
        raise ValueError("Unrecognized service or program. No changes made.")

    original = previous[CONFIG] or b""
    new = configure(original.decode(), remove=remove).encode()
    if remove and previous[PLIST] is None and new == original:
        print("Already uninstalled.")
        return
    validate(herdr, new)
    program = SOURCE.read_bytes()
    compile(program, str(SOURCE), "exec")
    config_mode = CONFIG.stat().st_mode & 0o777 if CONFIG.exists() else 0o600
    if original != new and previous[CONFIG] is not None:
        backup = CONFIG.with_name("config.toml.before-codex-sidebar-" + time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}")
        with backup.open("xb") as file:
            file.write(original)
        print(f"Backup: {backup}")
    if (CONFIG.read_bytes() if CONFIG.exists() else None) != previous[CONFIG]:
        raise RuntimeError("Herdr configuration changed during validation")
    try:
        stop()
        if original != new:
            atomic(CONFIG, new, config_mode)
        if remove:
            PLIST.unlink(missing_ok=True)
            PROGRAM.unlink(missing_ok=True)
        else:
            atomic(PROGRAM, program)
            atomic(PLIST, launch_config())
            run("/usr/bin/plutil", "-lint", PLIST)
            run(LAUNCHCTL, "bootstrap", DOMAIN, PLIST)
            if not loaded():
                raise RuntimeError("LaunchAgent did not load")
        reload_if_running(herdr)
    except BaseException:
        stop()
        for path, data in previous.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, data, config_mode if path == CONFIG else 0o600)
        if active:
            run(LAUNCHCTL, "bootstrap", DOMAIN, PLIST)
        reload_if_running(herdr)
        raise
    if remove:
        if PROGRAM.parent.is_dir() and not any(PROGRAM.parent.iterdir()):
            PROGRAM.parent.rmdir()
        print("Removed service and sidebar overrides. Backups retained.")
    else:
        print(f"Loaded {JOB}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uninstall", action="store_true", help="Remove the service and managed TOML")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        apply(args.uninstall)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
