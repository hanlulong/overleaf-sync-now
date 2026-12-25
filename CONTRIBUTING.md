# Contributing

Thanks for considering a contribution.

## Setup

```bash
git clone https://github.com/hanlulong/overleaf-sync-now
cd overleaf-sync-now
python -m venv .venv && source .venv/bin/activate   # or `.venv\Scripts\activate` on Windows
pip install -e .
overleaf-sync-now --version
```

## Testing your changes locally

After editing `src/overleaf_sync_now/cli.py`, the editable install picks up changes immediately — just rerun the CLI:

```bash
overleaf-sync-now status
overleaf-sync-now doctor
```

To install the changes back into your everyday `uv tool` install (so the Claude Code hook picks them up):

```bash
uv tool install --reinstall --from . overleaf-sync-now
```

## Running the unit tests

The hook's reading of tool calls and shell commands is in `src/overleaf_sync_now/hook_targets.py`, with tables of commands and their expected plan in `tests/test_hook_targets.py`; everything else is in `cli.py`. `tests/overleaf_sim.py` simulates an Overleaf project, its Dropbox folder and a clock, so that a sequence of web edits, local saves and hook calls takes a few lines (see `tests/test_sync_core.py`).

The unit test suite under `tests/` covers the project resolver, marker handling, atomic-write concurrency, POSIX file perms, the version-match refresh decision, the zip-slip + recent-mtime guards in `_extract_files`, the `cmd_hook` exit-code contract and fail-closed resolution, Bash/PowerShell/apply_patch path extraction, the write guards, `project_ops` handling, install/uninstall against a fake HOME (Claude settings, `~/.agents/skills`, Codex `hooks.json`, `CLAUDE_CONFIG_DIR` / `CODEX_HOME`, symlinked settings, the absolute hook path, the leftover report), `get_session` auth/retry behavior, offline and Codex-sandbox handling (built from real requests/urllib3 exception shapes), backups and keep-both on a first sync, the keychain-free hook path, `login`'s browser choice, `save-cookie` input modes, and the SKILL.md frontmatter and size budget. No external dependencies — just `unittest`. HTTP and cookies are replaced, and `tests/_env.py` keeps every test away from your home folder, browsers and keychain:

```bash
python -m unittest discover tests
```

Tests must pass before opening a PR; CI (`.github/workflows/ci.yml`) runs them on Linux (Python 3.10–3.15) and Windows, on every pull request, every push to `master` and once a week. The macOS jobs run only when started by hand (Actions > CI > Run workflow), because GitHub often has no free macOS runner. Anything touching `_atomic_write_text`, `_extract_files`, the resolver (`_resolve_by_name`, `_autolink_resolve`, `_disambiguate_by_fingerprint`), `refresh_project`, `cmd_hook`, the install/uninstall hook surgery, or the index format should add a test.

## Style

- Python 3.10+ compatible (the floor set by current patchright). Avoid 3.11+ only syntax/stdlib (`except*`, `tomllib`, `typing.Self`, etc.).
- Standard library where possible. New runtime deps need a justification in the PR.
- Errors raised by `refresh_project` / `fetch_updates` / `download_zip` should be one of: `AuthExpired`, `RateLimited`, or a `RuntimeError` with a user-actionable message including the path / URL / next step.
- Anything written to disk should go through `_atomic_write_text` (writes to `.tmp` + `os.replace`) — particularly `~/.claude/settings.json`.
- Anything that reads cookies / makes HTTP calls should be skippable (try/except around imports of optional deps; cheap-existence checks before expensive operations).
- Hot paths (the hook, anything called from it) must avoid network calls when avoidable. Use the validation cache (`_cookies_recently_validated`) rather than calling `_validate_cookies` with `use_cache=False`.

## Areas where help is especially welcome

| Area | Why |
|---|---|
| macOS / Linux end-to-end testing | Developed on Windows. CI runs the install + unit-test matrix on Linux and Windows (macOS on demand), but there's no real Overleaf round-trip (the suite is hermetic). |
| Self-hosted Overleaf / Server Pro | The `BASE` URL is hardcoded to `https://www.overleaf.com`. Needs a `--base-url` (or env var) and a way to flow it through every HTTP call. |
| Background poller | A daemon mode that polls Overleaf periodically and triggers Dropbox sync, for users who want fresh files without an active AI session. |
| PyPI publishing | Currently install is git-only. PyPI makes `pip install overleaf-sync-now` work for users who don't want `uv`. |
| Standalone `.exe` build (PyInstaller) | For users who don't want any Python tooling. Multi-platform build complexity. |
| Multi-account support | The cache holds one session. Switching accounts means logging in again with `login --force`. |
| Bash / zsh / PowerShell completion | Subcommand + flag completion. |

## Pull requests

Small focused PRs are easier to review than large ones. If you're touching the auth chain or the install logic, please:

1. Run `overleaf-sync-now doctor` before and after your change and paste both outputs in the PR. The PR is public: remove local paths, project names and project ids first.
2. Describe your change in CHANGELOG.md under an `## Unreleased` heading.
3. Don't bump the version. The maintainer does that at release time, in several places at once (a test checks that they agree).

## Releasing (maintainers)

1. Bump `__version__` in `src/overleaf_sync_now/__init__.py` (single source) and the `version`/`date-released` in `CITATION.cff`. Also bump the `@v<version>` install pins in `README.md` and `docs/operations.md`, and the versioned `blob/v<version>/` doc links in `src/overleaf_sync_now/SKILL.md` (a test checks all three against `__version__`).
2. Update CHANGELOG.md with the date. Run the tests on a Mac, with Python 3.12 and the newest supported version: CI does not do this by itself.
3. Right after the release PR is merged, tag the merged master commit with an annotated tag and push it: `git tag -a v<version> -m 'v<version>'`, then `git push origin v<version>`.
4. CI runs the test + build matrix; users upgrade as described in [docs/operations.md](docs/operations.md#upgrading).
