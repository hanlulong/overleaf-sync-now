# Security

## Reporting

Email security issues to `hanlulong@gmail.com` with subject `overleaf-sync-now security`. Please don't open public issues for vulnerabilities.

## What this tool stores

All under `<DATA_DIR>` (resolved as `$OVERLEAF_SYNC_DATA_DIR`, with `~` expanded and relative paths taken from the home folder → `~/.claude/overleaf-data/` if it exists (legacy installs) → `~/.overleaf-sync/`). On POSIX, every file the tool writes under `<DATA_DIR>` is created with mode `0600`, and `<DATA_DIR>` itself is `0700` before anything is written to it. On Windows, ACL inheritance from the parent directory is the relevant control.

- **Overleaf session cookie** (`overleaf_session2`) at `<DATA_DIR>/cookies.json`. A leak grants full access to the user's Overleaf account until the session ends, about 5 days after its last use. Somebody who keeps using a leaked cookie keeps it alive, so end the session on Overleaf (see [Agent transcripts](#agent-transcripts)). Treat it as a credential.
- **Persistent browser profile** (after running `overleaf-sync-now login`) at `<DATA_DIR>/browser-profile/`. Holds an equally sensitive Overleaf session in the browser's own cookie database; it is protected by the `0700` data dir. Only `login` opens it. If you sign in through Google, ORCID or institutional SSO in that window, that provider's session is kept in the profile too; sign out of the provider there, or delete the profile, if you do not want that.
- **Project list cache** at `<DATA_DIR>/projects.json`. Project IDs, names, trashed/archived flags, lastUpdated timestamps, and ownerIds. No project content.
- **Sync state** in small JSON files under `<DATA_DIR>`; [docs/architecture.md](docs/architecture.md) lists each one. They hold project ids, folder and file paths, times, version numbers, sizes, hashes of files the tool wrote or found in the project folder, and the ids of agent sessions that have read a pulled file. They hold no file content, with one exception: a report of an overwritten web edit quotes the lost sentences, and stays in `overwritten-seen.json` until it has been shown. `account.json` holds your Overleaf user id, `skill-installed.json` hashes of the installed skill. A file that cannot be parsed is ignored with a warning and written anew at the next change.
- **Backups and conflict copies** at `<DATA_DIR>/backups/` and `<DATA_DIR>/conflicts/`. Copies of your project files: the previous local version of every file a refresh overwrote, and Overleaf's version of files kept locally or overwritten by a Dropbox save. Same `0600` / `0700` protection; backups are deleted after 30 days, conflict copies only by you.
- **Cookie-validation timestamp** at `<DATA_DIR>/.validated-at`. The time of the last successful check and a 16-character hash of the cookie it was made with (never the cookie), so that Overleaf is not asked again on every hook call.
- **Back-off timestamp** at `<DATA_DIR>/.browser-cookies-failed-at`: the time when no installed browser had a valid Overleaf login. For the next hour `sync`, `diff` and `projects` do not look there again, so they raise no keychain prompts; `setup`, `install`, a full `status` and `doctor` still do. Delete it to end the back-off early. (`.login-profile-failed-at` from older versions is no longer used and can be deleted.)
- **`.overleaf-project` markers** (per-project) inside `<Dropbox>/Apps/Overleaf/<name>/`. JSON containing `project_id` plus metadata (`folder`, `source`, `linked_at`, `name_at_link_time`). These are deliberately **not** restricted to `0600` — the local Dropbox client and other AI agents on the same machine need to read them. They contain no credentials. Dropbox copies them to your other computers. Overleaf's published code ignores dotfiles that arrive from Dropbox, so they should not appear in the project, but the tool does not rely on that: a marker is treated as untrusted input. The tool ignores a marker whose `project_id` is not a 24-character hex id. Inside `Apps/Overleaf`, a marker that names another project than the folder's name does is not used until you run `link` on that computer. **In any other folder a marker written by `link` is trusted**, so that such a link works on all your computers. Somebody who shares a Dropbox folder with you could put one there that names a project of yours, and the tool would pull that project into the shared folder. They would need its 24-character id.

`install` also writes hook entries into `~/.claude/settings.json` and `~/.codex/hooks.json`. The entries contain no credentials. The backups it makes of these files (`.bak-…`, `.broken-…`) hold whatever was in them, for example API keys under `env`, and are created with mode `0600`.

## Browser cookie stores and the macOS keychain

`setup`, `install`, `status`, `doctor`, `sync`, `diff` and `projects` may read your installed browsers' cookie stores to find an existing Overleaf login (only the `overleaf.com` cookies are used). On macOS, Chromium-based browsers protect that store with a "<Browser> Safe Storage" key in the login keychain, so macOS asks before `security` hands it out. Choose Allow or Deny; avoid Always Allow, which adds `security` to that key's access list so any program that runs it can read the key without a prompt. The PreToolUse hook never reads browser stores or the keychain, and `sync`, `diff` and `projects` stop trying for an hour after a failed attempt. `overleaf-sync-now login` avoids all of this by using its own browser profile.

## Agent transcripts

The cookie must never pass through an AI agent. Anything typed into an agent chat, and any command-line argument an agent runs, ends up in the model provider's transcript and in local session logs; an argument is also visible in the process list and shell history. So:

- Every auth-failure message the tool shows an agent is login-first and tells the agent never to ask for the cookie in chat.
- `overleaf-sync-now login` captures the cookie inside a browser the user controls; it is never printed.
- `overleaf-sync-now save-cookie` (headless fallback) is run by the user in their own terminal and reads the value from a hidden prompt or stdin. Passing it as an argument still works for old scripts but prints a warning.
- `setup`, `status` and `doctor` report a cookie as present or absent; they never print any part of it.

If a cookie has been pasted somewhere it shouldn't be, end that session. If it came from the browser you are using, sign out of Overleaf there: Clear Sessions (on overleaf.com, Account → Account Settings → Sessions → Manage your sessions) ends every session except the one in the browser you click it in. For a cookie from another browser or from the `login` profile, Clear Sessions is enough. Then run `overleaf-sync-now login --force`, which replaces the saved session.

## What this tool does NOT do

- It does not transmit cookies or any other data to anyone except `https://www.overleaf.com`. (Content an agent reads from your project goes wherever that agent sends it; that is the agent's data flow, not this tool's.)
- It does not log to disk by default.
- It does not auto-update.
- It does not run code from Overleaf — only consumes a documented (well, reverse-engineered) JSON API.
- It never deletes local project files, and it copies a file's previous version to `<DATA_DIR>/backups/` before overwriting it. It writes nothing into a project's `.git` folder, and only LaTeX files into other dot folders (such as `.claude` or `.vscode`): everybody who can edit the paper can add files there, and other programs run commands they find in them. This covers only what this tool writes; Overleaf's own Dropbox sync can still deliver such a file. A single dotfile such as `.latexmkrc` is pulled like any other file.

## Threat model

The tool is intended for use on a single user's workstation. It is not hardened for shared / multi-tenant servers. If you share a machine, check that `<DATA_DIR>` (run `overleaf-sync-now status` to see it) is user-only.
