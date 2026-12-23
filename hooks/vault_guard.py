#!/usr/bin/env python3
"""PreToolUse hook (Bash, PowerShell, Write, Edit, MultiEdit): ask before things that are hard to undo.

Shell:  the Bash and the PowerShell tool (on Windows Claude uses PowerShell): git push, skipping git
        hooks (--no-verify, commit -n, core.hooksPath), destructive git (reset --hard, clean -f, checkout -- x,
        restore, branch -D, stash drop/clear), recursive deletes (rm -r, find -delete, xargs rm, rmtree,
        rsync --delete, Remove-Item/ri/del/rd -Recurse, rmdir /s); a protected file, or a whole note, that a
        command overwrites, deletes or moves away (>, mv, cp, rm, tee, truncate, sed -i, Set-Content, code that
        writes files), and a folder of notes it moves. Text a command only prints or searches for is not a command.
Files:  the vault's protected files (AGENTS.md, CLAUDE.md, the rules folder 01 規則, scripts/,
        .sbk-vault, .git/ and any prefix listed in <vault>/.sbk-protect), Claude's own settings / CLAUDE.md, and a Write
        that would replace most of an existing vault note with something much shorter.

Mode (see _common.mode): ask (default) | deny | log | off. When the check itself breaks it asks too: the other
hooks may go quiet, this one may not (run.sh does the same when Python or this file is missing). It reads text,
so it stops slips, not somebody who hides a command on purpose.
"""
import glob
import os
import re
import shlex
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import SHELL_TOOLS, find_vault, home, log, mode, names, pretool, read_input  # noqa: E402

