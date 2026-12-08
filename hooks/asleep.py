"""The user is asleep: keep sessions from starting anything that waits for a person (12-04).

A UAC prompt (an elevated start, an installer, winget, msiexec, sudo) or a runas password prompt waits for
someone at the screen. While the user sleeps nobody answers it: the command hangs, the session stalls until
morning, and the user wakes to a dialog nobody asked for (12-04: a user going to bed asked that nothing needing a
person be raised overnight, since they could not answer it and the session would be stuck).

State: <home>/state/asleep.json {"since", "words", "by"} (env SBK_ASLEEP_STATE points elsewhere, for tests).
- set: `asleep.py on [--since 2026-12-04T00:22] [--words TEXT]` (the entry, when the user says they are going to
  sleep), or the user's own prompt saying so (UserPromptSubmit; requests_reinject.py calls on_prompt).
- cleared: the user's next own prompt more than GRACE minutes after `since` (prompts the kit typed, messages from
  other sessions and scripted runs do not count), or `asleep.py off`. The grace keeps the state through the few
  messages still sent right after saying good night (12-04: three more within 6 minutes).
- guard: path_escape.py (Bash, PowerShell) calls guard(); a hook on a desktop-control tool's shell can call it
  too; mode asleep_uac. A command that runs a script file (.ps1 .bat .cmd .py .vbs) is checked with that file's
  text as well.
`asleep.py status` prints the state; `asleep.py --replay <calls.jsonl>` counts what the guard would stop.
"""
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import SKIP_PREFIXES, find_vault, home, log, mode, names  # noqa: E402

GRACE = 10 * 60
OWNER_SKIP = ("Another Claude session sent a message", "<cross-session-message", "This session is being continued",
              "<<autonomous-loop")
GREETING = (r"(?:good ?night(?:\s+(?:everyone|everybody|all|folks|team))?|晚安)"
            r"(?![\s.,!，。！]+(?:how (?:do|would) (?:you|i) (?:say|translate)\b|這句怎麼說))")
SLEEP = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|好)[,， ]+)?(?:"
    rf"(?:{GREETING}|(?:i(?:['’]m| am) )?(?:going|off) to (?:bed|sleep)(?: now)?|"
    r"(?:我(?:要|先|去|準備|該)*|先|去)睡(?:覺)?了?)\s*(?=$|[.!。！，,\n]))|"
    # An unquoted clause or sentence can precede the sign-off.
    rf"^(?P<prefix>[^\n:：`'\"「」“”]*[,.!，。！])\s*(?:{GREETING}|我(?:要|先|去|準備|該)*睡(?:覺)?了|"
    r"i(?:['’]m| am) (?:going|off) to (?:bed|sleep)(?: now)?)\s*(?=$|[.!。！，,\n])", re.I)

