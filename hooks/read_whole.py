#!/usr/bin/env python3
"""Do not read a vault note in fragments. Two events, one hook:

PreToolUse (Bash, PowerShell, the desktop app's terminal tool): refuses head / tail / sed -n / awk NR /
cut -c / Get-Content -TotalCount / Select-Object -First / (Get-Content x)[n] on a note inside the vault
when the command's own input is the note ("head -5 note.md", "Get-Content note.md | Select-Object -First
20", "grep -n '' note.md | sed -n 20,90p"). A listing or a search that merely mentions a .md name
("ls 20-29*/*.md | head -5", "git log -- x.md | head", "Select-String x note.md | select -First 3",
"grep -n x note.md | cut -c1-200") reads no note and is let through (a grep for "" or "^" matches every
line, so it is a read, not a search), and so is a .md file outside the vault (a task.md, a log, a
report): the path is resolved against the cwd and any cd earlier in the command, and a variable set
earlier in the command (D="..."; $p = '...') is filled in; a path that still cannot be known counts as
inside when the vault is named in the command or is the current folder (a cd out of it, or to a folder
that cannot be known, ends that). Quotes are respected when the command is cut at && || ; | (an awk program
'NR>=3 && NR<=9' is one piece), and a heredoc's body is a program's text, not a command.

PreToolUse (WebFetch): from any folder, a prompt that asks for a page's exact words (verbatim, 原文, 逐字 ...) is refused
when the defuddle CLI is installed: WebFetch answers through a small model's summary, defuddle returns
the page itself. A PDF is let through, and so is a subagent without a shell (web-fetch, an agent whose
definition's tools leave out Bash and PowerShell): WebFetch is its only way to the page.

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
import shlex
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (SHELL_TOOLS, add_context, config, find_vault, home, log, mode, names,  # noqa: E402
                     pretool, read_input)

TERMINAL = "mcp__terminal__run_in_terminal"   # the desktop app's terminal tool: its cwd is in tool_input
FRAGMENT = re.compile(
    r"(^|[\s|;&(])(head|tail)\b(?!\s*[=.])(?!\s+-[a-zA-Z]*f)"
    r"|(^|[\s|;&(])sed\s+(-[a-zA-Z]*\s+)*-n\b"
    r"|-(TotalCount|Tail|Head)\b|\bselect(?:-object)?\s+-(First|Last|Skip|Index)\b"
    # Select-Object accepts limiting parameters in any order. Skip whole quoted arguments.
    r"""|(?:^|[|(&])\s*select(?:-object)?(?:\s+(?:[^\s|'"()]+|'(?:[^']|'')*'|"(?:[^"\x60]|\x60.)*"))*?"""
    r"\s+-(?:First|Last|Index|Skip(?:Last)?(?![\s:]+0(?:\s|$))|Unique(?=\s|$))\b"
    r"|(^|[\s|;&(])awk\s+['\"]?\s*NR"
    r"|(^|[\s|;&(])cut\b[^|]*?\s-[bc]\s*\d"
    r"|\(\s*(get-content|gc|cat|type)\b[^)]*\)\s*(\[|\.substring\s*\()", re.I)
NOTE = re.compile(r"\.md\b", re.I)
# a command that reads the content of the file named in the same pipe stage
READER = re.compile(r"^\s*(?:[(&]\s*)?(cat|type|bat|less|more|head|tail|sed|awk|cut|gc|get-content|"
                    r"select-string|sls)\b(?!\s*[=.])", re.I)
# ...or an index into the lines it read, anywhere in the stage: $t = (Get-Content x.md)[3..9] ($(cat x.md) alone is not)
SUBREAD = re.compile(r"\(\s*(get-content|gc|cat|type)\b[^)]*\)\s*(\[|\.substring\s*\()", re.I)
# a stage that searches: the pipeline is a lookup (like the Grep tool), not a read of the note
SEARCH = re.compile(r"^\s*(?:[(&]\s*)?(grep|egrep|fgrep|rg|findstr|select-string|sls)\b(?!\s*[=.])", re.I)
# ...unless its pattern matches every line ("", '', ^, .): grep -n "" x.md | sed -n 20,90p reads lines 20-90
# (with -l, -L, -c or -q it prints names, counts or nothing: still a lookup)
MATCH_ALL = re.compile(r"^\s*(?:[(&]\s*)?(?:grep|egrep|rg)\s+(?:-(?![a-zA-Z]*[lLcq])[a-zA-Z]+\s+)*(?:-e\s*)?"
                       r"(?:\"\"|''|\"\^\"|'\^'|\^|\"\.\"|'\.'|\.)(?=\s|$)", re.I)
CD = re.compile(r"^\s*(?:cd|chdir|pushd|set-location|sl|push-location)\s+(?:/d\s+)?(?:-(?:literal)?path\s+)?"
                r"(.+?)\s*$", re.I)
REDIRECT = re.compile(r"\s+\d?>>?\s*\S+(\s+\d?>&\d)?\s*$|\s+\d?>&\d\s*$")
MD_TOKEN = re.compile(r"\"([^\"]*?\.md)\"|'([^']*?\.md)'|([^\s\"'|;&()<>,]+\.md)\b", re.I)
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\r?\n|$)", re.S)
# a piece that only sets a variable to a plain string: D="D:/x" / export D=x (bash), $p = 'D:\x' (PowerShell)
ASSIGN = re.compile(r"^\s*(?:export\s+)?\$?([A-Za-z_]\w*)\s*=\s*(?:\"([^\"`]*)\"|'([^']*)'|([^\s\"'`$()]*))\s*$")
VAR = re.compile(r"\$\{(\w+)\}|\$(\w+)")
VERBATIM = re.compile(r"逐字|原句|原文|全文|整頁|原話|verbatim|word.for.word", re.I)
# Claude Code's own agent types, by whether they have a shell (a definition file of the same name wins)
NO_SHELL_AGENTS = {"web-fetch", "claude-code-guide", "statusline-setup"}
SHELL_AGENTS = {"general-purpose", "Explore", "Plan", "claude", "fork"}
READ_DEFAULT_LINES = 2000


def norm(s):
    return s.replace("\\", "/").lower().rstrip("/")


def split_outside_quotes(cmd, seps, backslash):
    """Cut cmd at any of seps that stands outside '...' and "..." (backslash escapes inside "..." in bash)."""
    out, cur, q, i = [], [], None, 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            cur.append(ch)
            if backslash and q == '"' and ch == "\\" and i + 1 < len(cmd):
                cur.append(cmd[i + 1])
                i += 2
                continue
            if ch == q:
                q = None
            i += 1
            continue
        if ch in "'\"":
            q = ch
            cur.append(ch)
            i += 1
            continue
        hit = next((s for s in seps if cmd.startswith(s, i)), None)
        if hit:
            out.append("".join(cur))
            cur = []
            i += len(hit)
            continue
        cur.append(ch)
        i += 1
    out.append("".join(cur))
    return out


def stages_of(seg, backslash=True):
    return split_outside_quotes(seg, ("|",), backslash)


def reads_note_in_fragments(seg, backslash=True):
    """True when a stage of this pipeline reads a .md file and the pipeline cuts it short."""
    if not FRAGMENT.search(seg):
        return False
    stages = stages_of(seg, backslash)
    # A known full read only proves a complete result if the following stages also pass it through.
    if (not FRAGMENT.search(stages[0]) or FULL_STAGE.fullmatch(stages[0].strip())) and all(
            FULL_STAGE.fullmatch(st.strip()) for st in stages[1:]):
        return False
    if any(SEARCH.match(st) and not matches_every_line(st) for st in stages):
        return False
    return any(NOTE.search(st) and is_reader(st) for st in stages)


FULL_STAGE = re.compile(r"""(?:sed\s+-n\s+(?:p|'p'|"p")|cut\s+-[bc]\s*1-)\s+(?:'[^']+'|"[^"$\x60]+"|[\w./\\:-]+)"""
                        r"|(?:get-content|gc)\s+(?:-literalpath\s+)?'(?:[^'\r\n]|'')+\.md'"
                        r"|(?:select-object|select)\s+-skip\s+0|out-string(?:\s+-stream)?", re.I)


def matches_every_line(st):
    match = MATCH_ALL.match(st)
    if not match:
        return False
    try:
        args = shlex.split(st)
    except ValueError:
        return True  # keep the existing verdict for ambiguous syntax
    options = args[1:args.index("--")] if "--" in args else args[1:]
    if any(re.search(r"[$*?{}\x60]", arg) for arg in options):
        return True
    flags = [arg for arg in options if arg.startswith("-")]
    if not all(re.fullmatch(r"-[Finhl]+|--fixed-strings|--files-with-matches", flag) for flag in flags):
        return True
    if any("l" in flag[1:] for flag in flags if not flag.startswith("--")) or "--files-with-matches" in flags:
        return False
    fixed = any("F" in flag for flag in flags) or "--fixed-strings" in flags
    return not (fixed and match.group().endswith(("^", "'^'", '"^"', ".", "'.'", '"."')))


def is_reader(st):
    # A literal example of a nested read in a printed string does not open a file.
    if re.fullmatch(r"\s*Write-Output\s+'(?:[^']|'')*'\s*", st, re.I):
        return False
    return bool(READER.match(st) or SUBREAD.search(st) or matches_every_line(st))


def expand(t, env):
    """Fill in the variables the command set earlier (env); the others stay as they are."""
    return VAR.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), t) if env and "$" in t else t


