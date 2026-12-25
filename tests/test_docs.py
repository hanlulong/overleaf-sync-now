"""The messages that the docs quote are the ones the tool prints.

A user searches the page for the text on the screen, and an agent looks it up
in the table of SKILL.md."""
import ast
import pathlib
import re
import unittest

import _env  # noqa: F401

from overleaf_sync_now import cli

ROOT = pathlib.Path(__file__).resolve().parents[1]


def printed_texts():
    """Every string in cli.py, one per line, with a gap where a value goes in."""
    out = []
    for node in ast.walk(ast.parse(pathlib.Path(cli.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.JoinedStr):
            out.append("".join(v.value if isinstance(v, ast.Constant) else "\0" for v in node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
    return "\n".join(" ".join(text.split()) for text in out)


def first_column(path, heading):
    section = (ROOT / path).read_text(encoding="utf-8").split(heading)[1].split("\n## ")[0]
    return [re.split(r"(?<!\\)\|", line)[1] for line in section.splitlines() if line.startswith("| ")]


class QuotedMessageTests(unittest.TestCase):
    def test_quoted_messages_exist(self):
        texts, wrong, cells = printed_texts(), [], []
        for path, heading in (("docs/troubleshooting.md", "# Troubleshooting\n"),
                              ("src/overleaf_sync_now/SKILL.md", "## When the hook blocks")):
            cells += first_column(path, heading)
        skill = (ROOT / "src/overleaf_sync_now/SKILL.md").read_text(encoding="utf-8")
        cells.append(skill.split("## A web edit that was overwritten\n")[1].split(" is a note")[0])
        for quote in re.findall(r"`([^`]+)`", "\n".join(cells)):
            # What stands between the values, and between two texts joined with ": ".
            parts = re.split(r"<[^>]*>|\.\.\.|\([^)]*\)|\bNs?\b|\bNEW\b|\d+|: |\[overleaf-sync-now\]", quote)
            wrong += [(quote, p) for p in (p.strip(" .,\"") for p in parts) if p and p not in texts]
        shell = ("command not found: overleaf-sync-now",)  # printed by the shell
        self.assertEqual([w for w in wrong if w[0] not in shell], [])

    def test_the_matcher_is_the_one_install_writes(self):
        matcher = cli.CLAUDE_HOOK_MATCHER.replace("|", "\\|")
        for path in ("docs/troubleshooting.md", "docs/architecture.md"):
            self.assertTrue(f"`{matcher}`" in (ROOT / path).read_text(encoding="utf-8"), path)


if __name__ == "__main__":
    unittest.main()
