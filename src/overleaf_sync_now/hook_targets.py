"""Which files does a hook payload touch?

  Claude Code   Read / Edit / Write        tool_input.file_path
                Grep                       tool_input.path
                Bash / PowerShell          tool_input.command (parsed)
  Codex CLI     apply_patch                tool_input.command (the patch text)
                Bash                       tool_input.command (parsed)

Only text and file names: no network, no saved state, and no import of cli.py
(which imports this module).

A shell command is split by one left-to-right tokenizer (_Lexer) and then
walked command by command (_Command) with the current folder and the variables
it sets. What only the shell can know (`$(...)`, an unset variable) becomes
_UNKNOWN. Anything not recognised counts as a possible write, and a write whose
target is unknown sets HookPlan.whole.
"""
import errno
import functools
import glob
import itertools
import json
import os
import pathlib
import re
import shlex
from collections import Counter, namedtuple

LATEX_EXTS = ("tex", "bib", "cls", "sty", "bst")
_LATEX_PATH_RE = re.compile(r"\.(?:%s)$" % "|".join(LATEX_EXTS), re.IGNORECASE)
# `main.tex`, `main.{aux,tex}` and `*.'{bib,tex}`, the patterns `\.(aux|tex)$`,
# `\.\(aux\|tex\)` and `[.]tex`, and `rg -t tex`, `fd -e tex`.
_LATEX_MENTION_RE = re.compile(
    r"\.['\"\]]?(?:[@+?*]?\\{0,2}[({](?:\?:)?(?:[\w.-]{1,40}(?:,|\\{0,2}\|)){0,20})?(?:%s)(?!\w)"
    r"|\s(?:-\w{0,5}t ?|--type[= ])(?:tex|bib)\b|\bfd(?:find)?(?=\s)[^|;&\n]{0,200}?\s(?:-e ?|--extension[= ])(?:%s)\b"
    % (("|".join(LATEX_EXTS),) * 2), re.IGNORECASE)
_WINDOWS = os.name == "nt"
_SHELL_TOOLS = ("Bash", "PowerShell")

# What a tool call touches, as far as the hook can tell from its payload.
#   kind      "read", "write" or None (not ours)
#   paths     the LaTeX files it names (they need not exist)
#   written   those of them it may write or delete: not the source of a `cp`
#   cwd       the folder a shell command runs in, else None
#   folders   existing folders a command names literally: (path, may_write).
#             may_write means the command writes there: it cds there and
#             writes, writes into it, or uses a variable that holds it in a
#             write, or it writes files that only the shell knows (`find DIR |
#             xargs sed -i`). A folder that is only mentioned is (path, False).
#             Any folder can appear; the caller decides whether it is a project.
#   whole     a write whose target could not be read from the command text, so
#             the guards must look at every LaTeX file in the project
#   shown     paths whose text the call prints, so the agent has now read them
#   in_place  the write only edits, appends to or deletes existing text (Edit,
#             a patch hunk, `sed -i s/a/b/`, `>>`, `rm`); it cannot replace text
#             the agent never saw. An edit by line number (`sed -i 4d`) can,
#             and so can one that names only the ends of the text it removes
#             (`sed -i /a/,/b/d`).
#   glimpsed  paths of which it prints only a part (grep, `head -5`)
#   by_line   like in_place, but these two kinds of edits count too
#   anywhere  with `whole`: any file or folder the command names may be
#             written. Else only `written`, and folders with may_write: a `git
#             pull` changes files in its own repository.
#   here      with `whole`: so may the folder it runs in
#   unseen    with `whole`: a script, a copy of files that the same command makes, or
#             a command that names no LaTeX file, may write files besides those in `paths`
#   derived   the files in `paths` that a script or a copied folder names, and not
#             the command itself
#   into      with `unseen`: ((folder, whether it may write every file in it), ...), the
#             folders that the command and its scripts write to. Empty when one of them
#             does not say where, or goes through LaTeX files
#   direct    the files in `written` that the command itself writes, not a script. Empty
#             when a script may write LaTeX files anywhere, as well
HookPlan = namedtuple("HookPlan", "kind paths cwd folders whole shown in_place written glimpsed by_line anywhere here unseen derived into direct",
                      defaults=((), False, (), False, (), (), False, True, True, False, (), (), ()))
_NOT_OURS = HookPlan(None, [], None)

# Limits that keep a hostile or huge command cheap. Past a limit the text
# counts as unknown, so a write is guarded for the whole folder.
_MAX_WORDS = 64       # values one word may expand to
_MAX_MATCHES = 200    # files one glob may match
_MAX_MATCHED = 20000  # ... and all globs of a command
_MAX_STATS = 2000     # file system lookups per command
_MAX_PATH = 4096      # characters in a path
_MAX_NAME = 255       # characters in one part of a path, on every file system
_MAX_NESTING = 5      # `bash -c "bash -c ..."`
_MAX_DEPTH = 100      # open brackets
_MAX_GLOBS = 200      # different patterns per command
_MAX_DIRS = 8         # folders the next command may run in
_MAX_TURNS = 1000     # rounds of loops and nested scripts per command
_MAX_SCRIPTS = 12     # script files read from the disk per command; five times as many small ones
_MAX_SCRIPT = 300_000 # bytes in one of them


def _real_path(path):
    """Absolute path with symlinks resolved; the file need not exist.
    resolve_project() resolves the folder it returns, so a target reached
    through a symlink (e.g. ~/Dropbox -> ~/Library/CloudStorage/Dropbox) has
    to be resolved too before it is compared with that folder."""
    try:
        return pathlib.Path(os.path.realpath(str(path)))
    except (OSError, ValueError):
        return pathlib.Path(os.path.abspath(str(path)))


def _path_key(p):
    return os.path.normcase(str(_real_path(p)))


def _is_latex_path(p):
    return bool(p) and bool(_LATEX_PATH_RE.search(str(p)))


def _expand_user(text):
    """`~` and `~name` as the shell expands them; an unknown name stays as it
    is (pathlib would raise for it)."""
    if not text.startswith("~"):
        return text
    try:
        return os.path.expanduser(text)
    except (OSError, ValueError, RuntimeError):
        return text


def _native_path(text, windows=_WINDOWS):
    """Git Bash writes C:\\Users as /c/Users (Cygwin: /cygdrive/c/Users), which
    Windows path functions take for a folder on the current drive."""
    m = re.match(r"/(?:cygdrive/)?([A-Za-z])(?=/|$)", text) if windows else None
    return f"{m.group(1).upper()}:/{text[m.end():].lstrip('/')}" if m else text


def _env_value(name):
    """A variable of the agent's shell, as this process inherited it. HOME is
    always set in Git Bash and PowerShell, but usually not for a native
    Windows process such as this one."""
    value = os.environ.get(name)
    if value is None and name == "HOME":
        home = _expand_user("~")
        value = home if home != "~" else None
    return value


# -------- tokenizer --------

# Text that only the shell can know. A real command cannot contain NUL.
_UNKNOWN = "\0"
_LISTED = "listed.file"   # stands for names from a list without LaTeX files: `$(git ls-files '*.py')`
# What `$(mktemp)` stands for: nothing can be lost in a file that is new.
_NEW_FILE = "/tmp/new-file-of-mktemp"
# A quoted `*` or `{` is plain text. Quoted ones are swapped for Unicode
# noncharacters while a word is expanded, and swapped back by _plain().
_QUOTED = {ord(c): 0xFDD0 + i for i, c in enumerate("*?[]{},")}
_UNQUOTED = {v: k for k, v in _QUOTED.items()}
_BRACES = {ord(c): _QUOTED[ord(c)] for c in "{},"}

_KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "for", "select", "case", "esac",
             "do", "done", "{", "}", "!", "time", "coproc", "in", "function"}
_DECLARES = {"read", "mapfile", "readarray", "getopts", "unset", "export", "readonly", "local", "declare",
             "typeset"}
_NAME_RE = re.compile(r"[A-Za-z_]\w*")
_BASH_TEXT_RE = re.compile(r"[^ \t\r\n\\'\"`$|&;()<>#]+")
_PS_TEXT_RE = re.compile(r"[^ \t\r\n'\"`$|&;()<>#{},]+")
_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]\n]{0,40}\])?(\+?)=")
_REDIRECT_RE = re.compile(r"&>>|&>|<<<|<<-|<<|<>|<&|>>\||>>!(?=\s)|>>|>\||>!(?=\s)|>&|>|<")
_FD_COPY_RE = re.compile(r"(?:\d+-?|-)(?![^\s;|&()<>])")
_HEREDOC_TAG_RE = re.compile(r"[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s'\"\\;&|<>()])+)")
# `((x + 1))`, but not two subshells as in `((cd x && make) || exit)`.
_ARITHMETIC_RE = re.compile(r"\(\((?!\s*(?:\(|\{\s)?\s*[\w./~$\"'-]+[ \t]+(?:[\w~\"'$]|[-./]+\w))")
# `((i++))`, `$((n += 1))`, `let i=i+1`
_COUNTER_RE = re.compile(r"(?:\+\+|--)\s{0,9}([A-Za-z_]\w*)|(?<![\w$])([A-Za-z_]\w*)\s{0,9}"
    r"(?:\+\+|--|(?:<<|>>|[-+*/%&|^])?=(?!=))")