def to_path(tok, base, env=None):
    """The path a command token names, or None when it cannot be known (a variable it did not set, an unknown cwd)."""
    t = expand(tok.strip().strip("\"'"), env)
    if "$" in t or "%" in t:
        return None
    t = t.replace("\\", "/")
    m = re.match(r"^/([a-zA-Z])(/|$)(.*)", t)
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
    if name and name in wanted:
        return True
    for w in wanted:
        if w and os.path.normcase(w) == os.path.normcase(name):
            # Windows also supports case-sensitive directories. Confirm both spellings name the same file.
            try:
                if os.path.samefile(path, os.path.join(os.path.dirname(path), w)):
                    return True
            except (OSError, ValueError):
                pass
    return False


def in_entry(cwd):
    try:
        return Path(cwd).resolve() == (home() / "entry").resolve()
    except Exception:
        return False


def note_read(seg, base, vault, named, entry, backslash=True, env=None):
    """True when this fragment pipeline reads a note inside the vault that the session must read whole.
    named: the vault is the cwd or is named in the command, so a path that cannot be resolved counts."""
    found = False
    for st in stages_of(seg, backslash):
        if not (NOTE.search(st) and is_reader(st)):
            continue
        for g in MD_TOKEN.findall(st):
            found = True
            tok = next(x for x in g if x)
            p = to_path(tok, base, env)
            if p is None:
                if named:
                    return True
                continue
            if under(p, vault) and not (entry and is_append_only(p)):
                return True
    return not found and named


