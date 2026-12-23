#!/usr/bin/env python3
"""Do not read a vault note in fragments. Two events, one hook:

PreToolUse (Bash, PowerShell): refuses head / tail / sed -n / Get-Content -TotalCount / Select-Object
-First on a note inside the vault when the command's own input is the note ("head -5 note.md",
"Get-Content note.md | Select-Object -First 20"). A listing or a search that merely mentions a .md
name ("ls 20-29*/*.md | head -5", "git log -- x.md | head", "Select-String x note.md | select -First 3")
reads no note and is let through, and so is a .md file outside the vault (a task.md, a log, a report):
the path is resolved against the cwd and any cd earlier in the command; a path built from a variable
counts as inside when the vault is named in the command or is the cwd.

PostToolUse (Read): when the Read tool returned only part of a vault .md note (an offset or a limit
that stops before the last line, or more than the tool's 2000-line default), one line of context tells
Claude which lines it has and to read the rest before concluding. It works from tool_input and the file
on disk, not from the tool's output (the output's shape is not documented for hooks).

The entry session (cwd <SBK_HOME>/entry) routes work and looks things up: it may read part of an
append-only or index note (the JDex index, the 和 AI 協作 note, and the file names in config.json
"append_only") in either way without being told to read it whole; topic sessions still are.

Mode (see _common.mode): deny (default) | warn | log | off. In log mode nothing is shown to Claude.
Only runs when a vault is known (.sbk-vault).

The entry's Read of the user's to-do list (owner-todo.md in SBK_HOME) also gets report_notice's todo_checked note
(modes.todo_checked): rows asking him to send or pay whose 查核 does not cover what he would send. See todo_read().
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (SHELL_TOOLS, add_context, config, find_vault, home, log, mode, names,  # noqa: E402
                     pretool, read_input)

FRAGMENT = re.compile(
    r"(^|[\s|;&(])(head|tail)\b(?!\s*[=.])(?!\s+-[a-zA-Z]*f)"
    r"|(^|[\s|;&(])sed\s+(-[a-zA-Z]*\s+)*-n\b"
    r"|-(TotalCount|Tail|Head)\b|Select-Object\s+(-First|-Last)\b|\bselect\s+(-First|-Last)\b"
    r"|(^|[\s|;&(])awk\s+['\"]?\s*NR", re.I)
NOTE = re.compile(r"\.md\b", re.I)
# a command that reads the content of the file named in the same pipe stage
READER = re.compile(r"^\s*(?:[(&]\s*)?(cat|type|bat|less|more|head|tail|sed|awk|gc|get-content|"
                    r"select-string|sls)\b(?!\s*[=.])", re.I)
# a stage that searches: the pipeline is a lookup (like the Grep tool), not a read of the note
SEARCH = re.compile(r"^\s*(?:[(&]\s*)?(grep|egrep|fgrep|rg|findstr|select-string|sls)\b(?!\s*[=.])", re.I)
CD = re.compile(r"^\s*(?:cd|chdir|pushd|set-location|sl|push-location)\s+(?:/d\s+)?(?:-(?:literal)?path\s+)?"
                r"(.+?)\s*$", re.I)
MD_TOKEN = re.compile(r"\"([^\"]*?\.md)\"|'([^']*?\.md)'|([^\s\"'|;&()<>,]+\.md)\b", re.I)
READ_DEFAULT_LINES = 2000


def norm(s):
    return s.replace("\\", "/").lower().rstrip("/")


def reads_note_in_fragments(seg):
    """True when a stage of this pipeline reads a .md file and the pipeline cuts it short."""
    stages = seg.split("|")
    if not FRAGMENT.search(seg):
        return False
    if any(SEARCH.match(st) for st in stages):
        return False
    return any(NOTE.search(st) and READER.match(st) for st in stages)


def to_path(tok, base):
    """The path a command token names, or None when it cannot be known (a variable, an unknown cwd)."""
    t = tok.strip().strip("\"'")
    if "$" in t or "%" in t:
        return None
    t = t.replace("\\", "/")
    m = re.match(r"^/([a-zA-Z])(/|$)(.*)", t) if os.name == "nt" else None   # Git Bash: /d/x is D:/x
    if m:
        t = m.group(1) + ":/" + m.group(3)
    if t.startswith("~"):
        t = str(Path.home()).replace("\\", "/") + t[1:]
    if not re.match(r"^[a-zA-Z]:/", t) and not t.startswith("/"):
        if base is None:
            return None
        t = str(base).replace("\\", "/") + "/" + t
    return os.path.normpath(t)


def real(p):
    """The long, resolved form of a path (a short 8.3 name like ADMINI~1 and a link become the real one)."""
    try:
        return str(Path(p).resolve())
    except Exception:
        return str(p)


def under(p, folder):
    a, b = norm(real(p)), norm(str(folder))
    return a == b or a.startswith(b + "/")


def is_append_only(path):
    """An index or log note that is looked up by its latest lines, not read as a whole."""
    n = names()
    wanted = {n.get("index_note", ""), n.get("ai_note", "")}
    extra = config().get("append_only")
    if isinstance(extra, list):
        wanted.update(x for x in extra if isinstance(x, str))
    name = os.path.basename(str(path).replace("\\", "/"))
    return name in {w for w in wanted if w}


def in_entry(cwd):
    try:
        return Path(cwd).resolve() == (home() / "entry").resolve()
    except Exception:
        return False


def note_read(seg, base, vault, named, entry):
    """True when this fragment pipeline reads a note inside the vault that the session must read whole.
    named: the vault is the cwd or is named in the command, so a path that cannot be resolved counts."""
    found = False
    for st in seg.split("|"):
        if not (NOTE.search(st) and READER.match(st)):
            continue
        for g in MD_TOKEN.findall(st):
            found = True
            tok = next(x for x in g if x)
            p = to_path(tok, base)
            if p is None:
                if named:
                    return True
                continue
            if under(p, vault) and not (entry and is_append_only(p)):
                return True
    return not found and named


def pre_shell(data, m):
    cmd = str((data.get("tool_input") or {}).get("command", ""))
    cwd = data.get("cwd") or os.getcwd()
    found = find_vault(cwd)
    if not found or not NOTE.search(cmd):
        return
    vault = Path(real(found))
    try:
        base = Path(cwd).resolve()
    except Exception:
        base = None
    said = re.sub(r"(^|[\s\"'=(])/([a-z])/", r"\1\2:/", norm(cmd))
    named = (base is not None and under(base, vault)) or any(norm(str(v)) in said for v in (found, vault))
    entry = in_entry(cwd)
    for seg in re.split(r"&&|\|\||;|\n", cmd):
        c = CD.match(seg)
        if c:
            p = to_path(c.group(1), base)
            base = Path(p) if p else None
            continue
        if reads_note_in_fragments(seg) and note_read(seg, base, vault, named, entry):
            log("read_whole", "%s: %s" % (m, seg.strip()[:120]))
            if m in ("deny", "block"):
                pretool("deny", "Do not read a note in fragments. Use the Read tool on the whole "
                                "file (for a long one, read consecutive chunks until the last "
                                "line) before drawing any conclusion from it.")
            return


def count_lines(path):
    n = 0
    with open(path, "rb") as f:
        for _ in f:
            n += 1
    return n


def post_read(data, m):
    inp = data.get("tool_input") or {}
    raw = inp.get("file_path")
    if not raw or not str(raw).lower().endswith(".md"):
        return
    cwd = data.get("cwd") or os.getcwd()
    path = Path(raw)
    if not path.is_absolute():
        path = Path(cwd) / path
    vault = find_vault(path.parent if path.parent.exists() else cwd)
    if not vault:
        return
    try:
        path.resolve().relative_to(vault.resolve())
        total = count_lines(path)
    except Exception:
        return
    if in_entry(cwd) and is_append_only(path):
        return
    try:
        first = max(1, int(inp.get("offset") or 1))
        limit = int(inp.get("limit") or READ_DEFAULT_LINES)
    except (TypeError, ValueError):
        return
    last = min(total, first + limit - 1)
    if last >= total:
        return
    msg = ("[second-brain-kit] You have lines %d-%d of %d of %s. Read the rest (offset %d) before "
           "you conclude anything from this note." % (first, last, total, path.name, last + 1))
    log("read_whole", "%s: partial read %s %d-%d/%d" % (m, path.name, first, last, total))
    if m in ("deny", "block", "warn"):
        add_context("PostToolUse", msg)


def todo_read(data):
    """The entry read the user's to-do list (in SBK_HOME): before it passes a row on to him, report_notice's todo_checked
    names the rows asking him to send, paste, pay or submit whose 查核 does not cover what he would send (seen 11-26..28:
    he was told to send, then told not to). Rides on this Read hook, so no hook runs more often. True: it was that list."""
    raw = str((data.get("tool_input") or {}).get("file_path") or "")
    if "todo" not in Path(raw).name:
        return False
    from report_notice import TODO_FILES, check_note
    if Path(raw).name not in TODO_FILES:
        return False
    try:
        if not in_entry(data.get("cwd") or os.getcwd()) or Path(raw).resolve().parent != home().resolve():
            return True
        note = check_note(Path(raw).read_text(encoding="utf-8"), who="entry read")
    except Exception as e:
        log("read_whole", "todo check error: %r" % (e,))
        return True
    if note:
        add_context("PostToolUse", note)
    return True


def main():
    data = read_input()
    tool = data.get("tool_name")
    if data.get("hook_event_name") == "PostToolUse" and tool == "Read" and todo_read(data):
        return
    m = mode("read_whole", "deny")
    if m == "off":
        return
    if data.get("hook_event_name") == "PostToolUse":
        if tool == "Read":
            post_read(data, m)
    elif tool in SHELL_TOOLS:
        pre_shell(data, m)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("read_whole", "error: %r" % (e,))
    sys.exit(0)
