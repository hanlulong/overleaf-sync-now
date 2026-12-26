# overleaf-sync-now

> **Stops Claude Code and Codex CLI from overwriting newer Overleaf web edits with an old local Dropbox copy.**

[![CI](https://github.com/hanlulong/overleaf-sync-now/actions/workflows/ci.yml/badge.svg)](https://github.com/hanlulong/overleaf-sync-now/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)
[![Install: uv](https://img.shields.io/badge/install-uv-orange.svg)](https://github.com/astral-sh/uv)

You or a co-author edits the paper on overleaf.com. That edit reaches your Dropbox folder only minutes later, often after 10–20 minutes (what we see; Overleaf gives no figure). If Claude Code or Codex CLI works on the local `.tex` file in the meantime, it edits an old copy, and saving it replaces the newer text on Overleaf. The tool call reports success, and nothing warns you.

`overleaf-sync-now` asks Overleaf before the agent reads or edits a LaTeX file in a Dropbox-synced Overleaf folder, and pulls in what changed first.

- **It runs by itself**, as a hook in Claude Code and Codex CLI, with an agent skill and a small command-line tool. A check takes about a second, a pull 5–10 seconds.
- **It keeps both versions.** A local file is backed up before a pull replaces it. The agent's edit is blocked when the file has just changed on the web, when both sides changed it, or when it is not clear which Overleaf project the folder is. If a Dropbox save has already overwritten a web edit, the tool usually finds it in the project's history, saves the web version and tells you.
- **Your Dropbox setup stays as it is**, and so does the sync between your devices.

### Is this for you?

- ✅ You write papers in Overleaf with **Dropbox sync** enabled (`Dropbox/Apps/Overleaf/<project>/`). Dropbox sync is a premium Overleaf feature: an individual or group subscription, or an institution in Overleaf Commons.
- ✅ You edit `.tex` files locally with **Claude Code** or **Codex CLI**
- ✅ You or your co-authors also edit on **overleaf.com**, or co-authors save through their own Dropbox

If nobody else edits the paper and you never edit it on overleaf.com, your local copy is never old and you don't need this.

**Or Overleaf's own MCP server?** Since December 2026 Overleaf has an [official MCP server](https://docs.overleaf.com/integrations-and-add-ons/overleaf-mcp) that lets Claude, Claude Code, ChatGPT and Codex edit a project directly on overleaf.com. It avoids stale copies altogether, so use it if it covers you. As of 25 December 2026 it covers projects you own, on an individual paid plan, and Overleaf is still rolling it out, so you may not have it yet. This tool is for the rest: projects somebody else owns, group and Commons plans, and work that needs the files on your disk (compiling, scripts, figures, git). Don't let an agent edit the same file through both routes in one task.

---

## Install

**Prerequisites**

- **git**, because the install command fetches the tool from GitHub. macOS: run `xcode-select --install` (or `brew install git`); on a fresh Mac, `git` is only a stub that offers to install the Command Line Tools. Windows: `winget install Git.Git`. Linux: your package manager's `git`.
- The **Dropbox desktop app**, with Overleaf's Dropbox sync turned on for your account.
- **uv**, which installs the tool. You don't have to get it yourself: both ways below do that.

In Claude Code or Codex CLI, paste this prompt:

```text
Install overleaf-sync-now v0.7.0 with `uv tool install --from git+https://github.com/hanlulong/overleaf-sync-now@v0.7.0 overleaf-sync-now` (install uv first from https://docs.astral.sh/uv/ if `uv` is missing), then run `overleaf-sync-now install`.
```

The agent installs everything and runs setup. **Restart the agent afterward** (`/exit` then `claude` in Claude Code; equivalent in Codex). Claude Code usually picks up the hook without that; `/hooks` shows whether it did. In **Codex CLI**, also run `/hooks` once and trust the `overleaf-sync-now` hook: Codex skips new hooks until you do. Use Codex 0.166 or later (0.174 or later on Windows): older versions tell the hook the wrong folder, or don't pass on its "block" answer.

If install ends with **AUTH NOT YET CAPTURED**, run `overleaf-sync-now login` yourself in a terminal and log into Overleaf in the browser window that opens. Expect this on Windows with Chrome 127 or later and on macOS with Safari, where reading the browser's own cookies doesn't work ([details](docs/authentication.md)).

- If the terminal says `command not found`, open a new window; if that does not help, run `~/.local/bin/overleaf-sync-now login` (Windows PowerShell: `& "$env:USERPROFILE\.local\bin\overleaf-sync-now.exe" login`).
- The window is your installed Chrome or Edge; without them the tool downloads Chromium, about 300 MB.
- Overleaf ends a session after about 5 days without use. The agent's next edit is then blocked until you run `login` again.
- The login is stored on your computer and sent only to overleaf.com ([SECURITY.md](SECURITY.md)). Never paste your Overleaf cookie into an AI chat.

*macOS may ask for your login keychain password so that `security` can read "Chrome Safe Storage" (or another browser's key): `install` and some other commands of this tool look for an existing Overleaf login in your browsers. Choose **Allow** to use that login, or **Deny** and run `overleaf-sync-now login` instead. Avoid **Always Allow**: any program that runs `security` could then read that key without a prompt. The hook itself never touches the keychain ([details](docs/authentication.md#the-macos-keychain-prompt)).*

<details>
<summary><b>Manual install</b> (no AI agent)</summary>

**macOS / Linux:**
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh && \
  export PATH="$HOME/.local/bin:$PATH" && \
  uv tool install --from git+https://github.com/hanlulong/overleaf-sync-now@v0.7.0 overleaf-sync-now && \
  overleaf-sync-now install
```

If uv says `~/.local/bin` is not on your PATH, run `uv tool update-shell` and open a new terminal. The hooks still work either way: `install` writes the CLI's full path into them.

**Windows (PowerShell):**
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
uv tool install --from git+https://github.com/hanlulong/overleaf-sync-now@v0.7.0 overleaf-sync-now
overleaf-sync-now install
```

</details>

**Upgrading:** use the command in [docs/operations.md](docs/operations.md#upgrading), then re-run `overleaf-sync-now install`, which brings the hooks and the skill up to date. After an upgrade from 0.5, the first check of each project compares every file once, so it takes as long as a first sync. In Codex, run `/hooks` and trust the entry if it asks. Until you re-run install, `overleaf-sync-now status` shows `Install: NEEDS ATTENTION`.

**Removing:** run `overleaf-sync-now uninstall`, which takes out the hooks and the skill, and only then `uv tool uninstall overleaf-sync-now` ([details](docs/operations.md#uninstalling)).

### Verify

After the restart, ask the agent to read a `.tex` file in one of your Overleaf folders. Then, in a terminal:

```bash
cd ~/Dropbox/Apps/Overleaf/"<project>"   # macOS with a newer Dropbox: ~/Library/CloudStorage/Dropbox/Apps/Overleaf/"<project>"
overleaf-sync-now status   # login, linked project, last sync
```

`Last sync: 5s ago` means the hook ran; it says nothing in the chat when nothing changed on the web. If `Cookie auth` is not `OK`, run `overleaf-sync-now login` first. If it is `OK` and `Last sync` is still `never` right after the agent has read a file, the hook did not run: restart the agent, and in Codex check `/hooks`. (`overleaf-sync-now sync` also resets this line, so look before you run it.)

---

## How it works

| Sync direction | Overleaf + Dropbox alone | With `overleaf-sync-now` |
|---|---|---|
| Local edit → Overleaf | a few seconds | a few seconds *(unchanged)* |
| **Overleaf web edit → local file** | **minutes, often 10–20** | **checked before each agent call: about 1 s, or 5–10 s if something has to be pulled** |
| The agent works on an old copy | yes, often | no, except offline and in the cases under [Known limitations](#known-limitations) |

<p align="center">
  <img src="docs/workflow.svg" alt="Workflow: AI agent edit triggers PreToolUse hook, which probes Overleaf's version history (/updates), and only when web-side edits exist does it download the zip and extract changed files. Then the AI edits the fresh local file." width="100%">
</p>

1. **The hook** runs before every Claude Code `Read` / `Edit` / `Write` / `Grep` / `Bash` / `PowerShell` call and every Codex CLI `apply_patch` / `Bash` call that touches a `.tex` / `.bib` / `.cls` / `.sty` / `.bst` file. In shell commands and Codex patches the tool looks for the files they read or change. Other files (`.Rnw`, `.tikz`, `.md`, figures) are not checked before an edit, and an overwritten web edit to one of them is not reported.
2. **It finds the project.** `…/Apps/Overleaf/<name>/` is matched to the Overleaf project of that name, without trashed and archived ones, and remembered in a small `.overleaf-project` file in the folder. If two projects share the name, it links the one whose recent Dropbox saves match the files here; if that does not settle it, it lists them and asks. A copied or renamed project folder is matched by its own name, not to the original. `overleaf-sync-now link <id>` sets the link by hand.
3. **It asks Overleaf what changed** (`GET /project/<id>/updates`, the history behind Overleaf's own History panel). Nothing new, or only your own saves coming back through Dropbox: done, no download. A change made on the web, or by a co-author through their Dropbox: the project zip is downloaded once and only the changed files are written. A file that somebody is typing in on overleaf.com right now is left for later, unless the agent reads or edits that very file: the pulled copy goes back to Overleaf through Dropbox and would undo what is typed in the meantime. `sync` by hand does not wait like this, and neither does a check that compares the whole project (a first sync, the first check after an upgrade, a long gap). So don't run `sync` while somebody is typing on overleaf.com.
4. **It keeps your local edits.** A file saved here in the last 30 seconds is not touched. A file that only you changed is left alone. If both sides changed a file, Overleaf's version is pulled, the local one goes to the backups, and the agent is told to compare them. On a first sync, after a long gap (the whole project is compared then), or when the other change came through a co-author's Dropbox, a local file that is newer than Overleaf's last change to it is kept instead, and Overleaf's version is saved under `conflicts/` (see below).
5. **It blocks an edit that would destroy text** and tells the agent what to do; mostly the agent reads the file again and repeats its edit. If it needs you, it says so ([the messages explained](docs/troubleshooting.md)). The tool blocks an edit when:
   - it cannot tell which Overleaf project the folder is, or you are not logged in;
   - the file was changed by the pull that just ran (the agent has to read it again);
   - the file changed on both sides and the agent has not been told yet to compare the two versions;
   - the file is known to have changed on Overleaf but could not be downloaded or written, or a long gap leaves open which files changed and the download fails;
   - the file was deleted or renamed on overleaf.com.

   Reading is never blocked. If Overleaf gives no usable answer (offline, rate limit, server error), the call goes ahead with a note, unless a change to that file is already known.
6. **It reports web edits that were overwritten anyway.** Overleaf does not merge a file that arrives from Dropbox; it replaces its own copy. If a web edit was lost that way, a later check usually sees it in the history, saves the web version and quotes the lost sentences to you and the agent. After the agent's last save no check comes until the project is next used, so run `overleaf-sync-now sync` a minute or two after the agent has finished.

Replaced local versions are in `<DATA_DIR>/backups/<project>/<timestamp>/` for 30 days, saved web versions in `<DATA_DIR>/conflicts/<project>/<timestamp>/` until you delete them. `<DATA_DIR>` is `~/.overleaf-sync` (`~/.claude/overleaf-data` on older installs) and `<project>` is the 24-character id in the project's Overleaf URL; `overleaf-sync-now status <folder>` prints both.

**To get text back**, copy the passages you miss from the saved file into the file in the project folder. A whole backup copied back also undoes the web edits that the pull had brought, on Overleaf too. The tool keeps no copy of what the agent itself changes; for that, use the project's History on overleaf.com.

Reads share one check per project per 30 s; writes check again after 3 s. A folder under `Apps/Overleaf/` that is not an Overleaf project can be opted out with an empty `.overleaf-sync-ignore` file in it, a real project with the `OVERLEAF_SYNC_IGNORE` variable ([details](docs/operations.md#turning-the-hook-off-for-a-folder)).

For deeper details, see [`docs/architecture.md`](docs/architecture.md).

---

## Known limitations

- **Don't edit a file on overleaf.com while the agent is working on it: that edit can still be overwritten.** The hook checks just before the call. What is typed on overleaf.com between that check and the moment Overleaf has processed the agent's save is replaced, because Overleaf does not merge what arrives from Dropbox ([issue #2](https://github.com/hanlulong/overleaf-sync-now/issues/2)). The same holds when the agent only reads the file and the hook pulls it, because Dropbox uploads the pulled copy as well. The gap is usually well under a minute, but it includes the time a permission prompt waits for you and any Dropbox delay. A later check usually finds the loss, saves the web version and reports it. It can miss one when
  - several quick saves of the same file reach Overleaf late, after a pull has replaced them here, and the hook did not see each of them (saves in your editor, or a script that saves a file more than once);
  - a co-author's and your own Dropbox save arrive within five minutes of each other (Overleaf's history shows them as one entry);
  - the save reaches Overleaf more than half an hour after the web edit;
  - before the next check, the project's history gets more than about 200 further entries, or five or more further web edits that a Dropbox save followed.

  The project's History on overleaf.com has the earlier versions, but if the project's owner is on Overleaf's free plan, it [shows only the last 24 hours](https://docs.overleaf.com/writing-and-editing/history-and-versioning) and labeled versions.
- **Text that was already in sync is not watched.** An editor window that still holds an old version of a file, or a co-author whose Dropbox is behind, can overwrite newer text when it saves. The tool cannot tell that from a deliberate deletion, so it does not report it. The project's History on overleaf.com has the text, with the limit just mentioned.
- **The tool does not merge.** If a file changed on both sides, one version ends up in the folder and the other in `backups/` or `conflicts/`, and somebody has to put them together.
- **Some shell commands are invisible to the hook.** It reads the command, the scripts that it runs (`python3 fix.py`, `bash build.sh`, `Rscript`, Stata do-files, MATLAB, notebooks, a Makefile or Snakefile) and what these import from files next to them, and it recognises `git pull`, `cp -r`, `rsync`, `tar` and `sed -i … *` in a project. It cannot see which files a script takes from its data (a list in a CSV file), what a compiled program, an installed package, `npm run` or another build tool (`just`, `tox`) does, which functions a MATLAB script calls from other files, or a script larger than 300 KB ([details](docs/architecture.md#the-pretooluse-hook)). Run `overleaf-sync-now sync`, or have the agent run it, before such a command, and look at the files it says it pulled: if the command then replaces one with its own text, the web edit is overwritten and no later check reports it.
- **A harmless script can be blocked.** A script or program counts as a write unless the hook can tell that it only reads, so after a pull it can be blocked until the agent has read the pulled files.
- **Dropbox translates the name of its `Apps` folder.** The names we could confirm are known (Aplicaciones, Applications, Applicazioni, Aplicativos, Aplikacje, 应用, 應用程式, アプリ, 앱, Приложения and a few more). If yours has another name, set `OVERLEAF_SYNC_APPS_DIR` to the folder that holds your Overleaf projects, for example under `env` in Claude Code's `settings.json`.
- **Not every way to a file goes through the hook.** Files you mention with `@` in Claude Code are read without it, and so are files that an MCP server's tools open. For mentions there is a setting: with `CLAUDE_CODE_DISABLE_FILE_MENTIONS=1` under `env` in your user settings (`~/.claude/settings.json`, not a project's; Claude Code 2.1.299 or later), Claude opens mentioned files with `Read`, which the hook checks. A later edit of such a file is still checked. Cursor (now Grok Build), Devin and GitHub Copilot are not supported, even if they load this hook from Claude Code's settings.
- **Web-side deletes and renames are not mirrored locally.** The tool never deletes local files. A file deleted or renamed on overleaf.com stays on disk until Dropbox removes it; until then, AI edits to it are blocked (deleting it is allowed) and reads get a note.
- **The `.overleaf-project` file in each project folder** holds the project id and no credentials. Dropbox copies it to your other computers. Overleaf's published code ignores dotfiles that come from Dropbox, so co-authors should not see it. Uninstalling with `overleaf-sync-now uninstall --remove-markers` removes these files, too.
- **Copied and renamed project folders need attention.**
  - A copy inside `Apps/Overleaf`: edits in it are blocked until Overleaf has created a project for it.
  - The `.overleaf-project` file names one project, and you have another one with the folder's name (you renamed a folder that you had linked with `link`, or a co-author added such a file on overleaf.com): nothing is pulled and edits are blocked until you run `link`.
  - A copy outside `Apps/Overleaf`, or the folder mounted somewhere else (a dev container, for example): it is **not checked**, and the hook does not say so, until you run `link` there. If you had linked the original with `link`, the copy stays linked; delete the `.overleaf-project` file there if you don't want that.
- **No network, no refresh.** Offline, the hook cannot check Overleaf and lets the call through with a note, so the local copy may be stale. In Codex CLI's default sandbox the hook itself still runs with network access (Codex runs hooks outside the sandbox), but an `overleaf-sync-now sync` that the agent runs is sandboxed: approve running it outside the sandbox (it needs the network and write access to its data folder), or run it from a normal terminal.
- **Codex CLI needs one manual step.** Codex skips new or changed hooks until you trust them with `/hooks`, and `status` cannot see whether you have. The Windows variant of the Codex hook (`commandWindows`) is untested.
- **A hook that cannot start does not block the tool call** (the Claude Code and Codex default). Claude Code 2.1.295 and Codex 0.173, or later, accept `"onFailure": "block"` on the hook entry to block instead, and `install` keeps that setting. It then blocks *every* covered tool call, in any folder, while the tool is broken or being upgraded.
- **overleaf.com only.** Self-hosted Overleaf / Server Pro is not supported.

---

## Subcommands

```
overleaf-sync-now --version                              # print package version
overleaf-sync-now install                                # one-shot setup (idempotent)
overleaf-sync-now login                                  # browser-assisted login (the recommended auth path, any OS)
overleaf-sync-now setup                                  # auth wizard (auto-detect from existing browsers)
overleaf-sync-now save-cookie                            # headless only: type the cookie at a hidden prompt yourself
overleaf-sync-now sync [folder] [--wait]                 # refresh now; --wait lets fresh local saves age out first
overleaf-sync-now sync --force <file|project folder>     # take Overleaf's version of one file, or of all of them (local versions are backed up)
overleaf-sync-now diff [folder|file]                     # compare with Overleaf, change nothing; exit code 0 equal, 1 different
overleaf-sync-now status [folder] [--quick]              # data dir, login, linked project, last sync; --quick never looks in your browsers
overleaf-sync-now projects [--refresh]                   # list projects with NAME | PROJECT_ID | FLAGS (T/A/DUP) | LAST_UPDATED, sorted by recency
overleaf-sync-now doctor [folder]                        # full diagnostic, including a /updates probe
overleaf-sync-now link <id> [folder]                     # link a folder to a project by hand; `projects` lists the ids
overleaf-sync-now uninstall [--remove-markers] [FOLDER...]  # remove skill + hooks, list what's left (markers, cookies, backups, browser)
```

`sync`, `diff`, `status` and `link` default to the current directory. Run `overleaf-sync-now --help` for full usage. `install` and `uninstall` follow `CLAUDE_CONFIG_DIR` and `CODEX_HOME` when you keep the Claude Code or Codex configuration somewhere other than `~/.claude` / `~/.codex`.

---

## Documentation

| Topic | Where |
|---|---|
| **Authentication** — auth chain, Chrome 127+ ABE, manual paste fallback | [`docs/authentication.md`](docs/authentication.md) |
| **Architecture** — files written, hook internals, exit codes, latency budget, reverse-engineering | [`docs/architecture.md`](docs/architecture.md) |
| **Operations** — cookie maintenance, backups, turning the hook off, environment variables, upgrading, uninstalling, multi-account | [`docs/operations.md`](docs/operations.md) |
| **Troubleshooting** — common errors and fixes, diagnostic commands | [`docs/troubleshooting.md`](docs/troubleshooting.md) |
| **Contributing** — local setup, style, areas needing help | [`CONTRIBUTING.md`](CONTRIBUTING.md) |

---

## Related projects

Many tools connect Overleaf to local files or to an agent. This table covers the ones we looked at, as of 25 December 2026.

| Tool | How it works with your files | Checks by itself before an agent's edit? |
|---|---|---|
| **`overleaf-sync-now`** *(this repo)* | keeps Overleaf's Dropbox sync, adds a check | yes: hook for Claude Code and Codex CLI |
| [Overleaf's MCP server](https://docs.overleaf.com/integrations-and-add-ons/overleaf-mcp) (official) | no local files; the agent edits the live project | not needed; projects you own, individual paid plans |
| [`aloth/olcli`](https://github.com/aloth/olcli) | replaces Dropbox with its own sync; also an MCP server and a git remote | no: `olcli sync` |
| [`overleaf-sync`](https://github.com/moritzgloeckl/overleaf-sync) | replaces Dropbox with its own sync; asks when both sides changed | no: `ols` |
| [Overleaf's Git integration](https://docs.overleaf.com/integrations-and-add-ons/git-integration-and-github-synchronization/git-integration) (premium) | a git clone | no: `git pull` |
| [Overleaf Workshop](https://github.com/overleaf-workshop/Overleaf-Workshop) | live editing in VS Code, or a local folder synced while VS Code is open | n/a |
| [coleaf](https://github.com/pranavpatel08/coleaf) | replaces Dropbox with its own sync, one pass at a time, with a three-way merge | no: `ol sync`; optional hook after each Claude Code edit |
| MCP servers through Git: [OverleafMCP](https://github.com/mjyoo2/OverleafMCP), [overleaf-git-mcp](https://github.com/Junfei-Z/overleaf-git-mcp) | the agent calls tools that use a git clone | n/a |
| [Overleaf-mcp](https://github.com/GhoshSrinjoy/Overleaf-mcp) | MCP server and VS Code extension with a live connection and folder sync | n/a |
| [`pyoverleaf`](https://github.com/jkulhanek/pyoverleaf) | Python library with a small command-line tool | n/a |

`overleaf-sync-now` is the one in this table that keeps your Dropbox setup and checks before every agent edit. If you don't depend on Dropbox, one of the others may suit you better.

---

## License

[MIT](LICENSE)

overleaf-sync-now is an independent, unofficial tool. It is not affiliated with or endorsed by Overleaf or Dropbox, and it relies on overleaf.com endpoints that are not a public API and can change without notice. Read [Overleaf's terms](https://www.overleaf.com/legal) and decide for yourself whether they allow your use.

## Credits

Created by **[Lu Han](https://luhan.io/)**. Published by **[OpenEcon.ai](https://openecon.ai/)**.

If this saved you time, a ⭐ on the repo helps other researchers find it.
