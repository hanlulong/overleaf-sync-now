# Operations

Day-to-day notes for keeping `overleaf-sync-now` running smoothly.

## Login

Overleaf ends a session after about 5 days without use. While you work with an agent on your papers, the tool's own checks keep it alive; after a longer break, expect one blocked edit and run `overleaf-sync-now login` again. The saved session is checked at most once a minute.

When the session has ended, the PreToolUse hook **blocks AI edits** (`exit 2`) with a "run `overleaf-sync-now login`" message, so your agent tells you instead of silently writing over a file that may be old. Reads still go through, with a warning.

## Backups and conflict copies

A refresh never overwrites a local file without keeping the old bytes:

- `<DATA_DIR>/backups/<project_id>/<timestamp>/<path>` holds the previous local version of every file a refresh rewrote. Snapshots older than 30 days are deleted on the next backup for that project.
- `<DATA_DIR>/conflicts/<project_id>/<timestamp>/<path>` holds Overleaf's version when the local one stayed in the folder, and web versions that a Dropbox save had overwritten on Overleaf. They are never deleted automatically.

Which version stays in the folder when both sides changed a file:

- **Normally** Overleaf's version is pulled and the local text goes to `backups/`. The hook says which file it was, and blocks the agent's next edit of it once, so that the two get compared.
- **On a first sync, a history rewind, or after a long gap** the whole project is compared. A local file that was changed after Overleaf last changed it is kept, because it holds edits Overleaf never received (Dropbox paused, offline edits). Overleaf's version goes to `conflicts/`.
- **A file saved here in the last 30 seconds** is never replaced. `sync --wait` waits until it is old enough.

To decide one file by hand:

```bash
overleaf-sync-now diff main.tex           # what differs; changes nothing
overleaf-sync-now sync --force main.tex   # take Overleaf's version of this file (the local one is backed up)
```

To keep the local version, look where it is. If the message says that the local file was kept, leave it: Dropbox uploads it. If the message says that the local text is saved under `backups/`, the folder already holds Overleaf's version; copy the backup back over it, which also takes the web edits out on Overleaf. `sync --force` with the project folder takes Overleaf's version of **every** file that differs.

To get text back from a backup, copy the passages you miss into the file in the project folder; Dropbox uploads it to Overleaf as usual. A whole backup copied back also undoes the web edits that the pull had brought. Overleaf's own History panel has earlier versions, too, but if the project's owner is on the free plan, it shows only the last 24 hours and labeled versions.

## Rate limiting

Overleaf rate-limits its project endpoints per account (HTTP 429). The version-match probe (`GET /project/<id>/updates`) is read-only and cheap, so it rarely triggers a limit; the heavier `GET /project/<id>/download/zip` only fires when something actually changed. The debounce (one probe per project per 30 s for reads, 3 s for writes) keeps frequency low in normal use.

- The **PreToolUse hook** lets the call through on 429 with a warning — no point blocking edits over a transient server limit. A rate-limited write is not recorded as fresh, so the next write probes again.
- The **manual `sync`** command exits 1 and prints how long to wait (from the `Retry-After` header, default 60 s). It does not retry by itself.
- If you keep hitting 429, slow down. Wait a minute or two between manual syncs.

## Upgrading

Install the release you want by tag, then re-run `install` so the skill copies and both hooks are rewritten:

```bash
uv tool install --reinstall --force --refresh \
  --from git+https://github.com/hanlulong/overleaf-sync-now@v0.6.0 overleaf-sync-now
overleaf-sync-now install
```

To move to a later release, run the same command with the new tag. If `install` changed the Codex hook entry, Codex asks you to trust it again: run `/hooks` in Codex. An unchanged entry keeps its trust. A `SKILL.md` that you had edited is copied to `<DATA_DIR>/backups/skill/` before it is replaced.

## Uninstalling

```bash
overleaf-sync-now uninstall          # removes skill copies + Claude/Codex hooks, then lists what is left
overleaf-sync-now uninstall --remove-markers   # also deletes the .overleaf-project markers it found
uv tool uninstall overleaf-sync-now  # removes the binary
rm -r ~/.overleaf-sync               # optional: saved session, login profile, backups, conflicts
                                     # (legacy installs: ~/.claude/overleaf-data)
```