# name, pattern. Each one is a command that shows a UAC prompt, a password prompt, or runs an installer that
# usually asks for one. Spelled so that this file itself does not match when a script reads it.
_P = [
    ("an elevated start (the RunAs verb)", r"\bverb['\"]?\s*[,=:]?\s*['\"]?run" + r"as"),
    ("ShellExecute with the RunAs verb", r"shellexecute\w*\s*\([^\n]{0,300}?['\"]run" + r"as['\"]"),
    ("run" + "as.exe (asks for a password)", r"(^|[\s;&|(\"'])run" + r"as(\.exe)?['\"]?\s+/"),
    ("sudo / gsudo", r"(^|[;&|(]|\bthen\b|\bdo\b)\s*g?su" + r"do(\.exe)?\s+(?!-n\b|--non-interactive\b)[\w\"'-]"),
    # at a command's start or after a folder, not the word in prose (12-04: `grep '"an elevate tool"'` was refused)
    ("an elevate tool", r"(^|[;&|(]|\bthen\b|\bdo\b|start-process|\bsaps\b|\bstart\b|[\\/])\s*['\"]?(elev" +
     r"ate(\.exe)?|nircmdc?(\.exe)?['\"]?\s+elev" + r"ate)['\"]?\s+\S"),
    ("msiexec install", r"\bmsi" + r"exec(\.exe)?['\"]?\s+[^\n]*?(?<![\w-])[/-](i|x|a|fa?|package|uninstall|update)\b"),
    ("an .msi started", r"(start-process|\bsaps\b|\bstart\b|invoke-item|\bii\b|&|cmd(\.exe)?\s+/[ck])\s+[^\n|;]*?\.m" +
     r"si\b"),
    ("win" + "get install", r"\bwin" + r"get(\.exe)?\s+(install|uninstall|remove|import|configure|add|"
     r"upgrade\s+(--all|--id|-i\b|-r\b|[a-z0-9]))"),
    ("cho" + "colatey install", r"\bcho" + r"co(latey)?(\.exe)?\s+(install|upgrade|uninstall|update|in|up)\b"),
    ("wsl install", r"\bws" + r"l(\.exe)?\s+[^\n]*--(install|update)\b"),
    ("Unity Hub headless install", r"--headless\s+(install|install-modules|im|i)\b"),
    ("reg" + "edit", r"(^|[\s;&|(\"'])reg" + r"edit(\.exe)?(['\"]|\s|$)"),
    ("an installer started", r"(start-process|\bsaps\b|invoke-item|\bii\b|&|cmd(\.exe)?\s+/[ck]|^)\s*(-filepath\s+)?"
     r"['\"]?[^\s'\"|;]*?(set" + r"up|instal" + r"l(er)?|unins\d*|vc_?redist|bootstrapper)[^\s'\"\\/|;]*\.e" + r"xe\b"),
    ("an .exe with silent-install switches",
     r"(?<![\w.-])(?!(cmd|powershell|pwsh|robocopy|xcopy|python\d*|py|node|git|bash|wsl|conhost|where|reg|"
     r"taskkill|tasklist|schtasks|icacls|findstr|ffmpeg|curl|tar)\.exe)[\w.-]+\.e" + r"xe['\"]?\s+[^\n|;]*?"
     r"(?<![\w-])/((?-i:S)|quiet|qn|silent|verysilent|passive|norestart)\b"),
    ("a silent installer via Start-Process", r"start-process[^\n]*-argumentlist[^\n]*['\"\s]/((?-i:S)|quiet|qn|silent|"
     r"verysilent|passive)\b"),
]
PATTERNS = [(n, re.compile(p, re.I | re.M)) for n, p in _P]
SCRIPT = re.compile(r"\"([^\"\n]+?\.(ps1|psm1|bat|cmd|py|vbs))\"|'([^'\n]+?\.(ps1|psm1|bat|cmd|py|vbs))'|"
                    r"([^\s\"'|;&<>()]+?\.(ps1|psm1|bat|cmd|py|vbs))(?=[\s\"'|;&<>)]|$)", re.I)
# What the replay of 8801 past calls (12-04) showed stopped wrongly, and what each rule below takes out:
# - prose given to a kit tool that only records text (ledger.py add "...", session.py deliver, learn.py, git
#   commit -m): that whole simple command is left out of the match;
# - a test copy made by deleting the elevating verb with -replace or .replace(): not a start;
# - a script path that is only named (Select-String -Path x.cmd, a todo row, a heredoc line): the script is read only
#   where it is run (-File, &, an interpreter before it, a command's first word); run with -DryRun/-WhatIf it is not.
# And of 99396 calls over 40 days: a command run on another machine over ssh (no screen here; with no terminal its
# sudo cannot ask) and `sudo -n` (never asks) are left out; so is the body of a quoted heredoc that cat or tee
# writes to a file that is not a script (12-02: notes in a .md naming an install command).
TEXT_TOOL = re.compile(r"^\s*(\S*python[\d.]*(\.exe)?|py)\s+(-\S+\s+(\w+\s+)?)*['\"]?[^\s'\"]*\b(ledger|session|learn|send|"
                       r"handover|edit_ledger)\.py\b|^\s*git\s+(-C\s+\S+\s+)?commit\b", re.I)
