# herdr-codex-sidebar

Show the Codex session name and provider in two rows in Herdr's expanded Agents sidebar on macOS. Runs independently of the Codex launcher and uses Herdr's existing Codex session integration.

```text
● rec · example-session
  codex · openai
```

The first row uses the Herdr workspace label. The second retains Herdr's agent display name, including any manual rename. The provider is the actual provider ID. Several profiles may share it.

## Setup

Requires Herdr (tested with 0.9.5), its Codex integration, Codex's local thread index (tested with CLI 0.178.0), and Python 3.11+ with SQLite. No third-party Python packages are required.

From this directory, run the installer to install or update.

```sh
python3.13 -I -B install.py
```

The installer validates a temporary copy of the Herdr configuration, backs up the original beside it before changes, installs the script and loads a per-user LaunchAgent. It reloads a running local Herdr server. If an attached client still shows the previous layout, use Herdr's Reload Config action. The default shortcut is the Herdr prefix followed by Shift+R.

The installer targets the default local Herdr session and Codex home. It preserves existing width settings. With a standard `[ui]` section and no explicit widths, it sets the default and maximum width to 41 columns to fit long labels. Width applies to the full sidebar. The row override applies only to Codex.

```toml
[ui.sidebar.agents.rows_by_agent]
codex = [
  ["state_icon", "workspace", "$session_name"],
  ["agent", "$provider"],
]
```

## Verify

```sh
python3.13 -I -B sidebar.py --check
launchctl print "gui/$(id -u)/local.herdr-codex-sidebar"
python3.13 -I -B test_sidebar.py -v
```

`--check` reads the local API and reports counts. `waiting` is the number of Codex panes without a session ID. `missing` counts IDs absent from the index. `matched` counts existing thread rows, `complete` counts those with all four values and `in_sync` counts matches between saved and reported values. Missing fields are omitted. Other reporters using the same four names may cause conflicts.

## Data and lifecycle

- Every two seconds the process reads Herdr's local Unix socket and looks up active Codex thread IDs in the highest numbered `~/.codex/state_N.sqlite` in read-only mode.
- The SQLite query selects the ID, session name, provider, model and reasoning effort. The last two remain available as local metadata and are hidden in the two-row layout. The service never uses directory, title, prompt text or profile matching to guess a session. No external requests, terminal input or session modifications are needed.
- Changes appear after Codex saves the metadata. Blank names stay blank. Reused panes are cleared when their binding disappears. Reports refresh every 40 seconds and expire after 120 seconds if the process stops.
- Runtime files are `~/.local/share/herdr-codex-sidebar/sidebar.py` and `~/Library/LaunchAgents/local.herdr-codex-sidebar.plist`. Herdr configuration lives at `~/.config/herdr/config.toml`. The installer leaves backups named `config.toml.before-codex-sidebar-*`.
- The standalone script also supports `--once` and `--watch`. Avoid running a second writer while the LaunchAgent is active. For isolated tests, set `HERDR_SOCKET_PATH` and `CODEX_HOME` when running the script directly.

## Remove

```sh
python3.13 -I -B install.py --uninstall
```

This unloads the LaunchAgent, removes its files and removes the managed blocks from Herdr's config. Backups, sessions and unrelated configuration remain in place. If a managed block was edited, review that edit before uninstalling.
