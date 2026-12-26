"""overleaf-sync-now CLI.

Subcommands:
  install                       Link skill into Claude Code/Codex + add hook + run setup
  login [--force]               Open a controlled browser to log into Overleaf and capture
                                the cookie via DevTools Protocol (works with Chrome 127+
                                app-bound encryption). The session stays valid while you
                                use it at least every 5 days. --force logs in again even
                                if the saved session works (another Overleaf account).
  setup                         Auth setup (looks for a login in your installed browsers)
  save-cookie [-]               Save an overleaf_session2 cookie typed at a hidden prompt
                                (or piped on stdin with `-`). Headless fallback only; the
                                user runs it in their own terminal, never via an agent.
  link <project_id> [folder]    Mark a folder as belonging to an Overleaf project (override)
  sync [folder] [--force] [--wait]
                                Refresh the linked folder against Overleaf. Probes
                                /project/<id>/updates and downloads the zip only when
                                a web-origin change has actually happened. --force takes
                                Overleaf's version of every file (of one file when a file
                                is named instead of a folder); the local versions are
                                backed up first. --wait waits (up to 2 min) for files
                                saved locally in the last 30 s to age out, then pulls them.
  diff [folder|file]            Compare the local copy with Overleaf; changes nothing.
                                Exit code 0 equal, 1 different, 2 failed
  status [folder] [--quick]     Show data dir, cookie validity, and link/sync state
  projects [--refresh]          List your Overleaf projects (name + ID)
  doctor [folder]               Verbose diagnostic dump of the auth chain
  hook                          PreToolUse hook entrypoint for Claude Code and Codex CLI
                                (reads the tool-call JSON from stdin)
  uninstall [--remove-markers] [FOLDER...]
                                Remove skill copies and hooks, then list what is left
                                (markers, cached session, backups, browser download)
                                and how to remove it

Auth chain (first session Overleaf accepts wins): cached cookie, which `login`
and `save-cookie` write -> your installed browsers through browser_cookie3 (each
one checked in turn; it cannot read Chrome 127+ on Windows, and the hook never
does this) -> hidden paste prompt (`setup` in a terminal only).

Project-folder mapping (since 0.3.0):
  1. `.overleaf-project` marker file in the folder, or any parent up to the
     filesystem root, takes priority. Validated against the cached projects
     index (warns on trashed/archived/missing-from-account). Under
     Apps/Overleaf, one that names another project than the folder's name
     does has to be confirmed with `link` on this computer.
  2. Else, if the file lives under <anywhere>/Apps/Overleaf/<project>/, the
     resolver looks up <project> in the cached project records (filtering
     trashed/archived; refusing to guess when two living projects share a
     name; auto-resolving via fingerprint match against /updates Dropbox-
     origin pathnames when ambiguous; auto-writing the marker on success).
  3. Else, no link — the hook exits 0 (other tools pass through).
  A folder under Apps/Overleaf/<name>/ that cannot be resolved (no auth,
  no matching project, ambiguous name) makes the hook BLOCK writes (exit 2)
  and warn on reads, instead of silently passing the edit through.

Refresh flow:
  1. GET /project/<id>/updates -- cheap probe (~0.3s, ~30 KB) that returns the
     version history with per-update pathnames and origin.
  2. If latest toV == cached toV for this project: no-op.
  3. Else walk updates back to cached toV; skip our own saves that came back
     through Dropbox (origin.kind="dropbox" and our user id; a co-author's
     Dropbox save has the same origin, but is not here yet).
     Web-side file adds/renames (`project_ops`) are pulled too; web-side
     deletes/renames are recorded so the hook can block edits to the old path
     (local files are never deleted).
  4. If any other change remains, GET /project/<id>/download/zip and extract
     only the affected pathnames, writing atomically and only when content
     actually differs from local (so Dropbox upload pressure stays at zero
     when local already matches).
"""
import glob
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import zipfile
import zlib
from collections import Counter, namedtuple
from contextlib import contextmanager

from .hook_targets import (
    LATEX_EXTS, _expand_user, _hook_plan, _is_latex_path, _path_key, _pure_delete_targets, _real_path,
)


def _data_dir():
    """Universal location for runtime data. The earlier `~/.claude/overleaf-data`
    path is honored when present so existing installs don't lose state."""
    env = os.environ.get("OVERLEAF_SYNC_DATA_DIR")
    if env:
        # A settings file does not expand "~", and a relative path would move
        # with the current folder and leave cookies.json inside a (synced or
        # committed) project. Joining keeps an absolute path as it is.
        return pathlib.Path.home() / os.path.expanduser(env)
    claude_dir = pathlib.Path.home() / ".claude" / "overleaf-data"
    if claude_dir.exists():
        return claude_dir
    return pathlib.Path.home() / ".overleaf-sync"


CACHE_DIR = _data_dir()
CACHE_FILE = CACHE_DIR / "cookies.json"
STATE_FILE = CACHE_DIR / "state.json"
VERSIONS_FILE = CACHE_DIR / "versions.json"
INDEX_FILE = CACHE_DIR / "projects.json"
INDEX_TTL = 86400
INDEX_FORMAT_VERSION = 3
WEB_REMOVED_FILE = CACHE_DIR / "web-removed.json"
PROJECT_MARKER = ".overleaf-project"
# Opt-out for a folder under Apps/Overleaf/ that is not an Overleaf project:
# an (empty) file with this name in it or in any parent, or the folder listed
# in $OVERLEAF_SYNC_IGNORE (paths separated by os.pathsep). The hook and sync
# then leave everything below it alone.
IGNORE_MARKER = ".overleaf-sync-ignore"
IGNORE_ENV = "OVERLEAF_SYNC_IGNORE"
# Read-type hook calls share one probe per project per 30 s. Write-type calls
# (Edit/Write/apply_patch/non-read-only shell commands) use a much shorter
# window so a web edit that lands between a Read and the following Edit is
# still caught (the mid-turn window described in issue #2).
DEBOUNCE_SECONDS = 30
WRITE_DEBOUNCE_SECONDS = 3
_PROJECT_ID_RE = re.compile(r"[0-9a-f]{24}")
# Claude Code's default command-hook timeout is 600 s; we write an explicit
# value that comfortably covers a first-use bootstrap (full zip, 10-30 s) so
# an old short timeout (v0.0.1 wrote 8 s) never kills the refresh mid-pull.
HOOK_TIMEOUT_SECONDS = 180
CLAUDE_HOOK_MATCHER = "Read|Edit|Write|Bash|PowerShell|Grep"
CODEX_HOOK_MATCHER = "apply_patch|Bash"
BASE = "https://www.overleaf.com"
SESSION_COOKIE = "overleaf_session2"
# browser_cookie3's readers, in the order they are tried. One tuple, so the
# auth chain and `doctor` always look at the same browsers.
ALL_COOKIE_FNS = (
    "chrome", "edge", "brave", "vivaldi", "chromium", "opera", "firefox", "librewolf",
    "opera_gx", "arc", "safari",
)
# How many recent dropbox-origin update entries to use as a
# fingerprint of "this project is the local folder". Bounded to keep the
# extra stat() calls negligible on a Dropbox folder (which can be slow).
FINGERPRINT_RECENT_DBX_ENTRIES = 5
FINGERPRINT_MAX_PATHS = 10

PACKAGE_DIR = pathlib.Path(__file__).resolve().parent
SKILL_MD_SRC = PACKAGE_DIR / "SKILL.md"


# -------- auth chain --------

def _unique_tmp_path(target):
    """Build a sibling tempfile name unique across processes AND threads.

    Two writers (e.g. PreToolUse hooks fired by two Codex CLI windows on the
    same project at once) must not race on the same tmp filename — each
    `open(tmp, "w")` would truncate the other's content. PID + 8 random hex
    chars makes collisions astronomically unlikely even across rapid PID
    reuse or in-process threading."""
    target = pathlib.Path(target)
    return target.with_name(f"{target.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")


def _replace_with_retry(src, dst):
    """os.replace, retrying transient Windows ACCESS_DENIED.

    On Windows, os.replace is implemented via MoveFileEx and can briefly
    fail with PermissionError if another process/thread is in the middle of
    its own ReplaceFile call against the same target — or if a virus
    scanner / Dropbox / OneDrive client momentarily has the target open.
    Exponential backoff with jitter breaks thread-herding under contention.
    Cross-platform: a no-op extra wrapper on POSIX where replace doesn't
    exhibit this behavior."""
    import random
    last_err = None
    for attempt in range(15):
        try:
            os.replace(str(src), str(dst))
            return
        except PermissionError as e:
            last_err = e
            # Cap per-sleep ~50ms; total worst-case ~700ms across all
            # retries. Jitter avoids two contending threads waking up in
            # lockstep on every retry.
            delay = min(0.05, 0.001 * (2 ** attempt)) * (0.5 + random.random())
            time.sleep(delay)
    raise last_err


def _atomic_write_text(path, text, *, mode=None):
    """Write `text` to `path` atomically: write to a unique sibling tempfile,
    then os.replace. Avoids leaving the destination in a half-written state
    if the process is killed (which would corrupt e.g. ~/.claude/settings.json).
    Concurrency-safe across processes and threads (see _unique_tmp_path and
    _replace_with_retry).

    On POSIX, files written under our data dir get 0o600 (user-only read+write)
    so cookie values, project IDs, and ownership metadata don't leak to other
    local users. Files outside the data dir (e.g. ~/.claude/settings.json,
    `.overleaf-project` markers in user folders) get `mode`, or else the system
    default — those are deliberately readable by whatever process consumes them."""
    path = pathlib.Path(path)
    private = _is_under_data_dir(path)
    if private:
        _make_data_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_tmp_path(path)
    try:
        # With a `mode`, too: until the chmod the text must not be readable by others.
        with open(tmp, "x", encoding="utf-8", opener=_private_opener if private or mode is not None else None) as f:
            f.write(text)
        if mode is not None and not private:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        _replace_with_retry(tmp, path)
    except Exception:
        # Best-effort cleanup of the tmp file if anything between open and
        # replace failed. The exception is re-raised so the caller still sees
        # the failure; we just don't want orphaned .tmp-PID-XXXX files
        # accumulating in the data dir.
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _is_under_data_dir(path):
    """True if `path` is inside our data dir. Used to gate POSIX 0o600 perms
    in _atomic_write_text — we restrict perms on files we own (cookies,
    state, versions, projects, validated-at) but not on user-facing files
    like the .overleaf-project marker (which Dropbox needs to read)."""
    try:
        path = pathlib.Path(path).resolve()
        data = pathlib.Path(CACHE_DIR).resolve()
        return path.is_relative_to(data)
    except OSError:
        return False


def _private_opener(path, flags):
    """`opener` for open(): the new file is user-only (0o600) from its first
    byte. Setting the mode after writing would leave a cookie readable by other
    local users for a moment. On Windows the parent's ACL applies instead."""
    return os.open(path, flags, 0o600)


def _make_data_dir():
    """Create the data dir user-only before anything is written in it. (mkdir's
    mode does not apply to the parents that parents=True creates, so creating
    a subfolder first would leave the data dir open.)

    Not on Windows: there Python turns 0o700 into an ACL for administrators and
    the owner only, and a folder made in an administrator terminal is owned by
    the Administrators group, so the user's own hook could not read it."""
    mode = 0o700 if os.name == "posix" else 0o777
    pathlib.Path(CACHE_DIR).mkdir(mode=mode, parents=True, exist_ok=True)
    _harden_dir(CACHE_DIR)


def _harden_dir(path):
    """Best-effort: make a directory user-private (0o700) on POSIX.

    The 0o600 on cookies.json only protects files this module writes. The
    persistent `login` browser profile under CACHE_DIR/browser-profile/ holds
    an equally sensitive Overleaf session but is written by
    Chromium and never chmod'd by us. Tightening the data dir itself to 0o700
    stops another local user (shared workstation, lab box, CI runner) from
    traversing a world-readable parent to reach it. No-op on Windows, where
    ACL inheritance from the parent is the relevant control."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _fresh(ts, window, now=None):
    """True if the epoch time `ts` is less than `window` seconds old. A time in
    the future (the clock was fast when it was saved) is not fresh: otherwise
    the hook would stay silent until the clock caught up."""
    if not isinstance(ts, (int, float)):
        return False
    return 0 <= (time.time() if now is None else now) - ts < window


def _remote_name(name, limit=200):
    """A file or project name that came from Overleaf, made safe to print.

    Collaborators choose these names, and our output is read by an agent and by
    a terminal: quote the name, escape control characters, and shorten a very
    long one in the middle so its end (the file name) stays readable."""
    text = json.dumps(str(name), ensure_ascii=False)
    text = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)
    if len(text) > limit:
        keep = (limit - 5) // 2
        text = f"{text[:keep]}[...]{text[-keep:]}"
    return text


def _show_name(name):
    """_remote_name, without the quotes for a name that needs none."""
    name = str(name)
    return name if len(name) <= 200 and re.fullmatch(r"[\w./+@-]+", name) else _remote_name(name)


def _quoted(path, windows=os.name == "nt"):
    """A path as one word of a command that we print. Whoever shares a project
    chooses its file names (and often its own), and a shell runs `$(...)` inside
    double quotes. Doubled single quotes are PowerShell's way to write one; it
    reads typographic quotes like the plain ones."""
    text = str(path)
    if not re.search(r"[$`\"!\u201c-\u201e]" if windows else r"[$`\"!\\]", text):
        return f'"{text}"'
    if windows:
        return "'" + re.sub("(['\u2018-\u201b])", r"\1\1", text) + "'"
    return shlex.quote(text)


class _LockBusy(Exception):
    pass


@contextmanager
def _file_lock(name, timeout):
    """Hold an OS lock on <DATA_DIR>/locks/<name>.lock. Yields "held", "waited"
    (held, but another process had it first) or "none" (not held: still busy
    after `timeout` seconds, or this file system has no locks).

    The OS drops the lock when its holder exits, so a killed hook never leaves
    a stale one. Callers must work without the lock too: it prevents duplicate
    downloads and lost updates, and never stops a refresh."""
    path = pathlib.Path(CACHE_DIR) / "locks" / f"{re.sub(r'[^0-9A-Za-z._-]', '_', name)}.lock"
    f, state = None, "none"
    try:
        _make_data_dir()
        path.parent.mkdir(exist_ok=True)
        f = open(path, "a+b", opener=_private_opener)
    except OSError:
        f = None
    if f is not None:
        deadline, waited = time.monotonic() + timeout, False
        while True:
            try:
                _lock_fd(f)
                state = "waited" if waited else "held"
                break
            except _LockBusy:
                waited = True
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            except OSError:
                break  # no lock support here (some network file systems)
    try:
        yield state
    finally:
        if f is not None:
            if state != "none":
                try:
                    _unlock_fd(f)
                except OSError:
                    pass
            f.close()


def _lock_fd(f):
    """Try to lock the open file; _LockBusy when another process holds it."""
    import errno
    busy = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES, getattr(errno, "EDEADLK", errno.EAGAIN))
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in busy:
            raise _LockBusy() from e
        raise


def _unlock_fd(f):
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _read_bytes(path):
    """The content of a file that other programs use, too. On Windows it cannot be
    opened for a moment while another process (this tool, Dropbox) replaces it or
    a virus scanner looks at it."""
    for attempt in range(10):
        try:
            with open(path, "rb") as f:
                return f.read()
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(0.02)


def _read_json_map(path):
    """_load_json_map, but OSError when the file is there and cannot be read."""
    try:
        data = json.loads(_read_bytes(path).decode("utf-8"))
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def _load_json_map(path):
    """The JSON object stored in `path`; {} when it is missing, unreadable or
    not an object."""
    try:
        return _read_json_map(path)
    except Exception as e:
        print(f"[overleaf-sync-now] WARNING: {path} is unreadable ({e}); ignoring it.", file=sys.stderr)
        return {}


_UNSAVED = []  # errors of this process, for the hook's note


def _update_json_map(path, change):
    """Read-modify-write one of our shared JSON files under a short lock.
    `change(data)` edits the dict in place. Returns the dict as it now is.

    Hooks run in parallel (several tool calls in one turn, several agents), so
    a file must never be written back from a copy that was read earlier. A
    failed write is reported, not raised: losing a cache entry costs a repeated
    download, while an exception here would skip the write guards."""
    with _file_lock("json", 5):
        try:
            data, locked = _read_json_map(path), False
        except Exception as e:
            print(f"[overleaf-sync-now] WARNING: {path} is unreadable ({e}).", file=sys.stderr)
            # A file that is there but cannot be opened now must not be
            # replaced: that would drop the entries of every other project. One
            # of another user (after `sudo`) is, as it would stay unreadable.
            data, locked = {}, isinstance(e, OSError) and (os.name == "nt" or not isinstance(e, PermissionError))
        before = json.dumps(data, sort_keys=True, default=str)
        change(data)
        if not locked and json.dumps(data, sort_keys=True, default=str) != before:
            try:
                _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))
            except OSError as e:
                if not _UNSAVED:   # the others fail for the same reason
                    print(f"[overleaf-sync-now] WARNING: could not save {path}: {e}", file=sys.stderr)
                _UNSAVED.append(e)
        return data


def _save_cache(cookies):
    # POSIX 0o600 is applied by _atomic_write_text (CACHE_FILE is under
    # CACHE_DIR; see _is_under_data_dir).
    _atomic_write_text(CACHE_FILE, json.dumps(cookies))
    # Successful save => fresh cookies. Skip re-validation for the next minute.
    _mark_cookies_validated(cookies)


VALIDATION_TTL_SECONDS = 60
_VALIDATION_FILE = CACHE_DIR / ".validated-at"


def _cookie_tag(cookies):
    """Short hash of the session cookie, to tell which one a stamp is for."""
    import hashlib
    value = str(cookies.get(SESSION_COOKIE))
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _mark_cookies_validated(cookies):
    try:
        _atomic_write_text(_VALIDATION_FILE, f"{time.time()} {_cookie_tag(cookies)}")
    except OSError:
        pass


def _cookies_recently_validated(cookies):
    """Returns True if we validated this very session cookie successfully within
    the last VALIDATION_TTL_SECONDS. Skips a redundant network call to /project
    on every hook fire. The stamp counts only for the cookie that earned it:
    overleaf.com gives every logged-out visitor a session cookie too, and
    `login` must not take that one for a login."""
    try:
        with open(_VALIDATION_FILE) as f:
            ts, tag = f.read().split()
        return tag == _cookie_tag(cookies) and _fresh(float(ts), VALIDATION_TTL_SECONDS)
    except Exception:
        return False


def _forget_validation(cookies):
    """Overleaf just refused these cookies, so an earlier stamp for them (the
    session was ended in the last minute) must not say "ok" any longer."""
    if _cookies_recently_validated(cookies):
        try:
            _VALIDATION_FILE.unlink()
        except OSError:
            pass


def _load_cache():
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE) as f:
                data = json.load(f)
            # Anything but {name: text} would crash the check. "No session"
            # tells the user what to do; an internal error does not.
            return {name: value for name, value in data.items() if isinstance(value, str)}
        except Exception as e:
            # Corrupt cache file shouldn't be silent — user has no other
            # signal something is wrong.
            print(
                f"[overleaf-sync-now] WARNING: cache file is corrupt ({CACHE_FILE}): {e}\n"
                f"  Run `overleaf-sync-now login` to replace it.",
                file=sys.stderr,
            )
            return None
    return None


def _check_cookies(cookies, *, use_cache=True):
    """Check cookies against Overleaf. Returns (state, exc):

      "ok"           Overleaf accepted the session
      "missing"      no overleaf_session2 cookie to check (no request made)
      "rejected"     Overleaf answered and refused it (401/403, or a redirect
                     to the login page), or the value cannot be sent at all
      "unreachable"  no usable answer: offline, DNS or proxy failure, a
                     sandbox that blocks the network, a timeout, or an
                     Overleaf outage (429/5xx). Says nothing about the cookie.

    `exc` is the exception (or a RuntimeError naming the HTTP status) for
    "unreachable", else None. Set use_cache=False to force a fresh network
    probe (doctor, status, save-cookie, login)."""
    if not cookies or SESSION_COOKIE not in cookies:
        return "missing", None
    # Hot path: cookie shape is right and we just validated successfully —
    # skip the network round-trip. Keeps the hook fast on every AI edit.
    if use_cache and _cookies_recently_validated(cookies):
        return "ok", None
    import requests
    import urllib3
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    # One more try after a momentary 502/503/504, or that alone would let a
    # write through unchecked. No retry when nothing answers: offline, each
    # hook call would wait for it.
    _mount_retries(s, total=1, connect=0, read=0)
    for name, value in cookies.items():
        s.cookies.set(name, value, domain=".overleaf.com")
    try:
        r = s.get(f"{BASE}/project", allow_redirects=False, timeout=_time_left(10) or 0.1)
    except (OSError, urllib3.exceptions.HTTPError) as e:
        # Every requests exception (ConnectionError, Timeout, ProxyError ...) is
        # an OSError, and so is a missing CA file.
        return "unreachable", e
    except ValueError as e:
        if all(_is_cookie_value(value) for value in cookies.values()):
            # The proxy setting (a user name that is not Latin-1): a new login
            # would not help.
            return "unreachable", e
        # http.client refuses a value that cannot be a header, and its message
        # quotes the whole cookie: this is not the network, and not for printing.
        return "rejected", None
    if r.status_code == 200:
        _mark_cookies_validated(cookies)
        _remember_account(getattr(r, "text", ""))
        return "ok", None
    if r.status_code == 429 or r.status_code >= 500:
        return "unreachable", RuntimeError(f"Overleaf answered HTTP {r.status_code}")
    _forget_validation(cookies)
    return "rejected", None


# account.json  {"id": <the logged-in account's 24-hex user id>,
#                "dropbox_ids": [ids whose Dropbox saves proved to be ours],
#                "asked": <epoch seconds of the last request for the id>}
# Overleaf labels every save that arrives through Dropbox with the same origin,
# whoever made it. The id tells our own saves from a co-author's.
_USER_ID_RE = re.compile(r"""<meta\s+name=["']ol-user_id["']\s+content=["']([0-9a-f]{24})["']""")


def _account_file():
    return pathlib.Path(CACHE_DIR) / "account.json"


def _remember_account(project_page):
    """Store the account id that Overleaf's /project page carries. When it is not
    the one we knew, drop the cached project list: it is the old account's, and
    auto-link would write that account's project ids into new markers."""
    m = _USER_ID_RE.search(project_page or "")
    known = _load_json_map(_account_file()).get("id")
    if not m or known == m.group(1):
        return
    if known:
        try:
            INDEX_FILE.unlink(missing_ok=True)
        except OSError:
            return  # another hook is reading it (Windows): the next check tries again
        print("[overleaf-sync-now] NOTE: this login belongs to another Overleaf account than the "
              "one before. If that is not intended, run `overleaf-sync-now login --force`.", file=sys.stderr)

    def change(data):
        data.clear()  # another account: its Dropbox ids say nothing about this one
        data["id"] = m.group(1)
    _update_json_map(_account_file(), change)


def _own_account_ids():
    """User ids whose Dropbox-origin updates are our own saves; empty = unknown."""
    data = _load_json_map(_account_file())
    ids = [data.get("id")] + list(data.get("dropbox_ids") or [])
    return {i for i in ids if isinstance(i, str)}


def _validate_cookies(cookies, *, use_cache=True):
    """True only when Overleaf accepted the cookies (see _check_cookies)."""
    return _check_cookies(cookies, use_cache=use_cache)[0] == "ok"


# From about Chrome 161 (January 2027) macOS browsers keep their cookies in
# <profile>/Network/Cookies, as they already do on Windows. browser_cookie3 0.20
# looks only at <profile>/Cookies there, so we pass it the new file ourselves.
_MAC_CHROMIUM_DIRS = {
    "chrome": "Google/Chrome", "edge": "Microsoft Edge", "brave": "BraveSoftware/Brave-Browser",
    "vivaldi": "Vivaldi", "chromium": "Chromium", "arc": "Arc/User Data",
}


def _moved_cookie_file(browser):
    """The cookie file of a macOS Chromium browser if it is in the new place,
    else None (then browser_cookie3 finds it). One file per browser, the Default
    profile first, because each read can ask for the keychain password."""
    if sys.platform != "darwin" or browser not in _MAC_CHROMIUM_DIRS:
        return None
    root = pathlib.Path.home() / "Library" / "Application Support" / _MAC_CHROMIUM_DIRS[browser]
    for profile in (root / "Default", *sorted(root.glob("Profile *"))):
        if (profile / "Network" / "Cookies").is_file():
            return str(profile / "Network" / "Cookies")
        if (profile / "Cookies").is_file():
            return None
    return None


def _import_browser_cookie3():
    try:
        import browser_cookie3
        return browser_cookie3
    except ImportError:
        return None  # not installed on Python 3.15 (see pyproject.toml)


def _read_browser_cookies(reader, browser):
    """{name: value} of the overleaf.com cookies in one installed browser.
    Raises whatever browser_cookie3 raises: not installed, locked, encrypted ..."""
    kwargs = {"domain_name": "overleaf.com"}
    moved = _moved_cookie_file(browser)
    if moved:
        kwargs["cookie_file"] = moved
    # browser_cookie3 also returns those of overleaf.com.example.org.
    return {c.name: c.value for c in getattr(reader, browser)(**kwargs)
            if ("." + c.domain).endswith(".overleaf.com")}


def _browser_cookie_candidates():
    """Yield (browser, cookies) for each installed browser that holds an
    Overleaf session cookie. The caller checks each one before the next browser
    is read: a logged-out visit leaves that cookie too, so the first browser
    that has one may hide a real login in the second."""
    reader = _import_browser_cookie3()
    # One pass per browser. browser_cookie3.load() would repeat every browser,
    # and on macOS each Chromium-family lookup asks the Keychain for
    # "<Browser> Safe Storage" (a password dialog per installed browser).
    for browser in ALL_COOKIE_FNS if reader else ():
        try:
            cookies = _read_browser_cookies(reader, browser)
        except Exception:
            continue
        if SESSION_COOKIE in cookies:
            yield browser, cookies


# Reading cookies from installed browsers' on-disk stores asks the macOS Keychain
# for each Chromium browser's "Safe Storage" key, which can raise a password
# dialog per browser. That is acceptable when the user runs setup / install /
# status / doctor, but not from the PreToolUse hook (it would fire on every
# unauthenticated AI read or edit), so the hook turns it off. Other callers
# (sync, run by agents too) back off for an hour after the chain failed.
_BROWSER_EXTRACTION = {"allowed": True}
_BROWSER_COOLDOWN_SECONDS = 3600


def _browser_cooldown_file():
    return pathlib.Path(CACHE_DIR) / ".browser-cookies-failed-at"


def _browser_extraction_in_cooldown():
    try:
        with open(_browser_cooldown_file()) as f:
            return _fresh(float(f.read().strip()), _BROWSER_COOLDOWN_SECONDS)
    except Exception:
        return False


def _mark_browser_extraction_failed():
    try:
        _atomic_write_text(_browser_cooldown_file(), str(time.time()))
    except OSError:
        pass


def _resolve_cookies_with_source(interactive=False, *, browsers=None):
    """Walk the auth chain. Returns (cookies, source_label) or (None, None).

    browsers: True reads the installed browsers (setup, status), False skips
    them (doctor), None decides automatically: on unless _BROWSER_EXTRACTION
    is off (the hook) or they failed within the last hour.

    Raises NetworkUnavailable when Overleaf cannot be reached: a cookie that
    can't be checked is not an expired cookie, and walking on to the browser
    extractors would only add OS keychain prompts for nothing.

    `setup` and `doctor` report the label so the user knows which source won;
    every other caller goes through `_resolve_cookies`."""
    def accepted(cookies):
        state, exc = _check_cookies(cookies)
        if state == "unreachable":
            raise NetworkUnavailable(_network_unavailable_message(exc))
        return state == "ok"

    cached = _load_cache()
    if accepted(cached):
        return cached, "cached cookie"
    if browsers is None:
        browsers = _BROWSER_EXTRACTION["allowed"] and not _browser_extraction_in_cooldown()
    for browser, found in _browser_cookie_candidates() if browsers else ():
        if accepted(found):
            _save_cache(found)
            return found, f"your {browser} login"
    if interactive:
        manual = _prompt_manual_cookie()
        if accepted(manual):
            _save_cache(manual)
            return manual, "hidden terminal prompt"
    if browsers:
        _mark_browser_extraction_failed()
    return None, None


def _resolve_cookies(browsers=None):
    return _resolve_cookies_with_source(browsers=browsers)[0]


# Where to find the cookie in a browser, for the user (not the agent). macOS
# has no F12 key by default, Safari hides its developer tools, and Firefox
# and Safari call the pane Storage rather than Application.
_DEVTOOLS_STEPS = (
    "open https://www.overleaf.com (logged in), then the browser's developer tools:\n"
    "       Chrome / Edge / Firefox: F12 or Ctrl+Shift+I (Windows, Linux), Cmd+Option+I (macOS)\n"
    "       Safari: Settings > Advanced > \"Show features for web developers\", then Cmd+Option+I\n"
    "     Go to Application > Cookies (Chrome, Edge) or Storage > Cookies (Firefox, Safari)\n"
    "     > https://www.overleaf.com, find the row named 'overleaf_session2' and copy its Value."
)


def _is_cookie_value(text):
    return all("!" <= c <= "~" for c in text)


def _pasted_cookie_value(text):
    """The cookie value in what the user pasted or piped. Raises ValueError with
    a message for the user, which never quotes the text: it may be the session."""
    value = text.strip()
    # Surrounding quotes are a common copy/paste artifact.
    while value and value[0] in ('"', "'") and value[-1] == value[0]:
        value = value[1:-1].strip()
    if value.lower() == SESSION_COOKIE.lower():
        raise ValueError(
            f"looks like you pasted the cookie *name* ({SESSION_COOKIE}). "
            f"Need the *value* - the long string in the Value column of that row.")
    if "=" in value:  # "name=value"
        value = value.split("=", 1)[1].strip()
    if not value:
        raise ValueError("empty cookie value.")
    if not _is_cookie_value(value):
        raise ValueError(
            "that is not a cookie value: it contains a space, a line break or another character "
            f"a cookie cannot have. Copy only the Value cell of the {SESSION_COOKIE} row, "
            "not the whole row or several lines.")
    return value


def _prompt_manual_cookie():
    """Interactive, user-only fallback. Reads the value with getpass so it is
    not echoed to the terminal (or captured by a screen recording / terminal
    scrollback)."""
    import getpass
    print()
    print("Could not auto-detect a logged-in Overleaf session.")
    print("Preferred fix: Ctrl+C and run `overleaf-sync-now login` (opens a browser).")
    print()
    print("Manual fallback (type it here yourself; never paste it into an AI chat):")
    print(f"  1. In any browser, {_DEVTOOLS_STEPS}")
    print()
    try:
        value = getpass.getpass(f"Paste the {SESSION_COOKIE} value (input hidden): ")
    except (EOFError, KeyboardInterrupt):
        return None
    if not value.strip():
        return None
    try:
        return {SESSION_COOKIE: _pasted_cookie_value(value)}
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return None


# -------- network --------

def _mount_retries(session, *, total=3, connect=3, read=2):
    """Mount a bounded retry for idempotent GETs so a transient upstream 5xx
    (502/503/504 — common from Overleaf's CDN/LB during deploys or under
    zip-build load) or a connect/read blip doesn't fail the whole refresh.
    Without this, a single momentary 5xx in the PreToolUse hook is swallowed
    and the AI edits a stale local copy — the exact failure this tool prevents.

    Only GET is retried (all our Overleaf calls are reads). raise_on_status is
    False so that after retries are exhausted the response flows back to our
    own status-code handling (which produces clean, actionable messages)
    rather than urllib3's MaxRetryError. respect_retry_after_header is False
    because urllib3 would sleep as long as the server says, several times, and
    the hook would hit its own timeout, which lets the write through; our 429
    message names the wait instead. Best-effort: if the urllib3/requests
    internals ever move, we degrade to no-retry rather than crash."""
    try:
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
    except Exception:
        return
    options = dict(
        total=total, connect=connect, read=read, backoff_factor=0.5,
        status_forcelist=(502, 503, 504), raise_on_status=False,
        respect_retry_after_header=False,
    )
    try:
        retry = Retry(allowed_methods=frozenset(["GET"]), **options)
    except TypeError:
        # Very old urllib3 used method_whitelist instead of allowed_methods.
        retry = Retry(method_whitelist=frozenset(["GET"]), **options)
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)


def get_session():
    import requests
    # Raises NetworkUnavailable when offline, or in a sandbox that blocks the
    # network. The cookie may be fine, so that must never become AuthExpired
    # (which makes the hook block and steers the agent toward re-auth).
    cookies = _resolve_cookies()
    if not cookies:
        # Genuine missing/expired-cookie case. Raise AuthExpired, NOT a plain
        # RuntimeError: the PreToolUse hook blocks the edit (exit 2) on
        # AuthExpired so the AI re-auths instead of silently editing a
        # possibly-stale local copy — the precise data-loss this tool exists
        # to prevent.
        raise AuthExpired(
            f"No valid Overleaf cookies (cache: {CACHE_FILE}).\n\n{_auth_recovery()}"
        )
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    # The hook has no time to wait for an answer three times.
    _mount_retries(s, **({} if _DEADLINE["at"] is None else {"connect": 1, "read": 0}))
    for name, value in cookies.items():
        # secure: not after a redirect to http, where anybody on the way can read it.
        s.cookies.set(name, value, domain=".overleaf.com", secure=True)
    s.login_cookies = cookies
    return s


def _mark_session_validated(session):
    """Overleaf answered a project request, which proves the session as well as
    a GET /project would."""
    cookies = getattr(session, "login_cookies", None)
    if cookies:
        _mark_cookies_validated(cookies)


class AuthExpired(RuntimeError):
    """Cookies invalid or expired; user needs to re-auth."""


# Shown to the model on every auth failure (hook exit 2, sync, doctor). It is
# deliberately login-first and never routes the session cookie through the
# agent: a cookie pasted into a chat lands in the model provider's transcript
# and in local session logs, and as a command-line argument it is visible in
# the process list and shell history.
_AUTH_RECOVERY = (
    "HOW TO FIX (tell the user; the cookie must never pass through this chat):\n"
    "  1. The user runs, in their own terminal:  overleaf-sync-now login\n"
    "     A browser window opens; they log into Overleaf there (works on Chrome 127+).\n"
    "     Do not suggest logging into Overleaf in their everyday browser instead:\n"
    "     Chrome 127+ app-bound encryption blocks reading cookies from it.\n"
    "  2. Only on a machine with no display for `login`: the user runs\n"
    "       overleaf-sync-now save-cookie\n"
    "     in their own terminal and pastes the overleaf_session2 value at the hidden prompt.\n"
    "  3. NEVER ask the user to paste the cookie into this chat, and never pass it as a\n"
    "     command-line argument. It grants full access to their Overleaf account.\n"
    "  4. Afterwards, run `overleaf-sync-now status --quick` to verify, then retry."
)


def _auth_recovery():
    """_AUTH_RECOVERY, with the full path for a terminal that does not find the
    command (one opened before the tool was installed)."""
    by_path = _login_by_path()
    return _AUTH_RECOVERY + (f"\n  If the terminal does not find that command:  {by_path}" if by_path else "")


class ProjectForbidden(AuthExpired):
    """The login works, but this account may not read the project (HTTP 403).
    A subclass of AuthExpired so every caller keeps blocking writes, but the
    fix is a different one: logging in again changes nothing."""

    def __init__(self, project_id):
        self.project_id = project_id
        super().__init__(
            f"You are logged in to Overleaf, but this account cannot read the history of project "
            f"{project_id} (HTTP 403). This is not an expired login; do not run `login`. Either the "
            f"folder is linked to the wrong project (its {PROJECT_MARKER} file names this id; perhaps "
            f"from another Overleaf account), or the account lost access to the project. Ask the user "
            f"which it is. `overleaf-sync-now projects --refresh` lists the projects this account can "
            f"open; `overleaf-sync-now link <project_id> \"<folder>\"` links the right one."
        )


class ProjectNotFound(RuntimeError):
    """HTTP 404: the linked project does not exist (deleted, or a wrong id)."""

    def __init__(self, project_id):
        self.project_id = project_id
        super().__init__(
            f"Overleaf has no project {project_id} (HTTP 404), although the folder's "
            f"{PROJECT_MARKER} file names it. The project was probably deleted, or the link is wrong. "
            f"Ask the user. `overleaf-sync-now projects --refresh` lists the projects that exist; "
            f"`overleaf-sync-now link <project_id> \"<folder>\"` links the right one."
        )


class LinkInDoubt(RuntimeError):
    """The folder's marker names another project than the one Overleaf syncs
    with the folder, and nobody linked it on this computer (_confirm_link)."""


class RateLimited(RuntimeError):
    """Overleaf returned 429. Pass `retry_after` (seconds) when known."""
    def __init__(self, retry_after=60):
        self.retry_after = retry_after
        super().__init__(f"Overleaf rate-limited; wait ~{retry_after}s and retry.")


class NetworkUnavailable(RuntimeError):
    """Overleaf could not be reached: offline, DNS or proxy failure, an
    Overleaf outage, or a sandbox that blocks the network (Codex CLI's
    default). Nothing is known about the cookie. The hook lets the call
    through with a note; it never blocks or asks for re-auth on this."""


def _exc_chain(exc):
    """`exc` and everything it was raised from (__cause__ / __context__, and
    urllib3's MaxRetryError.reason), outermost first."""
    seen = set()
    e = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        yield e
        nxt = e.__cause__ or e.__context__
        if nxt is None:
            reason = getattr(e, "reason", None)
            nxt = reason if isinstance(reason, BaseException) else None
        e = nxt


def _is_network_exception(exc):
    """True if `exc`, or anything in its __cause__/__context__ chain, came from
    the HTTP stack (requests / urllib3 / socket). A plain OSError raised while
    writing a local file is NOT a network exception, even though its message
    may also say "Permission denied"."""
    try:
        import requests
        req_exc = requests.exceptions.RequestException
    except Exception:  # pragma: no cover - requests is a hard dependency
        req_exc = None
    for e in _exc_chain(exc):
        if isinstance(e, NetworkUnavailable):
            return True
        if req_exc is not None and isinstance(e, req_exc):
            return True
        mod = type(e).__module__ or ""
        if mod.startswith(("urllib3", "requests", "socket")):
            return True
    return False


def _is_name_resolution_error(exc):
    import socket
    return any(
        isinstance(e, socket.gaierror) or type(e).__name__ == "NameResolutionError"
        for e in _exc_chain(exc)
    )


def _is_sandbox_block(exc):
    """True if `exc` looks like the host blocking outbound connections (Codex
    CLI's sandbox, a firewall policy) rather than a plain network outage.
    Retrying doesn't help there, and setup/login/doctor hit the same block.

    Codex CLI sets CODEX_SANDBOX_NETWORK_DISABLED=1 inside a sandbox without
    network access. In its macOS Seatbelt sandbox, DNS fails
    (NameResolutionError, [Errno 8]) and a connect to a literal IP fails with
    [Errno 1] Operation not permitted (EPERM); on Windows a blocked socket is
    WinError 10013.

    Only network exceptions qualify: a local PermissionError (read-only
    Dropbox folder, file locked by another process) shares the "permission
    denied" wording but is not a sandbox block."""
    if not _is_network_exception(exc):
        return False
    if os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1":
        return True
    import errno as _errno
    msgs = []
    for e in _exc_chain(exc):
        if isinstance(e, OSError) and (
            e.errno in (_errno.EPERM, _errno.EACCES) or getattr(e, "winerror", None) == 10013
        ):
            return True
        msgs.append(str(e).lower())
    msg = " ".join(msgs)
    markers = (
        "winerror 10013",                          # Windows WSAEACCES
        "forbidden by its access permissions",     # Windows human-readable form
        "eacces",                                  # POSIX symbolic
        "eperm",
        "[errno 1]",                               # POSIX numeric EPERM (macOS Seatbelt)
        "operation not permitted",
        "[errno 13]",                              # POSIX numeric EACCES
        "permission denied",
    )
    if any(m in msg for m in markers):
        return True
    # DNS is the first thing the Seatbelt sandbox breaks: inside a Codex
    # sandbox, a name-resolution failure is the sandbox, not the network.
    return bool(os.environ.get("CODEX_SANDBOX")) and _is_name_resolution_error(exc)


_SANDBOX_HINT = (
    "Could not reach Overleaf: this command runs in a sandbox that blocks network "
    "access (Codex CLI's default sandbox does). This is not a login problem: the "
    "cookie was not checked, and setup/login/doctor would fail the same way. Approve "
    "running `overleaf-sync-now` with network access (outside the sandbox), or run it "
    "from a normal terminal."
)

_OFFLINE_HINT = (
    "Could not reach Overleaf ({detail}). This looks like no network connection "
    "(offline, DNS or proxy failure) or an Overleaf outage, not a login problem: the "
    "cookie was not checked, so do not run login or setup for this."
)
# Appended only where a refresh was attempted (sync), not by status/doctor/save-cookie.
_NOT_REFRESHED_NOTE = " The local copy was not refreshed and may be stale."


def _network_detail(exc):
    """The most specific (innermost) message in the exception chain, short."""
    detail = ""
    for e in _exc_chain(exc):
        text = str(e).strip()
        if text:
            detail = text
    detail = detail or type(exc).__name__
    return detail if len(detail) <= 160 else detail[:157] + "..."


def _network_unavailable_message(exc):
    if _is_sandbox_block(exc):
        return _SANDBOX_HINT
    return _OFFLINE_HINT.format(detail=_network_detail(exc))


def _wrap_network_error(e, context):
    """Convert a requests exception into NetworkUnavailable, with the sandbox
    message when the host blocked the connection."""
    if _is_sandbox_block(e):
        return NetworkUnavailable(_SANDBOX_HINT)
    return NetworkUnavailable(_OFFLINE_HINT.format(detail=f"{context}: {_network_detail(e)}"))


# -------- requests about one project --------

# The hook must finish before its client kills it: a hook that times out does
# not block, so the write would go ahead unchecked. cmd_hook sets the time by
# which every request and lock wait has to end; manual commands have no limit.
_DEADLINE = {"at": None}
HOOK_DEADLINE_MARGIN_SECONDS = 25


def _time_left(default):
    """`default` seconds, or less when the hook's deadline is nearer."""
    if _DEADLINE["at"] is None:
        return default
    return max(0.0, min(default, _DEADLINE["at"] - time.monotonic()))


def _access_error(project_id, status, what):
    """Overleaf answers 403 both for a dead session and for a project this
    account may not read. Ask /project which it is: the fixes differ."""
    state, _ = _check_cookies(_load_cache(), use_cache=False)
    if state == "ok":
        return ProjectForbidden(project_id)
    return AuthExpired(
        f"Overleaf rejected {what} (HTTP {status}). "
        f"Cookies likely expired or were revoked.\n\n{_auth_recovery()}"
    )


def _raise_for_status(r, project_id, what):
    if r.status_code in (401, 403):
        raise _access_error(project_id, r.status_code, what)
    if r.status_code == 404:
        raise ProjectNotFound(project_id)
    if r.status_code == 429:
        try:
            retry_after = int(r.headers.get("Retry-After", "60") or "60")
        except (TypeError, ValueError):
            retry_after = 60
        raise RateLimited(retry_after)
    if r.status_code != 200:
        raise RuntimeError(f"{what} returned HTTP {r.status_code}")


def fetch_updates(project_id, query=""):
    """GET /project/<id>/updates. Returns the parsed JSON history."""
    import requests
    s = get_session()
    try:
        r = s.get(f"{BASE}/project/{project_id}/updates{query}", timeout=_time_left(15) or 0.1)
    except requests.exceptions.RequestException as e:
        raise _wrap_network_error(e, "on /updates") from e
    _raise_for_status(r, project_id, "/updates")
    try:
        data = json.loads(r.content)  # the error of r.json() counts as a network failure
    except ValueError as e:
        raise RuntimeError(f"/updates returned invalid JSON: {e}") from e
    if not isinstance(data, dict):
        raise RuntimeError("/updates returned something other than a JSON object")
    _mark_session_validated(s)
    return data


def fetch_longer_history(project_id):
    """fetch_updates with a longer page, for a project that was not synced for a
    while. Without `min_count`, Overleaf stops soon after 25 entries."""
    return fetch_updates(project_id, "?min_count=200")


def _second_look(fetch, project_id):
    """The entries of the history as they are now, or None without an answer."""
    try:
        updates = fetch(project_id).get("updates")
    except (RuntimeError, OSError):
        return None
    return [u for u in updates if isinstance(u, dict)] if isinstance(updates, list) else None


class DownloadTooSlow(NetworkUnavailable):
    """The zip did not arrive before the hook had to give up."""


def _too_slow(project_id):
    return DownloadTooSlow(
        f"Downloading project {project_id} from Overleaf took too long for the hook. Run "
        f"`overleaf-sync-now sync \"<folder>\"` by hand; it has no time limit."
    )


def download_zip(project_id):
    """GET /project/<id>/download/zip. Returns raw zip bytes."""
    s = get_session()
    if _DEADLINE["at"] is None:
        return _download(s, project_id)
    _mount_retries(s, total=1, connect=1, read=0)
    # A read timeout only limits the gap between two pieces of data, so a
    # transfer that stops half-way could still outlive the hook. The hook waits
    # for this thread until its deadline; a daemon thread ends with the process.
    import threading
    done, failed = [], []

    def run():
        try:
            done.append(_download(s, project_id))
        except BaseException as e:
            failed.append(e)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_time_left(float("inf")))
    if failed:
        raise failed[0]
    if not done:
        raise _too_slow(project_id)
    return done[0]


def _download(s, project_id):
    import requests
    chunks = []
    try:
        r = s.get(f"{BASE}/project/{project_id}/download/zip", stream=True,
                  timeout=(10, _time_left(120) or 0.1))
        _raise_for_status(r, project_id, "/download/zip")
        for chunk in r.iter_content(1 << 16):
            chunks.append(chunk)
            if _DEADLINE["at"] is not None and time.monotonic() > _DEADLINE["at"]:
                r.close()
                raise _too_slow(project_id)
    except requests.exceptions.RequestException as e:
        if _DEADLINE["at"] is not None and time.monotonic() > _DEADLINE["at"] - 1:
            raise _too_slow(project_id) from e
        raise _wrap_network_error(e, "on /download/zip") from e
    return b"".join(chunks)


# What reading one file of a zip raises when its data is damaged.
_DAMAGED = (zipfile.BadZipFile, zlib.error, EOFError)


def _open_zip(zip_bytes):
    try:
        return zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as e:
        raise RuntimeError("Overleaf's download is not a complete zip file; try again in a minute.") from e


def _fetch_diff(project_id, path, from_v, to_v):
    """What changed in one document between two history versions: GET
    /project/<id>/diff, which Overleaf's own History panel uses. A list of parts,
    or None for a binary file and on any failure; it only adds detail."""
    try:
        r = get_session().get(f"{BASE}/project/{project_id}/diff",
                              params={"pathname": path, "from": from_v, "to": to_v},
                              timeout=_time_left(15) or 0.1)
        parts = r.json().get("diff") if r.status_code == 200 else None
        ok = isinstance(parts, list) and all(
            isinstance(p, dict) and isinstance(p.get("u", p.get("i", p.get("d", ""))), str) for p in parts)
        return parts if ok else None
    except Exception:
        return None


def fetch_doc_versions(project_id, path, from_v, to_v):
    """The text of one document at two history versions, or None."""
    parts = _fetch_diff(project_id, path, from_v, to_v)
    return None if parts is None else ("".join(p.get("u", p.get("d", "")) for p in parts),
                                       "".join(p.get("u", p.get("i", "")) for p in parts))


def fetch_doc_authors(project_id, path, from_v, to_v):
    """The user ids of those who changed one document between two history
    versions; empty when Overleaf does not know them all, None without an answer."""
    parts = _fetch_diff(project_id, path, from_v, to_v)
    if parts is None:
        return None
    users = [_user_ids(p) for p in parts if "i" in p or "d" in p]
    return set().union(*users) if all(users) else set()


def _load_versions():
    return _load_json_map(VERSIONS_FILE)


def _probed_file():
    return pathlib.Path(CACHE_DIR) / "probed.json"


def _record_version(key, version, probed):
    """`version` was Overleaf's latest at the time `probed`, and everything up
    to it is here. Whatever comes after that version happened after that time."""
    _update_json_map(VERSIONS_FILE, lambda d: d.__setitem__(key, version))
    _update_json_map(_probed_file(), lambda d: d.__setitem__(key, probed))


def _after_an_upgrade():
    """Somebody can update the package without running `install` again, and the
    first answer of the new code would then mark a version of 0.5 as checked."""
    if not _probed_file().exists():
        _forget_old_versions()


def _forget_old_versions():
    """Drop the versions that 0.5 recorded (they have no time in probed.json)
    and return how many. 0.5 could record a version without having pulled it: a
    co-author's Dropbox save, a failed download, a second folder of the same
    project. Without the entry, the next sync compares every file once. Until
    then probed.json keeps the number (see _version_of_05)."""
    probed = _load_json_map(_probed_file())
    old = {key: v for key, v in _load_versions().items() if not isinstance(probed.get(key), (int, float))}
    if old:
        # In this order: a hook that runs at the same time does not trust a
        # version that is still there.
        _update_json_map(_probed_file(), lambda d: [d.setdefault(key, {"old": v}) for key, v in old.items()])
        _update_json_map(VERSIONS_FILE, lambda d: [d.pop(key) for key, v in old.items() if d.get(key) == v])
        clear_synced(old)
    return len(old)


def _version_of_05(key):
    """The version that 0.5 recorded last, until the first check after the
    upgrade. Not everything before it is here for certain, but a web edit after
    it that a Dropbox save undid is one that nobody was told about."""
    entry = _load_json_map(_probed_file()).get(key)
    old = entry.get("old") if isinstance(entry, dict) else None
    return old if isinstance(old, int) else None


# -------- reading the /updates history --------
#
# Each update carries `pathnames` (files whose text changed), `project_ops`
# (file-level operations) and meta.origin / meta.users / meta.start_ts / end_ts.
# project_ops is a list of
#   {"add": {"pathname": P}, "atV": V}
#   {"rename": {"pathname": OLD, "newPathname": NEW}, "atV": V}
#   {"remove": {"pathname": P}, "atV": V}
# (services/project-history ChunkTranslator.js). The pathname of an added
# file is NOT repeated in `pathnames`, so a walk that only reads `pathnames`
# misses adds and renames entirely.
#
# Overleaf merges neighbouring updates of the same origin that are less than
# five minutes apart, so an entry can begin before the version we last synced
# and still list files that have not changed since.


def _norm_overleaf_path(p):
    return p.lstrip("/") if isinstance(p, str) else ""


def _meta(update):
    meta = update.get("meta")
    return meta if isinstance(meta, dict) else {}


def _origin_kind(update):
    origin = _meta(update).get("origin")
    return origin.get("kind") if isinstance(origin, dict) else None


def _update_times(update):
    """(start, end) of an update in epoch seconds; None where missing."""
    def seconds(key):
        ts = _meta(update).get(key)
        return ts / 1000.0 if isinstance(ts, (int, float)) else None
    start, end = seconds("start_ts"), seconds("end_ts")
    return (end if start is None else start), end


def _edited_paths(update):
    return {p for p in map(_norm_overleaf_path, update.get("pathnames") or []) if p}


def _user_ids(update):
    return {u["id"] for u in _meta(update).get("users") or []
            if isinstance(u, dict) and isinstance(u.get("id"), str)}


def _is_own_save(update, own_ids):
    """True for a save of our own that came back from Overleaf through Dropbox.

    A co-author who syncs through their own Dropbox produces the same origin,
    and their text is not in the local copy, so the author decides. While our
    id is unknown every Dropbox save counts as our own: mistaking our own
    older save for somebody else's could undo newer local text."""
    if _origin_kind(update) != "dropbox":
        return False
    users = _user_ids(update)
    return not own_ids or not users or users <= own_ids


def _own_ids_for(updates):
    """_own_account_ids, asking Overleaf once a day when it is not known yet
    and one of `updates` came from an identified user's Dropbox."""
    own = _own_account_ids()
    if own or not any(_origin_kind(u) == "dropbox" and _user_ids(u) for u in updates):
        return own
    if _fresh(_load_json_map(_account_file()).get("asked"), 86400):
        return own
    _update_json_map(_account_file(), lambda d: d.__setitem__("asked", time.time()))
    _check_cookies(_load_cache(), use_cache=False)
    return _own_account_ids()


def _replay_file_ops(updates, own_ids=frozenset(), since=None):
    """Replay the project_ops of `updates` (newest first, as /updates returns
    them) in order. Returns {path: (exists, new_path_or_None, own)}: the final
    state of every path an operation touched, and whether that last operation
    was our own. Operations before version `since` are skipped."""
    ops = []
    for u_idx, u in enumerate(reversed(updates)):
        own = _is_own_save(u, own_ids)
        for o_idx, op in enumerate(u.get("project_ops") or []):
            if not isinstance(op, dict):
                continue
            at_v = op.get("atV")
            if not isinstance(at_v, (int, float)):
                at_v = u.get("fromV") if isinstance(u.get("fromV"), (int, float)) else 0
            elif since is not None and at_v < since:
                continue
            ops.append((at_v, u_idx, o_idx, op, own))
    ops.sort(key=lambda t: t[:3])
    state = {}
    for _, _, _, op, own in ops:
        if isinstance(op.get("add"), dict):
            path = _norm_overleaf_path(op["add"].get("pathname"))
            if path:
                state[path] = (True, None, own)
        elif isinstance(op.get("rename"), dict):
            old = _norm_overleaf_path(op["rename"].get("pathname"))
            new = _norm_overleaf_path(op["rename"].get("newPathname"))
            if old:
                state[old] = (False, new or None, own)
            if old and new:
                state[new] = (True, None, own)
        elif isinstance(op.get("remove"), dict):
            path = _norm_overleaf_path(op["remove"].get("pathname"))
            if path:
                state[path] = (False, None, own)
    return state


def _written_paths(update):
    """The files whose text an update brought. One that was added, restored or
    renamed is listed only as a file operation."""
    return _edited_paths(update) | {p for p, (exists, _, _) in _replay_file_ops([update]).items() if exists}


def _current_name(path, ops):
    """Follow the renames in a _replay_file_ops result."""
    for _ in range(20):
        exists, new, _ = ops.get(path, (True, None, False))
        if exists or not new:
            break
        path = new
    return path


def _overleaf_change_times(updates):
    """When did Overleaf last change each file, per the /updates page?

    Returns {"paths": {path: epoch_seconds}, "default": epoch_seconds} or None
    when the page carries no timestamps. A path that is not in the page last
    changed before the page's oldest entry, so "default" (that oldest time)
    is an upper bound for it."""
    last, oldest = {}, None
    for u in updates or []:
        _, ts = _update_times(u)
        if ts is None:
            continue
        oldest = ts if oldest is None else min(oldest, ts)
        paths = _edited_paths(u)
        for op in u.get("project_ops") or []:
            if not isinstance(op, dict):
                continue
            for name in ("add", "rename", "remove"):
                body = op.get(name)
                if isinstance(body, dict):
                    paths |= {_norm_overleaf_path(body.get("pathname")),
                              _norm_overleaf_path(body.get("newPathname"))}
        for p in paths:
            if p:
                last[p] = max(last.get(p, 0.0), ts)
    if oldest is None:
        return None
    return {"paths": last, "default": oldest}


# Dropbox delivers a web edit within about this long, and not faster than that
# (observed; Overleaf gives no figures). A local file saved outside that time
# after a web edit was saved by somebody here, not by Dropbox.
DROPBOX_DELIVERY_SECONDS = 30 * 60
DROPBOX_FASTEST_SECONDS = 15

# Overleaf can store changes of one user that follow each other within a
# minute as one, with the time of the first (UpdateCompressor.js).
HISTORY_MERGE_SECONDS = 60


def _edit_spans(updates, own_ids, cached, probed, waiting, compared, seen):
    """When each file was edited, for _unsent: {"web": {path: [(start, end,
    versions, is_new)]} by anyone but us, "own": {path: [(start, end, versions)]}
    for our saves that arrived, "from": start of the page, "covers": does the page
    reach back to the version that the local copy of a file is from?, "changed":
    paths that somebody else changed for certain since that version, "perhaps":
    those in an entry that began before it and went on after it, "seen": the
    version whose text was here for certain}. None without timestamps. That version
    is the last synced one, the one in `waiting` (see _left_files), or the later one
    in `compared` (see _known_versions); for "seen", in `seen` (_seen_versions)."""
    web, own, first, changed, perhaps = {}, {}, None, set(), set()

    def since(p):
        return max(waiting.get(p, cached), compared.get(p, 0))
    for u in updates:
        start, end = _update_times(u)
        if end is None:
            continue
        first = start if first is None else min(first, start)
        versions = (u["fromV"], u["toV"]) if isinstance(u.get("fromV"), int) and isinstance(u.get("toV"), int) else None
        is_new = True
        if cached is not None:
            if isinstance(u.get("toV"), int) and u["toV"] <= cached:
                is_new = False
            elif isinstance(u.get("fromV"), int) and u["fromV"] < cached and isinstance(probed, (int, float)):
                start = min(max(start, probed), end)
            if isinstance(u.get("fromV"), int) and not _is_own_save(u, own_ids):
                changed |= {p for p in _edited_paths(u) | set(_replay_file_ops([u])) if u["fromV"] >= since(p)}
                # Not an entry that has a Dropbox save of ours in it, too.
                if versions and (_origin_kind(u) != "dropbox" or not _user_ids(u) & own_ids):
                    perhaps |= {p for p in _edited_paths(u) if versions[0] < since(p) < versions[1]}
        for p in _written_paths(u):
            if _is_own_save(u, own_ids):
                own.setdefault(p, []).append((start, end, versions))
            else:
                later = not isinstance(u.get("toV"), int) or u["toV"] > compared.get(p, 0)
                web.setdefault(p, []).append(
                    (_update_times(u)[0], end, versions, later) if p in waiting else
                    (start, end, versions, is_new and later))
    oldest = min((u["fromV"] for u in updates if isinstance(u.get("fromV"), int)), default=float("inf"))
    return None if first is None else {
        "web": web, "own": own, "from": first, "changed": changed, "perhaps": perhaps,
        "seen": lambda p: max(waiting.get(p, cached) or 0, seen.get(p, 0)),
        "covers": lambda p: cached is not None and since(p) >= oldest}


def _unsent(rel, mtime, based, spans):
    """Does a local file hold a save that Overleaf never received? "yes" only
    when it is certain: nobody edited the file on Overleaf in the half hour
    before it was written (so Dropbox cannot have delivered it) and no save of
    ours has arrived there since, or just before (HISTORY_MERGE_SECONDS). "no"
    when one has arrived since (of two quick saves it may be the first: see
    _check_unsent), else "maybe". One that came much later may be from another
    computer, while Dropbox is off here.

    `based`: the file is known to differ from what Overleaf had at the last
    synced version, so only later web edits can have been delivered."""
    if spans is None or mtime is None:
        return "maybe"
    own = spans["own"].get(rel, ())
    arrived = [start for start, end, _ in own if end >= mtime]
    if arrived:
        return "no" if min(arrived) <= mtime + OWN_SAVE_DELAY_SECONDS else "maybe"
    if any(end >= mtime - HISTORY_MERGE_SECONDS for _, end, _ in own):
        return "maybe"
    # The page has to reach back to that save, or its arrival is not listed.
    reach = mtime if based and spans["covers"](rel) else mtime - DROPBOX_DELIVERY_SECONDS
    if spans["from"] > reach:
        return "maybe"
    delivered = any(start + DROPBOX_FASTEST_SECONDS <= mtime and end >= mtime - DROPBOX_DELIVERY_SECONDS
                    for start, end, _, is_new in spans["web"].get(rel, ()) if is_new or not based)
    return "maybe" if delivered else "yes"


# A save of ours that reached Overleaf later than this after the local file was
# written is taken for one from another computer.
OWN_SAVE_DELAY_SECONDS = 600


HISTORY_MAX_QUESTIONS = 10  # per pull; as a rule one for each file in question


def _check_unsent(verdict, rel, local, mtime, spans, version, ask):
    """The answer of _unsent, checked against the texts in Overleaf's history.
    `local`: digest of the local file. `version`: one more save of ours, which
    the page may no longer list, or None. ask(rel, from, to) returns the digests
    of the file at two versions, or None when there is no answer. Returns (unsent,
    digest of the text of our last save). The digest is None when that text is
    not known, or when somebody else had changed the file before that save: made
    on another computer, it can hold their text, and the local file does not."""
    if verdict == "yes":
        # Nobody has to have saved the file here. When a whole project comes to
        # this computer, every file gets the time of that, and holds the text
        # that Overleaf had until the next web edit.
        since = [versions for _, end, versions, _ in spans["web"].get(rel, ()) if versions and end >= mtime]
        texts = ask(rel, *since[-1]) if since else None
        return "no" if texts and texts[0] == local else "yes", None
    # The first of two quick saves arrives after the second was written here,
    # and the second may still be on its way.
    saves = {version: version - 1} if version else {}
    saves.update({versions[1]: versions[0] for _, end, versions in spans["own"].get(rel, ())
                  if versions and end >= mtime})
    order, last = sorted(saves), None
    others = any(versions and spans["seen"](rel) < versions[1] <= order[-1]
                 for _, _, versions, _ in spans["web"].get(rel, ())) if order else True
    # The last one, as a rule; the first if others came from another computer.
    for to_v in [*order[-1:], *order[:-1]][:3]:
        texts = ask(rel, saves[to_v], to_v)
        if texts is None:
            return "maybe", None
        last = last or texts[1]
        if local in texts:
            return "no", None
    return "yes" if 0 < len(order) <= 3 else "maybe", None if others else last


def _saved_elsewhere(updates, own_ids, folder, base, gone, compared):
    """Paths of our own Dropbox saves that this computer does not have yet:
    saved on another computer while Dropbox here is paused or catching up. A
    save made here would have a local file about as new as the update, and not
    the very one that was `compared` with a version before it (_compared_files)."""
    out = set()

    def untouched_since_before(update, rel, path):
        mtime_ns, size, digest, version = compared.get(rel) or (0, 0, "", 0)
        from_v, to_v = update.get("fromV"), update.get("toV")
        if not version or not isinstance(from_v, int) or not isinstance(to_v, int):
            return False
        # An entry that began earlier can have grown by a save of another file.
        if from_v < version and (to_v <= version or _edited_paths(update) != {rel} or update.get("project_ops")):
            return False
        # The time as well: an edit that was undone here has the old text again.
        return _file_stamp(path) == [mtime_ns, size] and _digest(rel, _read_bytes(path)) == digest
    for u in updates:
        start, end = _update_times(u)
        if end is None or not _is_own_save(u, own_ids):
            continue
        for rel in _edited_paths(u):
            if rel in gone:
                continue
            path = pathlib.Path(folder) / rel
            try:
                if path.stat().st_mtime < start - OWN_SAVE_DELAY_SECONDS or untouched_since_before(u, rel, path):
                    out.add(rel)
            except OSError:
                # Missing here. If we ever compared it, it was deleted here.
                if time.time() - end > 120 and rel not in base:
                    out.add(rel)
    return out


PUT_HERE_SECONDS = 120


def _put_here_just_now(path):
    """Was a file with an older time put here in the last two minutes, as in `sed
    -i.bak ... main.tex; pdflatex main; mv main.tex.bak main.tex`? Then a newer
    save on Overleaf may be the one that was undone here, and the undo is still on
    its way. A changed attribute looks the same, so this is only a reason to wait.
    On Windows st_ctime is the time of creation, and `mv` does not show."""
    try:
        st = os.stat(str(path))
    except OSError:
        return False
    return st.st_ctime - st.st_mtime > 2 and -60 < time.time() - st.st_ctime < PUT_HERE_SECONDS


# -------- web edits that a later Dropbox save replaced --------
#
# Overleaf does not merge a file that arrives through Dropbox; it replaces its
# own copy. A web edit made after our last probe and before that upload is
# processed is therefore undone, on Overleaf as well as here. It cannot be
# prevented from this side, but it leaves a trace in /updates: a web edit of a
# file followed by a Dropbox save of the same file. The history still has the
# text, so it can be saved and reported instead of vanishing silently.

OVERWRITTEN_MAX_CHECKS = 5  # one to five requests each


def _op_paths(update, name, since, waiting):
    """The LaTeX files that the "add" or "remove" operations of an update name,
    without those before version `since`, or before the one in `waiting`."""
    ops = [(_norm_overleaf_path(op[name].get("pathname")), op.get("atV"))
           for op in update.get("project_ops") or [] if isinstance(op, dict) and isinstance(op.get(name), dict)]
    return {p for p, at_v in ops if _is_latex_path(p)
            and (not isinstance(at_v, (int, float)) or at_v >= waiting.get(p, since))}


SAVERS_MAX_QUESTIONS = 20  # per refresh


def _savers_in(project_id):
    """savers(update, path): the user ids of those who changed a file in an entry
    of the history. Overleaf lists the users of an entry for all of its files
    together, and puts saves of several people into one; /diff tells them apart."""
    known = {}

    def savers(u, path):
        users = _user_ids(u)
        if len(users) < 2 or _edited_paths(u) <= {path}:
            return users
        at = path, u["fromV"], u["toV"]
        if at not in known and len(known) < SAVERS_MAX_QUESTIONS and None not in known.values():
            known[at] = fetch_doc_authors(project_id, *at)
        return known.get(at) or users
    return savers


def _dropbox_after_web(updates, own_ids, cached, waiting):
    """[(path, edits, update, deleted)], oldest first: LaTeX files whose web edits
    were followed by a Dropbox save (`update`; `deleted` when it deleted the file,
    which is also how a rename arrives), since version `cached`, or since the one
    in `waiting` (see _left_files). `edits`: [(from_version, end_time, added,
    update)], where `added` says that the edit added the file, or restored an older
    version of it, and `update` is None unless it came through Dropbox, too. Edits
    that Dropbox had time to deliver before that save are left out: the save was
    made from a text that had them."""
    web, out = {}, []
    for u in reversed(updates):
        from_v, to_v = u.get("fromV"), u.get("toV")
        if not isinstance(from_v, int) or not isinstance(to_v, int):
            continue
        paths, added, removed = (
            {p for p in found if _is_latex_path(p) and to_v > waiting.get(p, cached)}
            for found in (_edited_paths(u), *(_op_paths(u, op, cached, waiting) for op in ("add", "remove"))))
        if _origin_kind(u) == "dropbox":
            saved_at, own = _update_times(u)[0], _is_own_save(u, own_ids)
            for p in sorted((paths | removed) & set(web)):
                edits = [e for e in web.pop(p)
                         if None in (e[1], saved_at) or saved_at - e[1] < DROPBOX_DELIVERY_SECONDS]
                if edits:
                    out.append((p, edits, u, p in removed - added))
                if edits and not own and p not in removed | added:
                    web[p] = edits[:]  # a co-author's save that kept them; ours may undo both
            if own:
                continue
        elif _origin_kind(u) in ("history-resync", "history-migration"):
            continue
        for p in removed - added:
            web.pop(p, None)
        for p in paths | added:
            web.setdefault(p, []).append((max(from_v, waiting.get(p, cached)), _update_times(u)[1], p in added,
                                          u if _origin_kind(u) == "dropbox" else None))
    return out


_SENTENCE_END_RE = re.compile(r"(?<=[.?!])\s+|(?<=[.?!][)\]}'\"])\s+|\n+")


def _sentences(text):
    """The sentences of a LaTeX text, white space normalised."""
    parts = (" ".join(p.split()) for p in _SENTENCE_END_RE.split(text.replace("\r\n", "\n")))
    return [p for p in parts if p]


def _moved_back(base, edited, now):
    """The sentences that an edit (base -> edited) moved, if `now` has them in
    the old order again. All three are lists of sentences; one that a text has
    twice, such as \\end{table}, says nothing about the order."""
    import difflib
    once = set.intersection(*({s for s, n in Counter(x).items() if n == 1} for x in (base, edited, now)))
    old, web, new = ([s for s in x if s in once] for x in (base, edited, now))
    if old == web or old != new:
        return []
    steps = difflib.SequenceMatcher(None, old, web, autojunk=False).get_opcodes()
    return [s for op, _, _, start, end in steps if op != "equal" for s in web[start:end]]


def _undone(base, edited, now):
    """What an edit (base -> edited) did that `now` no longer shows: (sentences
    it added that are missing, sentences it removed that are back, and if there
    are none of these, sentences it moved that are in the old place). A sentence
    that was reworded since is neither: whoever did that had seen it. It counts
    as reworded only if a sentence of `now` has all of its numbers and is closer
    to it than to anything that was there before the edit. Table rows differ in
    little else, so for them only the same text counts."""
    import difflib
    texts = _sentences(base), _sentences(edited), _sentences(now)
    b, e, n = (list(dict.fromkeys(x)) for x in texts)
    flat = {k: " ".join(t.split()) for k, t in (("base", base), ("edited", edited), ("now", now))}

    def words(sentence):  # without the braces and signs that many lines share
        return [w for w in sentence.split() if re.search(r"\w", w)]

    def numbers(sentence):
        return set(re.findall(r"\d+(?:[.,]\d+)*", sentence))

    def likeness(x, y):
        return difflib.SequenceMatcher(None, x, y).ratio()
    new = [(words(s), numbers(s)) for s in n if s not in flat["base"]][:200]
    old = [words(s) for s in b if s not in flat["edited"] or s not in flat["now"]][:200]
    to_old = {}

    def reworded(sentence):
        if "&" in sentence.split():
            return False
        web, web_numbers = words(sentence), numbers(sentence)
        differs = set(web).isdisjoint
        for i, (w, w_numbers) in enumerate(new):
            to_web = 0 if differs(w) or not web_numbers <= w_numbers else likeness(web, w)
            if to_web < 0.5:
                continue
            if i not in to_old:
                to_old[i] = max((likeness(o, w) for o in old), default=0)
            if to_web > to_old[i]:
                return True
        return False
    lost = [s for s in e if s not in flat["base"] and s not in flat["now"] and not reworded(s)]
    back = [s for s in b if s not in flat["edited"] and s in flat["now"]]
    return lost, back, [] if lost or back else _moved_back(*texts)


def _overwritten_file():
    """{key: {path: version up to which its web edits were checked, "": texts of
    what was found}}. The texts stay until somebody has been shown them: a hook
    can be killed before it prints, and no later check finds the same again."""
    return pathlib.Path(CACHE_DIR) / "overwritten-seen.json"


def _untold(key):
    entry = _load_json_map(_overwritten_file()).get(key)
    texts = entry.get("") if isinstance(entry, dict) else None
    return [t for t in texts if isinstance(t, str)] if isinstance(texts, list) else []


def _told(report):
    """What a refresh put into `report` has been printed."""
    for key, texts in report.pop("untold", {}).items():
        def change(d):
            entry = d.get(key)
            if isinstance(entry, dict) and isinstance(entry.get(""), list):
                entry[""] = [t for t in entry[""] if t not in texts]
                if not entry[""]:
                    del entry[""]
        _update_json_map(_overwritten_file(), change)


def _late_file():
    """{key: {path: {digest: [version, time, arrived]}}}: texts that were saved here
    and that Dropbox may still bring to Overleaf. `version` is the one the file was
    synced with before a pull replaced the text here; None: no pull has yet.
    `arrived` is Overleaf's version with that text, if it has come there since."""
    return pathlib.Path(CACHE_DIR) / "late.json"


LATE_TEXTS_KEPT = 20  # per file


def _late_texts(key, data=None):
    entry = (_load_json_map(_late_file()) if data is None else data).get(key)
    texts = {p: {t: e for t, e in found.items() if isinstance(e, list) and len(e) == 3
                 and isinstance(e[0], (int, type(None))) and _fresh(e[1], DROPBOX_DELIVERY_SECONDS)}
             for p, found in entry.items() if isinstance(found, dict)} if isinstance(entry, dict) else {}
    return {p: found for p, found in texts.items() if found}


def _note_late_texts(key, digests, version=None, pulled=None, arrived=None):
    """`digests`: {path: digest of the text that is here now}. With `version`, a
    pull is about to replace it by the text `pulled`. The text can still be on its
    way to Overleaf, and so can those that were here before it. When one of them
    arrives there, it undoes the web edit that was pulled over it. `arrived`:
    Overleaf's version with the text, when that has happened."""
    now = time.time()

    def change(d):
        for other in list(d):
            d[other] = _late_texts(other, d)
            if not d[other]:
                del d[other]
        entry = d.setdefault(key, {})
        for rel, digest in digests.items():
            texts = {t: [version, now, None] if e[0] is None and version is not None and arrived is None else e
                     for t, e in entry.get(rel, {}).items() if t not in (digest, pulled)}
            first = entry.get(rel, {}).get(digest, [None])[0]
            if version is None or first is None:
                first = version   # else the first time counts: later web edits are at risk as well
            entry[rel] = dict([*texts.items(), (digest, [first, now, arrived])][-LATE_TEXTS_KEPT:])
    _update_json_map(_late_file(), change)


def _note_local_saves(key, folder, stamps):
    """Several quick saves of one file reach Overleaf one after the other, and a
    pull sees only the last of them. So each call that may write a file notes the
    text that it finds there. `stamps`: see _latex_snapshot."""
    recent = [p for p, stamp in stamps.items() if stamp and _fresh(stamp[0] / 1e9, DROPBOX_DELIVERY_SECONDS)]
    if not recent:
        return
    recent = sorted(recent, key=stamps.get, reverse=True)[:200]  # a command can name the whole project
    noted, new = _late_texts(key), {}
    for path, rel in _overleaf_names(key, folder, recent, {}).items():
        try:
            digest = _digest(rel, _as_overleaf_reads(_read_bytes(path))) if rel else None
        except OSError:
            continue
        # A text that a pull had replaced and that is here again was put back on purpose.
        if digest and noted.get(rel, {}).get(digest, [0])[0] is not None:
            new[rel] = digest
    if new:
        _note_late_texts(key, new)


def _newest_own_save(updates, rel, own_ids):
    return next((u for u in updates if _is_own_save(u, own_ids) and rel in _edited_paths(u)), None)


def _late_arrivals(project_id, key, folder, new, own_ids):
    """{path: version from which its web edits are at risk again}: files whose
    newest save of ours is a text that a pull has replaced here since."""
    out, questions = {}, HISTORY_MAX_QUESTIONS
    for rel, texts in _late_texts(key).items():
        replaced = {digest: version for digest, (version, _, _) in texts.items() if version is not None}
        u = _newest_own_save(new, rel, own_ids)
        try:
            here = _digest(rel, _as_overleaf_reads(_read_bytes(pathlib.Path(folder) / rel)))
        except OSError:
            continue
        # The same text here: somebody has put it back on purpose.
        if u is None or not replaced or here in replaced or not questions:
            continue
        got = fetch_doc_versions(project_id, rel, u.get("fromV"), u.get("toV"))
        questions = questions - 1 if got else 0  # no answer: don't wait for more
        digest = _digest(rel, got[1].encode("utf-8", "replace")) if got else None
        if digest in replaced:
            out[rel] = replaced[digest]
            _note_late_texts(key, {rel: digest}, replaced[digest], arrived=u.get("toV"))
    return out


def _arrived_late(key, paths, updates, own_ids):
    """What _late_arrivals found at an earlier check, for those of `paths` of which
    Overleaf has had no other save of ours since. The copy here still had the web
    edits then, and Dropbox would have brought them back. A pull of the text that
    Overleaf has now replaces that copy, too."""
    late, out = _late_texts(key) if paths else {}, {}
    for rel in paths & set(late):
        u = _newest_own_save(updates, rel, own_ids) or {}
        out.update({rel: version for version, _, arrived in late[rel].values()
                    if None not in (version, arrived) and arrived == u.get("toV")})
    return out


def _maybe_overwritten(key, updates, own_ids, cached, waiting, savers):
    """[(path, from_version, to_version, web_end_time, saved_version, added,
    last_from_version)], the newest first: what _dropbox_after_web finds and was
    not checked before. The web edits are versions from..to, the last of them
    begins at last_from_version, and the save is to..saved (None: it deleted the
    file). Only edits since the last save by the same person (`savers`, see
    _savers_in) are at risk: people have their own text, and what came before that
    save was compared with that one."""
    seen = _load_json_map(_overwritten_file()).get(key)
    seen = seen if isinstance(seen, dict) else {}
    out, harmless = [], {}
    for p, edits, u, deleted in reversed(_dropbox_after_web(updates, own_ids, cached, waiting)):
        if isinstance(seen.get(p), int) and seen[p] >= u["fromV"]:
            continue
        by = savers(u, p)
        if len(by) == 1:
            edits = edits[next((i for i in range(len(edits), 0, -1)
                                if edits[i - 1][3] and savers(edits[i - 1][3], p) == by), 0):]
        if edits and edits[0][0] < u["fromV"]:
            out.append((p, edits[0][0], u["fromV"], edits[-1][1], None if deleted else u["toV"],
                        any(e[2] for e in edits), edits[-1][0]))
        elif u is not updates[0]:  # that one can still grow by another save
            harmless.setdefault(p, u["fromV"])
    harmless = {p: v for p, v in harmless.items() if p not in {f[0] for f in out}}
    if harmless:
        _update_json_map(_overwritten_file(), lambda d: d.__setitem__(key, {**(d.get(key) or {}), **harmless}))
    return out


def _find_overwritten(project_id, key, folder, updates, own_ids, ops, cached, waiting, zip_bytes, report, savers,
                      unsettled=(), version=0, listed=0):
    """Add report["overwritten"] = {path: [{"copy", "lost", "back", "moved", "gone"}]}
    for web edits that a Dropbox save undid, the newest first. `copy` holds the
    web text; it is None when it could not be saved. Without "lost", "back" and
    "moved" (see _undone), Overleaf's history could not be read and only the times
    say so. `gone`: the file was not saved, but deleted or renamed. `unsettled`:
    files that this refresh left as they are here, although Overleaf's version is
    newer. `version` is Overleaf's version that the zip has at least. `listed`:
    where the usual page of the history begins; of older pairs, those beyond the
    limit are left out without a word."""
    found = _maybe_overwritten(key, updates, own_ids, cached, waiting, savers)
    if not found:
        return
    done, checked = {}, 0
    skipped = set()
    with _open_zip(zip_bytes) as z:
        for rel, from_v, to_v, web_time, saved_v, added, last_v in found:
            name_now = _current_name(rel, ops)
            exists, _, own = ops.get(name_now, (True, None, False))
            gone = saved_v is None or (own and not exists)
            try:
                # The text of a renamed file is in another one.
                now_bytes = (b"\n".join(z.read(n) for n in z.namelist() if _is_latex_path(n)) if gone
                             else z.read(name_now))
            except KeyError:
                continue
            except _DAMAGED:
                skipped.add(rel)  # damaged in the download; looked at again if the version is held
                continue
            done[rel] = max(to_v, done.get(rel, 0))
            checked += 1
            if checked > OVERWRITTEN_MAX_CHECKS:
                if to_v >= listed:
                    skipped.add(rel)
                continue
            local = pathlib.Path(folder) / name_now
            for start in dict.fromkeys((from_v, last_v)):
                texts = fetch_doc_versions(project_id, rel, start, to_v)
                if texts is not None and added:
                    # The history of a file begins when it is added, also when that restored it.
                    before = fetch_doc_versions(project_id, rel, start, start)
                    texts = (before[0] if before else "", texts[1])
                if texts is None:
                    break
                lost, back, moved = _undone(texts[0], texts[1], now_bytes.decode("utf-8", "replace"))
                if lost or back or moved:
                    break
                # Nothing in all, but Dropbox may have delivered an earlier one of
                # these edits: a deletion, say, and the last edit took it back.
            if texts is None:
                # No history. The times still prove one case: Overleaf now
                # holds exactly what was saved here before the web edit.
                try:
                    proven = (web_time is not None and local.stat().st_mtime < web_time
                              and _digest(rel, _read_bytes(local)) == _digest(rel, now_bytes))
                except OSError:
                    proven = False
                if proven:
                    report.setdefault("overwritten", {}).setdefault(
                        rel, [{"copy": None, "lost": [], "back": [], "moved": []}])
                else:
                    skipped.add(rel)
                continue
            if gone:
                back = []  # it may always have been in another file, too
            if (lost or back or moved) and saved_v not in (None, updates[0].get("toV")):
                # What that save still had was taken out later, on purpose.
                after = fetch_doc_versions(project_id, rel, to_v, saved_v)
                if after is not None:
                    then = _undone(texts[0], texts[1], after[1])
                    lost, back = [s for s in lost if s in then[0]], [s for s in back if s in then[1]]
                    moved = moved if any(then) else []
            if not (lost or back or moved):
                if saved_v is not None and saved_v > version:
                    done.pop(rel)  # that save may be newer than the zip: looked at again next time
                continue
            try:
                local_text = _read_bytes(local).decode("utf-8", "replace")
                if not any(_undone(texts[0], texts[1], local_text)):
                    # Still here, or put back; Dropbox will upload it. Unless a later
                    # pull replaces this copy: then it has to be looked at again.
                    if name_now in unsettled:
                        done.pop(rel)
                    continue
            except OSError:
                pass
            try:
                copy = str(_save_conflict_copy(project_id, rel, texts[1].encode("utf-8")))
            except OSError:
                copy = None
            report.setdefault("overwritten", {}).setdefault(rel, []).append(
                {"copy": copy, "lost": lost, "back": back, "moved": moved, "gone": saved_v is None})
    texts = [_overwritten_text(_lost_web_edits(report))] if report.get("overwritten") else []
    if skipped:
        texts.append(
            f"[overleaf-sync-now] {_names(skipped)}: a web edit was followed by a Dropbox save, and it could "
            f"not be checked whether the save kept it. Compare with the project's History on overleaf.com "
            f"if a web edit seems to be missing.")
        report.setdefault("warnings", []).append(texts[-1])
    if done:
        texts = [*_untold(key), *texts]
        report["untold"] = {key: texts}
        _update_json_map(_overwritten_file(), lambda d: d.__setitem__(
            key, {**(d.get(key) or {}), **done, **({"": texts} if texts else {})}))


# -------- web-side file deletes / renames --------
#
# Removed paths and rename sources are recorded in WEB_REMOVED_FILE so the hook
# can block an AI edit that would resurrect the old path through Dropbox. Local
# files are never deleted by this tool; an entry is dropped once the local
# file is gone (Dropbox caught up) or the path exists on Overleaf again.


def _same_file(a, b):
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return False


def _load_web_removed(key):
    entry = _load_json_map(WEB_REMOVED_FILE).get(key)
    return {p: n if isinstance(n, str) else None for p, n in entry.items()} if isinstance(entry, dict) else {}


def _record_web_file_ops(project_id, folder, present, removed, ops, *, key):
    """Merge newly observed web-side removes into the persisted map, clear
    entries whose path exists on Overleaf (`present`), and prune entries whose
    local file is gone. Never deletes local files; a file that is newly
    recorded is copied to backups/ first, because the agent may be told to
    delete it. `ops` (see _replay_file_ops) tells what became of a new name
    since. Returns the current {old_path: new_path_or_None} map."""
    folder = pathlib.Path(folder)
    before = _load_web_removed(key)

    def name_now(new):
        new = _current_name(new, ops) if new else None
        return new if ops.get(new, (True,))[0] else None   # renamed, then deleted
    entry = {p: name_now(new) for p, new in before.items() if p not in present}
    for path, new in removed.items():
        new = name_now(new)
        # Intro.tex -> intro.tex on a disk that ignores case: one file, still
        # there, and "delete the old one" would delete the new one.
        twins = [q for q in present if q.casefold() == path.casefold()] + ([new] if new else [])
        if not any(_same_file(folder / path, folder / q) for q in twins):
            entry[path] = new
    entry = {p: new for p, new in entry.items() if _path_exists_under(folder, p)}
    if entry != before:
        def change(d):
            if entry:
                d[key] = entry
            else:
                d.pop(key, None)
        _update_json_map(WEB_REMOVED_FILE, change)
    fresh = {path: new for path, new in entry.items() if before.get(path, "\0") != new}
    for path in fresh:
        try:
            _save_aside("backups", project_id, _stamp(), path, _read_bytes(folder / path))
        except OSError:
            pass
    if fresh:
        print(
            f"[overleaf-sync-now] WARN: a local copy still exists in {folder} of {_gone_names(fresh)}. "
            f"Nothing was deleted locally. AI edits to such a copy are blocked until Dropbox removes it "
            f"(or you delete it yourself).",
            file=sys.stderr,
        )
    return entry


def _gone_names(removed, limit=5):
    """`removed`: {old path: new path or None}."""
    listed = [f"{_show_name(p)} ({'renamed on Overleaf to ' + _show_name(new) if new else 'deleted on Overleaf'})"
              for p, new in sorted(removed.items())[:limit]]
    return ", ".join(listed) + (f" and {len(removed) - limit} more" if len(removed) > limit else "")


def web_removed_paths(key, folder):
    """The {old_path: new_path_or_None} map of one project. An entry whose
    local file is gone is dropped for good: a file created there later is a
    new file, not the outdated copy."""
    folder = pathlib.Path(folder)
    entry = _load_web_removed(key)
    left = {p: n for p, n in entry.items() if _path_exists_under(folder, p)}
    if left != entry:
        def change(d):
            now = {p: n for p, n in (d.get(key) or {}).items() if p in left or p not in entry}
            if now:
                d[key] = now
            else:
                d.pop(key, None)
        _update_json_map(WEB_REMOVED_FILE, change)
    return left


# -------- what we know about each local file (persisted) --------
#
# extracted.json  {key: {path: [mtime_ns, size, digest, version]}}: Overleaf's
#   text of the file as it was when we last compared the two copies, or when a
#   save of ours last arrived there (_note_own_saves). It tells which side
#   changed since: Overleaf's copy still has that digest = only the local file
#   changed; the local file still has it = it holds no unsent edits. `version`
#   is Overleaf's version of that text. It can be later than the one in
#   versions.json, which is held back while another file has not landed. A text
#   that nobody compared (_note_own_saves) has a fifth element: the version of
#   the last one that was.
# conflicts-pending.json  {key: {path: copy}}: files a full comparison KEPT
#   (local newer than Overleaf's last change), Overleaf's copy saved aside.
# replaced-pending.json  {key: {path: backup}}: files a pull replaced although
#   they held a local save Overleaf had not received.
#   The next agent write to a path in either list is blocked once, even when a
#   Read did the pull, so the agent compares the two versions first.
# pulled-unread.json  {key: {path: {...}}}: see _note_pulled.


def _pending_conflicts_file():
    return pathlib.Path(CACHE_DIR) / "conflicts-pending.json"


def _replaced_file():
    return pathlib.Path(CACHE_DIR) / "replaced-pending.json"


def _extracted_file():
    return pathlib.Path(CACHE_DIR) / "extracted.json"


def _pending(path, key):
    entry = _load_json_map(path).get(key)
    return {p: c for p, c in entry.items() if isinstance(c, str)} if isinstance(entry, dict) else {}


def _update_pending(path, key, add=None, drop=()):
    """Add {path: copy} entries and drop paths for one project."""
    if not add and not drop:
        return

    def change(d):
        entry = dict(d.get(key)) if isinstance(d.get(key), dict) else {}
        for rel in drop:
            entry.pop(rel, None)
        entry.update(add or {})
        if entry:
            d[key] = entry
        else:
            d.pop(key, None)
    _update_json_map(path, change)


def pending_conflicts(key):
    return _pending(_pending_conflicts_file(), key)


def _update_pending_conflicts(key, add=None, drop=()):
    _update_pending(_pending_conflicts_file(), key, add, drop)


def _file_stamp(path):
    try:
        st = os.stat(str(path))
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def _digest(rel, content):
    """Hash of a file's content. Overleaf stores text with \\n line endings
    whatever was uploaded, so CRLF and LF copies of a LaTeX file are equal."""
    import hashlib
    if _is_latex_path(rel):
        content = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(content).hexdigest()


def _as_overleaf_reads(content):
    """The bytes under which Overleaf keeps a text file that was saved here: it
    takes what is not UTF-8 for Latin-1 (FileTypeManager.mjs)."""
    try:
        content.decode("utf-8")
        return content
    except UnicodeDecodeError:
        return content.decode("latin-1").encode("utf-8")


EXTRACTED_KEEP_PER_PROJECT = 2000


def _note_own_saves(key, folder, updates, own_ids):
    """Our own saves that came back are Overleaf's text now. Without this the
    text recorded before them would still count as Overleaf's, and a web edit
    that brings exactly that text back (undo, History > Restore) would look like
    no change. Recorded is the local text if it is what arrived, "" if the file
    was saved again since (so it differs for certain), None if that is unclear.
    Only the times say so. That is enough for a file that stays as it is, and
    _extract_files looks at the text before it replaces one."""
    base, compared, inferred = _known_digests(key), _known_versions(key), _inferred_versions(key)
    seen, arrived = _seen_versions(key), {}
    for u in reversed(updates):
        start, end = _update_times(u)
        if end is None or not _is_own_save(u, own_ids):
            continue
        for rel in _written_paths(u) & set(base):
            version, to_v = compared.get(rel, 0), u.get("toV")
            if isinstance(to_v, int) and to_v <= version:
                continue  # the recorded text is a later one
            target = pathlib.Path(folder) / rel
            stamp = _file_stamp(target)
            try:
                digest = _digest(rel, _read_bytes(target))
            except OSError:
                continue
            if stamp is None:
                continue  # it came in between
            mtime = stamp[0] / 1e9
            # Much older than the save: it was made on another computer.
            if digest == base[rel] and rel not in inferred or mtime < start - OWN_SAVE_DELAY_SECONDS:
                continue
            if mtime > end:
                digest = ""
            elif mtime > start or time.time() - mtime < 30:
                digest = None  # it may be an earlier save that arrived
            arrived[rel] = [*stamp, digest, to_v if digest and isinstance(to_v, int) else version,
                            seen.get(rel, 0)]
    _record_extracted(key, arrived)


def _record_extracted(key, stamps):
    if not stamps:
        return

    def change(d):
        entry = dict(d.get(key)) if isinstance(d.get(key), dict) else {}
        for rel, stamp in stamps.items():
            entry.pop(rel, None)
            if stamp:
                entry[rel] = stamp
        d[key] = dict(list(entry.items())[-EXTRACTED_KEEP_PER_PROJECT:])
    _update_json_map(_extracted_file(), change)


def _known_digests(key):
    """{path: digest} from extracted.json. Entries of 0.5 have no digest."""
    entry = _load_json_map(_extracted_file()).get(key)
    return {rel: e[2] for rel, e in (entry or {}).items()
            if isinstance(e, list) and len(e) > 2} if isinstance(entry, dict) else {}


def _versioned_entries(key):
    """The entries of extracted.json that have a version. Read once per question:
    another process can change the file at any moment."""
    entry = _load_json_map(_extracted_file()).get(key) if key else None
    return {rel: e for rel, e in entry.items()
            if isinstance(e, list) and len(e) > 3 and isinstance(e[3], int)} if isinstance(entry, dict) else {}


def _known_versions(key):
    """{path: version} from extracted.json."""
    return {rel: e[3] for rel, e in _versioned_entries(key).items()}


def _inferred_versions(key):
    """_known_versions of the texts that _note_own_saves recorded."""
    return {rel: e[3] for rel, e in _versioned_entries(key).items() if len(e) > 4}


def _seen_versions(key):
    """_known_versions, but of the texts that were compared."""
    return {rel: e[3] if len(e) == 4 else e[4] if isinstance(e[4], int) else 0
            for rel, e in _versioned_entries(key).items()}


def _compared_files(key):
    """{path: [mtime_ns, size, digest, version]} without those that
    _note_own_saves recorded."""
    return {rel: e for rel, e in _versioned_entries(key).items() if len(e) == 4}


PULLED_UNREAD_SECONDS = 6 * 3600
SAME_TURN_SECONDS = 5


def _pulled_file():
    return pathlib.Path(CACHE_DIR) / "pulled-unread.json"


def _note_pulled(key, rels):
    """Remember LaTeX files that a pull rewrote, or that Dropbox brought first,
    until each agent has read them.

    The hook blocks a write when its own refresh rewrote the target, but the
    pull may just as well come from another call: a Read of another file, a
    second agent, `sync`. A whole-file write planned on the old text would then
    replace the web edit with nothing to stop it."""
    rels = [r for r in rels if _is_latex_path(r)]
    if not rels:
        return
    now = time.time()

    def change(d):
        entry = d.get(key) if isinstance(d.get(key), dict) else {}
        entry = {r: e for r, e in entry.items()
                 if isinstance(e, dict) and _fresh(e.get("at"), PULLED_UNREAD_SECONDS, now)}
        for r in rels:
            entry[r] = {"at": now, "readers": [], "glimpsed": [], "blocked": {}}
        d[key] = entry
    _update_json_map(_pulled_file(), change)


def _note_read(key, rels, reader, how="readers"):
    """`reader` has read these files, or a part of them (how="glimpsed")."""
    if not (rels and any(r in (_load_json_map(_pulled_file()).get(key) or {}) for r in rels)):
        return

    def change(d):
        for r in rels:
            e = (d.get(key) or {}).get(r)
            if isinstance(e, dict) and reader not in e.setdefault(how, []):
                e[how].append(reader)
    _update_json_map(_pulled_file(), change)


def _unread_pulls(key, rels, reader, glimpse=False):
    """The paths among `rels` that a pull rewrote and `reader` has not read
    since; with `glimpse`, having seen a part is enough. Each is blocked at most
    twice per reader (calls of one turn count once), so an agent that read the
    file in a way the hook cannot see never gets stuck."""
    entry = _load_json_map(_pulled_file()).get(key)
    entry = entry if isinstance(entry, dict) else {}
    now = time.time()
    hit = []
    for r in rels:
        e = entry.get(r)
        if not isinstance(e, dict) or not _fresh(e.get("at"), PULLED_UNREAD_SECONDS, now):
            continue
        blocks, last = (e.get("blocked") or {}).get(reader) or (0, 0)
        if (reader not in (e.get("readers") or []) and not (glimpse and reader in (e.get("glimpsed") or []))
                and (blocks < 2 or _fresh(last, SAME_TURN_SECONDS, now))):
            hit.append(r)
    if hit:
        def change(d):
            for r in hit:
                e = (d.get(key) or {}).get(r)
                if isinstance(e, dict):
                    blocks, last = e.setdefault("blocked", {}).get(reader) or (0, 0)
                    if not _fresh(last, SAME_TURN_SECONDS, now):
                        e["blocked"][reader] = [blocks + 1, now]
        _update_json_map(_pulled_file(), change)
    return hit


# -------- refresh --------


# A file that changed on Overleaf and is absent from its download is given up
# after this many downloads, but not before Dropbox has had time to bring it.
MISSING_MAX_TRIES = 3
MISSING_GIVE_UP_SECONDS = DROPBOX_DELIVERY_SECONDS


def _held_file():
    return pathlib.Path(CACHE_DIR) / "held.json"


def _missing_tries(key, missing):
    """(how often in a row, for how many seconds) a changed file was absent
    from the zip."""
    tries, first = 0, time.time()

    def change(d):
        nonlocal tries, first
        if missing:
            tries, first = d[key] if isinstance(d.get(key), list) else (0, first)
            tries += 1
            d[key] = [tries, first]
        else:
            d.pop(key, None)
    _update_json_map(_held_file(), change)
    return tries, time.time() - first


def _pending_file():
    return pathlib.Path(CACHE_DIR) / "pending.json"


def _remember_pending(key, report):
    """Keep what a refresh knew to be newer on Overleaf and left there. It is
    still true when the next refresh cannot even ask for the history."""
    now = time.time()
    files = {p: [now, "was not pulled, because the file had just been saved here"]
             for p in report.get("protected") or []}
    files.update({p: [when or now, reason] for p, (when, reason) in (report.get("pending") or {}).items()})
    entry = {"version": _load_versions().get(key), "files": files}
    _update_json_map(_pending_file(), lambda d: d.__setitem__(key, entry) if files else d.pop(key, None))


def _recall_pending(key, wanted=None):
    """report["pending"] of the last refresh, unless a later one got further,
    and those of the `wanted` files (None: any) that were left for later."""
    when = _load_json_map(_probed_file()).get(key)
    when = when if isinstance(when, (int, float)) else None
    left = {p: [when, "was not pulled, because somebody was editing it there"]
            for p in _left_files(key) if wanted is None or p in wanted}
    entry = _load_json_map(_pending_file()).get(key)
    if not isinstance(entry, dict) or entry.get("version") != _load_versions().get(key):
        return left
    return {**left, **(entry.get("files") or {})}


# A file pulled into the Dropbox folder goes back up to Overleaf, and that
# upload replaces whatever was typed there since the pull. So a file that was
# edited on Overleaf this recently is only pulled for a call that uses it.
BEING_EDITED_SECONDS = 90


def _left_file():
    return pathlib.Path(CACHE_DIR) / "left.json"


def _left_files(key):
    """{path: version its local copy is from} of the files that were left alone
    because somebody was editing them on Overleaf."""
    left = _load_json_map(_left_file()).get(key)
    return {p: v for p, v in left.items() if isinstance(v, int)} if isinstance(left, dict) else {}


def _save_left(key, left):
    _update_json_map(_left_file(), lambda d: d.__setitem__(key, left) if left else d.pop(key, None))


def refresh_project(project_id, folder, *, force=False, report=None, only=None, wanted=None):
    """Version-match refresh. Probes /updates, decides whether a zip download
    is actually needed, and if so extracts only the changed files into folder.

    Returns a short human-readable status string. Raises AuthExpired,
    ProjectNotFound, LinkInDoubt, RateLimited, NetworkUnavailable, OSError or
    RuntimeError for the caller to handle. `only` (a set of paths, with force)
    takes just those files from Overleaf and leaves the sync state alone.
    `wanted` (a set of paths) names the files the caller is about to use:
    another file that somebody is editing on Overleaf right now is left for
    later.

    `report` (a dict), when given, receives
      "pending"   {path: (time of the web change or None, reason)}: files that
                  are known to be newer on Overleaf but did not land locally,
                  or may be (reason None).
                  Set before the download, so it survives an exception.
      "answered"  True once Overleaf has sent the history
      "left"      files left for later that the caller should know about
      "put_here"  a text about files that wait, see _put_here_just_now
      "warnings"  texts for the user and the agent
      "overwritten"  see _find_overwritten
      "untold"    for _told, to be called once the report has been printed
    and what _extract_files did.
    """
    if report is None:
        report = {}
    key = _claim_sync_key(project_id, folder)
    untold = _untold(key)
    if untold:
        report.setdefault("warnings", []).extend(untold)
        report["untold"] = {key: untold}
    if only is not None:
        try:
            latest = (fetch_updates(project_id).get("updates") or [{}])[0].get("toV")
        except RuntimeError:
            latest = None   # not needed to take the file, see _known_versions
        _confirm_link(project_id, folder)
        return _take_files(project_id, key, folder, only, report, latest if isinstance(latest, int) else 0)
    probed = time.time()
    updates = fetch_updates(project_id).get("updates")
    report["answered"] = True
    _confirm_link(project_id, folder)
    if not isinstance(updates, list):
        raise RuntimeError("/updates returned no list of updates")
    updates = [u for u in updates if isinstance(u, dict)]
    if not updates:
        return "empty_history"

    latest_toV = updates[0].get("toV")
    if not isinstance(latest_toV, int):
        raise RuntimeError("/updates response missing toV on latest entry")

    cached_toV = _load_versions().get(key)
    of_05 = _version_of_05(key)
    if not isinstance(cached_toV, int) or of_05 is not None:
        cached_toV = None
    # Defensive: if our cache claims we've synced to a future version, it's
    # either corrupted, seeded from another machine, or Overleaf's history
    # got rewound. Either way, treat it as a first-run bootstrap so we
    # re-anchor against what Overleaf actually has now.
    if cached_toV is not None and latest_toV < cached_toV:
        cached_toV = None
    bootstrap = cached_toV is None

    # Fingerprint sanity gate. If the recent dropbox-origin updates
    # touch pathnames that don't exist locally at all, we're almost certainly
    # syncing the wrong project (right account, valid project, just not the
    # one matching this folder — e.g. a typo'd manual link, a fork, or a
    # name-collision survivor that earlier defenses didn't catch). Warn but
    # proceed. Indeterminate outcomes (no dropbox-origin entries, no
    # pathnames) stay silent.
    fp_warn = _fingerprint_sanity_warn(folder, updates, project_id)
    if fp_warn and latest_toV != cached_toV:
        report.setdefault("warnings", []).append(fp_warn)
    elif fp_warn:
        # Nothing to pull. For somebody who runs `sync` by hand; in `report` it
        # would come back in the hook's note on every tool call.
        print(fp_warn, file=sys.stderr)

    waiting = {} if bootstrap else _left_files(key)
    if not force and latest_toV == cached_toV and not waiting:
        _update_json_map(_probed_file(), lambda d: d.__setitem__(key, probed))
        return "no_change"

    new = []
    all_covered = False
    for u in updates:
        toV = u.get("toV")
        if cached_toV is not None and toV is not None and toV <= cached_toV:
            all_covered = True
            break
        new.append(u)
    own_ids = _own_ids_for(new)
    web = [u for u in new if not _is_own_save(u, own_ids)]
    change_times = _overleaf_change_times(updates)
    if not bootstrap:
        _note_own_saves(key, folder, new, own_ids)
    base = _known_digests(key)

    ops = _replay_file_ops(new, own_ids, since=cached_toV)
    gone_any = {p for p, (exists, _, _) in _replay_file_ops(new, own_ids).items() if not exists}
    web_present = {p for p, (exists, _, own) in ops.items() if exists and not own}
    web_removed = {p: to for p, (exists, to, own) in ops.items() if not exists and not own}
    # Any of these exists on Overleaf now, whoever put it there.
    on_overleaf = ({p for p, (exists, _, _) in ops.items() if exists}
                   | {p for u in new for p in _edited_paths(u)}) - gone_any
    if bootstrap:
        # The page may reach far back. A file saved here after it was removed
        # there is a new file that has not been uploaded yet.
        web_removed = {p: to for p, to in web_removed.items()
                       if not _newer_than(folder, p, (change_times or {}).get("paths", {}).get(p))}

    since = dict(waiting)
    waiting = {_current_name(p, ops): v for p, v in waiting.items()}
    since.update(waiting)  # the history has the edits before a rename under the old name
    known = {_current_name(p, ops) for u in web for p in _edited_paths(u)} | web_present | set(waiting)
    known -= gone_any
    # If the hook runs out of time during the questions, it knows what has changed.
    report["pending"] = {p: ((change_times or {}).get("paths", {}).get(p), "could not be downloaded") for p in known}
    late = {} if bootstrap else _late_arrivals(project_id, key, folder, new, own_ids)
    del report["pending"]
    since.update({p: min(v, since.get(p, v)) for p, v in late.items()})
    elsewhere = set() if force or bootstrap else _saved_elsewhere(
        new, own_ids, folder, base, gone_any, _compared_files(key))
    elsewhere -= set(late)  # not from another computer: the text here is the newer one
    # Looked at again by the next refresh: until then the version is not advanced.
    put_here = {p for p in elsewhere - known
                if all_covered and _put_here_just_now(pathlib.Path(folder) / p)}
    if put_here:
        elsewhere -= put_here
        report["put_here"] = (f"{_names(put_here)} was put here a moment ago, and Overleaf has another save of it; "
                              f"the next sync after two minutes pulls that one if it is still there")
    # None = compare every file: on a first sync, with --force, or when the
    # last synced version is older than this page of the history.
    need_paths = known | elsewhere if (not force and all_covered) else None
    times = (_overleaf_change_times([u for u in updates if not _is_own_save(u, own_ids)]) or {}).get("paths", {})
    left = {} if need_paths is None or wanted is None else {
        p: since.get(p, cached_toV) for p in known - set(wanted)
        if _is_latex_path(p) and -60 < probed - times.get(p, 0) < BEING_EDITED_SECONDS}
    # Once is enough, unless the call searches or compiles the whole project.
    report["left"] = sorted(p for p in left if p not in waiting or not wanted)

    at_risk = {} if bootstrap else _arrived_late(key, known - set(left), updates, own_ids)
    since.update({p: min(v, since.get(p, v)) for p, v in at_risk.items()})

    savers = _savers_in(project_id)
    if need_paths is not None:
        need_paths -= set(left)
        _record_web_file_ops(project_id, folder, on_overleaf, web_removed, ops, key=key)
        # A web edit of a file that was then deleted or renamed here is not to
        # be pulled, but it may be lost.
        if not need_paths and not _maybe_overwritten(key, updates, own_ids, cached_toV, since, savers):
            _save_left(key, left)
            if put_here:
                return f"waiting ({report['put_here']})"
            _record_version(key, latest_toV, probed)
            if left:
                return f"left alone ({_names(left)}; being edited on Overleaf)"
            if ops and any(u.get("project_ops") for u in web):
                # Only web-side deletes (no content to pull). Never report
                # this as a dropbox echo: it is a real web change.
                return (
                    f"web_file_ops (toV {cached_toV}->{latest_toV}; "
                    f"{len(web_removed)} path(s) deleted or renamed on Overleaf)"
                )
            # Only our own saves came back; the local copy already has them.
            return f"dropbox_echo (toV {cached_toV}->{latest_toV})"

    # On a first sync the page also lists edits that arrived here long ago.
    # Their times tell (see _pending_hits); without one, don't count them.
    report["pending"] = {p: (times.get(p), "could not be downloaded") for p in (known | elsewhere) - set(left)
                         if p in times or not bootstrap}
    try:
        zip_bytes = download_zip(project_id)
    except Exception as e:
        if need_paths is None and not force:
            # The history page may not name every file that is out of date here.
            # On a first sync that alone is no reason to block, unless the
            # download is too slow for the hook: then the next try fails as well.
            every = (isinstance(e, DownloadTooSlow) if bootstrap else
                     all(isinstance(u.get("fromV"), int) and u["fromV"] > cached_toV for u in new))
            if every:
                oldest = (change_times or {}).get("default")
                report["pending"] = {**{p: (oldest, None) for p in _local_files(folder) if _is_latex_path(p)},
                                     **report["pending"]}
        raise
    # A bootstrap or full pull compares every file, including ones Overleaf
    # has not changed in a long time. A local file changed after Overleaf's
    # last change to it holds edits Overleaf never received (Dropbox paused,
    # offline edits, an Overleaf Dropbox outage): keep it and save Overleaf's
    # copy aside, instead of reverting it. --force always takes Overleaf's.
    # The same holds for a co-author's Dropbox save, which may in truth be our
    # own (logged in here with another account than the one Dropbox uses).
    if force:
        keep_newer = None
    elif need_paths is None:
        keep_newer = change_times
    else:
        foreign = {p for u in updates if _origin_kind(u) == "dropbox" and not _is_own_save(u, own_ids)
                   for p in _written_paths(u) if p in waiting or u in web}
        keep_newer = change_times and {
            "paths": {p: t for p, t in change_times["paths"].items() if p in foreign}, "default": None}
    # --force implies "user explicitly asked to overwrite" — disable the
    # recent-mtime guard. Otherwise protect files the user just saved from
    # being clobbered before their save has propagated Dropbox -> Overleaf.
    checked_until = of_05 if bootstrap else cached_toV
    n_written, n_unchanged, n_protected = _extract_files(
        zip_bytes, folder, need_paths, protect_recent_seconds=0 if force else PROTECT_RECENT_SECONDS,
        project_id=project_id, key=key, change_times=keep_newer, report=report,
        force=force,
        spans=_edit_spans(updates, own_ids, cached_toV, _load_json_map(_probed_file()).get(key), waiting,
                          {} if bootstrap else _known_versions(key), {} if bootstrap else _seen_versions(key)),
        version=latest_toV, synced=checked_until, waiting=waiting,
    )
    # A replaced text that this pull brings back here: it reached Overleaf just before the download.
    since.update({p: min(v, since.get(p, v)) for p, v in report.pop("came_back", {}).items()})
    if checked_until is not None:
        page = None
        if all(isinstance(u.get("fromV"), int) and u["fromV"] > checked_until for u in updates):
            page = _second_look(fetch_longer_history, project_id)
        elif n_unchanged or report.get("on_its_way"):
            # A text from here may have arrived there just before the download.
            page = _second_look(fetch_updates, project_id)
        # After the pull: it may have replaced the one local copy of such an edit.
        _find_overwritten(project_id, key, folder, page or updates, own_ids, ops, checked_until, since, zip_bytes,
                          report, savers, version=latest_toV,
                          listed=min((u["fromV"] for u in updates if isinstance(u.get("fromV"), int)), default=0),
                          unsettled={*late, *left, *(report.get("protected") or ()), *(report.get("failed") or ())})
    _learn_dropbox_ids(new, updates, own_ids, report)
    in_zip = report.pop("in_zip")
    _record_web_file_ops(project_id, folder, on_overleaf | in_zip,
                         {} if need_paths is not None else
                         {p: to for p, to in web_removed.items() if p not in in_zip}, ops, key=key)
    # Overleaf logs an error while zipping a document and still sends the
    # rest, so a file we know has changed may simply not be there.
    missing = {p for p in (known | elsewhere) - set(left) if p not in in_zip and not _skip_entry(p)}
    if need_paths is None and not bootstrap:
        _warn_vanished(folder, base, in_zip | set(web_removed), change_times, report)

    # Only advance the cached version when EVERY change on Overleaf either
    # landed locally or was saved aside and reported. If a file was protected
    # (local copy saved within the protect window) or could not be written, do
    # NOT claim we're synced to latest_toV: the cheap-probe gate above
    # (latest_toV == cached_toV -> "no_change") would then short-circuit every
    # future sync and the pending web edit would be stranded permanently — the
    # exact silent-staleness this tool exists to prevent. Holding cached_toV
    # makes the next sync try again; files that did land compare equal then.
    failed = report.get("failed") or {}
    pending = {p: (None, reason) for p, (reason, retry) in failed.items() if retry}
    tries, since = _missing_tries(key, missing)
    if missing and (tries < MISSING_MAX_TRIES or since < MISSING_GIVE_UP_SECONDS):
        pending.update({p: (times.get(p), "was missing from Overleaf's download") for p in missing})
    elif missing:
        report.setdefault("warnings", []).append(
            f"[overleaf-sync-now] {_names(missing)} changed on Overleaf, but {tries} downloads in a "
            f"row did not contain it. The local copy may be outdated; compare it with overleaf.com."
        )
    report["pending"] = pending
    _save_left(key, {**left, **{p: v for p, v in waiting.items() if p in pending or p in report["protected"]}})
    held = n_protected or pending or put_here
    label = "bootstrap" if bootstrap else ("forced" if force else "refreshed")
    if not held:
        _record_version(key, latest_toV, probed)
        parts = [f"toV -> {latest_toV}", f"wrote {n_written}", f"unchanged {n_unchanged}"]
    else:
        at = cached_toV if cached_toV is not None else "unsynced"
        parts = [f"wrote {n_written}", f"unchanged {n_unchanged}"]
        if n_protected:
            parts.append(
                f"protected {n_protected} (recent local edits; version held at {at} so the "
                f"pending web change is re-offered on the next sync; `sync --wait` waits until it can be pulled)")
        if pending:
            parts.append(f"not landed: {_names(pending)} (version held at {at}; the next sync tries again)")
    if put_here:
        parts.append(report["put_here"])
    if report.get("conflicts"):
        parts.append(
            f"kept {len(report['conflicts'])} newer local file(s); Overleaf's copies saved under "
            f"{pathlib.Path(CACHE_DIR) / 'conflicts' / project_id}"
        )
    if report.get("backup_dir"):
        parts.append(f"previous local versions backed up to {report['backup_dir']}")
    return f"{label} (" + ", ".join(parts) + ")"


def _names(paths, limit=5):
    """Up to `limit` names, then "and N more"."""
    paths = sorted(paths)
    more = f" and {len(paths) - limit} more" if len(paths) > limit else ""
    return ", ".join(_show_name(p) for p in paths[:limit]) + more


def _newer_than(folder, rel, when):
    try:
        return when is not None and (pathlib.Path(folder) / rel).stat().st_mtime > when
    except OSError:
        return False


def _take_files(project_id, key, folder, only, report, version):
    """`sync --force <file>`: Overleaf's version of just these files. The
    version is left alone, so changes to other files are still pending.
    `version`: Overleaf's latest before the download."""
    zip_bytes = download_zip(project_id)
    with _open_zip(zip_bytes) as z:
        names = {i.filename.lstrip("/") for i in z.infolist()}
    only = {_name_on_overleaf(rel, names, pathlib.Path(folder)) for rel in only}
    n_written, n_unchanged, _ = _extract_files(
        zip_bytes, folder, only, protect_recent_seconds=0,
        project_id=project_id, key=key, report=report, force=True, version=version, synced=_load_versions().get(key))
    absent = only - report.pop("in_zip")
    if absent:
        raise RuntimeError(f"Overleaf's copy of the project has no {_names(absent)}; nothing was changed for it.")
    for rel, (reason, _) in (report.get("failed") or {}).items():
        raise RuntimeError(f"{_show_name(rel)} {reason}.")
    text = f"forced (wrote {n_written}, unchanged {n_unchanged}; only {_names(only)})"
    if report.get("backup_dir"):
        text += f"; previous local version backed up to {report['backup_dir']}"
    return text


def _warn_vanished(folder, base, accounted_for, change_times, report):
    """After a gap longer than one history page, deletes and renames on
    Overleaf are no longer listed. A LaTeX file we once compared with Overleaf
    and that is missing from the full download is probably one of them."""
    oldest = (change_times or {}).get("default")
    lost = [p for p in base if p not in accounted_for and _is_latex_path(p)
            and _path_exists_under(folder, p) and not _newer_than(folder, p, oldest)]
    if lost:
        report.setdefault("warnings", []).append(
            f"[overleaf-sync-now] {_names(lost)} exists here but no longer on Overleaf (deleted or "
            f"renamed there?). Editing it would create it on Overleaf again; ask the user first."
        )


def _learn_dropbox_ids(new, page, own_ids, report):
    """A save made here that shows up on Overleaf under a user id we took for
    somebody else: that id is ours too (Overleaf's Dropbox link belongs to
    another account than the login). Remember it, or every save of ours would
    look like a co-author's. If a save under an id of ours arrived after the
    file was written, that was the one: a co-author may have changed the file
    and changed it back."""
    if not own_ids:
        return
    sent = report.pop("sent_from_here", {})
    for u in page:
        if _origin_kind(u) == "dropbox" and _user_ids(u) & own_ids:
            for p in _written_paths(u) & set(sent):
                if (_update_times(u)[1] or 0) >= sent[p]:
                    del sent[p]
    for u in new:
        users = _user_ids(u)
        start, end = _update_times(u)
        if _origin_kind(u) != "dropbox" or len(users) != 1 or users <= own_ids or end is None:
            continue
        if any(start - 3600 <= sent[p] <= start for p in _written_paths(u) if p in sent):
            _update_json_map(_account_file(), lambda d, ours=sorted(users): d.__setitem__(
                "dropbox_ids", [*(d.get("dropbox_ids") or []), *ours][-5:]))
            own_ids = own_ids | users


BACKUP_KEEP_DAYS = 30
# A file saved here this recently is not overwritten yet: it may still be on
# its way to Overleaf.
PROTECT_RECENT_SECONDS = 30


def _stamp():
    return time.strftime("%Y%m%d-%H%M%S")


def _save_aside(kind, project_id, stamp, rel, content):
    """Write `content` to <DATA_DIR>/<kind>/<project>/<stamp>/<rel> (kind is
    "backups" or "conflicts") and return the path. Never overwrites an
    earlier copy: a second copy in the same second gets a .1, .2, ... suffix.
    Files are user-only (0o600) on POSIX, like everything under DATA_DIR."""
    root = pathlib.Path(CACHE_DIR) / kind / project_id / stamp
    dest = root.joinpath(*[p for p in rel.split("/") if p not in ("", ".", "..")])
    n = 0
    candidate = dest
    _make_data_dir()
    candidate.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            # Creating the file takes the name; another process may be saving
            # its copy of the same file in the same second.
            open(candidate, "xb", opener=_private_opener).close()
            break
        except FileExistsError:
            n += 1
            candidate = dest.with_name(f"{dest.name}.{n}")
    tmp = _unique_tmp_path(candidate)
    try:
        with open(tmp, "xb", opener=_private_opener) as f:
            f.write(content)
        _replace_with_retry(tmp, candidate)
    except Exception:
        for path in (tmp, candidate):
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return candidate


def _drop_aside(path):
    """Delete a copy made by _save_aside, and the folders made for it."""
    try:
        os.unlink(path)
        os.removedirs(os.path.dirname(path))  # those that are empty now
    except OSError:
        pass


def _save_conflict_copy(project_id, rel, content):
    """_save_aside under conflicts/, reusing an identical copy of the same file:
    a write that is retried while the conflict lasts must not pile them up."""
    root = pathlib.Path(CACHE_DIR) / "conflicts" / project_id
    name = pathlib.PurePosixPath(rel)
    try:
        for d in sorted(root.iterdir(), reverse=True)[:50]:
            for p in sorted((d / name.parent).glob(glob.escape(name.name) + "*")):
                if p.stat().st_size == len(content) and p.read_bytes() == content:
                    return p
    except OSError:
        pass
    return _save_aside("conflicts", project_id, _stamp(), rel, content)


def _prune_backups(project_id):
    """Delete this project's backup snapshots older than BACKUP_KEEP_DAYS.
    Conflict copies are never pruned automatically."""
    root = pathlib.Path(CACHE_DIR) / "backups" / project_id
    cutoff = time.time() - BACKUP_KEEP_DAYS * 86400
    try:
        for d in root.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def _decide(web, base, local, mtime, *, now, protect, kept, last_change):
    """What to do with one file whose local and Overleaf copies differ.
    `web`, `base` and `local` are digests (base: Overleaf's text when the two
    were last compared, or None; local: None when the file does not exist).

      "local"    only the local file changed since: leave it, nothing to pull
      "pull"     take Overleaf's version
      "protect"  saved locally within the last `protect` seconds: try later
      "keep"     changed locally after Overleaf's last change: keep both
    """
    if base == web:
        return "local"
    if local is None or local == base:
        return "pull"
    # A clock that is a little fast on a network drive gives a small negative
    # age; an mtime far in the future says nothing about "just saved".
    if -60 < now - mtime < protect:
        return "protect"
    if kept or (last_change is not None and mtime > last_change):
        return "keep"
    return "pull"


def _local_only(rel):
    """True for a path that must never come from Overleaf, by any name under
    which a disk finds it: macOS and Windows ignore case, Windows also a period
    or space at the end, and HFS+ characters that cannot be seen."""
    names = {"".join(c for c in _nfc(part).casefold() if c.isprintable()).rstrip(". ")
             for part in pathlib.PurePath(rel).parts}
    # Our own marker and opt-out file are per machine: a copy on Overleaf may
    # come from a machine that linked another project, and must not switch the
    # hook off in every collaborator's folder. Overleaf ignores .git in what
    # Dropbox sends it, so a .git here was made in the web editor. Written over
    # the user's own repository, its config could run a command at the next
    # `git status`.
    return not names.isdisjoint((PROJECT_MARKER, IGNORE_MARKER, ".git"))


def _skip_entry(rel):
    """Zip entries never written into the project folder."""
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or _local_only(rel):
        return True
    # The settings of an editor or an agent (.vscode, .claude) can run a command, too.
    # A LaTeX file cannot, and Overleaf does take it back from Dropbox, so it is
    # pulled and guarded in a dot folder too.
    return not _is_latex_path(rel) and any(p.startswith(".") and p != ".." for p in parts[:-1])


def _write_file(target, content, stamp):
    """Atomically replace `target`. False when it no longer has `stamp`: it was
    saved after we read it, and that save is in no backup."""
    target.parent.mkdir(parents=True, exist_ok=True)
    # Same concurrency contract as _atomic_write_text: per-process,
    # per-thread unique tmp name plus retry on Windows transient
    # ACCESS_DENIED. The name starts with a dot: a temp file that a killed pull
    # leaves in the Dropbox folder is then ignored by Overleaf.
    hidden = target.with_name(f".{target.name}")
    try:
        # A later pull of the same file removes it. A new one may belong to a
        # pull that is running now, where the disk has no locks.
        for left in target.parent.glob(f"{glob.escape(hidden.name)}.tmp-*-{'[0-9a-f]' * 8}"):
            if time.time() - left.stat().st_mtime > 600:
                left.unlink()
    except OSError:
        pass
    tmp = _unique_tmp_path(hidden)
    try:
        with open(tmp, "wb") as f:
            f.write(content)
        if os.name == "posix" and target.exists():
            # The replace would otherwise reset the file's mode to
            # the umask default (a 0600 or read-only file became
            # 0644). Windows keeps no POSIX mode bits to carry over.
            try:
                shutil.copymode(str(target), str(tmp))
            except OSError:
                pass
        if _file_stamp(target) != stamp:
            tmp.unlink()
            return False
        _replace_with_retry(tmp, target)
        return True
    except BaseException:  # also Ctrl-C
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _case_collisions(names, folder):
    """Names that differ only in case (or Unicode form) and would be one file
    on this disk: writing one would overwrite the other."""
    groups = {}
    for n in names:
        groups.setdefault(_nfc(n).casefold(), []).append(n)
    clash = {n for group in groups.values() if len(group) > 1 for n in group}
    return clash if clash and _case_insensitive(folder) else set()


def _case_insensitive(folder):
    """Does this folder's disk treat Main.tex and main.tex as one file?"""
    for f in [folder, *folder.parents]:
        if f.name.swapcase() != f.name:
            return _same_file(f, f.with_name(f.name.swapcase()))
    return os.name == "nt"


def _extract_files(zip_bytes, folder, paths, protect_recent_seconds=PROTECT_RECENT_SECONDS, *,
                   project_id, key=None, change_times=None, report=None,
                   force=False, spans=None, version=0, synced=None, waiting=None):
    """Extract files from zip into folder. `paths` is either a set of relative
    pathnames (no leading slash) or None to extract every entry.

    Writes only when file contents differ from what's on disk — keeps Dropbox
    upload pressure (and Overleaf's resulting merge-queue load) at zero when
    the zip content matches local. _decide says what happens to a file that
    differs; `force` always takes Overleaf's version.

    Before any overwrite the previous local bytes are copied to
    <DATA_DIR>/backups/<project>/<timestamp>/<path>.

    `change_times` (see _overleaf_change_times) turns on keep-both: a
    differing local file whose mtime is newer than Overleaf's last change to it
    holds local edits Overleaf never received. It is kept, and Overleaf's copy
    goes to <DATA_DIR>/conflicts/<project>/<ts>/. `spans` (see _edit_spans)
    tells whether a file that is replaced held such edits. `version` is
    Overleaf's version that the zip has at least, `synced` the one before this pull.

    One file that cannot be read or written does not stop the others.

    `report` (a dict) receives
      "written"     paths
      "conflicts"   {path: copy of Overleaf's version}, local file kept
      "protected"   paths saved locally a moment ago, not touched
      "web_copies"  {path: copy of Overleaf's version} for protected files
      "replaced"    {path: backup} of files that held unsent local edits
      "unsure"      paths that were replaced and may have held some
      "failed"      {path: (reason, retry)}: not landed; retry = hold the version
      "backup_dir", "warnings", "in_zip" (every path in the zip) and
      "sent_from_here" ({path: mtime}, for _learn_dropbox_ids).

    Returns (n_written, n_unchanged, n_protected).
    """
    folder = pathlib.Path(folder).resolve()
    key = key or project_id
    stamp = _stamp()
    if report is None:
        report = {}
    for name, empty in (("written", []), ("conflicts", {}), ("protected", []), ("web_copies", {}),
                        ("replaced", {}), ("unsure", []), ("failed", {}), ("backup_dir", None),
                        ("in_zip", set()), ("sent_from_here", {})):
        report.setdefault(name, empty)
    base = _known_digests(key)
    kept = pending_conflicts(key)
    old_stamps = _load_json_map(_extracted_file()).get(key)
    old_stamps = old_stamps if isinstance(old_stamps, dict) else {}
    inferred = _inferred_versions(key)
    questions = HISTORY_MAX_QUESTIONS
    seen = {}       # what to record: {rel: [mtime_ns, size, digest of Overleaf's text, version]}
    n_unchanged = 0
    outside, equal, delivered, noted = [], [], [], []
    fatal = None

    def fail(rel, reason, existed):
        # Only a LaTeX file that is there and outdated is worth holding the
        # version for (and with it a download on every probe). A figure that is
        # open in a viewer, or a name this disk cannot store, is reported
        # once; Dropbox delivers it later if it can.
        report["failed"][rel] = (reason, existed and _is_latex_path(rel))
        print(f"[overleaf-sync-now] SKIP {_show_name(rel)}: {reason}.", file=sys.stderr)

    def ask(rel, from_v, to_v):
        nonlocal questions
        texts = fetch_doc_versions(project_id, rel, from_v, to_v) if questions else None
        questions = questions - 1 if texts else 0  # no answer: don't wait for more
        return texts and [_digest(rel, t.encode("utf-8", "replace")) for t in texts]

    def no_copy(e):
        return (f"Overleaf's version could not be saved in {pathlib.Path(CACHE_DIR) / 'conflicts'} "
                f"({e.strerror or e})")

    def last_end(whose, rel):
        return max((span[1] for span in spans[whose].get(rel, ())), default=0)

    def put_off(rel, content):
        report["protected"].append(rel)
        try:
            report["web_copies"][rel] = str(_save_conflict_copy(project_id, rel, content))
        except OSError as e:
            print(f"[overleaf-sync-now] {_show_name(rel)}: {no_copy(e)}.", file=sys.stderr)

    with _open_zip(zip_bytes) as z:
        entries = [(i, i.filename.lstrip("/")) for i in z.infolist() if not i.is_dir()]
        report["in_zip"].update(rel for _, rel in entries)
        clash = _case_collisions([rel for _, rel in entries], folder)
        for info, rel in entries:
            if paths is not None and rel not in paths:
                continue
            if _skip_entry(rel):
                continue
            target = (folder / rel).resolve()
            try:
                # A link, or a short name on Windows (GIT~1), can lead there too.
                if _local_only(target.relative_to(folder)):
                    continue
            except ValueError:
                outside.append(rel)
                continue
            try:
                new_content = z.read(info)
            except _DAMAGED:
                fail(rel, "was damaged in Overleaf's download", True)
                continue
            if rel in clash:
                try:
                    copy = _save_conflict_copy(project_id, rel, new_content)
                except OSError as e:
                    fail(rel, f"has the same name as another file here except for case, and {no_copy(e)}", False)
                    continue
                report.setdefault("warnings", []).append(
                    f"[overleaf-sync-now] {_show_name(rel)}: the project has another file whose name "
                    f"differs only in case, and this disk cannot hold both. Neither was changed here; "
                    f"Overleaf's version is saved at {copy}. Rename one of them on overleaf.com.")
                continue
            web = _digest(rel, new_content)
            before = _file_stamp(target)
            old_content = None
            if before is not None:
                try:
                    old_content = _read_bytes(target)
                except OSError as e:
                    # Can't back it up, so don't overwrite it.
                    fail(rel, f"can't be read here ({e.strerror or e}), so it can't be backed up and "
                              f"was not overwritten; fix its permissions and sync again", True)
                    continue
            local = None if old_content is None else _digest(rel, old_content)
            mtime = before[0] / 1e9 if before else None
            if local == web:
                n_unchanged += 1
                equal.append(rel)
                if local != base.get(rel):
                    report["sent_from_here"][rel] = mtime
                    # Somebody else's change, and Dropbox was faster than we:
                    # as new to an agent as one that we pull. If the text
                    # recorded before is not known, it may be a save made here;
                    # before the history page begins, nobody can tell.
                    differs = base.get(rel) is not None
                    later = spans and last_end("web", rel) > last_end("own", rel)
                    if spans and (differs and not spans["covers"](rel) or rel in spans["changed"] and (
                            differs or later) or rel in spans["perhaps"] and differs and later):
                        delivered.append(rel)
                seen[rel] = [*before, web, version]
                continue
            known = base.get(rel)
            if known is None and before is not None and old_stamps.get(rel) == before:
                known = local  # an entry of 0.5: the file is as we wrote it
            keep = rel in kept
            unsent, arrived = None, False   # arrived: Overleaf's history has the text that is here
            if (local is not None and spans and _is_latex_path(rel) and not force
                    and not -60 < time.time() - mtime < protect_recent_seconds):
                # What only the times say is checked before the file is replaced.
                verdict = _unsent(rel, mtime, known is not None, spans) if local != known else (
                    "no" if rel in inferred else None)
                if verdict == "no" or verdict == "yes" and known is None:
                    as_sent = _digest(rel, _as_overleaf_reads(old_content))
                    unsent, sent = _check_unsent(verdict, rel, as_sent, mtime, spans,
                                                 inferred.get(rel) if local == known else None, ask)
                    arrived = unsent == "no"
                    if unsent == "yes":
                        known = sent
            if known == web and mtime is not None and spans and (
                    unsent or _unsent(rel, mtime, True, spans)) != "yes":
                # Changed on Overleaf and changed back. Dropbox may have brought
                # the text in between, so the local file is not simply newer.
                if rel in spans["changed"]:
                    known = None
                elif not spans["covers"](rel):
                    # The same may have happened before the history page begins,
                    # or the save never left this computer: keep both.
                    known, keep = None, True
            if force:
                action = "pull"
            else:
                last = None
                if change_times is not None:
                    last = change_times["paths"].get(rel, change_times["default"])
                action = _decide(web, known, local, mtime, now=time.time(),
                                 protect=protect_recent_seconds, kept=keep, last_change=last)
            if action == "local":
                n_unchanged += 1
                if before:
                    seen[rel] = [*before, web, version]
                continue
            if action == "protect":
                put_off(rel, new_content)
                print(
                    f"[overleaf-sync-now] SKIP {_show_name(rel)}: local modified {time.time() - mtime:.0f}s ago "
                    f"(< {protect_recent_seconds}s protection window). The next sync "
                    f"pulls it once the local save is older than that "
                    f"(`sync --wait` waits for that).",
                    file=sys.stderr,
                )
                continue
            if action == "keep":
                try:
                    copy = _save_conflict_copy(project_id, rel, new_content)
                except OSError as e:
                    fail(rel, f"was changed on both sides; the local file was kept, and {no_copy(e)}", True)
                    continue
                report["conflicts"][rel] = str(copy)
                seen[rel] = [*before, web, version]
                print(
                    f"[overleaf-sync-now] KEPT local {_show_name(rel)}: it differs from Overleaf and "
                    f"was changed locally after Overleaf's last change to it (edits "
                    f"Overleaf never received?). Overleaf's version was saved to {copy}. "
                    f"Compare the two before editing.",
                    file=sys.stderr,
                )
                continue
            backup = None
            if force:
                unsent = "no"
            elif unsent is None:
                unsent = "no" if local == known else _unsent(rel, mtime, known is not None, spans)
            try:
                if old_content is not None:
                    backup = str(_save_aside("backups", project_id, stamp, rel, old_content))
                    # Noted before the file changes: a hook can be killed at any
                    # moment, and the next refresh finds the two copies equal.
                    if unsent == "yes":
                        _update_pending(_replaced_file(), key, add={rel: backup})
                        noted.append(rel)
                    came_back = _late_texts(key).get(rel, {}).get(web, [None])[0]
                    if came_back is not None:
                        report.setdefault("came_back", {})[rel] = came_back
                    # A copy that was pulled a moment ago goes to Overleaf, too.
                    if synced is not None and _is_latex_path(rel) and not arrived and (
                            unsent != "no" or _fresh(mtime, DROPBOX_DELIVERY_SECONDS)):
                        _note_late_texts(key, {rel: _digest(rel, _as_overleaf_reads(old_content))},
                                         (waiting or {}).get(rel, synced), pulled=web)
                        report["on_its_way"] = True
                    _note_pulled(key, [rel])
                landed = _write_file(target, new_content, before)
                if backup:
                    report["backup_dir"] = str(
                        pathlib.Path(CACHE_DIR) / "backups" / project_id / stamp)
                if not landed:
                    put_off(rel, new_content)
                    continue
            except OSError as e:
                import errno
                if backup and _file_stamp(target) == before:
                    _drop_aside(backup)  # nothing was replaced; every retry would add one
                reason = "could not be written here" if backup or before is None else (
                    f"was not pulled, because the backup of the local file could not be saved in "
                    f"{pathlib.Path(CACHE_DIR) / 'backups'}")
                fail(rel, f"{reason} ({e.strerror or e})", before is not None)
                if e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                    fatal = e  # a smaller file may still fit
                continue
            report["written"].append(rel)
            seen[rel] = [*(_file_stamp(target) or (0, 0)), web, version]
            if backup and unsent == "yes":
                report["replaced"][rel] = backup
            elif backup and unsent == "maybe":
                report["unsure"].append(rel)

    if outside:
        report.setdefault("warnings", []).append(
            f"[overleaf-sync-now] WARNING: skipping {_names(outside)}: it leads outside the project "
            f"folder (a symlink?), so Overleaf's version was not pulled.")
    # Also after a failure: what did land has landed.
    _note_pulled(key, report["written"] + delivered)
    _record_extracted(key, seen)
    _update_pending_conflicts(key, add=report["conflicts"], drop=report["written"] + equal)
    # Another pull of a file leaves the entry of the one before: nobody has
    # compared that local save yet. --force says that it is not wanted.
    _update_pending(_replaced_file(), key, add=report["replaced"],
                    drop=[r for r in (report["written"] if force else []) + noted if r not in report["replaced"]])
    if report["backup_dir"]:
        _prune_backups(project_id)
    if fatal is not None:
        # Only what did not land is still pending.
        report["pending"] = {
            **{p: x for p, x in (report.get("pending") or {}).items() if p not in report["in_zip"]},
            **{p: (None, reason) for p, (reason, retry) in report["failed"].items() if retry}}
        raise fatal
    return len(report["written"]), n_unchanged, len(report["protected"])


# -------- project lookup --------
#
# Project resolution flow:
#   1. Walk parents looking for a `.overleaf-project` marker file. A marker
#      travels with a copied, renamed or cloned folder, so one that auto-link
#      wrote for a folder of another name does not decide (_marker_moved_from).
#   2. If the path is under .../Apps/Overleaf/<name>/, resolve <name> against
#      the projects index using the policy resolver (filter trashed/archived;
#      refuse to guess on ambiguity). On a unique match in a list that was
#      fetched just now, write a marker so subsequent calls take the fast path
#      above.
#
# The index keeps the whole record of every project, not {name: id}: names are
# not unique, and a trashed project keeps its name.


def _opted_out_by_env(p):
    """The folder in $OVERLEAF_SYNC_IGNORE that is or holds `p`, else None."""
    for entry in (os.environ.get(IGNORE_ENV) or "").split(os.pathsep):
        if not entry.strip():
            continue
        try:
            ignored = pathlib.Path(_expand_user(entry.strip())).resolve()
        except OSError:
            continue
        if p == ignored or p.is_relative_to(ignored):
            return ignored
    return None


def resolve_project(start, *, verbose=True, allow_disambig_network=True, read_only=False):
    """Resolve `start` (a file or folder path; it need not exist yet) to its
    Overleaf project. Returns a dict:

      folder       linked folder (Path) or, when unresolved under
                   Apps/Overleaf/<name>/, that <name> folder; else None
      project_id   24-hex id on success, else None
      reason       "ok"         resolved (marker or auto-link)
                   "unmanaged"  not under a marker or Apps/Overleaf/<name>/
                   "ignored"    opted out (.overleaf-sync-ignore / $OVERLEAF_SYNC_IGNORE)
                   "auth"       under Apps/Overleaf/<name>/, no valid cookies
                   "none"       ... no living Overleaf project has that name; or
                                (anywhere) a copy of a folder linked by hand
                   "ambiguous"  ... several living projects share that name, or
                                the only matches need the user's word (a
                                numbered folder, characters Dropbox replaced)
                   "network"    ... project list unavailable (network/sandbox)
                   "unreadable" ... Overleaf answered, but its project list
                                could not be read
      name         the <name> folder component, when applicable
      candidates   ambiguous candidate records
      detail       error text for auth/network/unreadable; for "none", why
                   there is no match when it is more than a missing name

    More keys may be present for the message: numbered_base, similar,
    duplicates, trashed and copied_from (see _autolink_resolve).

    `verbose` controls whether diagnostic messages are printed to stderr — the
    hook passes False so repeated keystrokes don't spam. It also refreshes the
    project list to print _linked_project_notes.

    `allow_disambig_network` controls whether ambiguity may be resolved by
    fingerprinting candidates' /updates against local files (costs
    one HTTP per candidate). Hook callers should leave this True since
    auto-link runs at most once per folder before a marker is written.

    `read_only` suppresses the side-effect marker write on a successful
    auto-link. Used by `status` so a diagnostic command doesn't surprise
    the user by creating files.
    """
    res = {"folder": None, "project_id": None, "reason": "unmanaged",
           "name": None, "candidates": [], "detail": None}
    p = pathlib.Path(_expand_user(str(start))).resolve()
    if p.is_file():
        p = p.parent
    ignored = _opted_out_by_env(p)
    if ignored is not None:
        res.update(folder=ignored, reason="ignored", detail=f"listed in ${IGNORE_ENV}")
        return res

    def warn(text):
        if verbose:
            print(f"[overleaf-sync-now] WARN: {text}", file=sys.stderr)

    def resolved(linked, pid):
        res.update(folder=linked, project_id=pid, reason="ok")
        if verbose:
            for note in _linked_project_notes(pid, linked, always=True):
                warn(note)
        return res

    # The project folder `p` is in, and the shared folder that holds all of them.
    folder = _apps_overleaf_folder(p)
    shared = folder.parent if folder else (p if _is_shared_overleaf_folder(p) else None)
    # The opt-out file is for folders that are NOT Overleaf projects. It sits
    # in the Dropbox folder, so it can also reach Overleaf and every
    # collaborator; it therefore never beats a valid marker, and it only
    # applies when the folder name does not resolve to a project (below).
    ignore_at = None
    copy_of = None  # (folder, name it was linked under, project id) of a marker that travelled
    cur = p
    while True:
        if ignore_at is None and (cur / IGNORE_MARKER).exists():
            ignore_at = cur
        marker = cur / PROJECT_MARKER
        if marker.exists():
            meta = _read_marker(marker)
            pid = meta.get("project_id")
            if pid and not (isinstance(pid, str) and _PROJECT_ID_RE.fullmatch(pid)):
                # Markers round-trip through the Dropbox bridge, so anyone
                # with access to the Overleaf project can rewrite them. Only a
                # real 24-hex project id may ever reach a request URL.
                warn(f"ignoring {marker}: project_id {_remote_name(pid)} is not a 24-character "
                     f"hex Overleaf id. Fix it with `overleaf-sync-now link <project_id> {_quoted(cur)}`.")
                pid = None
            if not pid:
                pass
            elif shared is not None and shared.is_relative_to(cur):
                # A marker in the shared folder or above it would claim every
                # project below. Easy footgun if a user ran `link <id>` from
                # the wrong cwd. Skip it so auto-link finds each project.
                warn(f"ignoring {marker}: a marker in the shared Apps/Overleaf/ folder or above it "
                     f"would shadow every project under {shared}. Delete it and let auto-link handle "
                     f"each project, or link one project folder.")
            elif folder is not None and cur != folder:
                # Overleaf maps a project only to Apps/Overleaf/<name>/;
                # a marker below it (written by `link` from a subfolder
                # before 0.5.1) would make refreshes extract project-root
                # paths relative to the subfolder. Skip it and keep
                # walking up to the project folder.
                warn(f"ignoring {marker}: Overleaf maps a project only to {folder}{os.sep}, so a "
                     f"marker in a subfolder would put pulled files in the wrong place. Delete it; "
                     f"{folder} is used instead.")
            elif cur == HOME.resolve():
                warn(f"ignoring {marker}: a link in the home folder would claim every LaTeX file "
                     f"below it. Delete it and link the project's own folder.")
            elif folder is None and _is_auto_marker(meta):
                # Auto-link only ever writes into Apps/Overleaf/<name>/.
                # An apps folder we don't know looks the same when the
                # environment lacks $OVERLEAF_SYNC_APPS_DIR, which was set
                # when the marker was written.
                warn(_maybe_unprotected_overleaf(cur) or
                     f"{cur} is a copy of an Overleaf folder outside Apps/Overleaf (its "
                     f"{PROJECT_MARKER} file came along), so it is left alone. If it should follow "
                     f"project {pid}, run `overleaf-sync-now link {pid} {_quoted(cur)}`.")
            else:
                was = _marker_moved_from(meta, pid, cur)
                if was is None or (_is_auto_marker(meta)
                                   and _still_the_project(meta, was, pid, cur, read_only=read_only)):
                    if ignore_at is not None:
                        warn(f"ignoring {ignore_at / IGNORE_MARKER}: {cur} is linked to Overleaf "
                             f"project {pid}. To opt a real project out, list its folder in "
                             f"${IGNORE_ENV} instead (the file would go to your other computers with "
                             f"the folder).")
                    return resolved(cur, pid)
                copy_of = copy_of or (cur, was, pid)
        if cur.parent == cur:
            break
        cur = cur.parent

    def _ignored():
        res.update(folder=ignore_at, project_id=None, reason="ignored",
                   detail=f"{ignore_at / IGNORE_MARKER} exists")
        return res

    if folder is not None and not folder.is_dir():
        # A project folder that does not exist yet (a new project being
        # created, or a mis-parsed path): nothing local can be stale, and
        # auto-link must not create directories by writing a marker.
        return _ignored() if ignore_at is not None else res
    if folder is not None:
        name = folder.name
        outcome = {}
        pid = _autolink_resolve(
            name, folder, verbose=verbose,
            allow_disambig_network=allow_disambig_network,
            write_marker=not read_only and ignore_at is None, outcome=outcome,
            copy_of=copy_of,
        )
        res.update(folder=folder, name=name)
        if pid:
            if ignore_at is not None:
                warn(f"ignoring {ignore_at / IGNORE_MARKER}: {_remote_name(name)} is the name of "
                     f"an Overleaf project ({pid}). To opt it out anyway, list the folder in "
                     f"${IGNORE_ENV}.")
            return resolved(folder, pid)
        if ignore_at is not None:
            return _ignored()
        res.update(outcome)
        return res
    if ignore_at is not None:
        return _ignored()
    if copy_of is not None:
        # A copy of a hand-linked folder, outside Apps/Overleaf: no folder
        # name to go by, so only the user can say what it is.
        cur, was, pid = copy_of
        res.update(
            folder=cur, name=cur.name, reason="none", copied_from=was,
            detail=f"it is a copy of {_remote_name(was)} beside it: its {PROJECT_MARKER} file "
                   f"was written for that folder (project {pid})",
        )
        warn(f"{cur}: {res['detail']}, so it is not synced. If it should follow the same "
             f"project, run `overleaf-sync-now link {pid} {_quoted(cur)}`; if not, delete its "
             f"{PROJECT_MARKER} file.")
    return res


def _read_marker(marker):
    """The content of a .overleaf-project file; {} when it cannot be read."""
    try:
        with open(marker, encoding="utf-8-sig") as f:  # made by hand on Windows: may have a BOM
            meta = json.load(f)
    except Exception:
        return {}
    return meta if isinstance(meta, dict) else {}


def _is_auto_marker(meta):
    """True for a marker auto-link wrote; `link` and hand-made ones are the
    user's decision."""
    return str(meta.get("source") or "").startswith("auto-link")


def _marker_moved_from(meta, project_id, folder):
    """The name of the folder this marker was written for, when that is not
    `folder`; else None. Overleaf maps folders to projects by name, so a folder
    copied or renamed in Dropbox becomes another project while its marker still
    names the old one: refreshing by that marker would write one paper over
    another.

    A marker from `link` counts as moved only while the folder it was written
    for is still beside this one with the same project. Markers from versions
    before 0.6 hold no folder name. Auto-link stored it as name_at_link_time;
    `link` stored the project's name there, which is mostly the folder's, too.
    If a folder of that name holds the very same marker, time included, this
    one was copied from it."""
    was = meta.get("folder") or meta.get("name_at_link_time")
    if not isinstance(was, str) or not was or _folder_key(was) == _folder_key(folder.name):
        return None
    if not _is_auto_marker(meta):
        original = _marker_beside(was, folder)
        if original.get("project_id") != project_id or not (meta.get("folder") or original == meta):
            return None
    return was


def _marker_beside(was, folder):
    """The marker of the folder `was` next to `folder`; {} without one."""
    return _read_marker(folder.parent / pathlib.PurePath(was).name / PROJECT_MARKER)


def _still_the_project(meta, was, project_id, folder, *, read_only=False):
    """Whether a marker written for the folder `was` still names the right
    project here: yes when the project was renamed on Overleaf and Dropbox
    renamed the folder with it (the marker is then rewritten). When the project
    list cannot be had, the marker is kept for this call and left as it is,
    unless the original is still there, which makes this folder a copy."""
    import requests
    try:
        rec = _index_record_by_id(_fresh_projects_records(), project_id)
    except (AuthExpired, ProjectListUnreadable):
        return False  # the lookup by name reports the reason
    except (RuntimeError, requests.exceptions.RequestException):
        return _marker_beside(was, folder).get("project_id") != project_id
    if rec is None or _folder_key(rec.get("name")) != _folder_key(folder.name):
        return False
    if not read_only:
        try:
            _write_marker(folder, project_id, project_name=folder.name, source=meta["source"])
        except OSError:
            pass  # checked again on the next call
    return True


def _links_file():
    # {project id: time of the last look at its notes (_linked_project_notes),
    #  "<project id> <folder>": time `link` was run for the two on this computer,
    #  "? <project id> <folder>": time no other project had the folder's name}
    return pathlib.Path(CACHE_DIR) / "project-notes.json"


def _link_key(project_id, folder):
    return f"{project_id} {os.path.realpath(str(folder))}"


def _remember_link(key):
    _update_json_map(_links_file(), lambda d: d.__setitem__(key, time.time()))


# That no project has the folder's name does not hold for long: Overleaf makes
# one for a new, copied or renamed folder about a minute after its next upload.
LINK_RECHECK_SECONDS = 300


def _confirm_link(project_id, folder):
    """Raise LinkInDoubt when the marker of an Overleaf folder names a project
    of another name, although one with the folder's name exists. That is the one
    Overleaf syncs with it. Unless `link` was run here, the user need not know:
    Overleaf sends the files of a project to the Dropbox of every member, so a
    co-author can add a marker that names any project of the user. A pull would
    copy that project into a folder others can read, and the real one would not
    be checked any longer. While no project has the folder's name, the marker is
    followed, and the project list is looked at again every few minutes."""
    folder = pathlib.Path(folder)
    if _apps_overleaf_folder(folder) is None:
        return
    known, unrivalled = _load_json_map(_links_file()), "? " + _link_key(project_id, folder)
    links = [link[len(project_id) + 1:] for link in known if link.startswith(f"{project_id} ")]
    name = _folder_key(folder.name)
    # Linked here, or it was before Dropbox was moved to another place. A folder
    # that got another name since is a folder of another project for Overleaf.
    if any(_same_file(f, folder) or (not os.path.isdir(f) and _folder_key(os.path.basename(f)) == name)
           for f in links):
        return

    def has_the_folders_name(records):
        rec = _index_record_by_id(records, project_id) or {}
        return _folder_key(rec.get("name")) == name

    def rivals(records):
        """Ids of the projects that Overleaf may sync with the folder instead.
        One shared read-only counts: Overleaf sends its files here, too."""
        found = _resolve_by_name(folder.name, records)
        if found[0] == "ok":
            return [found[1]]
        return [r["id"] for r in found[1]] if found[0] in ("ambiguous", "similar") else []
    records, fresh = _load_cached_projects_records(), False
    if has_the_folders_name(records):
        return
    if _fresh(known.get(unrivalled), LINK_RECHECK_SECONDS) and not rivals(records):
        return
    try:
        records, fresh = _fresh_projects_records(), True
    except Exception:
        pass  # the stored list has to do
    if has_the_folders_name(records):
        return
    if rivals(records):
        rec = _index_record_by_id(records, project_id)
        what = f"{project_id} ({_remote_name(rec['name'])})" if rec else project_id
        renamed = (
            f"First ask the user whether project {project_id} was renamed on overleaf.com a short while ago. "
            f"If so, Dropbox has not renamed this folder yet: link nothing, wait until it has (10-20 "
            f"minutes), then go on in the folder with the right name. If not, the folder" if rec else
            "The folder")
        raise LinkInDoubt(
            f"Could not tell which Overleaf project {folder} belongs to: its {PROJECT_MARKER} file names "
            f"project {what}, but Overleaf syncs a folder with the project that has its name, which is "
            f"{' or '.join(rivals(records))}. Nothing was pulled. {renamed} was renamed or copied here, or "
            f"the file comes from another computer, or from a co-author who added it to the project on "
            f"overleaf.com: ask the user which project it is, then run "
            f"`overleaf-sync-now link <project_id> {_quoted(folder)}`. Do not pick one on the user's behalf.")
    if fresh:
        _remember_link(unrivalled)


# Dropbox names the folder that holds its connected apps' folders in the
# language of the account. Each name here was seen in use: with an Overleaf
# folder in it in public repositories (first two lines), with another app's
# folder there, or in Dropbox's forum.
_APPS_FOLDER_NAMES = frozenset((
    "applications", "aplicaciones", "aplicativos", "applicazioni", "aplikacje",
    "应用", "應用程式", "アプリ",
    "앱", "приложения", "программы", "apper",
))
# The folder whose subfolders are the Overleaf projects, for a Dropbox whose
# apps folder has a name we do not know.
APPS_DIR_ENV = "OVERLEAF_SYNC_APPS_DIR"


def _apps_dir_override():
    """The folder named by $OVERLEAF_SYNC_APPS_DIR (an absolute path), or None."""
    value = (os.environ.get(APPS_DIR_ENV) or "").strip()
    if not value:
        return None
    try:
        path = pathlib.Path(_expand_user(value))
        return path.resolve() if path.is_absolute() else None
    except (OSError, RuntimeError):
        return None


def _is_dropbox_apps_folder(path):
    """True if `path` is named like the folder in which Dropbox keeps the
    folders of connected apps. "Apps" is enough by itself; a translated name
    needs "dropbox" somewhere above it (/Applications is a macOS folder)."""
    name = _nfc(path.name).casefold()
    return name == "apps" or (
        name in _APPS_FOLDER_NAMES and any("dropbox" in part.casefold() for part in path.parts[:-1])
    )


def _apps_overleaf_folder(path):
    """The .../Apps/Overleaf/<name> folder containing `path` (a resolved,
    absolute folder path), or None."""
    path = pathlib.Path(path)
    for folder in [*reversed(path.parents), path][1:]:
        if _is_shared_overleaf_folder(folder.parent):
            return folder
    return None


def _maybe_unprotected_overleaf(path):
    """A note when `path` (resolved; a file or a folder) is in what may be an
    Overleaf project folder that this tool does not manage, because the folder
    above "Overleaf" has none of the names we know for Dropbox's apps folder:
    <dropbox>/<x>/Overleaf/<name>/, or one level deeper in a team space. Else
    None. Not managed on a guess, since people also keep folders of their own
    named Overleaf. For paths that resolve_project calls "unmanaged"."""
    path = pathlib.Path(path)
    if _apps_overleaf_folder(path) is not None:
        return None
    for folder in [path, *path.parents]:
        shared = folder.parent
        above = shared.parent.parent
        if shared.name.casefold() != "overleaf" or not folder.is_dir():
            continue
        if any("dropbox" in d.name.casefold() for d in (above, above.parent)):
            return (
                f"{folder} is NOT checked against Overleaf: {shared.parent.name!r} is not a name "
                f"this tool knows for Dropbox's apps folder. If {shared} is the folder Overleaf "
                f"syncs with Dropbox, newer web edits can be overwritten there. Tell the user; to "
                f"protect it, set the environment variable {APPS_DIR_ENV} to that folder where the "
                f"agent runs (Claude Code: \"env\" in settings.json), or link one project with "
                f"`overleaf-sync-now link <project_id> {_quoted(folder)}`. If it is a folder of their own, "
                f"nothing is needed."
            )
    return None


def _autolink_resolve(name, folder, *, verbose=True, allow_disambig_network=True,
                      write_marker=True, outcome, copy_of=None):
    """Auto-link `folder` (an .../Apps/Overleaf/<name>/ directory) to a
    project ID. Writes a `.overleaf-project` marker on success so future
    resolution skips the index lookup entirely (unless write_marker=False).

    Returns the project_id on success, None otherwise. `outcome` (a dict) is
    then filled so callers can fail closed:
      reason         "auth" / "network" / "unreadable" / "none" / "ambiguous"
      candidates     records the user can choose from
      detail         see resolve_project
      numbered_base  the project name a numbered folder ("Paper 2") may stand for
      similar        True when the candidates' names match only after the
                     characters Dropbox replaces on Windows are replaced
      duplicates     records whose shared name makes Overleaf stop syncing
      trashed        trashed or archived records that hold the folder's name
      copied_from    the folder this one was copied or renamed from
    `copy_of` is (folder, that name, project id) when the folder has a marker
    written for another folder. When verbose, prints a clear error to stderr
    listing the candidates and the exact `link` command to run.
    """
    import requests
    lookup_errors = (RuntimeError, requests.exceptions.RequestException)

    def say(text):
        if verbose:
            print(f"[overleaf-sync-now] auto-link: {text}", file=sys.stderr)

    def failed(e):
        # Auth failures propagate as a reason, never as a silent None: the hook
        # must block writes when it cannot tell which project a folder is.
        reason = ("auth" if isinstance(e, AuthExpired)
                  else "unreadable" if isinstance(e, ProjectListUnreadable) else "network")
        outcome.update(reason=reason, detail=str(e))
        say("not logged in to Overleaf; cannot look up the project list." if reason == "auth"
            else f"could not look up the project: {e}")

    try:
        records = _load_projects_records()
    except lookup_errors as e:
        return failed(e)
    found = _resolve_by_name(name, records)
    matched = found[0] in ("ok", "ambiguous")
    if _index_age_seconds() > 60:
        # The cached index can be up to 24 h old. A project created since then
        # is missing from it ("Problem Set 5" next to an older "Problem Set"),
        # and one renamed since then still has the old name, to which a marker
        # would tie this folder for good. Also without a marker to write, so
        # that `status` names the project the next refresh will use.
        try:
            records = _fresh_projects_records()
            found = _resolve_by_name(name, records)
        except lookup_errors as e:
            if not matched:
                # Offline / sandboxed: the stale list proves nothing about this
                # name, so report "could not reach Overleaf", never "no project".
                return failed(e)
            write_marker = False  # good enough for this call only
    status = found[0]
    if status == "numbered" and copy_of is not None:
        # "Paper 2" with the marker of "Paper" was copied here on this side,
        # so it is no numbered duplicate made by Overleaf: a new project.
        status = "none"
    if status == "ok":
        pid = found[1]
        if write_marker:
            _write_auto_marker(folder, pid, "auto-link", say)
        return pid
    if status == "none":
        outcome.update(reason="none", **_explain_no_match(name, records, copy_of))
        say(f"{folder}: {outcome['detail'] or f'no living Overleaf project is named {_remote_name(name)}'}.")
        if verbose:
            if not outcome.get("trashed"):
                print("  A new folder becomes a project by itself about a minute after Dropbox has uploaded it.",
                      file=sys.stderr)
            print(f"  Run `overleaf-sync-now projects --refresh` to re-fetch the list, "
                  f"or `overleaf-sync-now link <project_id> {_quoted(folder)}` to link explicitly.", file=sys.stderr)
        return None

    candidates = found[1]
    outcome.update(reason="ambiguous", candidates=candidates)
    if status == "similar":
        outcome["similar"] = True
        say(f"no project is named {_remote_name(name)}, but Dropbox on Windows may have replaced "
            f"characters in the folder's name. Not guessing. If one of these is the project, link it:")
    elif status == "numbered":
        # A numbered duplicate folder. With several same-name projects the
        # fingerprint check may pick one; with a single one, the number is
        # no evidence ("Chapter 2" is not "Chapter"), so the user decides.
        outcome["numbered_base"] = candidates[0].get("name")
        say(f"no project is named {_remote_name(name)}; it looks like a numbered copy of "
            f"{_remote_name(outcome['numbered_base'])}. Not guessing. Candidates:")
    else:
        say(f"{len(candidates)} non-trashed Overleaf projects are named {_remote_name(name)}. "
            f"Refusing to guess. Candidates:")
    if status != "similar":
        namesakes = _dropbox_namesakes(outcome.get("numbered_base") or name, records)
        if len(namesakes) > 1:
            outcome["duplicates"] = namesakes
        # Probe /updates for each candidate and pick the unique
        # one whose recent dropbox-origin pathnames map to local files.
        if allow_disambig_network and 2 <= len(candidates) <= 5:
            try:
                picked = _disambiguate_by_fingerprint(candidates, folder, verbose=verbose)
            except NetworkUnavailable as e:
                return failed(e)
            if picked:
                if write_marker:
                    _write_auto_marker(folder, picked["id"], "auto-link-fingerprint", say)
                return picked["id"]
    if verbose:
        for c in candidates:
            print(f"    {c['id']}  lastUpdated={c.get('lastUpdated') or '?'}  {_remote_name(c['name'])}",
                  file=sys.stderr)
        print(f"  Pick one and run:\n    overleaf-sync-now link <project_id> {_quoted(folder)}", file=sys.stderr)
        if outcome.get("duplicates"):
            print(f"  {_duplicate_names_note(outcome['duplicates'])}", file=sys.stderr)
    return None


def _write_auto_marker(folder, project_id, source, say):
    try:
        _write_marker(folder, project_id, project_name=folder.name, source=source)
        say(f"linked {folder} -> {project_id} ({PROJECT_MARKER} written, source {source})")
    except OSError as e:
        # Don't fail resolution just because we can't drop the marker
        # (read-only filesystem, permission issue, etc.). Auto-link will
        # just have to re-run on the next call.
        say(f"marker write failed ({e}); proceeding without marker")


def _explain_no_match(name, records, copy_of):
    """What is known when no living project matches the folder `name`: the
    outcome keys detail (None when nothing more is known), copied_from and
    trashed."""
    known, parts = {}, []
    if copy_of is not None:
        _, was, pid = copy_of
        known["copied_from"] = was
        parts.append(f"it looks like a copy or a rename of {_remote_name(was)} (its {PROJECT_MARKER} "
                     f"file was written for that folder and names project {pid})")
    gone = _dropbox_namesakes(name, records)  # a living one would have matched
    by_link = [r for r in records if r.get("source") == "token" and not _dead_state(r)
               and _nfc(r.get("name")).casefold() == _nfc(name).casefold()]
    truncated = _index_truncation()
    if gone:
        known["trashed"] = gone
        parts.append(f"the Overleaf project named {_remote_name(name)} ({gone[0]['id']}) is "
                     f"{_dead_state(gone[0])}, and Overleaf neither syncs it nor makes a new one "
                     f"while that name is taken")
    elif by_link:
        parts.append(f"the only living project named {_remote_name(name)} ({by_link[0]['id']}) is shared "
                     f"with this account by link, and Overleaf does not sync such projects with Dropbox")
    elif truncated:
        parts.append(f"Overleaf listed only {truncated['listed']} of your {truncated['total']} "
                     f"projects, so this folder could not be matched by name")
    elif parts:
        parts.append(f"no living Overleaf project is named {_remote_name(name)} yet")
    known["detail"] = ", and ".join(parts) or None
    return known


def _is_shared_overleaf_folder(folder):
    """True if `folder` is the shared Apps/Overleaf/ directory itself (the
    parent of all per-project folders). A marker placed there would shadow
    every project; we refuse such markers so the parent walk falls through
    to per-project auto-link.

    Case-insensitive on both components to match macOS/Windows folder casing
    quirks. Anything else (including a project subfolder named `overleaf`
    that just happens to live under an `apps` parent) is fine."""
    folder = pathlib.Path(folder)
    if folder.name.casefold() == "overleaf" and _is_dropbox_apps_folder(folder.parent):
        return True
    override = _apps_dir_override()
    return override is not None and _nfc(str(folder)).casefold() == _nfc(str(override)).casefold()


def _dropbox_namesakes(name, records):
    """The projects Overleaf looks at when it maps the Dropbox folder `name` to
    a project: the account's own and those shared by invitation with edit
    access, trashed and archived ones included, in any upper/lower case.
    Records without access data are left out, so nothing is claimed on a guess."""
    key = _nfc(name).casefold()
    return [r for r in records
            if _nfc(r.get("name")).casefold() == key and r.get("source") in ("owner", "invite")
            and r.get("accessLevel") in ("owner", "readWrite", "readAndWrite")]


def _dead_state(rec):
    """"trashed", "archived", or None for a living project."""
    return "trashed" if rec.get("trashed") else "archived" if rec.get("archived") else None


def _duplicate_names_note(namesakes):
    ids = ", ".join(r["id"] + (f" ({_dead_state(r)})" if _dead_state(r) else "") for r in namesakes)
    return (
        f"This account has {len(namesakes)} projects named {_remote_name(namesakes[0]['name'])}: {ids}. "
        f"Overleaf turns off Dropbox sync for the whole account when two projects share a name (upper "
        f"and lower case count as the same; trashed and archived projects count too), and local edits "
        f"then no longer reach Overleaf. Ask the user to rename one of them on overleaf.com (or delete "
        f"a trashed one for good), and then to check under Account Settings that Dropbox is still linked."
    )


NOTES_INTERVAL_SECONDS = 86400


def _linked_project_notes(project_id, folder, *, always=False):
    """What the user should know about the project a folder is linked to: it is
    trashed, archived or missing, its name is not unique, or this account
    cannot edit it, so that local edits do not reach Overleaf. A list of
    sentences without our prefix; [] on any failure, since this must never stop
    a refresh.

    Fetches the project list when the stored one is over a minute old, so call
    it where Overleaf was reached already. Once a day per project, unless
    always=True (status, sync: resolve_project prints the notes when verbose)."""
    path = _links_file()
    if not always and _fresh(_load_json_map(path).get(project_id), NOTES_INTERVAL_SECONDS):
        return []
    notes, next_check = [], 3600  # after a failure, try again in an hour
    browsers = _BROWSER_EXTRACTION["allowed"]
    _BROWSER_EXTRACTION["allowed"] = False  # no keychain dialogs for a side check
    try:
        notes = _project_notes(project_id, folder, _fresh_projects_records())
        next_check = NOTES_INTERVAL_SECONDS
    except Exception:
        pass
    finally:
        _BROWSER_EXTRACTION["allowed"] = browsers
    if not always:
        checked = time.time() - NOTES_INTERVAL_SECONDS + next_check
        _update_json_map(path, lambda d: d.__setitem__(project_id, checked))
    return notes


def _project_notes(project_id, folder, records):
    """The notes themselves, from the given project list (no network)."""
    folder = pathlib.Path(folder)
    rec = _index_record_by_id(records, project_id)
    notes = []
    if rec is None:
        if _index_truncation():
            return []  # it may be among the projects Overleaf did not list
        notes.append(
            f"Project {project_id}, which {folder} is linked to, is not in this account's project "
            f"list: it was deleted, the account lost access to it, or the link was made with another "
            f"Overleaf account.")
    else:
        what = f"Project {_remote_name(rec.get('name'))} ({project_id}), which {folder} is linked to,"
        if _dead_state(rec):
            notes.append(f"{what} is {_dead_state(rec)} on Overleaf. Overleaf does not sync such a "
                         f"project, so local edits do not reach it.")
        if rec.get("source") == "token":
            notes.append(f"{what} is shared with this account by link only. Overleaf does not sync such "
                         f"projects with Dropbox, so local edits do not reach it.")
        elif rec.get("accessLevel") in ("readOnly", "review"):
            access = "read-only" if rec["accessLevel"] == "readOnly" else "reviewer"
            notes.append(f"{what} is shared with this account with {access} access. Local edits do not "
                         f"reach Overleaf.")
    if _apps_overleaf_folder(folder) is None:
        return notes
    # On Windows the folder can be named "Paper_ x" for the project "Paper: x".
    same = rec is not None and _folder_key(rec.get("name")) == _folder_key(folder.name)
    if not same or _dead_state(rec):
        other = _resolve_by_name(folder.name, records)
        if other[0] == "ok" and other[1] != project_id:
            wait = ("" if same or rec is None else
                    f"If project {project_id} was renamed on overleaf.com a short while ago, wait until "
                    f"Dropbox has renamed the folder, too. Otherwise, if")
            notes.append(f"Overleaf syncs {folder} with the project that has its name, which is another "
                         f"one: {other[1]}. {wait or 'If'} that is the right one, run `overleaf-sync-now "
                         f"link {other[1]} {_quoted(folder)}`.")
    namesakes = _dropbox_namesakes(rec["name"] if same else folder.name, records)
    if len(namesakes) > 1 and not all(_dead_state(r) for r in namesakes):
        notes.append(_duplicate_names_note(namesakes))
    return notes


_NUMBERED_SUFFIX_RE = re.compile(r"^(.*\S)\s+\(?(\d+)\)?$")


def _nfc(text):
    import unicodedata
    return unicodedata.normalize("NFC", text or "")


def _folder_key(name):
    """`name` reduced to what a folder name on any system can show: composed
    Unicode, no case, and "_" for the characters Dropbox replaces on Windows
    (< > : " | \\ ? * and a final period)."""
    return re.sub(r'[<>:"|\\?*]|\.$', "_", _nfc(name)).casefold()


def _resolve_by_name(name, records):
    """Policy-driven name resolver. Returns one of:
      ("ok", project_id)
      ("none",)
      ("ambiguous", [candidate_records])
      ("similar", [candidate_records])   folder "Paper_ v2" with no exact match,
                                         project "Paper: v2" (see _folder_key)
      ("numbered", [candidate_records])  folder "Paper (1)" / "Paper 2" with
                                         no exact match, projects named "Paper"

    Filters trashed and archived projects out by default, and projects shared
    by link, which Overleaf never syncs to Dropbox. Compares without case, as
    Overleaf does; when several projects match, one this account can edit
    wins, and then one with the folder's exact case.
    """
    candidates = [r for r in records
                  if not r.get("trashed") and not r.get("archived")
                  and r.get("source") != "token"
                  and r.get("name") and r.get("id")]
    # Sort by lastUpdated desc so the user-facing error lists the
    # most-recently-touched first.
    candidates.sort(key=lambda r: r.get("lastUpdated") or "", reverse=True)
    # Compare in Unicode NFC: a folder name can reach us decomposed (NFD,
    # e.g. "E" + combining accent) while Overleaf stores the composed form.
    name = _nfc(name)
    named = [r for r in candidates if _nfc(r["name"]).casefold() == name.casefold()]
    # Overleaf maps a folder only to projects this account can edit, so one it
    # can only read or review gives way to those.
    named = [r for r in named if r.get("accessLevel") not in ("readOnly", "review")] or named
    named = [r for r in named if _nfc(r["name"]) == name] or named
    if len(named) == 1:
        return ("ok", named[0]["id"])
    if named:
        return ("ambiguous", named)
    # The replacement is not reversible ("A: B" and "A? B" become the same
    # folder), so these are offered to the user and never linked by themselves.
    similar = [r for r in candidates if _folder_key(r["name"]) == _folder_key(name)]
    if similar:
        return ("similar", similar)
    # Overleaf's Dropbox sync may append an incremented number to the
    # folders of projects that share a name ("Paper (1)", "Paper 2").
    # Never resolve such a folder on the name alone: return the projects
    # with the base name for the fingerprint check / the user to pick.
    m = _NUMBERED_SUFFIX_RE.match(name)
    if m:
        base = m.group(1).casefold()
        dup = [r for r in candidates if _nfc(r["name"]).casefold() == base]
        if dup:
            return ("numbered", dup)
    return ("none",)


def _disambiguate_by_fingerprint(candidates, folder, *, verbose=True):
    """Fetch each candidate's /updates top page and count how many
    of its recent dropbox-origin pathnames exist as local files in `folder`.
    Returns the only candidate with matches, provided that every candidate was
    probed and had such pathnames: a failed probe and a page without them say
    nothing about a project, and the pick is written to a marker for good.
    Otherwise None (caller falls back to refusal). Raises NetworkUnavailable
    when none of them could be probed because of the network.

    Cost: one HTTPS request per candidate (typical ambiguity = 2-3). Only
    runs when the resolver is ambiguous, which is rare.
    """
    folder = pathlib.Path(folder)
    matched, probed, unreachable = [], 0, None
    for c in candidates:
        try:
            updates = fetch_updates(c["id"]).get("updates") or []
        except Exception as e:
            if verbose:
                print(
                    f"[overleaf-sync-now] auto-link: fingerprint probe failed for {c['id']} "
                    f"({type(e).__name__}); not guessing",
                    file=sys.stderr,
                )
            if probed or not _is_network_exception(e):
                return None
            unreachable = e
            continue
        probed += 1
        recent = _collect_recent_dbx_pathnames(updates)
        if unreachable is not None or not recent:
            return None
        hits = _count_pathname_hits(folder, recent)
        if hits:
            matched.append((c, hits))
    if unreachable is not None:
        raise NetworkUnavailable(str(unreachable)) from unreachable
    if len(matched) != 1:
        return None
    picked, hits = matched[0]
    if verbose:
        print(
            f"[overleaf-sync-now] auto-link: fingerprint resolved ambiguity "
            f"({hits} recent Dropbox-origin file(s) of {picked['id']} exist locally; "
            f"the other {len(candidates)-1} candidate(s) have zero local matches)",
            file=sys.stderr,
        )
    return picked


def _collect_recent_dbx_pathnames(updates):
    """Return the deduplicated list of pathnames from the most recent
    dropbox-origin entries in `updates`, bounded to FINGERPRINT_MAX_PATHS
    to keep downstream stat() calls cheap on slow Dropbox folders.

    An empty list means "no signal" — either no dropbox-origin entries in
    the window, or those entries had no pathnames. Callers must treat
    that as indeterminate, never as "wrong project."
    """
    seen = []
    dbx_count = 0
    for u in updates:
        if dbx_count >= FINGERPRINT_RECENT_DBX_ENTRIES:
            break
        if _origin_kind(u) != "dropbox":
            continue
        dbx_count += 1
        for p in u.get("pathnames", []):
            if p and p not in seen:
                seen.append(p)
            if len(seen) >= FINGERPRINT_MAX_PATHS:
                break
    return seen


def _path_exists_under(folder, rel):
    """Best-effort check that the Overleaf-style relative path `rel` exists
    as a file under `folder`. Forward-slashes normalized to native separators.
    Refuses anything that would resolve outside `folder` (absolute paths,
    `..` components, current/parent-dir aliases) — these never come from
    real Overleaf payloads but the cost of guarding is trivial."""
    rel = (rel or "").lstrip("/")
    if not rel:
        return False
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    try:
        return folder.joinpath(*parts).exists()
    except (OSError, ValueError):
        return False


def _collect_local_basenames(folder):
    """Walk `folder` collecting file basenames into a set of at most 5000
    to keep cost trivial on huge projects (1000-file paper folder is ~50 ms;
    we stop early once we have plenty of signal). Skips dotdirs to avoid
    wandering into `.git`, IDE caches, etc.

    Used by the fingerprint check to handle the file-rename/move case: a
    historic dropbox-origin /updates entry references `Paper-New.tex`, but
    the file now lives at `Archive/Paper-New.tex`. Basename match still
    confirms the project is the right one even though the exact path drifted.
    """
    folder = pathlib.Path(folder)
    seen = set()
    try:
        for root, dirs, files in os.walk(folder):
            for f in files:
                seen.add(f)
                if len(seen) >= 5000:
                    return seen
            dirs[:] = [d for d in dirs if not d.startswith(".")]
    except OSError:
        pass
    return seen


def _count_pathname_hits(folder, pathnames):
    """How many of `pathnames` (Overleaf-style forward-slash relative paths)
    map to local files under `folder`. A path matches if either:
      (a) the exact path exists under `folder` (strong signal: same path), or
      (b) its basename appears anywhere under `folder` (rename/move tolerance).

    The basename index is built lazily — only paid when at least one direct
    match failed, so the common all-paths-match case stays free.
    """
    folder = pathlib.Path(folder)
    hits = 0
    basenames = None  # built lazily on first miss
    for rel in pathnames:
        if _path_exists_under(folder, rel):
            hits += 1
            continue
        if basenames is None:
            basenames = _collect_local_basenames(folder)
        base = (rel or "").rstrip("/").rsplit("/", 1)[-1]
        if base and base in basenames:
            hits += 1
    return hits


def _fingerprint_sanity_warn(folder, updates, project_id):
    """A one-line warning when recent dropbox-origin updates name pathnames
    whose exact paths AND basenames are absent from the local folder, else
    None. This catches the only failure class the earlier layers can't: right
    account, valid non-trashed project, but the wrong project (typo'd manual
    link, fork, etc.).

    None on indeterminate signals (no dropbox-origin entries, no pathnames
    on the entries, file lookups fail) and on file rename/move (basename
    fallback in _count_pathname_hits). Never raises.
    """
    try:
        # A file that was renamed or deleted since is missing here for that reason.
        ops = _replay_file_ops(updates)
        seen = [p for p in _collect_recent_dbx_pathnames(updates) if ops.get(_norm_overleaf_path(p), (True,))[0]]
        if not seen:
            return None  # no signal — never warn
        if _count_pathname_hits(folder, seen) > 0:
            return None  # at least one path or basename matched — looks like the right project
        sample = ", ".join(_remote_name(p) for p in seen[:3])
        return (
            f"[overleaf-sync-now] WARN: project {project_id} has recent Dropbox-origin "
            f"updates touching files not present in {folder} (e.g. {sample}). The link "
            f"may point to the wrong project (a duplicate, a fork, or a typo). Run "
            f"`overleaf-sync-now status` and `overleaf-sync-now projects` to verify, then "
            f"`overleaf-sync-now link <correct_id> {_quoted(folder)}` to fix."
        )
    except Exception:
        # The sanity gate must never crash a sync. Swallow anything unexpected.
        return None


def _write_marker(folder, project_id, *, project_name=None, source="auto-link"):
    """Write the .overleaf-project marker with provenance metadata.
    `folder` (the folder's own name) and `source` tell a later run whether the
    marker still belongs to the folder it is in (_marker_moved_from); the rest
    is for debuggability when the user (or future-us) inspects a marker file.
    """
    folder = pathlib.Path(folder)
    payload = {"project_id": project_id, "folder": folder.name}
    if project_name:
        payload["name_at_link_time"] = project_name
    payload["source"] = source
    payload["linked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _atomic_write_text(folder / PROJECT_MARKER, json.dumps(payload, indent=2))


def _index_record_by_id(records, project_id):
    for r in records:
        if r.get("id") == project_id:
            return r
    return None


class ProjectListUnreadable(RuntimeError):
    """Overleaf answered, but its project page holds no project list we can
    read. Kept apart from a network failure: which project a folder belongs to
    is then unknown on every call, so writes must not pass."""

    def __init__(self):
        super().__init__(
            "Overleaf answered, but its page holds no project list that this tool can read. Overleaf "
            "sends such a page when it fails to load the list, so wait a minute and retry. If it "
            "stays, Overleaf may have changed the page: ask the user to look for a newer version of "
            "overleaf-sync-now (https://github.com/hanlulong/overleaf-sync-now)."
        )


def _read_index():
    """The stored project index; {} when it is missing, corrupt or in an older
    format."""
    try:
        with open(INDEX_FILE, encoding="utf-8") as f:
            index = json.load(f)
    except Exception:
        return {}
    return index if isinstance(index, dict) and index.get("version") == INDEX_FORMAT_VERSION else {}


def _load_projects_records(*, force_refresh=False):
    """Return the list of project records, refreshing from Overleaf when
    the cache is missing/expired/wrong-version. May make a network call;
    use `_load_cached_projects_records` for the no-network variant.

    Raises RuntimeError when the fetch fails and there is no cached index to
    fall back on, so a resolver can tell "project list unavailable" from "no
    such project". force_refresh=True always asks Overleaf, and raises even
    if a cached index exists, so a failure is never mistaken for "the project
    is not in the list"."""
    if not force_refresh:
        index = _read_index()
        if _fresh(index.get("ts"), INDEX_TTL):
            return index.get("projects") or []
    return _refresh_projects_records(require_fresh=force_refresh)


def _fresh_projects_records():
    """The project list as Overleaf had it at most 60 s ago. Raises when it has
    to be fetched and cannot be."""
    if _index_age_seconds() <= 60:
        return _load_cached_projects_records()
    return _load_projects_records(force_refresh=True)


def _index_age_seconds():
    """Seconds since the cached project index was written (inf if there is none
    or its time is in the future)."""
    ts = _read_index().get("ts")
    return time.time() - ts if _fresh(ts, float("inf")) else float("inf")


def _load_cached_projects_records():
    """Return the cached projects records without network. Returns [] on
    missing/corrupt/older-format file."""
    return _read_index().get("projects") or []


def _refresh_projects_records(require_fresh=False):
    """Fetch /project, parse ol-prefetchedProjectsBlob, and persist a
    record list with the disambiguating fields (id, name, trashed, archived,
    lastUpdated, ownerId, accessLevel, source). Falls back to whatever's on
    disk when Overleaf is unhappy so we don't lose a previously-good index.
    With nothing on disk, or require_fresh=True, a failed fetch raises
    RuntimeError (ProjectListUnreadable when Overleaf answered without a list).
    Raises AuthExpired when Overleaf refuses the session.
    """
    import requests
    s = get_session()
    try:
        r = s.get(f"{BASE}/project", timeout=15)
        if r.status_code != 200:
            r = s.get(f"{BASE}/project", timeout=15)
    except requests.exceptions.RequestException as e:
        # Network failure / sandbox block during the project-list fetch.
        # Don't poison the cache; fall back to whatever we have.
        if _is_sandbox_block(e):
            raise NetworkUnavailable(_SANDBOX_HINT) from e
        cached = _load_cached_projects_records()
        if not cached or require_fresh:
            raise _wrap_network_error(e, "fetching the project list") from e
        return cached
    if r.status_code in (401, 403):
        # The session was good up to a minute ago, see _cookies_recently_validated.
        refused = _access_error(None, r.status_code, "the request for the project list")
        if type(refused) is AuthExpired:
            raise refused
    if r.status_code != 200:
        cached = _load_cached_projects_records()
        if not cached or require_fresh:
            raise RuntimeError(f"Overleaf project list returned HTTP {r.status_code}")
        return cached
    m = re.search(r'name="ol-prefetchedProjectsBlob"[^>]*\scontent="([^"]+)"', r.text)
    records = []
    readable = False
    truncated = None
    if m:
        import html
        try:
            blob = json.loads(html.unescape(m.group(1)))
            # Overleaf's dashboard blob is one page of a paged API (page size
            # 20 in ProjectListController; pagination is still a TODO there
            # and it returns everything today). Record it if that changes,
            # so an unmatched name is reported as such, not as "no project".
            listed = len(blob["projects"])
            total = blob.get("totalSize")
            if isinstance(total, int) and not isinstance(total, bool) and total > listed:
                truncated = {"listed": listed, "total": total}
            for proj in blob["projects"]:
                pid = proj.get("id")
                name = proj.get("name")
                if not pid or not name:
                    continue
                owner = proj.get("owner") or {}
                records.append({
                    "id": pid,
                    "name": name,
                    "trashed": bool(proj.get("trashed")),
                    "archived": bool(proj.get("archived")),
                    "lastUpdated": proj.get("lastUpdated"),
                    "ownerId": owner.get("id") if isinstance(owner, dict) else None,
                    # "owner", "readWrite", "review", "readOnly" (invited) or
                    # "readAndWrite", "readOnly" (source "token": by link).
                    "accessLevel": proj.get("accessLevel"),
                    "source": proj.get("source"),
                })
            # An empty list is an answer (a new account has no projects);
            # entries without an id and a name are a format we don't know.
            readable = bool(records) or not listed
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    if not readable:
        # HTML fallback: only match anchors whose href is the project root,
        # not /project/<id>/clone, /project/<id>/download, etc., which would
        # map the wrong link text (e.g. "Download") to the project ID.
        # This path can't recover trashed/archived/lastUpdated/access; the
        # resolver will treat them as non-trashed/non-archived, which is the
        # safest default when we lack signal.
        records, truncated, seen = [], None, set()
        for pid, name in re.findall(
            r'/project/([0-9a-f]{24})"[^>]*>\s*([^<\n][^<]*?)\s*<', r.text
        ):
            n = name.strip()
            if pid in seen:
                continue
            seen.add(pid)
            records.append({"id": pid, "name": n, "trashed": False, "archived": False,
                            "lastUpdated": None, "ownerId": None, "accessLevel": None, "source": None})
        if not records:
            # Don't overwrite a previously-good cached index with an empty one.
            cached = _load_cached_projects_records()
            if not cached or require_fresh:
                raise ProjectListUnreadable()
            return cached
    index = {"version": INDEX_FORMAT_VERSION, "ts": time.time(), "projects": records}
    if truncated:
        index["truncated"] = truncated
    try:
        _atomic_write_text(INDEX_FILE, json.dumps(index, indent=2))
    except OSError as e:  # the list itself is good for this call
        print(f"[overleaf-sync-now] WARNING: could not save {INDEX_FILE}: {e}", file=sys.stderr)
    return records


def _index_truncation():
    """{"listed": N, "total": M} when the cached project index holds only
    part of the user's projects (Overleaf paged the list), else None."""
    t = _read_index().get("truncated")
    if isinstance(t, dict) and isinstance(t.get("listed"), int) and isinstance(t.get("total"), int):
        return t
    return None


# -------- state --------

def _sync_key(project_id, folder):
    """The key under which this folder's sync state is stored.

    Normally the project id. Two local folders can carry the same project (a
    second copy linked by hand, a duplicated folder): what one of them pulled
    says nothing about the other, so the second gets a key of its own and
    starts with a full comparison. folders.json holds the folder that owns the
    plain key. A folder that was moved also gets a new key, which costs one
    full comparison."""
    here = os.path.normcase(os.path.realpath(str(folder)))
    owner = _load_json_map(_folders_file()).get(project_id)
    # macOS keeps the spelling it is given: "paper" and "Paper", or the two ways
    # to write an accent, are different strings for one folder.
    if not isinstance(owner, str) or owner == here or _same_file(owner, here):
        return project_id
    import hashlib
    return f"{project_id}@{hashlib.sha256(here.encode('utf-8', 'surrogatepass')).hexdigest()[:12]}"


def _folders_file():
    return pathlib.Path(CACHE_DIR) / "folders.json"


def _claim_sync_key(project_id, folder):
    """_sync_key, recording `folder` as the owner of the plain key if it has none."""
    here = os.path.normcase(os.path.realpath(str(folder)))
    owner = _load_json_map(_folders_file()).get(project_id)
    if not isinstance(owner, str):
        _update_json_map(_folders_file(), lambda d: d.setdefault(project_id, here))
    return _sync_key(project_id, folder)


def _state():
    """{sync key: time of the last check}, for the debounce."""
    return _load_json_map(STATE_FILE)


def mark_synced(key, ago=0):
    """Start the debounce window, `ago` seconds in the past."""
    _update_json_map(STATE_FILE, lambda d: d.__setitem__(key, time.time() - ago))


def clear_synced(keys):
    def change(d):
        for key in keys:
            d.pop(key, None)
    _update_json_map(STATE_FILE, change)


def is_debounced(key, window=DEBOUNCE_SECONDS):
    return _fresh(_state().get(key), window)


# -------- subcommands --------

def cmd_setup(args, *, force_noninteractive=False):
    interactive = (
        not force_noninteractive
        and sys.stdin.isatty()
        and not os.environ.get("OVERLEAF_SYNC_NONINTERACTIVE")
    )
    print("Setting up Overleaf sync...")
    if (sys.platform == "darwin" and _import_browser_cookie3()
            and _check_cookies(_load_cache())[0] != "ok"):
        print("  - Looking for an existing Overleaf login in your browsers. macOS may ask for")
        print("    your login keychain password to let `security` read \"<Browser> Safe Storage\".")
        print("    Allow uses that login; Deny is fine too (then run `overleaf-sync-now login`).")
        print("    Avoid Always Allow. The PreToolUse hook never asks for this.")
    # Same chain `sync` uses (cached cookie, then installed browsers), so setup
    # never reports failure for a session that sync would find.
    try:
        cookies, source = _resolve_cookies_with_source(interactive=interactive, browsers=True)
    except NetworkUnavailable as e:
        print(f"  - Could not reach Overleaf, so auth was not checked.\n    {e}")
        print("  - Re-run `overleaf-sync-now setup` (or `status`) once Overleaf is reachable.")
        return
    if cookies:
        print(f"  - Valid Overleaf session found via {source} ({SESSION_COOKIE}: present).")
        print(f"  - Cached at {CACHE_FILE}")
        return
    if not interactive:
        print()
        print("AUTO-DETECT FAILED. Next step (the user runs this in their own terminal):")
        print("    overleaf-sync-now login")
        print("  A browser window opens; log into Overleaf there. Works on Chrome 127+,")
        print("  where logging into your everyday browser does NOT help (app-bound")
        print("  encryption blocks reading its cookies).")
        print("  No display (server/SSH)? Run `overleaf-sync-now save-cookie` in a terminal")
        print("  and paste the cookie at its hidden prompt. Never paste it into an AI chat.")
        print()
        print("Sync will not work until cookies are obtained.")
        return
    print("ERROR: Could not authenticate. Run `overleaf-sync-now login`.", file=sys.stderr)
    sys.exit(1)


def cmd_link(args):
    if not args:
        print("Usage: link <project_id> [folder]", file=sys.stderr)
        print(
            "  project_id is the 24-char hex from your Overleaf URL:\n"
            "  https://www.overleaf.com/project/<project_id>",
            file=sys.stderr,
        )
        sys.exit(2)
    project_id = args[0].strip()
    # Strip surrounding quotes / common URL paste forms.
    if project_id.startswith("http"):
        m = re.search(r"/project/([0-9a-f]{24})", project_id)
        if m:
            project_id = m.group(1)
    if not _PROJECT_ID_RE.fullmatch(project_id):
        print(
            f"ERROR: '{project_id}' is not a valid Overleaf project ID.\n"
            f"  Expected: 24 lowercase hex characters (e.g. 0123456789abcdef01234567)\n"
            f"  Found in the URL: https://www.overleaf.com/project/<project_id>",
            file=sys.stderr,
        )
        sys.exit(1)
    folder = _path_argument(args[1:]).resolve()
    if not folder.is_dir():
        print(f"ERROR: {folder} is not a directory", file=sys.stderr)
        sys.exit(1)
    # Overleaf's Dropbox sync maps a project only to Apps/Overleaf/<name>/.
    # A marker in a subfolder made refreshes extract project-root paths
    # relative to that subfolder (stray copies that Dropbox then uploads),
    # and the resolver ignores one at the shared level, so refuse both.
    apps = _apps_overleaf_folder(folder)
    if _is_shared_overleaf_folder(folder):
        print(
            f"ERROR: {folder} is the shared Apps/Overleaf folder; a link here would shadow "
            f"every project. Link the project's own folder instead:\n"
            f"  overleaf-sync-now link {project_id} {_quoted(folder / '<ProjectName>')}",
            file=sys.stderr,
        )
        sys.exit(1)
    if apps is not None and folder != apps:
        print(
            f"ERROR: {folder} is inside the Overleaf project folder {apps}. Overleaf syncs "
            f"a project only to Apps/Overleaf/<name>/, so link that folder:\n"
            f"  overleaf-sync-now link {project_id} {_quoted(apps)}",
            file=sys.stderr,
        )
        sys.exit(1)
    # A marker applies to everything below its folder.
    what = _wider_than_a_project(folder)
    if what:
        print(
            f"ERROR: {folder} {what}; a link here would claim every LaTeX file below it for one "
            f"project, and pull that project's files into it. Link the project's own folder:\n"
            f"  overleaf-sync-now link {project_id} \"<project folder>\"",
            file=sys.stderr,
        )
        sys.exit(1)
    # Look up the project name from the cached index for the marker's
    # name_at_link_time field (debug aid; not load-bearing). Also surface
    # trashed/archived/missing-from-account state up front so the user can
    # see a wrong link at once.
    records = _load_cached_projects_records()
    rec = _index_record_by_id(records, project_id)
    if rec is None:
        print(
            f"WARN: project {project_id} not found in cached projects index. "
            f"Linking anyway, but verify with `overleaf-sync-now projects --refresh`.",
            file=sys.stderr,
        )
    else:
        for note in _project_notes(project_id, folder, records):
            print(f"WARN: {note} Linking anyway since you asked.", file=sys.stderr)
    _write_marker(
        folder, project_id,
        project_name=(rec or {}).get("name"),
        source="link",
    )
    _remember_link(_link_key(project_id, folder))
    # What an earlier pull stored for this project may come from another folder
    # or from before this link; without it, the next sync compares every file.
    key = _sync_key(project_id, folder)
    for f in (VERSIONS_FILE, _extracted_file()):
        _update_json_map(f, lambda d: d.pop(key, None))
    clear_synced([key])
    name = f" {_remote_name(rec['name'])}" if rec else ""
    print(f"Linked {folder} -> Overleaf project{name} {project_id}")


def _wider_than_a_project(folder):
    """Why no single project can be linked to `folder` (resolved), or None."""
    if folder == folder.parent:
        return "is the top of a drive"
    if folder == HOME.resolve():
        return "is your home folder"
    inside = _overleaf_root_inside(folder)
    return f"contains the Overleaf folder {inside}" if inside is not None else None


SYNC_WAIT_MAX_SECONDS = 120


def _resolve_or_exit(folder, code=1, read_only=False):
    """(project folder, project id) for a command that needs a linked project;
    says what is wrong and exits with `code` otherwise."""
    res = resolve_project(folder, read_only=read_only)
    reason, linked = res["reason"], res["folder"]
    if reason == "ok":
        return linked, res["project_id"]
    if reason == "ignored":
        text = (f"{folder.resolve()} is opted out of overleaf-sync-now ({res.get('detail')}); "
                f"nothing to sync. Remove the opt-out to sync it.")
    elif reason == "auth":
        text = f"ERROR: {res.get('detail')}"
    elif reason == "network":
        text = f"ERROR: could not fetch the Overleaf project list: {res.get('detail')}"
    elif reason == "unreadable":
        text = f"ERROR: {res.get('detail')}"
    elif reason == "unmanaged":
        here = folder.resolve()
        here = here.parent if here.is_file() else here
        text = f"ERROR: {here} is not under any Overleaf project."
        unprotected = _maybe_unprotected_overleaf(here)
        if not here.exists():
            text = f"ERROR: {here} does not exist."
        elif unprotected:
            text = f"ERROR: {unprotected}"
        elif _is_shared_overleaf_folder(here) or _wider_than_a_project(here):
            text += " Name the folder of one project, or run the command there."
        else:
            text += (f"\n  Auto-link only works under '<anywhere>/Apps/Overleaf/<project-name>/'.\n"
                     f"  If this folder belongs to a project: `overleaf-sync-now link <project_id> {_quoted(here)}`.")
    else:
        # resolve_project (verbose) already printed the candidates / hints.
        text = (f"ERROR: could not auto-link {linked} (reason: {reason}). "
                f"Link it explicitly: `overleaf-sync-now link <project_id> {_quoted(linked)}`.")
    print(text, file=sys.stderr)
    sys.exit(code)


def _path_argument(args):
    """The folder or file a command was given (default: the current folder)."""
    return pathlib.Path(_expand_user(args[0]) if args else ".")


def _file_argument(path, linked):
    """`path` relative to the project, or None when it is a folder. A name that
    is not there counts as a file (it may have been deleted here)."""
    return None if path.is_dir() else _rel_posix(path, linked)


def _command_error(e):
    """One actionable line (no traceback) for a failed sync or diff."""
    if isinstance(e, RateLimited):
        return f"ERROR: rate-limited ({e}). Try again in ~{e.retry_after}s."
    if isinstance(e, NetworkUnavailable):
        return f"ERROR: {e}{_NOT_REFRESHED_NOTE}"
    if isinstance(e, OSError):
        return (f"ERROR: could not read or write a local file: {e}\n"
                f"  If a sandbox runs this command (Codex CLI), run it again outside the sandbox: it "
                f"needs to write to the project folder and to {CACHE_DIR}.")
    if isinstance(e, _DAMAGED):
        return "ERROR: Overleaf's download was damaged on the way; try again in a minute."
    return f"ERROR: {e}"


def cmd_sync(args):
    force = "--force" in args
    wait = "--wait" in args
    args = [a for a in args if not a.startswith("--")]
    folder = _path_argument(args)
    linked, project_id = _resolve_or_exit(folder)
    rel = _file_argument(folder, linked)
    if force and rel is None and _rel_posix(folder, linked) != ".":
        print(f"ERROR: {folder} is a folder inside the project, so nothing was changed. `--force` takes "
              f"one file, or the project folder \"{linked}\" to replace every file that differs.",
              file=sys.stderr)
        sys.exit(2)
    only = {rel} if force and rel else None
    _after_an_upgrade()

    print(f"Refreshing project {project_id} (folder: {linked})", flush=True)
    t0 = time.time()
    deadline = t0 + SYNC_WAIT_MAX_SECONDS

    def tell(out=None):   # some of it is said only once, so also after a failure
        for text in _refresh_notes(linked, report):
            print(text, file=out, flush=True)
        _told(report)
    while True:
        report = {}
        try:
            key = _claim_sync_key(project_id, linked)
            with _file_lock(f"sync-{key}", 120):
                asked = time.time()
                status = refresh_project(project_id, linked, force=force, report=report, only=only)
        except (RuntimeError, OSError, *_DAMAGED) as e:
            # What did land before the failure, then the failure.
            tell(sys.stderr)
            print(_command_error(e), file=sys.stderr)
            sys.exit(1)
        delay = _protect_wait_seconds(linked, report.get("protected") or []) if wait else 0
        if not delay:
            break
        if time.time() + delay > deadline:
            print(
                f"Still saved locally in the last 30 s after waiting: "
                f"{_names(report['protected'])}. Someone (or something) keeps "
                f"saving it; stop and ask the user before editing it.",
                file=sys.stderr,
            )
            break
        tell()
        print(f"Waiting {delay:.0f} s until {_names(report['protected'])} "
              f"is older than 30 s, then pulling again...", flush=True)
        time.sleep(delay)
    # A file saved here a moment ago counts too: an agent without the hook takes
    # exit 0 for "the local copy is up to date" and edits it.
    unfinished = status == "empty_history" or any(report.get(k) for k in ("pending", "protected", "failed", "put_here"))
    if only is None:
        mark_synced(key, ago=WRITE_DEBOUNCE_SECONDS if unfinished else time.time() - asked)
    print(f"{status} ({time.time() - t0:.2f}s)")
    tell()
    if status == "empty_history":
        print("ERROR: Overleaf reports no history for this project, so nothing was compared. "
              "`overleaf-sync-now diff` shows whether the files differ.", file=sys.stderr)
    if unfinished:
        sys.exit(1)


def cmd_diff(args):
    """Compare the local copy with Overleaf without changing either. Exit
    codes as for diff(1): 0 equal, 1 different, 2 failed."""
    folder = _path_argument(args)
    linked, project_id = _resolve_or_exit(folder, code=2, read_only=True)
    only = _file_argument(folder, linked)
    below = "" if only or _rel_posix(folder, linked) in (None, ".") else _rel_posix(folder, linked) + "/"

    def inside(rel):
        return _nfc(rel).casefold().startswith(_nfc(below).casefold())
    try:
        with _open_zip(download_zip(project_id)) as z:
            web = {i.filename.lstrip("/"): i for i in z.infolist()
                   if not i.is_dir() and not _skip_entry(i.filename.lstrip("/"))}
            if only and not (linked / only).exists():
                below = only + "/"
                if any(map(inside, web)):
                    only = None  # a folder that is not here
            if only:
                only = _name_on_overleaf(only, web, linked)
                web = {r: i for r, i in web.items() if r == only}
                here = [only] if (linked / only).is_file() and not web else []
                if not web and not here:
                    raise RuntimeError(f"{_show_name(only)} exists neither here nor on Overleaf")
            else:
                here = sorted(r for r in _local_files(linked) if _is_latex_path(r) and inside(r)
                              and _name_on_overleaf(r, web, linked) not in web)
                web = {r: i for r, i in web.items() if inside(r)}
            both = {r for r in web if (linked / r).is_file()}
            differ = []
            for rel in sorted(both):  # unpacked one by one: together they can fill the memory
                theirs, ours = z.read(web[rel]), _read_bytes(linked / rel)
                if _digest(rel, ours) != _digest(rel, theirs):
                    differ.append(rel)
                    if _is_latex_path(rel):
                        _print_diff(rel, theirs, ours)
    except BrokenPipeError:
        raise
    except (RuntimeError, OSError, *_DAMAGED) as e:
        print(_command_error(e), file=sys.stderr)
        sys.exit(2)
    there = sorted(set(web) - both)
    for title, names in (("Different", differ), ("Only on Overleaf", there), ("Only here", here)):
        if names:
            print(f"{title}: {_names(names, 50)}")
    if differ or there or here:
        sys.exit(1)
    print(f"{_show_name(only or below)}: no differences." if only or below else "No differences.")


def _name_on_overleaf(rel, names, folder):
    """The one of `names` (paths on Overleaf) that is the file `rel` here, or
    `rel`: on some disks Unicode form and case of a name make no difference."""
    if rel in names:
        return rel
    gone, name = not (folder / rel).exists(), _nfc(rel)
    for n in names:
        if (_nfc(n) == name if gone else
                _nfc(n).casefold() == name.casefold() and _same_file(folder / n, folder / rel)):
            return n
    return rel


def _local_files(folder):
    """Relative paths of the files in a project folder. Dotfiles are left out:
    most are private to this machine and never reach Overleaf."""
    out = set()
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        out.update((pathlib.Path(root) / f).relative_to(folder).as_posix()
                   for f in files if not f.startswith(".") or f == ".latexmkrc")
    return out


def _print_diff(rel, web, local):
    import difflib

    def lines(content):
        text = content.decode("utf-8", "replace").replace("\r\n", "\n")
        # A control character in the text must not reach the terminal.
        text = "".join(c if c in "\n\t" or c.isprintable() else "?" for c in text)
        return text.split("\n")
    name = _show_name(rel)
    for line in difflib.unified_diff(lines(web), lines(local), f"overleaf/{name}", f"local/{name}", lineterm=""):
        print(line)


def _protect_wait_seconds(folder, protected):
    """Seconds until every file in `protected` (paths relative to folder) is
    older than the protect window, or 0 when none is waiting on it."""
    now, wait_for = time.time(), 0.0
    for rel in protected:
        try:
            age = now - (pathlib.Path(folder) / rel).stat().st_mtime
        except OSError:
            continue
        if age < PROTECT_RECENT_SECONDS:
            wait_for = max(wait_for, PROTECT_RECENT_SECONDS - age + 1)
    return wait_for


def cmd_projects(args):
    """List the user's Overleaf projects with disambiguating metadata.

    Useful when:
      - You want to know your project IDs without opening the web UI.
      - Auto-link is failing and you need to confirm which Overleaf project
        name corresponds to a local folder.
      - Two projects share a name and you need to see trashed/archived flags
        and last-updated timestamps to pick the right one.
    """
    refresh = "--refresh" in args
    try:
        records = _load_projects_records(force_refresh=refresh)
    except RuntimeError as e:
        print(f"ERROR: could not fetch project list: {e}", file=sys.stderr)
        sys.exit(1)
    if not records:
        print("(This Overleaf account has no projects.)" if refresh else
              "(No projects found. Run with --refresh to force a re-fetch from Overleaf.)")
        return
    # Sort by lastUpdated desc so the most-recently-touched projects appear
    # first — matches the Overleaf dashboard's default ordering and helps
    # users debugging same-name ambiguity see the active duplicate at the top.
    records = sorted(records, key=lambda r: r.get("lastUpdated") or "", reverse=True)
    # A co-author's project name could otherwise look like another row.
    shown = [_show_name(r.get("name", "")) for r in records]
    name_w = max(map(len, ["NAME", *shown]))
    print(f"{'NAME'.ljust(name_w)}  PROJECT_ID                FLAGS  LAST_UPDATED")
    print(f"{'-' * name_w}  {'-' * 24}  -----  ------------")
    # Mark the names that several projects share: those folders need `link`.
    name_counts = {}
    for r in records:
        name_counts[r.get("name", "")] = name_counts.get(r.get("name", ""), 0) + 1
    for r, name in zip(records, shown):
        flags = []
        if r.get("trashed"):
            flags.append("T")
        if r.get("archived"):
            flags.append("A")
        if name_counts.get(r.get("name", ""), 0) > 1:
            flags.append("DUP")
        flag_s = ",".join(flags) if flags else "-"
        last = (r.get("lastUpdated") or "?")[:19]  # trim ms / timezone
        print(f"{name.ljust(name_w)}  {r.get('id','?'):24s}  {flag_s:5s}  {last}")
    n_trashed = sum(1 for r in records if r.get("trashed"))
    n_archived = sum(1 for r in records if r.get("archived"))
    print(
        f"\n{len(records)} project(s) "
        f"({n_trashed} trashed, {n_archived} archived). Cached at {INDEX_FILE}."
    )
    print("Flags: T=trashed, A=archived, DUP=name shared with another project.")
    truncated = _index_truncation()
    if truncated:
        print(f"Note: Overleaf listed only {truncated['listed']} of {truncated['total']} projects.")


def cmd_status(args):
    """Status reports whether sync would actually succeed right now, by walking
    the same auth chain sync itself uses. Use --quick to skip the slow chain
    fallback and only check the cached cookie."""
    # --quick is what the agent runs after `login`: it must not reach the
    # installed-browser readers (macOS keychain dialogs) by any path, which
    # includes the project lookup when the folder still needs auto-link.
    previous = _BROWSER_EXTRACTION["allowed"]
    if "--quick" in args:
        _BROWSER_EXTRACTION["allowed"] = False
    try:
        _cmd_status(args)
    finally:
        _BROWSER_EXTRACTION["allowed"] = previous


# What Dropbox writes into the name of a conflicted copy, e.g. "main (Ann's
# conflicted copy 2026-01-31).tex". It translates the phrase; these are the
# English, French, German and Spanish forms.
_CONFLICTED_COPY_RE = re.compile(
    r"\(.*(?:conflicted copy|copie en conflit|in Konflikt stehende Kopie|copia en conflicto)",
    re.IGNORECASE,
)


def _dropbox_conflicted_copies(folder, cap=20000):
    """LaTeX files under `folder` that Dropbox named as a conflicted copy, as
    sorted relative paths. Dropbox makes one when a file was changed in two
    places at once, so it can hold text that the live file has lost."""
    found, visited = [], 0
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            visited += 1
            if visited > cap:
                return sorted(found)
            if _CONFLICTED_COPY_RE.search(f) and _is_latex_path(f):
                found.append((pathlib.Path(root) / f).relative_to(folder).as_posix())
    return sorted(found)


def _unresolved_line(res):
    """One line saying why `res` (from resolve_project) has no project. The
    full text with the candidates goes to stderr during the lookup."""
    reason, name = res["reason"], _remote_name(res.get("name") or "")
    ask = ("AI edits here are blocked. Ask the user, then run "
           f"`overleaf-sync-now link <project_id> {_quoted(res.get('folder'))}`")
    if reason == "unmanaged":
        return "not under any Overleaf project (auto-link only works under .../Apps/Overleaf/<name>/)"
    if reason == "ignored":
        return f"opted out ({res.get('detail')}); the hook and sync leave it alone"
    if reason == "auth":
        return "unknown until the user logs in to Overleaf (AI edits here are blocked until then)"
    if reason == "network":
        return "not checked, because the Overleaf project list could not be loaded"
    if reason == "ambiguous" and res.get("numbered_base"):
        return (f"UNRESOLVED, no project is named {name}; it looks like a numbered copy of "
                f"{_remote_name(res['numbered_base'])}. {ask}")
    if reason == "ambiguous":
        found = len(res.get("candidates") or [])
        if res.get("similar"):
            return f"UNRESOLVED, no project is named {name}, but {found} have a similar name. {ask}"
        return f"UNRESOLVED, {found} Overleaf projects are named {name}. {ask}"
    why = res.get("detail") or f"no active Overleaf project is named {name}"
    return f"UNRESOLVED, {str(why).splitlines()[0]}. {ask}"


def _cmd_status(args):
    quick = "--quick" in args
    args = [a for a in args if not a.startswith("--")]
    folder = _path_argument(args)
    print(f"Data dir:    {CACHE_DIR}")
    print(f"Cookie file: {CACHE_FILE} ({'present' if CACHE_FILE.exists() else 'MISSING'})")
    cached = _load_cache()
    # Force a real network probe — status is a diagnostic, not a hot path.
    state, exc = _check_cookies(cached, use_cache=False)
    if state == "ok":
        print("Cookie auth: OK (the saved login works)")
    elif state == "unreachable":
        # Offline or sandboxed: say so instead of a misleading INVALID.
        print(f"Cookie auth: UNKNOWN — could not reach Overleaf, so the cookie was not checked.\n"
              f"  {_network_unavailable_message(exc)}")
    else:
        if quick:
            print("Cookie auth: cache INVALID (browsers not checked). Fix: the user runs "
                  "`overleaf-sync-now login` in their own terminal; a full `overleaf-sync-now "
                  "status` also looks in installed browsers (on macOS this can show keychain "
                  "prompts).")
        else:
            # Cache failed; walk the full chain to predict sync behavior.
            try:
                resolved = _resolve_cookies(browsers=True)
                unreachable = None
            except NetworkUnavailable as e:
                resolved, unreachable = None, e
            if unreachable is not None:
                print(f"Cookie auth: UNKNOWN — could not reach Overleaf, so the cookie was not checked.\n"
                      f"  {unreachable}")
            elif resolved:
                print("Cookie auth: OK (a login found in an installed browser was saved)")
            else:
                print("Cookie auth: INVALID — sync would FAIL and the hook blocks AI edits. "
                      "Fix: the user runs `overleaf-sync-now login` in their own terminal "
                      "(headless: `overleaf-sync-now save-cookie`, hidden prompt).")
    # After the login check: the lookup may need a session, and would read every
    # browser a second time. read_only=True so a diagnostic command never writes
    # a marker as a side effect. The next sync (or hook fire) will write it.
    res = resolve_project(folder, read_only=True)
    linked, project_id = (res["folder"], res["project_id"]) if res["reason"] == "ok" else (None, None)
    _print_install_health()
    print()
    if not project_id:
        here = folder.resolve()
        print(f"Folder: {here}{'' if here.exists() else ' (does not exist)'}")
        print(f"Project: {_unresolved_line(res)}")
        unprotected = _maybe_unprotected_overleaf(here) if res["reason"] == "unmanaged" else None
        if unprotected:
            print(f"NOTE: {unprotected}")
        return
    print(f"Folder:    {linked}")
    # Resolution provenance: was the project ID supplied by an explicit
    # marker, or guessed by auto-link from the folder name? Helps debug the
    # "I thought I linked X but sync hits Y" class of confusion.
    marker = linked / PROJECT_MARKER
    if marker.exists():
        meta = _read_marker(marker)
        extra = f", linked_at={_show_name(meta['linked_at'])}" if meta.get("linked_at") else ""
        print(f"Source:    {marker} ({_show_name(meta.get('source') or 'marker')}{extra})")
    else:
        print("Source:    auto-link (no marker file; resolved via folder name)")
    print(f"Project:   {project_id}")
    # What the cached index says about it: a marker can point at a trashed,
    # archived or missing project, or at one whose name another one has too.
    rec = _index_record_by_id(_load_cached_projects_records(), project_id)
    if rec is not None:
        flags = []
        if rec.get("trashed"):
            flags.append("trashed")
        if rec.get("archived"):
            flags.append("archived")
        flag_s = f"  [{'/'.join(flags)}]" if flags else ""
        last_up = rec.get("lastUpdated") or "?"
        print(f"Name:      {_remote_name(rec.get('name', '?'))}{flag_s}")
        print(f"Updated:   {last_up} (Overleaf-side)")
    else:
        print(
            "Name:      (project ID not in cached index — run `projects --refresh` "
            "to verify it still exists in your account)"
        )
    key = _sync_key(project_id, linked)
    cached_toV = _load_versions().get(key)
    # state.json also holds the time of a try that failed, or that left something
    # open, and nothing after a blocked write.
    last, tried = (v if isinstance(v, (int, float)) else 0
                   for v in (_load_json_map(_probed_file()).get(key), _state().get(key)))
    if not last and cached_toV is not None:
        last = tried   # 0.5 recorded this version, and no other time
    line = f"{time.time() - last:.0f}s ago (debounce: {DEBOUNCE_SECONDS}s)" if last else "never"
    if tried > last + 2:
        line += f"; the last try, {time.time() - tried:.0f}s ago, did not get everything from Overleaf"
    print(f"Last sync: {line}")
    if cached_toV is not None:
        print(f"Cached toV: {cached_toV} (bootstrap will re-run if Overleaf reports an older version)")
    else:
        print("Cached toV: none (next sync will bootstrap)")
    copies = _dropbox_conflicted_copies(linked)
    if copies:
        print(f"Dropbox conflicted copies: {len(copies)}. They can hold text the live file has lost:")
        for rel in copies[:10]:
            print(f"  {_remote_name(rel)}")
        if len(copies) > 10:
            print(f"  ... and {len(copies) - 10} more")
        print("  Compare each with the live file and ask the user which text to keep. Never delete one "
              "without asking.")


# -------- hook --------

def _latex_snapshot(folder, targets=()):
    """{path_key: (mtime_ns, size) or None} used to see what a refresh
    rewrote. With explicit `targets`, only those are stat'ed (cheap). Without
    (a shell command that only mentions `*.tex` in the project folder), the
    LaTeX files under `folder` are walked, bounded and skipping dotdirs."""
    snap = {}
    if targets:
        for p in targets:
            key = os.path.normcase(os.path.abspath(str(p)))
            try:
                st = os.stat(key)
                snap[key] = (st.st_mtime_ns, st.st_size)
            except OSError:
                snap[key] = None
        return snap
    visited = 0
    try:
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                visited += 1
                if visited > 20000:
                    return snap
                if _is_latex_path(f):
                    path = os.path.normcase(os.path.abspath(os.path.join(root, f)))
                    try:
                        st = os.stat(path)
                        snap[path] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        pass
    except OSError:
        pass
    return snap


def _rel_posix(path, folder):
    path, folder = _real_path(path), _real_path(folder)
    try:
        return path.relative_to(folder).as_posix()
    except ValueError:
        pass
    for parent in path.parents:   # the same folder in another upper/lower case spelling
        if parent.name.casefold() == folder.name.casefold() and _same_file(parent, folder):
            return path.relative_to(parent).as_posix()
    return None


def _overleaf_names(key, folder, paths, report):
    """{path: its name in the project, or None}. On a disk that ignores case or
    the Unicode form of a name, Main.tex opens main.tex as well, so a path is
    matched with the names that Overleaf uses."""
    ours = _load_json_map(_extracted_file()).get(key)
    known = {*(ours if isinstance(ours, dict) else {}), *web_removed_paths(key, folder),
             *(report.get("pending") or {}), *(report.get("protected") or []), *(_left_files(key))}
    names = {p: _rel_posix(p, folder) for p in paths}
    if any(rel and rel not in known for rel in names.values()):
        ignore_case = _case_insensitive(folder)

        def plain(name):
            return _nfc(name).casefold() if ignore_case else _nfc(name)
        spelling = {plain(n): n for n in known}
        names = {p: rel if rel is None or rel in known else spelling.get(plain(rel), rel)
                 for p, rel in names.items()}
    return names


def _refresh_texts(folder, report):
    """What a refresh wrote, skipped or found, for the user and the agent, so a
    pull into the user's files is never silent."""
    parts = []
    if report.get("written"):
        parts.append(f"pulled newer Overleaf content into {_names(report['written'])}")
    if report.get("conflicts"):
        parts.append(f"kept the newer local {_names(report['conflicts'])} (Overleaf's copy "
                     f"saved under {pathlib.Path(CACHE_DIR) / 'conflicts'})")
    if report.get("protected"):
        parts.append(f"skipped {_names(report['protected'])} (saved locally in the last 30 s)")
    failed = sorted((report.get("failed") or {}).items())
    parts += [f"{_show_name(rel)} {reason}" for rel, (reason, _) in failed[:5]]
    if failed[5:]:
        parts.append(f"{len(failed) - 5} more did not arrive either: {_names([rel for rel, _ in failed[5:]], 40)}")
    if report.get("left"):
        here = all(_path_exists_under(folder, rel) for rel in report["left"])
        parts.append(f"did not pull {_names(report['left'])}, because somebody is editing it on overleaf.com "
                     f"right now; " + ("the local copy is older until you read or edit that file" if here else
                                       "it is pulled once you read or edit that file"))
    lines = []
    if parts:
        line = f"[overleaf-sync-now] {_show_name(pathlib.Path(folder).name)}: " + "; ".join(parts) + "."
        if report.get("backup_dir"):
            line += f" Previous local versions: {report['backup_dir']}"
        if report.get("unsure"):
            line += f" (the one of {_names(report['unsure'], 40)} may hold edits that Overleaf had not received)"
        lines.append(line)
    # Said only once, and a client may cut a long note. A replaced local save
    # also blocks the next write.
    overwritten = _lost_web_edits(report)
    if overwritten:
        lines.append(_overwritten_text(overwritten))
    return lines + _replaced_texts(folder, report.get("replaced") or {})


def _replaced_texts(folder, replaced, tail=""):
    """`replaced`: {path: backup}. A paragraph for each of the first five."""
    found = sorted(replaced.items())
    texts = [_replaced_text(folder, rel, copy) + tail for rel, copy in found[:5]]
    if found[5:]:
        texts.append(f"[overleaf-sync-now] The same happened to {len(found) - 5} more file(s): "
                     f"{_names([rel for rel, _ in found[5:]], 40)}. Their local texts are saved under "
                     f"{os.path.commonpath([copy for _, copy in found])}.{tail}")
    return texts


def _refresh_notes(folder, report):
    """Everything a refresh has to tell: _refresh_texts and the warnings."""
    return [*_refresh_texts(folder, report), *report.get("warnings", [])]


def _replaced_text(folder, rel, copy):
    return (
        f"[overleaf-sync-now] {_show_name(rel)} was changed on both sides: it held a local save that "
        f"Overleaf had not received when Overleaf's newer version was pulled over it. The replaced "
        f"local text is saved at {copy}. Compare (`diff {_quoted(copy)} {_quoted(pathlib.Path(folder) / rel)}`) "
        f"and put back what is missing."
    )


def _lost_web_edits(report):
    return [(rel, x) for rel, found in sorted((report.get("overwritten") or {}).items()) for x in found]


def _overwritten_text(found):
    """`found`: [(path, entry of report["overwritten"])]. With several, the
    paths come first: a client may cut a long note."""
    size = min(200, 300 // len(found))

    def quote(sentences):
        more = f" and {len(sentences) - 3} more" if len(sentences) > 3 else ""
        return " | ".join(_remote_name(s, size) for s in sentences[:3]) + more

    def quotes(x):
        return ((f" Added on overleaf.com and now gone: {quote(x['lost'])}." if x["lost"] else "")
                + (f" Removed there and now back: {quote(x['back'])}." if x["back"] else "")
                + (f" Moved there and now in the old place again: {quote(x['moved'])}." if x["moved"] else ""))
    why = ("a file that arrives through Dropbox replaces Overleaf's copy, and {} saved without the web edit. That "
           "was an edit made here, or a version that this tool had just pulled")
    if len(found) > 1:
        lines = [f"[overleaf-sync-now] Web edits to {_names({rel for rel, _ in found})} seem to have been undone "
                 f"on Overleaf by later Dropbox saves: {why.format('these were')}. Tell the user, and restore the "
                 f"web edits in the local files unless they were undone on purpose. The web versions:"]
        lines += [f"  {_show_name(rel)}: {x['copy'] or 'in the History on overleaf.com'}" for rel, x in found]
        return "\n".join(lines + [f"  {_show_name(rel)}:{quotes(x)}" for rel, x in found if quotes(x)])
    rel, x = found[0]
    text = f"[overleaf-sync-now] A web edit to {_show_name(rel)} seems to have been undone on Overleaf "
    text += ("when the file was deleted or renamed through Dropbox." if x.get("gone") else
             f"by a later Dropbox save: {why.format('that one was')}.")
    if not quotes(x):
        return text + (" What it said is not known here. Tell the user, and look at the project's "
                       "History on overleaf.com.")
    where = f"is saved at {x['copy']}" if x["copy"] else "is in the project's History on overleaf.com"
    return text + (f"{quotes(x)} The web version {where}. Tell the user, and restore the web edit "
                   f"in the local file unless it was undone on purpose.")


def _hook_unresolved_message(res):
    folder = res.get("folder")
    reason = res.get("reason")
    head = (
        f"[overleaf-sync-now] Could not tell which Overleaf project {folder} belongs to"
    )
    if reason == "auth":
        return (
            f"{head}: not logged in to Overleaf.\n{_auth_recovery()}"
        )
    name = _remote_name(res.get("name"))
    link = f"    overleaf-sync-now link <project_id> {_quoted(folder)}"
    ask_id = (f"ask the user for the project id\n"
              f"  (the 24-character hex in https://www.overleaf.com/project/<id>) and run:\n{link}")
    # The usual case for an unknown name, and the one that needs nobody's help.
    wait = ("  If the folder was created, copied or renamed just now, there is nothing to fix:\n"
            "  Overleaf makes a project for it by itself once Dropbox has uploaded it. Wait about\n"
            "  a minute and retry. Go on below only if this still comes after a few minutes.")
    if reason == "unreadable":
        return f"{head}. {res.get('detail')}\n  If it does not pass, link the folder by hand: {ask_id}"
    if reason == "ambiguous":
        candidates = res.get("candidates") or []
        n = len(candidates)
        if res.get("similar"):
            why = (f"no project is named {name}, but Dropbox on Windows replaces characters such as "
                   f": ? * in folder names with _, so it may be one of these. Candidates:")
        elif res.get("numbered_base"):
            why = (f"no project is named {name}; the folder looks like a numbered duplicate of "
                   f"{_remote_name(res['numbered_base'])} ({n} living project(s) with that name). "
                   f"Refusing to guess. Candidates (most recent first):")
        else:
            why = (f"{n} living Overleaf projects are named {name}. Refusing to guess. "
                   f"Candidates (most recent first):")
        lines = [f"{head}: {why}"]
        for c in candidates:
            lines.append(f"    {c.get('id')}  lastUpdated={c.get('lastUpdated') or '?'}  "
                         f"{_remote_name(c.get('name'))}")
        if res.get("numbered_base"):
            lines.append(wait)
        lines += ["  Ask the user which one this folder is, then run:", link,
                  "  Do not pick a project id on the user's behalf."]
        if res.get("duplicates"):
            lines.append(f"  A link is not enough here. {_duplicate_names_note(res['duplicates'])}")
        return "\n".join(lines)
    # reason "none"
    why = res.get("detail") or f"no living (non-trashed, non-archived) Overleaf project is named {name}"
    lines = [f"{head}: {why}."]
    if _apps_overleaf_folder(folder) is None:
        lines.append(f"  Ask the user. If this copy should follow the same project, run (its files are then\n"
                     f"  compared with that project's, and older ones replaced):\n{link}\n"
                     f"  If it is a separate copy, delete the {PROJECT_MARKER} file in it.")
        return "\n".join(lines)
    if res.get("trashed"):
        lines.append("  Ask the user to restore that project on overleaf.com, or to give this folder\n"
                     "  another name. Then retry.")
    else:
        lines.append(wait)
    if res.get("copied_from"):
        lines.append("  Do not link it to the original's project unless the user says that both folders\n"
                     "  are the same paper: that project's text would then be pulled into this one.")
    lines.append(f"  If the project has another name on Overleaf, {ask_id}")
    if not res.get("detail"):
        lines.append("  `overleaf-sync-now projects --refresh` lists the user's projects.")
    lines.append(f"  If the user says this folder is not an Overleaf project at all, they can opt it\n"
                 f"  out with an empty file named {IGNORE_MARKER} in it (only with their OK).")
    return "\n".join(lines)


# Claude Code replaces a field of more than 10,000 characters with a short
# preview, and Codex shows about that much of a hook's text.
HOOK_TEXT_LIMIT = 9500


def _fit(texts, limit=HOOK_TEXT_LIMIT):
    """The texts as one. When they are too long, the longest are cut, so that
    the start of each is there: some things are said only once."""
    left = limit - len(texts)   # the line ends
    share = left
    for i, size in enumerate(sorted(map(len, texts))):
        share = max(left // (len(texts) - i), 20)
        if size > share:
            break
        left -= size
    return "\n".join(t if len(t) <= share else t[:share - 6] + " [...]" for t in texts)


def _hook_output_json(notes, event="PreToolUse"):
    """Exit-0 hook output both clients show: `systemMessage` is shown to the
    user, `hookSpecificOutput.additionalContext` is added to the model's
    context. (Claude Code never shows exit-0 stderr to the model, and shows
    it to the user only in debug logs; Codex ignores plain stdout.) No
    permissionDecision: the normal permission flow still applies."""
    # ASCII escapes: valid JSON whatever the console's code page is (a
    # Windows cp1252 stdout cannot encode a project named "论文").
    return json.dumps({
        "systemMessage": _fit(notes, 4000),
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": _fit(notes)},
    })


def _hook_time_limit():
    """The timeout our hook entries have in the clients' settings (the shortest
    one, as we cannot tell which client is calling)."""
    limits = []
    for path in (CLAUDE_SETTINGS, CODEX_HOOKS):
        try:
            hooks = _our_handlers(_pre_tool_use(_parse_json_config(path)), _runs_our_hook)
        except (OSError, ValueError):
            continue
        limits += [h["timeout"] for _, h in hooks if isinstance(h.get("timeout"), (int, float)) and h["timeout"] > 0]
    return min(limits, default=HOOK_TIMEOUT_SECONDS)


def _read_hook_input():
    """The hook payload. Read as bytes: the clients send UTF-8, while a Windows
    text stdin would decode it with the console's code page and garble a
    folder named "论文"."""
    stream = getattr(sys.stdin, "buffer", None)
    raw = stream.read() if stream is not None else sys.stdin.read()
    try:
        return json.loads(raw)
    except UnicodeDecodeError:
        return json.loads(raw.decode("utf-8", "replace"))


# What the running hook knows so far, for _hook_out_of_time.
_RUNNING = {}


def _found_so_far():
    """(blocks, notes) of a call that ends early. A lost web edit is reported
    only once, so what the checks have found must not go missing."""
    notes = list(_RUNNING.get("found_notes") or [])
    for entry in _RUNNING.get("projects") or []:
        if entry.get("report") and not entry.get("done"):
            try:
                notes += [(entry, text) for text in _refresh_notes(entry["folder"], entry["report"])]
            except Exception:   # the check goes on in another thread, or it crashed right there
                continue
    return ((_RUNNING.get("blocks") or []) + _by_project(_RUNNING.get("found") or []),
            (_RUNNING.get("notes") or []) + _by_project(notes))


def _hook_out_of_time(data, out):
    """Runs in a timer thread shortly before the client's limit. A download that
    stalls half-way, a name lookup or a disk that hangs has no time limit of its
    own, and a hook that the client kills does not block. So answer with what is
    known by now and end the process."""
    found = list(_RUNNING.get("found") or [])
    code = 2 if _RUNNING.get("blocks") or found else 0
    try:
        tool = data.get("tool_name") or "tool"
        for entry in _RUNNING.get("guarded") or []:
            report = entry.get("report") or {}
            if "pending" not in report:   # this check got nowhere, but an earlier one may know something
                report = {**report, "pending": _recall_pending(entry["key"], _wanted(entry, "targets"))}
            found += [(entry, text) for text in _pending_block(entry, report, tool)]
            # Also the one whose own answer is trickling in.
            if not report.get("answered") and not entry.get("done") and _overleaf_answers():
                found.append((entry, _not_checked(tool)))
        _RUNNING["found"] = found
        code = 2 if _RUNNING.get("blocks") or found else 0
        blocks, notes = _found_so_far()
        folder = _quoted(_RUNNING.get("folder") or "<project folder>")
        _finish_hook(blocks, notes + [
            f"[overleaf-sync-now] The check took too long and was stopped; the local copy may be "
            f"stale. Run `overleaf-sync-now sync {folder}`."], data, out)
    except SystemExit:
        out.stderr.flush()
        out.stdout.flush()
    finally:
        os._exit(code)


# Where the hook writes; `details` takes everything that the refresh prints.
_HookOut = namedtuple("_HookOut", "stdout stderr details")


def cmd_hook(args):
    import threading
    started = time.monotonic()
    _UNSAVED.clear()
    # No keychain / browser-store access from the hook (see _BROWSER_EXTRACTION).
    previous = _BROWSER_EXTRACTION["allowed"]
    _BROWSER_EXTRACTION["allowed"] = False
    # stdout is reserved for the one JSON object the hook may print, and stderr
    # begins with the reasons of a block; what the refresh prints comes after.
    out = _HookOut(sys.stdout, sys.stderr, io.StringIO())
    sys.stdout = sys.stderr = out.details
    data = None
    try:
        try:
            data = _read_hook_input()
        except Exception as e:
            # Don't block the edit, but surface the schema mismatch so future
            # hook-payload changes don't make us silently no-op.
            _finish_hook([], [f"[overleaf-sync-now] hook stdin not valid JSON ({e}); skipping."], {}, out)
        if not isinstance(data, dict):
            sys.exit(0)
        limit = _hook_time_limit()
        margin = min(HOOK_DEADLINE_MARGIN_SECONDS, limit / 5)
        _DEADLINE["at"] = started + limit - margin
        _RUNNING.clear()
        watchdog = threading.Timer(limit - margin / 2, _hook_out_of_time, (data, out))
        watchdog.daemon = True
        watchdog.start()
        try:
            _cmd_hook(data, out)
        except Exception as e:
            # Any other exit code (a traceback is exit 1) lets the call through.
            import traceback
            traceback.print_exc()
            _hook_crashed(data, e, out)
        finally:
            watchdog.cancel()
    finally:
        sys.stdout, sys.stderr = out.stdout, out.stderr
        _BROWSER_EXTRACTION["allowed"] = previous
        _DEADLINE["at"] = None


def _by_project(found):
    """The texts of [(entry, text)]. When the call touches several projects,
    each names its project, and one that holds for several comes once."""
    projects = _RUNNING.get("projects") or []
    texts, out = {}, []
    for entry, text in found:
        texts.setdefault(text, []).append(entry["folder"])
    for text, folders in texts.items():
        if len(projects) > 1:
            same_name = {f.name for f in folders} & {e["folder"].name for e in projects if e["folder"] not in folders}
            who = f"[overleaf-sync-now] {_names({str(f) if same_name else f.name for f in folders}, 40)}: "
            if not text.startswith(who):
                text = text.replace("[overleaf-sync-now] ", who, 1)
        out.append(text)
    return out


def _finish_hook(blocks, notes, data, out):
    """Report and exit: 2 with the reasons on stderr blocks the call; 0 with a
    JSON object on stdout lets it through and shows the notes."""
    details = [out.details.getvalue().strip()] if out.details.getvalue().strip() else []
    if blocks:
        # A block for replaced local text begins with the refresh's note on it.
        notes = [n for n in notes if not any(b.startswith(n) for b in blocks)]
        print(_fit(blocks + notes + details), file=out.stderr, flush=True)
    else:
        for text in notes + details:
            print(text, file=out.stderr)
        if notes:
            print(_hook_output_json(notes, data.get("hook_event_name") or "PreToolUse"), file=out.stdout, flush=True)
    if _time_left(1) >= 1:  # else better said twice than killed while waiting for a lock
        for entry in _RUNNING.get("projects") or []:
            _told(entry.get("report") or {})
    sys.exit(2 if blocks else 0)


def _hook_crashed(data, e, out):
    """A bug in this tool, or a state nobody thought of. Block a write to an
    Overleaf project (the copy was not checked), and let the rest through."""
    head = f"[overleaf-sync-now] internal error in the hook: {type(e).__name__}: {e}."
    managed = False
    try:
        plan = _hook_plan(data)
        points = [p.parent for p in map(_real_path, plan.paths)] + ([plan.cwd] if plan.cwd else [])
        points += [p for p, may_write in plan.folders if may_write]
        for point in points if plan.kind == "write" else ():
            res = resolve_project(point, verbose=False, allow_disambig_network=False, read_only=True)
            managed = managed or res["reason"] not in ("unmanaged", "ignored") or _is_shared_overleaf_folder(point)
    except Exception:
        managed = managed or any(_apps_overleaf_folder(p.parent) and not _opted_out_by_env(p)
                                 for p in map(_real_path, _payload_files(data)))
    blocks, notes = _found_so_far()
    if managed or blocks:
        _finish_hook(blocks + [
            f"{head} {data.get('tool_name') or 'The call'} blocked, because it is not known whether the "
            f"local copy is up to date. Run `overleaf-sync-now sync \"<project folder>\"`, then retry. If "
            f"this message comes back, stop and show it to the user, who can turn the hook off for this "
            f"project by listing its folder in the {IGNORE_ENV} variable."], notes, data, out)
    _finish_hook([], notes + [f"{head} The call was let through; a local Overleaf copy may be stale."], data, out)


def _payload_files(data):
    """The LaTeX files a call may write, found without the payload parser. In a
    patch or a shell command every word may be the path, and so may the folder
    it runs in; a command that only reads cannot be told apart here."""
    tool, tool_input = data.get("tool_name"), data.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    if tool in ("Edit", "Write"):
        path = tool_input.get("file_path")
        return [path] if isinstance(path, str) and _is_latex_path(path) else []
    text = str(tool_input.get("command"))
    if tool not in ("apply_patch", "Bash", "PowerShell") or not re.search(
            r"\.(?:%s)\b" % "|".join(LATEX_EXTS), text, re.IGNORECASE):
        return []
    cwd = pathlib.Path(str(data.get("cwd") or "."))
    return [cwd / word / "any.tex" for word in (".", *re.split(r"[\s'\"]+", text))]


def _project_folders(root):
    """The folders in which `find <root> -name '*.tex' -exec sed -i ...` changes
    files of a project: every folder with LaTeX files in Apps/Overleaf, linked
    or not, and folders elsewhere that somebody linked by hand."""
    if _apps_overleaf_folder(root) is not None:
        return []   # in one project

    def has_latex(folder):
        for _, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            if any(map(_is_latex_path, files)):
                return True
        return False
    found = []
    for shared in [root] if _is_shared_overleaf_folder(root) else _overleaf_roots_inside(root):
        try:
            found += [d for d in sorted(shared.iterdir()) if d.is_dir() and
                      ((d / PROJECT_MARKER).exists() or not d.name.startswith(".") and has_latex(d))]
        except OSError:
            continue
    return found + _linked_below(root)


def _linked_below(root):
    """The folders below `root` that belong to a project, those that somebody linked by hand as well."""
    # folders.json has the first copy of a project, once it was checked; `link` notes each folder at once.
    linked = [d for d in _load_json_map(_folders_file()).values() if isinstance(d, str)]
    linked += [key.partition(" ")[2] for key in _load_json_map(_links_file()) if " " in key and key[:1] != "?"]
    return [d for d in map(pathlib.Path, dict.fromkeys(linked))
            if d != root and d.is_relative_to(root) and (d / PROJECT_MARKER).is_file()]


def _unclear_folders(unclear, detail, tool):
    """(blocks, notes) for the folders that a command reached through a folder
    above them; `unclear`: {reason: [folders]}."""
    blocks, notes = [], []
    for reason, folders in unclear.items():
        names = f"{_names({f.name for f in folders}, 40)} in {folders[0].parent}"
        if reason == "network":
            notes.append(f"[overleaf-sync-now] could not reach Overleaf to resolve {names} ({detail}); the "
                         f"local copies may be stale.")
        elif reason == "auth":
            blocks.append(f"[overleaf-sync-now] Not logged in to Overleaf, so it is not known whether {names} "
                          f"are up to date. {tool} blocked.\n{_auth_recovery()}")
        else:
            blocks.append(
                f"[overleaf-sync-now] Could not tell which Overleaf projects these folders belong to: {names}. "
                f"{tool} blocked, because it may change their files and overwrite a newer web edit. Run the "
                f"command inside each project folder that is meant instead of in a folder above them. To see "
                f"what is wrong with one of these, run `overleaf-sync-now status --quick \"<folder>\"`.")
    return blocks, notes


def _hook_resolve(plan, tool):
    """Group what the call touches by project. Returns (projects, blocks,
    notes); projects is {sync key: {"pid", "folder", "targets": [files],
    "written": [those of them it may write], "named": whether the call itself
    names one of them, "direct": whether it writes one itself, "all": the guards
    must look at every LaTeX file, "areas": the folders in the project that it or a
    script writes to, "placed": whether these are known, so that it needs no file
    outside of them but its targets}}."""
    is_write = plan.kind == "write"
    projects, blocks, notes = {}, [], []
    results, reported = {}, set()
    # Resolve symlinks once, so the write-guard snapshot keys and the
    # web-removed lookup compare against the (resolved) project folder.
    # The last item: may the call write this file, or any LaTeX file in this folder?
    written, unknown = set(plan.written), plan.whole and plan.anywhere
    points = [(_real_path(p), "file", unknown or p in written) for p in plan.paths]
    points += [(_real_path(p), "folder", plan.whole and may_write) for p, may_write in plan.folders]
    written = {_real_path(p) for p in written}
    named = {_real_path(p) for p in set(plan.paths) - set(plan.derived)}
    direct = {_real_path(p) for p in plan.direct}
    into = {_real_path(p): all_of_it for p, all_of_it in plan.into}
    if plan.cwd is not None:
        points.append((_real_path(plan.cwd), "folder",
                       plan.whole and plan.here or not (plan.paths or plan.folders)))
    # A command run in Apps/Overleaf itself, or `find <Apps/Overleaf> ... -exec
    # sed -i`, may write to every project there.
    below = {m.parent for p, what, may_write in points
             if is_write and may_write and what == "folder" and _is_shared_overleaf_folder(p)
             for m in p.glob(f"*/{PROJECT_MARKER}")}
    if is_write and plan.whole and plan.in_place:
        # A search and replace changes every LaTeX file it finds, also in a
        # folder that nobody has linked yet, below the folders it names.
        roots = [p for p, may_write in plan.folders if may_write] or [plan.cwd]
        below |= {_real_path(d) for root in roots if root for d in _project_folders(_real_path(root))}
    elif is_write and plan.whole and not plan.anywhere:
        # `git pull` in a repository that has the paper in one of its folders
        home = _real_path(pathlib.Path.home())
        roots = {_real_path(r) for r in [*(p for p, may_write in plan.folders if may_write), *[plan.cwd] * plan.here] if r}
        # ... but nothing is unpacked in the Dropbox folder to change the projects in Apps/Overleaf.
        below |= {d for root in roots - {home, *home.parents} for d in map(_real_path, _linked_below(root))
                  if _apps_overleaf_folder(d) is None}
    points += [(p, "folder", True) for p in sorted(below)]
    unclear, detail = {}, None
    # A folder is reported once, so start with what may be written.
    for point, what, may_write in sorted(points, key=lambda x: not x[2]):
        start = point.parent if what == "file" else point
        # A folder that could not be resolved is not asked about again for the
        # next file of the same call: each try may cost a request.
        apps = _apps_overleaf_folder(start)
        res = results.get(start) or results.get(apps)
        if res is None and detail and point in below and not (point / PROJECT_MARKER).exists():
            res = {"reason": "network", "folder": point}   # the list of projects is the same for all
        if res is None:
            try:
                res = resolve_project(point, verbose=False)
            except Exception as e:
                res = {"reason": "error", "folder": apps, "detail": f"{type(e).__name__}: {e}"}
            results[start] = res
            if apps is not None and res["reason"] != "ok":
                results[apps] = res
        reason = res["reason"]
        if reason == "ok":
            pid, folder = res["project_id"], res["folder"]
            key = _sync_key(pid, folder)
            entry = projects.setdefault(key,
                                        {"key": key, "pid": pid, "folder": folder, "targets": [],
                                              "written": [], "named": False, "direct": False, "all": False,
                                              "areas": set()})
            if what == "file":
                entry["targets"].append(point)
                entry["named"] = entry["named"] or point in named
                entry["direct"] = entry["direct"] or point in direct
                if point in written:
                    entry["written"].append(point)
            entry["all"] = entry["all"] or (is_write and what == "folder" and may_write)
            if point in into:
                entry["areas"].add(_rel_posix(point, folder))
            continue
        if reason == "unmanaged":
            notes += _unprotected_note_once(point)
        if reason in ("unmanaged", "ignored") or (str(res.get("folder")), reason) in reported:
            continue
        reported.add((str(res.get("folder")), reason))
        if point in below:
            detail = detail or (res.get("detail") if reason == "network" else None)
            unclear.setdefault(reason, []).append(point)
            continue
        if reason == "error":
            if is_write and may_write and apps is not None:
                # Fail closed under Apps/Overleaf/<name>/, as for any other
                # folder whose project cannot be determined.
                blocks.append(
                    f"[overleaf-sync-now] Could not tell which Overleaf project {apps} belongs "
                    f"to ({res['detail']}). {tool} blocked so a possibly-stale local copy is not "
                    f"edited. Run `overleaf-sync-now status --quick {_quoted(apps)}` to see the error, "
                    f"then retry."
                )
            else:
                notes.append(f"[overleaf-sync-now] hook: could not resolve project for {point}: "
                             f"{res['detail']}; skipping.")
        elif reason == "network":
            # A network or sandbox failure says nothing about the copy: pass.
            notes.append(
                f"[overleaf-sync-now] could not reach Overleaf to resolve {res.get('folder')} "
                f"({res.get('detail')}); local copy may be stale."
            )
        elif is_write and may_write:
            blocks.append(_hook_unresolved_message(res) +
                          f"\n[overleaf-sync-now] {tool} blocked so a possibly-stale "
                          f"local copy is not edited. Retry after fixing the above.")
        else:
            text = _hook_unresolved_message(res)
            notes.append((_login_note(text) if reason == "auth" else text) +
                         f"\n[overleaf-sync-now] {tool} allowed, but the local copy "
                         f"may be stale; edits will be blocked until this is fixed.")
    for entry in projects.values():
        # f"{PAPER}/tables/{n}.tex" names PAPER as well, but `git pull` in PAPER changes all of it.
        top = {_real_path(entry["folder"]), *_real_path(entry["folder"]).parents}
        entry["areas"] = {a for a in entry["areas"] if a not in (None, ".")}
        entry["placed"] = bool(into) and not any(into.get(p) for p in top) and bool(entry["areas"] or not top & set(into))
        if unknown and not entry["all"]:
            # `cat <project>/main.tex; python3 fix.py` in another folder: the
            # script may write any file that the command names.
            entry["written"] = list(entry["targets"])
    more_blocks, more_notes = _unclear_folders(unclear, detail, tool)
    return projects, blocks + more_blocks, notes + more_notes


def _login_note(text):
    """`text`, the full instructions for a missing login, for a call that goes
    ahead without one. An agent reads ten files in a row, so for the next ten
    minutes the calls get only its first line and the command. A blocked write
    always gets all of it."""
    if _RUNNING.setdefault("login_said", _fresh(_load_json_map(_notes_seen_file()).get("login"), 600)):
        return (f"{text.splitlines()[0]} The user has to run `overleaf-sync-now login` in their own terminal; "
                f"never ask for the cookie in this chat.")
    _update_json_map(_notes_seen_file(), lambda d: d.__setitem__("login", time.time()))
    return text


def _notes_seen_file():
    """{folder, or "login": time}: when a note that is not repeated each time was last shown."""
    return pathlib.Path(CACHE_DIR) / "unprotected-seen.json"


def _unprotected_note_once(path):
    """[note] when a file lies in what looks like Overleaf's Dropbox folder
    under a name we do not know, once a week per folder; else []."""
    note = _maybe_unprotected_overleaf(path)
    seen = _notes_seen_file()
    folder = note and note.split(" is NOT checked")[0]
    if note is None or _fresh(_load_json_map(seen).get(folder), 7 * 86400):
        return []
    _update_json_map(seen, lambda d: d.__setitem__(folder, time.time()))
    return [f"[overleaf-sync-now] NOTE: {note}"]


def _overleaf_answers():
    """Has Overleaf sent the history of any project of this call?"""
    return any((e.get("report") or {}).get("answered") for e in _RUNNING.get("projects") or [])


def _not_checked(tool, is_write=True):
    text = ("[overleaf-sync-now] not checked, because the other projects in this command took all the time that "
            "the hook has.")
    if not is_write:
        return f"{text} The local copy may be stale."
    return (f"{text} {tool} blocked so it does not overwrite a newer web edit there. Run the command for one "
            f"project at a time, or sync the projects first: `overleaf-sync-now sync <folder>` has no time limit.")


def _hook_refresh(key, entry, tool, is_write):
    """Refresh one project unless that was done a moment ago. Returns (report,
    blocks, notes); the report is None when Overleaf was not asked."""
    pid, folder, wanted = entry["pid"], entry["folder"], _wanted(entry, "targets")
    window = WRITE_DEBOUNCE_SECONDS if is_write else DEBOUNCE_SECONDS

    def just_done():
        return is_debounced(key, window=window) and not any(
            wanted is None or p in wanted for p in _left_files(key))

    def known():
        """Nothing to ask, but a read of a file that did not arrive is told so."""
        pending = _recall_pending(key, wanted) if wanted and not is_write else {}
        return None, [], _outdated_notes(folder, {"pending": pending}, wanted)
    if just_done():
        return known()
    # Overleaf is there, but no time is left to ask it. That is not "offline",
    # where the call goes ahead.
    if _time_left(1) < 1 and _overleaf_answers():
        text = [_not_checked(tool, is_write)]
        return (None, text, []) if is_write else (None, [], text)
    report, blocks, notes = {}, [], []
    entry["report"] = report
    # Calls of one turn, or of several agents, arrive together. One of them
    # asks Overleaf; the others wait for it and use its result.
    with _file_lock(f"sync-{key}", _time_left(60)) as lock:
        if lock == "waited" and just_done():
            return known()
        checked, asked, answered = True, time.time(), False
        try:
            if refresh_project(pid, folder, report=report, wanted=wanted) == "empty_history":
                report["pending"] = _recall_pending(key, wanted)
                notes.append("[overleaf-sync-now] Overleaf reports no history for this project, so nothing was "
                             "compared; the local copy may be stale.")
            answered = True
            if _time_left(60) >= 60:  # a side check, once a day: never the reason to run out of time
                notes += [f"[overleaf-sync-now] NOTE: {n}" for n in _linked_project_notes(pid, folder)]
        except RateLimited as e:
            # Transient. Don't block, and don't claim the copy is fresh
            # for writes (a later write must probe again). Reads still
            # share the debounce so a read burst doesn't dig deeper.
            checked = not is_write
            report.setdefault("pending", _recall_pending(key, wanted))
            notes.append(f"[overleaf-sync-now] {e} Local file may be slightly stale.")
        except (AuthExpired, ProjectNotFound, LinkInDoubt) as e:
            # The user has to act. Block writes (exit 2: Claude Code and
            # Codex feed stderr to the model so it can ask the user) and
            # let reads through with a warning.
            checked = False
            fixed = "After re-auth, retry." if type(e) is AuthExpired else "Retry once that is fixed."
            if is_write:
                blocks.append(f"[overleaf-sync-now] {e}\n[overleaf-sync-now] {tool} blocked to prevent "
                              f"writing over a possibly-stale local copy. {fixed}")
            else:
                text = f"[overleaf-sync-now] {e}"
                notes.append(f"{_login_note(text) if type(e) is AuthExpired else text}\n[overleaf-sync-now] {tool} "
                             f"allowed, but the local copy may be stale; edits stay blocked until this is fixed.")
        except Exception as e:
            # Network, sandbox block, an answer that cannot be used, a local
            # write failure: don't block, unless a web change to the target is
            # known (see _pending_hits); debounce so the next call doesn't
            # retry immediately.
            report.setdefault("pending", _recall_pending(key, wanted))
            if is_write and not report.get("answered") and _time_left(1) < 1 and _overleaf_answers():
                blocks.append(_not_checked(tool))
            elif isinstance(e, NetworkUnavailable) or _is_network_exception(e):
                # Offline or sandboxed: nothing is known about auth, so
                # never block or send the agent to re-auth (documented
                # policy: transient errors pass through with a note).
                text = str(e) if isinstance(e, NetworkUnavailable) else _network_unavailable_message(e)
                verdict = "not refreshed" if report.get("pending") else f"{tool} allowed without a refresh"
                notes.append(f"[overleaf-sync-now] {text}\n[overleaf-sync-now] {verdict}; "
                             f"the local copy may be stale.")
            elif isinstance(e, OSError):
                notes.append(f"[overleaf-sync-now] refresh could not write local files in {folder}: {e}")
            elif isinstance(e, (RuntimeError, *_DAMAGED)):
                notes.append(f"[overleaf-sync-now] refresh failed: {e}; will retry after debounce.")
            else:
                raise   # a bug here, not Overleaf's answer: _hook_crashed blocks a write
        # A change that did not land has to be met by the next write as well,
        # not hidden behind the write debounce.
        unfinished = report.get("protected") or report.get("pending")
        if checked or unfinished:
            _remember_pending(key, report)
        # A web edit made during a slow download is not in it, so the window
        # counts from the question to Overleaf, not from the end of the pull.
        if checked:
            mark_synced(key, ago=WRITE_DEBOUNCE_SECONDS if unfinished else
                        time.time() - asked if answered else 0)
    if not is_write:  # a write is blocked for them, see _pending_block
        # No names: a search or a build of the whole project.
        notes += _outdated_notes(folder, report, wanted or None)
    notes += _refresh_notes(folder, report)
    return report, blocks, notes


def _outdated_notes(folder, report, wanted):
    """[text] for files that are read although a newer version is known."""
    old = [(r, why) for r, why in _pending_hits(folder, report, wanted)
           if why and r not in (report.get("failed") or {})]
    return [f"[overleaf-sync-now] {_names([r for r, _ in old])} changed on Overleaf, and that "
            f"version is not here yet: it {old[0][1]}. The local copy is outdated."] if old else []


def _pending_hits(folder, report, wanted):
    """[(path, reason)]: targets known to be newer on Overleaf that did not land
    here. A web edit of more than half an hour ago that the local file is newer
    than does not count: Dropbox has delivered it by now, and whoever saved
    the file since had seen it."""
    now, out = time.time(), []
    for rel, (when, reason) in sorted((report.get("pending") or {}).items()):
        if not (wanted is None or rel in wanted) or not _is_latex_path(rel):
            continue
        if when is not None and now - when > DROPBOX_DELIVERY_SECONDS and _newer_than(folder, rel, when):
            continue
        out.append((rel, reason))
    return out


def _pending_block(entry, report, tool):
    """[text] when a web change to a file this write touches is known, but could
    not be fetched or written: the write would replace the web edit."""
    folder = entry["folder"]
    pending = _pending_hits(folder, report, _wanted(entry))
    if not pending:
        return []
    sure = [(r, reason) for r, reason in pending if reason]
    what = (f"{_names([r for r, _ in sure])} changed on Overleaf, and that version is not here yet: "
            f"it {sure[0][1]}" if sure else
            f"It is not known whether {_names([r for r, _ in pending])} is up to date: this copy has "
            f"to be compared with the whole project on Overleaf, and the download failed")
    return [
        f"[overleaf-sync-now] {what}. {tool} blocked so it does not overwrite "
        f"{'the web edit' if sure else 'a web edit'}. Run `overleaf-sync-now sync {_quoted(folder)}`, read "
        f"the file again, then retry. If the sync fails, tell the user what it says and do not work "
        f"around it."
    ]


def _wanted(entry, which="written"):
    """The files a call may write ("targets": or read), as paths in the project;
    None = any LaTeX file, when the command does not name its targets. One that
    writes some of them itself (`python3 x.py > table.tex`) needs only those pulled,
    but names in a script (`python3 x.py`) do not stand for all it writes: it needs
    all files in the folders it writes to, or every file when they are not known."""
    inside = set()
    if entry["all"]:
        if which != "targets" or not (entry["placed"] or entry["direct"]):
            return None
        known = {*_known_digests(entry["key"]), *_left_files(entry["key"]), *_local_files(entry["folder"])}
        inside = {rel for rel in known if entry["placed"] and any(rel.startswith(f"{area}/") for area in entry["areas"])}
    names = _overleaf_names(entry["key"], entry["folder"], entry[which], entry.get("report") or {})
    return {*names.values(), *inside} - {None}


def _asked_file():
    return pathlib.Path(CACHE_DIR) / "asked.json"


def _ask_once(source, key, wanted):
    """Take the {path: copy} entries of a pending file that this write touches.
    Each stops one write; the agent's next try goes through. Calls sent
    together in one turn are one try, so an entry keeps stopping writes for a
    few seconds after it was first shown."""
    entries = {r: c for r, c in _pending(source, key).items() if wanted is None or r in wanted}
    now, name = time.time(), f"{key}/{source.name}"

    def shown(d):
        """{path: [time, copy]} of the last seconds."""
        entry = d.get(name) if isinstance(d.get(name), dict) else {}
        return {r: v for r, v in entry.items()
                if isinstance(v, list) and len(v) == 2 and _fresh(v[0], SAME_TURN_SECONDS)}
    hit = {r: c for r, (_, c) in shown(_load_json_map(_asked_file())).items() if wanted is None or r in wanted}
    hit.update(entries)
    if entries:
        # In this order: a parallel call that no longer finds the entry in the
        # pending file has to find it here.
        _update_json_map(_asked_file(), lambda d: d.__setitem__(
            name, {**shown(d), **{r: [now, c] for r, c in entries.items()}}))
        _update_pending(source, key, drop=list(entries))
    return hit


def _guard_write(key, entry, plan, data, report, before, reader):
    """The reasons not to let this write go ahead although the refresh worked."""
    pid, folder, targets = entry["pid"], entry["folder"], entry["written"]
    tool = data.get("tool_name") or "tool"
    names = _overleaf_names(key, folder, targets, report)
    wanted = _wanted(entry)
    if wanted and report.get("written"):   # `cp out/*.tex PROJ` replaces a file that has just come, too
        now_there = map(_real_path, _hook_plan(data).written)
        wanted |= set(_overleaf_names(key, folder, now_there, report).values()) - {None}
    blocks = []

    # Guard 1: a file this call is about to modify was rewritten since the
    # call came in, by our refresh or by one we waited for. The agent's edit
    # was planned against the old bytes, so make it re-read first (a
    # whole-file Write would otherwise discard the web edit just pulled in).
    after = _latex_snapshot(folder, () if entry["all"] else targets)
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    hit = {_rel_posix(k, folder) or k for k in changed}
    hit |= {r for r in report.get("written") or [] if _is_latex_path(r) and (wanted is None or r in wanted)}
    # ... or by a refresh for another call or another agent, which this one was
    # never told about. Only a write of the whole file, or of lines by number,
    # can lose the new text; an edit names the old text and fails when it is gone.
    # So does deleting the file, or moving it out of the folder.
    deletes = _pure_delete_targets(data, folder) if targets else set()
    gone = web_removed_paths(key, folder)
    deleted = {names[p] for p in targets if _path_key(p) in deletes}
    rewritten = [p for p in targets if _path_key(p) not in deletes] if not plan.in_place else ()
    if entry["all"] and (plan.unseen or not entry["named"]) and not plan.in_place:
        rewritten = after   # `cp ../draft/*.tex .`, or a script that builds the names
    rewritten = set(_overleaf_names(key, folder, rewritten, report).values())
    # Not a file that Overleaf no longer has: it may be deleted, and guard 2
    # stops everything else.
    skip = {None, *gone, *(report.get("failed") or ())}
    unread = {*_unread_pulls(key, rewritten - skip, reader, plan.by_line),
              *_unread_pulls(key, deleted - skip, reader)} - hit
    own = (" If the command puts its own text into them, carry the web edits over: else they are lost, and no later "
           "check reports it.") if tool in ("Bash", "PowerShell") and not plan.in_place else ""
    if unread:
        blocks.append(
            f"[overleaf-sync-now] Newer web edits were pulled into {_names(unread)} earlier, and you have "
            f"not read them yet. Read the file(s), then retry; this {tool} was blocked so that they do not "
            f"get lost.{own}"
        )
    if hit:
        blocks.append(
            f"[overleaf-sync-now] Refreshed from Overleaf: newer web edits were just "
            f"pulled into {_names(hit)}. Re-read the file(s) before editing; this {tool} "
            f"was planned against the old content and was blocked so it does not "
            f"overwrite them.{own} If this message comes back for the same file, stop and tell the "
            f"user: someone is editing it on overleaf.com right now."
        )

    # Guard 1b: a web change is pending for a file the refresh had to leave
    # alone because it was saved locally in the last 30 s (the protect
    # window; the cached version is held). Both sides changed the file, so a
    # write now would overwrite the web edit.
    recent = [r for r in report.get("protected") or [] if wanted is None or r in wanted]
    if recent:
        copies = [report["web_copies"][r] for r in recent[:5] if r in report.get("web_copies", {})]
        blocks.append(
            f"[overleaf-sync-now] Conflict: {_names(recent)} changed on Overleaf, and was also "
            f"saved locally in the last 30 s (that save may not have reached Overleaf "
            f"yet), so the web version was not pulled"
            f"{'; it is saved at ' + ', '.join(copies) if copies else ''}. {tool} blocked so it does "
            f"not overwrite the web edit. Do exactly this:\n"
            f"  1. Run `overleaf-sync-now sync --wait {_quoted(folder)}`. It waits until the "
            f"local save is 30 s old (well under a minute), then pulls the web version "
            f"(the local copy is backed up first under "
            f"{pathlib.Path(CACHE_DIR) / 'backups'}). Do not retry the edit before that.\n"
            f"  2. Read {_names(recent)} again and check that both your recent change and the "
            f"web edit are there; redo whatever is missing.\n"
            f"  3. Then retry the edit. If the sync replaced your recent save, the edit is blocked "
            f"once more, with the path of its backup. If this message comes back for the same file, "
            f"stop and tell the user: someone is editing it on overleaf.com right now."
        )

    # Guard 1c: a web change to the target is known, but is not here yet.
    blocks += _pending_block(entry, report, tool)

    # Guard 1d: a full comparison found that a target was changed locally after
    # Overleaf last changed it (edits Overleaf never received) and kept it,
    # saving Overleaf's version aside. Persisted, so the first write after the
    # pull is blocked once even when a Read (or another call) did the pull.
    kept = _ask_once(_pending_conflicts_file(), key, wanted)
    shown = sorted(kept.items())[:5]
    for rel, copy in shown:
        name = _show_name(rel)
        if not pathlib.Path(copy).exists():
            # The saved copy was deleted (or the data dir moved): the
            # warning still holds, but there is nothing to diff.
            blocks.append(
                f"[overleaf-sync-now] Conflict: {name} differs from Overleaf's copy and "
                f"was changed locally after Overleaf last changed it, so it may hold "
                f"edits Overleaf never received. Overleaf's saved copy ({copy}) is no "
                f"longer there. {tool} blocked: compare the file with the project's "
                f"History on overleaf.com and ask the user which version to keep. Then "
                f"retry the edit; this check does not repeat for this file."
            )
            continue
        blocks.append(
            f"[overleaf-sync-now] Conflict: {name} differs from Overleaf's copy, and the "
            f"local file was changed after Overleaf last changed it, so it may hold edits "
            f"Overleaf never received. The local file was kept; Overleaf's version was "
            f"saved to {copy}. {tool} blocked: show the user both versions (for example "
            f"`diff {_quoted(folder / rel)} {_quoted(copy)}`) and ask which to keep before editing. "
            f"Then retry the edit; this check does not repeat for this file."
        )
    if len(kept) > len(shown):
        rest = sorted(kept)[len(shown):]
        blocks.append(
            f"[overleaf-sync-now] The same holds for {len(rest)} more file(s): {_names(rest, 40)}. "
            f"Overleaf's versions are under {pathlib.Path(CACHE_DIR) / 'conflicts' / pid}."
        )

    # Guard 1e: a pull replaced a local save that Overleaf had not received.
    blocks += _replaced_texts(folder, _ask_once(_replaced_file(), key, wanted),
                              f" {tool} blocked once so that this is not missed; retry when done.")

    # Guard 2: the target was deleted or renamed on the web. Deleting the
    # outdated local copy is fine (it cannot re-create the file on
    # Overleaf); anything else that touches the old path is not.
    old = {names[p]: gone[names[p]] for p in targets if names[p] in gone and _path_key(p) not in deletes}
    # `find . -name '*.tex' -exec sed -i ...` reaches them too. A script that
    # runs next to `cat main.tex` is not taken for one that changes every file.
    unnamed = entry["all"] and (not entry["named"] or plan.in_place and not targets)
    if unnamed:
        old = {rel: new for rel, new in gone.items() if _is_latex_path(rel)}
    if len(old) > 5 or (old and unnamed):
        blocks.append(
            f"[overleaf-sync-now] {tool} blocked: it may change files that are outdated copies: "
            f"{_gone_names(old, 40)}. An edit would re-create them there through Dropbox. "
            f"Name the files to change in the command, without these, or delete these local copies first "
            f"(allowed). Before that, compare a renamed one with the new file (text that is only in the old "
            f"one was never on Overleaf), and ask the user about a deleted one."
        )
        return blocks
    for rel, new in sorted(old.items()):
        name = _show_name(rel)
        if new:
            here = " (refreshed locally)" if _path_exists_under(folder, new) else (
                f", which is not here yet. Run `overleaf-sync-now sync {_quoted(folder)}` to get it")
            new = _show_name(new)
            blocks.append(
                f"[overleaf-sync-now] {name} was renamed on Overleaf to {new}{here}"
                f". {tool} blocked: editing the old path would re-create it on "
                f"Overleaf through Dropbox. Edit {new} instead. Before deleting the outdated local "
                f"{name} (allowed), compare the two: text that is only in the old file was never on "
                f"Overleaf."
            )
        else:
            blocks.append(
                f"[overleaf-sync-now] {name} was deleted on Overleaf. {tool} blocked: "
                f"editing it would re-create it on Overleaf through Dropbox. Ask the "
                f"user. If it should stay deleted, delete the outdated local copy "
                f"(deleting it is allowed). If it should come back, the user re-creates "
                f"it on Overleaf first; edits are allowed again after the next refresh."
            )
    return blocks


def _cmd_hook(data, out):
    tool = data.get("tool_name") or "tool"
    plan = _hook_plan(data)
    if plan.kind is None:
        sys.exit(0)
    _after_an_upgrade()
    is_write = plan.kind == "write"
    # Each agent has read its own set of files; a subagent shares the session id.
    reader = f"{data.get('session_id') or ''}/{data.get('agent_id') or ''}"
    projects, blocks, notes = _hook_resolve(plan, tool)
    found_blocks, found_notes = [], []   # [(project, text)]
    _RUNNING.update(blocks=blocks, notes=notes, found=found_blocks, found_notes=found_notes,
                    projects=list(projects.values()),
                    guarded=[e for e in projects.values() if is_write and (e["all"] or e["written"])])
    reads = []
    for key, entry in projects.items():   # what may be written comes first
        folder = _RUNNING["folder"] = entry["folder"]
        # False when the call only runs in this folder, or only reads from it.
        guarded = is_write and bool(entry["all"] or entry["written"])
        before = _latex_snapshot(folder, () if entry["all"] else entry["written"]) if guarded else None
        if guarded:
            _note_local_saves(key, folder, before)
        report, new_blocks, new_notes = _hook_refresh(key, entry, tool, guarded)
        found_notes += [(entry, text) for text in new_notes]
        names = _overleaf_names(key, folder, [*plan.shown, *plan.glimpsed, *entry["targets"]], report or {})
        reads.append((key, names))
        if guarded:
            new_blocks += _guard_write(key, entry, plan, data, report or {}, before, reader)
        else:
            gone = web_removed_paths(key, folder) if entry["targets"] else {}
            for rel in sorted({names[p] for p in entry["targets"]} & set(gone)):
                new = gone[rel]
                found_notes.append((entry, (
                    f"[overleaf-sync-now] NOTE: {_show_name(rel)} was "
                    f"{'renamed on Overleaf to ' + _show_name(new) if new else 'deleted on Overleaf'}; "
                    f"this local copy is outdated.")))
        entry["done"] = True
        if new_blocks:
            # A blocked write must not leave the 3 s write debounce set: the
            # retry (or the next Edit of the same turn) has to probe again and
            # meet the same guards, not slip through unchecked.
            clear_synced([key])
            found_blocks += [(entry, text) for text in new_blocks]
    blocks, notes = blocks + _by_project(found_blocks), notes + _by_project(found_notes)
    for key, names in reads if not blocks else ():   # a blocked command shows nothing
        _note_read(key, {names[p] for p in plan.shown} - {None}, reader)
        _note_read(key, {names[p] for p in plan.glimpsed} - {None}, reader, "glimpsed")
    if _UNSAVED:
        notes.append(
            f"[overleaf-sync-now] Could not save what this check found in {CACHE_DIR} "
            f"({_UNSAVED[0].strerror or _UNSAVED[0]}). Until that folder can be written again, every call "
            f"asks Overleaf anew, which is slow, and warnings can be missed. Tell the user.")
    _finish_hook(blocks, notes, data, out)


# -------- install / uninstall --------

HOME = pathlib.Path.home()
# Claude Code reads its configuration from $CLAUDE_CONFIG_DIR when set (one
# directory per account), else ~/.claude. Codex CLI uses $CODEX_HOME, else
# ~/.codex. ~/.agents/skills is the Codex user skills folder either way.
CLAUDE_DIR = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or (HOME / ".claude")).expanduser()
CODEX_HOME = pathlib.Path(os.environ.get("CODEX_HOME") or (HOME / ".codex")).expanduser()
SKILL_TARGETS = {
    "Claude Code": CLAUDE_DIR / "skills" / "overleaf",
    # Codex CLI (and other Agent Skills clients) read user skills from
    # ~/.agents/skills (the documented user location); <= 0.4.x used
    # ~/.codex/skills, and two copies make Codex list the skill twice.
    "Codex CLI": HOME / ".agents" / "skills" / "overleaf",
}
# Copies written by <= 0.4.x. Removed on install (when ours) so Codex does not
# list the skill twice, and on uninstall.
LEGACY_SKILL_TARGETS = {
    "Codex CLI (legacy ~/.codex/skills)": CODEX_HOME / "skills" / "overleaf",
}
CLAUDE_SETTINGS = CLAUDE_DIR / "settings.json"
CODEX_HOOKS = CODEX_HOME / "hooks.json"
SETTINGS_BACKUP_SUFFIX = ".bak-overleaf-sync-now"


def _env_dir_is(var, path):
    """True when $var names `path` (the user pointed the tool at it, so it
    counts as present even before the client has created it)."""
    value = os.environ.get(var)
    if not value:
        return False
    try:
        return pathlib.Path(value).expanduser().resolve() == pathlib.Path(path).resolve()
    except OSError:
        return False


def _claude_present():
    return CLAUDE_SETTINGS.parent.exists() or _env_dir_is("CLAUDE_CONFIG_DIR", CLAUDE_SETTINGS.parent)


def _codex_present():
    return CODEX_HOME.exists() or _env_dir_is("CODEX_HOME", CODEX_HOME)


def _is_ephemeral_install(path):
    """A uvx / `uv run --with` environment lives in uv's cache and can be
    garbage-collected at any time, so a hook pointing into it breaks later."""
    parts = [x.lower() for x in pathlib.PurePath(str(path)).parts]
    if any(x.startswith("archive-v") or x.startswith("builds-v") for x in parts):
        return True
    cache = os.environ.get("UV_CACHE_DIR")
    if cache:
        try:
            return pathlib.Path(path).resolve().is_relative_to(pathlib.Path(cache).resolve())
        except OSError:
            return False
    return False


def _cli_path():
    """Absolute path of the overleaf-sync-now executable, or None.

    The hooks must name it absolutely: Claude Code runs hook commands with
    its own PATH, and a hook that cannot start (exit 127) does not block the
    tool call. The running entry point comes first: an older copy that is
    first on PATH must not end up in the hooks. ~/.local/bin is often not on
    PATH (e.g. uv from Homebrew), so this also looks in the scripts directory
    of this Python (the uv tool environment) and in `uv tool dir --bin`. A
    throwaway uvx copy is returned only when there is no permanent one;
    install refuses it."""
    def usable(c):
        return bool(c) and os.path.isfile(c) and os.access(c, os.X_OK)

    argv0 = sys.argv[0] if sys.argv else ""
    candidates = []
    if argv0 and os.path.basename(argv0).lower().startswith("overleaf-sync-now"):
        # The Windows launchers cut ".exe" off argv[0].
        candidates += [argv0, argv0 + ".exe"]
    candidates.append(shutil.which("overleaf-sync-now"))
    exe_dir = pathlib.Path(sys.executable).parent
    candidates += [str(exe_dir / "overleaf-sync-now"), str(exe_dir / "overleaf-sync-now.exe")]
    found = [os.path.abspath(c) for c in candidates if usable(c)]
    for c in found:
        if not _is_ephemeral_install(c):
            return c
    try:
        out = subprocess.run(["uv", "tool", "dir", "--bin"], capture_output=True, encoding="utf-8",
                             errors="replace", timeout=10, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    for name in ("overleaf-sync-now", "overleaf-sync-now.exe"):
        c = str(pathlib.Path(out) / name) if out else ""
        if usable(c):
            return os.path.abspath(c)
    return found[0] if found else None


def _login_by_path():
    """`login` with the CLI's full path, for a terminal that does not find the
    bare name (opened before the install changed PATH). On Windows this is the
    PowerShell form. None when the path is unknown."""
    found = _cli_path()
    if not found:
        return None
    if os.name == "nt":
        return f'& "{found}" login'
    import shlex
    return f"{shlex.quote(found)} login"


def _kept_hook_settings(existing):
    """The settings a user may have put on our hook entry that carry over to
    its replacement: a longer timeout, what to do when the hook fails, and
    Codex's two context options. Never `async`: a hook that runs in the
    background cannot stop an edit."""
    kept = {}
    timeout = existing.get("timeout")
    if isinstance(timeout, (int, float)) and timeout > HOOK_TIMEOUT_SECONDS:
        kept["timeout"] = timeout
    if existing.get("onFailure") in ("block", "continue"):
        kept["onFailure"] = existing["onFailure"]
    for key in ("additionalContextLimit", "includeWorkspaceRoots"):
        if key in existing:
            kept[key] = existing[key]
    return kept


def _claude_hook_handler(existing=None):
    """Exec-form Claude Code hook handler: `command` is spawned directly with
    `args`, no shell. Shell form (`"<path>" hook`) is a parse error under
    PowerShell, which Claude Code uses on Windows without Git Bash, and a hook
    that fails to start does not block the tool call. Exec form also resolves
    a bare `overleaf-sync-now` on PATH when the absolute path is unknown."""
    return {
        "type": "command",
        "command": _cli_path() or "overleaf-sync-now",  # install refuses to run without a path
        "args": ["hook"],
        "timeout": HOOK_TIMEOUT_SECONDS,
        **_kept_hook_settings(existing or {}),
    }


def _codex_hook_handler(existing=None):
    """Shell-form Codex hook handler, with a Windows variant."""
    return {
        "type": "command",
        "command": _hook_command(),
        "commandWindows": _hook_command_windows(),
        "timeout": HOOK_TIMEOUT_SECONDS,
        "statusMessage": "overleaf-sync-now: checking Overleaf for newer edits",
        **_kept_hook_settings(existing or {}),
    }


def _hook_command():
    """Shell-form command string (Codex `command`)."""
    found = _cli_path()
    if found:
        import shlex
        return f"{shlex.quote(found)} hook"
    return "overleaf-sync-now hook"


def _hook_command_windows():
    """Codex `commandWindows`. Codex runs hook commands through the session
    shell (PowerShell by default on Windows, else cmd.exe /C). A bare,
    unquoted path parses in both; one with a space or a sign that PowerShell
    reads as syntax (O'Brien, R&D) needs quotes and PowerShell's call operator."""
    found = _cli_path() if os.name == "nt" else None
    if not found:
        return "overleaf-sync-now hook"
    if re.search(r"[^\w.:\\/~-]", found):
        return '& "' + re.sub(r"([`$])", r"`\1", found) + '" hook'
    return f"{found} hook"


def _runs_our_hook(handler):
    """Whether a hook handler runs our hook (CLI form, exec form, earlier
    python-script form), also as a part of a command of the user's."""
    cmd = handler.get("command") or handler.get("commandWindows")
    if not cmd:
        return False
    args = handler.get("args")
    s = " ".join(map(str, [cmd, *(args if isinstance(args, list) else [])])).strip().lower()
    if "overleaf-sync-now" not in s and "overleaf_sync.py" not in s:
        return False
    # `hook` as a word somewhere; a quote or `;` may follow it, but not `hook.js`.
    return bool(re.search(r"(^|\s)hook(?![\w.-])", s))


def _is_our_hook(handler):
    """Match the hooks we own, nothing else: those that install replaces and
    uninstall removes. The whole command has to be ours. `guard.sh &&
    overleaf-sync-now hook` or a wrapper script is the user's. Tolerates
    trailing flags like `... hook --quiet` so future user customizations don't
    accumulate duplicates on every reinstall."""
    if not _runs_our_hook(handler):
        return False
    cmd, args = handler.get("command") or handler.get("commandWindows"), handler.get("args")
    if isinstance(args, (list, tuple)):
        words = [str(cmd), *map(str, args)]
    else:
        import shlex
        lexer = shlex.shlex(str(cmd), posix=True, punctuation_chars=True)  # `;`, `&&`, `|`, `>` are words
        lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", ""  # C:\\Users stays as it is
        try:
            words = list(lexer)
        except ValueError:
            return False
        if words[0] == "&":  # PowerShell's call operator
            del words[0]
    names = [re.split(r"[\\/]", w)[-1].lower() for w in words]
    if re.fullmatch(r"(python[\d.]*|py)(\.exe)?", names[0]):
        del words[0], names[0]
    return (names[0] in ("overleaf-sync-now", "overleaf-sync-now.exe", "overleaf_sync.py")
            and words[1:2] == ["hook"] and all(w.startswith("-") for w in words[2:]))


def _our_handlers(groups, match=_is_our_hook):
    """[(matcher, handler)] for our handlers in a list of PreToolUse groups."""
    return [(g.get("matcher"), h) for g in groups
            if isinstance(g, dict) and isinstance(g.get("hooks"), list)
            for h in g["hooks"] if isinstance(h, dict) and match(h)]


def _wrapped_handlers(groups):
    """The same for hooks of the user's that run ours inside another command."""
    return _our_handlers(groups, lambda h: _runs_our_hook(h) and not _is_our_hook(h))


def _hook_text(handler):
    """A handler's command line, to show to the user."""
    args = handler.get("args")
    return " ".join(str(a) for a in [handler.get("command") or handler.get("commandWindows"),
                                     *(args if isinstance(args, list) else [])])


def _strip_our_hooks(groups):
    """Remove our handlers from a list of PreToolUse matcher groups, dropping
    the groups that held nothing else. Returns (cleaned_groups, removed_handlers)."""
    cleaned, removed = [], []
    for entry in groups:
        ours = [h for _, h in _our_handlers([entry])]
        if ours:
            removed += ours
            entry = dict(entry, hooks=[h for h in entry["hooks"] if not any(h is o for o in ours)])
            if not entry["hooks"]:
                continue
        cleaned.append(entry)
    return cleaned, removed


def _matcher_covers(matcher, tool, codex=False):
    """Whether a hook matcher selects `tool`, by the client's own rules: "*",
    "" and no matcher select every tool, a plain name or list is compared name
    by name, anything else is a regular expression that may match anywhere in
    the name. Codex also offers apply_patch to matchers as Edit and Write."""
    if matcher in (None, "", "*"):
        return True
    if not isinstance(matcher, str):
        return False
    names = {tool, "Edit", "Write"} if codex and tool == "apply_patch" else {tool}
    if re.fullmatch(r"[A-Za-z0-9_|]+" if codex else r"[A-Za-z0-9_|, -]+", matcher):
        return not names.isdisjoint(x.strip() for x in re.split(r"[|,]", matcher))
    try:
        return any(re.search(matcher, n) for n in names)
    except re.error:
        return False


def _place_our_hook(groups, matcher, make_handler, codex=False):
    """The PreToolUse groups with our hook up to date for every tool in
    `matcher`. Our handler is replaced where it stands: Codex remembers which
    hooks the user trusts by their position in the file, so moving ours would
    switch off the user's other hooks too. A second handler of ours is needed
    only for tools that no earlier one serves with the same settings (a user
    may want, say, an onFailure for Edit and Write alone); the rest of it is a
    duplicate and goes. Each keeps its own settings. Only when there is none of
    ours, or a tool is left over, is a group added."""
    needed = matcher.split("|")
    out, ours, served = [], [], {}  # served: {tool: the settings it has so far}
    for group in groups:
        if _our_handlers([group]):
            group, hooks = dict(group), []
            tools = serves = [t for t in needed if _matcher_covers(group.get("matcher"), t, codex)]
            for h in group["hooks"]:
                if isinstance(h, dict) and _is_our_hook(h):
                    kept = _kept_hook_settings(h)
                    adds = [t for t in tools if t not in served or not kept.items() <= served[t].items()]
                    if ours and not adds:
                        continue
                    serves = adds
                    served.update({t: {**served.get(t, {}), **kept} for t in tools})
                    h = make_handler(h)
                    ours.append(group)
                hooks.append(h)
            group["hooks"] = hooks
            if not hooks:
                continue
            if serves != tools and len(hooks) == 1:
                group["matcher"] = "|".join(serves)
        out.append(group)
    missing = [t for t in needed if t not in served]
    if missing and len(ours) == 1 and len(ours[0]["hooks"]) == 1:
        ours[0]["matcher"] = matcher
    elif missing:
        out.append({"matcher": "|".join(missing), "hooks": [make_handler()]})
    return out


def _is_junction(p):
    try:
        return os.path.isdir(p) and (p.lstat().st_file_attributes & 0x400) != 0
    except (AttributeError, OSError):
        return False


def _is_our_skill_dir(target):
    """True if `target` is a folder where install may put our SKILL.md: the
    one there is ours (every version has had this heading; a skill that only
    mentions overleaf-sync-now is somebody else's), or there is none."""
    skill = target / "SKILL.md"
    try:
        if skill.exists():
            text = skill.read_text(encoding="utf-8", errors="replace")
            return bool(re.search(r"^# overleaf-sync-now\s*$", text, re.MULTILINE))
        return target.is_dir()
    except OSError:
        return False


def _warn_other_skill(target):
    if target.is_symlink() and not target.exists():
        why = "is a broken link"
    else:
        why = "holds a different skill (its SKILL.md is not overleaf-sync-now's)"
    print(
        f"  WARN: {target} {why}. Left untouched; remove or rename it yourself if you "
        f"want overleaf-sync-now installed there.",
        file=sys.stderr,
    )


# The SKILL.md files of 0.1 to 0.5, which did not record what they installed
# (sha256, first 16 digits).
_RELEASED_SKILLS = frozenset((
    "d95268319b90dd16", "8d93930436b77bb6", "2af79a9b10c6c1af", "ffefbc8170d04aeb", "6ec1ae7ccabaec17",
    "b15e3384b4a60cf2", "881860c5d0d7484e", "71bf62b5561c7823", "ab096a2c4bd5d7ec"))


def _skill_hashes_file():
    """{sha256 of a SKILL.md that install wrote: version}. A copy that is not
    in here or in _RELEASED_SKILLS has text of the user's own."""
    return pathlib.Path(CACHE_DIR) / "skill-installed.json"


def _keep_edited_skill(skill):
    """Before `skill` is replaced or removed: save a copy unless install wrote
    exactly this text. Returns the path of the copy, or None."""
    import hashlib
    content = skill.read_bytes()
    known = _load_json_map(_skill_hashes_file())
    if content == SKILL_MD_SRC.read_bytes() or hashlib.sha256(content).hexdigest() in known:
        return None
    if hashlib.sha256(content.replace(b"\r\n", b"\n")).hexdigest()[:16] in _RELEASED_SKILLS:
        return None
    return _save_aside("backups", "skill", _stamp(), "SKILL.md", content)


def _install_skill(target):
    """Put our SKILL.md into the folder `target` and touch nothing else there.
    A symlinked folder is written through. Returns the path of the copy kept
    of an edited SKILL.md, or None."""
    import hashlib
    skill = target / "SKILL.md"
    packaged = SKILL_MD_SRC.read_bytes()
    kept = None
    target.mkdir(parents=True, exist_ok=True)
    if not skill.exists() or skill.read_bytes() != packaged:
        if skill.exists():
            kept = _keep_edited_skill(skill)
        # In one step: half a SKILL.md (disk full) has no heading, and the next
        # install would take it for somebody else's skill. A linked SKILL.md
        # stays a link. Bytes, because text mode writes CRLF on Windows.
        real = pathlib.Path(os.path.realpath(str(skill)))
        tmp = _unique_tmp_path(real)
        try:
            tmp.write_bytes(packaged)
            _replace_with_retry(tmp, real)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    _update_json_map(_skill_hashes_file(),
                     lambda d: d.setdefault(hashlib.sha256(packaged).hexdigest(), _pkg_version()))
    return kept


def _remove_skill(target):
    """Remove our SKILL.md, and its folder when nothing else is in it. Of a
    link or junction only the link goes. Returns a description of what was
    removed, or None (nothing there, not ours, or it failed)."""
    if not (target.exists() or target.is_symlink()):
        return None
    if not _is_our_skill_dir(target):
        _warn_other_skill(target)
        return None
    skill = target / "SKILL.md"
    try:
        removed = skill.exists()
        if target.is_symlink() or _is_junction(target):
            if not removed:
                return None  # a link of the user's, without our skill behind it
            if target.is_symlink():
                target.unlink()
            else:
                os.rmdir(str(target))  # NTFS junction removal does not touch target
            return f"the link {target}"
        if removed:
            kept = _keep_edited_skill(skill)
            if kept:
                print(f"  - {skill} was not as installed; a copy is in {kept}")
            skill.unlink()
        if not any(target.iterdir()):
            target.rmdir()
            return str(target)
        return f"{skill} (your other files in that folder are still there)" if removed else None
    except OSError as e:
        print(f"  WARN: could not remove {target}: {e}", file=sys.stderr)
        return None


def _legacy_skill_copies():
    """[(label, folder)] of our skill in the old location. Not when that is
    the current folder reached another way (~/.codex/skills linked to
    ~/.agents/skills): removing it would remove the skill itself."""
    current = {os.path.realpath(str(t)) for t in SKILL_TARGETS.values()}
    return [(tool, t) for tool, t in LEGACY_SKILL_TARGETS.items()
            if (t / "SKILL.md").exists() and _is_our_skill_dir(t)
            and (t.is_symlink() or os.path.realpath(str(t)) not in current)]


def _parse_json_config(path):
    """The JSON object in a client's config file; {} when the file is missing
    or empty. Raises OSError or ValueError when it cannot be used."""
    try:
        # Windows PowerShell 5.1 writes a byte order mark; utf-8-sig drops it.
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("top level is not a JSON object")
    return data


def _has_bom(path):
    try:
        return path.read_bytes().startswith(b"\xef\xbb\xbf")
    except OSError:
        return False


def _pre_tool_use(data):
    """The PreToolUse groups in a parsed config. Raises ValueError when a value
    on the way has a type neither client uses: it is somebody's data, so
    callers report it and leave the file alone."""
    hooks = data.get("hooks")
    if hooks in (None, []):
        return []
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not a JSON object')
    groups = hooks.get("PreToolUse")
    if groups is None:
        return []
    if not isinstance(groups, list):
        raise ValueError('"hooks.PreToolUse" is not a JSON list')
    return groups


def _back_up_config(source, copy):
    """Copy a client's config file to `copy` and return the path. Only the user
    can read it, whatever the mode of the original: "env" in settings.json is a
    usual place for API keys. An earlier copy is kept; the new one then gets a
    .1, .2, ... suffix."""
    content, name, n = pathlib.Path(source).read_bytes(), copy.name, 0
    while True:
        try:
            with open(copy, "xb", opener=_private_opener) as f:
                f.write(content)
            return copy
        except FileExistsError:
            n += 1
            copy = copy.with_name(f"{name}.{n}")


def _config_copies(path):
    """The copies of a client's config file that install and uninstall made."""
    ours = re.compile(rf"{re.escape(path.name)}(\.bak-\d{{8}}-\d{{6}}|{re.escape(SETTINGS_BACKUP_SUFFIX)}"
                      rf"|\.broken-\d+)(\.\d+)?")
    try:
        return sorted(p for p in path.parent.iterdir() if ours.fullmatch(p.name) and not p.is_symlink())
    except OSError:
        return []


def _make_config_copies_private(path):
    """Up to 0.5.2 everybody could read them (see _back_up_config)."""
    for copy in _config_copies(path):
        try:
            os.chmod(copy, 0o600)
        except OSError:
            pass


def _load_hook_config(path):
    """(config, its PreToolUse groups), or (None, None) after saying why the
    file cannot be used; callers then must not write it. A copy of a file that
    is not valid JSON is kept, because the user has to repair it."""
    try:
        data = _parse_json_config(path)
    except ValueError as e:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        try:
            backup = _back_up_config(path, path.with_name(f"{path.name}.broken-{int(time.time())}"))
        except OSError:
            backup = "(backup failed)"
        print(
            f"  ERROR: {path} is not valid JSON ({e}).\n"
            f"  Backed up to {backup}. Fix the file (or restore a good copy), then run this again.",
            file=sys.stderr,
        )
        return None, None
    except OSError as e:
        print(f"  ERROR: could not read {path} ({e}).", file=sys.stderr)
        return None, None
    try:
        return data, _pre_tool_use(data)
    except ValueError as e:
        print(f"  ERROR: in {path}, {e}. The file was left as it is; fix that value, then run "
              f"this again.", file=sys.stderr)
        return None, None


def _write_json_config(path, data, *, backup="once"):
    """Write a client config file without breaking how the user keeps it.

    Writes through a symlink (dotfiles setups link settings.json elsewhere;
    replacing the link would silently fork the config), keeps non-ASCII text
    as is, keeps the file mode, and saves the previous content first: once as
    <name>.bak-overleaf-sync-now (backup="once"), or as a timestamped copy
    (backup="timestamped"). The backup sits next to `path` (e.g. in
    ~/.claude/), not next to a symlink's target, so it never lands in a
    dotfiles repository. Returns the backup path written, if any."""
    path = pathlib.Path(path)
    real = pathlib.Path(os.path.realpath(str(path)))
    made = None
    mode = None
    if real.exists():
        try:
            mode = real.stat().st_mode & 0o777
        except OSError:
            mode = None
        if backup == "timestamped":
            made = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        else:
            made = path.with_name(path.name + SETTINGS_BACKUP_SUFFIX)
            if made.exists():
                made = None
        if made is not None:
            made = _back_up_config(real, made)
    _atomic_write_text(real, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=mode)
    return made


def _save_hook_config(path, data, groups, *, backup):
    """Write `data` back with `groups` as its PreToolUse list."""
    hooks = data.get("hooks") or {}
    if groups:
        hooks["PreToolUse"] = groups
    else:
        hooks.pop("PreToolUse", None)
    data["hooks"] = hooks
    return _write_json_config(path, data, backup=backup)


def _note_codex_order(before, after):
    """Codex remembers trust by a hook's position (group and handler number).
    Say so when the user's own hooks moved."""
    def others(groups):
        return [(i, j) for i, g in enumerate(groups)
                if isinstance(g, dict) and isinstance(g.get("hooks"), list)
                for j, h in enumerate(g["hooks"]) if not (isinstance(h, dict) and _is_our_hook(h))]

    if others(before) != others(after):
        print("  - Codex CLI: other PreToolUse hooks of yours moved up in that file. Codex will ask you\n"
              "    to review them again and does not run them until you trust them (/hooks).")


def _install_hook(client, path, matcher, make_handler, *, backup, codex=False):
    """Put our PreToolUse hook into a client's config file. Returns True when
    the file now holds it; otherwise the reason is printed. An entry that is
    already right leaves the file untouched, unless Codex cannot read the file."""
    _make_config_copies_private(path)
    data, groups = _load_hook_config(path)
    if data is None:
        return False
    new = _place_our_hook(groups, matcher, make_handler, codex)
    if new != groups or (codex and _has_bom(path)):
        try:
            saved = _save_hook_config(path, data, new, backup=backup)
        except (OSError, ValueError) as e:
            # E.g. settings.json links into a read-only store (nix /
            # home-manager), or holds half of an emoji escape, which cannot be
            # written as UTF-8. Say what to add by hand.
            print(
                f"  - {client} hook: NOT installed, could not write {os.path.realpath(str(path))} ({e}).\n"
                f"    Add this entry to hooks.PreToolUse in that file's source by hand:\n"
                + "\n".join("      " + line for line in json.dumps(
                    {"matcher": matcher, "hooks": [make_handler()]}, indent=2).splitlines()),
                file=sys.stderr,
            )
            return False
        if saved:
            print(f"  - {client}: previous {path.name} saved as {saved}")
        if codex:
            _note_codex_order(groups, new)
    for found, handler in _our_handlers(new):
        print(f"  - {client} hook: {_hook_text(handler)} "
              f"(matcher {found or '*'}, timeout {handler['timeout']}s) in {path}  [user-global]")
    for _, handler in _wrapped_handlers(new):
        print(f"    A hook of yours there also runs overleaf-sync-now, inside another command. It was left\n"
              f"    as it is; you can take overleaf-sync-now out of it: {_hook_text(handler)}")
    return True


def _install_health():
    """Problems with the installed skill copies and hooks, as short strings
    (empty list = healthy). Catches the stale-install case: `uv tool upgrade`
    replaces the CLI but not the SKILL.md copies or hook entries that an
    older `install` wrote, so they must be refreshed with `install`."""
    problems = []
    try:
        packaged = SKILL_MD_SRC.read_bytes()
    except OSError:
        packaged = None
    any_copy = False
    for tool, target in SKILL_TARGETS.items():
        skill = target / "SKILL.md"
        if not skill.exists():
            continue
        any_copy = True
        try:
            if packaged is not None and skill.read_bytes() != packaged:
                if _is_our_skill_dir(target):
                    problems.append(f"{tool}: {skill} differs from this version's SKILL.md (stale copy, "
                                    f"or edited by you; install replaces it and keeps a copy of an edited one)")
                else:
                    problems.append(
                        f"{tool}: {skill} is a different skill named `overleaf`; install will not "
                        f"overwrite it (move or rename it to install ours there)"
                    )
        except OSError as e:
            problems.append(f"{tool}: cannot read {skill}: {e}")
    if not any_copy:
        problems.append("no SKILL.md copy in " + " or ".join(str(t) for t in SKILL_TARGETS.values()))
    for tool, target in _legacy_skill_copies():
        problems.append(f"{tool}: old copy at {target} (Codex lists the skill twice)")
    checked = {}  # both clients normally run the same command; start it once
    if CLAUDE_SETTINGS.parent.exists():
        problems += _hook_problems("Claude Code", CLAUDE_SETTINGS, CLAUDE_HOOK_MATCHER, checked)
    if CODEX_HOME.exists():
        problems += _hook_problems("Codex CLI", CODEX_HOOKS, CODEX_HOOK_MATCHER, checked, codex=True)
    return problems


def _all_hooks_off():
    """Why Claude Code runs no hook at all, or None."""
    try:
        off = _parse_json_config(CLAUDE_SETTINGS).get("disableAllHooks") is True
    except (OSError, ValueError):
        off = False
    return (f"\"disableAllHooks\": true in {CLAUDE_SETTINGS} switches every hook off, "
            f"this one too; remove that line to be protected") if off else None


def _hook_problems(client, path, matcher, checked, *, codex=False):
    """What is wrong with our hook in one client's config file."""
    try:
        data = _parse_json_config(path)
    except (OSError, ValueError) as e:
        return [f"{client}: {path} cannot be read as JSON ({e})"]
    try:
        groups = _pre_tool_use(data)
        ours = _our_handlers(groups) or _wrapped_handlers(groups)
    except ValueError as e:
        return [f"{client}: in {path}, {e}"]
    problems = []
    off = None if codex else _all_hooks_off()
    if off:
        problems.append(f"{client}: {off}")
    if codex and _has_bom(path):
        problems.append(f"{client}: {path} starts with a byte order mark (Windows PowerShell adds one). Codex "
                        f"cannot read such a file and runs no hook in it; re-run install")
    if not ours:
        return problems + [f"{client}: no overleaf-sync-now PreToolUse hook in {path}"]
    missing = [t for t in matcher.split("|") if not any(_matcher_covers(m, t, codex) for m, _ in ours)]
    if missing:
        problems.append(f"{client}: hook matcher {' + '.join(repr(m) for m, _ in ours)} misses "
                        f"{', '.join(missing)}; re-run install")
    for _, h in ours:
        timeout = h.get("timeout")
        if isinstance(timeout, (int, float)) and timeout < 60:
            problems.append(f"{client}: hook timeout {timeout}s is too short for a first pull "
                            f"(10-30 s); install writes {HOOK_TIMEOUT_SECONDS}s")
        if h.get("async") or h.get("asyncRewake"):
            problems.append(f"{client}: hook runs in the background (async), so it cannot stop an edit; "
                            f"re-run install")
        if not _is_our_hook(h):
            continue  # a command of the user's: not ours to start (_print_install_health names it)
        if codex:
            if os.name == "nt":
                continue  # `command` is not what runs there (commandWindows is)
            import shlex
            try:
                argv = shlex.split(str(h.get("command") or ""))
            except ValueError:
                argv = []
        elif not isinstance(h.get("args"), list):
            problems.append(f"{client}: hook is in shell form (fails under PowerShell); install writes exec form")
            continue
        else:
            argv = [str(a) for a in [h.get("command") or "", *h["args"]]]
        key = tuple(argv)
        if key not in checked:
            checked[key] = _hook_command_problem(argv)
        if checked[key]:
            problems.append(f"{client}: {checked[key]}")
    return problems


def _hook_command_problem(argv):
    """Why a hook's command may not protect anything, or None: it cannot start
    (exit 127, which lets the tool call through), or it is another version."""
    cmd = argv[0] if argv else ""
    if not cmd:
        return "hook has no command"
    if not os.path.isabs(cmd):
        return (f"hook runs the bare name {cmd!r}, which fails wherever it is not on PATH; "
                f"install writes the full path")
    if not os.path.isfile(cmd):
        return f"hook command {cmd} does not exist (CLI moved or uninstalled); re-run install"
    version, error = _hook_version(argv[:argv.index("hook")])
    if version is None:
        return f"hook command {cmd} does not work ({error}); re-run install"
    if version != _pkg_version():
        return (f"hook runs {cmd}, which is version {version}, but this is version {_pkg_version()}; "
                f"run install with the copy you want to keep and uninstall the other")
    return None


def _hook_version(argv):
    """(version, error) from running a hook's command with --version."""
    try:
        r = subprocess.run([*argv, "--version"], capture_output=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=10, check=False)
    except subprocess.TimeoutExpired:
        return None, "no answer to --version within 10 s"
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    m = re.fullmatch(r"overleaf-sync-now (\S+)", r.stdout.strip())
    if m and r.returncode == 0:
        return m.group(1), None
    lines = (r.stderr or r.stdout).strip().splitlines()
    return None, f"--version gave exit {r.returncode}" + (f": {lines[-1][:200]}" if lines else "")


def _print_install_health(indent=""):
    problems = _install_health()
    if problems:
        print(f"{indent}Install:   NEEDS ATTENTION (re-running `overleaf-sync-now install` fixes most of this):")
        for prob in problems:
            print(f"{indent}  - {prob}")
    else:
        print(f"{indent}Install:   OK (skill copies match this version; hooks look current)")
    for client, path in (("Claude Code", CLAUDE_SETTINGS), ("Codex CLI", CODEX_HOOKS)):
        try:
            groups = _pre_tool_use(_parse_json_config(path))
        except (OSError, ValueError):
            continue
        for _, handler in [] if _our_handlers(groups) else _wrapped_handlers(groups):
            print(f"{indent}  {client}: overleaf-sync-now runs only inside this command of yours, which was "
                  f"not checked: {_hook_text(handler)}")
    if CODEX_HOME.exists():
        print(f"{indent}  Codex runs the hook only after you trust it, and this check cannot see that. To check: "
              f"/hooks in Codex, or Settings > Hooks in the desktop app.")


def cmd_install(args):
    """Set up the skill in available AI tools and add the PreToolUse hooks.

    Everything written here is USER-GLOBAL (~/.claude/ or $CLAUDE_CONFIG_DIR,
    ~/.agents/, ~/.codex/ or $CODEX_HOME). The hooks + skill apply to every
    project the user works in, in any directory. The only per-project file the
    tool ever writes is the `.overleaf-project` marker that auto-link drops
    into an Overleaf folder.
    """
    print("=== Installing overleaf-sync-now (USER-GLOBAL, applies to all projects) ===\n")

    if not SKILL_MD_SRC.exists():
        print(f"ERROR: SKILL.md not found at {SKILL_MD_SRC}", file=sys.stderr)
        sys.exit(1)
    # The hooks name the CLI by absolute path. Without one, a hook would be a
    # bare `overleaf-sync-now` that fails to start (exit 127) wherever it is
    # not on PATH, and a hook that cannot start lets every edit through.
    cli = _cli_path()
    if not cli:
        print(
            "ERROR: could not find the overleaf-sync-now executable (not on PATH, not next to\n"
            f"  this Python ({sys.executable}), and `uv tool dir --bin` did not list it).\n"
            "  Nothing was installed. Install the CLI with `uv tool install` (see README), then run\n"
            "  the installed `overleaf-sync-now install`.",
            file=sys.stderr,
        )
        sys.exit(1)
    if _is_ephemeral_install(cli):
        print(
            f"ERROR: {cli} is in uv's cache (a uvx / `uv run` environment that uv may delete),\n"
            "  so hooks pointing at it would break later. Nothing was installed. Run\n"
            "    uv tool install --from git+https://github.com/hanlulong/overleaf-sync-now"
            f"@v{_pkg_version()} overleaf-sync-now\n"
            "  and then `overleaf-sync-now install`.",
            file=sys.stderr,
        )
        sys.exit(1)

    claude_present = _claude_present()
    codex_present = _codex_present()
    # ~/.agents alone is no reason to go on: the skill would be there, but no
    # hook, and nothing would be checked.
    if not (claude_present or codex_present):
        print(
            "\nERROR: nothing was installed. No Claude Code configuration directory "
            f"({CLAUDE_SETTINGS.parent}) and no Codex CLI home ({CODEX_HOME}) was found.\n"
            "  Start Claude Code or Codex once so it creates that directory (or set\n"
            "  CLAUDE_CONFIG_DIR / CODEX_HOME to where you keep it), then re-run install.",
            file=sys.stderr,
        )
        sys.exit(1)
    installed = []
    failed = []

    # 1. Copy SKILL.md into available skills directories.
    for tool, target in SKILL_TARGETS.items():
        present = claude_present if tool == "Claude Code" else (
            target.parent.parent.exists() or codex_present)
        if not present:
            print(f"  - {tool}: skipped ({target.parent.parent} not found)")
            continue
        if (target.exists() or target.is_symlink()) and not _is_our_skill_dir(target):
            _warn_other_skill(target)
            print(f"  - {tool}: skipped (see warning above)")
            continue
        try:
            kept = _install_skill(target)
        except OSError as e:
            failed.append(f"{tool} skill: {target}")
            print(f"  - {tool}: SKILL.md NOT installed in {target} ({e}).", file=sys.stderr)
            continue
        installed.append(f"{tool} skill: {target / 'SKILL.md'}")
        print(f"  - {tool}: SKILL.md installed at {target / 'SKILL.md'}  [user-global]")
        if kept:
            print(f"    The SKILL.md that was there is not one this tool remembers installing. If you had\n"
                  f"    edited it, your version is in {kept}")
    for tool, target in _legacy_skill_copies():
        removed = _remove_skill(target)
        if removed:
            print(f"  - {tool}: removed {removed} (Codex now reads ~/.agents/skills)")

    # 2. PreToolUse hooks. A problem with one client's file must not leave the
    # other client without its hook.
    claude_hook = codex_hook = False
    if claude_present:
        claude_hook = _install_hook("Claude Code", CLAUDE_SETTINGS, CLAUDE_HOOK_MATCHER,
                                    _claude_hook_handler, backup="once")
        (installed if claude_hook else failed).append(f"Claude Code hook: {CLAUDE_SETTINGS}")
    else:
        print(f"  - Claude Code: skipped ({CLAUDE_SETTINGS.parent} not found; "
              f"set CLAUDE_CONFIG_DIR if you keep it elsewhere)")
    if codex_present:
        codex_hook = _install_hook("Codex CLI", CODEX_HOOKS, CODEX_HOOK_MATCHER,
                                   _codex_hook_handler, backup="timestamped", codex=True)
        (installed if codex_hook else failed).append(f"Codex CLI hook: {CODEX_HOOKS}")
    else:
        print(f"  - Codex CLI: hook skipped ({CODEX_HOME} not found; set CODEX_HOME if you keep it elsewhere)")

    if failed and not installed:
        print("\nERROR: nothing was installed (see above).", file=sys.stderr)
        sys.exit(1)

    old = _forget_old_versions()
    if old:
        print(f"  - Sync state of an earlier version: {old} project(s) will be compared in full at their next use.")

    # 3. Run setup. Always non-interactive in install context: install is
    # the path agents run, and an unexpected prompt would block them mid-flow.
    print()
    cmd_setup([], force_noninteractive=True)

    print("\n=== Install complete (USER-GLOBAL) ===")
    print("Scope: applies to ALL projects, in any directory, for this user.")
    print("Written:")
    for item in installed:
        print(f"  - {item}")
    print(f"Hooks run: {cli}")
    on_path = shutil.which("overleaf-sync-now")
    if not on_path:
        print(
            f"WARN: {pathlib.Path(cli).parent} is not on your PATH. The hooks use the full path,\n"
            "  so they work, but to type `overleaf-sync-now login` (and the other commands) by\n"
            "  name, run `uv tool update-shell` and open a new terminal."
        )
    elif os.path.realpath(on_path) != os.path.realpath(cli) and not _is_ephemeral_install(on_path):
        print(f"WARN: typing `overleaf-sync-now` runs another copy, {on_path}.\n"
              "  Uninstall the one you do not want, so the hooks and your commands are the same version.")
    hooks_off = _all_hooks_off() if claude_hook else None
    if hooks_off:
        print(f"WARN: Claude Code is NOT protected: {hooks_off}.")
    print()
    # Check if auth resolved during the setup that just ran. If not, surface
    # the fix up front so the user doesn't have to wait for the first sync.
    auth_state, _ = _check_cookies(_load_cache())
    if auth_state == "unreachable":
        print("AUTH NOT CHECKED: Overleaf could not be reached from here (offline or a")
        print("  sandbox without network). Run `overleaf-sync-now status` in a normal terminal")
        print("  to check it; run `overleaf-sync-now login` there if it reports INVALID.")
        print()
    elif auth_state != "ok":
        print("AUTH NOT YET CAPTURED. To finish setup, run this in your own terminal:")
        print("    overleaf-sync-now login")
        by_path = _login_by_path()
        if by_path:
            shell = " in PowerShell" if os.name == "nt" else ""
            print(f"  If the terminal does not find that command, open a new window, or run{shell}:")
            print(f"    {by_path}")
        print("  (A browser opens - log into Overleaf there. The session stays valid while")
        print("  you use it at least every 5 days.)")
        if codex_hook or not hooks_off:
            print("  Until then the hook blocks AI edits of Overleaf files, so nothing is")
            print("  written over a possibly-stale copy.")
        print()
    if claude_hook and not hooks_off:
        print("Claude Code normally picks up the skill and the hook at once, in open sessions too.")
        print("  Check with /hooks; if overleaf-sync-now is not listed there, restart Claude Code.")
    if codex_hook:
        print("Codex: restart it. At the next start it asks you to review a new or changed hook;")
        print("  trust the overleaf-sync-now one, or it does not run. You can also do that with")
        print("  /hooks, or in the desktop app under Settings > Hooks.")
    if codex_hook or not hooks_off:
        print("With the hook active, AI reads/edits of .tex/.bib/.cls/.sty/.bst files under")
        print("<Dropbox>/Apps/Overleaf/<project>/ refresh from Overleaf first, in every project.")
        print()
    print("Manual sync any time:  overleaf-sync-now sync \"<project folder>\"")
    if failed:
        print("\nERROR: not installed (see above): " + "; ".join(failed), file=sys.stderr)
        sys.exit(1)


def _import_sync_playwright():
    """Return (sync_playwright_callable, kind). Prefers patchright when installed.

    patchright is a maintained Playwright fork that hides some of the traces of
    remote control, which may reduce how often Google shows its "This browser or
    app may not be secure" page. It exposes the same `sync_playwright` API, so
    it's a drop-in. Vanilla playwright (the optional `playwright` extra) is used
    only when patchright cannot be imported.
    """
    try:
        from patchright.sync_api import sync_playwright as patchright_sync  # type: ignore
        return patchright_sync, "patchright"
    except ImportError:
        pass
    try:
        from playwright.sync_api import sync_playwright as playwright_sync  # type: ignore
        return playwright_sync, "playwright"
    except ImportError:
        return None, None


def _build_launch_kwargs(kind, profile_dir, channel):
    """kwargs for `chromium.launch_persistent_context`, tuned per backend.

    patchright applies CDP-level stealth patches internally; passing our own
    ignore_default_args would interfere. For vanilla playwright we strip
    `--enable-automation` and disable AutomationControlled as a best-effort
    baseline — it won't defeat every Google detector but it reduces the
    obvious signals.
    """
    kwargs = {"user_data_dir": str(profile_dir), "headless": False}
    if channel:
        kwargs["channel"] = channel
    if kind == "playwright":
        kwargs["ignore_default_args"] = ["--enable-automation"]
        kwargs["args"] = ["--disable-blink-features=AutomationControlled"]
    return kwargs


def _pkg_version():
    from . import __version__
    return __version__


def _launch_profile(p, kind, profile_dir, channels):
    """Open the persistent `login` profile with the first browser channel
    that starts ("chrome", "msedge", or None = Playwright's Chromium).
    Returns the browser context, or None."""
    for channel in channels:
        try:
            return p.chromium.launch_persistent_context(**_build_launch_kwargs(kind, profile_dir, channel))
        except Exception:
            continue
    return None


def _ensure_playwright_browser(kind):
    """Download Playwright's Chromium with the backend `kind` ("patchright" or
    "playwright"). Idempotent. Only called when neither Chrome nor Edge
    starts: about 300 MB (Chromium plus its headless shell), stored in the
    Playwright cache (see _playwright_cache_dir).
    """
    print(
        f"[overleaf-sync-now] Chrome and Edge could not be started, so downloading Chromium via "
        f"{kind} (one-time, about 300 MB, into {_playwright_cache_dir()})...",
        file=sys.stderr,
    )
    try:
        subprocess.run(
            [sys.executable, "-m", kind, "install", "chromium"],
            check=False, stdout=sys.stderr, stderr=sys.stderr,
        )
    except Exception as e:
        print(f"[overleaf-sync-now] Browser install warning: {e}", file=sys.stderr)


def cmd_login(args):
    """Launch a browser for the user to log into Overleaf, then capture the
    session cookie via the browser's own API. This is the PROPER fix when
    automatic on-disk cookie extraction fails (Chrome 127+ app-bound encryption,
    Edge same, Firefox profile not present, etc.).

    --force logs in again although the saved session works, for example with
    another Overleaf account. The saved session stays until the new one is in."""
    force = "--force" in args

    if not sys.stdin.isatty():
        print(
            "ERROR: `login` requires an interactive terminal because a browser will open\n"
            "and you need to physically log in. Run this command from a real shell\n"
            "(not via an AI agent's automated tool call). Once done, the captured cookie\n"
            "is reused by sync and the hook, and it stays valid while you use it at least\n"
            "every 5 days.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Early exit: if a valid cookie already exists, no need to open a browser.
    # Always ask Overleaf: a session that was just ended must not end this command
    # too. (With --force the check still records whose session this was.)
    logged_in = _validate_cookies(_load_cache(), use_cache=False)
    if logged_in and not force:
        print(f"Already logged in. Cached cookie is valid (cache: {CACHE_FILE}).")
        print("Nothing to do. To log in again, for example with another Overleaf account, run")
        print("`overleaf-sync-now login --force`.")
        return

    sync_playwright, kind = _import_sync_playwright()
    if sync_playwright is None:
        print(
            "ERROR: Neither patchright nor playwright Python package is importable.\n"
            "Reinstall the tool.",
            file=sys.stderr,
        )
        sys.exit(1)

    # This profile will hold a live Overleaf session. Make both the data dir and
    # the profile dir user-private so it isn't reachable by other local users
    # (Chromium won't do this for us).
    profile_dir = CACHE_DIR / "browser-profile"
    _make_data_dir()
    profile_dir.mkdir(exist_ok=True)
    _harden_dir(profile_dir)

    print()
    print(f"Opening a browser window (backend: {kind}). Log into https://www.overleaf.com when it appears.")
    print("(The session stays valid while you use it at least every 5 days.)")
    print()
    print("Tip: if your Overleaf account uses 'Sign in with Google' and Google blocks")
    print("the sign-in here, set an Overleaf-specific password at")
    print("  https://www.overleaf.com/user/password/reset")
    print("and use email+password in this window. Google never sees that flow.")
    print()

    with sync_playwright() as p:
        # Prefer the installed Chrome or Edge (no download); fetch Playwright's
        # Chromium only when neither starts.
        ctx = _launch_profile(p, kind, profile_dir, ("chrome", "msedge"))
        if not ctx:
            _ensure_playwright_browser(kind)
            ctx = _launch_profile(p, kind, profile_dir, (None,))
        if not ctx:
            print("ERROR: Could not launch any browser. Make sure Chrome, Edge, or Chromium is installed.", file=sys.stderr)
            sys.exit(1)

        def overleaf_cookies():
            return {c["name"]: c["value"] for c in ctx.cookies("https://www.overleaf.com")
                    if "overleaf" in c.get("domain", "")}

        # Clear the overleaf.com cookies (only those: a Google or institution
        # login in this profile is useful) so we don't capture a session left
        # over from a previous run of `login`.
        try:
            ctx.clear_cookies(domain=re.compile(r"(^|\.)overleaf\.com$"))
        except Exception:
            pass
        # Normally None now. If clearing failed, --force must not take the old
        # login for the new one.
        leftover = overleaf_cookies().get(SESSION_COOKIE) if force else None

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto("https://www.overleaf.com/login")
        except Exception as e:
            reason = (str(e).strip() or type(e).__name__).splitlines()[0]
            print(f"ERROR: the browser could not open overleaf.com ({reason}). Check the internet "
                  f"connection, then run `overleaf-sync-now login` again.", file=sys.stderr)
            try:
                ctx.close()
            except Exception:
                pass
            sys.exit(1)

        print("Waiting up to 5 minutes for you to log in. Will detect automatically; close the browser to abort.")
        deadline = time.time() + 300
        captured = None
        google_blocked = False
        last_status = 0
        while time.time() < deadline:
            try:
                # Detect Google's sign-in block pages so we can surface a
                # targeted recovery message instead of timing out silently.
                # URLs to watch: `/signin/rejected`, and
                # `/disallowed_useragent` (Google's error for embedded
                # webviews).
                try:
                    current_url = (page.url or "").lower()
                    if "signin/rejected" in current_url or "disallowed_useragent" in current_url:
                        google_blocked = True
                        break
                except Exception:
                    pass

                target = overleaf_cookies()
                if target.get(SESSION_COOKIE) not in (None, leftover) and _validate_cookies(target):
                    captured = target
                    break
            except Exception:
                # Browser closed by user
                break
            # Progress indicator every 30s
            if time.time() - last_status > 30:
                remaining = int(deadline - time.time())
                print(f"  ...still waiting ({remaining}s remaining; press Ctrl+C to cancel)")
                last_status = time.time()
            time.sleep(2)
        try:
            ctx.close()
        except Exception:
            pass

    if google_blocked:
        print()
        print("ERROR: Google blocked the sign-in with 'This browser or app may not be secure.'", file=sys.stderr)
        print(file=sys.stderr)
        print("This is Google's anti-automation gate, not an Overleaf issue. It fires against any", file=sys.stderr)
        print("browser launched under remote-control protocols. The fix is to bypass Google entirely.", file=sys.stderr)
        print(file=sys.stderr)
        print("If your Overleaf account uses 'Sign in with Google':", file=sys.stderr)
        print(file=sys.stderr)
        print("  1. Visit  https://www.overleaf.com/user/password/reset", file=sys.stderr)
        print("  2. Enter your account email. Overleaf will email you a password-set link.", file=sys.stderr)
        print("  3. Set an Overleaf password. (Your Google sign-in still works in your normal", file=sys.stderr)
        print("     browser; this just adds an alternate email+password login path.)", file=sys.stderr)
        print("  4. Re-run `overleaf-sync-now login` and use email+password on the Overleaf form.", file=sys.stderr)
        print("     Google never sees this flow and never blocks it.", file=sys.stderr)
        print(file=sys.stderr)
        print("Fallback if you can't change the account: copy the `overleaf_session2` cookie", file=sys.stderr)
        print("from your normal browser's DevTools, then run this in your terminal and paste it", file=sys.stderr)
        print("at the hidden prompt (never into an AI chat):", file=sys.stderr)
        print("    overleaf-sync-now save-cookie", file=sys.stderr)
        sys.exit(1)

    if not captured:
        print("\nERROR: did not capture a valid Overleaf session cookie within 5 minutes.", file=sys.stderr)
        print("If you did log in but it wasn't detected, run `overleaf-sync-now save-cookie` in this", file=sys.stderr)
        print("terminal and paste your overleaf_session2 value (browser developer tools > Cookies)", file=sys.stderr)
        print("at the hidden prompt. Never paste it into an AI chat.", file=sys.stderr)
        if logged_in:
            print("Your earlier login is unchanged and still in use.", file=sys.stderr)
        sys.exit(1)

    _save_cache(captured)
    print(f"\nLogged in. Cookie saved to {CACHE_FILE}.")
    print("Future syncs will use the cached cookie. Re-run `login` if it ever expires.")


_SAVE_COOKIE_USAGE = (
    "Usage (run it yourself in a terminal; never via an AI agent or chat):\n"
    "  overleaf-sync-now save-cookie        prompt for the value (input hidden)\n"
    "  overleaf-sync-now save-cookie -      read the value from stdin\n"
    f"Get the value from your browser: {_DEVTOOLS_STEPS}\n"
    "Prefer `overleaf-sync-now login` whenever a browser can open on this machine."
)


def cmd_save_cookie(args):
    """Save an overleaf_session2 cookie value to the cache. Headless fallback
    for machines where `login` cannot open a browser.

    The user runs this in their own terminal. The value is read with getpass
    (no argument, interactive terminal) or from stdin (`-`, or no argument
    with piped input) so it never lands in shell history, the process list,
    or an agent transcript. A value passed as an argument still works for
    backward compatibility, with a warning.
    """
    if not args or args[0] == "-":
        from_stdin = bool(args) or not sys.stdin.isatty()
        try:
            if from_stdin:
                value = sys.stdin.read()
            else:
                import getpass
                value = getpass.getpass(f"Paste the {SESSION_COOKIE} value (input hidden): ")
        except (EOFError, KeyboardInterrupt):
            value = ""
        except UnicodeDecodeError:
            value = "\ufffd"  # not text in this encoding: refused below
        if not value.strip():
            print(_SAVE_COOKIE_USAGE, file=sys.stderr)
            sys.exit(2)
    else:
        print(
            "WARNING: a cookie passed as a command-line argument is visible in the process "
            "list and your shell history (and in the transcript, if an AI agent ran this). "
            "Next time run `overleaf-sync-now save-cookie` with no argument instead.",
            file=sys.stderr,
        )
        value = args[0]
    try:
        cookies = {SESSION_COOKIE: _pasted_cookie_value(value)}
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    state, exc = _check_cookies(cookies, use_cache=False)
    if state == "unreachable":
        print(
            f"ERROR: could not reach Overleaf to check this cookie, so nothing was saved.\n"
            f"  {_network_unavailable_message(exc)}\n"
            f"  Run `overleaf-sync-now save-cookie` again once Overleaf is reachable.",
            file=sys.stderr,
        )
        sys.exit(1)
    if state != "ok":
        print(
            f"ERROR: Overleaf rejected this cookie. Common causes:\n"
            f"  - Copied only part of the value (must be the entire long string)\n"
            f"  - Logged out before copying\n"
            f"  - Copied the wrong cookie (we need '{SESSION_COOKIE}', not csrf or others)",
            file=sys.stderr,
        )
        sys.exit(1)
    _save_cache(cookies)
    print(f"OK. Cookie saved to {CACHE_FILE} and validated against Overleaf.")


def cmd_doctor(args):
    """Diagnostic dump: show every check the auth chain runs and its result."""
    print("=== overleaf-sync-now doctor ===\n")
    print(f"Data dir:           {CACHE_DIR}")
    print(f"Cookie cache:       {CACHE_FILE} ({'present' if CACHE_FILE.exists() else 'MISSING'})")
    print(f"State file:         {STATE_FILE} ({'present' if STATE_FILE.exists() else 'MISSING'})")
    print(f"Project index:      {INDEX_FILE} ({'present' if INDEX_FILE.exists() else 'MISSING'})")
    print()

    cached = _load_cache()
    net_down = None  # set when [1] could not reach Overleaf
    if cached:
        names = sorted(cached.keys())
        has_session = SESSION_COOKIE in cached
        print(f"[1] Cached cookies: {len(names)} cookie(s); {SESSION_COOKIE}: {'yes' if has_session else 'no'}")
        if has_session:
            print("    -> Validating against Overleaf (forced fresh probe)...")
            # Doctor MUST do a real network check, not trust the cached
            # 'validated-at' timestamp. Otherwise it would just print 'OK'
            # for any cookie we touched in the last minute.
            state, exc = _check_cookies(cached, use_cache=False)
            if state == "ok":
                print("    -> Result: OK")
            elif state == "unreachable":
                net_down = NetworkUnavailable(_network_unavailable_message(exc))
                print(f"    -> Result: UNKNOWN (could not reach Overleaf: {_network_detail(exc)})")
                print(f"       {_network_unavailable_message(exc)}")
            else:
                print("    -> Result: INVALID (rejected by /project)")
    else:
        print("[1] Cached cookies: NONE")
    print()

    # Each browser's cookie store is read once here; [3] reuses what [2] found
    # instead of reading the stores again, so on macOS a browser asks for
    # keychain access at most once.
    found = []
    reader = _import_browser_cookie3()
    if net_down is not None:
        print("[2] Installed browsers: skipped (Overleaf could not be reached in [1], so a")
        print("    cookie found there could not be checked; on macOS reading them can ask for")
        print("    keychain access). Re-run doctor when the connection is back.")
    elif reader is None:
        why = ("there is no ready-made build for Python 3.15 yet" if sys.version_info >= (3, 15)
               else "reinstall the tool to get it back")
        print(f"[2] Installed browsers: not read, because browser_cookie3 is missing ({why}).")
        print("    `overleaf-sync-now login` does not need it.")
    else:
        print(f"[2] Installed browsers, read with browser_cookie3 (v{getattr(reader, '__version__', '?')}):")
        for browser in ALL_COOKIE_FNS:
            try:
                cookies = _read_browser_cookies(reader, browser)
            except Exception as e:
                print(f"    {browser:10s}: error - {type(e).__name__}: {e}")
                continue
            if SESSION_COOKIE in cookies:
                print(f"    {browser:10s}: {SESSION_COOKIE} present")
                found.append((browser, cookies))
            else:
                print(f"    {browser:10s}: no {SESSION_COOKIE} cookie (not logged in here?)")
    print()

    # Best-available cookies: the cached cookie, then what [2] found.
    best, source, unreachable = None, None, net_down
    if unreachable is None:
        try:
            best, source = _resolve_cookies_with_source(browsers=False)
        except NetworkUnavailable as e:
            unreachable = e
    if best is None and unreachable is None:
        for browser, cookies in found:
            state, exc = _check_cookies(cookies, use_cache=False)
            if state == "ok":
                _save_cache(cookies)
                best, source = cookies, f"your {browser} login (now saved to {CACHE_FILE})"
                break
            if state == "unreachable":
                unreachable = NetworkUnavailable(_network_unavailable_message(exc))
                break
    if unreachable is not None:
        print("[3] Auth resolution: UNKNOWN (could not reach Overleaf; this is not an auth failure).")
        print(f"    {unreachable}")
    elif best:
        print(f"[3] Auth resolution: WOULD SUCCEED via {source}")
    else:
        print("[3] Auth resolution: WOULD FAIL.")
        print()
        print(_auth_recovery())
    print()

    # [4] Version-match endpoint health.
    # Only probe if we have working auth — otherwise it's guaranteed to fail.
    print("[4] Version-match endpoint (/updates):")
    print(f"    Versions cache: {VERSIONS_FILE} ({'present' if VERSIONS_FILE.exists() else 'MISSING'})")
    if best:
        folder = _path_argument(args).resolve()
        # Doctor must be the most robust command — never crash on a bad cwd
        # or auth blip. read_only=True avoids surprising the user with a
        # marker file written by what's supposed to be a diagnostic.
        error = None
        try:
            res = resolve_project(folder, read_only=True)
        except Exception as e:
            res, error = {"folder": None, "project_id": None}, f"the lookup failed ({type(e).__name__}: {e})"
        linked, project_id = res["folder"], res["project_id"]
        if project_id:
            try:
                t = time.time()
                data = fetch_updates(project_id)
                updates = data.get("updates") or []
                latest = updates[0].get("toV") if updates else None
                cached = _load_versions().get(_sync_key(project_id, linked))
                print(f"    Project: {project_id}  ({linked})")
                print(f"    Probe:   OK  ({time.time()-t:.2f}s, {len(updates)} updates in first page)")
                print(f"    Latest Overleaf toV: {latest}")
                print(f"    Cached   local  toV: {cached if cached is not None else '(none - next sync bootstraps)'}")
            except Exception as e:
                print(f"    Probe:   FAILED ({type(e).__name__}: {e})")
        else:
            print(f"    Skipped, no project for {linked or folder}: {error or _unresolved_line(res)}")
    elif unreachable is not None:
        print("    Skipped (Overleaf could not be reached; see [3])")
    else:
        print("    Skipped (auth resolution failed above; fix auth first)")
    print()
    print("[5] Install health:")
    _print_install_health(indent="    ")


def _playwright_cache_dir():
    """Where `login` downloaded its browser (shared with other Playwright
    tools): $PLAYWRIGHT_BROWSERS_PATH, else the per-OS default."""
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env and env != "0":
        return pathlib.Path(_expand_user(env))
    if sys.platform == "darwin":
        return HOME / "Library" / "Caches" / "ms-playwright"
    if os.name == "nt":
        return pathlib.Path(os.environ.get("LOCALAPPDATA") or (HOME / "AppData" / "Local")) / "ms-playwright"
    return pathlib.Path(os.environ.get("XDG_CACHE_HOME") or (HOME / ".cache")) / "ms-playwright"


def _overleaf_roots(extra=()):
    """Apps/Overleaf folders to look for markers in: the usual Dropbox
    locations, $OVERLEAF_SYNC_APPS_DIR, and any folders given on the command
    line."""
    bases = [HOME / "Dropbox"]
    for pattern in ("Dropbox (*)", "* Dropbox", "Library/CloudStorage/Dropbox*"):
        try:
            bases += sorted(HOME.glob(pattern))
        except OSError:
            pass
    roots = [r for b in bases for r in _overleaf_folders_in(b)]
    override = _apps_dir_override()
    if override is not None:
        roots.append(override)
    roots += [pathlib.Path(_expand_user(str(x))) for x in extra]
    seen, out = set(), []
    for r in roots:
        try:
            key = r.resolve()
        except OSError:
            continue
        if key not in seen and r.is_dir():
            seen.add(key)
            out.append(r)
    return out


def _overleaf_folders_in(folder):
    """The folders that hold Overleaf projects (Apps/Overleaf, under any known
    name of the apps folder) at most three levels below `folder`: "<Team>
    Dropbox/<member>/Apps/Overleaf" is the deepest layout Dropbox makes. Stops
    at the first level that has one, to spare a large Dropbox the last."""
    for pattern in ("Overleaf", "*/Overleaf", "*/*/Overleaf"):
        try:
            found = [p for p in sorted(folder.glob(pattern)) if _is_shared_overleaf_folder(p)]
        except OSError:
            continue
        if found:
            return found
    return []


def _overleaf_roots_inside(folder):
    """The folders with Overleaf projects that lie somewhere below `folder`."""
    roots = {root.resolve(): root for root in _overleaf_roots() + _overleaf_folders_in(folder)}
    return [root for real, root in roots.items() if real != folder and real.is_relative_to(folder)]


def _overleaf_root_inside(folder):
    return next(iter(_overleaf_roots_inside(folder)), None)


def _find_markers(roots):
    """`.overleaf-project` files in each root and its direct subfolders (auto-
    link writes them at Apps/Overleaf/<project>/), each once: a root can be a
    project in another root."""
    found = []
    for r in roots:
        candidates = [r / PROJECT_MARKER]
        try:
            candidates += [c / PROJECT_MARKER for c in sorted(r.iterdir()) if c.is_dir()]
        except OSError:
            pass
        for m in candidates:
            try:
                if (m.is_file() and "project_id" in m.read_text(encoding="utf-8", errors="replace")
                        and not any(_same_file(m.parent, f.parent) for f in found)):
                    found.append(m)
            except OSError:
                pass
    return found


def cmd_uninstall(args):
    """uninstall [--remove-markers] [FOLDER ...]: remove our skill copies and
    hooks, then list what stays behind (project markers, the data dir with the
    cached session, the browser download) and how to remove it. FOLDERs are
    extra Apps/Overleaf (or project) folders to search for markers."""
    remove_markers = "--remove-markers" in args
    extra = [a for a in args if not a.startswith("--")]
    print("=== Uninstalling overleaf-sync-now skill and hooks ===")
    failed = []
    # Links first: one skill folder can be a link to another, and removing the
    # real one first would leave a broken link behind.
    for tool, target in sorted([*SKILL_TARGETS.items(), *LEGACY_SKILL_TARGETS.items()],
                               key=lambda item: not (item[1].is_symlink() or _is_junction(item[1]))):
        removed = _remove_skill(target)
        if removed:
            print(f"  - {tool}: removed {removed}")
    for client, path, backup in (("Claude Code", CLAUDE_SETTINGS, "once"),
                                 ("Codex CLI", CODEX_HOOKS, "timestamped")):
        _make_config_copies_private(path)
        data, groups = _load_hook_config(path)
        if data is None:
            failed.append(f"{client} hook: {path}")
            continue
        cleaned, removed = _strip_our_hooks(groups)
        for _, handler in _wrapped_handlers(groups):
            failed.append(f"{client} hook: {path}")
            print(f"  - {client}: a hook of yours in {path} runs overleaf-sync-now inside another\n"
                  f"    command. It was left as it is: {_hook_text(handler)}", file=sys.stderr)
        if not removed:
            continue
        try:
            _save_hook_config(path, data, cleaned, backup=backup)
        except (OSError, ValueError) as e:
            failed.append(f"{client} hook: {path}")
            print(f"  - {client} hook: NOT removed, could not write {os.path.realpath(str(path))} ({e}).",
                  file=sys.stderr)
            continue
        print(f"  - {client} hook removed from {path}")
        if path == CODEX_HOOKS:
            _note_codex_order(groups, cleaned)

    markers = _find_markers(_overleaf_roots(extra))
    if remove_markers:
        for m in markers:
            try:
                m.unlink()
                print(f"  - removed marker {m}")
            except OSError as e:
                print(f"  WARN: could not remove {m}: {e}", file=sys.stderr)
        markers = [m for m in markers if m.exists()]

    print()
    print("Left in place (remove what you no longer want):")
    if markers:
        print(f"  - {len(markers)} project marker(s), small files with the project id. Dropbox copies them")
        print("    to your other computers; Overleaf ignores dotfiles that come from Dropbox:")
        for m in markers[:20]:
            print(f"      {m}")
        if len(markers) > 20:
            print(f"      ... and {len(markers) - 20} more")
        print("    Remove them with `overleaf-sync-now uninstall --remove-markers` (or delete the files).")
    else:
        print("  - No .overleaf-project markers found in the usual Dropbox locations. If your")
        print("    Dropbox folder is elsewhere, run `overleaf-sync-now uninstall <Apps/Overleaf folder>`.")
    if CACHE_DIR.exists():
        print(f"  - Data dir {CACHE_DIR}: the cached Overleaf session (cookies.json), the `login`")
        print("    browser profile, backups/ and conflicts/ copies of your files, and sync state.")
        print(f"    Remove it: rm -r \"{CACHE_DIR}\"   (Windows: Remove-Item -Recurse \"{CACHE_DIR}\")")
    backups = _config_copies(CLAUDE_SETTINGS) + _config_copies(CODEX_HOOKS)
    if backups:
        print("  - Config backups made by install/uninstall. They hold all that was in the file (API")
        print("    keys, too) and the old hook entry, so restoring one brings the hook back. Remove")
        print("    them with:")
        for b in backups:
            print(f"      rm \"{b}\"")
    pw = _playwright_cache_dir()
    if pw.exists():
        print(f"  - Browser downloaded by `login`: {pw} (shared with any other Playwright tool;")
        print("    remove it only if nothing else uses it).")
    print("  - The Overleaf session itself stays valid on Overleaf's servers until it expires;")
    print("    deleting files does not end it. To end it: on overleaf.com open Account >")
    print("    Account Settings > Sessions > Manage your sessions, then Clear Sessions (it ends")
    print("    every session except the one in the browser you click it in).")
    print("  - The CLI: uv tool uninstall overleaf-sync-now")
    if failed:
        print("\nERROR: could not check or remove (see above): " + "; ".join(failed) + ".\n"
              "  Remove any overleaf-sync-now entry there by hand before you uninstall the CLI.",
              file=sys.stderr)
        sys.exit(1)


# -------- entry --------

COMMANDS = {
    "install": cmd_install,
    "uninstall": cmd_uninstall,
    "setup": cmd_setup,
    "login": cmd_login,
    "save-cookie": cmd_save_cookie,
    "link": cmd_link,
    "sync": cmd_sync,
    "diff": cmd_diff,
    "status": cmd_status,
    "doctor": cmd_doctor,
    "projects": cmd_projects,
    "hook": cmd_hook,
}

# The options each subcommand accepts. main() rejects anything else that
# starts with '-' (exit 2) so a typo or an old flag such as `sync --dry-run`
# fails instead of being ignored. `hook` is left out on purpose: clients call
# it with fixed args and it ignores extra ones (`hook --quiet` included).
ALLOWED_FLAGS = {
    "install": set(),
    "uninstall": {"--remove-markers"},
    "setup": set(),
    "login": {"--force"},
    "save-cookie": set(),
    "link": set(),
    "sync": {"--force", "--wait"},
    "diff": set(),
    "status": {"--quick"},
    "doctor": set(),
    "projects": {"--refresh"},
}

# How many paths and ids these commands take. More of them is mostly a path
# with a space and no quotes, and its first part can be another project.
MAX_ARGUMENTS = {"link": 2, "sync": 1, "diff": 1, "status": 1, "doctor": 1}


def _subcommand_usage(cmd):
    """The entry for `cmd` in the module docstring's Subcommands list: the
    line that starts with `cmd` plus its deeper-indented continuation lines.
    Falls back to the whole docstring when there is no such entry."""
    doc = __doc__ or ""
    lines = doc.splitlines()
    try:
        start = lines.index("Subcommands:") + 1
    except ValueError:
        return doc
    block = []
    for line in lines[start:]:
        if not line.strip():
            break
        if line.startswith("  ") and not line.startswith("   "):
            if block:
                break
            if line.split()[0] == cmd:
                block.append(line)
        elif block:
            block.append(line)
    return "\n".join(block) if block else doc


def _print_subcommand_usage(cmd, file=None):
    block = _subcommand_usage(cmd)
    first, _, rest = block.partition("\n")
    print(f"usage: overleaf-sync-now {first.strip()}", file=file)
    if rest:
        print(rest, file=file)


def main():
    # A Windows pipe uses the code page (cp1252), which lacks many characters
    # of paper texts and names. Print them as \u2264 instead of failing.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    arg = sys.argv[1]
    if arg in ("-h", "--help", "help"):
        print(__doc__)
        sys.exit(0)
    if arg in ("-V", "--version", "version"):
        print(f"overleaf-sync-now {_pkg_version()}")
        sys.exit(0)
    if arg not in COMMANDS:
        print(f"Unknown subcommand: {arg!r}\n", file=sys.stderr)
        print(__doc__)
        sys.exit(2)
    rest = sys.argv[2:]
    if arg != "hook":
        # Before the command runs: the commands drop unknown '--' options, so
        # `uninstall --help` would remove the hooks.
        if "-h" in rest or "--help" in rest:
            _print_subcommand_usage(arg)
            print("Run `overleaf-sync-now --help` for all commands.")
            sys.exit(0)
        # A bare '-' is a positional only for save-cookie (read from stdin).
        # A folder whose name starts with '-' can be written as ./-name.
        bad = [
            a for a in rest
            if a.startswith("-") and a not in ALLOWED_FLAGS[arg]
            and not (a == "-" and arg == "save-cookie")
        ]
        if bad:
            print(f"overleaf-sync-now {arg}: unknown option {bad[0]!r}", file=sys.stderr)
            _print_subcommand_usage(arg, file=sys.stderr)
            sys.exit(2)
        given = [a for a in rest if not a.startswith("-")]
        limit = MAX_ARGUMENTS.get(arg, len(given))
        if len(given) > limit or (arg in MAX_ARGUMENTS and "" in given):
            wrong = f"unexpected argument {given[limit]!r}" if len(given) > limit else "empty argument"
            print(f"overleaf-sync-now {arg}: {wrong}. Name one path, in quotes if it has spaces.",
                  file=sys.stderr)
            _print_subcommand_usage(arg, file=sys.stderr)
            sys.exit(2)
    if arg == "hook":  # cmd_hook decides itself what a failure means
        # The clients decode the reason for a block as UTF-8. In the code page
        # of a Windows pipe the name café.tex would reach the agent broken.
        if isinstance(sys.stderr, io.TextIOWrapper):
            sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
        return COMMANDS[arg](rest)
    try:
        try:
            COMMANDS[arg](rest)
        finally:
            if sys.stdout is not None:
                sys.stdout.flush()  # a closed pipe shows up here, not at exit
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)
    except BrokenPipeError:
        # `diff | head`: the reader has all it wants. Python flushes stdout
        # once more at exit, so give it somewhere to go.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(141)
    except OSError as e:
        print(_command_error(e), file=sys.stderr)
        sys.exit(2 if arg == "diff" else 1)


if __name__ == "__main__":
    main()
