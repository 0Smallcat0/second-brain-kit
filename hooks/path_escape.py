#!/usr/bin/env python3
"""PreToolUse hook (Bash): a Windows path inside an ordinary string of inline code.

The Bash tool halves every doubled backslash before the shell sees it, and Python reads backslash-a, -f,
-t, -U, -1... in an ordinary (non-raw) string as escapes. So a Windows path written into a string of code
that goes in through the command itself (a heredoc fed to python/node/perl, a .py file written by a
heredoc, `python -c "..."`) comes out with control characters (a bell, a form feed, a tab) or a
unicodeescape SyntaxError. The same mistake came back 14 times from 2026-11-26 to 12-01 although a rule
against it was written into the topic files after the second one.
Left alone: a path given as a command argument (`python x.py "C:\\a"`), a path in a raw string r"...",
a path in a comment, a heredoc fed to a program that does not read escapes (cat, tee to a .md).
What to do instead: write the script with the Write tool and run the file, or write the path with
forward slashes.
Modes (config.json modes.path_escape): off; log (default: write what it would refuse to
<SBK_HOME>/logs/path_escape.log); deny (refuse the call and say what to do instead).
    python path_escape.py --replay <transcript.jsonl>...   list each command of past conversations it would refuse
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import iter_records, log, mode, pretool, read_input  # noqa: E402

# a drive path, not a "\n" that follows "e:" in some text: a doubled backslash, or a segment of 2+ chars
DRIVE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(\\\\|\\[A-Za-z0-9_$.~-]{2,}|\\[A-Za-z0-9_$.~-]\\)")
INTERP = re.compile(r"(^|[\s|;&(/\\])(python[0-9.]*|py|node|perl)(\.exe)?(?=[\s;|&)]|$)", re.I)
PY_TARGET = re.compile(r"(>>?|\btee(\s+-a)?)\s*['\"]?[^\s'\"|;&]+\.(py|js|pl)\b", re.I)
HEREDOC = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
STAGE_START = re.compile(r".*(\$\(|`|\|\||&&|[|;(])")


def heredoc_is_code(line, m):
    """True when the program that reads this heredoc runs it as code: python/node/perl read it,
    or cat/tee pipe it into one or write it to a .py/.js/.pl file. A heredoc read by cat inside
    $(...) as the text of an argument (a commit message, --evidence) is not code."""
    before = line[:m.start()]
    s = STAGE_START.match(before)
    stage = before[s.end():] if s else before
    after = line[m.end():]
    if INTERP.search(stage):
        return True
    if PY_TARGET.search(stage) or PY_TARGET.search(after.split("|")[0]):
        return True
    piped = after.split(")")[0]
    return "|" in piped and bool(INTERP.search(piped.split("|", 1)[1]))
DASH_C = re.compile(r"(^|[\s|;&(/\\])(python[0-9.]*|py)(\.exe)?\s(?:[^\n|;&'\"]*?\s)?-c\s+(['\"])", re.I)

REASON = ("A Windows path sits inside an ordinary string of inline code (a heredoc or -c): the Bash tool "
          "halves every doubled backslash and Python turns \\a \\f \\t \\U \\1... into control characters "
          "or a SyntaxError (14 times 11-26..12-01). Write the script with the Write tool and run the file, "
          "or write the path with forward slashes (C:/Users/...).")


def code_parts(cmd):
    """Yield (kind, code) for every piece of the command that an interpreter reads as code."""
    lines = cmd.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = HEREDOC.search(line)
        if m:
            word, strip_tabs = m.group(3), bool(m.group(1))
            body, j = [], i + 1
            while j < len(lines):
                end = lines[j].lstrip("\t") if strip_tabs else lines[j]
                if end.strip() == word:
                    break
                body.append(lines[j])
                j += 1
            if heredoc_is_code(line, m):
                yield "heredoc", "\n".join(body)
            i = j + 1
            continue
        i += 1
    for m in DASH_C.finditer(cmd):
        q, start = m.group(4), m.end()
        k = start
        while k < len(cmd):
            if cmd[k] == "\\" and q == '"':
                k += 2
                continue
            if cmd[k] == q:
                break
            k += 1
        yield "-c", cmd[start:k]


def risky_paths(code):
    """Windows paths that sit inside a non-raw string literal of CODE (Python-like quoting)."""
    hits, i, q, raw, n = [], 0, None, False, len(code)
    while i < n:
        c = code[i]
        if q:
            if code.startswith(q, i):
                i += len(q)
                q = None
                continue
            if not raw and DRIVE.match(code, i):
                end = i
                while end < n and code[end] not in "\n\"'":
                    end += 1
                if "\\\\\\\\" not in code[i:end]:   # four backslashes: written for the halving, comes out right
                    hits.append(code[i:end][:80])
                i = end
                continue
            if c == "\\":
                i += 2
                continue
            if c == "\n" and len(q) == 1:
                q = None
            i += 1
            continue
        if c == "#":
            while i < n and code[i] != "\n":
                i += 1
            continue
        if c in "\"'`":
            j, pre = i, ""
            while j > 0 and code[j - 1].isalpha() and len(pre) < 2:
                pre = code[j - 1] + pre
                j -= 1
            q = code[i:i + 3] if code[i:i + 3] in ('"""', "'''") else c
            raw = "r" in pre.lower() and (j == 0 or not (code[j - 1].isalnum() or code[j - 1] == "_"))
            i += len(q)
            continue
        i += 1
    return hits


def check(cmd):
    """List of (kind, path snippet) the command would be refused for."""
    out = []
    for kind, code in code_parts(cmd):
        out += [(kind, h) for h in risky_paths(code)]
    return out


def replay(paths):
    total = 0
    for p in paths:
        for rec in iter_records(Path(p)):
            msg = rec.get("message") or {}
            if rec.get("type") != "assistant" or not isinstance(msg.get("content"), list):
                continue
            for b in msg["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash":
                    hits = check(str((b.get("input") or {}).get("command", "")))
                    if hits:
                        total += 1
                        print("%s\t%s\t%s\t%s" % (Path(p).name, rec.get("timestamp", ""), hits[0][0], hits[0][1]))
    print("refused: %d" % total)


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--replay":
        replay(sys.argv[2:])
        return
    m = mode("path_escape", "log")
    if m == "off":
        return
    data = read_input()
    if data.get("tool_name") != "Bash":
        return
    hits = check(str((data.get("tool_input") or {}).get("command", "")))
    if not hits:
        return
    log("path_escape", "%s: %s %s" % (m, hits[0][0], hits[0][1]))
    if m in ("deny", "block"):
        pretool("deny", REASON)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
