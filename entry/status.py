#!/usr/bin/env python3
"""One screen of everything still open: the tracker (ledger), task.md files, unread inboxes, the learning
loop's numbers (lines in the 和 AI 協作 note, corrections this week, kinds that came back), alarms.

    status.py [--all]     (--all also lists every open task line, not just the first 5 per file)

Reads <SBK_HOME> (default ~/.sbk): <SBK_HOME>/task.md (Basic: one large job), entry/ and
managers/*/task.md (Full). Extra task.md files can be listed in
<SBK_HOME>/config.json as  {"task_files": ["/path/to/task.md"]}.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402
import send  # noqa: E402

OPEN = re.compile(r"^\s*- \[ \] ?(.*)$")


def open_lines(p):
    try:
        return [m.group(1) for m in (OPEN.match(l) for l in p.read_text(encoding="utf-8").splitlines()) if m]
    except Exception:
        return None


def hooks_line(home, now=None):
    """'hooks: last ran ...' from the one stamp hooks/run.sh writes each time it starts a hook."""
    import datetime
    try:
        hb = json.loads((home / "state" / "hooks-heartbeat.json").read_text(encoding="utf-8"))
        t = datetime.datetime.strptime(hb["time"][:19], "%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ("hooks: NO STAMP - the safety hooks have not run on this computer yet. Python%s is missing, "
                "no conversation was started since the install, or the app was not restarted after installing them. Quit and reopen the Claude app (terminal: open a "
                "new window), start a new conversation, then run this again."
                % (" or Git Bash" if os.name == "nt" else ""))
    age = (now or datetime.datetime.now()) - t
    return "hooks: last ran %s (%s)%s" % (hb["time"][:16].replace("T", " "), hb.get("hook", "?"),
                                          "  - more than 7 days ago: are the hooks still on?" if age.days >= 7 else "")


def _hook_scripts(settings):
    """The .py files named by the hook commands (command and args) of one settings dict."""
    out = []
    for ms in (settings.get("hooks") or {}).values() if isinstance(settings, dict) else []:
        for m in ms if isinstance(ms, list) else []:
            for h in (m.get("hooks") or []) if isinstance(m, dict) else []:
                parts = [str(h.get("command") or "")] + [str(a) for a in (h.get("args") or [])]
                for part in parts:
                    out += re.findall(r"[^\s\"']+\.py\b", part)
    return out


def skip_line(home):
    """skip_hooks ends the user's older hooks in the sessions the kit starts. One that has no hook of the
    same name among the kit's session hooks and is not in "keep" protects nothing there any more: list it,
    so the user decides per hook (keep it on, or say why it may stay off). None when skip_hooks is not set."""
    try:
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    g = cfg.get("skip_hooks")
    if not isinstance(g, dict) or not g.get("under"):
        return None
    norm = lambda x: os.path.expanduser(str(x)).replace("\\", "/").lower().rstrip("/")
    under = [norm(u) + "/" for u in g["under"]]
    keep = {str(k).lower() for k in (g.get("keep") or [])}
    try:
        user = json.loads((Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json")
                          .read_text(encoding="utf-8"))
    except Exception:
        user = {}
    skipped = {Path(norm(s)).name for s in _hook_scripts(user) if any(norm(s).startswith(u) for u in under)}
    which = cfg.get("session_hooks")
    src = home / "hooks" / "settings.hooks.example.json" if which is True else Path(str(which)) if which else None
    try:
        kit = json.loads(src.read_text(encoding="utf-8")) if src else {}
    except Exception:
        kit = {}
    counterpart = {Path(norm(s)).name for s in _hook_scripts(kit)}
    bare = sorted(skipped - keep - counterpart)
    return "skip_hooks: %d older hook(s) on in kit sessions (keep), %d off; off with no kit hook of the same name: %s" % (
        len(skipped & keep), len(skipped - keep),
        ", ".join(bare) + "  - each is a check the kit's sessions no longer make: put it in keep or say why not" if bare else "none")


def hand_lines(home):
    """A hand-over written by a long conversation that no new conversation has picked up yet."""
    try:
        hand = json.loads((home / "state" / "handover.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    return ["%s: from %s, %s (%s)" % (scope, rec.get("date", "?"), "picked up" if rec.get("picked") else
                                       "WAITING: the next conversation in that folder will read it", rec.get("task", ""))
            for scope, rec in hand.items() if isinstance(rec, dict)]


def main():
    ledger.setup_output()
    show_all = "--all" in sys.argv
    home = send.home()
    print("== Hooks ==")
    print("  " + hooks_line(home))
    sk = skip_line(home)
    if sk:
        print("  " + sk)
    waiting = hand_lines(home)
    if waiting:
        print("\n== Hand-over ==")
        for l in waiting:
            print("  " + l)
    print()
    print("== Ledger ==")
    _, items = ledger.load()
    live = [i for i in items if i[1] not in ledger.CLOSED]
    if not live:
        print("  nothing open")
    for lid, st, ts, text, _ in live:
        old = ledger.age_days(ts)
        print("  %s %-16s %s%s" % (lid, st, text[:90], "  [%dd old]" % old if old >= 14 else ""))

    files = sorted((home / "managers").glob("*/task.md")) if (home / "managers").is_dir() else []
    try:
        extra = json.loads((home / "config.json").read_text(encoding="utf-8")).get("task_files", [])
        files += [Path(x) for x in extra]
    except Exception:
        pass
    if (home / "entry" / "task.md").exists():
        files.insert(0, home / "entry" / "task.md")
    if (home / "task.md").exists():  # Basic: the one large job, if there is one
        files.insert(0, home / "task.md")
    print("\n== task.md files ==")
    if not files:
        print("  none found")
    for f in files:
        lines = open_lines(f)
        name = "main" if f.parent == home else f.parent.name
        if lines is None:
            print("  %s: cannot read %s" % (name, f))
            continue
        print("  %s: %d open  (%s)" % (name, len(lines), f))
        for l in lines if show_all else lines[:5]:
            print("     - " + l[:100])

    print("\n== Inboxes (sent, not yet ticked) ==")
    inbox = home / "inbox"
    any_in = False
    if inbox.is_dir():
        for f in sorted(inbox.glob("*.md")):
            n = open_lines(f) or []
            if n:
                any_in = True
                print("  %s: %d" % (f.stem, len(n)))
    if not any_in:
        print("  empty")

    print("\n== Learning (the 和 AI 協作 note) ==")
    try:
        import datetime
        import learn
        p = learn.note()
        if p and p.exists():
            s = learn.stats(learn.log_text(), datetime.date.today())  # the archive's moved lines count too
            rep = ", ".join("%s x%d" % kv for kv in s["repeats"].items()) or "none"
            print("  lines recorded: %d (corrections %d, confirmations %d); preferences written: %d of a budget of %d (plus %d starter ones from the kit)"
                  % (s["lines"], s["corrections"], s["confirmations"], s["preferences"], s["preference_budget"], s["starter_preferences"]))
            print("  corrections this week: %d (last week %d)" % (s["corrections_this_week"], s["last_week"]))
            print("  same kind again: " + rep)
        else:
            print("  no note yet (%s)" % p)
    except Exception as e:
        print("  cannot read: %r" % (e,))

    alarms = home / "alarms.md"
    n = 0
    if alarms.exists():
        n = sum(1 for l in alarms.read_text(encoding="utf-8").splitlines() if re.match(r"^\|\s*[A-Za-z]\d+\s*\|", l))
    print("\n== Alarms: %d rows ==" % n)


if __name__ == "__main__":
    main()