# git and its global options (-C dir, -c k=v, --git-dir=x). The bounded {0,999} keeps a very long line inside the
# hook's time limit: past it Claude Code lets the call run.
G = r"\bgit\s+(?:(?:-[Cc]|--git-dir|--work-tree)\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+|-\S+\s+)*"
BASH_RULES = [
    (re.compile(G + r"push\b(?!.{0,999}\s--dry-run(?![\w=-]))"), "git push publishes work outside this machine."),
    (re.compile(r"--no-verify\b|--no-gpg-sign\b|commit\.gpgsign\s*=\s*false|\s-c\s+['\"]?core\.hookspath\s*="
                r"|\bconfig\s.{0,999}\bcore\.hookspath\s+(?!['\"]?scripts\b)[^\s|>]"
                r"|" + G + r"commit\b.{0,999}\s-[aqsevz]*n", re.I), "This skips the git safety hooks."),
    (re.compile(G + r"(?:reset\b.{0,999}\s--hard\b|clean\b.{0,999}\s(?:-[a-zA-Z]*f|--force)"
                r"|checkout\b.{0,999}\s(?:--\s|-f\b|--force\b|\.(?:\s|$)|\S*\.md['\"]?(?:\s|$))"
                r"|switch\b.{0,999}\s(?:-f|--force|--discard-changes)\b"
                r"|restore\s(?:(?!.{0,999}(?:--staged|-S)\b)|.{0,999}(?:--worktree|-S?W)\b)"
                r"|branch\s.{0,999}(?:-D\b|--delete\s+(?:-f|--force)\b)|stash\s+(?:drop|clear)\b"
                r"|worktree\s+remove\s.{0,999}(?:-f|--force)\b|reflog\s+expire\b|update-ref\s+-d\b)"),
     "This git command throws work away."),
    (re.compile(r"(?<![\w.-])rm\s(?:[^|]{0,999}\s)?(?:-[dfirv]*r[dfirv]*|--recursive)(?![\w-])"
                r"|\bRemove-Item\b[^\n]*-Recurse|\brmdir\s+/s\b|\bdel\s+/s\b|\brd\s+/s\b"
                r"|(?<![\w.-])(?:ri|del|erase|rm|rmdir|rd)\s(?:[^|]{0,999}\s)?-r(?:ecurse)?\b"
                r"|\bfind\s.{0,999}\s-delete\b|\bfind\s.{0,999}\s-exec(?:dir)?\s+(?:\S*/)?(?:rm|shred|mv|truncate|unlink)\b"
                r"|\bfind\s.{0,999}\s-exec(?:dir)?\s+(?:ba)?sh\s+-c\s.{0,999}\brm\s"
                r"|\bxargs\s+(?:-\S+\s+(?:(?:\d+|\{\}|%|'[^']*'|\"[^\"]*\")\s+)?)*(?:\S*/)?rm\b"
                r"|\brmtree\s*\(|\brsync\s.{0,999}\s--(?:del|remove-source)", re.I),
     "This deletes a whole folder tree."),
]
MESSAGE = re.compile(r"(\s(?:-[aqsev]*m|--message|--grep)[ =]?)(?:'[^']*'|\"[^\"`$]*\")")   # text, not a command
HEREDOC = re.compile(r"((?<!<)<<-?\s*(['\"]?)(\w+)\2[^\n]*\n).*?\n[ \t]*\3[ \t]*(?=\r?\n|$)", re.S)
RUNS = re.compile(r"\b(?:python[\d.]*|py|node|perl|ruby|(?:ba|z)?sh|ssh)\b")   # reads a heredoc as code
QUOTED = re.compile(r"\\.|(?:^|(?<=\s))#[^\n]*|'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S)
TALK = re.compile(r"\s*(?:(?:do|then|else|sudo|git)\s+)*(?:echo|printf|[ef]?grep|rg|ag|gh)\s")
# ... unless what echo or grep prints is then run: piped into an interpreter, or written into a script
FED = re.compile(r"[^\n]*?(?:\|\s*(?:sudo\s+|env\s+)*(?:\S*/)?(?:python[\d.]*|py|node|perl|ruby|(?:ba|z|da)?sh|ssh|xargs)\b"
                 r"|>\s*\S*\.(?:sh|bash|py|js|ps1|bat|cmd)\b)")
SCRATCH = re.compile(r"(?:.*/)?(?:node_modules|__pycache__|\.(?:pytest|mypy|ruff)_cache|\.venv|\.next|dist)/?")
PREFIX = {"sudo", "env", "command", "export", "time", "timeout", "nohup", "do", "then", "else", "if", "while", "{", "!"}
CUTS = re.compile(r"(\d+,(\$|\d+))?d|(1,\$)?s(.)\^?\.\*\$?\4\4g?")     # a sed script that drops lines wholesale
VAR = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
# Python / node code that overwrites, deletes or moves a file: with its name written in the call, or any other way
NAMED = re.compile(r"""(?:\bopen\(\s*(['"])([^'"\n]+)\1\s*,\s*(?:mode=)?['"]w|Path\(\s*(['"])([^'"\n]+)\3\s*\)\.(?:write_text|write_bytes|unlink)\("""
                   r"""|(?:os\.(?:remove|unlink)|shutil\.move|writeFileSync|unlinkSync|rmSync)\(\s*(['"])([^'"\n]+)\5)""")
CHANGES = re.compile(r"""\bopen\([^()\n]*,\s*(?:mode=)?['"]w|\.write_(?:text|bytes)\(|\.unlink\(|\bos\.(?:remove|unlink)\(|\bshutil\.move\(""")
CODE = re.compile(r"\b(?:python[\d.]*|py|node|perl|ruby)(?:\.exe)?[\"']?\s(?:[^\n|;]{0,300}?\s)?-[a-zA-Z]*[ce]\s+(?:'([^']*)'|\"((?:\\.|[^\"\\])*)\")", re.S)
# what a command does to the files it names; PowerShell's names beside the Unix ones
MOVES, COPIES = {"mv", "move-item", "mi", "move"}, {"cp", "copy-item", "cpi", "copy", "install", "ln", "rsync"}
DELETES = {"rm", "remove-item", "ri", "del", "erase", "unlink"}
WRITES = {"truncate", "shred", "tee", "set-content", "clear-content", "clc", "out-file"}


def default_protected():
    n = names()
    return ["AGENTS.md", "CLAUDE.md", "scripts/", ".sbk-vault", ".sbk-protect", ".git/", "%s/%s/" % (n["sys_dir"], n["rules_dir"])]


def norm(p):
    return str(p).replace("\\", "/")


def decide(reason):
    m = mode("vault_guard", "ask")
    log("vault_guard", "%s: %s" % (m, reason))
    if m in ("ask", "deny"):
        pretool(m, reason)


def strip_text(cmd):
    """The command without what is only text: comments, heredocs no interpreter reads, words given to echo or grep."""
    def body(m):
        line = cmd[max(0, m.start() - 300):m.start()].rsplit("\n", 1)[-1] + m.group(1)
        return m.group(0) if RUNS.search(line) else m.group(1)
    cmd, out, last = HEREDOC.sub(body, cmd), "", 0
    for m in QUOTED.finditer(cmd):
        out, last, t = out + cmd[last:m.start()], m.end(), m.group(0)
        if t[0] == "#" or t[0] in "'\"" and not (t[0] == '"' and ("$(" in t or "`" in t)) \
                and TALK.match(re.split(r"[;|&(\n]", out[-999:])[-1]) and not FED.match(cmd, last):
            t = "" if t[0] == "#" else "''"
        out += t
    return out + cmd[last:]


def inline_code(cmd):
    """The program text a command hands to an interpreter: heredocs it reads (not one saved to a file) and -c / -e texts."""
    out = []
    for m in HEREDOC.finditer(cmd):
        line = re.split(r"[;|&(\n]", cmd[:m.start()][-300:])[-1]
        if RUNS.search(line) and not re.match(r"\s*(?:cat|tee)\b", line) or FED.match(m.group(1)):
            out.append(m.group(0))
    return "\n".join(out + [x or y for x, y in CODE.findall(HEREDOC.sub(r"\1", cmd))])


def only_scratch(seg, cwd):
    """An rm whose every target is a temporary folder, or one that a build makes again."""
    m = re.fullmatch(r"\s*rm(?:\s+-[\w-]+)+((?:\s+[\w./*-]+)+)\s*", seg)
    vault = str((find_vault(cwd) or Path(cwd)).resolve()) + "/"
    return bool(m) and all(".." not in t and (SCRATCH.fullmatch(t) and not (t.strip("/").endswith("dist") and in_vault(Path(cwd, t))) or re.match(r"/tmp/\w", t) and not in_vault(Path(t))
                           and not vault.startswith(t.split("*")[0])) for t in m.group(1).split())


def check_bash(cmd, cwd=None, powershell=False):
    rules = True
    # Only exempt a standalone preview with literal flags understood by both shells.
    if re.fullmatch(r"[ \t]*git[ \t]+clean(?:[ \t]+(?:-[dfnxX]+|--dry-run))+[ \t]*", cmd):
        rules = not any("n" in flag for flag in cmd.split()[2:])
    if not powershell:
        cmd = cmd.replace("\\\n", " ")
    text = MESSAGE.sub(r"\1''", cmd if powershell else strip_text(cmd))
    for seg in re.split(r"&&|\|\||;|\n", text) if rules else ():
        for rx, why in BASH_RULES:
            if rx.search(seg) and not only_scratch(seg, cwd or os.getcwd()):
                return decide(why + " Command: " + seg.strip()[:160])
    for path, whole in dict.fromkeys(shell_targets(cmd, cwd or os.getcwd(), powershell)):
        try:
            why = protected_file(path)
            if not why and whole and in_vault(path) and (path.is_dir() or long_note(path)):
                why = ("This command replaces, deletes or moves away a whole note or a folder of notes: %s. "
                       "To change part of a note use the Edit tool." % path.name)
        except (OSError, ValueError):   # not a path at all
            continue
        if why:
            return decide(why)


def shell_targets(cmd, cwd, powershell=False):
    """[(path, whole)] a shell command overwrites, moves or removes; whole False: edited in place, or one file."""
    raw, cmd = cmd, HEREDOC.sub(r"\1", cmd)      # the text of a heredoc is content, not commands
    if powershell:
        cmd = cmd.replace("\\", "/")
    lx = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n")
    lx.whitespace, lx.whitespace_split, lx.commenters = " \t\r", True, ""
    try:
        words = list(lx)
    except ValueError:      # an open quote
        words = re.sub(r"[;|&()\n]|>+", r" \g<0> ", cmd.replace("'", "").replace('"', "")).split(" ")
    out, seg, base, redirect = [], [], Path(cwd), False
    known = {}      # shell variables set in this command

    def values(w):
        m = VAR.search(w)
        vals = known.get(m.group(1) or m.group(2)) if m else None
        return [w[:m.start()] + v + w[m.end():] for v in vals] if vals else [w]

    def paths(w):
        return [p for v in values(w) for p in path(v)]

    def path(w):
        w = re.sub(r"^(?:\$HOME|\$\{HOME\}|\$env:USERPROFILE)(?=/|$)", "~", w, flags=re.I)
        if os.name == "nt":     # Git Bash: /d/notes
            w = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:", w)
        w = str(base / os.path.expanduser(w))
        return [Path(x) for x in (glob.glob(w) if glob.has_magic(w) else []) or [w]]
    for w in words + ["\n"]:
        if w and not set(w) - set("();<>|&\n"):
            redirect = ">" in w and ">>" not in w
            if redirect or not set(w) & set("();|&\n"):
                continue
            while seg and (seg[0] in PREFIX or "=" in seg[0] or seg[0].isdigit()):
                var, eq, val = seg.pop(0).partition("=")
                if eq:
                    known[var] = values(val)
            if seg[:1] == ["for"]:
                known[seg[1] if len(seg) > 1 else ""] = [v for x in seg[3:] for v in values(x)][:99]
            name = os.path.basename(seg[0]).lower() if seg else ""
            args, opts = [x for x in seg[1:] if x[:1] != "-"], [x.lower() for x in seg[1:] if x[:1] == "-"]
            if name in ("sort", "curl", "wget", "pandoc"):
                out += [(p, True) for o, x in zip(seg, seg[1:]) if re.fullmatch(r"-[a-zA-Z]*[oO]|--output", o) for p in paths(x)]
            seg = []
            if name in ("cd", "set-location") and args:
                base = paths(args[0])[0]
            elif name in MOVES | COPIES and len(args) > 1:
                src, dst = [p for x in args[:-1] for p in paths(x)], paths(args[-1])[0]
                out += [(dst / p.name if dst.is_dir() else dst, True) for p in src]
                out += [(p, p.is_dir() or not in_vault(dst)) for p in src if name in MOVES]
            elif name in ("bash", "sh", "zsh") and args and any(re.fullmatch(r"-[a-z]*c", x) for x in opts):
                out += shell_targets(args[0], base)
            elif name == "dd":
                out += [(p, True) for x in args if x.startswith("of=") for p in paths(x[3:])]
            elif name in DELETES or name in ("sed", "perl") and any(re.match(r"-[a-z]*i|--in-place", x) for x in opts):
                whole = name in DELETES or any(re.match(r"-[a-z]*n", x) for x in opts) or bool(args and CUTS.fullmatch(args[0]))
                out += [(p, whole) for x in args for p in paths(x)]
            elif name in WRITES and not {"-a", "--append", "-append"} & set(opts):
                out += [(p, True) for x in args for p in paths(x)]
        elif redirect and w:
            out, redirect = out + [(p, True) for p in paths(w)], False
        elif w:
            seg.append(w)
    raw = raw if powershell else inline_code(raw)
    if CHANGES.search(raw) or NAMED.search(raw):
        out += [(p, True) for m in NAMED.finditer(raw) for p in paths(m.group(2) or m.group(4) or m.group(6))]
        # a name in a variable: a note the code names may be the one, unless the code changes a part of what it read;
        # a folder only when the code deletes or moves
        if len(NAMED.findall(raw)) < len(CHANGES.findall(raw)) and not re.search(r"\.replace\(|\bre\.subn?\(", raw):
            gone = re.search(r"\.unlink\(|\bos\.(?:remove|unlink)\(|\bshutil\.move\(", raw)
            out += [(p, True) for _, x in re.findall(r"""(['"])([^'"\n]{1,200})\1""", raw) if x.strip(" ./") for p in paths(x)
                    if p.suffix == ".md" or gone and p.is_dir()]
    return out


def long_note(path):
    return path.suffix == ".md" and path.is_file() and len(path.read_bytes().splitlines()) >= 8


def vault_of(path):
    return find_vault(path if path.is_dir() else path.parent)


def in_vault(path):
    """The path inside the notes folder ("." = the folder itself), or None."""
    vault = vault_of(path)
    try:
        return norm(path.resolve().relative_to(vault.resolve())) if vault else None
    except (OSError, ValueError):
        return None


def protected_file(path):
    """Why this file is protected, or None."""
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    real = path.resolve()
    if real.is_file() and real in [p.resolve() for p in (home() / "config.json", claude / "settings.json",
                                                         claude / "CLAUDE.md")]:
        return "This changes the safety checks' own settings or Claude's rules: " + path.name
    rel = in_vault(path)
    for p in protected_list(vault_of(path)) if rel else ():
        if rel == p.rstrip("/") or (p.endswith("/") and rel.startswith(p)):
            return "Protected vault file: " + rel


def protected_list(vault):
    items = default_protected()
    try:
        for line in (vault / ".sbk-protect").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                items.append(norm(line))
    except Exception:
        pass
    return items


def check_file(tool, inp, cwd):
    raw = inp.get("file_path") or inp.get("notebook_path")
    if not raw:
        return
    path = Path(raw)
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        path = path.resolve()
    except Exception:
        return
    why, rel = protected_file(path), in_vault(path)
    if why:
        return decide(why)
    if not rel:
        return
    if tool == "Write" and path.suffix == ".md" and path.exists():
        try:
            old = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return
        new = str(inp.get("content", "")).splitlines()
        if len(old) >= 8 and len(new) < len(old) * 0.5:
            return decide("Writing this would replace %d lines of %s with %d. Edit the parts that "
                          "change instead of rewriting the note." % (len(old), rel, len(new)))


def main():
    if mode("vault_guard", "ask") == "off":
        return
    late = threading.Timer(7, too_slow)     # Claude Code stops a hook after 10 s and lets the call run
    late.daemon = True
    late.start()
    try:
        check()
    except Exception as e:
        decide("The safety check itself failed (%r), so this call was not checked." % (e,))
    late.cancel()


def too_slow():
    decide("The safety check took too long, so this call was not checked.")
    os._exit(0)


def check():
    data = read_input()
    tool = data.get("tool_name", "")
    inp = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()
    if tool in SHELL_TOOLS:
        check_bash(str(inp.get("command", "")), cwd, tool == "PowerShell")
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        check_file(tool, inp, cwd)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("vault_guard", "error: %r" % (e,))
    sys.exit(0)
