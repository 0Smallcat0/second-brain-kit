#!/usr/bin/env python3
"""PreToolUse hook: two checks on text a tool call is about to write.

1. clock_time (Write, Edit, MultiEdit, Bash, PowerShell): an approximate clock time ("10:2x", "13:xx") newly
written whose window has not started yet: Claude has no clock and rounds up, so it records a time that has not
come ("took over 10:2x" written at 10:14). A replay of 2.5 days of one user's history found about 600 such
steps, across every topic. Only times the step adds count (Write: not already in the file; Edit: not already in old_string),
undated or dated today, starting at most 60 minutes ahead; a time on the search side of a replace or grep
(sed s/../, .replace(.., -replace, grep, rg, Select-String) or in backticks (a quoted wrong time) is left
alone. The refusal gives the real time.
Modes: config.json modes.clock_time (off / log / deny).

2. path_escape (Bash only): a Windows path inside an ordinary string of inline code.

The Bash tool halves every doubled backslash before the shell sees it, and Python reads backslash-a, -f,
-t, -U, -1... in an ordinary (non-raw) string as escapes. So a Windows path written into a string of code
that goes in through the command itself (a heredoc fed to python/node/perl, a .py file written by a
heredoc, `python -c "..."`) comes out with control characters (a bell, a form feed, a tab) or a
unicodeescape SyntaxError. The same mistake came back 14 times from 2026-11-26 to 12-01 although a rule
against it was written into the topic files after the second one.
Left alone: a path given as a command argument (`python x.py "C:\\a"`), a path in a raw string r"...",
a path in a comment, a heredoc fed to a program that does not read escapes (cat, tee to a .md).
What to do instead: write the script with the Write tool and run the file, or write the path with
forward slashes. Not applied to PowerShell: there a doubled backslash reaches Python as written, so the
four-backslash rule would refuse correct commands.
Modes (config.json modes.path_escape): off; log (default: write what it would refuse to
<SBK_HOME>/logs/path_escape.log); deny (refuse the call and say what to do instead).
    python path_escape.py --replay <transcript.jsonl>...   list each call of past conversations either check would refuse
                                                           (clock_time judged at the time the call was recorded)
"""
from collections import Counter
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import add_context, iter_records, log, mode, pretool, read_input  # noqa: E402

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


# ---------- clock_time ----------
# "10:2x" / "13:xx", with an optional date in front ("12-03 10:2x", "2026-12-03T10:2x", "12-03 ~10:2x")
APPROX = re.compile(r"(?:(?:(20\d\d)-)?(\d\d)-(\d\d)[ T]~?)?(?<![\d:])([01]\d|2[0-3]):([0-5xX])[xX](?![A-Za-z0-9])")
AHEAD_MAX = 3600   # a window starting further ahead is taken as a planned time (or an earlier day's), left alone
# spans whose text is searched for, not written: group "p" of each
SEARCH = [re.compile(p) for p in (
    r"(?<![A-Za-z_])s(?P<d>[/|#!,])(?P<p>(?:\\.|(?!(?P=d))[^\n])*)(?P=d)",                     # sed s/PATTERN/, also 15s/ $s/
    r"(?i)(?:\.replace|\bre\.(?:sub|subn|search|match|findall|finditer|split)|\.count|\.find|\.index|\.startswith|"
    r"\.endswith|\.split)\(\s*[rbu]?(?P<q>['\"])(?P<p>(?:\\.|(?!(?P=q))[^\n])*)(?P=q)",        # .replace("PATTERN", ..
    r"(?i)-(?:c|i)?(?:replace|match|notmatch|like|notlike|split)\s+(?P<q>['\"])(?P<p>(?:(?!(?P=q))[^\n])*)(?P=q)",
    r"(?i)(?<![\w-])(?:grep|egrep|fgrep|rg|findstr|select-string|sls)\b(?P<p>(?:\\.|[^|;\n])*)",  # grep ... (to the pipe)
    r"`(?P<p>[^`\n]+)`",                                                                        # `a quoted time`
    r"(?i)(?<![\w-])--?(?:find|grep|pattern|match|search|e)(?:[ =]+)(?P<q>['\"]?)(?P<p>[^\s'\"]+)(?P=q)",
    r"(?P<q>['\"])(?P<p>[^'\"\n]*)(?P=q)\s*[,:]\s*['\"][^'\"\n]*?\d:[0-5][0-9xX]",            # ("OLD", "NEW time"), {"OLD": "NEW"}
    r"(?P<q>['\"])(?P<p>[^'\"\n]*)(?P=q)\s+(?:not\s+)?in\b",                                    # "X" in s
)]


def _search_spans(text):
    return [m.span("p") for rx in SEARCH for m in rx.finditer(text)]


