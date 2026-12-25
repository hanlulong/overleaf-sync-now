# Authentication

`overleaf-sync-now` needs an `overleaf_session2` session cookie to call Overleaf's project endpoints: `/project/<id>/updates` (the version history), `/project/<id>/download/zip` (the project files) and `/project/<id>/diff` (one file between two versions). It looks for one in the order below. The first one that Overleaf accepts wins and is saved for later runs.

## Where the session comes from

| # | Source | Used by | Notes |
|---|---|---|---|
| 1 | **Saved session** (`<DATA_DIR>/cookies.json`, by default `~/.overleaf-sync/cookies.json`; older installs `~/.claude/overleaf-data/cookies.json`) | everything | Written by `overleaf-sync-now login` (**the recommended way on every OS**) and `save-cookie`. Checked against Overleaf at most once a minute. The only source the hook uses. |
| 2 | **Your installed browsers**, through `browser_cookie3` | `setup`, `install`, `status`, `doctor`; `sync`, `diff`, `projects` (which stop trying for an hour after a failure) | Chrome, Edge, Firefox, Brave, Vivaldi, Opera, Chromium, LibreWolf, Arc, Safari, one after the other until a login works. Cannot read Chrome 127+ on Windows, even as administrator. Not available on Python 3.15, for which one of its dependencies has no ready-made build yet. |
| 3 | **Hidden prompt** | `setup` in a terminal | You type the cookie yourself (input hidden). Last resort. |

Reading a browser's own cookie store goes through the keychain on macOS (see below), so it never happens on an AI read or edit.

**How long a session lasts.** Overleaf ends a session after about 5 days without use. While you work with an agent on your papers, the tool's own checks keep it alive. After a longer break, expect one blocked edit and run `overleaf-sync-now login` again.

If Overleaf can't be reached at all (offline, a DNS or proxy failure, an outage, or a sandbox without network access such as Codex CLI's default), the search stops: the cookie can't be checked, and that is reported as **"could not reach Overleaf"**, never as an expired login. `status` then shows `Cookie auth: UNKNOWN`.

## When to use which

