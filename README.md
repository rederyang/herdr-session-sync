# Herdr Session Sync

Keep Herdr's tab titles and expanded Agents sidebar in step with named Codex sessions. This macOS utility follows the session ID that Herdr reports and reads the matching thread in Codex's local index. It works with the standard Codex CLI and with profile launchers.

## What you see

Two sessions can have the same name even when their providers differ. The tabs keep that name exactly. The sidebar shows a short provider label on its second line.

```text
Tabs       parser tests     parser tests

Agents   ● project · parser tests
           codex · openai
         ● project · parser tests
           codex · gateway
```

- When you use `/rename` or switch to a different named session, the tab follows the name after Codex saves the change and Herdr reports the session ID. The sync interval is two seconds.
- A manual tab label is replaced by the saved session name on the next sync. Duplicate names stay identical, including across providers. Rename the Codex session to make a lasting change.
- A tab with several panes is eligible when all detected agents identify the same Codex session. Plain shells may share the tab. Ambiguous tabs, unnamed sessions and tabs without a registered ID keep their existing labels.
- Tab labels preserve Unicode and spacing. Control characters and line breaks are converted to spaces. Sidebar tokens have Herdr's 80-character limit. No prompt text is used as a title.
- Tabs keep their last saved label when a session ends or sync stops. Session names may be visible in Herdr's tab bar, saved layout and any window title configured to include the tab label.

## Install or upgrade

Requires macOS, Python 3.11+ with SQLite, Herdr and its Codex integration. Tested with Herdr 0.9.5 and Codex CLI 0.178.0. No third-party Python packages are needed.

Run these commands from the checkout. Substitute your Python executable if needed.

```sh
python3.13 -I -B session_sync.py --preview
python3.13 -I -B install.py
python3.13 -I -B session_sync.py --check
```

Preview lists proposed label changes without writing anything. The installer targets the default local Herdr session and Codex home. It backs up managed files, checks the Herdr config and migrates an existing `herdr-codex-sidebar` LaunchAgent. Re-run the installer after a code update. If loading the new service fails, the installer restores the previous files and active job.

The installer preserves explicit sidebar widths. With a standard `[ui]` section and no custom width settings, it uses 41 columns for the default and maximum. It preserves the following two-line layout for Codex.

```toml
[ui.sidebar.agents.rows_by_agent]
codex = [
  ["state_icon", "workspace", "$session_name"],
  ["agent", "$provider_short"],
]
```

The first line uses the Herdr workspace label and session name. The second uses the Herdr agent display name and `$provider_short`. This label comes from the first run of Unicode letters and digits in the provider ID. Punctuation, underscores and whitespace separate words. New providers work automatically.

The label fits within eight terminal columns, including `…` when truncated. Wide characters count as two columns. For example, `edge42-us-east` becomes `edge42`, `gateway_dev` becomes `gateway` and `longprovider` becomes `longpro…`. Change `PROVIDER_COLUMNS` in `session_sync.py` and reinstall to adjust the limit.

Providers with the same first word can share a label. The original `$provider` token, model and effort remain available as local metadata. The display label has no effect on session lookup or tab names.

## Check the service

```sh
launchctl print "gui/$(id -u)/local.herdr-session-sync"
python3.13 -I -B session_sync.py --check
python3.13 -I -B test_session_sync.py -v
```

`--check` compares current labels and metadata with the saved sessions. It reports counts without printing names. It exits with 1 if changes or conflicts remain and 2 if the local data is unavailable.

| Counter | Meaning |
| --- | --- |
| `tabs_in_sync` | Eligible tab titles matching their session names |
| `tabs_pending` | Eligible tabs awaiting a rename |
| `tabs_skipped` | Codex tabs with missing or ambiguous session information |
| `waiting` / `missing` | Codex panes lacking a session ID or a corresponding database row |
| `matched` / `in_sync` | Codex panes found in the index and panes with matching metadata |
| `conflicts` | Panes with conflicting metadata from another reporter |

After a fresh fork the ID may appear only after the first turn. A blank or unknown name is left alone. If the sidebar still has its old layout, use Herdr's Reload Config action.

## Local data and removal

The service reads `session.snapshot` from the local Herdr Unix socket and opens the highest numbered `~/.codex/state_N.sqlite` in read-only mode. Only IDs, names, providers, model names and reasoning effort are queried. It calls `tab.rename` only for changed labels and `pane.report_metadata` for changed or expiring metadata. It never sends terminal input or model requests. Its lookup is independent of the profile wrapper.

- Runtime copy lives at `~/.local/share/herdr-session-sync/session_sync.py`.
- LaunchAgent lives at `~/Library/LaunchAgents/local.herdr-session-sync.plist`.
- Managed sidebar sections live in `~/.config/herdr/config.toml`.
- Local backups live under `~/.local/state/herdr-session-sync/backups/`. With Herdr running, the installer stores the planned changes, including previous labels and IDs, in `tab-changes.json`. Keep these files private.

For isolated tests, point `HERDR_SOCKET_PATH` and `CODEX_HOME` at test data and run `session_sync.py --once` or `--watch`. Avoid simultaneous writers.

```sh
python3.13 -I -B install.py --uninstall
```

Uninstall removes the service and managed configuration sections. It leaves the last tab labels, backups and Codex history intact. Sidebar metadata expires within two minutes.