def pre_shell(data, m):
    tool = data.get("tool_name")
    inp = data.get("tool_input") or {}
    cmd = HEREDOC.sub("\n", str(inp.get("command", "")))
    cwd = (inp.get("cwd") if tool == TERMINAL else None) or data.get("cwd") or os.getcwd()
    found = find_vault(cwd)
    if not found or not NOTE.search(cmd):
        return
    vault = Path(real(found))
    try:
        base = Path(cwd).resolve()
    except Exception:
        base = None
    said = re.sub(r"(^|[\s\"'=(])/([a-z])/", r"\1\2:/", norm(cmd))
    said = any(norm(str(v)) in said for v in (found, vault))
    start_in = base is not None and under(base, vault)
    entry = in_entry(cwd)
    bs = tool != "PowerShell"   # in PowerShell a backslash is a path separator, not an escape
    env = {}
    for seg in split_outside_quotes(cmd, ("&&", "||", ";", "\n"), bs):
        a = ASSIGN.match(seg)
        if a:
            env[a.group(1)] = expand(next((x for x in a.groups()[1:] if x is not None), ""), env)
            continue
        c = CD.match(seg)
        if c:
            p = to_path(REDIRECT.sub("", c.group(1)), base, env)
            base = Path(p) if p else None
            continue
        # the vault counts as named while the command names it or the current folder is in it: a cd out of it, or to
        # a folder that cannot be known ("$TEMP/x", where the replay found no read of a note), ends that
        named = said or (base is not None and under(base, vault))
        seg = expand(seg, env)   # a note path kept in a variable: n="x.md"; head -5 "$n"
        if reads_note_in_fragments(seg, bs) and note_read(seg, base, vault, named, entry, bs, env):
            log("read_whole", "%s: fragment read" % m)
            if m in ("deny", "block"):
                pretool("deny", "Do not read a note in fragments. Use the Read tool on the whole "
                                "file (for a long one, read consecutive chunks until the last "
                                "line) before drawing any conclusion from it.")
            return