_BASH_VAR_RE = re.compile(
    r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)(?:\[(?:[^\]{}$`\n]|\$\w){0,40}\])?\}"
    r"|[0-9@*#?$!-])")
_DEFAULT_RE = re.compile(r"(\w+)(:?[-=])")
_PS_VAR_RE = re.compile(
    r"\$(?:\{(env:)?([^}\n]{1,200})\}|(env:)?(?:(?:script|global|local|private|using):)?"
    r"([A-Za-z_]\w*|[?^$]))", re.IGNORECASE)
# zsh `*.tex(N)`, and the `()` after a function name.
_GLOB_FLAG_RE = re.compile(r"\([A-Za-z.^/]{0,6}\)")
_EXTGLOB_RE = re.compile(r"(?<=[!@+?*])\([^()\s'\"`$]{0,200}\)")   # bash `!(main|old).tex`
_STOPS = {'"': re.compile(r'["\\$`]'), "<<": re.compile(r"[\\$`]"), "${": re.compile(r"[}\"'\\$`]")}
_PS_STOPS = {'"': re.compile(r'["$`]')}
_OPERATOR_RE = re.compile(r";;&|;;|;&|&&|\|\||\|&|[|&;]")
_HERE_STRING_RE = re.compile(r"['\"]\r?\n")
_PS_EQUALS_RE = re.compile(r"[ \t]*(?:([-+*/]?)=(?!=)|(\+\+|--))")
# `.FullName` or `[0]` after a variable or `(...)`; not a method, `.Replace(`.
_PS_MEMBER_RE = re.compile(r"(?:\.|::)[A-Za-z_]\w*(?![\w(])|\[[^\[\]()\n]{0,80}\]")
# String methods, as in `(gc a.tex -Raw).Replace('a', 'b')`, and `[regex]::Matches(...)`. Others may write.
_PS_TEXT_METHOD_RE = re.compile(r"\.(?:Replace|Split|Trim|Substring|ToString|ToLower|ToUpper|Contains|IndexOf)$"
                                r"|^\[(?:regex\]::(?:Match|Matches|IsMatch|Split|Escape)|math\]::\w+)$", re.IGNORECASE)
_ANSI_STOP_RE = re.compile(r"[\\']")


class _Word:
    """One shell word as (kind, value, quoted) parts; kind is "text", "var"
    (a variable name), "default" (`${NAME:-text}`: name, operator and the
    parts of the text), "dirname" (`$(dirname WORD)`: the parts of WORD), "cd"
    (the same for `$(cd WORD && pwd)`), "top" (the folder of the repository),
    "list" (`$(ls WORD ...)`: the program and the parts of each word),
    "heredoc" (`"$(cat <<EOF ...)"`: its text), "sub" (unknown text; in
    `${NAME#text}` with its NAME) or "array" (a list of words)."""
    __slots__ = ("parts", "text", "bare")

    def __init__(self):
        self.parts = []
        self.text = []     # text not yet moved into `parts`
        self.bare = True   # nothing quoted or escaped: it can be a keyword

    def add(self, kind, value, quoted=False):
        self.flush()
        self.parts.append((kind, value, quoted))
        self.bare = False

    def flush(self):
        if self.text:
            self.parts.append(("text", "".join(self.text), False))
            self.text = []

    @property
    def literal(self):
        """The text of a word without quotes or expansions, else None."""
        return self.parts[0][1] if self.bare and len(self.parts) == 1 else None


class _Segment:
    """One simple command: its words, redirections and heredocs."""
    __slots__ = ("words", "redirects", "bodies", "before", "after", "head", "call", "assign",
                 "group", "text", "cases")

    def __init__(self, before=""):
        self.words = []
        self.redirects = []   # (operator, file descriptor or "", word)
        self.bodies = []      # heredocs: (text, whether the shell leaves it as it is)
        self.before = before  # the operator in front of it
        self.after = ""
        self.head = True      # only keywords so far
        self.call = False     # PowerShell `Name(...)`: a method call
        self.assign = None    # PowerShell `$x =`: (name, is plain =)
        self.group = False    # what follows a `( ... )`
        self.text = False     # from an unquoted heredoc body
        self.cases = 0        # open `case ... esac` around it


class _Frame:
    """An open command list: the top level, `(`, `$(`, a backtick, `<(`, the
    `=(` of an array, or the `call(` of a PowerShell method. In arithmetic,
    `((` and `$((`, only the substitutions are commands."""
    __slots__ = ("kind", "modes", "marks", "segment", "word", "redirect", "test", "cases",
                 "pattern", "count", "start", "names")

    def __init__(self, kind=""):
        self.kind = kind
        self.modes = []        # open `"` and `${` in the current word
        self.marks = []        # number of word parts at each open `${`
        self.segment = _Segment()
        self.word = None
        self.redirect = None   # (operator, fd) waiting for its file name
        self.test = False      # inside [[ ... ]]
        self.cases = 0         # open `case ... esac`
        self.pattern = False   # before the `)` of a case pattern
        self.count = 0         # commands seen; open brackets in arithmetic
        self.start = 0         # where arithmetic starts
        self.names = False     # inside the brackets of zsh `for f (a b)`


class _Lexer:
    """Split shell text into simple commands in one left-to-right pass. After
    run(), `events` holds ("open", kind), _Segment, ("close", kind), ("function",
    name) and ("count", variables that arithmetic changes) in the order the shell
    runs them, and `complete` is False when a quote, bracket or heredoc is not
    closed (the text was not understood)."""

    def __init__(self, text, ps=False, heredoc=False, nesting=0):
        self.source, self.ps, self.nesting = text, ps, nesting
        self.stops = _PS_STOPS if ps else _STOPS
        self.plain = _PS_TEXT_RE if ps else _BASH_TEXT_RE
        self.events, self.heredocs, self.assigned, self.functions = [], [], Counter(), set()
        self.complete = True
        self.frames = [_Frame()]
        if heredoc:
            self.frames[0].modes.append("<<")

    def run(self):
        i, n = 0, len(self.source)
        while i < n and len(self.frames) <= _MAX_DEPTH:
            modes = self.frames[-1].modes
            i = self.quoted(i, modes[-1]) if modes else self.command(i)
        if len(self.frames) > 1 or self.heredocs or self.frames[0].modes[-1:] not in ([], ["<<"]):
            self.complete = False
        while len(self.frames) > 1:
            self.close()
        if self.frames[0].modes[:1] != ["<<"]:
            self.end_segment("")
        return self

    # words and segments

    def word(self):
        frame = self.frames[-1]
        if frame.word is None:
            frame.word = _Word()
        return frame.word

    def add(self, text, quoted=False):
        word = self.word()
        if quoted:
            word.bare = False
            # PowerShell cmdlets expand `*` inside quotes too.
            text = text.translate(_BRACES if self.ps else _QUOTED)
        word.text.append(text)

    def end_word(self):
        frame, word = self.frames[-1], self.frames[-1].word
        frame.word = None
        if word is None:
            return
        word.flush()
        segment = frame.segment
        if frame.redirect:
            segment.redirects.append((*frame.redirect, word))
            frame.redirect = None
            return
        text = word.literal
        if segment.head and segment.words and segment.words[-1].literal in ("for", "select"):
            segment.head = False   # a name, even in `for case in a b`
        if segment.head:
            if text == "[[":
                frame.test = True
            elif text == "case" and not self.ps:
                frame.cases, frame.pattern = frame.cases + 1, True
            elif text == "esac" and frame.cases:
                frame.cases, frame.pattern = frame.cases - 1, False
            first = word.parts[0] if word.parts else ("", "", False)
            m = _ASSIGN_RE.match(first[1]) if first[0] == "text" else None
            if m:
                self.assigned[m.group(1)] += 1
            segment.head = text in _KEYWORDS
        if text == "]]":
            frame.test = False
        segment.words.append(word)

    def end_segment(self, operator):
        self.end_word()
        frame = self.frames[-1]
        if frame.kind == "=(":
            return   # line breaks inside an array
        segment = frame.segment
        segment.after, segment.cases = operator, frame.cases
        used = segment.words or segment.redirects or segment.group or segment.assign
        if used and not frame.pattern:
            self.events.append(segment)
            frame.count += 1
            self.declared(segment.words)
        frame.redirect, frame.test = None, False
        if operator.startswith(";;") or operator == ";&":
            frame.pattern = bool(frame.cases)
        # `a &&<newline> b` is still one chain.
        chain = operator == "\n" and not used and segment.before in ("|", "&&", "||")
        frame.segment = _Segment(segment.before if chain else operator)

    def declared(self, words):
        """`read f`, `let i++`: a builtin sets the variable. In a loop, a
        command in front of it can see the new value too."""
        names = [w.parts[0][1] if w.parts and w.parts[0][0] == "text" else "" for w in words]
        names = list(itertools.dropwhile(_KEYWORDS.__contains__, names))
        if names[:1] == ["let"]:
            self.changes(" ".join(names[1:]))
        elif names[:2] == ["printf", "-v"] or names and names[0] in _DECLARES:
            for m in filter(None, map(_NAME_RE.match, names[1:] if names[0] != "printf" else names[2:3])):
                self.assigned[m.group()] += 1

    def open(self, kind):
        self.events.append(("open", kind))
        self.frames.append(_Frame(kind))

    def close(self):
        frame = self.frames[-1]
        self.end_segment(")")
        last = self.events[-1] if isinstance(self.events[-1], _Segment) else None
        if frame.kind == "call(" and last:
            self.events.pop()
        self.events.append(("close", frame.kind))
        self.frames.pop()
        parent = self.frames[-1]
        if frame.kind == "=(":
            self.word().add("array", frame.segment.words)
        elif frame.kind == "call(":
            parent.segment.words += last.words if last else []
        elif frame.kind == "(" and not self.ps:
            parent.segment.group = True
        elif frame.kind not in ("<(", "(("):
            quoted = bool(parent.modes)
            only = last.words if last and frame.count == 1 else []
            if len(only) == 1 and only[0].literal in ("pwd", "Get-Location"):
                self.word().add("var", "PWD", quoted)
            elif only and only[0].literal == "dirname" and len([w for w in only if w.literal != "--"]) == 2:
                self.word().add("dirname", tuple(only[-1].parts), quoted)
            elif frame.count == 2 and last and last.before in ("&&", ";") and last.words and last.words[0].literal == "pwd" and (
                    isinstance(self.events[-3], _Segment) and [w.literal for w in self.events[-3].words[:1]] == ["cd"]):
                self.word().add("cd", tuple(self.events[-3].words[-1].parts), quoted)   # `DIR=$(cd "$(dirname "$0")" && pwd)`
            elif [w.literal for w in only] == ["git", "rev-parse", "--show-toplevel"]:
                self.word().add("top", "", quoted)
            elif [w.literal for w in only[:-1]] in (["which"], ["command", "-v"]) and only[-1].literal:
                self.word().add("text", only[-1].literal, quoted)   # `PY=$(which python3)`
            elif [w.literal for w in only] == ["cat"] and len(last.bodies) == 1 and not last.redirects and (
                    quoted or parent.word and _ASSIGN_RE.fullmatch("".join(parent.word.text))):
                text, final = last.bodies[0]   # `python3 -c "$(cat <<'E' ...)"`, `CODE=$(cat <<'E' ...)`
                self.add(text.rstrip("\n"), True) if final else self.word().add("heredoc", text.rstrip("\n"), True)
            elif only and only[0].literal in _LISTERS:
                self.word().add("list", (only[0].literal, *(tuple(w.parts) for w in only[1:])), quoted)
            elif only and only[0].literal == "mktemp":
                self.word().add("text", _NEW_FILE, quoted)
            elif self.ps and _joined_path(only):
                for part in _joined_path(only).parts:
                    self.word().add(*part)
            else:
                self.word().add("sub", "", quoted)

    # characters outside quotes; each returns the next position

    def command(self, i):
        text, frame = self.source, self.frames[-1]
        c = text[i]
        if frame.kind in ("((", "$((") and c in "()<>&|;#\n":
            return self.arithmetic(i, c)
        if c == "\n":
            self.end_segment("\n")
            return self.read_heredocs(i + 1)
        if c in " \t\r":
            self.end_word()
            return i + 1
        if c == "#" and frame.word is None:
            end = text.find("\n", i)
            return end if end >= 0 else len(text)
        if self.ps and text.startswith("<#", i):
            end = text.find("#>", i)
            return end + 2 if end >= 0 else len(text)
        if frame.test and c in "()<>&|":
            self.end_word()
            return i + 1
        if c == "'":
            return self.single_quoted(i)
        if c == '"':
            return self.double_quoted(i)
        if c == "$":
            return self.dollar(i)
        if c == "`":
            return self.escape(i) if self.ps else self.backtick(i)
        if c == "\\" and not self.ps:
            return self.escape(i)
        if c in "<>" or text.startswith("&>", i):
            return self.redirection(i)
        if c in "|&;":
            return self.operator(i)
        if c == "(":
            return self.open_paren(i)
        if c == ")":
            return self.close_paren(i)
        if self.ps and c in "{},":
            self.end_word() if c == "," else self.end_segment(c)
            return i + 1
        if self.ps and c in ".:[" and frame.word and frame.word.parts and not frame.word.text and (
                frame.word.parts[-1][0] != "text" and not frame.word.parts[-1][2]):
            m = _PS_MEMBER_RE.match(text, i)
            if m:   # `$f.FullName` is some text, not a name that ends in ".FullName"
                frame.word.add("sub", "")
                return m.end()
        m = self.plain.match(text, i)
        self.add(m.group() if m else c)
        return m.end() if m else i + 1

    def open_arithmetic(self, i, kind):
        self.open(kind)
        self.frames[-1].count, self.frames[-1].start = 2, i + 2
        self.frames[-1].segment.head = False
        return i + 2

    def arithmetic(self, i, c):
        frame = self.frames[-1]
        frame.count += (c == "(") - (c == ")")
        if c == ")" and frame.count == 1 and not self.source.startswith(")", i + 1):
            self.complete = False   # `$((a); b)`: commands after all
            frame.kind, frame.word, frame.segment, frame.count = "$(", None, _Segment(), 0
        elif frame.count == 0:
            frame.word, frame.segment = None, _Segment()
            self.close()
            self.changes(self.source[frame.start:i])
        return i + 1

    def changes(self, text):
        """Note the variables that arithmetic gives a new value."""
        names = {m.group(1) or m.group(2) for m in _COUNTER_RE.finditer(text)}
        self.assigned.update(names)
        if names:
            self.events.append(("count", names))

    def escape(self, i):
        nxt = self.source[i + 1:i + 2]
        if self.source.startswith("\r\n", i + 1):
            return i + 3
        if nxt == "\n":   # the command goes on in the next line
            return i + 2
        self.add(nxt or self.source[i], quoted=True)
        return i + 2

    def operator(self, i):
        m = _OPERATOR_RE.match(self.source, i)
        self.end_segment("|" if m.group() == "|&" else m.group())
        return m.end()

    def open_paren(self, i):
        word, segment = self.frames[-1].word, self.frames[-1].segment
        if self.ps:
            if word is not None:   # Name(...), .Replace(...), @(...)
                name = "".join(word.text)
                if word.parts:   # `$f.Replace(...)`
                    word.text = []
                    word.add("sub", "")
                self.end_word()
                if not _PS_TEXT_METHOD_RE.search(name):
                    self.frames[-1].segment.call = True
                self.open("(" if name == "@" else "call(")
            else:
                self.open("(")
            return i + 1
        if word is not None:
            if len(word.text) == 1 and not word.parts and _ASSIGN_RE.fullmatch(word.text[0]):
                self.open("=(")
                return i + 1
            m = _EXTGLOB_RE.match(self.source, i)
            if m and (self.source[i - 1] in "!@+" or not _GLOB_FLAG_RE.fullmatch(m.group())):
                word.add("sub", "")
                return m.end()
            m = _GLOB_FLAG_RE.match(self.source, i)
            if m:
                if segment.head and m.group() == "()":
                    self.functions.add("".join(word.text[:1]).lower())
                    self.events.append(("function", "".join(word.text[:1]).lower()))
                    self.frames[-1].word = None   # `name() { ...`: read the body as if called here
                return m.end()
            self.end_word()
        elif self.frames[-1].pattern:
            return i + 1   # case $x in (a) ...
        elif [w.literal for w in segment.words[-2:-1]] == ["for"]:   # zsh `for f (a b) wc $f`
            self.add("in")
            self.end_word()
            self.frames[-1].names = True
            return i + 1
        elif segment.head and _ARITHMETIC_RE.match(self.source, i):
            return self.open_arithmetic(i, "((")
        self.open("(")
        return i + 1

    def close_paren(self, i):
        frame = self.frames[-1]
        if frame.pattern or frame.names:
            self.end_segment(")")
            frame.pattern = frame.names = False
        elif frame.kind and frame.kind != "`" and not frame.cases:
            self.close()
            if self.ps and not self.frames[-1].modes:   # `(Get-Item a.tex).FullName`
                m = _PS_MEMBER_RE.match(self.source, i + 1)
                while m:
                    i = m.end() - 1
                    m = _PS_MEMBER_RE.match(self.source, i + 1)
        else:
            self.end_segment(")")
        return i + 1

    def redirection(self, i):
        text, frame = self.source, self.frames[-1]
        m = _REDIRECT_RE.match(text, i)
        op, end, fd = m.group(), m.end(), ""
        word = frame.word
        before = "".join(word.text) if word is not None and word.bare and not word.parts else ""
        if op[0] == "&":
            op, fd = op[1:], "&"
            self.end_word()
        elif (before.isdigit() and len(before) < 6) or (self.ps and before == "*"):
            fd, frame.word = before, None
        else:
            self.end_word()
        if op in ("<", ">") and text.startswith("(", end) and not self.ps:
            self.open("<(")   # `<(...)` stands for a pipe, never for a LaTeX file
            return end + 1
        if op in (">&", "<&"):
            copy = _FD_COPY_RE.match(text, end)
            if copy:
                return copy.end()
            fd = "&"
        if op in ("<<", "<<-"):
            tag = _HEREDOC_TAG_RE.match(text, end)
            if tag:
                self.heredocs.append((frame.segment, tag.group(1), op == "<<-"))
                return tag.end()
        frame.redirect = (op, fd)
        return end

    def read_heredocs(self, i):
        waiting, self.heredocs = self.heredocs, []
        for segment, tag, tabs in waiting:
            quoted = any(c in tag for c in "'\"\\")
            tag = re.sub(r"\\(.)|['\"]", r"\1", tag)
            end = re.compile(r"^%s%s\r?$" % ("\t*" if tabs else "", re.escape(tag)), re.M)
            m = end.search(self.source, i)
            body = self.source[i:m.start() if m else len(self.source)]
            self.complete = self.complete and bool(m)
            segment.bodies.append((body, quoted))
            if not quoted and ("$(" in body or "`" in body) and self.nesting < _MAX_NESTING:
                inner = _Lexer(body, heredoc=True, nesting=self.nesting + 1).run()
                for event in inner.events:
                    if isinstance(event, _Segment):
                        event.text = True
                self.events += [("open", "$("), *inner.events, ("close", "$(")]
            i = m.end() + 1 if m else len(self.source)
        return min(i, len(self.source))

    # quotes, variables and substitutions

    def single_quoted(self, i):
        text, start = self.source, i + 1
        self.add("", quoted=True)
        here = self.here_string(i)
        if here:
            return here
        while True:
            end = text.find("'", start)
            if end < 0:
                self.complete = False
                self.add(text[start:], quoted=True)
                return len(text)
            self.add(text[start:end], quoted=True)
            if not (self.ps and text.startswith("''", end)):
                return end + 1
            self.add("'", quoted=True)
            start = end + 2

    def here_string(self, i):
        """PowerShell @'<newline> text <newline>'@ (or with double quotes)."""
        text, word = self.source, self.frames[-1].word
        if not self.ps or word.text[:1] != ["@"] or not _HERE_STRING_RE.match(text, i):
            return None
        end = text.find("\n" + text[i] + "@", i + 1)
        self.complete = self.complete and end >= 0
        word.text = [""]
        self.add(text[i + 1:end if end >= 0 else len(text)].strip("\r\n"), quoted=True)
        return end + 3 if end >= 0 else len(text)

    def double_quoted(self, i):
        self.add("", quoted=True)
        here = self.here_string(i)
        if here:
            return here
        self.frames[-1].modes.append('"')
        return i + 1

    def ansi_quoted(self, i):
        """$'...': like '...' but with backslash escapes."""
        start = i + 2
        self.add("", quoted=True)
        while True:
            m = _ANSI_STOP_RE.search(self.source, start)
            if not m:
                self.complete = False
                return len(self.source)
            self.add(self.source[start:m.start()], quoted=True)
            if m.group() == "'":
                return m.end()
            escaped = self.source[m.end():m.end() + 1]
            self.add({"n": "\n", "t": "\t"}.get(escaped, escaped), quoted=True)
            start = m.end() + 1

    def quoted(self, i, mode):
        """Inside "...", `${...}` or an unquoted heredoc body."""
        text, modes = self.source, self.frames[-1].modes
        m = self.stops[mode].search(text, i)
        end = m.start() if m else len(text)
        if end > i:
            self.add(text[i:end], quoted=True)
            return end
        c = text[i]
        if c == "$":
            return self.dollar(i)
        if c == "`" and not self.ps:
            return self.backtick(i)
        if c in "\\`":
            nxt = text[i + 1:i + 2]
            keep = "" if self.ps or nxt in '$`"\\\n' or mode == "${" else c
            self.add(keep + ("" if nxt == "\n" else nxt), quoted=True)
            return i + 2
        if c == "}":
            modes.pop()
            word = self.word()
            word.flush()
            start = self.frames[-1].marks.pop()
            inner = word.parts[start:]
            del word.parts[start:]
            m = _DEFAULT_RE.match(inner[0][1]) if inner and inner[0][0] == "text" else None
            if m and len(self.frames[-1].marks) < _MAX_NESTING:
                rest = ("text", inner[0][1][m.end():], True), *inner[1:]
                word.add("default", (m.group(1), m.group(2), rest), bool(modes))
            else:
                m = _NAME_RE.match(inner[0][1]) if inner and inner[0][0] == "text" else None
                if m and len(inner) == 1 and _plain(inner[0][1][m.end():]) == "%/*":
                    word.add("dirname", (("var", m.group(), True),), True)
                else:
                    word.add("sub", m.group() if m else "", True)
        elif c == "'":
            end = text.find("'", i + 1) if modes[-2:-1] == [] else -1
            if end >= 0:
                self.add(text[i + 1:end], quoted=True)
            return end + 1 if end >= 0 else i + 1
        elif mode == '"' and self.ps and text.startswith('""', i):
            self.add('"', quoted=True)
            return i + 2
        elif mode == '"':
            modes.pop()
        else:
            modes.append('"')
        return i + 1

    def dollar(self, i):
        text, frame = self.source, self.frames[-1]
        quoted = bool(frame.modes)
        if self.ps:
            return self.ps_dollar(i, quoted)
        if _ARITHMETIC_RE.match(text, i + 1):
            return self.open_arithmetic(i + 1, "$((")
        if text.startswith("$(", i):
            self.open("$(")
            return i + 2
        m = _BASH_VAR_RE.match(text, i)
        if m:
            name = m.group(1) or m.group(2) or (m.group()[1:] if m.group()[1:].isdigit() else "")
            self.word().add("var" if name else "sub", name, quoted)
            return m.end()
        if text.startswith("${", i):
            word = self.word()
            word.flush()
            frame.modes.append("${")
            frame.marks.append(len(word.parts))
            return i + 2
        if not quoted and text.startswith("$'", i):
            return self.ansi_quoted(i)
        if quoted or not text.startswith('$"', i):
            self.add("$", quoted=True)
        return i + 1

    def ps_dollar(self, i, quoted):
        text, frame = self.source, self.frames[-1]
        if text.startswith("$(", i):
            self.open("$(")
            return i + 2
        m = _PS_VAR_RE.match(text, i)
        if not m:
            self.add("$", quoted=True)
            return i + 1
        env = m.group(1) or m.group(3)
        name = ("env:" if env else "") + (m.group(2) or m.group(4))
        if not quoted and frame.word is None and not frame.segment.words:
            equals = _PS_EQUALS_RE.match(text, m.end())
            if equals:
                frame.segment.assign = (name.lower(), not (equals.group(1) or equals.group(2)))
                self.assigned[name.lower()] += 1
                return equals.end()
        self.word().add("var", name, quoted)
        return m.end()

    def backtick(self, i):
        for depth in range(len(self.frames) - 1, 0, -1):
            if self.frames[depth].kind == "`":
                self.complete = self.complete and depth == len(self.frames) - 1
                while len(self.frames) > depth:
                    self.close()
                return i + 1
        self.open("`")
        return i + 1


def _choices_in(parts):
    """The variables and default values in the parts of a word."""
    for part in parts:
        if part[0] in ("dirname", "cd"):
            yield from _choices_in(part[1])
        elif part[0] in ("var", "default"):
            yield part


def _joined_path(words):
    """The word that `Join-Path A B` stands for, or None."""
    if not words or (words[0].literal or "").lower() != "join-path":
        return None
    names = [w for w in words[1:] if not (w.literal or "").startswith("-")]
    if len(names) != 2:
        return None
    word = _Word()
    word.parts = [*names[0].parts, ("text", "/", False), *names[1].parts]
    word.bare = False
    return word


def _plain(value):
    return value.translate(_UNQUOTED)


def _is_pattern(value):
    return any(c in value for c in "*?[")


def _braces(value):
    """`a{b,c}` -> ab, ac. None when it makes too many words."""
    if "{" not in value or len(value) > _MAX_PATH:
        return [value]
    group = re.compile(r"\{([^{}]*)\}")
    value = group.sub(lambda m: m.group() if "," in m.group(1) or ".." in m.group(1)
                      else m.group().translate(_QUOTED), value)
    done, todo = [], [value]
    while todo:
        value = todo.pop()
        m = group.search(value)
        if not m:
            done.append(value)
            continue
        inner = m.group(1)
        ends = re.fullmatch(r"(\d{1,4})\.\.(\d{1,4})", inner)
        if ends:
            a, b = map(int, ends.groups())
            choices = [str(k) for k in range(min(a, b), max(a, b) + 1)][:_MAX_WORDS + 1]
        else:
            choices = inner.split(",")
        if len(choices) < 2:
            return None   # {a..z} and other sequences
        todo += [value[:m.start()] + c + value[m.end():] for c in choices]
        if len(done) + len(todo) > _MAX_WORDS:
            return None
    return done[::-1]


def _ext_kind(value):
    """How a word ends: "latex", "other" (another extension, so it cannot name
    a LaTeX file), "open" (only the shell knows the end) or "none"."""
    tail = re.split(r"[/\\]", value[-_MAX_PATH:])[-1]
    stem, dot, ext = tail.rpartition(".")
    if not dot or tail in (".", ".."):
        return "open" if _UNKNOWN in tail or _is_pattern(tail) else "none"
    if ext.lower() in LATEX_EXTS:
        return "latex" if stem else "none"
    return "open" if _UNKNOWN in ext or _is_pattern(ext) else "other"


# -------- what a command does --------

# Programs that only read, or that write nothing but their own output files
# (.aux, .log, .pdf, a new folder). Anything not listed here or in
# _Command.HANDLERS counts as a possible write. Do not add a program that can
# rewrite a source file: aspell -c, xxd -r and arara all do.
_READ_ONLY_PROGRAMS = {
    "cat", "head", "tail", "less", "more", "bat", "nl", "tac", "grep", "egrep", "fgrep", "rg", "ag",
    "ack", "wc", "ls", "diff", "cmp", "comm", "file", "stat", "du", "df", "cut", "tr", "rev", "fold",
    "column", "paste", "join", "od", "hexdump", "jq", "md5", "md5sum", "sha1sum", "sha256sum",
    "shasum", "cksum", "basename", "dirname", "realpath", "readlink", "echo", "printf", "pwd",
    "which", "type", "test", "[", "[[", "true", "false", ":", "exit", "return", "break", "continue",
    "shift", "sleep", "wait", "set", "shopt", "date", "seq", "uname", "whoami", "hostname", "ps",
    "pgrep", "kill", "pkill", "open", "pbcopy", "lacheck", "detex", "latexdiff",
    "kpsewhich", "texdoc", "latexmk", "pdflatex", "xelatex", "lualatex", "latex", "tectonic", "bibtex",
    "tex", "etex", "pdftex", "xetex", "luatex", "luahbtex", "ptex", "uptex", "platex", "uplatex",
    "dvips", "dvipdfmx", "xdvipdfmx", "bibtex8", "pbibtex", "upbibtex", "pythontex", "checkcites", "vale",
    "makeglossaries", "synctex", "pdfinfo", "pdffonts", "pdfgrep", "pdfimages", "identify", "qlmanage", "strings",
    "clear", "xdg-open", "uptime", "jobs", "fg", "bg", "id", "umask", "ulimit", "let", "expr", "bc", "yes", "history",
    "printenv",
    "tput", "hash", "expand", "fmt", "wdiff", "colordiff", "delta", "lsof", "nproc", "sw_vers", "mdls", "mdfind",
    "pbpaste", "fc-list", "tlmgr", "brew", "pip", "pip3",
    # PowerShell
    "get-content", "gc", "select-string", "sls", "get-childitem", "gci", "dir", "measure-object",
    "measure", "get-item", "gi", "test-path", "resolve-path", "split-path", "join-path",
    "compare-object", "format-hex", "format-table", "ft", "format-list", "fl", "write-output",
    "write-host", "select-object", "select", "sort-object", "group-object", "out-null", "out-string",
    "out-host", "get-date", "get-filehash", "get-command", "start-sleep", "convertto-json",
    "get-location", "set-clipboard", "write-warning", "write-error",
}
_READ_ONLY_GIT = {
    "diff", "log", "show", "status", "blame", "grep", "ls-files", "ls-tree", "cat-file", "rev-parse",
    "rev-list", "describe", "shortlog", "reflog", "merge-base", "check-ignore",
    "for-each-ref", "ls-remote", "show-ref", "name-rev", "whatchanged", "cherry", "version", "help",
    # These change the repository, not the files in the folder.
    "add", "commit", "fetch", "push", "branch", "tag", "remote", "config", "init",
}
# The commands that change files in the folder, `co` as a usual short form, and their words that do not.
_CHANGING_GIT = {
    "pull", "merge", "rebase", "checkout", "co", "switch", "restore", "reset", "stash", "cherry-pick", "revert", "am",
    "apply", "clean", "submodule", "read-tree", "checkout-index", "rm", "mv", "clone", "bisect", "mergetool", "filter-branch",
    "filter-repo", "subtree", "sparse-checkout", "lfs", "svn",
}
_QUIET_GIT = {"stash": {"drop", "clear", "create", "store"}, "subtree": {"push", "split"}, "sparse-checkout": {"list"},
              "submodule": {"status", "init", "summary", "sync"}, "bisect": {"log", "view", "visualize"},
              "lfs": {"ls-files", "status", "install", "track", "env", "fetch", "push", "logs", "locks"}}
# Programs that write a file only when an option or a word in their command
# line says so: whether they only read, given (operands, options).
_CURL_WRITES = {"-o", "-O", "-J", "-D", "-c", "-K", "--output", "--remote-name", "--remote-name-all", "--output-dir",
                "--dump-header", "--cookie-jar", "--config", "--trace", "--trace-ascii", "--stderr"}
_GH_READS = {"pr", "issue", "api", "run", "auth", "search", "browse", "status", "workflow", "label", "release", "repo"}
_GH_WRITES = {"checkout", "co", "clone", "download", "sync", "merge", "fork", "close", "develop"}
_ONLY_READS = {
    "aspell": ("", lambda names, given: "list" in names and "-c" not in given),
    "codespell": ("ABCDILSx", lambda names, given: not {"-w", "--write-changes", "-i", "--interactive"} & set(given)),
    "curl": ("AbcCdDeEFHKmoPQrtTuUwxXyYz", lambda names, given: not _CURL_WRITES & set(given)),
    "gh": ("Rbtq", lambda names, given: names and names[0] in _GH_READS and not _GH_WRITES & set(names)),
    "hunspell": ("dip", lambda names, given: {"-l", "-L", "-a", "-G"} & set(given)),
    "latexindent": ("", lambda names, given: not any(o.startswith(("-w", "-o", "--o")) for o in given)),
    "wget": ("OoaePQtTUw", lambda names, given: given.get("-O") == "-"),
    "xxd": ("clgso", lambda names, given: "-r" not in given and len(names) < 2),
}
_FD_RUNS = {"-x", "-X", "--exec", "--exec-batch"}
# Files that set up a shell.
_PROFILE_RE = re.compile(r"(?:^|[/\\])(?:activate|\.(?:zshrc|zprofile|zshenv|bashrc|bash_profile|profile|env))$")
_COMPILERS = {"latexmk", "pdflatex", "xelatex", "lualatex", "latex", "platex", "uplatex", "tectonic"}
_GREPS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
_PRINTERS = {"cat", "head", "tail", "less", "more", "bat", "nl", "tac", "sed", "get-content", "gc", "type"}
# Programs that pass on (part of) the text they are fed.
_LISTERS = _GREPS | {"git", "find", "ls", "fd", "fdfind"}
_FILTERS = _PRINTERS | _GREPS | {"tee", "tee-object", "fold", "column", "select-object", "select",
                                 "out-string", "out-host", "select-string", "sls"}
# A command without a LaTeX extension is ours only if it can be one of these.
_SEARCH_RE = re.compile(r"\b(?:%s)\b" % "|".join(sorted(_COMPILERS | _GREPS | _PRINTERS - {"sed"})),
                        re.IGNORECASE)
# Programs that run another command: their options that take a value.
_WRAPPERS = {
    "sudo": "ugpCh", "doas": "u", "env": "uC", "nice": "n", "nohup": "", "command": "", "builtin": "",
    "exec": "a", "noglob": "", "nocorrect": "", "stdbuf": "ioe", "timeout": "ks", "gtimeout": "ks",
    "caffeinate": "tw", "arch": "", "xargs": "InPLdEsJRa", "gxargs": "InPLdEsa", "time": "fo", "setsid": "",
}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_PS_SHELLS = {"pwsh", "powershell"}
_PS_KEYWORDS = {"if", "elseif", "else", "while", "do", "until", "try", "catch", "finally", "switch",
                "return"}
# A chain such as `mkdir -p x && cd x` goes on after these.
_STEADY = {"cd", "chdir", "pushd", "mkdir", "set", "export", "true", ":", "set-location", "sl",
           "push-location"}
_INTERPRETER_RE = re.compile(
    r"(?:python|pypy|perl|ruby|node|deno|bun|rscript|julia|php|lua|osascript|tclsh)[\d.]*"
    r"|r|py|nodejs|ipython|uv|uvx|npx|poetry|pipenv|conda|pipx|hatch|pdm")
# Other programs that run the script they are given.
_RUNNER_RE = re.compile(
    r"(?:x?stata|statase|statamp)(?:-(?:mp|se|be|ic|64))*|matlab|octave|sas|jupyter|papermill|quarto|snakemake|pytest"
    r"|torchrun|accelerate|sage|wolframscript|ts-node|tsx|just|mamba|micromamba|pixi|rye")
_SCRIPT_EXT_RE = re.compile(r"\.(?:py|r|do|ado|jl|m|js|mjs|cjs|ts|rb|pl|lua|php|sh|bash|zsh|ps1|ipynb|qmd|rmd|smk|sas)$",
                            re.IGNORECASE)
# Tools that are given a script and do not run it.
_CHECKERS = {"py_compile", "compileall", "black", "ruff", "mypy", "flake8", "pylint", "isort", "pyright", "bandit", "pyflakes",
             "autopep8", "prettier", "eslint", "--check", "json.tool", "pip", "venv", "ast", "tokenize", "pydoc", "nbstripout",
             "ty", "vulture", "yapf", "pycodestyle", "radon", "pre-commit"}
# What a script takes from other files next to it: Python's imports, names in quotes, also
# at the end of a command (`os.system("python3 export.py")`), and `do "$code/tables.do"`.
_CODE_IMPORT_RE = re.compile(
    r"^[ \t]*(?:from[ \t]+([\w.]*)[ \t]+import[ \t]+(\([\w,\s]*|[\w, \t]*)|import[ \t]+([\w., \t]+))"
    r"|\bimport_module\([ \t]*[\"']([\w.]+)[\"']", re.MULTILINE)
_SOURCE_EXT = r"\.(?:py|r|do|jl|m|js|mjs|cjs|ts|rb|pl|lua|sh|rmd|qmd|ipynb|json|ya?ml|toml|ini|cfg|env)"
_CODE_SOURCES_RE = re.compile(
    r"[\"']([^\"'\n]{1,300}%s)(?=[\"'\s;&|])"
    r"|^[ \t]*(?:(?:qui(?:etly)?|cap(?:ture)?|noi(?:sily)?)[ \t]+|%%)*(?:do|run|include|!python3?)[ \t]+[\"']?([^\s\"',;()]{1,300})"
    r"|(?:\brequire\([ \t]*|\bfrom[ \t]+)[\"'](\.{1,2}/[^\"'\n]{1,200})[\"']" % _SOURCE_EXT, re.IGNORECASE | re.MULTILINE)
_SOURCE_RE = re.compile(r"\S+%s$" % _SOURCE_EXT, re.IGNORECASE)
_CODE_PART_RE = re.compile(r"[\"']([\w.-]{1,60})/?(?:[\"']|\{\w+\}[\"'])")   # "code", f"code/{name}"
_CODE_HOLE_RE = re.compile(r"[$#]?\{[^{}]*\}|%s|\$\w+")   # f"{name}.py", "$code/x.do"
_CODE_JOINS_RE = re.compile(r"/\{\w+\}[\"']|\bhere\(|\bjoin(?:path)?\(|\bfile\.path\(|/[ \t]*[\"']")
# Calls that read a file whose name they do not say.
_CODE_READS = {"load_dotenv": ".env", "tar_make": "_targets.R"}
# Code that asks where it is itself, and for a folder above that.
_CODE_ITSELF_RE = re.compile(r"__file__|__FILE__|__dir(?:name)?|__DIR__|import\.meta|\bhere\(|commandArgs|rstudioapi|\$0|BASH_SOURCE")
_CODE_ABOVE_RE = re.compile(r"\.parents?\b[^\n]{0,40}(?:\.parent\b|\[)|\bdirname\([^\n]{0,60}\bdirname\(|\.\.|\bpardir\b|\bhere\(")
# Python that only looks: no sign of a write, and nothing imported that could hide one.
_CODE_CHANGES_RE = re.compile(
    r"write|save|dump|copy|move|rename|unlink|remove|rmtree|link_to|symlink|touch|truncate|subprocess|popen|system|spawn|exec|eval"
    r"|shell|sink|import_|importlib|\bout(?:put)?\b|\bto_\w+\(|\bfile\s*=(?!\s*sys\.std(?:err|out)\b)"
    r"|\bmode\s*=(?!\s*[\"']r[bt]?[\"'])|\bos\.replace\(|fdopen|fileio", re.IGNORECASE)
_CODE_OPEN_RE = re.compile(r"(\.?)\bopen\b([ \t]*\()?")
_CODE_TOKEN_RE = re.compile(r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')|([(\[{])|([)\]}])|(,)""")
_CODE_READING_RE = re.compile(r"\s*(?:(?:encoding|errors|newline|buffering)\s*=.*|(?:mode\s*=\s*)?[\"']r[bt]?[\"']\s*)?", re.DOTALL)
# `self.cls` and `box.cls` in Python, but not "my.cls"
_CODE_ATTRIBUTE_RE = re.compile(r"(?<=[\w)\]])\.cls\b(?![\"'}])")
_READING_MODULES = {"re", "sys", "os", "pathlib", "glob", "collections", "json", "argparse", "itertools", "math", "csv",
                    "string", "textwrap", "difflib", "datetime", "typing", "functools", "statistics", "__future__",
                    "abc", "bisect", "calendar", "contextlib", "dataclasses", "decimal", "enum", "fnmatch", "fractions", "hashlib",
                    "heapq", "html", "operator", "random", "time", "unicodedata", "warnings"}
_OUTPUT_OPTION_RE = re.compile(r"-{1,2}o(?:ut(?:put)?(?:[-_]file)?)?", re.IGNORECASE)
_OUTPUT_DIR_RE = re.compile(r"-[Cdo]|--?(?:out|dest|target|directory)[\w-]*", re.IGNORECASE)
# A command without a LaTeX extension is also ours if it runs a script, or changes files without naming them: then the
# script or the folder says whether LaTeX files are among them.
_RUNS_RE = re.compile(
    r"(?:^|[\s;&|(`{/\\\"'=])(?:%s|x?stata\S*|matlab|octave|sas|jupyter|papermill|quarto|snakemake|pytest|torchrun"
    r"|accelerate|sage|wolframscript|ts-node|tsx|just|mamba|micromamba|pixi|rye|bash|sh|zsh|ksh|dash|pwsh|powershell"
    r"|source|git|g?make|g?cp|g?mv|ln|rsync|scp|ditto|install|docker|podman|(?:g|bsd)?tar|unzip|rm|trash|g?sed|find"
    r"|copy|move|copy-item|move-item|remove-item|cpi|mi|ri|cmd|robocopy|xcopy|expand-archive|set-content)(?:\.exe)?(?=[\s;&|)\"']|$)"
    r"|(?:^|[\s;&|(])(?:\.\s|(?:\.{1,2}|~|[A-Za-z]:)?[\w.~-]*[/\\])" % _INTERPRETER_RE.pattern, re.IGNORECASE)
# Whole names: prose is full of "out-of-sample" and "new-Keynesian".
_PS_CMDLET_RE = re.compile(
    r"\b(?:(?:Get|Set|Add|Clear)-Content|(?:Get|Set|Copy|Move|New|Remove|Rename)-(?:Child)?Item|"
    r"(?:Get|Set|Push|Pop)-Location|(?:ForEach|Where|Sort|Select|Measure|Tee)-Object|Select-String|"
    r"Out-(?:File|String|Null|Host)|(?:Test|Join|Split|Resolve)-Path|Write-(?:Host|Output))\b|"
    r"\$env:|\.FullName\b|(?:^|[\s=])[A-Za-z]:\\|\[[A-Za-z][\w.]{0,80}\]::\w|(?:^|[\s=(|;,])@['\"][ \t]*\r?\n",
    re.IGNORECASE)
# What the two shells read differently, looked for outside of quotes: a Windows
# path, `.\main.tex` (in bash that is `.main.tex`), and a list, `a.tex,main.tex`
# (in bash one name). A quoted text counts as `"`; `{a.tex,b.tex}` is bash.
_QUOTED_TEXT_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_EITHER_SHELL_RE = re.compile(
    r"[^\s\\/'\"=|&;<>(]\\[\w.*$]|(?:^|\s)[^\s{]*(?:\.(?:%s)|\")[ \t]*," % "|".join(LATEX_EXTS), re.IGNORECASE)
# Quoted names in the code given to an interpreter, and a LaTeX macro with its
# argument (`\input{intro.tex}` is text there, not a file being opened).
_CODE_NAME_RE = re.compile(r"\"([^\"\n]*\.(?:%s))\"|'([^'\n]*\.(?:%s))'" % (("|".join(LATEX_EXTS),) * 2),
                           re.IGNORECASE)
# Not `//host/x`: on Windows looking that up goes to the network.
_CODE_FOLDER_RE = re.compile(r"([\"'])(?!//)([/~.\w][^\n\"']{0,400})(?=\1)")
# The same without quotes: `global paper /x/My Paper` and `cd ../paper` in Stata, `tables: /x/tables` in a config file.
_CODE_BARE_RE = re.compile(r"^[ \t]*(?:gl(?:obal)?[ \t]+\w+|loc(?:al)?[ \t]+\w+|cd|(?:export[ \t]+|-[ \t]+)?[\w.-]+[ \t]*[:=])[ \t=]*"
                           r"((?!//)(?:[\w.~-]*[/\\]|\.\.|[A-Za-z]:[/\\])[^\"'\n#,;()]{0,300})(?:#[^\n]*)?$", re.MULTILINE)
_CODE_WORD_RE = re.compile(r"[^\s'\"<>|;&()`=,{}\[\]]+")
# `Path.home() / "Dropbox" / "x.tex"`, f"{os.environ['HOME']}/Dropbox/x.tex":
# code that asks for the home folder, what stands in front of the rest of a
# path, and what stands between its parts.
_CODE_HOME_RE = re.compile(r"\bHOME\b|\bUSERPROFILE\b|\bhome(?:dir)?\(\)|\bDir\.home\b|\bexpanduser\b")
_CODE_PREFIX_RE = re.compile(r"([\"'`])(?:\$HOME|[#$]?\w{0,20}\{[^{}\n]{1,80}\})?/")
_CODE_JOIN_RE = re.compile(r"[\"']\s{0,20}[,/+]\s{0,20}[fr]?[\"']")
# Perl's `open(F, ">>main.tex")`, `open(F, ">$f")` and `open(F, ">PROJ/" . $f)`,
# but not "<0.001" or '<b>'.
_CODE_MODE_RE = re.compile(
    r"([\"'])\+?(?:>>?|<)[ \t]{0,9}(?=[/~$\w.])(?=[^\"'<>\n]{0,300}(?:\.(?:%s)\b|\$[A-Za-z_{]|[\w.]/[\"']))"
    % "|".join(LATEX_EXTS), re.IGNORECASE)
_CODE_PARENT_RE = re.compile(r"\.parents?\b|\bpardir\b|\bdirname\(")
_FILE_NAME_RE = re.compile(r"[\w.-]+")
_BEFORE_COLON_RE = re.compile(r"(?:[A-Za-z]:(?=[/\\]))?[^:]*")
# Edits by line number, which hit other text once the file has changed: `4d`,
# `$d`, `2,5s/a/b/`, `/x/,+3d`, `$((n+1))d` (but not `$a text`, which appends) ...
# An address is /REGEX/ or, with any other character, \\|REGEX|.
_SED_REGEX = r"(?:/(?:[^/\\\n]|\\.)*/|%s)[IM]*" % "|".join(
    r"\\%s(?:[^%s\\\n]|\\.){0,200}%s" % ((re.escape(c),) * 3) for c in "|#,:;!%@~+=_")
_SED_LINE = r"(?:\d+(?:~\d+)?|\$|\0)"
_SED_BY_LINE_RE = re.compile(
    rf"(?:^|[;{{\n])[ \t]*(?!\$[ \t]*a)(?:{_SED_LINE}(?:[ \t]*,[ \t]*(?:{_SED_LINE}|[+~]\d+|{_SED_REGEX}))?"
    rf"|{_SED_REGEX}[ \t]*,[ \t]*(?:{_SED_LINE}|[+~]\d+))[ \t]*!?[ \t]*[A-Za-z={{]")
# ... and edits that name only where the text they remove begins and ends, or
# the text that stays: `/a/,/b/d`, `/a/!d`, `/a/q`.
_SED_END = r"[ \t]*(?=[;}\n]|$)"
_SED_RANGE_RE = re.compile(
    rf"(?:^|[;{{\n])[ \t]*{_SED_REGEX}[ \t]*,[ \t]*{_SED_REGEX}[ \t]*!?[ \t]*(?:[cdD{{]|s(.)\^?\.\*\$?\1)"
    rf"|![ \t]*[dD]{_SED_END}|![ \t]*c\b|(?:^|[^\w \t]|/[IM]+)[ \t]*[qQ][ \t]*\d*{_SED_END}")
# ... or the line before it, `/a/{n;d;}`: a command that adds or takes the next
# line, and one behind it that removes a line or has a wildcard.
_SED_NEXT_RE = re.compile(rf"(?:^|[;{{}}\n!/])[ \t]*[nN]{_SED_END}")
_SED_DROPS_RE = re.compile(rf"[;{{}}\n!/][ \t]*(?:[dD]{_SED_END}|c\b)|(?:\.|\[\^[^\]\n]{{1,80}}\])\\?[*+{{]")
# An address, or s/a/b/ and y/a/b/ with the text in them: the q in `s/{q}/{p}/`
# is no command. (`/` without an end: go to the next line, not to the next `/`.)
_SED_BODY_RE = re.compile(
    rf"{_SED_REGEX}|/.*|([sy]([/|#,:!%@~+=]))((?:\\[\s\S]|(?!\2)[^\\\n])*\2(?:\\[\s\S]|(?!\2)[^\\\n])*\2)")
# ... `$. == 4`, `if 3..5` and `if /a/../b/` in perl, NR and `/a/,/b/` in awk.
_PERL_BY_LINE_RE = re.compile(
    r"\$\.(?!\w)|\b(?:if|unless)[\s(]*\d+\s*\.\.|(?<!\w)/[^/\n]{1,200}/\w*\s*\.\.\.?\s*!?\s*/|\.\.\.?\s*!?\s*m[^\w\s=]")
# With -n, which prints only what the code says: `print if /a/`, `print unless $skip`.
_PERL_KEEPS_RE = re.compile(
    r"\b(?:print|puts)\b[^;\n]{0,40}\b(?:if[\s(]*(?:/|m[^\w\s=]|\$_\s*=~)|(?:if|unless)[\s(!]*\$(?!_\b)\w)|\bnext\s+unless\b")
_AWK_BY_LINE_RE = re.compile(r"\bF?NR\b|\bRS\s*=|(?<!\w)/[^/\n]{1,200}/\s*,\s*!?\s*/")
_PERL_WRITES_RE = re.compile(r"\b(?:open|system|unlink|rename|exec|File)\b|`")
# More words that can write. Prose is full of them (`s/we do/we did/`), so they
# count only in a command that otherwise is a read, one without -i.
_PERL_MAY_WRITE_RE = re.compile(
    r"\b(?:sysopen|File\w*|IO|Path\w*|Tie\w*|truncate|link|symlink|spawn|popen|eval|do|require|load|qx|syscall)\b|%x|\^I|\0")
# `perl -0` reads more than a line at a time, and then a wildcard can match text
# of other lines: `[^x]*`, `[\w\W]*` and `(.|\n)*` always, `.*` with the modifier
# s (in ruby m).
_PERL_SPAN_RE = re.compile(r"\[\^[^\]\n]{1,80}\][*+{]|\[(?:\\[sS]\\[sS]|\\[wW]\\[wW]|\\[dD]\\[dD])\]|(?<!\\)\)[*+{]")
_PERL_DOT_RE = re.compile(r"\.[*+{]")
_PERL_S_RE, _RUBY_M_RE = (re.compile(
    r"\(\?[a-z]{0,5}%s|(?:[/}!|#,]|[~%%@:)\]>^+=](?=\w+(?:[\s;})]|$)))[mixpodualngcers]{0,6}%s[msixpodualngcer]{0,6}(?!\w)"
    % (c, c)) for c in "sm")
# Code that goes through a folder writes files it does not name.
_CODE_LISTS_RE = re.compile(
    r"\b(?:iterdir|listdir|scandir|readdir(?:Sync)?)\(|\.walk\(|glob\(\s{0,9}(['\"])[^'\"\n]{0,200}\*\1"
    # R: `list.files(".", pattern = "[.]tex$")`, but not one for "[.]csv$"
    r"|\blist\.(?:files|dirs)\((?![^\n]{0,200}pattern(?![^\n]{0,100}(?:tex|bib)))|\bdir_ls\(|\bDir\.(?:children|each_child|entries)\b"
    r"|\bFile::Find\b|\bopendir\b")
_CODE_ANY_RE = re.compile(r"\*\.(?:%s|\{[\w,]{0,40}\b(?:%s))\b" % (("|".join(LATEX_EXTS),) * 2), re.IGNORECASE)   # `sed -i s/a/b/ sections/*.tex`
# Code that takes names from its standard input.
_CODE_STDIN_RE = re.compile(r"\bstdin\b|\bSTDIN\b|\$<|<>|readFileSync\(0|(?<![.\w])input\(")
# Code that copies whole folders, and a shell command in code that may do so.
_CODE_COPIES_RE = re.compile(
    r"\b(?:copytree|copy_tree|cpSync|copySync|cp_r|extractall|unpack_archive)\b|\brecursive\s{0,9}[=:]\s{0,9}(?:T\b|true)"
    r"|[\"'`;&|]\s{0,9}(?:cp|gcp|rsync|ditto|tar|unzip|xcopy|robocopy|Copy-Item)[\"'`\s]", re.IGNORECASE)
_CODE_COMMAND_RE = re.compile(
    r"(?:cd|cp|gcp|mv|rm|mkdir|rsync|ditto|tar|unzip|xcopy|robocopy|(?:Copy|Move|Remove)-Item)\s", re.IGNORECASE)
# Code that looks for the files that a document includes, r"\\input\{(.*?)\}", and
# that writes files; code that asks for its arguments; code that copies a file.
_CODE_INPUTS_RE = re.compile(r"(?:input|include(?!graphics)|subfile)[)|\w?:]{0,40}(?:\\s[*+?]{0,2})?(?:\\\\?\{|\[\{\])")
_CODE_FINDS_RE = re.compile(   # not `print(re.findall(...))`
    r"(?<!print\(re\.)(?<!len\(re\.)\b(?:findall|finditer|matchAll|g?regexpr|regmatches|str_match_all|str_extract_all)\b"
    r"|\.scan\b")
_CODE_SEEKS_RE = re.compile(   # `line.startswith("\\input{")`, `m.replace(/\\input\{(.*?)\}/g, f => ...)`, `if (/\\input\{(.*?)\}/)`
    r"\b(?:start_?s?_?[wW]ith\??|split|partition)\(\s{0,9}r?[\"'`]\\{1,2}(?:input|include(?!graphics)|subfile)\b"
    r"|(?:\b(?:match|search|exec|replace\w{0,3}|g?sub)\(\s{0,9}r?|\(|=~\s{0,9}|=\s{0,9})"
    r"[\"'/`][.^\\s*]{0,9}(?:\(\??:?)?(?:input|include(?!graphics)|subfile)\b[^\n\"']{0,30}\{\(")
_CODE_WRITES_RE = re.compile(r"[\"'][wax]b?\+?[\"']|\bwrite|\bcopy|\brename|\.replace\(\w")
_CODE_ARGS_RE = re.compile(r"\bargv\b|\bARGV\b|\bcommandArgs\b|\bargparse\b|\bfileinput\b|\$[1-9@]")
# JavaScript's `sections/${n}.tex`, and "tables" in f"{ROOT}/tables/{name}".
_CODE_TEMPLATE_RE = re.compile(r"`[^`\n]{0,400}\$\{[^`\n]{0,400}\.(?:%s)`" % "|".join(LATEX_EXTS), re.IGNORECASE)
# Code that can write files besides those that it names: a loop, a call of the shell, `name + ".tex"`.
_CODE_BUILDS_RE = re.compile(
    r"\b(?:for|while|foreach|forEach|[lsv]apply|p?map\w{0,5}|i?walk\w{0,2}|each\w{0,12}|times|do|system2?|exec\w{0,8}|subprocess|spawn\w{0,4}"
    r"|shell|sh|glob\w{0,3}|copy\w{0,8}|move|rename|source|import_module|json\w{0,4}|yaml)\b|\\input|\W\.(?:%s)\b" % "|".join(LATEX_EXTS))
_CODE_BELOW_RE = re.compile(r"[\"'`][$#]?\{[^{}\n]{1,80}\}/([^\"'`{}\n]{1,200})(?=([\"'`]|/[$#]?\{))")
_CODE_START_RE = re.compile(r"[$#]?\{[^{}\s]{1,80}\}/")
_CODE_ROOT_RE = re.compile(r"(?:[$#]?\{[^{}\n]{1,80}\}|\$\w+|`\w+'|%s)/")   # f"{PAPER}/a.tex", "$paper/a.tex"
# `PAPER = Path("/x/Paper")`, `paper <- "/x/Paper"`, `global paper "/x/Paper"`: (name, name, quote, folder).
_CODE_SET_RE = re.compile(
    r"(?:\b(?:gl(?:obal)?|loc(?:al)?)[ \t]+(\w+)[ \t]+|(?<![\w.])(\w+)[ \t]*(?:=|<-)[ \t]*(?:[\w.]{0,30}\(|r)?)"
    r"([\"'])([A-Za-z]:[\\/][^\"'`${}\n]{0,300}|[/~.\w][^\"'`$\\{}\n]{0,300})\3\)?(?:\.\w{1,20}\(\))?[ \t]*;?[ \t]*(?:(?:#|//)[^\n]*)?$", re.MULTILINE)
_CODE_COPY_RE = re.compile(r"\b(?:copy\w*|move|rename|install|cp|mv|os\.replace)\b")
# Code that copies into a folder that only a name says: copytree("out", PAPER), f"cp -r out/. {P}/", ["cp", "-r", "out", P].
_CODE_PUTS_RE = re.compile(
    r"\b(?:shutil\.(?:copy\w*|move)|copy_?tree|cpSync|copyFileSync|file\.copy)\((?:[^()\n,]|\([^()\n]{0,200}\)){1,300},\s{0,9}[\w.]{1,80}\s{0,9}[,)]"
    r"|[\"'`;&|]\s{0,9}(?:cp|gcp|mv|rsync|ditto)\s[^\"'`\n]{0,300}\s[$#]?\{[^{}\n]{1,80}\}/?\s{0,9}[\"'`;&|]"
    r"|[\"'](?:cp|gcp|mv|rsync|ditto)[\"'][^\]\n]{0,300},\s{0,9}(?:str\()?[\w.]{1,80}\)?\s{0,9}\]")
_AWK_STRING_RE = re.compile(r'(?s)"(?:\\.|[^"\\])*"?')
_AWK_PATTERN_RE = re.compile(r'(?s)"(?:\\.|[^"\\])*"?|/(?:\\.|[^/\\\n])+/')
_MACRO_RE = re.compile(r"\\[A-Za-z]+\*?(?:\[[^\[\]{}\n]*\])?\{[^{}\n]*\}")


def _program_name(value):
    name = re.split(r"[/\\]", _plain(value)[-_MAX_PATH:])[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _operands(args, valued="", words=(), stop=""):
    """Split arguments into (operands, [(option, value or None)]). `valued`
    are the short options and `words` the long ones that take a separate
    value; after a letter in `stop` the rest of the cluster is its value."""
    operands, options, i = [], [], 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg == "--":
            return operands + args[i:], options
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if not equals and name in words and i < len(args):
                value, i = args[i], i + 1
                equals = "="
            options.append((name, value if equals else None))
        elif arg.startswith("-") and len(arg) > 1:
            for j, c in enumerate(arg[1:], 2):
                if c in valued:
                    if arg[j:]:
                        options.append(("-" + c, arg[j:]))
                    else:
                        options.append(("-" + c, args[i] if i < len(args) else None))
                        i += 1
                    break
                options.append(("-" + c, None))
                if c in stop or not c.isalnum():
                    break
        else:
            operands.append(arg)
    return operands, options


def _prints_little(prog, args):
    """grep, or head and tail with fewer than 100 lines."""
    if prog in ("head", "tail"):
        count = re.search(r"(?:^| )-(?:n ?|-lines[= ])?([+-]?)(\d+)", " ".join(args))
        rest = "-" if prog == "head" else "+"   # `head -n -5`, `tail -n +5`: the rest of the file
        return not count or count.group(1) != rest and int(count.group(2)) < 100
    return prog in _GREPS or prog in ("select-string", "sls")


def _ps_operands(args):
    """The same for PowerShell: ({name: [values]}, positional values), with
    the names of _PS_PARAMETERS."""
    named, rest, key = {}, [], None
    for arg in args:
        lower = _plain(arg).lower()
        if lower.startswith("-") and len(lower) > 1:
            lower, colon, _ = lower.partition(":")   # `-Path:a.tex`
            key = next((k for n, k in _PS_PARAMETERS.items() if n.startswith(lower) and len(lower) > 2), None)
            if key is None:
                named.setdefault(lower, [])
            elif colon:
                named.setdefault(key, []).append(arg.partition(":")[2])
                key = None
        elif key is not None:
            named.setdefault(key, []).append(arg)
            key = None
        else:
            rest.append(arg)
    return named, rest


def _awk_writes(code):
    """`print > FILE`, `print | "cmd"` or system() in an awk program."""
    code = re.sub(r'>\s{0,9}"/dev/(?:stderr|stdout|null)"', "", code.replace("\\\n", " "))
    # A `/` starts a pattern or divides. Look at the program both ways, so that
    # the quote in `/"/ {print > "a.tex"}` does not hide what follows it.
    for text in (_AWK_STRING_RE.sub('""', code), _AWK_PATTERN_RE.sub('""', code)):
        if re.search(r"\bsystem\s{0,9}\(", text):
            return True
        for statement in re.split(r"[;{}\n]", text):
            at = statement.find("print")
            if at >= 0 and re.search(r"[>|]", statement[at:].replace("||", "")):
                return True
    return False


class _Command:
    """What a shell command does, collected one simple command at a time."""

    def __init__(self, cwd, ps=False, windows=_WINDOWS, named=True):
        self.cwd, self.ps, self.windows = pathlib.Path(cwd), ps, windows
        self.mentions = named     # the text mentions LaTeX files; else see touches()
        self.hint = False         # ... or this simple command does
        self.unseen = False       # see HookPlan.unseen
        self.derived = set()      # files that a script or a copied folder names ...
        self.itself = set()       # ... and those that the command names, too
        self.direct = set()       # the files that it writes itself
        self.bulk = False         # a script looks for LaTeX files, and may change what it finds
        self.blind = False        # a program may write LaTeX files, and nothing says in which folder
        self.beside = {}          # files that a script may write, though it does not name them in full
        self.builds = False       # code in the command makes up names: f"sections/{n}.tex"
        self.roams = False        # a script writes LaTeX files, and does not say in which folder
        self.to_latex = False     # `python3 x.py > table.tex`
        self.placed = set()       # scripts that name the folders they write to ...
        self.spots = False        # ... and whether the one that is read now has named one
        self.reading = 0          # it walks through a script now
        self.within = None        # the folders in which `find` looks for the files it changes
        self.dirs = [self.cwd]    # folders the next command may run in
        self.visited = [self.cwd]
        self.sure = True          # False after a `cd` to an unknown folder
        self.steady = True        # the next command surely runs
        self.block = 0            # open if / loops
        self.ps_loop = False      # a PowerShell loop has started
        self.cases = 0            # open case ... esac
        self.vars, self.var_dirs, self.used = {}, {}, set()
        self.lists = set()        # variables that hold several words at once
        self.fixed = {}           # the value each variable has in this round (see rounds)
        self.turns = self.matched = 0   # rounds, and files that globs matched, so far
        self.walked = 0           # files and folders that latex_in() has seen
        self.functions, self.exported = set(), set()
        self.defined = set()      # functions whose body was read, or is being read
        self.vague = False        # some command wrote, or does so depending on `$1`, `$@`
        self.leans = {}           # variables that such a command used since, and their values
        self.assigned = Counter()
        self.nesting = self.hidden = 0
        self.writes = self.whole = self.searches = self.made_folder = False
        self.ours = False         # it runs overleaf-sync-now
        self.anywhere = False     # a write that any folder it mentions may get
        self.areas = []           # folders that get files which the text does not show
        self.edits_only = True    # see HookPlan.in_place
        self.by_line = True       # see HookPlan.by_line
        self.paths, self.folders, self.shown = {}, {}, {}
        self.crowded = set()      # folders with too many LaTeX files to list
        self.listed = set()       # folders a command reads or prints names from
        self.guessed = False      # a write takes its file name from such text
        self.printing = []        # (path, all of it?), if the rest of the pipeline prints it
        self.piped = []           # texts the previous command writes into the pipe
        self.fed = []             # files whose text it writes there
        self.others = False       # it lists files there, and none of them is a LaTeX file
        self.unnamed = True       # no text so far mentions LaTeX files
        self.walked_script = False
        self.deleted, self.kept = [], []
        self.moves = []           # (source files, where they go)
        self.may_restore = False  # it may put a deleted file back
        self.stats, self.globs, self.trees, self.entries = {}, {}, {}, {}
        self.linked = set()       # folders with links to other folders in them
        self.scripts = {}         # {file: [what this command may have written into it]}
        self.started = ""         # the program that runs, as it was written
        self.files = {}           # {script file: its text}, read from the disk
        self.known = {}           # what code() and stored_script() found out
        self.local = set()        # modules whose text was read
        self.changed = set()      # folders in which this command has changed files; None: anywhere
        self.filled = {}          # {file of a loop: its pattern}, when the command may have made more such files

    def merge(self, other):
        """Add what `other` found by reading the same text as another shell:
        every file either of them names, and the stricter of the two verdicts."""
        for name in ("writes", "whole", "searches", "anywhere", "may_restore", "unseen", "bulk", "blind", "roams", "builds"):
            setattr(self, name, getattr(self, name) or getattr(other, name))
        for name in ("edits_only", "by_line", "ours"):
            setattr(self, name, getattr(self, name) and getattr(other, name))
        self.paths.update(other.paths)
        for mine, theirs in ((self.folders, other.folders), (self.shown, other.shown)):
            mine.update({path: value or mine.get(path, False) for path, value in theirs.items()})
        self.areas += other.areas
        self.derived |= other.derived
        self.direct |= other.direct
        self.deleted += other.deleted
        self.kept += other.kept
        self.moves += other.moves

    # the walk

    def run(self, text):
        lexer = _Lexer(text, self.ps, nesting=self.nesting).run()
        self.unnamed = self.unnamed and not _LATEX_MENTION_RE.search(text)
        self.assigned.update(lexer.assigned)
        self.functions |= lexer.functions
        if not lexer.complete:
            self.mark("replace", [], False)
        saved = []
        for event in lexer.events:
            if isinstance(event, _Segment):
                self.segment(event)
            elif event[0] == "count":
                for name in event[1]:
                    self.set(name, [_UNKNOWN])
            elif event[0] == "function":
                self.defined.add(event[1])
            elif event[0] == "open":
                saved.append((self.dirs, self.sure, self.steady, self.printing, self.piped))
                self.printing, self.piped = [], []
                self.hidden += event[1] != "(" or self.ps
            else:
                self.show()
                self.hidden -= event[1] != "(" or self.ps
                self.dirs, self.sure, self.steady, self.printing, self.piped = saved.pop()
        self.show()
        if self.guessed and not self.nesting:
            # `find DIR -name '*.tex' | while read f; do sed -i ... "$f"; done`
            for folder in self.listed:
                self.folder(folder, True)
        return self

    def nested(self, text, ps=False, stays=False):
        """`bash -c TEXT` and the like. With `stays` (eval, source) a `cd` lasts."""
        self.turns += 1 + len(text) // 512   # a text full of short commands
        if self.nesting >= _MAX_NESTING or self.turns > _MAX_TURNS:
            return self.mark("replace", [], False)
        before = self.writes
        saved, hint = (self.dirs, self.sure, self.steady, self.printing, self.piped, self.block, self.ps), self.hint
        self.writes, self.ps, self.block, self.printing, self.piped = False, ps, 0, [], []
        self.nesting, self.hidden = self.nesting + 1, self.hidden + 1
        self.run(_plain(text))
        self.nesting, self.hidden, self.hint = self.nesting - 1, self.hidden - 1, hint
        wrote, self.writes = self.writes, before or self.writes
        if stays:
            saved = (self.dirs, self.sure, *saved[2:])
        self.dirs, self.sure, self.steady, self.printing, self.piped, self.block, self.ps = saved
        return wrote

    def show(self):
        for path, whole in self.printing:
            self.shown[path] = whole or self.shown.get(path, False)
        self.printing = []

    def segment(self, segment):
        piped = segment.before == "|"
        if not piped:
            self.show()
            self.piped, self.fed, self.others = [], [], False
            self.steady = segment.before not in ("&&", "||") or (self.steady and segment.before == "&&")
        self.cases = segment.cases
        words = self.strip_keywords(list(segment.words))
        to_file = any(op[0] == ">" and fd in ("", "1", "&", "*") for op, fd, _ in segment.redirects)
        if (segment.group or segment.words and not words) and (to_file or segment.after == "|"):
            # `{ cat a.tex; } | wc`: what the group printed is not shown.
            self.printing, self.shown = [], {}
        self.used, self.harmless = set(), True
        if segment.assign:
            words = self.ps_assign(segment, words)
        self.simple(words, segment, piped, to_file)
        for op, _, word in segment.redirects:
            self.redirect(op, word)
            if op[0] == ">" and self.piped:   # `cat > fix.py <<EOF`
                self.save_script(self.values(word), ["\n".join(self.piped)], op.startswith(">>"))
        if self.defined and (to_file or not self.harmless):
            self.leans.update((name, self.vars.get(name)) for name in self.used)

    def simple(self, words, segment, piped, to_file):
        env = []
        while words and self.assignment(words[0]):
            env += self.assign(words.pop(0))
        if words and words[0].literal in _DECLARES:   # `declare -A M=([main]=a.tex)`
            lists = [w for w in words if w.parts[1:] and w.parts[1][0] == "array" and self.assignment(w)]
            env += [v for w in lists for v in self.assign(w)]
            words = [w for w in words if w not in lists]
        args = [v for w in words for v in self.values(w)]
        cut = len(args) > _MAX_STATS
        if cut:
            args = [*args[:_MAX_STATS], _UNKNOWN]
        texts = [text if quoted else self.fill(text) for text, quoted in segment.bodies]
        texts += [_plain(v) for op, _, w in segment.redirects if op == "<<<" for v in self.values(w)]
        texts += [t for op, _, w in segment.redirects if op == "<" for v in self.values(w) for t in self.script(v)]
        self.hint = not self.mentions and any(_LATEX_MENTION_RE.search(_plain(a)) for a in [*args, *env, *texts])
        self.name(env)
        if not args:   # `while read f; do ... done <<EOF`
            return self.name_lines(texts)
        if self.ps and self.is_expression(words[0], segment):
            self.unknown("", args, texts) if segment.call else self.reads("", args)
            self.piped = ["\n".join(map(_plain, args))]   # `@'...'@ | python -`, `$code > fix.py`
            return
        given = args
        prog, args, extra = self.unwrap(args)
        self.steady = self.steady and prog in _STEADY
        if segment.text and prog not in self.HANDLERS:
            return   # `$(x+y)$` in LaTeX text, not a command anybody wrote
        texts += self.piped if piped else []
        if extra or prog == "cat" and self.hidden:   # `xargs ... <<EOF`, `D=$(cat <<EOF ...)`
            self.name_lines(texts)
        # `$RUN cp a b`, where RUN is `echo` or empty, can be two programs.
        split = self.HANDLERS.get(prog) in self.BY_POSITION or _INTERPRETER_RE.fullmatch(prog) or any(p[0] in ("var", "default") for p in words[0].parts)
        wrote, fed = False, [v for op, _, w in segment.redirects if op == "<" for v in self.values(w)] or self.fed
        if not (prog in _SHELLS or _INTERPRETER_RE.fullmatch(prog) or _RUNNER_RE.fullmatch(prog)) or any(a[:1] != "-" for a in args):
            fed = []   # `python3 < fix.py` and `cat fix.py | python3 -` run fix.py
        self.walked_script = False
        self.to_latex = any(op[0] == ">" and _is_latex_path(_plain(v)) for op, _, w in segment.redirects for v in self.values(w))
        for given in self.rounds(words, given) if split else (given,):
            wrote |= self.program(*self.unwrap([*given, *filter(self.on_disk, fed)])[:2], texts, piped or extra, env)
        self.harmless = words[0].literal is not None and prog in _READ_ONLY_PROGRAMS | _STEADY | _DECLARES
        self.harmless = self.harmless or prog[:6] == "python" and args[:1] == ["-c"] and len(args) > 1 and (
            _UNKNOWN not in args[1] and _only_looks(_plain(args[1]), True, set()))
        # A script that was walked through has said itself what it changes. In a command that
        # names LaTeX files, whatever can make one counts as a write.
        if (wrote or not self.mentions) and not (self.harmless or self.walked_script) and None not in self.changed and (
                self.HANDLERS.get(prog) not in (_Command.copy, _Command.remove)):
            self.changed.add(None)
        self.vague = self.vague or not wrote and not self.harmless and any(_UNKNOWN in a for a in args)
        if cut and prog not in _READ_ONLY_PROGRAMS:   # `find <thousands of tests> -delete`
            wrote = self.mark("replace", [], False)
        shown = [] if wrote else self.printed(prog, args)
        if prog in _PRINTERS:
            shown += [p for op, _, w in segment.redirects if op == "<"
                      for v in self.values(w) for p in self.locate(v)[0]]
        whole = not _prints_little(prog, args)
        if piped and prog not in _FILTERS:
            self.printing = []
        self.printing = [(p, all_of_it and whole) for p, all_of_it in self.printing]
        if to_file:
            self.printing = []
        elif not self.hidden:
            self.printing += [(p, whole) for p in shown]
        self.piped = texts + ([" ".join(map(_plain, args))] if prog in ("echo", "printf") else
                              [t for a in args for t in self.script(a)] if prog == "cat" else [])
        self.fed = args if prog == "cat" else []
        self.others = self.lists_other(prog, args) or piped and self.others and prog in _FILTERS - {"sed"} | {"sort", "uniq"}

    def name_lines(self, texts):
        """Record the names in a list that a loop or `xargs` reads: one or
        more on a line (`a.tex,b.tex`)."""
        for text in texts:
            words = re.split(r"[\s,;|]+", text, maxsplit=_MAX_WORDS)[:_MAX_WORDS]
            self.name([w for w in words if _is_latex_path(w) and ("/" in w or self.exists(w))])
            lines = text.split("\n", _MAX_WORDS)[:_MAX_WORDS]
            self.name([n for line in lines for n in {line, *re.split(r"[\t,;|]", line, maxsplit=_MAX_DIRS)}
                       if "/" in n])

    def rounds(self, words, args):
        """The arguments of each round of a loop. `for f in a b; do cp x $f; done`
        writes two files, but `cp x a b` only one."""
        choices = {}
        for kind, value, _ in (p for w in words for p in _choices_in(w.parts)):
            key, found = (self.key(value), self.lookup(value)) if kind == "var" else (value, self.default(value))
            if len(found) > 1:
                choices[key] = found
        rounds, saved = [()], self.fixed
        for found in choices.values():
            rounds = [(*r, v) for r in rounds for v in found] if len(rounds) * len(found) <= _MAX_WORDS else []
        self.turns += len(rounds) * (1 + sum(map(len, args)) // _MAX_PATH)
        many = not rounds or self.turns > _MAX_TURNS
        if many or not choices or self.lists.intersection(choices):
            yield args   # `cp "${files[@]}" x/`: all at once
        for values in [(_UNKNOWN,) * len(choices)] if many else rounds if choices else ():
            self.fixed = {**saved, **dict(zip(choices, values))}
            yield [v for w in words for v in self.values(w)]
        self.fixed = saved

    def program(self, prog, args, texts=(), piped=False, env=()):
        """Classify one command. True when it may write a LaTeX file."""
        script = self.script(self.started) if self.scripts and re.search(r"[/\\]", self.started) else []
        if script:   # `cat > fix.sh <<EOF ...; chmod +x fix.sh; ./fix.sh`
            first, path, self.started = script[0].partition("\n")[0], self.started, ""
            shell = first[:2] != "#!" or _SHELLS.intersection(re.split(r"[\s/]+", first))
            return self.program("sh" if shell else "python", [path, *args], texts, piped, env)
        if re.search(r"[/\\]", self.started) and prog not in self.HANDLERS and prog not in _READ_ONLY_PROGRAMS and (
                not _INTERPRETER_RE.fullmatch(prog)) and self.on_disk(self.started):
            path, self.started = self.started, ""
            if self.is_shell(path):
                self.name(args)
                wrote = self.shell_script(path, args=args)
                if not self.mentions:
                    return wrote
            elif _LATEX_MENTION_RE.search(self.with_sources(path)) or _may_change_folders(self.with_sources(path)):
                return self.unknown("python", [path, *args, *env], texts)
        if prog == "printf" and args[:1] == ["-v"] and args[1:]:
            self.declare(prog, args, texts, piped)
        if prog in self.HANDLERS:
            return bool(self.HANDLERS[prog](self, prog, args, texts, piped))
        if prog in _READ_ONLY_PROGRAMS or args and all(a in ("--version", "--help") for a in args):
            return self.reads(prog, args, piped)
        if prog in _ONLY_READS:
            valued, only_reads = _ONLY_READS[prog]
            names, options = _operands(args, valued)
            if _UNKNOWN not in "".join(o for o, _ in options) and only_reads(names, dict(options)):
                return self.reads(prog, args, piped)
        if prog in self.defined and not self.vague and len(self.leans) < 100 and all(
                self.vars.get(name) == value for name, value in self.leans.items()):
            return self.reads(prog, args, piped)   # `log() { echo "$*"; }; log start`
        return self.unknown(prog, [*args, *env], texts)

    def strip_keywords(self, words):
        for i, word in enumerate(words):
            text = word.literal
            if self.ps:
                text = (text or "").lower()
                self.ps_loop = self.ps_loop or text in ("foreach", "for", "while", "do", "foreach-object", "%")
                if text not in _PS_KEYWORDS and not (text == "foreach" and words[i + 1:]):
                    return words[i:]
            elif text not in _KEYWORDS:
                return words[i:]
            elif text in ("for", "select"):
                self.block += 1
                self.loop(words[i + 1:])
                return []
            elif text == "function":
                self.defined.update((w.literal or "").lower() for w in words[i + 1:i + 2])
                self.functions |= self.defined
                return self.strip_keywords(words[i + 2:])
            elif text == "time" and words[i + 1:] and words[i + 1].literal == "-p":
                return self.strip_keywords(words[i + 2:])
            else:
                self.block += (text in ("if", "while", "until")) - (text in ("fi", "done"))
        return []

    def loop(self, words):
        """`for NAME in WORDS`: NAME takes every value in turn."""
        if not words or not words[0].literal:
            return   # for ((i = 0; ...))
        values = [_UNKNOWN]
        if len(words) > 1 and words[1].literal == "in":
            values = []
            for value in (v for w in words[2:] for v in self.values(w)):
                if _is_pattern(value):
                    values += self.hits(value)
                else:
                    values.append(_plain(value))
                    self.name([value])
        self.set(words[0].literal, values)

    def hits(self, value):
        """The names that a wildcard in a list stands for: `for f in *.tex`, `F=(*.tex)`."""
        values = []
        for folder in self.dirs:
            found, known = self.glob(value, [folder], names=True)
            values += found + ([] if known else [_UNKNOWN])
            if self.may_fill(value):   # `python3 gen.py; for f in out/*; do cp $f PROJ; done`
                self.filled.update((p, value) for f in found for p in self.places(f, [folder]))
        return values

    # variables

    def assignment(self, word):
        first = word.parts[0] if word.parts else ("", "", False)
        return first[0] == "text" and _ASSIGN_RE.match(first[1])

    def assign(self, word):
        """Handle NAME=VALUE; returns the values, which name files too."""
        m = self.assignment(word)
        rest = _Word()
        rest.parts = [("text", word.parts[0][1][m.end():], False), *word.parts[1:]]
        if rest.parts[1:] and rest.parts[1][0] == "array":
            # `A=(a.tex b.tex)`, `M=([main]=a.tex)`
            values = [re.sub(r"^\[[^\]]{0,40}\]=", "", v) for w in rest.parts[1][1] for v in self.values(w)]
            self.lists.add(m.group(1))
        else:
            values = self.values(rest)
        # "${F[@]}" after `F=(*.tex)` is the names, not the wildcard.
        found = [n for v in values for n in (self.hits(v) if m.group(1) in self.lists and _is_pattern(v) and _ext_kind(v) != "other" else [_plain(v)])]
        self.set(m.group(1), found + ([_UNKNOWN] if m.group(2) else []))
        return values

    def ps_assign(self, segment, words):
        name, plain = segment.assign
        joined = _joined_path(words)
        if joined:
            words = [joined]
        is_value = words and self.is_expression(words[0], segment) and not segment.call
        values = [_plain(v) for w in words for v in self.values(w)] if is_value else [_UNKNOWN]
        self.set(name, values + ([] if plain else [_UNKNOWN]))
        if len(values) > 1:
            self.lists.add(name)
        self.hidden += 1   # the output goes into the variable
        self.simple(words, segment, False, True)
        self.hidden -= 1
        return []

    def set(self, name, values):
        if self.assigned[name] > 1:
            values = [*self.vars.get(name, []), *values]
        values = list(dict.fromkeys(values))
        self.fixed.pop(name, None)
        self.vars[name] = values if len(values) <= _MAX_WORDS else [_UNKNOWN]
        folders = [p for v in values for p in self.folder_of(v)]
        self.var_dirs.setdefault(name, []).extend(folders)
        for folder in folders:
            self.folder(folder)

    def key(self, name):
        return name.lower() if self.ps else name

    def lookup(self, name):
        """The values a variable may have."""
        key = self.key(name)
        self.used.add(key)
        if key in self.fixed:
            return [self.fixed[key]]
        if key in self.vars:
            # In a loop a later assignment can reach an earlier use.
            again = self.assigned[key] > 1 and (self.block > 0 or self.ps_loop)
            return self.vars[key] + ([_UNKNOWN] if again else [])
        if key.upper() == "PWD":
            return [str(d) for d in self.dirs] if self.sure else [_UNKNOWN]
        if self.ps:
            if key == "null":
                return [os.devnull]
            if not key.startswith("env:") and key != "home":
                return [_UNKNOWN]
            name = key.replace("env:", "").upper()
        value = _env_value(name)
        return [_UNKNOWN if value is None else value]

    def default(self, part):
        """The values of `${NAME:-text}`: those of NAME, and the text."""
        if part in self.fixed:
            return [self.fixed[part]]
        name, operator, parts = part
        word = _Word()
        word.parts = list(parts)
        found = [v for v in self.lookup(name) if v or operator[0] != ":"]
        found = list(dict.fromkeys([*found, *map(_plain, self.values(word))]))
        if operator[-1:] == "=":
            self.set(name, found)
        return found

    def fill(self, text):
        """The text of an unquoted heredoc with the variables set so far."""
        def value(m):
            name = m.group(1) or m.group(2)
            found = self.lookup(name) if name in self.vars else ()
            return found[0] if len(found) == 1 and _UNKNOWN not in found[0] else m.group()
        return _BASH_VAR_RE.sub(value, text)

    def values(self, word):
        """What a word stands for: one string per possible value, with quoted
        glob characters still marked (see _plain)."""
        choices = []
        for kind, value, quoted in word.parts:
            if kind == "text":
                choices.append([value])
            elif kind in ("var", "default"):
                table = _QUOTED if quoted and not self.ps else _BRACES
                found = [v.translate(table) for v in (self.lookup if kind == "var" else self.default)(value)]
                if len(word.parts) == 1 and not quoted and not self.ps:
                    # bash splits an unquoted variable at blanks, zsh does not
                    found = [w for v in found for w in ([v] if self.exists(v) else v.split() or [v])]
                choices.append(found)
            elif kind == "dirname":
                inner = _Word()
                inner.parts = list(value)
                choices.append([_UNKNOWN if _UNKNOWN in v or _LISTED in v else os.path.dirname(v.rstrip("/")) or
                                ("/" if v[:1] == "/" else ".") for v in self.values(inner)])
            elif kind == "list":
                words = []
                for parts in value[1:]:
                    inner = _Word()
                    inner.parts = list(parts)
                    words += self.values(inner)
                choices.append([_LISTED if self.unnamed and self.lists_other(value[0], words) else _UNKNOWN])
            elif kind == "top":
                roots = [self.repository(d) for d in self.dirs] if self.sure else [None]
                choices.append([str(r).translate(_QUOTED) if r and self.stat(r / ".git") else _UNKNOWN for r in roots])
            elif kind == "cd":
                inner = _Word()
                inner.parts = list(value)
                choices.append([_UNKNOWN if _UNKNOWN in v or not self.sure else str(self.plain_path(p)).translate(_QUOTED)
                                for v in self.values(inner) for p in self.places(v)])
            elif kind == "heredoc":
                choices.append([self.fill(value).translate(_QUOTED)])
            else:
                if kind == "sub" and value:   # `cp a "${F/x/y}"` may write next to $F
                    known = self.var_dirs.setdefault(self.key(value), [])
                    for folder in (d for v in self.lookup(value) for d in self.folder_of(os.path.dirname(v))):
                        known += [folder] * (folder not in known)
                choices.append([_UNKNOWN])
        size = 1
        for options in choices:
            size *= max(len(options), 1)
            if size > _MAX_WORDS:
                return [_UNKNOWN]
        found = ["".join(parts) for parts in itertools.product(*choices)]
        if self.ps or "{" not in "".join(found):
            return found
        expanded = [_braces(v) for v in found]
        if None in expanded or sum(map(len, expanded)) > _MAX_WORDS:
            return [_UNKNOWN]
        return [v for group in expanded for v in group]

    # files and folders

    def stat(self, path):
        """os.stat(), None for a missing file, False for a name that no file
        can have (too long, a NUL) or once the limit is used up."""
        key = str(path)
        if key not in self.stats:
            if len(self.stats) >= _MAX_STATS or len(key) > _MAX_PATH or (
                    max(map(len, re.split(r"[/\\]", key))) > _MAX_NAME):
                return False
            try:
                self.stats[key] = os.stat(key)
            except ValueError:
                self.stats[key] = False
            except OSError as e:
                self.stats[key] = False if e.errno in (errno.ENAMETOOLONG, errno.EINVAL) else None
        return self.stats[key]

    def is_dir(self, path):
        found = self.stat(path)
        return bool(found) and (found.st_mode & 0o170000) == 0o040000

    def exists(self, value):
        return _UNKNOWN not in value and any(self.stat(p) for p in self.places(value))

    def places(self, value, dirs=None):
        """The absolute paths a file name may stand for."""
        text = _plain(value)
        if not self.ps:
            text = _native_path(text, self.windows)
        text = _expand_user(text)
        return list(dict.fromkeys(d / text for d in (dirs or self.dirs)))

    def expand(self, value):
        """A word with a wildcard as the shell expands it: the names that match,
        or the word as it is when nothing does."""
        if not _is_pattern(value) or _UNKNOWN in value or self.exists(value):
            return [value]
        found = dict.fromkeys(hit for d in self.dirs for hit in self.glob(value, [d], names=True)[0])
        return [hit.translate(_QUOTED) for hit in found] or [value]

    def folder_of(self, value, places=()):
        """The existing folders a word names, up to its first part with a
        wildcard or with text that only the shell knows."""
        if len(value) > _MAX_PATH:
            return []
        if _UNKNOWN in value or _is_pattern(value) and not self.exists(value):
            value = re.match(r"(?:[^*?\[\0]*[/\\])?", value).group()
        return [p for p in self.places(value, [*self.dirs, *places]) if self.is_dir(p)] if value not in ("", ".", "./") else []

    @staticmethod
    def plain_path(path):
        return pathlib.Path(os.path.normpath(str(path)))

    def folder(self, path, may_write=False):
        path = self.plain_path(path)
        if path in self.folders or (len(self.folders) < _MAX_WORDS and self.is_dir(path)
                                    and str(path) != os.path.normpath(str(self.cwd))):
            self.folders[path] = self.folders.get(path, False) or may_write
            self.spots = self.spots or self.spots is not None and may_write

    def glob(self, value, dirs=None, names=False):
        """(matching LaTeX files, whether that is surely all of them). With
        `names`, every match as the shell would write it."""
        key = (value, tuple(dirs or self.dirs), names)
        if key not in self.globs:
            if len(value) > _MAX_PATH or len(self.globs) >= _MAX_GLOBS:
                return [], False
            self.globs[key] = self.matches(*key)
        self.matched += len(self.globs[key][0])   # `cp s/*.tex d1` again and again
        return self.globs[key] if self.matched <= _MAX_MATCHED else ([], False)

    def matches(self, value, dirs, names):
        parts = re.split(r"([/\\]+)" if self.ps else r"(/+)", value)
        known = "**" not in value and sum(map(_is_pattern, parts)) <= 3
        if not known and sum(map(_is_pattern, parts)) > 3:
            return [], False
        head, tail = "".join(parts[:-1]), parts[-1]
        pattern = "".join(glob.escape(_plain(c)) if c not in "*?[]" else c for c in tail)
        found = []
        for base in dirs:
            place = self.places(head, [base])[0] if head else base
            if not head or self.is_dir(place):   # `[ICML] Paper/*.tex`: a folder with brackets
                full = os.path.join(glob.escape(str(place)), pattern)
            else:
                full = "".join(glob.escape(_plain(c)) if c not in "*?[]" else c for c in head)
                full = os.path.join(glob.escape(str(base)), _expand_user(full), pattern)
            try:
                hits = sorted(itertools.islice(glob.iglob(full), _MAX_MATCHES + 1))
            except (OSError, ValueError, RecursionError, re.error):
                return [], False
            known = known and len(hits) <= _MAX_MATCHES
            found += hits[:_MAX_MATCHES]
        if names and not os.path.isabs(_expand_user(_plain(head))):
            # `*/` gives folders with the slash, and "${d}main.tex" counts on it.
            found = [os.path.relpath(hit, dirs[0]) + ("/" if hit.endswith(("/", os.sep)) else "") for hit in found]
        elif not names:
            found, hits = [pathlib.Path(hit) for hit in found if _is_latex_path(hit)], found
        # Without a match (None) the files may be made by the same command.
        return found, (bool(hits) or None) if known else False

    def locate(self, value, dirs=None):
        """(the LaTeX files a word stands for, whether that is all it can be).
        ([], True) is a word that cannot name a LaTeX file."""
        kind = _ext_kind(value)
        if kind not in ("latex", "open"):
            return [], True
        if _UNKNOWN in value or len(value) > _MAX_PATH:
            return [], False
        places = self.places(value, dirs)
        found = [p for p in places if self.stat(p)]
        if not found and _is_pattern(value):
            return self.glob(value, dirs)
        if kind == "open":
            return [], True
        if not found and re.search(r"[*?\[\]{}\"'|<>$]", re.split(r"[/\\]", _plain(value))[-1]):
            return [], False
        found = [p for p in places if self.stat(p) or (found and self.is_dir(p.parent))] or [
            p for p in places if self.stat(p) is not False]
        return found, bool(found) and (self.sure or pathlib.Path(_plain(value)).is_absolute())

    def variants(self, value):
        """A word and the part of it that can be a file name: `--out=a.tex`,
        `TEX=a.tex`, `-oa.tex`, `HEAD:a.tex`, `https://x.org/a.tex`."""
        yield value
        if "://" in value:
            yield re.split(r"[/\\]", value)[-1]
        elif len(value) <= _MAX_PATH:
            if "=" in value:
                yield value.rpartition("=")[2]
            elif value.startswith("-") and not value.startswith("--"):
                yield value[2:]
            if ":" in value:
                yield value.rpartition(":")[2]

    def named(self, value, dirs=None):
        """locate() for a word that may hold more than the file name."""
        *more, last = [value for value in self.variants(value)]
        for v in more:
            found, known = self.locate(v, dirs)
            if any(self.stat(p) for p in found):
                return found, known
        return self.locate(last, dirs)

    def name(self, values):
        """Record LaTeX files and folders that a command mentions."""
        for value in values:
            found, _ = self.named(value)
            for path in found:
                if self.stat(path) or not re.search(r"\s", _plain(value)):
                    self.add(path)
                    self.itself.update([path] * (not self.reading))
            for part in self.variants(value):
                for folder in self.folder_of(part) if part[:1] != "-" else ():
                    self.folder(folder)
                    self.listed.add(folder)

    def add(self, path):
        if path in self.paths or len(self.paths) < _MAX_MATCHES * 3:
            self.paths[path] = None
            if self.reading:
                self.derived.add(path)
        else:
            self.whole = self.anywhere = True

    # reads

    def reads(self, prog, args, piped=False):
        self.name(args if prog not in ("echo", "printf") else [
            a for a in args if _ext_kind(a) == "latex" or "/" in a])
        operands, options = _operands(args, "ABCmefgtT" if prog in _GREPS else "")
        recursive = any(o in ("-r", "-R", "--recursive", "--dereference-recursive") for o, _ in options)
        wild = any(_is_pattern(a) and _ext_kind(a) == "open" and not self.exists(a) for a in operands)
        if prog in _COMPILERS or (prog in _GREPS and recursive) or (prog in _PRINTERS | _GREPS and wild):
            self.searches = True
        elif prog in ("rg", "ag", "ack") and (len(operands) > 1 or not piped):
            self.searches = True
        return False

    def printed(self, prog, args):
        """LaTeX files whose text the command prints."""
        if prog in _GREPS:
            operands, options = _operands(args, "ABCmefgtTdD", ("--regexp", "--file", "--glob"))
            given = {o for o, _ in options}
            if given & {"-c", "-l", "-L", "-q", "--count", "--quiet", "--files-with-matches",
                        "--files-without-match"}:
                return []
            operands = operands if given & {"-e", "-f", "--regexp", "--file"} else operands[1:]
        elif prog == "sed":
            operands = _sed_parts(args)[1]
        elif prog in _PRINTERS:
            operands = [a for a in args if not a.startswith("-")]
        else:
            return []
        found = [p for a in operands for p in self.locate(a)[0]]
        return found if len(self.dirs) == 1 and self.sure else [
            p for p in found if any(pathlib.Path(_expand_user(_plain(a))) == p for a in operands)]

    # writes

    def mark(self, how, paths, known, places=None, placed=False, scripted=()):
        """Record a write to `paths`: how is "edit", "lines" (an edit by line
        number), "delete" or "replace"; `known` is False when it may write other
        LaTeX files as well: in the folders `places`, or anywhere (None). `placed`:
        its text names the folders, but that these are all is not sure.
        `scripted`: the paths that only a script names."""
        if not (paths or self.touches(places)):
            return False
        self.writes = self.vague = True
        self.edits_only = self.edits_only and how not in ("replace", "lines")
        self.by_line = self.by_line and how != "replace"
        if not self.reading:
            self.direct.update(p for p in paths if p not in scripted)
        for path in paths:
            self.add(path)
            if not self.made_folder and not self.is_dir(path.parent):
                known = False   # nothing can be written there: we misread it
        if not known or not paths:
            self.whole = True
            self.unseen = self.unseen or not self.mentions
            self.anywhere = self.anywhere or places is None or not self.sure
            self.blind = self.blind or not self.sure or places is None and not placed
            self.areas += places or []
            for place in places or ():
                self.folder(place if self.is_dir(place) else place.parent, True)
        self.guessed = self.guessed or not (known or self.sure)
        if how == "delete":
            self.deleted += paths
        else:
            self.kept += paths
            self.may_restore = self.may_restore or not known or not paths
        for folder in self.dirs + [d for name in self.used for d in self.var_dirs.get(name, [])]:
            self.folder(folder, True)
        return True

    def touches(self, folders=()):
        """Whether a write without a known target can be one to a LaTeX file. A
        command that mentions none (`npm test`, `cp -r new/ PROJ`) counts only
        where something says so: a word, or LaTeX files in the folder it changes."""
        if self.mentions or self.hint:
            return True
        home = self.plain_path(_expand_user("~"))   # `"$DIR/x"` with an unset DIR is not a write to all of the disk
        return any(self.is_dir(f) and self.has_latex(f) for f in map(self.plain_path, folders or ())
                   if f not in (home, *home.parents))

    def replaces(self, values):
        """`grep -rl a . | xargs sed -i s/a/b/`: files that only the shell knows."""
        if any(_UNKNOWN in v for v in values) and not self.others:
            self.hint = self.touches(self.dirs if self.within is None else self.within)

    def wrote(self, how, values):
        """Record a write to the files in `values`. False (and nothing is
        recorded) when none of them can be a LaTeX file."""
        found, known = [], True
        for value in values:
            paths, sure = self.locate(value)
            found, known = found + paths, known and sure
            if not sure:
                self.lost(value)
        return self.mark(how, found, known) if found or not known else False

    def lost(self, value):
        """A target that the text does not show: `"DIR/$name.tex"`."""
        self.guessed = self.guessed or _UNKNOWN in value
        for folder in self.folder_of(value):
            self.folder(folder, True)
            self.hint = self.hint or _UNKNOWN in value and self.touches([folder])   # `cp "$f" "PROJ/tables/$name"`

    def redirect(self, op, word):
        values = self.values(word)
        if op == ">":   # zsh `>!main.tex`
            values += [v[1:] for v in values if v[:1] == "!"]
        if op[0] != ">" and op != "<>":
            if op != "<<<":
                self.name(values)
            return False
        for value in values:   # `cat > out/a.tex <<EOF`, then `cp -r out PROJ`
            self.changed |= {None} if _UNKNOWN in value else set(map(self.plain_path, self.places(value)))
        hint, self.hint = self.hint, any(_ext_kind(v) == "latex" for v in values)
        wrote = self.wrote("edit" if op.startswith(">>") else "replace", values)
        self.hint = hint
        return wrote

    def is_expression(self, word, segment):
        """PowerShell: `$x.Length`, `'text'`, `(...) -replace ...`, but not
        `& "C:/tex/pdflatex.exe" ...`, which runs a program."""
        return segment.before != "&" and not re.match(r"[A-Za-z_.~/\\%?]", word.literal or "")

    def unwrap(self, args):
        """Look through `sudo`, `timeout 60`, `xargs` ...: (program, its
        arguments, whether more operands come from standard input)."""
        fed = False
        while args:
            if not args[0]:   # an empty variable
                args = args[1:]
                continue
            prog = _program_name(args[0])
            if prog not in _WRAPPERS:
                self.started = args[0]
                return prog, args[1:], fed
            rest = args[1:]
            replace = None
            while rest and (rest[0].startswith("-") or "=" in rest[0] and prog in ("env", "sudo")):
                option, rest = rest[0], rest[1:]
                m = _ASSIGN_RE.match(option)
                if m:   # env P=dir sh -c '... "$P/main.tex"'
                    self.set(m.group(1), [_plain(option[m.end():])])
                if prog == "command" and option[1:2] in ("v", "V"):
                    return ":", rest, fed
                if option[:2] in ("-I", "-J") and prog in ("xargs", "gxargs"):
                    replace = option[2:] or (rest[0] if rest else None)
                if len(option) == 2 and option[1] in _WRAPPERS[prog]:
                    rest = rest[1:]
            if prog in ("timeout", "gtimeout"):
                rest = rest[1:]
            if prog in ("xargs", "gxargs"):
                fed = True
                rest = rest or ["echo"]
                if replace:
                    rest = [_plain(a).replace(_plain(replace), _UNKNOWN) for a in rest]
                else:
                    rest = [*rest, _UNKNOWN]
            args = rest
        return ":", [], fed

    def unknown(self, prog, args, texts):
        """Any other program. It may rewrite every LaTeX file it names. A
        script may write files it does not name, so a name that does not
        exist, or no name at all, leaves the target unknown."""
        script = bool(_INTERPRETER_RE.fullmatch(prog))
        self.guessed = self.guessed or any(_UNKNOWN in a for a in args)
        self.used |= self.exported
        own = self.written_script(args)
        texts = [*texts, *own]
        stored, places = ("", ()) if own else self.stored_script(prog, args, texts)
        if stored:
            self.hint = self.hint or bool(_LATEX_MENTION_RE.search(stored))
            texts.append(stored)
        inline = bool(texts)
        found, folders = [], [d for name in sorted(self.exported) for d in self.var_dirs.get(name, [])]
        elsewhere = []   # the folders it is told to write into
        for i, arg in enumerate(args):
            option = args[i - 1] if i and arg[:1] != "-" else arg.partition("=")[0]
            into = prog in self.functions or bool(_OUTPUT_DIR_RE.fullmatch(option[:_MAX_WORDS]))
            parts = [p for v in self.variants(arg) for p in (v, _BEFORE_COLON_RE.match(v).group())]   # DIR:/work
            for folder in (f for part in dict.fromkeys(parts) for f in self.folder_of(part)):
                folders.append(folder)
                self.folder(folder, into)
                elsewhere += [folder] * into
        dirs = list(dict.fromkeys([*self.dirs, *folders]))
        here = [d for a in args if _plain(a) in (".", "./") for d in self.dirs]
        landing, others = list(dict.fromkeys(map(self.plain_path, [*here, *folders]))), []
        known = len(landing) <= _MAX_DIRS
        for arg in args:
            text = _plain(arg)
            is_code = re.search(r"[\n'\";(]", text) and not self.exists(arg)
            if is_code or re.search(r"[\s,]", text):
                texts.append(text)
                inline = inline or bool(is_code)
            if is_code:
                continue
            paths, sure = self.named(arg, dirs)
            there = [p for p in paths if self.stat(p)]
            if not there:
                self.new_file(paths)
            if paths and not there and (script or elsewhere or re.search(r"\s", text)):
                sure, paths = False, []
            elif paths and elsewhere and not any(map(self.stat, self.named(arg, elsewhere)[0])):
                sure = False
            found += there or paths[:len(self.dirs)]
            known = known and sure
            # `export.py out/tab.tex DIR` may write DIR/tab.tex, and other files there.
            above = {p for place in self.places(arg) for p in self.plain_path(place).parents} if paths else ()
            for folder in landing[:_MAX_DIRS] if paths else ():
                if folder not in above and not self.stat(folder / text):
                    name = re.split(r"[/\\:=]", text)[-1]
                    found += [folder / name] * (_is_latex_path(name) and not _is_pattern(arg))
                    others += [folder] * self.has_latex(folder)
        given = [_plain(a) for a in args if _is_latex_path(a) and len(a) <= _MAX_PATH]
        exact = known and not _found(_CODE_BUILDS_RE, stored)   # as far as the arguments and the script say
        if stored and self.mentions:   # its text can add files, but does not say that there are no others
            known = known and bool(found)
        own_names, scripted = set(found), set()
        for text in texts:
            before = {f for f, may_write in self.folders.items() if may_write}
            if text is stored:   # what a script seems to write, too; code in the command names it itself
                paths, sure = self.code(text, [*dirs, *places], given, places)
                paths = [*paths, *self.beside.get(text, ())]
            else:
                paths, sure = self.code(text, dirs, given)
                self.builds = self.builds or inline and not sure and any(
                    _CODE_HOLE_RE.search(m.group()) for m in _CODE_NAME_RE.finditer(text))
            found, known, exact = found + paths, known and sure, exact and sure
            self.derived.update(paths if text is stored else ())
            scripted.update(paths if text is stored else ())
            if (text is stored or text in own) and _found(_CODE_STDIN_RE, text):
                known = exact = False   # `ls *.tex | python3 fix.py`
                self.bulk = True
            if not (self.mentions or self.hint) and (text is stored or _may_change_folders(text)):
                self.hint = self.touches([f for f, may_write in self.folders.items() if may_write and f not in before])
        if inline:
            for folder in folders:
                self.folder(folder, True)
        known = known and bool(found)
        self.unseen = self.unseen or bool(stored) and not (exact and found)
        if not own:
            found += [p for text in self.mentioned_scripts(prog, [*args, *texts]) for p in self.code(text, dirs)[0]]
        if others:
            self.mark("replace", [], False, list(dict.fromkeys(others)))
        self.roams = self.roams or not (known or stored in self.placed or self.to_latex) and bool(_LATEX_MENTION_RE.search(stored))
        return self.mark("replace", list(dict.fromkeys(found)), known, placed=stored in self.placed, scripted=scripted - own_names)

    def save_script(self, files, texts, append=False):
        for path in (p for f in files if not _is_latex_path(f) for p in self.places(f)) if any(texts) else ():
            known = self.scripts.setdefault(path, [])
            if append and known or len(known) >= _MAX_DIRS:
                more = "\n".join(["", *texts])   # `cat "$a" >> "$b"`, over and over, can double both
                known[:] = [old + more * (len(old) + len(more) <= _MAX_SCRIPT // 5) for old in known]
            else:
                known += [t for t in texts if t not in known and len(t) <= _MAX_SCRIPT]

    def script(self, value):
        """What this command wrote into the file `value`: every text it may hold."""
        return [t for p in self.places(value) for t in self.scripts.get(p, [])] if self.scripts else []

    def new_file(self, paths):
        """A script may write these files, which are not there: that is a write
        to their folder, for Overleaf can have a file that is not here yet."""
        for path in paths:
            self.folder(path.parent, True)

    def written_script(self, args):
        """The text of the script an interpreter runs, if this command wrote it."""
        for arg in args if self.scripts else ():
            text = self.script(arg)
            if text or (arg[:1] != "-" and self.exists(arg)):
                return text
        return []

    # scripts that are on the disk already

    def on_disk(self, value):
        """The text of the script file `value`, "" for anything else."""
        for path in self.places(value) if _UNKNOWN not in value else ():
            found = self.stat(path)
            if found and (found.st_mode & 0o170000) == 0o100000 and not _is_latex_path(path):
                return self.file_text(self.plain_path(path), found.st_size)
        return ""

    def file_text(self, path, size):
        notebook = path.suffix.lower() == ".ipynb"
        if path not in self.files:
            self.files[path] = ""
            if size <= _MAX_SCRIPT * (10 if notebook else 1) and (len(self.files) <= _MAX_SCRIPTS or (
                    len(self.files) <= 5 * _MAX_SCRIPTS and sum(map(len, self.files.values())) <= _MAX_SCRIPT)):
                try:
                    data = path.read_bytes()
                    self.files[path] = _notebook_code(data) if notebook else (
                        "" if b"\0" in data[:4096] else data.decode("utf-8", "replace"))
                except Exception:
                    pass   # no right to read it, it is gone, or it is no notebook
        return self.files[path]

    def listing(self, folder):
        """The names in a folder, in small letters."""
        if folder not in self.entries:
            try:
                self.entries[folder] = {n.lower() for n in os.listdir(folder)}
            except (OSError, ValueError):
                self.entries[folder] = set()
        return self.entries[folder]

    def with_sources(self, value, text=None):
        """The text of a script and of the files that it imports or names, next to
        it or to the file that names them: `from config import PAPER`, `source("paths.R")`."""
        key = ("sources", value, *self.dirs)
        if text is None and key in self.known:
            return self.known[key]
        texts = [self.on_disk(value) if text is None else text]
        first = [f for p in self.places(value) if value for f in self.plain_path(p).parents[:2]]
        homes, seen = [()], set()
        for code, home in zip(texts, homes, strict=False):   # both grow
            folders = list(dict.fromkeys([*home, *first, *self.dirs, *(d / "src" for d in self.dirs)]))
            for name, module in _source_names(code):
                start = re.split(r"[/\\]", name)[0].lower()
                for folder in folders:
                    if start not in ("", ".", "..", "~") and ":" not in start and start not in self.listing(folder):
                        continue
                    path = self.plain_path(folder / _expand_user(name))
                    # Half of the lookups are for what the command itself names.
                    if path in seen or len(texts) >= 5 * _MAX_SCRIPTS or len(self.stats) > _MAX_STATS // 2:
                        continue
                    seen.add(path)
                    found = self.stat(path)
                    if found and (found.st_mode & 0o170000) == 0o100000:
                        # A module that was not read may write: `importlib` keeps _only_looks from trusting it.
                        texts.append(self.file_text(path, found.st_size) or "# importlib" * bool(module and found.st_size))
                        homes.append(tuple(path.parents[:2]))
                        self.local.add(module)
        text, whole = "\n".join(filter(None, texts)), text is None
        if whole:
            self.known[key] = text
        return text

    def is_shell(self, value):
        """Whether a file that is started by its name is a shell script."""
        text = self.on_disk(value)
        first = text.partition("\n")[0]
        return bool(text) and (first[:2] != "#!" or bool(_SHELLS.intersection(re.split(r"[\s/]+", first))))

    def shell_script(self, value, stays=False, args=()):
        """Walk through a shell script that is there. Each of its commands counts
        only if it touches a LaTeX file, whatever the others mention."""
        text, kind = self.on_disk(value), _plain(value)[-4:].lower()
        path = str(self.plain_path(next(filter(self.stat, self.places(value)), value)))
        given = {"BASH_SOURCE": [path], "psscriptroot": [os.path.dirname(path)], **({} if stays else {"0": [path]})}
        if kind in (".bat", ".cmd"):
            text = _batch_as_ps(text, os.path.dirname(path))
        # In a function, or after `shift`, "$1" is something else.
        given.update((str(i), [_plain(a), _UNKNOWN]) for i, a in enumerate(args[:9], 1))
        saved = {name: self.vars.get(name) for name in given}
        self.vars.update(given)
        named, self.mentions = self.mentions, False
        self.reading += 1
        wrote = bool(text) and self.nested(text, kind in (".ps1", ".bat", ".cmd"), stays)
        self.reading -= 1
        self.mentions = named
        self.vars.update(saved)
        for name in [n for n, v in saved.items() if v is None]:
            del self.vars[name]
        self.walked_script = bool(text) and not named
        return wrote

    def script_names(self, prog, args):
        """The scripts on the disk that a program is told to run."""
        runs = _INTERPRETER_RE.fullmatch(prog)
        if not runs and not _RUNNER_RE.fullmatch(prog) or {"--collect-only", "--co"} & set(args) or (
                prog == "snakemake" and any(re.match(r"-[A-Za-z]*n[A-Za-z]*$|--dry", a) for a in args)) or (
                # Jupyter shows a notebook, unless it is told to run it.
                "nbconvert" in args[:2] or prog == "jupyter" and args[:1] in (["lab"], ["notebook"], ["trust"])) and (
                not any("xecute" in a for a in args)):
            return None
        found, several = [], prog in ("jupyter", "quarto", "pytest")
        for before, arg in zip(["", *args], args, strict=False):
            if arg in _CHECKERS and not found and not before.startswith("--with"):
                return None
            names, every = [arg, *[arg + ".do"] * (before == "do")], False
            if runs and before == "-m":   # python3 -m scripts.export
                module = arg.replace(".", "/")
                bases = ["", "src/", *(a.rstrip("/") + "/" for a in args if a is not arg and self.folder_of(a))]   # PYTHONPATH=lib
                names = [f"{base}{module}{end}" for base in bases[:_MAX_DIRS] for end in (".py", "/__main__.py")]
            elif prog in ("matlab", "octave") and before in ("-batch", "-r", "--eval"):   # matlab -batch "make_tables"
                names, every = [w + ".m" * (w[-2:] != ".m") for w in re.findall(r"[\w./]+", _plain(arg))[:_MAX_WORDS]], True
            elif _is_pattern(arg):
                names, every = self.expand(arg), True
            anything = runs or before in ("-s", "--snakefile")
            some = [n for n in names if n[:1] != "-" and (anything or _SCRIPT_EXT_RE.search(n)) and self.on_disk(n)]
            some = some[:_MAX_WORDS if every else 1]
            ended = any(map(_SCRIPT_EXT_RE.search, some))
            if ended or not found:   # not the .env of `uv run --env-file .env python x.py`
                found += some
            if ended and not several:
                break
        if prog == "snakemake" and not found:
            found = [n for n in ("Snakefile", "snakefile", "workflow/Snakefile") if self.on_disk(n)][:1]
        return found

    def stored_script(self, prog, args, texts):
        """(the text of the script that a program runs, or of what the code given to
        it imports, if it can change LaTeX files; the folders it may start from)."""
        values = self.script_names(prog, args)
        if values is None:
            return "", ()
        key = ("script", self.mentions or self.hint, *values, *self.dirs)
        if values and key in self.known:
            return self.known[key]
        if values:
            text = "\n".join(map(self.with_sources, values))
            python = values[-1].lower().endswith((".py", ".ipynb"))
            if python:
                text = _CODE_ATTRIBUTE_RE.sub("", text)
            text = self.with_folders(text)
            if values[-1].lower().endswith(".do"):
                text = re.sub(r"`(\w+)'", r"{\1}", text)   # "/x/Paper/tables/`v'.tex"
        else:   # what the code given to it imports
            code = "\n".join([*texts, *(_plain(a) for a in args if re.search(r"[\s;(]", _plain(a)))])
            text = self.with_sources("", code)[len(code):] if _INTERPRETER_RE.fullmatch(prog) and code else ""
        places = []
        if not (_LATEX_MENTION_RE.search(text) or _may_change_folders(text)
                or (self.mentions or self.hint) and _CODE_ARGS_RE.search(text)):
            text = ""
        elif (values and (python or not _SCRIPT_EXT_RE.search(values[-1])) and values[-1][-6:].lower() != ".ipynb"
              and _only_looks(text, python, self.local)):
            self.searches, text = True, ""
        elif values:
            folders = [self.plain_path(self.places(v)[0]).parent for v in values]
            # A notebook runs in its own folder.
            if _CODE_ITSELF_RE.search(text) or re.search(r"\.(?:ipynb|[qr]md)$", values[-1], re.IGNORECASE):
                places = [*folders, *([p for f in folders for p in (f.parent, f.parent.parent)] if _CODE_ABOVE_RE.search(text) else [])]
        self.known[key] = text, list(dict.fromkeys(places))
        return self.known[key]

    def with_folders(self, text):
        """The text of a script with the folder in place of a variable that holds it:
        "$paper/tables/a.tex", f"{PAPER}/tables/a.tex", "`out'/a.tex"."""
        text = text.replace("\r\n", "\n")
        for _ in range(3 * (len(text) < 100_000)):   # `global tables "$paper/tables"`
            folders, old = {}, text
            for m in itertools.islice(_CODE_SET_RE.finditer(text), 20):
                folders.setdefault(m.group(1) or m.group(2), []).append(m.group(4).rstrip("/\\"))
            for name, values in folders.items():
                used = re.compile(rf"(?:[$#]?\{{{name}\}}|\${name}|`{name}')(?=/)")
                there = {v for v in values if v and self.folder_of(v.translate(_QUOTED))}
                # Nothing else may give it a value: not `PAPER = sys.argv[1]`, a loop or a parameter.
                if len(there) == 1 and used.search(text) and len(values) == len(re.findall(
                        rf"\b(?:gl(?:obal)?|loc(?:al)?|as)[ \t]+{name}\b|->[ \t]*{name}\b"
                        rf"|\b{name}\b[ \t]*(?:,[^=\n]{{0,200}})?(?:[-+*/|]?=(?!=)|<-|:)", text)) and not re.search(
                        rf"\bfor\w*[ \t(]+(?:\w+[ \t]*,[ \t(]*){{0,5}}{name}\b|\b(?:args|syntax|gettoken)\b[^\n]{{0,300}}\b{name}\b"
                        rf"|\b(?:def|function|lambda)\b(?:[^\n]{{0,300}}|[^()]{{0,80}}\([^)]{{0,600}})\b{name}\b", text):
                    text = used.sub(lambda _, v=min(there): v, text)
            if text == old:
                break
        return text

    def mentioned_scripts(self, prog, texts):
        """Texts it wrote into files that a program may read: `python3 -m fix`,
        `exec(open("fix.py").read())`, `make`."""
        words = {w for t in texts for w in _FILE_NAME_RE.findall(t)} if self.scripts else ()
        return [t for path, found in self.scripts.items() for t in found
                if path.name in words or path.stem in words or path.name.lower() == prog + "file"]

    def code(self, text, dirs, args=(), places=()):
        """The existing LaTeX files named in program text or in names fed to a
        program, and whether it names no other (`f"{name}.tex"`)."""
        key = (text, tuple(dirs), tuple(args), tuple(places), tuple(self.dirs))
        if key not in self.known:   # one script can run a hundred times
            self.spots = False
            self.known[key] = self.code_files(text, dirs, args, places)
            self.placed.update([text] if self.spots and not (_CODE_PUTS_RE.search(text) or _climbs(text)) else ())
        return self.known[key]

    def code_files(self, text, dirs, args, places):
        script = text
        self.turns += len(text) // _MAX_PATH
        if self.turns > _MAX_TURNS:
            return [], False
        included = _CODE_WRITES_RE.search(text) and (
            _CODE_INPUTS_RE.search(text) and _CODE_FINDS_RE.search(text) or _CODE_SEEKS_RE.search(text))
        text, modes = _CODE_MODE_RE.subn(r"\1", _MACRO_RE.sub(" ", text))
        more = included or _CODE_TEMPLATE_RE.search(text)   # it writes other files, too
        beside = []
        found, known, dirs = {}, not modes and not _CODE_LISTS_RE.search(text), list(dirs)
        strings = list(dict.fromkeys(m.group(2) for m in itertools.islice(_CODE_FOLDER_RE.finditer(text), 200)))
        strings += [m.group(1).strip() for m in itertools.islice(_CODE_BARE_RE.finditer(text), 200)]
        copies, asks = _CODE_COPIES_RE.search(text), _CODE_ARGS_RE.search(text)
        given = () if asks else set(map(self.plain_path, dirs))   # folders that it was only started with
        below = [m.group(1) for m in itertools.islice(_CODE_BELOW_RE.finditer(text), 200) if copies or "{" in m.group(2)]
        # `os.system("cp -R new/ tables/")`, f"cp -R {SRC}/. {ROOT}/tables/"
        commands = [s for s in strings if _CODE_COMMAND_RE.match(s)]
        for word in (w for command in commands for w in re.split(r"[\s;&|()]+", command)):
            if len(below) > _MAX_MATCHES:
                more = True
                break
            below += [_CODE_START_RE.sub("", word)] * (word[:1] not in ("-", ""))
        if copies:   # ROOT + "/tables"
            below += [s.lstrip("/") for s in strings if s[:1] == "/" and not self.is_dir(pathlib.Path(s))]
        above = [d.parent for d in self.dirs] if _CODE_PARENT_RE.search(text) else []   # `Path.cwd().parent`
        home = _expand_user("~") if _CODE_HOME_RE.search(text) else "~"
        if home != "~":
            plain, names = _CODE_PREFIX_RE.sub(r"\1", text), []
            # `join(home, "PROJ", "main.tex")`, but also `open(home + "/PROJ/main.tex", "w")`
            for code in dict.fromkeys((_CODE_JOIN_RE.sub("/", plain), plain)):
                names += [m.group(1) or m.group(2) for m in _CODE_NAME_RE.finditer(code)]
                names += [m.group(2) for m in itertools.islice(_CODE_FOLDER_RE.finditer(code), 200)]
                names += filter(_is_latex_path, _CODE_WORD_RE.findall(code))
            for path in (pathlib.Path(home) / n for n in dict.fromkeys(names) if "/" in n and n[:1] not in "/~"):
                if self.is_dir(path):
                    self.folder(path, True)
                    dirs.append(path)
                elif _is_latex_path(path) and self.stat(path):
                    found[path] = None
                elif _is_latex_path(path):
                    self.new_file([path])
            above.append(pathlib.Path(home))
        for folder in self.joined(above, strings)[len(above):]:   # `Path.home() / "Paper"`
            self.folder(folder, True)
            dirs.append(folder)
        into = []
        for name in strings:
            # `PROJ/*.tex` and f"PROJ/{name}.tex" name the folder PROJ.
            head = re.match(r"(?:[^*?\[{%$`]*[/\\])?", name).group() if re.search(r"[*?\[{%$`]", name) else ""
            folders = self.folder_of(name.translate(_QUOTED), places)   # HERE / "../paper/tables"
            into += folders
            for folder in folders or self.folder_of(head.translate(_QUOTED), places):
                self.folder(folder, True)
                dirs.append(folder)
        # `Path("PROJ") / "sections" / "intro.tex"` is not ./sections/intro.tex.
        starts = [d for d in dict.fromkeys(map(self.plain_path, dirs)) if d not in self.dirs]
        within = self.joined(starts, strings)
        for folder in within:   # PAPER / "tables" / f"{n}.tex"
            self.folder(folder, True)
        # Folders that it copies into. They say nothing about where other names are.
        filled = [f for word in dict.fromkeys(filter(None, below)) for f in self.folder_of(word.translate(_QUOTED))]
        filled += self.joined(starts, below)[len(starts):] if below else []
        for folder in filled:
            self.folder(folder, True)
        plain = list(map(self.plain_path, filled))
        if any(f in d.parents for f in plain for d in [*plain, *map(self.plain_path, [*into, *within])]):
            self.spots = None   # `cp -r out/. PAPER/` besides "PAPER/tables"
        dirs += within
        here = [d for d in self.dirs if d in into or {".", "./"}.intersection(strings)]
        named = {d: [d, *(p for p in within if d in p.parents)] for d in [*starts, *here] if d != d.parent}
        known = known and len(within) < 2 * _MAX_DIRS
        moves, landed = _CODE_COPY_RE.search(text), set()   # folders where we know what it writes
        names = dict.fromkeys((m.group(1) or m.group(2)).translate(_QUOTED) for m in _CODE_NAME_RE.finditer(text))
        self.bulk = self.bulk or bool(included or _CODE_LISTS_RE.search(text) or _CODE_ANY_RE.search(text))
        for name in names:
            if name[:1] == "/" and any(self.stat(d / name.lstrip("/")) for d in within):
                name = name.lstrip("/")   # root + "/main.tex"
            paths, sure = self.locate(name, dirs)
            there = [p for p in paths if self.stat(p)]
            found.update(dict.fromkeys(there))
            root = _CODE_ROOT_RE.match(_plain(name))
            # f"{PAPER}/numbers.tex" and f"tab_{n}.tex" besides f"{PAPER}/tables/{n}.tex"
            rest = "*".join(part.translate(_QUOTED) for part in _CODE_HOLE_RE.split(_plain(name)[root.end() if root else 0:]))
            if root or "*" in rest:
                beside += [p for p in self.locate(rest, dirs)[0] if self.stat(p)] if rest[:1] != "*" else []
            if not there and re.match(r"[/~]|[A-Za-z]:", name):
                self.new_file(paths)
            known = known and sure and bool(there)
            if known:
                hits = self.in_each(name, named, found)
                # `copy("/x/new.tex", "tables")` writes that file into tables. But
                # `open("main.tex")` does not explain what happens to ./tables.
                trees = [d for d in [*self.dirs, *starts] if any(d in p.parents for p in there)]
                landed.update(p.parent for p in hits if moves and not any(d in p.parent.parents for d in trees))
        words = [m.group().rstrip(":.!?") for m in _CODE_WORD_RE.finditer(text)]
        for word in dict.fromkeys([*words, *(args if asks else ())]):
            if _is_latex_path(word) and word not in names:
                there = [p for p in self.locate(word.translate(_QUOTED), dirs)[0] if self.stat(p)]
                found.update(dict.fromkeys(there))
                if known and there:
                    self.in_each(word, named, found)
        if not known:   # save(PAPER, "numbers", text)
            stems = [f"{s}.{e}" for s in strings for e in ("tex", "bib")]   # and "sections/intro"
            beside += [d / n for d in dict.fromkeys(dirs) for n in stems if n.split("/")[0].lower() in self.listing(d) and self.stat(d / n)]
        self.beside.setdefault(script, {}).update((p, None) for p in beside if p not in found)
        if known and found:   # a script that names no LaTeX file may write any
            folders = [*into, *(d for d in within if d not in given), *here, *filled]
            known = self.in_folders(folders, copies, landed, found)
        return list(found), known and not more

    def in_folders(self, folders, copies, landed, found):
        """Add to `found` the files that code may write in the folders it names
        without naming the files: `copytree("new", "tables")`, `open("tables/" +
        name, "w")`. False when a folder is too big to say."""
        home = self.plain_path(_expand_user("~"))   # "~" and "a/b".split("/") name no folder to look through
        folders = [f for f in dict.fromkeys(map(self.plain_path, folders)) if f not in (home, *home.parents)]
        named = landed | {parent for p in found if self.stat(p) for parent in p.parents}
        for folder in folders:
            if folder not in named and folder not in self.dirs:
                inside = self.latex_in(folder)
                if folder in self.crowded or inside is None and any(
                        folder in (d, *d.parents) or d in folder.parents for d in self.dirs):
                    return False
                found.update(dict.fromkeys(inside or ()))
        for source in folders if copies else ():
            if self.latex_in(source) is None and source in self.crowded:
                return False
            names = [p.relative_to(source) for p in self.latex_in(source) or ()]
            for folder in (f for f in folders if f != source):
                both = [folder / part / n for n in names for part in ("", source.name)]
                found.update(dict.fromkeys(p for p in both if self.stat(p) or self.is_dir(p.parent)))
                if len(found) > _MAX_MATCHES * 3:
                    return False
        return True

    def joined(self, folders, names):
        """`folders`, and those below them that code can put together from `names`."""
        found = list(folders)
        names = {n.strip("/").lower(): n.strip("/") for n in names if not re.match(r"~|[./]*$|[A-Za-z]:", n)}
        for place in found if names else ():
            if len(found) >= 2 * _MAX_DIRS:
                break
            for key in names.keys() if self.listing(place) else ():
                folder = place / names[key]
                if re.split(r"[/\\]", key)[0] in self.listing(place) and self.is_dir(folder) and folder not in found:
                    found.append(folder)
        return found

    def in_each(self, name, named, found):
        """Add to `found`, and return, the files that code may mean by `name` in the
        folders that it names, {folder: the places in it that it puts together}."""
        text = _expand_user(_plain(name))
        path = self.plain_path(text)
        rest = text[len(os.path.splitdrive(text)[0]):].lstrip("/\\")
        added = []
        for folder, places in named.items():
            choice = [d / n for n in dict.fromkeys((rest, path.name)) for d in places]
            hits = [p for p in choice if self.stat(p)]
            if not hits and not (path.is_absolute() and folder in path.parents):
                # `copy("new.tex", "PROJ")` writes a file that is not there yet,
                # and `join(PROJ, part, "a.tex")` one in a folder that we don't know.
                below = [] if any(folder in d.parents for d in self.dirs) else self.latex_in(folder) or []
                hits = [p for p in below if p.name.lower() == path.name.lower()]
                hits += [p for p in choice if self.is_dir(p.parent)]
            found.update(dict.fromkeys(hits))
            added += hits
        return added

    # programs that need a closer look: (self, program, args, texts, piped)

    def apply_patch(self, prog, args, texts, piped):
        patches = [t for t in [*map(_plain, args), *texts] if "*** Begin Patch" in t]
        return self.patch("\n".join(patches)) if patches else self.mark("replace", [], False)

    def patch(self, text):
        self.made_folder = True   # Codex makes missing folders
        wrote = False
        for header, name in (h for h in _patch_headers(text) if _is_latex_path(h[1])):
            how = {"Update File": "edit", "Delete File": "delete"}.get(header, "replace")
            paths = [d / _expand_user(name) for d in self.dirs]
            wrote = self.mark(how, [p for p in paths if self.stat(p) is not False], True)
        return wrote

    def cd(self, prog, args, texts, piped):
        names = [n for a in args if a == "-" or not a.startswith("-") for n in self.expand(a)]
        if prog in ("popd", "pop-location") or names[:1] == ["-"]:
            self.dirs = list(self.visited)
            return False
        # More than one name: `for d in A B; do cd "$d" && ...`.
        targets = [t for t in names or ["~"] if _UNKNOWN not in t and (not _is_pattern(t) or self.exists(t))]
        if len(targets) < len(names) or not targets:
            self.sure = False
            for folder in (f for t in names if t not in targets for f in self.folder_of(t)):
                self.folder(folder)
                self.listed.add(folder)
        if not targets:
            return False
        # `cd ..` drops the last part of the path, symlink or not.
        places = [pathlib.Path(os.path.normpath(str(p))) for t in targets for p in self.places(t)]
        there = [p for p in places if self.is_dir(p)]
        again = self.block and self.writes   # in a loop, an earlier write may run there next
        if again:
            self.whole = True
            self.areas += [*self.dirs, *there]
        for folder in there:
            self.folder(folder, bool(again))
        if there and self.steady and not self.block and not self.cases:
            self.dirs = there[:_MAX_DIRS]
            self.sure = (self.sure or len(targets) >= len(names) and all(
                pathlib.Path(_expand_user(_plain(t))).is_absolute() for t in targets)) and len(there) <= _MAX_DIRS
        elif there or self.made_folder:   # it may not run: both folders are possible
            places = [p for p in there or places if len(p.parts) < _MAX_WORDS]
            self.dirs = list(dict.fromkeys([*places, *self.dirs]))
            self.sure = self.sure and len(self.dirs) <= _MAX_DIRS
            self.dirs = self.dirs[:_MAX_DIRS]
        else:   # it fails, or something made the folder that we did not see
            self.sure = False
        self.visited = list(dict.fromkeys([*self.visited, *self.dirs]))[:_MAX_DIRS]
        return False

    def shell(self, prog, args, texts, piped):
        ps = prog in _PS_SHELLS
        given = []   # $0, $1 ... of `sh -c 'cp x "$1"' sh main.tex`
        if prog == "eval":
            scripts = [" ".join(args)]
        elif prog in ("source", "."):
            scripts = [t for a in args[:1] for t in self.script(a)]
            if args and not scripts and _PROFILE_RE.search(_plain(args[0])):
                if args[0].endswith(".env"):
                    self.shell_script(args[0], True)   # it can set the paper's folder
                return False
            wrote = bool(args) and not scripts and self.shell_script(args[0], True)
            if not scripts and not self.mentions:
                return wrote
        elif ps:
            at = [i for i, a in enumerate(args) if a.lower() in ("-c", "-command")]
            scripts = [" ".join(args[at[0] + 1:])] if at else []
            file = next((i for i, a in enumerate(args) if a.lower().endswith(".ps1") and self.on_disk(a)), None)
            if not at and file is not None:   # `pwsh -File build.ps1 ../paper`
                self.name(args[file + 1:])
                wrote = self.shell_script(args[file], args=args[file + 1:])
                if not self.mentions:
                    return wrote
        else:
            operands, options = _operands(args, "oO")
            command = any(o == "-c" for o, _ in options)
            from_input = not operands or any(o == "-s" for o, _ in options)
            scripts = operands[:1] if command else texts if from_input else self.script(operands[0])
            given = (operands if from_input else operands[1:]) if scripts else []
            if not scripts and not from_input and any(o == "-n" for o, _ in options) and not self.mentions:
                return False   # it only checks the script
            if not scripts and not from_input and self.on_disk(operands[0]):
                self.name(operands[1:])
                wrote = self.shell_script(operands[0], args=operands[1:])
                if not self.mentions:
                    return wrote
        if not scripts:
            return self.unknown("python", args, texts)
        self.name(given)
        here = prog in ("eval", "source", ".")
        wrote = any([self.nested(s, ps or here and self.ps, here) for s in scripts])
        return wrote and (self.wrote("replace", given) or wrote)

    def cmd(self, prog, args, texts, piped):
        """`cmd /c build.bat`, `cmd /c "python export.py"`"""
        at = next((i for i, a in enumerate(args) if re.fullmatch(r"/{1,2}[ck]", a, re.IGNORECASE)), None)
        if at is None or not args[at + 1:]:
            return self.unknown(prog, args, texts) if self.mentions else False
        return self.nested(_batch_as_ps(" ".join(args[at + 1:]), "."), True) or self.mentions and self.unknown(prog, args, texts)

    def windows_copy(self, prog, args, texts, piped):
        """robocopy FROM TO [FILES], xcopy FROM TO: what is in FROM goes into TO."""
        names = [a for a in args if not re.match(r"(?://?[A-Za-z]{1,8}(?::\S*)?|-\S*)$", a) or self.exists(a)]
        if len(names) < 2:
            return self.unknown(prog, args, texts) if self.mentions else False
        source, target, files = names[0], names[1], names[2:] if prog == "robocopy" else []
        given = {a.strip("/").upper() for a in args if a not in names}
        moved = bool(given & {"MOV", "MOVE"})
        if moved or given & {"MIR", "PURGE"} or given & {"S", "E"} and any(_ext_kind(f) != "other" for f in files):
            # It also deletes files, or finds them in the folders below FROM.
            self.name(names[:2])
            return self.mark("replace", [], False, None if any(_UNKNOWN in n for n in names) else [
                p for n in names[not moved:2] for p in self.places(n)])
        inside = any(map(self.is_dir, self.places(source)))
        sources = [f"{source}/{f}" for f in files or ["*"]] if inside else [source]
        ps, self.ps = self.ps, True
        wrote = self.copy("copy-item", ["-Recurse", *sources, target], texts, False)
        self.ps = ps
        return wrote

    def expand_archive(self, prog, args, texts, piped):
        into = [b for a, b in zip(args, args[1:], strict=False) if re.fullmatch(r"-d\w*", a, re.IGNORECASE)]
        into = into or _ps_operands(args)[1][0 if any(a[:2].lower() in ("-p", "-l") for a in args) else 1:][:1]
        self.name(args)
        for value in into:
            self.lost(value)
        return self.mark("replace", [], False, None if any(_UNKNOWN in v for v in into) else [
            p for v in into for p in self.places(v)] or self.dirs)

    def trap(self, prog, args, texts, piped):
        return args[:1] not in ([], ["-"]) and self.nested(args[0])

    def find(self, prog, args, texts, piped):
        args = [a for a in args if a not in ("-L", "-H", "-P")]
        i = next((i for i, a in enumerate(args) if a[:1] in ("-", "(", "!")), len(args))
        roots, wrote = args[:i], False
        self.name(roots)
        start = i
        while i < len(args):
            action, i = args[i], i + 1
            if action in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((j for j in range(i, len(args)) if args[j] in (";", "+")), len(args))
                other = self.finds_other(args[start:i - 1])
                command = [other if other and _plain(a) == "{}" else _plain(a).replace("{}", _UNKNOWN) for a in args[i:end]]
                self.nesting += 1
                self.within = [p for r in roots or ["."] for v in self.expand(r) for p in self.places(v)]
                self.hint = self.hint or not other and self.touches(self.within)
                wrote |= (self.program(*self.unwrap(command)[:2]) if self.nesting < _MAX_NESTING
                          else self.mark("replace", [], False))
                self.nesting, self.within = self.nesting - 1, None
                i = end + 1
            elif action == "-delete" and not self.finds_other(args[start:i - 1]) and not (
                    ("-type", "d") in zip(args[start:i - 1], args[start + 1:i - 1], strict=False)
                    and not {"-o", "-or", "!", "-not", ","} & set(args)):
                found = self.find_named(roots, args)
                if not self.mentions and args[start:i - 1] in ([], ["-type", "f"]):   # `find old -delete`, like `rm -r old`
                    inside = [] if any(_UNKNOWN in r for r in roots) else [
                        self.latex_in(p) for r in roots or ["."] for v in self.expand(r) for p in self.places(v)]
                    found = found or [p for some in inside for p in some or ()] * (None not in inside)
                wrote |= self.mark("delete", found, bool(found), None if any(_UNKNOWN in r for r in roots) else [
                    p for r in roots or ["."] for v in self.expand(r) for p in self.places(v)])
            elif action in ("-fprint", "-fprint0", "-fls", "-fprintf"):
                wrote |= self.wrote("replace", args[i:i + 1])
        for folder in (d for r in roots for d in self.folder_of(r)):
            self.folder(folder, bool(wrote))
        return wrote

    def fd(self, prog, args, texts, piped):
        """fd only reads, unless the command behind -x writes."""
        at = next((i for i, a in enumerate(args) if a in _FD_RUNS), len(args))
        wrote = bool(_FD_RUNS.intersection(o for o, _ in _operands(args[:at], "dEteoSjc")[1]))   # `-Hx rm`
        if args[at + 1:]:
            command = [re.sub(r"\{(?:/?\.?|//)\}", _UNKNOWN, _plain(a)) for a in args[at + 1:]]
            self.nesting += 1
            wrote |= self.nesting >= _MAX_NESTING or self.program(*self.unwrap([*command, _UNKNOWN])[:2])
            self.nesting -= 1
        return self.unknown(prog, args, texts) if wrote else self.reads(prog, args[:at], piped)

    def finds_other(self, tests):
        """A name such as `x.aux` when the tests of `find` let no LaTeX file
        through (`\\( -name '*.aux' -o -name '*.log' \\)`), else None."""
        if len(tests) > _MAX_STATS or {"!", "-not", ",", "-exec", "-execdir", "-ok", "-okdir"} & set(tests):
            return None
        groups = [[]]   # a file passes all the tests of one group, or more
        for test, name in zip(tests, [*tests[1:], ""]):
            if test in ("-o", "-or"):
                groups.append([])
            elif test in ("-name", "-iname"):
                groups[-1].append(_plain(name))
        other = [next((n for n in names if _ext_kind(n) not in ("latex", "open")), None) for names in groups]
        return re.sub(r"[^\w.]", "x", other[0]) if all(other) else None

    def lists_other(self, prog, args):
        """Whether a program lists files among which there is surely no LaTeX file:
        `git ls-files '*.py'`, `grep -rl foo code`."""
        plain = [_plain(a) for a in args if a[:1] != "-"]

        def without_latex(roots):
            return bool(roots) and all(_UNKNOWN not in r and self.exists(r) and not _is_latex_path(r) for r in roots) and (
                not self.touches([p for r in roots for p in self.places(r) if self.is_dir(p)]))
        if prog == "find":
            other = self.finds_other(args)
            if other and "d" not in args and ("f" in args or _ext_kind(other) == "other"):
                return True   # but `-name tables` can be a folder with LaTeX files in it
            roots = list(itertools.takewhile(lambda a: a[:1] not in ("-", "(", "!"), args)) or ["."]
            return without_latex([v for r in roots for v in self.expand(r)])
        if prog == "git":   # not `git ls-files ':!*.pdf'` and `-x '*.pdf'`, which say what is left out
            names = plain[1:] if args[:1] == ["ls-files"] and not {"-x", "-X", "--exclude", "--exclude-from"} & set(args) and (
                not any(n[:1] == ":" for n in plain)) else []
        elif prog in _GREPS:
            operands, options = _operands(args, "ABCmefgtTdD")
            given = {o for o, _ in options}
            if not given & {"-l", "-L", "--files", "--files-with-matches", "--files-without-match"}:
                return False   # it prints lines: `grep -v '^#' list.txt`
            names = [_plain(a).partition("=")[2] for a in args if a.startswith("--include=")]
            names += ["x." + _plain(b) for a, b in zip(args, args[1:], strict=False) if a in ("-t", "--type")] if prog == "rg" and "-g" not in args else []
            if not names and not {"-e", "-f", "-g", "--regexp", "--file", "--glob", "--iglob"} & given:
                return without_latex(operands[0 if "--files" in given else 1:])   # after the pattern
        elif prog in ("fd", "fdfind"):
            names = ["x." + _plain(b) for a, b in zip(args, args[1:], strict=False) if a in ("-e", "--extension")]
        else:
            names = plain if prog == "ls" else []
        return bool(names) and all(_ext_kind(n) == "other" and not any(map(self.is_dir, self.places(n))) for n in names)

    def find_named(self, roots, args):
        """The files of `find ROOT -name old.tex`; [] for any other test."""
        names = [_plain(b) for a, b in zip(args, args[1:]) if a == "-name"]
        if len(names) != 1 or _is_pattern(names[0]) or {"!", "-not", "-o", "-or"} & set(args) or (
                any(_UNKNOWN in r for r in roots)):
            return []
        folders = [p for r in roots or ["."] for p in self.places(r)]
        return [p for d in folders for p in self.latex_in(d) or () if p.name == names[0]]

    def sed(self, prog, args, texts, piped):
        scripts, files, given = _sed_parts(args)
        self.name(files)
        code = _SED_BODY_RE.sub(   # `-e '/a/{n' -e 'd;}'`
            lambda m: m.group(1) + re.sub(r"\w", "x", m.group(3)) if m.group(1) else m.group(), "\n".join(scripts))
        after = _SED_NEXT_RE.search(code)
        by_line = bool(   # no scripts: they are in a file
            not scripts or _UNKNOWN in scripts or _SED_BY_LINE_RE.search(code) or _SED_RANGE_RE.search(code)
            or given & {"-n", "--quiet", "--silent"} or after and _SED_DROPS_RE.search(code, after.end())
            or given & {"-z", "--null-data"} and _SED_DROPS_RE.search(code))
        in_place = given & {"-i", "-I", "--in-place"}
        if in_place:
            self.replaces(files)
        if in_place and self.wrote("lines" if by_line else "edit", files):
            return True
        wrote = False
        for line in (line for s in scripts for line in s.split("\n")):
            # `w FILE` runs to the end of the line; `r FILE` only reads it.
            if (_ext_kind(line) == "latex" or line.endswith(_UNKNOWN)) and re.search("[wW]", line[:-4]):
                line = line[-_MAX_PATH:]
                names = [line[m.end():] for m in itertools.islice(re.finditer(r"[wW][ \t]*", line), _MAX_WORDS)]
                last = re.split(r"[wW][ \t]+", line)[-1]
                wrote |= self.wrote("replace", [next(filter(self.exists, names), last if last != line else _UNKNOWN)])
        return wrote

    def awk(self, prog, args, texts, piped):
        operands, options = _operands(args, "fFvie", ("--file", "--include", "--source"))
        given = dict(options)
        files = operands if "-f" in given or "--file" in given else operands[1:]
        self.name([*files, *(v for o, v in options if o == "-v" and v)])
        scripts = [v for o, v in options if o in ("-f", "--file") and v]
        code = _plain("\n".join([*operands[:1], *(v or "" for o, v in options if o in ("-e", "--source")),
                                 *(texts if {"-", "/dev/stdin"}.intersection(scripts) else ()),
                                 *(t for v in scripts for t in self.script(v))]))
        self.turns += len(code) // _MAX_PATH   # the same script again and again
        if self.turns > _MAX_TURNS:
            return self.mark("replace", [], False)
        by_line = _AWK_BY_LINE_RE.search("\n".join([code, *(v or "" for o, v in options if o == "-v")]))
        if ("-i" in given or "--include" in given) and self.wrote("lines" if by_line else "edit", files):
            return True
        if not _awk_writes(code):
            return False
        found = self.code(code, self.dirs)[0]
        return self.mark("replace", found, False, self.dirs if found else None)

    def perl(self, prog, args, texts, piped):
        operands, options = _operands(args, "eEMmIr", stop="iFCx")
        code = " ".join(_plain(v or "") for o, v in options if o in ("-e", "-E"))
        given = dict(options)
        if not code or "-i" not in given and not given.keys() & {"-n", "-p"} or _PERL_WRITES_RE.search(code):
            return self.unknown(prog, args, texts)
        if "-i" not in given:   # `perl -ne 'print if /x/' main.tex`
            loads = [_plain(v or "") for o, v in options if o in ("-M", "-m", "-r")]
            return self.unknown(prog, args, texts) if _PERL_MAY_WRITE_RE.search(" ".join([code, *loads])) else \
                self.reads(prog, operands)
        self.name(operands)
        self.replaces(operands)
        spans = (given.keys() & {"-0", "-g"} or "$/" in code) and (_PERL_SPAN_RE.search(code) or (
            _PERL_DOT_RE.search(code) and (_RUBY_M_RE if prog == "ruby" else _PERL_S_RE).search(code)))
        keeps = "-n" in given and _PERL_KEEPS_RE.search(code)
        how = "lines" if spans or keeps or _PERL_BY_LINE_RE.search(code) else "edit"
        return self.wrote(how, operands) if operands else self.mark(how, [], False)

    def sort(self, prog, args, texts, piped):
        operands, options = _operands(args, "kotST", ("--output",))
        self.name(operands)
        return self.wrote("replace", [v for o, v in options if o in ("-o", "--output") and v])

    def uniq(self, prog, args, texts, piped):
        operands, _ = _operands(args, "fsw")
        self.name(operands)
        return self.wrote("replace", operands[1:])

    def tee(self, prog, args, texts, piped):
        if self.ps:
            named, rest = _ps_operands(args)
            files, append = named.get("path", rest), "-append" in named
        else:
            files, options = _operands(args)
            append = any(o in ("-a", "--append") for o, _ in options)
        self.save_script(files, ["\n".join(texts)], append)
        return self.wrote("edit" if append else "replace", files)

    def outputs(self, prog, args, texts, piped):
        """Readers with an option that names an output file."""
        self.reads(prog, args)
        files = [args[i] for i in range(1, len(args)) if _OUTPUT_OPTION_RE.fullmatch(args[i - 1][:20])]
        files += [a.partition("=")[2] for a in args if _OUTPUT_OPTION_RE.fullmatch(a.partition("=")[0][:20])]
        files += [a[2:] for a in args if a[:2].lower() == "-o" and "=" not in a]
        if prog == "pandoc":   # `-so FILE`, `-soFILE`
            clusters = [(re.match(r"-[sNip]+o(.*)", a, re.DOTALL), b) for a, b in zip(args, [*args[1:], ""])]
            files += [m.group(1) or b for m, b in clusters if m]
        return self.wrote("replace", files)

    def converter(self, prog, args, texts, piped):
        """Programs that write no file but the ones on their command line."""
        self.name(args)
        return self.wrote("replace", args)

    def git(self, prog, args, texts, piped):
        saved, args = (self.dirs, self.sure), list(args)
        trees = self.vars.get("GIT_WORK_TREE", ())   # GIT_WORK_TREE=x git checkout .
        while args and args[0].startswith("-"):
            option, equals, value = args.pop(0).partition("=")
            if option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") and (equals or args):
                value = value if equals else args.pop(0)
                if option == "--work-tree":
                    trees = [value]
                elif option == "-C":
                    there = [p for v in self.expand(value) if _UNKNOWN not in v for p in self.places(v)]
                    self.sure = self.sure and bool(there)
                    self.dirs = there or self.dirs
                    for folder in there:
                        if self.is_dir(folder):
                            self.folder(folder)
        self.sure = self.sure and not any(_UNKNOWN in t for t in trees)
        self.dirs = [*self.dirs, *(p for t in trees for p in self.places(t))]
        wrote = self.git_command(args[0] if args else "status", args[1:], texts)
        self.dirs, self.sure = saved
        return wrote

    def git_command(self, sub, args, texts):
        if sub in ("diff", "log", "show", "archive", "format-patch"):
            return self.outputs("git", args, texts, False)
        given = set(args)
        if sub in _READ_ONLY_GIT or (sub in ("stash", "worktree") and args[:1] in (["list"], ["show"])) or (
                sub == "reset" and not {"--hard", "--merge", "--keep"} & given) or (
                sub == "restore" and {"--staged", "-S"} & given and not {"--worktree", "-W"} & given) or (
                sub == "rm" and "--cached" in given):
            self.name(args)
            self.searches = self.searches or sub == "grep"
            return False
        files, options = [a for a in args if not a.startswith("-")], ()
        if sub == "clean":
            files, options = _operands(args, "e", ("--exclude",))
        if not (self.mentions or self.hint) and (sub not in _CHANGING_GIT or args[:1] and args[0] in _QUIET_GIT.get(sub, ()) or (
                sub == "submodule" and not args or any(o in ("-n", "-X", "--dry-run") for o, _ in options)) or (
                sub == "apply" and {"--check", "--stat", "--numstat", "--summary", "--cached"} & given)):
            return False   # it leaves the files in the folder alone: `git gc`, `git stash drop`
        if sub == "clone":
            return self.make_folder("git", args, texts, False)
        if sub == "rm":
            return self.remove("rm", args, texts, False)
        if sub in ("checkout", "switch") and len(files) == 1 and {"-b", "-c"} & set(args):
            return False   # a new branch of what is there
        self.may_restore = True
        self.name(files)
        # `git checkout -- fig.pdf` leaves LaTeX files alone. Elsewhere a name
        # with a dot can be a tag or a patch (v1.0, fix.patch), or a folder.
        names = files if sub in ("restore", "mv", "clean") else []
        if sub == "checkout":
            names = args[args.index("--") + 1:] if "--" in args else files if all(map(self.exists, files)) else []
        if names and all(_ext_kind(f) == "other" and not any(map(self.is_dir, self.places(f))) for f in names):
            return False
        # `git checkout -- code/`: folders without LaTeX files
        # But `git checkout docs` may be a branch of that name.
        branch = sub == "checkout" and "--" not in args and len(names) == 1 and names[0][-1:] != "/"
        if names and not branch and all(self.exists(f) and not _is_latex_path(f) for f in names) and not self.touches(
                [p for f in names for p in self.places(f) if self.is_dir(p)]):
            return False
        found, known = [], True
        for value in files:
            paths, sure = self.locate(value)
            found, known = found + paths, known and sure
        return self.mark("replace", found, known, [self.repository(d) for d in self.dirs])

    def repository(self, folder):
        """The top folder of the git repository that `folder` lies in."""
        folder = pathlib.Path(os.path.normpath(str(folder)))
        return next((p for p in (folder, *folder.parents) if self.stat(p / ".git")), folder)

    def copy(self, prog, args, texts, piped):
        """cp, mv, ln, rsync, scp, install and their PowerShell versions: the files
        that a copy into a folder writes are <folder>/<name of each source>."""
        moved = prog in ("mv", "gmv", "move-item", "mi", "move") or any(a.startswith("--remove-s") for a in args)
        remote = prog in ("rsync", "scp", "docker", "podman")   # HOST:PATH is another machine
        self.may_restore = self.may_restore or not moved
        if self.ps:
            named, rest = _ps_operands(args)
            sources = named.get("path", [])
            if "destination" in named:
                sources, target = sources + rest, named["destination"][0]
            else:
                rest = rest if sources or rest[1:] else [*rest, "."]
                sources, target = sources + rest[:-1], (rest or ["."])[-1]
            sources = sources or [_UNKNOWN]   # from the pipe
            deep = moved or any("-recurse".startswith(o) for o in named)
        else:
            valued = {"rsync": "efMT", "scp": "cDFiJloPSX", "install": "mogStBf", "ginstall": "mogStBf"}.get(prog, "St")
            operands, options = _operands(args, valued, ("--target-directory", "--exclude", "--include",
                                                         "--filter", "--rsh", "--files-from", "--suffix"))
            given = dict(options)
            if prog in ("install", "ginstall") and "-d" in given:
                return self.make_folder(prog, args, texts, piped)
            target = given.get("--target-directory") or given.get("-t")
            if prog == "ln" and len(operands) == 1:
                target = target or "."
            sources, target = (operands, target) if target else (operands[:-1], (operands or [""])[-1])
            deep = moved or prog in ("rsync", "ditto", "docker", "podman") or bool(
                {"-r", "-R", "-a", "--recursive"} & set(given)) and prog != "ln"
        if remote and self.is_remote(target):
            self.name(sources)
            return False
        ends = [t for t in self.expand(target) if _UNKNOWN not in t and (not _is_pattern(t) or self.exists(t))]
        into = [p for t in ends for p in self.places(t) if self.is_dir(p)]
        # `awk ... > /tmp/t && mv /tmp/t main.tex` moves a file, not a folder.
        deep = deep and _ext_kind(target) != "latex"
        trees = None
        paths_too = any(a.startswith(("--rel", "--parents")) for a in args) or (   # `rsync -R a/b DIR` makes DIR/a/b
            prog == "rsync" and any(re.match(r"-\w*R", a) for a in args))
        if deep and not moved and not paths_too and not any(a.startswith("--del") for a in args):
            trees = self.copied_trees(sources)
        found, known = [], trees is not None or not any(deep and self.may_hold_latex(source) for source in sources)
        # `for f in a.tex b.tex; do cp $f main.tex; done` has two sources here.
        if into or target.endswith(("/", "\\")) or (len(sources) > 1 and _ext_kind(target) != "latex"):
            places = into or [p for t in ends for p in self.places(t)]
            # Or one source and a `$f` with several values: then it is a file.
            known = known and bool(places or target.endswith("/") and not trees)
            for name in (name for source in sources for name in (
                    [None] if remote and self.is_remote(source) and re.search(r"[*?[{][^/]*$", _plain(source))
                    else self.copied_names(source, places, deep))):
                found += [place / name for place in places] if name else []
                known = known and bool(name and places)
            self.itself.update(found * (not self.reading))
            inside = [place / name for place in places for name in trees or ()]
            found += inside
            self.derived.update(inside)
        else:
            found, sure = self.locate(target)
            known = known and sure and not trees
        if not known:
            self.lost(target)
            self.unseen = self.unseen or deep and not moved
        self.name(sources)
        for source in sources:
            name = re.split(r"[/\\]", source)[-1]
            self.save_script([str(p / name) for p in into] or [target], self.script(source))
        places = into or [p for t in ends for p in self.places(t)]
        # `cp a.tex DIR` puts something into DIR, but nothing into the folders in it.
        # `ln -sfn new latest` changes all that is below `latest`.
        self.changed |= {self.plain_path(p) if deep or prog == "ln" else self.plain_path(p) / "?" for p in places} or {None}
        if moved and places:   # a folder that is moved is gone here
            places = places + [p for s in sources for p in self.places(s) if self.is_dir(p)]
        made, self.made_folder = self.made_folder, self.made_folder or bool(trees)   # PROJ/new need not be there
        wrote = self.mark("replace", found, known, places or None) if found or not known else False
        self.made_folder = made
        if moved:
            self.moves.append(([p for source in sources for p in self.locate(source)[0]], found))
        if prog == "ln":   # what is written to the link later goes to the file or folder
            for folder in (f for source in sources for f in self.folder_of(source)):
                self.folder(folder, True)
            return self.wrote("replace", sources) or wrote
        return moved and self.wrote("delete", sources) or wrote

    def is_remote(self, name):
        """HOST:PATH of rsync and scp, CONTAINER:PATH of docker; not C:/x."""
        host = re.match(r"([^/\\:]+):", name[:_MAX_PATH])
        return bool(host) and not (self.windows and re.fullmatch("[A-Za-z]", host.group(1)))

    def docker(self, prog, args, texts, piped):
        return self.copy(prog, args[1:], texts, piped) if args[:1] == ["cp"] else self.unknown(prog, args, texts)

    def copied_names(self, source, into, deep):
        """The LaTeX file names a source adds to the folders `into`; None if unknown."""
        if _UNKNOWN in source:
            return [None] if _ext_kind(source) != "other" else []
        source = next((self.filled[p] for p in self.places(source) if p in self.filled), source)
        if _is_pattern(source) and not self.exists(source):
            if _ext_kind(source) == "other":
                return []
            found, known = self.glob(source)
            more = self.may_fill(source)   # `python3 gen.py && cp out/*.tex PROJ` can copy more than out/ has now
            if more and known and into and (not deep or _ext_kind(source) == "latex"):   # but only over such names in PROJ
                there, known = self.glob(re.split(r"[/\\]", source)[-1], into)
                found, known, more = found + there, known is not False, known is False
            self.unseen = self.unseen or more
            return [p.name for p in found] + ([] if known and not more else [None])
        name = re.split(r"[/\\:]", _plain(source))[-1]
        return [name] if _is_latex_path(name) else []

    def may_fill(self, source):
        """Whether an earlier part of the command may put files where `source` looks for them."""
        folders = [self.plain_path(p) for p in self.places(re.split(r"[^/]*[*?[{]", source)[0] or ".")]
        return any(c is None or c in (f, *f.parents) or f in c.parents for f in folders for c in self.changed)

    def copied_trees(self, sources):
        """The LaTeX files that copies of whole folders write, relative to the folder
        that gets them: `cp -r new/ PROJ` can make PROJ/a.tex or PROJ/new/a.tex.
        None when the text or the size of a folder does not say, or when an earlier
        part of the command may have put more into it: `python3 gen.py && cp -r out PROJ`."""
        names = []
        for source in sources:
            for value in self.expand(source):
                found = [p for p in self.places(value) if self.stat(p)] if _UNKNOWN not in value and (
                    len(self.dirs) == 1 and self.sure) else []
                if not found:
                    return None
                folders = [self.plain_path(p) for p in found if self.is_dir(p)]
                around = [] if value == source else map(self.plain_path, self.folder_of(source))   # `cp -r out/* PROJ`
                if any(c is None or c in (f, *f.parents) or f in c.parents for f in [*folders, *around] for c in self.changed):
                    self.unseen = True
                    return None
                for folder in folders:
                    inside = self.latex_in(folder)
                    if inside is None or folder in self.linked:   # some copies follow the links
                        return None
                    names += [part / p.relative_to(folder) for p in inside for part in (pathlib.Path(), pathlib.Path(folder.name))]
        return names if len(names) <= _MAX_MATCHES else None

    def may_hold_latex(self, source):
        """Whether a copied folder has LaTeX files in it, or may have."""
        kind = _ext_kind(source)
        if _is_pattern(source) and not self.exists(source):
            return kind not in ("other", "latex")   # `mv out/*.tex PROJ` moves files
        found = [p for p in self.places(source) if self.stat(p)] if _UNKNOWN not in source else []
        if not found:   # made by the same command, or unknown
            return kind in ("none", "open")
        return any(self.has_latex(p) for p in found if self.is_dir(p))

    def has_latex(self, folder):
        """Whether a folder holds LaTeX files (True when it is too big to say)."""
        return self.latex_in(folder) != []

    def latex_in(self, folder):
        """The LaTeX files below a folder, or None when it is too big to say."""
        if folder not in self.trees:
            found, seen = [], 0
            for root, dirs, files in os.walk(folder):
                seen += len(files) + 1
                self.walked += len(files) + len(dirs)
                found += [pathlib.Path(root) / f for f in files if _is_latex_path(f)]
                if any(os.path.islink(os.path.join(root, d)) for d in dirs):
                    self.linked.add(folder)
                if seen > _MAX_STATS or len(found) > _MAX_MATCHES or self.walked > 5 * _MAX_STATS:
                    if len(found) > _MAX_MATCHES:
                        self.crowded.add(folder)
                    found = None
                    break
            self.trees[folder] = found
        return self.trees[folder]

    def remove(self, prog, args, texts, piped):
        if self.ps:
            named, rest = _ps_operands(args)
            # `-Path a.tex,b.tex`: the second name is not an argument of its own.
            files, recursive = named.get("path", []) + rest, any("-recurse".startswith(o) for o in named)
            if piped and not files:
                return self.mark("delete", [], False)
        else:
            files, options = _operands(args)
            recursive = any(o in ("-r", "-R", "--recursive") for o, _ in options)
        # `rm -rf _minted*` deletes nothing when nothing matches.
        files = [f for f in files if not _is_pattern(f) or self.locate(f)[1] is not None]
        wrote = self.wrote("delete", files)
        for folder in (d for f in files for d in self.folder_of(f)) if recursive else ():
            inside = self.latex_in(folder)
            if inside != []:
                self.folder(folder, True)
                wrote = self.mark("delete", inside or [], inside is not None, [folder])
        return wrote

    def set_content(self, prog, args, texts, piped):
        named, rest = _ps_operands(args)
        files = named.get("path", rest[:1])
        if not files:
            return self.unknown(prog, args, texts)
        if self.ps_loop:   # `gci sections | % { (gc $_) -replace 'a','b' | sc $_ }`
            self.replaces(files)
        append = prog in ("add-content", "ac") or "-append" in named
        self.save_script(files, ["\n".join([*map(_plain, [*named.get("value", ()), *rest]), *texts])], append)
        # In `a.tex,b.tex 'text'` the second name is a file too, not the text.
        files = [*files, *(a for a in rest if _is_latex_path(_plain(a)) and self.exists(a) and a not in files)]
        return self.wrote("edit" if append else "replace", files)

    def for_each(self, prog, args, texts, piped):
        # `ForEach-Object { ... }`: the block is classified on its own.
        # `ForEach-Object Delete` calls a method of each file.
        return self.unknown(prog, args, texts) if args and prog in ("foreach-object", "foreach", "%") else False

    def own(self, prog, args, texts, piped):
        """This tool looks at Overleaf itself, and a refresh before `diff`
        would change what it is asked to show."""
        self.ours = True
        return False

    def archive(self, prog, args, texts, piped):
        """zip and tar only read the files they pack. Unpacking writes, into the
        current folder or the one that -C or -d names."""
        options = " ".join(a for a in args if a.startswith("-"))
        if prog == "unzip":
            packs = re.search(r"(?:^| )-\w*[lptZ]", options)
        elif prog == "zip":
            packs = not re.search(r"(?:^| )-[A-Za-z]*m|--move", options)
        else:   # `tar czf x.tgz a`, `tar --exclude=b -cf x.tar a`
            how = [*args[:1], *(a for a in args[1:] if a[:1] == "-")]
            packs = any(re.fullmatch(r"-?[A-Za-wyz]*[ct][A-Za-wyz]*|--create|--list", a) for a in how)
            packs = packs and not re.search(r"(?:^| )(?:-\w*x|--(?:remove-files|extract|get))", " ".join(how))
            packs = packs or re.search(r"(?:^| )(?:-\w*O|--to-stdout)", options)
        if packs:
            return self.reads(prog, args)
        if prog == "zip" or "--remove-files" in options:
            return self.unknown(prog, args, texts)
        self.name(args)
        into = [v or _UNKNOWN for o, v in _operands(args, "dxP" if prog == "unzip" else "CfTXIb", ("--directory",))[1]
                if o in ("-d" if prog == "unzip" else "-C", "--directory")]
        for value in into:
            self.lost(value)
        self.unseen = True
        # A second -C starts from the first.
        return self.mark("replace", [], False, None if len(into) > 1 or any(_UNKNOWN in v for v in into) else [
            p for v in into for p in self.places(v)] or self.dirs)

    def new_item(self, prog, args, texts, piped):
        if any(_plain(a).lower() == "directory" for a in args):
            return self.make_folder(prog, args, texts, piped)
        return self.unknown(prog, args, texts)

    def make_folder(self, prog, args, texts, piped):
        self.made_folder = True
        return self.reads(prog, args)

    def make(self, prog, args, texts, piped):
        """make runs the recipes of its Makefile that the targets on its command line need."""
        operands, options = _operands(args, "CfIloW", ("--directory", "--file", "--makefile"))
        given, saved, wrote = dict(options), self.dirs, False
        folder = given.get("-C") or given.get("--directory")
        self.name([folder] if folder else [])
        self.dirs = [p for p in self.places(folder) if self.is_dir(p)] if folder else self.dirs
        name = given.get("-f") or given.get("--file") or given.get("--makefile")
        text = next(filter(None, map(self.on_disk, [name] if name else ["GNUmakefile", "makefile", "Makefile"])), "") if (
            self.dirs) else ""
        text = re.sub(r"^[-s]?include[ \t]+([^\n#]+)", lambda m: "\n".join(map(self.on_disk, m.group(1).split()[:_MAX_DIRS])),
                      text, flags=re.MULTILINE)
        if text and "-n" not in given and "--dry-run" not in given:
            mentions, self.mentions = self.mentions, False
            self.reading += 1
            lines = _make_recipes(text, [_plain(a) for a in operands if not a.isdigit()])
            for line in ["\n".join(lines)] if re.search(r"^\.ONESHELL", text, re.MULTILINE) else lines:
                wrote |= self.nested(line)
            self.reading -= 1
            self.mentions = mentions
        self.dirs = saved
        if self.mentions or self.scripts:
            blind, found = self.blind, self.unknown(prog, args, texts)
            self.blind = blind if wrote else self.blind   # its recipes have said where they write
            return found
        return wrote

    def declare(self, prog, args, texts, piped):
        """export / local / read ...: they set variables."""
        given = {}
        if prog == "printf":
            given[args[1]] = [_UNKNOWN]
        for arg in args if prog != "printf" else ():
            m = _ASSIGN_RE.match(arg)
            if prog == "export":   # a script started later can read it
                self.exported.add(m.group(1) if m else arg)
            if m:   # `export D=$d` can have several values
                given.setdefault(m.group(1), []).append(_plain(arg[m.end():]))
                self.name([arg[m.end():]])
            elif prog not in ("export", "readonly", "local", "declare", "typeset") and arg.isidentifier():
                # `read -r -d '' CODE <<'E'` reads all of the text.
                given[arg] = [texts[-1] if prog == "read" and "-d" in args and texts else
                              _LISTED if piped and self.others and self.unnamed else _UNKNOWN]
        for name, values in given.items():
            self.set(name, values)
        return False

    HANDLERS = {
        **dict.fromkeys(("cd", "chdir", "pushd", "popd", "set-location", "sl", "push-location",
                         "pop-location"), cd),
        **dict.fromkeys((*_SHELLS, *_PS_SHELLS, "eval", "source", "."), shell),
        **dict.fromkeys(("cp", "mv", "ln", "rsync", "scp", "ditto", "install", "gcp", "gmv", "ginstall",
                         "copy-item", "cpi", "copy", "move-item", "mi", "move"), copy),
        **dict.fromkeys(("docker", "podman"), docker),
        **dict.fromkeys(("rm", "unlink", "del", "erase", "remove-item", "ri", "trash", "trash-put"), remove),
        **dict.fromkeys(("set-content", "sc", "add-content", "ac", "out-file"), set_content),
        **dict.fromkeys(("foreach-object", "foreach", "%", "where-object", "where", "?"), for_each),
        **dict.fromkeys(_DECLARES, declare),
        **dict.fromkeys(("awk", "gawk", "mawk", "nawk"), awk),
        **dict.fromkeys(("sed", "gsed"), sed),
        **dict.fromkeys(("perl", "ruby"), perl),
        **dict.fromkeys(("tee", "tee-object"), tee),
        **dict.fromkeys(("biber", "chktex", "texcount", "makeindex", "mendex", "upmendex", "latexpand", "pandoc", "iconv",
                         "tree", "base64", "bibtool"), outputs),
        **dict.fromkeys(("pdftotext", "pdftoppm", "pdftocairo", "pdfcrop", "pdfunite", "pdfseparate", "epstopdf",
                         "ps2pdf", "gs", "qpdf", "dot", "convert", "magick", "sips", "touch", "chmod"),
                        converter),
        **dict.fromkeys(("mkdir", "md", "mktemp"), make_folder),
        **dict.fromkeys(("new-item", "ni"), new_item),
        **dict.fromkeys(("zip", "unzip", "tar", "gtar", "bsdtar"), archive),
        "apply_patch": apply_patch, "applypatch": apply_patch,
        "make": make, "gmake": make, "cmd": cmd, "robocopy": windows_copy, "xcopy": windows_copy, "expand-archive": expand_archive,
        "find": find, "fd": fd, "fdfind": fd, "git": git, "sort": sort, "uniq": uniq, "trap": trap,
        "overleaf-sync-now": own,
    }
    # The place of an operand, or the option before it, says what it is.
    BY_POSITION = {copy, docker, sort, uniq, outputs, sed, awk, git, shell, trap, find, set_content}


_PS_PARAMETERS = {"-path": "path", "-literalpath": "path", "-filepath": "path", "-pspath": "path",
                  "-destination": "destination", "-value": "value", "-inputobject": "value",
                  "-encoding": "value", "-filter": "value", "-include": "value", "-exclude": "value",
                  "-width": "value", "-delimiter": "value", "-variable": "value"}


def _sed_parts(args):
    """(scripts, files, set of options) of a sed command."""
    operands, options = _operands([a for a in args if a], "efl",
                                  ("--expression", "--file", "--line-length"), stop="iI")
    scripts = [_plain(v) for o, v in options if o in ("-e", "--expression") and v]
    if not any(o in ("-e", "-f", "--expression", "--file") for o, _ in options):
        scripts, operands = [_plain(o) for o in operands[:1]], operands[1:]
    return scripts, operands, {o for o, _ in options}


# -------- payloads --------

_PATCH_HEADER_RE = re.compile(r"^([ \t]*)\*\*\* ((?:Update|Add|Delete) File|Move to):(.*)$", re.MULTILINE)


def _patch_headers(text):
    """(header, file name) for each file a Codex patch names. Codex accepts an
    indented header, but a patch can also quote one in a context line, so an
    indented Delete counts as an edit: it must not excuse the file from the
    deleted-on-the-web guard."""
    for m in _PATCH_HEADER_RE.finditer(text):
        name = m.group(3).strip().strip("\"'")
        if name and "\0" not in name:
            yield ("Update File" if m.group(1) and m.group(2) == "Delete File" else m.group(2)), name


_MAKE_VARIABLE_RE = re.compile(r"(?:export[ \t]+|override[ \t]+)?([\w.-]+)[ \t]*(?::{0,3}|\?|\+)=[ \t]*(.*)")
_MAKE_RULE_RE = re.compile(r"([^\t#:=][^:=]*?)[ \t]*::?(?!=)((?:\$\([^()]*\)|\\#|[^;=$#]|\$(?!\([^()]*\)))*)(?:#.*|;(.*))?$")
_MAKE_USE_RE = re.compile(r"\$(?:\(([^()$]*)\)|\{([^{}$]*)\}|([@<^*+?]))")


def _make_function(name, rest):
    """What `$(name rest)` of a Makefile stands for, None if only make knows."""
    parts = [p.strip() for p in rest.split(",", 2)]
    words = parts[-1].split()
    if name == "patsubst" and len(parts) == 3:
        before, percent, after = parts[0].partition("%")
        hits = [w for w in words if len(w) >= len(before + after) and w.startswith(before) and w.endswith(after)]
        return " ".join(parts[1].replace("%", w[len(before):len(w) - len(after)]) if w in hits and (percent or w == before) else w
                        for w in words)
    if name == "subst" and len(parts) == 3:
        return parts[2].replace(parts[0], parts[1])
    if name in ("addprefix", "addsuffix") and len(parts) == 2:
        return " ".join(parts[0] + w if name == "addprefix" else w + parts[0] for w in words)
    if name in ("notdir", "dir", "basename"):
        return " ".join({"notdir": re.split("/", w)[-1], "dir": re.match("(.*/)?", w).group() or "./",
                         "basename": re.sub(r"\.[^./]*$", "", w)}[name] for w in rest.split())
    return {"wildcard": rest, "abspath": rest, "realpath": rest, "sort": rest, "strip": rest, "shell": f"`{rest}`"}.get(name)


def _make_recipes(text, words):
    """The shell commands that `make WORDS` runs, as far as the Makefile shows them.
    An unset variable stays one of the shell's, and so does most of what only make knows."""
    variables, rules, current = {"MAKE": "make", "RM": "rm -f", "CURDIR": "."}, [], None
    for line in re.sub(r"\\\n[ \t]*", " ", text).split("\n")[:_MAX_STATS]:
        if line[:1] == "\t":
            if current:
                current[2].append(line[1:])
            continue
        variable = _MAKE_VARIABLE_RE.match(line)
        rule = None if variable or len(line) > _MAX_PATH else _MAKE_RULE_RE.match(line)
        if variable:
            old = variables.get(variable.group(1), "") + " " if "+=" in line else ""
            variables[variable.group(1)] = old + variable.group(2)
        elif rule:
            current = [rule.group(1), rule.group(2), [rule.group(3)] if rule.group(3) else []]
            rules.append(current)
    variables.update(w.split("=", 1) for w in words if "=" in w)

    def fill(text, target="", needs=(), stem=""):
        def value(m):
            name = m.group(1) or m.group(2) or m.group(3) or ""
            if m.group(3):
                return {"@": target, "<": " ".join(needs[:1]), "*": stem}.get(name, " ".join(needs))
            function, _, rest = name.partition(" ")
            change = re.fullmatch(r"([\w.-]+):([^=]*)=(.*)", name)   # $(SRC:.py=.tex)
            if change and change.group(1) in variables:
                old, new = (part if "%" in change.group(2) else "%" + part for part in change.groups()[1:])
                function, rest = "patsubst", f"{old},{new},{variables[change.group(1)]}"
            if rest:
                made = _make_function(function, rest)
                return "${MAKE_FUNCTION}" if made is None else made
            return variables.get(name, "\0{%s}" % name)
        text = text.replace("$$", "\0")
        for _ in range(_MAX_NESTING):
            new = _MAKE_USE_RE.sub(value, text[:_MAX_PATH])
            if new == text:
                break
            text = new
        return text.replace("\0", "$")

    rules = [(fill(names).split(), fill(needs).replace("|", " ").split(), recipe) for names, needs, recipe in rules[:_MAX_STATS]]
    todo = [w for w in words if "=" not in w] or fill(variables.get(".DEFAULT_GOAL", "")).split() or next(
        (names[:1] for names, _, _ in rules if names and (names[0][0] != "." or "/" in names[0]) and "%" not in names[0]), [])
    out, seen = [], set(todo)
    for target in todo:   # grows
        if len(todo) > _MAX_MATCHES or len(out) > _MAX_MATCHES:
            break
        exact = [(needs, recipe, "") for names, needs, recipe in rules if target in names]
        if not any(recipe for _, recipe, _ in exact):
            for names, needs, recipe in rules:
                for before, _, after in (n.partition("%") for n in names if "%" in n):
                    if len(target) > len(before + after) and target.startswith(before) and target.endswith(after):
                        exact.append((needs, recipe, target[len(before):len(target) - len(after)]))
        for needs, recipe, stem in exact:
            needs = [n.replace("%", stem) if stem else n for n in needs]
            if any("$" in n for n in needs):   # only make knows them
                needs += [n for names, _, recipe in rules if recipe for n in names if "%" not in n]
            todo += [n for n in dict.fromkeys(needs) if n not in seen]
            seen.update(needs)
            out += [fill(line, target, needs, stem).lstrip(" \t@+-") for line in recipe]
    return out


def _notebook_code(data):
    """The code in a Jupyter notebook."""
    cells = json.loads(data).get("cells", ())
    return "\n".join("".join(c["source"]) for c in cells if c.get("cell_type") == "code") if isinstance(cells, list) else ""


def _batch_as_ps(text, folder):
    """The commands of a .bat file as PowerShell would write them, as far as it can."""
    text = re.sub(r"%~dp0[\\/]?", lambda m: f"{folder}/", text.replace("\r", ""), flags=re.IGNORECASE)
    text = re.sub(r"%([1-9])", r"${\1}", re.sub(r"%(\w+)%", r"${\1}", text))
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"^[ \t]*@?[ \t]*(?:call[ \t]+)?", "", line, flags=re.IGNORECASE)
        value = re.match(r"set[ \t]+\"?(\w+)=([^\"]*)\"?[ \t]*$", line, re.IGNORECASE)
        if not re.match(r"rem\b|:", line, re.IGNORECASE):
            lines.append(f'${value.group(1)} = "{value.group(2)}"' if value else re.sub(r"(?<=[ \t])&(?=[ \t])", ";", line))
    return "\n".join(lines)


@functools.lru_cache(maxsize=64)
def _found(pattern, text):
    return bool(pattern.search(text))


def _may_change_folders(text):
    """Whether code copies whole folders, or writes to what it finds in them."""
    return _found(_CODE_COPIES_RE, text) or _found(_CODE_LISTS_RE, text) and _found(_CODE_WRITES_RE, text)


def _source_names(code):
    """[(file, module)] that code may import or read, as names relative to a folder that it knows."""
    names, parts = [], [m.group(1) for m in itertools.islice(_CODE_PART_RE.finditer(code), 50)]
    joins = _CODE_JOINS_RE.search(code)
    for m in itertools.islice(_CODE_IMPORT_RE.finditer(code), 200):
        package = (m.group(1) or "").strip(".").replace(".", "/")
        some = [n.split()[0] for n in (m.group(2) or "").strip("(").split(",") if n.strip()]
        modules = [package, *(f"{package}/{n}".strip("/") for n in some)]
        modules += [n.split()[0].replace(".", "/") for n in (m.group(3) or m.group(4) or "").split(",") if n.strip()]
        names += [(f"{n}{end}", n.split("/")[0]) for n in modules if n for end in (".py", "/__init__.py")]
    for m in itertools.islice(_CODE_SOURCES_RE.finditer(code), 200):
        if m.group(3):   # require("./paths")
            names += [(m.group(3) + end, "") for end in ("", ".js", ".ts", ".mjs", ".cjs", "/index.js")]
            continue
        words = [m.group(1), *re.split(r"[\s;&|]+", m.group(1))] if m.group(1) else [m.group(2), m.group(2) + ".do"]
        for word in dict.fromkeys(w for w in words if m.group(2) or _SOURCE_RE.fullmatch(w) or " " in w and w is words[0]):
            names.append((word, ""))
            if _CODE_HOLE_RE.search(word):   # `do "$code/tables.do"`, f"{name}.py"
                tails = [word.split("/", i)[-1] for i in range(1, 1 + min(word.count("/"), _MAX_DIRS))]
                names += [(tail, "") for tail in tails]
                names += [(_CODE_HOLE_RE.sub(lambda _, part=part: part, w), "") for w in dict.fromkeys((word, (tails or [word])[-1]))
                          if _CODE_HOLE_RE.search(w) for part in parts]
            word = word.split("/")[-1]
            if joins or "$" in m.group():   # here("code", "paths.R")
                names += [(f"{part}/{word}", "") for part in [*parts, "code", "do", "src", "scripts", "R"]]
    names += [(file, "") for call, file in _CODE_READS.items() if call in code]
    return dict.fromkeys(names)


def _in_words(text, m):
    """Whether a match is a word of a comment or of a sentence: `# open the file`."""
    line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
    return "#" in line or bool(re.search(r"\w[ \t]+$", line) and re.match(r"[ \t]+\w", text[m.end():m.end() + _MAX_WORDS]))


def _opens_to_write(text):
    """Whether Python code opens a file in a way that is not surely for reading."""
    calls = list(itertools.islice(_CODE_OPEN_RE.finditer(text), 201))
    for m in calls:
        start, depth, args = m.end(), bool(m.group(2)) + 0, []   # `how = open` tells nothing
        if not depth and _in_words(text, m):
            continue
        for token in _CODE_TOKEN_RE.finditer(text, m.end(), m.end() + _MAX_PATH):
            depth += bool(token.group(2)) - bool(token.group(3))
            if not depth or depth == 1 and token.group(4):
                args.append(text[start:token.start()])
                start = token.end()
            if not depth:
                break
        # `open(name, how)`, but `Path(name).open(how)`
        if depth or not m.group(2) or len(calls) > 200 or args[0].lstrip()[:1] == "*" or not all(
                map(_CODE_READING_RE.fullmatch, args if m.group(1) else args[1:])):
            return True
    return False


def _climbs(text):
    """Whether code goes from a folder to the one above, but not from its own: `TABLES.parent / "sections"`."""
    own = set()
    for m in itertools.islice(re.finditer(r"^[ \t]*(\w+)[ \t]*=([^\n]{0,400})", text, re.MULTILINE), 2000):
        if "__file__" in m.group(2) or own.intersection(re.findall(r"\w+", m.group(2))):
            own.add(m.group(1))
    return any((m.group(1) or m.group(2)) not in own for m in itertools.islice(re.finditer(
        r"(?<![\w.)])(\w+)\.parent\b(?!\.mkdir)|\bjoin\([ \t]*(\w+),[ \t]*[\"']\.\.[/\"']", text), 200))


def _moves_files(text):
    """Whether Python code calls replace() with one argument: Path.replace(), not str.replace()."""
    for m in itertools.islice(re.finditer(r"\.replace\((?!\s{0,99}[rRbBfF]{0,2}(?:\"\"\"|\'\'\'))", text), 200):
        depth = 1
        for token in _CODE_TOKEN_RE.finditer(text, m.end(), m.end() + 1000):
            depth += bool(token.group(2)) - bool(token.group(3))
            if not depth:
                return True
            if depth == 1 and token.group(4):
                break
        else:
            return True   # too long to say
    return False


def _only_looks(text, python, local):
    """Whether Python code surely changes no file: `print(len(open("main.tex").read()))`.
    `python`: whether its file name says that it is Python; `local`: modules whose text is in it, too."""
    modules = set()
    for m in _CODE_IMPORT_RE.finditer(text):
        names = [m.group(1)] if (m.group(1) or "").strip(".") else (m.group(2) or m.group(3) or m.group(4) or "").strip("(").split(",")
        modules |= {n.split()[0].lstrip(".").split(".")[0] for n in names if n.strip()}
    return bool(python or modules) and modules <= _READING_MODULES | local and not (
        _CODE_CHANGES_RE.search(text) or _opens_to_write(text) or _moves_files(text))


def _command_text(tool_input):
    cmd = tool_input.get("command", "")
    if isinstance(cmd, (list, tuple)):   # ["bash", "-lc", "..."]
        cmd = shlex.join(map(str, cmd)) if len(cmd) > 1 else "".join(map(str, cmd))
    return cmd if isinstance(cmd, str) else ""


def _payload(data):
    """(tool name, tool input, cwd) with every field of the expected type."""
    data = data if isinstance(data, dict) else {}
    tool, tool_input, cwd = data.get("tool_name"), data.get("tool_input"), data.get("cwd")
    if not isinstance(cwd, str) or not cwd or "\0" in cwd:
        try:
            cwd = os.getcwd()
        except OSError:   # the folder is gone
            cwd = os.path.abspath(os.sep)
    return (tool if isinstance(tool, str) else "", tool_input if isinstance(tool_input, dict) else {},
            pathlib.Path(_native_path(cwd)))


def _has_heredoc(cmd):
    """Whether bash finds a heredoc and its last line in the command.
    PowerShell has none, and its texts can hold a `<<` too: `1 << 3`."""
    lexer = _Lexer(cmd).run() if "<<" in cmd else None
    return bool(lexer) and lexer.complete and any(
        isinstance(event, _Segment) and event.bodies for event in lexer.events)


def _runs_powershell(tool, cmd, windows=_WINDOWS):
    """Codex reports every shell as Bash, and on Windows it runs PowerShell.
    Text in a heredoc can look like PowerShell: `f:\\R`."""
    return tool == "PowerShell" or (
        windows and bool(_PS_CMDLET_RE.search(cmd)) and not _has_heredoc(cmd))


def _may_be_either(cmd):
    """Whether a "Bash" command on Windows, with no other sign of PowerShell,
    has names that the two shells read differently. Claude Code runs Git Bash
    there and Codex PowerShell, both under the name Bash."""
    return bool(_EITHER_SHELL_RE.search(_QUOTED_TEXT_RE.sub('"', cmd))) and not _has_heredoc(cmd)


def _parse(tool, cmd, cwd, windows=_WINDOWS, named=True):
    if tool == "apply_patch" or cmd.lstrip().startswith("*** Begin Patch"):
        command = _Command(cwd)
        command.patch(cmd)
        return command
    ps = _runs_powershell(tool, cmd, windows)
    command = _Command(cwd, ps, windows, named).run(cmd)
    if windows and not ps and _may_be_either(cmd):
        command.merge(_Command(cwd, True, windows, named).run(cmd))
    return command


def _file_plan(tool, tool_input, cwd):
    """Read, Edit, Write and Grep."""
    name = tool_input.get("path" if tool == "Grep" else "file_path")
    if tool == "Grep" and not name:
        return HookPlan("read", [], cwd)
    if not isinstance(name, str) or not name:
        return _NOT_OURS
    path, look = cwd / _expand_user(_native_path(name)), _Command(cwd)
    if look.stat(path) is False:
        return _NOT_OURS   # no file can have this name
    if tool == "Grep" and look.is_dir(path):
        return HookPlan("read", [], None, folders=((path, False),))
    if not _is_latex_path(path):
        return _NOT_OURS
    if tool == "Grep":
        return HookPlan("read", [path], None,
                        glimpsed=(path,) if tool_input.get("output_mode") == "content" else ())
    if tool == "Read":
        return HookPlan("read", [path], None, shown=(path,))
    return HookPlan("write", [path], None, in_place=tool == "Edit", written=(path,))


def _unparsed_plan(cmd, cwd):
    """A command that could not be parsed: it may write every file and in every
    folder that its text names."""
    look, paths = _Command(cwd), []
    try:
        paths = look.code(cmd, look.dirs)[0]
        for folder in (f for word in _CODE_WORD_RE.findall(cmd) if "/" in word for f in look.folder_of(word)):
            look.folder(folder, True)
    except Exception:
        pass
    return HookPlan("write", paths, cwd, folders=tuple(look.folders.items()), whole=True)


def _shell_plan(tool, cmd, cwd):
    named = bool(_LATEX_MENTION_RE.search(cmd))
    if not named and not _SEARCH_RE.search(cmd) and not _RUNS_RE.search(cmd):
        return _NOT_OURS
    try:
        command = _parse(tool, cmd, cwd, named=named)
    except Exception:   # a bug here must not let a write pass unguarded
        return _unparsed_plan(cmd, cwd) if named else _NOT_OURS
    if not named and not command.searches and not command.writes:
        return _NOT_OURS
    if command.ours and not (command.writes or command.searches or command.paths):
        return _NOT_OURS
    kind = "write" if command.writes else "read"
    written, here = [*command.kept, *command.deleted], True
    if command.whole and not command.anywhere:
        areas, there = {_real_path(a) for a in command.areas}, _real_path(cwd)
        written += [p for p in command.paths if areas.intersection(_real_path(p).parents)]
        # A new folder: the one it is made in is not in `folders` when the command runs there.
        here = bool(areas.intersection((there, *there.parents))) or any(there in a.parents and not command.is_dir(a) for a in areas)
    folders = tuple((p, may_write or command.anywhere) for p, may_write in command.folders.items())
    filled = {command.plain_path(a if command.is_dir(a) else a.parent) for a in command.areas}
    command.unseen = command.unseen or command.builds and command.whole and bool(command.direct)
    shown = command.shown.items()
    return HookPlan(kind, list(command.paths), cwd, folders=folders,
                    whole=kind == "write" and command.whole, shown=tuple(p for p, all_of_it in shown if all_of_it),
                    in_place=kind == "write" and command.edits_only,
                    written=tuple(dict.fromkeys(written)),
                    glimpsed=tuple(p for p, all_of_it in shown if not all_of_it), by_line=command.by_line,
                    anywhere=command.anywhere or not command.whole, here=here,
                    unseen=command.unseen, derived=tuple(p for p in command.paths if p in command.derived - command.itself),
                    into=() if command.blind or command.bulk or command.edits_only or not command.unseen else
                    (*((p, True) for p in filled), *((p, not command.anywhere) for p, may_write in command.folders.items()
                                                     if may_write and p not in filled)),
                    direct=() if command.bulk or command.roams or command.builds else tuple(command.direct))


def _hook_plan(data):
    """Classify a hook payload (see HookPlan)."""
    tool, tool_input, cwd = _payload(data)
    if tool in ("Read", "Edit", "Write", "Grep"):
        return _file_plan(tool, tool_input, cwd)
    if tool == "apply_patch":
        command = _parse(tool, _command_text(tool_input), cwd)
        if command.paths:
            return HookPlan("write", list(command.paths), None, in_place=command.edits_only,
                            written=tuple(command.paths))
    if tool in _SHELL_TOOLS:
        return _shell_plan(tool, _command_text(tool_input), cwd)
    return _NOT_OURS


def _pure_delete_targets(data, folder=None):
    """Keys (_path_key) of the LaTeX files this tool call only deletes: Codex
    `*** Delete File:` lines, or rm / git rm / unlink / Remove-Item. A path
    the call may also write is not included, so `rm a.tex && echo x > a.tex`
    still counts as editing a.tex. A command that copies files, restores them
    from git or runs a script could put any file back, so it gets no exemption.
    A file that is moved counts too, unless it stays below `folder`.
    Used to let the agent delete the outdated local copy of a file that was
    deleted or renamed on Overleaf (deleting it cannot re-create it)."""
    tool, tool_input, cwd = _payload(data)
    if tool != "apply_patch" and tool not in _SHELL_TOOLS:
        return set()
    try:
        text = _command_text(tool_input)
        command = _parse(tool, text, cwd, named=bool(_LATEX_MENTION_RE.search(text)))
    except Exception:   # see _shell_plan
        return set()
    if command.may_restore:
        return set()
    stays = {source for sources, places in command.moves for source in sources
             if folder is None or any(_real_path(folder) in _real_path(p).parents for p in places)}
    return {_path_key(p) for p in command.deleted} - {_path_key(p) for p in [*command.kept, *stays]}