REMOTE = re.compile(r"^\s*(\S*[\\/])?ssh(\.exe)?\s", re.I)
WRITES_FILE = re.compile(r"^\s*(cat\b[^|]*>|tee\b)", re.I)
SCRIPT_EXT = re.compile(r"\.(ps1|psm1|bat|cmd|py|vbs|sh)\b", re.I)
REPLACED = re.compile(r"(-replace|\.replace\()\s*b?['\"][^'\"\n]{0,4}$", re.I)
_INTERP = r"(?<![\w.-])(python[\d.]*|py|powershell|pwsh|bash|sh|cscript|wscript|cmd)(\.exe)?\b[^|;&\n]*$"
RUN_AT = re.compile(r"(-file(path)?|\bstart-process|\bsaps|\bcall|\bstart|\binvoke-item|\bii|&|(^|\s)\.)\s*['\"]?$|"
                    r"(^|[;&|(]|\bthen|\bdo)\s*['\"]?$|" + _INTERP, re.I)
RUN_IN_BODY = re.compile(r"(-file(path)?|\bstart-process|\bsaps|\bcall)\s*['\"]?$|" + _INTERP, re.I)
DRY = re.compile(r"\s(-dryrun|-whatif|--dry-run)\b", re.I)
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")


def state_file():
    env = os.environ.get("SBK_ASLEEP_STATE")
    return Path(env) if env else home() / "state" / "asleep.json"


def state():
    try:
        d = json.loads(state_file().read_text(encoding="utf-8"))
        return d if d.get("since") else None
    except Exception:
        return None


def todo_place():
    """Where a step left for the user goes: <home>/owner-todo.md when there is one, else the vault's to-do note."""
    f = home() / "owner-todo.md"
    if f.exists():
        return str(f)
    try:
        v, n = find_vault(), names()
        if v:
            return str(Path(v) / n["sys_dir"] / n["inbox_dir"] / n["todo_note"])
    except Exception:
        pass
    return "the user's to-do note"


def _iso(t=None):
    return (dt.datetime.fromtimestamp(t) if t else dt.datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


def set_on(since=None, words="", by=""):
    f = state_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    d = {"since": since or _iso(), "words": (words or "")[:300], "by": by}
    tmp = f.with_name(f.name + ".%d" % os.getpid())
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)
    log("asleep", "on since %s by %s: %s" % (d["since"], by, d["words"][:120]))
    return d


def set_off(by=""):
    old = state()
    try:
        state_file().unlink()
    except FileNotFoundError:
        pass
    if old:
        log("asleep", "off by %s (was on since %s)" % (by, old.get("since")))
    return old


def _since_ts(d):
    try:
        return dt.datetime.strptime(d["since"][:19], "%Y-%m-%dT%H:%M:%S").timestamp()
    except Exception:
        try:
            return dt.datetime.strptime(d["since"][:16], "%Y-%m-%dT%H:%M").timestamp()
        except Exception:
            return 0.0