def clock_hits(text, now, before=""):
    """Approximate times TEXT adds (not already in BEFORE) whose window starts 0-60 minutes after NOW,
    undated or dated NOW's day, outside a search pattern."""
    if not re.search(r"\d:[0-5xX][xX]", text):
        return []
    old = Counter(hit.lower() for hit in clock_hits(before, now)) if before else Counter()
    spans, out = None, []
    for m in APPROX.finditer(text):
        y, mo, d, h, tens = m.groups()
        if mo:
            try:
                if dt.date(int(y or now.year), int(mo), int(d)) != now.date():
                    continue
            except ValueError:
                continue
        start = now.replace(hour=int(h), minute=0 if tens in "xX" else int(tens) * 10, second=0, microsecond=0)
        ahead = (start - now).total_seconds()
        if not mo and ahead < -(24 * 3600 - AHEAD_MAX):
            ahead += 24 * 3600          # "00:0x" written at 23:55
        if not 0 < ahead <= AHEAD_MAX:
            continue
        if spans is None:
            spans = _search_spans(text)
        if any(a <= m.start() < b for a, b in spans):
            continue
        value = m.group(0)[-5:]
        if old[value.lower()]:
            old[value.lower()] -= 1
        else:
            out.append(value)
    return out


def clock_check(name, inp, now, read_file=True):
    if name == "Write":
        before, p = "", inp.get("file_path")
        if read_file and p:
            try:
                f = Path(p)
                if f.is_file() and f.stat().st_size < 4000000:
                    before = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        return clock_hits(str(inp.get("content") or ""), now, before)
    if name == "Edit":
        return clock_hits(str(inp.get("new_string") or ""), now, str(inp.get("old_string") or ""))
    if name == "MultiEdit":
        out = []
        for e in inp.get("edits") or []:
            out += clock_hits(str(e.get("new_string") or ""), now, str(e.get("old_string") or ""))
        return out
    if name in ("Bash", "PowerShell"):
        return clock_hits(str(inp.get("command") or ""), now)
    return []


def clock_reason(hits, now):
    tens = now.strftime("%H:") + str(now.minute // 10) + "x"
    return ("%s has not started yet: it is %s now (this hook's clock); you have no clock and rounded up. Write %s "
            "(or %s) and send the call again; a time planned for later today is written exact (HH:MM), "
            "a wrong time you quote goes in backticks."
            % (", ".join(sorted(set(hits))), now.strftime("%H:%M"), now.strftime("%H:%M"), tens))


def replay(paths):
    total, clock = 0, 0
    for p in paths:
        for rec in iter_records(Path(p)):
            msg = rec.get("message") or {}
            if rec.get("type") != "assistant" or not isinstance(msg.get("content"), list):
                continue
            for b in msg["content"]:
                if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                    continue
                name, inp = b.get("name"), b.get("input") or {}
                ts = rec.get("timestamp") or ""
                if name in ("Write", "Edit", "MultiEdit", "Bash", "PowerShell") and ts:
                    try:
                        now = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
                    except ValueError:
                        now = None
                    got = clock_check(name, inp, now, read_file=False) if now else []
                    if got:
                        clock += 1
                        print("%s\t%s\tclock\t%s %s" % (Path(p).name, now.strftime("%m-%d %H:%M:%S"), name, ", ".join(got)))
                if name == "Bash":
                    hits = check(str(inp.get("command", "")))
                    if hits:
                        total += 1
                        print("%s\t%s\t%s\t%s" % (Path(p).name, ts, hits[0][0], hits[0][1]))
    print("refused: %d" % total)
    print("clock_time refused: %d" % clock)


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--replay":
        replay(sys.argv[2:])
        return
    data = read_input()
    try:  # the user is asleep: nothing that waits for a UAC or password prompt (asleep.py)
        import asleep
        sleep_mode = mode("asleep_uac", "log")
        why = asleep.guard(data, sleep_mode)
    except Exception:
        why = None
    if why and sleep_mode in ("deny", "block"):
        pretool("deny", why)
        return
    name, inp = data.get("tool_name"), data.get("tool_input") or {}
    mc = mode("clock_time", "log")
    if mc != "off":
        now = dt.datetime.now()
        got = clock_check(name, inp, now)
        if got:
            log("clock_time", "%s: %s %s" % (mc, name, ", ".join(got)))
            if mc in ("deny", "block"):
                pretool("deny", clock_reason(got, now))
                return
    m = mode("path_escape", "log")
    hits = check(str(inp.get("command", ""))) if m != "off" and name == "Bash" else []
    if hits:
        log("path_escape", "%s: %s %s" % (m, hits[0][0], hits[0][1]))
        if m in ("deny", "block"):
            pretool("deny", REASON)
            return
    if why and sleep_mode == "ask":
        pretool("ask", why)
    elif why:
        add_context("PreToolUse", why)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
