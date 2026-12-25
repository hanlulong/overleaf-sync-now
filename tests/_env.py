"""Import this before overleaf_sync_now in every test module.

cli.py reads HOME and the *_DIR variables at import time, so a test that
forgets to patch one constant would otherwise use the developer's real data
dir (cookies.json), ~/.claude, ~/.codex and Dropbox folder, and could send
the real session to overleaf.com. Everything points at an empty temp dir
here, and opening a socket fails the test. The guard raises a BaseException,
because the product code turns any Exception from the HTTP stack into "Overleaf
is unreachable" and the test would still pass.

The installed browsers are out of reach as well: browser_cookie3 asks the macOS
keychain, and on Windows it finds the real cookie files without HOME. A test
that needs a reader puts a fake into sys.modules."""
import atexit
import os
import shutil
import socket
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="osn-tests-")
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
os.environ.update(HOME=ROOT, USERPROFILE=ROOT)
for _name in ("OVERLEAF_SYNC_DATA_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
              "OVERLEAF_SYNC_IGNORE", "OVERLEAF_SYNC_APPS_DIR", "OVERLEAF_SYNC_NONINTERACTIVE",
              "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_name, None)
sys.modules["browser_cookie3"] = None  # importing it raises ImportError


class NetworkUsed(BaseException):
    """A test reached for the real network."""


def _no_network(*args, **kwargs):
    raise NetworkUsed(f"a test tried to use the network: {args!r}")


socket.getaddrinfo = _no_network
socket.socket.connect = _no_network