`uninstall` lists what it leaves in place:

- **`.overleaf-project` markers** in the usual Dropbox locations (`~/Dropbox`, `~/Dropbox (…)`, `~/Library/CloudStorage/Dropbox*`); pass your `Apps/Overleaf` folder as an argument if Dropbox lives elsewhere.
- **Other files in the skill folders**: only our own `SKILL.md` is removed (an edited one is copied to `<DATA_DIR>/backups/skill/` first).
- **The data dir**: the saved session, the `login` browser profile, `backups/` and `conflicts/`.
- **Config backups**: the one-time `settings.json.bak-overleaf-sync-now` beside Claude Code's `settings.json`, `hooks.json.bak-<timestamp>` copies beside Codex's `hooks.json`, and a `.broken-<time>` copy of either that could not be read. They still hold the old hook entry, so restoring one brings the hook back, and they hold any API keys that were in the file; `uninstall` prints an `rm` command for each.
- **The browser `login` downloaded**, if it had to (the Playwright cache, shared with other Playwright tools).
- **The Overleaf session itself**, which stays valid on Overleaf's servers until it expires; deleting the files does not end it. On overleaf.com open Account → Account Settings → Sessions → Manage your sessions and click Clear Sessions (it ends every session except the one in the browser you click it in, which includes the tool's `login` session).

## Turning the hook off for a folder

- **A real project**: list its folder in the `OVERLEAF_SYNC_IGNORE` variable (below). The hook and `sync` then leave it alone on this computer, and an agent can overwrite newer web edits there.
- **A folder under `Apps/Overleaf/` that is not an Overleaf project**: put an empty file named `.overleaf-sync-ignore` in it. (Overleaf makes a project of every new folder there, so such a folder is better kept elsewhere.) The file goes with the folder to your other computers, so it only counts while the folder is not linked and its name matches no project. It never turns the hook off for a real project.

## Environment variables

| Variable | Value | Effect |
|---|---|---|
| `OVERLEAF_SYNC_IGNORE` | full paths of folders, separated by `:` (macOS, Linux) or `;` (Windows) | The hook and `sync` leave these folders and everything in them alone. |
| `OVERLEAF_SYNC_APPS_DIR` | one full path | The folder that holds your Overleaf projects, if the tool does not know the name of Dropbox's apps folder. |
| `OVERLEAF_SYNC_DATA_DIR` | one path | Where the session, the backups and the sync state are kept. |
| `OVERLEAF_SYNC_NONINTERACTIVE` | `1` | `setup` never asks for the cookie at a hidden prompt. |
| `CLAUDE_CONFIG_DIR`, `CODEX_HOME` | one path | See the next section. |

`~` works in the paths. For Claude Code, set a variable under `env` in `~/.claude/settings.json`:

```json
{ "env": { "OVERLEAF_SYNC_IGNORE": "~/Dropbox/Apps/Overleaf/Old paper" } }
```

For Codex CLI and for commands you type, export it in the shell that starts them (for example in `~/.zshrc`). Set `OVERLEAF_SYNC_DATA_DIR` in both places, or the hook looks for the login somewhere else.

## Claude Code or Codex configuration in another directory

`install`, `uninstall`, `status` and `doctor` follow `CLAUDE_CONFIG_DIR` (Claude Code's configuration directory, default `~/.claude`) and `CODEX_HOME` (default `~/.codex`). If you run several accounts side by side, run `install` once per directory with the variable set. `install` exits with an error, and writes nothing, when it finds neither directory.

## Multiple Overleaf accounts

The tool holds one session at a time. To switch accounts:

```bash
overleaf-sync-now login --force      # log into the other account in the window that opens
```

The saved project list is dropped when the account changes. Folders that are linked to a project of the other account stay linked, and edits there are blocked with a message that this account cannot read the project (HTTP 403) until you switch back.

Run `overleaf-sync-now status` to confirm which data dir your install uses (resolved from `$OVERLEAF_SYNC_DATA_DIR` → `~/.claude/overleaf-data/` → `~/.overleaf-sync/`, in that order; `~` works in the variable, and a relative path is taken from your home folder).

## Self-hosted Overleaf / Server Pro

Not supported out of the box. The tool hardcodes `https://www.overleaf.com`. PRs welcome to add a `--base-url` option.