| Situation | Path |
|---|---|
| Any OS, `install` ended with `AUTH NOT YET CAPTURED` | Run `overleaf-sync-now login` once in a terminal. A browser opens, you log into Overleaf there, and the session stays valid while you use it at least every 5 days. |
| **Windows + Chrome 127 or later** | `login` (see below for why reading Chrome's cookies fails). |
| **macOS + Safari** | `login`. macOS protects Safari's cookie file; a terminal can only read it with Full Disk Access, which there is no reason to grant for this. |
| macOS / Linux with Chrome, Edge, Firefox or Brave, already logged into Overleaf | `install` / `setup` usually pick that session up (on macOS after a keychain prompt). |
| Server / no display | Run `overleaf-sync-now save-cookie` yourself and type the cookie (copied from another machine's browser) at its hidden prompt. |

## What `login` opens and downloads

`login` opens your installed **Chrome**, or **Edge** if there is no Chrome, with a separate profile kept in `<DATA_DIR>/browser-profile/`. Only when neither can be started does it download Playwright's Chromium: about 300 MB (Chromium plus its headless shell and ffmpeg), stored in the Playwright cache (`~/Library/Caches/ms-playwright` on macOS, `~/.cache/ms-playwright` on Linux, `%LOCALAPPDATA%\ms-playwright` on Windows, or `$PLAYWRIGHT_BROWSERS_PATH`). That cache is shared with other Playwright tools; delete it only if nothing else uses it.

The profile is kept so that the next `login` can reuse a Google or institution login in it. Nothing else opens it.

`overleaf-sync-now login --force` logs in again even if the saved session still works, for example with another Overleaf account.

## The macOS keychain prompt

Chromium-based browsers on macOS (Chrome, Edge, Brave, Vivaldi, Opera, Arc, Chromium) encrypt their cookies with a key stored in your login keychain as "<Browser> Safe Storage". When `install`, `setup`, `status`, `doctor`, `sync`, `diff` or `projects` look for an existing Overleaf login in those browsers, macOS may show a dialog asking for your login password so that `security` can read that key. It asks at most once per browser and command. If the first browser has no valid Overleaf login, the next one is tried, which can open one more dialog. `doctor` skips the browsers when its check of the saved session could not reach Overleaf.

- **Allow**: the tool can use that browser's Overleaf session. You may be asked again next time.
- **Deny**: nothing is read; run `overleaf-sync-now login` instead.
- **Always Allow** is best avoided: it adds the `security` tool to that key's access list, so any program that runs `security` can read the browser's cookie key later without a prompt.

The PreToolUse hook never does this (it only uses the saved session), and `sync`, `diff` and `projects` stop trying for an hour after the browsers failed once. When a cached cookie exists but Overleaf can't be reached, none of these commands go on to the browsers, since a cookie found there could not be checked either. The `login` browser itself does not use your keychain.

## Why Chrome 127+ on Windows needs the `login` path

Chrome 127 (July 2024) added **App-Bound Encryption (ABE)** on Windows: the cookie database AES key is wrapped a second time with a key bound to `Chrome.exe` itself, brokered through Windows COM elevation. Any process that isn't `Chrome.exe` (and isn't running as administrator) can read the encrypted bytes but can't decrypt them. So `browser_cookie3` fails no matter how recently you logged in — the encryption layer is the blocker, not the cookie's freshness.

`overleaf-sync-now login` sidesteps this entirely: you log into the separate profile it opens, and the tool reads cookies via the Chrome DevTools Protocol — which returns plaintext because the request comes from inside the browser.

## What if Google blocks the sign-in?

If your Overleaf account uses **"Sign in with Google"**, you may see Google's *"This browser or app may not be secure"* page when you click the Google button inside the `login` window. This is Google's check that blocks sign-ins from some browsers: Google [says](https://support.google.com/accounts/answer/7675428) it might stop sign-ins from browsers that are "being controlled through software automation rather than a human". It can fire against any automated browser, not specifically against this tool. (`disallowed_useragent` is a different Google error: its OAuth error for a sign-in page shown inside an embedded user-agent, such as a webview.)

The `login` command drives the browser with [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python), a maintained Playwright fork. That may make the page less likely, but nobody outside Google knows exactly what it checks. The way that always works is an Overleaf password:

1. Visit https://www.overleaf.com/user/password/reset
2. Enter your account email; Overleaf will email you a password-set link.
3. Set an Overleaf-specific password. Your Google sign-in still works in your normal browser; this just adds email+password as an alternate login path. *(This is the official Overleaf workaround for accounts originally registered via Google, ORCID, or Twitter.)*
4. Re-run `overleaf-sync-now login` and use **email + password** on the Overleaf form. Google never sees that flow.

If you can't change the account, fall back to [manual paste](#manual-paste-fallback).

## Manual paste fallback

If everything else fails (no browser available, locked-down environment), copy the cookie from another machine and save it **yourself, in your own terminal**:

```bash
overleaf-sync-now save-cookie            # prompts; input is hidden
# or pipe it in (here: the macOS clipboard), so it never touches shell history:
pbpaste | overleaf-sync-now save-cookie -
```

To get the value, open overleaf.com (logged in) and the browser's developer tools:

| Browser | Open developer tools | Where the cookie is |
|---|---|---|
| Chrome, Edge | F12 or Ctrl+Shift+I (Windows, Linux); Cmd+Option+I (macOS) | **Application → Cookies → https://www.overleaf.com** |
| Firefox | F12 or Ctrl+Shift+I (Windows, Linux); Cmd+Option+I (macOS) | **Storage → Cookies → https://www.overleaf.com** |
| Safari | First turn on Safari → Settings → Advanced → "Show features for web developers", then Cmd+Option+I | **Storage → Cookies** |

Copy only the `Value` cell of the `overleaf_session2` row. A whole row, or anything with a space or a line break in it, is refused.

**Never paste the cookie into an AI chat, and don't pass it as a command-line argument.** It grants full access to your Overleaf account. Text you give an agent is stored in the model provider's transcript and in local session logs; an argument is visible in the process list and your shell history. (`save-cookie <value>` still works for old scripts but prints a warning.) If a cookie has leaked, end that session on Overleaf's side. A cookie copied from DevTools is usually the session of the browser you are using, so **sign out of Overleaf in that browser**. **Clear Sessions** (overleaf.com → **Account → Account Settings → Sessions → Manage your sessions**) ends every *other* session, but not the one in the browser you click it in. Then run `overleaf-sync-now login` again.