def agent_tools(name, cwd):
    """The tools line of the agent definition called name (in the user's and the project's agents folders):
    "" when it names none (all tools), None when there is no such definition."""
    dirs = [Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "agents"]
    for d in (cwd, os.environ.get("CLAUDE_PROJECT_DIR")):
        if d:
            dirs.append(Path(d) / ".claude" / "agents")
    for d in dirs:
        try:
            files = sorted(d.glob("*.md"))
        except OSError:
            continue
        for f in files:
            try:
                fm = re.match(r"---\s*\n(.*?)\n---", f.read_text(encoding="utf-8", errors="replace")[:4000], re.S)
            except OSError:
                continue
            if fm and re.search(r"^name:\s*['\"]?%s['\"]?\s*$" % re.escape(name), fm.group(1), re.M):
                t = re.search(r"^tools:[ \t]*(.*(?:\n[ \t]+-.*)*)", fm.group(1), re.M)
                return t.group(1) if t else ""
    return None


def has_shell(data):
    """Whether whoever makes this call can run defuddle: the main conversation can; a subagent only when its
    tools include Bash or PowerShell. An agent type with no definition found and not known is taken as without."""
    t = data.get("agent_type")
    if not t:
        return True
    if t in NO_SHELL_AGENTS:
        return False
    tools = agent_tools(str(t), data.get("cwd"))
    if tools is None:
        return t in SHELL_AGENTS
    return not tools.strip() or bool(re.search(r"\b(Bash|PowerShell)\b", tools))


def pre_webfetch(data, m):
    """WebFetch hands the page to a small model and returns its answer: asked for the exact words it still
    paraphrases. With defuddle installed, the page itself is one Bash call away."""
    inp = data.get("tool_input") or {}
    if not VERBATIM.search(str(inp.get("prompt") or "")):
        return
    if re.search(r"\.pdf(?:$|[?#])", str(inp.get("url") or ""), re.I) or not shutil.which("defuddle"):
        return
    if not has_shell(data):
        return
    log("read_whole", "%s: webfetch verbatim" % m)
    if m in ("deny", "block"):
        pretool("deny", "WebFetch returns a small model's summary of the page, not its words. For the exact "
                        "text run `defuddle parse <url> --md -o <file>` in Bash and Read the file; use a browser "
                        "only when the page needs a login or does not load that way.")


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
    elif tool in SHELL_TOOLS or tool == TERMINAL:
        pre_shell(data, m)
    elif tool == "WebFetch":
        pre_webfetch(data, m)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("read_whole", "error: %r" % (e,))
    sys.exit(0)