def _kit_heads(days=3):
    """What the kit typed into sessions lately (bin/session.py note_sent): such a prompt is not his."""
    cut = _iso(time.time() - days * 86400)
    heads = set()
    try:
        for line in (home() / "state" / "kit-sent.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                j = json.loads(line)
            except Exception:
                continue
            if str(j.get("at", "")) >= cut:
                heads.add(j.get("head", ""))
    except Exception:
        pass
    return heads


def owner_prompt(text):
    t = (text or "").strip()
    if not t or t.startswith(SKIP_PREFIXES) or t.startswith(OWNER_SKIP):
        return False
    return re.sub(r"\s+", "", t)[:200] not in _kit_heads()


def on_prompt(data, now=None):
    """UserPromptSubmit: the user's own prompt either says they are going to sleep (state on) or shows they are
    awake (off). Writes nothing to stdout."""
    if mode("asleep_uac", "log") == "off":
        return
    text = data.get("prompt") or ""
    if not owner_prompt(text):
        return
    now = now or time.time()
    sid = str(data.get("session_id") or "")[:8]
    bedtime = SLEEP.match(text)
    if bedtime and not re.search(r"\btranslat(?:e|ion)\b|翻[譯译]|怎麼說|怎么说", bedtime.group("prefix") or "", re.I):
        set_on(_iso(now), text, "the user's prompt in session " + sid)
        return
    d = state()
    if d and now - _since_ts(d) > GRACE:
        set_off("the user's prompt in session %s: %s" % (sid, " ".join(text.split())[:80]))


def command_text(name, inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("command", "cmd", "script"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return v
    if str(name or "").startswith("mcp__windows"):
        return json.dumps(inp, ensure_ascii=False)
    return ""


def _segments(cmd):
    """(start, end) of each simple command: split at newline ; | && || outside quotes."""
    out, start, q, i, n = [], 0, "", 0, len(cmd)
    while i < n:
        c = cmd[i]
        if q:
            if c == "\\" and q == '"':
                i += 2
                continue
            if c == q:
                q = ""
        elif c in "'\"":
            q = c
        elif c in "\n;|" or cmd.startswith("&&", i):
            step = 2 if cmd.startswith(("&&", "||"), i) else 1
            out.append((start, i))
            start = i + step
            i += step
            continue
        i += 1
    out.append((start, n))
    return out


def _blank(cmd, s, e):
    return cmd[:s] + re.sub(r"[^\n]", " ", cmd[s:e]) + cmd[e:]


def _unprose(cmd):
    """The command with what cannot raise a prompt here blanked: the simple commands that only record text
    (ledger.py, session.py, git commit), commands run over ssh on another machine, and the body of a quoted heredoc
    that cat or tee writes to a file that is not a script."""
    orig, segs = cmd, _segments(cmd)
    for s, e in segs:
        t = orig[s:e]
        if REMOTE.match(t) or (TEXT_TOOL.match(t) and "<<" not in t and "@'" not in t and '@"' not in t):
            cmd = _blank(cmd, s, e)
    for m, (bs, be) in _heredocs(orig):
        if not any(q in m.group(0) for q in "'\""):
            continue  # unquoted: $(...) in the body still runs
        ls = orig.rfind("\n", 0, m.start()) + 1
        le = orig.find("\n", m.end())
        seg = next((orig[s:e] for s, e in segs if s <= m.start() < e), "")
        if WRITES_FILE.match(seg) and "|" not in orig[m.end():le] and not SCRIPT_EXT.search(orig[ls:le]):
            cmd = _blank(cmd, bs, be)
    return cmd


def _heredocs(cmd):
    """(marker match, (start, end) of its body) for each heredoc."""
    out = []
    for m in HEREDOC.finditer(cmd):
        b = cmd.find("\n", m.end())
        if b < 0:
            continue
        t = re.search(r"^\s*%s\s*$" % re.escape(m.group(1)), cmd[b + 1:], re.M)
        out.append((m, (b + 1, b + 1 + t.start() if t else len(cmd))))
    return out


def _bodies(cmd):
    """(start, end) of heredoc bodies: lines a program reads, not commands."""
    return [r for _, r in _heredocs(cmd)]


def _scripts(cmd, cwd):
    """Text of the script files the command runs (what a .ps1 written with Write would hide)."""
    out = []
    bodies = _bodies(cmd)
    for m in SCRIPT.finditer(cmd):
        before = cmd[max(0, m.start() - 300):m.start()].split("\n")[-1]
        rx = RUN_IN_BODY if any(s <= m.start() < e for s, e in bodies) else RUN_AT
        if not rx.search(before) or DRY.search(re.split(r"[;|\n]|&&", cmd[m.end():m.end() + 200])[0]):
            continue
        p = m.group(1) or m.group(3) or m.group(5)
        try:
            f = Path(p.replace("/", os.sep))
            if not f.is_absolute() and cwd:
                f = Path(cwd) / f
            if f.resolve() == Path(__file__).resolve() or not f.is_file() or f.stat().st_size > 400000:
                continue
            out.append((str(f), f.read_text(encoding="utf-8-sig", errors="replace")))
        except Exception:
            continue
        if len(out) >= 4:
            break
    return out


def match(text):
    text = text or ""
    for n, rx in PATTERNS:
        for m in rx.finditer(text):
            if REPLACED.search(text[max(0, m.start() - 24):m.start()]):
                continue
            s = max(0, m.start() - 40)
            return n, " ".join(text[s:m.end() + 60].split())[:160]
    return None


def check(name, inp, cwd=None):
    """(what, snippet, where) when this tool call would start something that waits for a person, else None."""
    cmd = command_text(name, inp)
    if not cmd:
        return None
    if name == "PowerShell" and re.fullmatch(r"[ \t]*Get-Command[ \t]+regedit(?:\.exe)?[ \t]*", cmd, re.I | re.ASCII):
        return None
    cmd = _unprose(cmd)
    got = match(cmd)
    if got:
        return got[0], got[1], "the command"
    for path, text in _scripts(cmd, cwd):
        got = match(text)
        if got:
            return got[0], got[1], path
    return None


def reason(got, d):
    what, snip, where = got
    when = (d.get("since") or "")[5:16].replace("T", " ")
    src = "" if where == "the command" else " (in %s, which the command runs)" % where
    return ("[asleep_uac] The user is asleep (since %s; their words: 「%s」) and nobody can answer a UAC or password "
            "prompt now: this call would start %s%s: `%s`. It would wait until morning. Do not run it and do not "
            "look for another way to elevate or install tonight. Skip this step: add a row for the morning to "
            "%s (what to run, why, what is ready, so the user only has to approve), mention it in your next line "
            "to the entry, and carry on with the rest of your work. The guard lifts at the user's next own message."
            % (when, (d.get("words") or "")[:120], what, src, snip, todo_place()))


def guard(data, m=None):
    """PreToolUse: return the message for this mode, or None for an unreported match."""
    m = m or mode("asleep_uac", "log")
    if m == "off":
        return None
    d = state()
    if not d:
        return None
    name, inp = data.get("tool_name"), data.get("tool_input") or {}
    got = check(name, inp, data.get("cwd"))
    if not got:
        return None
    log("asleep_uac", "%s %s: %s | %s" % (m, name, got[0], got[1]))
    if m in ("warn", "ask"):
        return "[asleep_uac] The user is asleep. This step may need someone at the screen (%s)." % got[0]
    return reason(got, d) if m in ("deny", "block") else None


def replay(args):
    """Count the calls of a cache (one JSON per line with tool_name, tool_input) the guard stops while asleep."""
    src = Path(args[0])
    out = Path(args[1]) if len(args) > 1 else None
    total, hit = 0, []
    for line in src.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        total += 1
        got = check(d.get("tool_name"), d.get("tool_input") or {}, None)
        if got:
            hit.append((d, got))
    lines = ["calls %d, stopped while asleep %d" % (total, len(hit))]
    for d, got in hit:
        lines.append("%s %s %s | %s | %s" % (d.get("sid", ""), str(d.get("ts", ""))[:16], d.get("tool_name"),
                                             got[0], got[1]))
    text = "\n".join(lines) + "\n"
    if out:
        out.write_text(text, encoding="utf-8")
    sys.stdout.buffer.write(text.encode("utf-8"))


def main():
    a = sys.argv[1:]
    if a and a[0] == "--replay":
        return replay(a[1:])
    if a and a[0] == "on":
        since = a[a.index("--since") + 1] if "--since" in a else None
        words = a[a.index("--words") + 1] if "--words" in a else ""
        by = a[a.index("--by") + 1] if "--by" in a else "asleep.py on"
        print(json.dumps(set_on(since, words, by), ensure_ascii=False))
        return
    if a and a[0] == "off":
        print("off" if set_off("asleep.py off") else "was not on")
        return
    d = state()
    print(json.dumps(d, ensure_ascii=False) if d else "awake (no asleep state)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a CLI: say what broke
        print("asleep.py: %r" % (e,))
