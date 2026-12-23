#!/usr/bin/env python3
"""PreToolUse hook (Bash, PowerShell, Write, Edit, MultiEdit): ask before things that are hard to undo.

Shell:  the Bash and the PowerShell tool (on Windows Claude uses PowerShell): git push, skipping git
        hooks (--no-verify, commit -n, core.hooksPath), destructive git (reset --hard, clean -f, checkout -- x,
        restore, branch -D, stash drop/clear), recursive deletes (rm -r, find -delete, xargs rm, rmtree,
        rsync --delete, Remove-Item/ri/del/rd -Recurse, rmdir /s); a protected file, or a whole note, that a
        command overwrites (>, mv, cp, tee, truncate, sed -i, Set-Content), and a folder of notes it moves.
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import SHELL_TOOLS, find_vault, home, log, mode, names, pretool, read_input  # noqa: E402

# git and its global options (-C dir, -c k=v, --git-dir=x). The bounded {0,999} keeps a very long line inside the
# hook's time limit: past it Claude Code lets the call run.
G = r"\bgit\s+(?:(?:-[Cc]|--git-dir|--work-tree)\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+|-\S+\s+)*"
BASH_RULES = [
    (re.compile(G + r"push\b"), "git push publishes work outside this machine."),
    (re.compile(r"--no-verify\b|--no-gpg-sign\b|commit\.gpgsign\s*=\s*false|\s-c\s+['\"]?core\.hookspath\s*="
                r"|\bconfig\s.{0,999}\bcore\.hookspath\s+(?!['\"]?scripts\b)[^\s|>]"
                r"|" + G + r"commit\b.{0,999}\s-[aqsevz]*n", re.I), "This skips the git safety hooks."),
    (re.compile(G + r"(?:reset\b.{0,999}\s--hard\b|clean\b.{0,999}\s(?:-[a-zA-Z]*f|--force)"
                r"|checkout\b.{0,999}\s(?:--\s|\.(?:\s|$))|restore\s(?!.{0,999}--staged)"
                r"|branch\s.{0,999}-D\b|stash\s+(?:drop|clear)\b)"),
     "This git command throws work away."),
    (re.compile(r"(?<![\w.-])rm\s(?:[^|]{0,999}\s)?(?:-[dfirv]*r[dfirv]*|--recursive)(?![\w-])"
                r"|\bRemove-Item\b[^\n]*-Recurse|\brmdir\s+/s\b|\bdel\s+/s\b|\brd\s+/s\b"
                r"|(?<![\w.-])(?:ri|del|erase|rm|rmdir|rd)\s(?:[^|]{0,999}\s)?-r(?:ecurse)?\b"
                r"|\bfind\s.{0,999}\s-delete\b|\bfind\s.{0,999}\s-exec(?:dir)?\s+(?:\S*/)?(?:rm|shred)\b"
                r"|\bxargs\s+(?:-\S+\s+(?:(?:\d+|\{\}|%|'[^']*'|\"[^\"]*\")\s+)?)*(?:\S*/)?rm\b"
                r"|\brmtree\s*\(|\brsync\s.{0,999}\s--del", re.I),
     "This deletes a whole folder tree."),
]
MESSAGE = re.compile(r"(\s(?:-[aqsev]*m|--message|--grep)[ =]?)(?:'[^']*'|\"[^\"`$]*\")")   # text, not a command
HEREDOC = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*\n).*?\n[ \t]*\3[ \t]*(?=\r?\n|$)", re.S)
# what a command does to the files it names; PowerShell's names beside the Unix ones
MOVES, COPIES = {"mv", "move-item", "mi", "move"}, {"cp", "copy-item", "cpi", "copy"}
DELETES = {"rm", "remove-item", "ri", "del", "erase"}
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


def check_bash(cmd, cwd=None, powershell=False):
    rules = True
    # Only exempt a standalone preview with literal flags understood by both shells.
    if re.fullmatch(r"[ \t]*git[ \t]+clean(?:[ \t]+(?:-[dfnxX]+|--dry-run))+[ \t]*", cmd):
        rules = not any("n" in flag for flag in cmd.split()[2:])
    for seg in re.split(r"&&|\|\||;|\n", MESSAGE.sub(r"\1''", cmd)) if rules else ():
        for rx, why in BASH_RULES:
            if rx.search(seg):
                return decide(why + " Command: " + seg.strip()[:160])
    for path, whole in dict.fromkeys(shell_targets(cmd, cwd or os.getcwd(), powershell)):
        try:
            why = protected_file(path)
            if not why and whole and in_vault(path) and (path.is_dir() or long_note(path)):
                why = ("This command replaces a whole note, or moves a folder of notes: %s. "
                       "To change part of a note use the Edit tool." % path.name)
        except (OSError, ValueError):   # not a path at all
            continue
        if why:
            return decide(why)


def shell_targets(cmd, cwd, powershell=False):
    """[(path, whole)] a shell command overwrites, moves or removes; whole False: edited in place, or one file."""
    cmd = HEREDOC.sub(r"\1", cmd)      # the text of a heredoc is content, not commands
    if powershell:
        cmd = cmd.replace("\\", "/")
    lx = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n")
    lx.whitespace, lx.whitespace_split, lx.commenters = " \t\r", True, ""
    try:
        words = list(lx)
    except ValueError:      # an open quote
        words = re.sub(r"[;|&()\n]|>+", r" \g<0> ", cmd.replace("'", "").replace('"', "")).split(" ")
    out, seg, base, redirect = [], [], Path(cwd), False

    def paths(w):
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
            while seg and (seg[0] in ("sudo", "env", "command") or "=" in seg[0]):
                seg.pop(0)
            name = os.path.basename(seg[0]).lower() if seg else ""
            args, opts = [x for x in seg[1:] if x[:1] != "-"], [x.lower() for x in seg[1:] if x[:1] == "-"]
            seg = []
            if name in ("cd", "set-location") and args:
                base = paths(args[0])[0]
            elif name in MOVES | COPIES and len(args) > 1:
                src, dst = [p for x in args[:-1] for p in paths(x)], paths(args[-1])[0]
                out += [(dst / p.name if dst.is_dir() else dst, True) for p in src]
                out += [(p, p.is_dir()) for p in src if name in MOVES]
            elif name in DELETES or name == "sed" and any(x.startswith(("-i", "--in-place")) for x in opts):
                for x in args:
                    ps = paths(x)
                    out += [(p, name != "sed" and len(ps) > 1) for p in ps]
            elif name in WRITES and not {"-a", "--append", "-append"} & set(opts):
                out += [(p, True) for x in args for p in paths(x)]
        elif redirect and w:
            out, redirect = out + [(p, True) for p in paths(w)], False
        elif w:
            seg.append(w)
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
    try:
        check()
    except Exception as e:
        decide("The safety check itself failed (%r), so this call was not checked." % (e,))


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
