"""overleaf-sync-now: keep local Overleaf files fresh before AI edits."""
# Single source of truth for the package version. pyproject.toml derives its
# version from this attribute via `[tool.setuptools.dynamic]`, and cli.py's
# `--version` reads it, so the three can never drift. Bump here on release;
# CONTRIBUTING.md lists the other places that need a manual bump (a test pins
# them to this one).
__version__ = "0.6.0"

from .cli import main

__all__ = ["main", "__version__"]
