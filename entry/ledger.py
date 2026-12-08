#!/usr/bin/env python3
"""The tracker (ledger.md): one line per thing the user asked for, so nothing gets lost between sessions.

    ledger.py add "goal" [--done-when "..."] [--said "the user's words"] [--to SESSION]
                                               new item (open, or dispatched if --to)
    ledger.py edit L0003 "goal" [--done-when ...] [--said ...]
                                               the user corrected an earlier request: change that line
    ledger.py list [--all]                     open and dispatched items (--all adds closed)
    ledger.py dispatch L0003 SESSION           hand an open item to a topic session
    ledger.py done L0003 --evidence "..."      close it; evidence = what you looked at (6+ chars)
    ledger.py verify L0003 --evidence "..."    Full: the entry opened that evidence itself and it holds
    ledger.py drop L0003 --evidence "reason"   close it without doing it (the user decided)
    ledger.py reopen L0003 [SESSION] --evidence "why"
                                               a closed item that is not finished: open (or dispatched) again

File: <SBK_HOME>/ledger.md   (override with SBK_LEDGER). One line per item:
    - L0003 | dispatched:study | 2000-01-31T09:00:00 | text | ev: evidence
Closing needs evidence on purpose: "done" without something to point at is the usual lie.
Several sessions write this file (a topic closing an item while the 5-minute tick adds an alarm item),
so every change runs between load and save inside `locked()`: a lock file created exclusively, retried
for two seconds. A line the pattern does not recognise is kept (written after the items), never dropped.
The text of an item is the processed request (goal; done when; the user's words verbatim), so a
line can be checked against what was really asked. In Full, a topic closes with done and the entry
marks it verified after opening the evidence; only then does the user hear the result.
A recognized topic may close an item dispatched to itself and may reopen an item into itself.
Only the entry verifies a topic's work. These role checks use the background job's start folder or
CLAUDE_PROJECT_DIR when available, then the current directory. Outside an identifiable entry or
topic folder, standalone commands have no role restriction.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LINE = re.compile(r"^- (L\d{4,}) \| ([^|]+?) \| ([^|]+?) \| (.*?) \| ev: (.*)$")
CLOSED = ("done", "dropped", "verified")
LAZY = {"done", "ok", "okay", "fine", "yes", "完成", "做完", "好了", "沒問題", "n/a", "none", "-"}
# An item about a message from a person (a mail, a LINE/Fiverr message) was closed when the asked
# action was done while the person still waited for an answer (a professor's mail: the portal step was
# done, no reply drafted). Such an item gets REPLY_NOTE when it is made, and closing it as done needs
# the evidence to say where the reply is or why none is owed.
# LINE (the app) is matched in capitals only: the word "line" ("one line to the entry") gave 52 of 129 notes (12-01)
MESSAGE = re.compile(r"(?i)\b(e-?mail|gmail|mail|(?-i:LINE)|Fiverr|buyer)\b|來信|寄來|信箱")
REPLIED = re.compile(r"(?i)repl(y|ied)|draft|回信|回覆|草稿|不用回|不需回")
REPLY_NOTE = ("reply: if the sender waits for an answer, a reply draft in that thread (read back) and the "
              "user's to-do row are part of done; if none is owed, the closing evidence says why")


def with_reply_note(text):
    """Add REPLY_NOTE to the text of an item about a message from a person, unless the text already covers the reply."""
    if MESSAGE.search(text) and not REPLIED.search(text):
        return text + "; " + REPLY_NOTE
    return text


HEADER = ("# Ledger\n\nOne line per request. Statuses: open, dispatched:<session>, done, verified, dropped.\n"
          "Close with `ledger.py done Lxxxx --evidence \"...\"`.\n\n")


def home():
    base = os.environ.get("SBK_HOME")
    if base:
        return Path(base)
    new, old = Path.home() / ".sbk", Path.home() / ".claude" / "sbk"  # old: before 0.2.5
    return old if (not new.exists() and old.exists()) else new


def path():
    env = os.environ.get("SBK_LEDGER")
    return Path(env) if env else home() / "ledger.md"


_tail = []  # lines after the first item that are not items: load() sets them, save() writes them back


def load():
    p = path()
    head, items = [], []
    _tail.clear()
    if p.exists():
        for raw in p.read_text(encoding="utf-8").splitlines():
            m = LINE.match(raw)
            if m:
                items.append(list(m.groups()))
            elif not items:
                head.append(raw)
            elif raw.strip():
                _tail.append(raw)
    return "\n".join(head).rstrip() + "\n\n" if head else HEADER, items


class TrackerBusy(SystemExit):
    """A CLI write must be retried because another writer still holds the tracker."""


def locked(wait=2.0, stale=30.0, lock=None, owner_alive=None):
    """Hold the tracker's lock file from load to save. Exclusive create, retry for `wait` seconds; a lock
    older than `stale` seconds is reclaimed. A writer that times out asks the caller to retry."""
    if lock is None:
        lock = path().with_suffix(".md.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + wait
    while True:
        try:
            with lock.open("x", encoding="ascii") as holder:
                if owner_alive:
                    holder.write(str(os.getpid()))
            return _Held(lock)
        except (FileExistsError, PermissionError):
            try:
                if (time.time() - lock.stat().st_mtime > stale
                        and not (owner_alive and owner_alive(lock.read_text(encoding="ascii").strip()))):
                    lock.unlink()
                    continue
            except OSError:
                pass
        if time.monotonic() >= end:
            raise TrackerBusy("tracker busy; no changes saved, retry")
        time.sleep(0.03)


class _Held:
    """What locked() returns: `with locked():` releases the lock file (if it was taken) on the way out."""

    def __init__(self, lock):
        self.lock = lock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.lock.unlink()
        except OSError:
            pass
        return False


def save(head, items):
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "".join("- %s | %s | %s | %s | ev: %s\n" % tuple(i) for i in items)
    body += "".join(l + "\n" for l in _tail)
    tmp = p.with_suffix(".md.%d.tmp" % os.getpid())
    tmp.write_text(head + body, encoding="utf-8")
    os.replace(str(tmp), str(p))


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def find(items, lid):
    for i in items:
        if i[0] == lid.upper():
            return i
    sys.exit("no such item: " + lid)


def age_days(ts):
    try:
        return int((time.time() - time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%S"))) // 86400)
    except Exception:
        return 0


def setup_output(log_name=None):
    """UTF-8 output. Under pythonw.exe (the Windows scheduled task) sys.stdout and sys.stderr are None and
    `sys.stdout.reconfigure` raised AttributeError before 0.2.8; with log_name, everything printed is also
    appended to <SBK_HOME>/logs/<log_name>.log (the only place a scheduled run's output can be read)."""
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if log_name:
        base = os.environ.get("SBK_HOME")
        if base:
            logs = Path(base) / "logs"
        else:
            new, old = Path.home() / ".sbk", Path.home() / ".claude" / "sbk"
            logs = (old if (not new.exists() and old.exists()) else new) / "logs"
        try:
            logs.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        sys.stdout = _Tee(sys.stdout, logs / (log_name + ".log"))
        sys.stderr = _Tee(sys.stderr, logs / (log_name + ".log"))


class _Tee:
    """Passes writes on to the stream it wraps (None under pythonw.exe) and appends every non-blank one to a log."""

    def __init__(self, out, path):
        self.out, self.path, self.started = out, path, False

    def write(self, text):
        if self.out is not None:
            try:
                self.out.write(text)
            except Exception:
                pass
        if text.strip():
            try:
                with open(str(self.path), "a", encoding="utf-8") as f:
                    if not self.started:
                        f.write(time.strftime("[%Y-%m-%dT%H:%M:%S] ") + "run\n")
                        self.started = True
                    f.write(text if text.endswith("\n") else text + "\n")
            except Exception:
                pass
        return len(text)

    def flush(self):
        try:
            if self.out is not None:
                self.out.flush()
        except Exception:
            pass

    def isatty(self):
        return False


def clean(text):
    return " ".join(text.replace("|", "/").splitlines()).strip()


def take(args, flag):
    """Remove `flag VALUE` from args; return (value or None, args)."""
    if flag in args:
        k = args.index(flag)
        if k + 1 >= len(args):
            sys.exit(flag + " needs a value")
        return args[k + 1], args[:k] + args[k + 2:]
    return None, args


def compose(args):
    """goal; done when: ...; said: "..." -- the processed request with the user's words kept verbatim."""
    done_when, args = take(args, "--done-when")
    said, args = take(args, "--said")
    to, args = take(args, "--to")
    text = clean(" ".join(args))
    if done_when:
        text += "; done when: " + clean(done_when)
    if said:
        text += '; said: "' + clean(said) + '"'
    return text, to, args


def goal_refusal(text):
    """Optional <SBK_HOME>/local/goal_check.py: it gets the submitted text before generated reply notes, saved
    quotations from previous edits, and inbox formatting. It reads UTF-8 on stdin and prints why that submission
    must not go out; `ledger.py add/edit` and send.py's dispatch then stop with those words. No file, no output, a
    failure or more than 30 s: the text passes."""
    try:
        p = home() / "local" / "goal_check.py"
        if not p.is_file():
            return ""
        # A helper started by the check can inherit its standard handles. Wait only for the check itself.
        with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as out:
            src.write(text.encode("utf-8", errors="replace"))
            src.seek(0)
            r = subprocess.run([sys.executable, "-X", "utf8", str(p)], stdin=src, stdout=out,
                               stderr=subprocess.DEVNULL, env=dict(os.environ, PYTHONIOENCODING="utf-8"), timeout=30)
            if r.returncode:
                return ""
            out.seek(0)
            return out.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def refuse(text):
    why = goal_refusal(text)
    if why:
        sys.exit(why)


def cmd_add(args):
    text, to, _ = compose(args)
    if not text:
        sys.exit("add: text is empty")
    refuse(text)
    text = with_reply_note(text)
    with locked():
        head, items = load()
        nxt = max([int(i[0][1:]) for i in items] + [0]) + 1
        lid = "L%04d" % nxt
        items.append([lid, ("dispatched:" + to) if to else "open", now(), text, ""])
        save(head, items)
    print(lid)


def cmd_edit(args):
    if len(args) < 2:
        sys.exit('usage: edit Lxxxx "goal" [--done-when ...] [--said ...]')
    lid, rest = args[0], args[1:]
    text, _, _ = compose(rest)
    if not text:
        sys.exit("edit: text is empty")
    refuse(text)
    with locked():
        head, items = load()
        it = find(items, lid)
        if it[1] in CLOSED:
            sys.exit("already closed: add a new item instead")
        previous = it[3]
        if previous.endswith("; " + REPLY_NOTE):
            previous = previous[:-len(REPLY_NOTE) - 2]
        m = re.search(r'; said: "(.*)"$', previous)
        if m:  # the user's earlier words stay; a correction's words are added after them
            n = re.search(r'; said: "(.*)"$', text)
            text = (text[:n.start()] if n else text) + '; said: "' + m.group(1) + ('" / "' + n.group(1) if n else "") + '"'
        it[3] = with_reply_note(text)
        save(head, items)
    print(it[0], "edited")


def cmd_dispatch(args):
    if len(args) != 2:
        sys.exit("usage: dispatch Lxxxx MANAGER")
    with locked():
        head, items = load()
        it = find(items, args[0])
        if it[1] in CLOSED:
            sys.exit("already closed")
        it[1] = "dispatched:" + args[1]
        save(head, items)
    print(it[0], "->", args[1])


def _topic_of(p, base):
    """'entry' or the NAME of <base>/managers/NAME/... that path p is in, else None."""
    p = Path(p).resolve()
    try:
        p.relative_to(base / "entry")
        return "entry"
    except ValueError:
        pass
    try:
        parts = p.relative_to(base / "managers").parts
        return parts[0] if parts else None
    except ValueError:
        return None


def _session_topic(base):
    """The topic folder this Claude Code session started in, whatever the shell's cwd is now
    (a `cd ~/.sbk && ledger.py done` from a topic's session otherwise reads as nobody)."""
    jd = os.environ.get("CLAUDE_JOB_DIR")
    if jd:
        try:
            cwd = json.loads((Path(jd) / "state.json").read_text(encoding="utf-8")).get("cwd")
            t = cwd and _topic_of(cwd, base)
            if t:
                return t
        except Exception:
            pass
    start = os.environ.get("CLAUDE_PROJECT_DIR")
    return _topic_of(start, base) if start and Path(start).is_absolute() else None


def caller():
    """The topic this runs for: the topic folder its Claude Code session started in, else the one
    the cwd is in (<SBK_HOME>/managers/NAME/... or <SBK_HOME>/entry), or None (elsewhere, unknown)."""
    try:
        base = Path(os.environ.get("SBK_HOME") or path().parent).resolve()
    except Exception:
        return None
    try:
        t = _session_topic(base)
        if t:
            return t
    except Exception:
        pass
    try:
        return _topic_of(Path.cwd(), base)
    except Exception:
        return None


def cmd_close(status, args):
    if "--evidence" not in args:
        sys.exit("close needs --evidence \"what you looked at\"")
    k = args.index("--evidence")
    ev = clean(" ".join(args[k + 1:]))
    ids = args[:k]
    if len(ids) != 1:
        sys.exit("usage: %s Lxxxx --evidence \"...\"" % status)
    if len(ev) < 6 or ev.lower() in LAZY:
        sys.exit("evidence too thin: say what you opened, ran or read, and what you saw")
    with locked():
        head, items = load()
        it = find(items, ids[0])
        who, owner = caller(), it[1][len("dispatched:"):] if it[1].startswith("dispatched:") else None
        if status == "verified" and who and who != "entry":
            sys.exit("verify is the entry's step after it opened the evidence itself; %s closes with done" % who)
        if status in ("done", "dropped") and owner and who and who != "entry" and os.path.normcase(who) != os.path.normcase(owner):
            sys.exit("%s belongs to %s (%s): you hold one part of it. Tick your inbox line, write your evidence in "
                     "your task.md and tell %s or the entry (send.py %s \"%s part done: <evidence>\"); only %s or "
                     "the entry closes it." % (it[0], owner, it[1], owner, owner, it[0], owner))
        if (status != "dropped" and REPLY_NOTE in it[3] and MESSAGE.search(it[3].replace(REPLY_NOTE, ""))
                and not REPLIED.search(ev)):  # a note the old pattern gave for the word "line" no longer blocks
            sys.exit("%s is about a message from a person: say in the evidence where the reply draft is "
                     "(read back) or why no reply is owed (e.g. 'no reply owed: bank notice')" % it[0])
        if it[1] == "verified" and status != "verified":
            sys.exit("already verified; reopen the item before changing it")
        it[1], it[4] = status, ev
        save(head, items)
    print(it[0], status)


def cmd_reopen(args):
    if "--evidence" not in args:
        sys.exit('usage: reopen Lxxxx [SESSION] --evidence "why it is not finished"')
    k = args.index("--evidence")
    why, ids = clean(" ".join(args[k + 1:])), args[:k]
    if len(ids) not in (1, 2) or len(why) < 6:
        sys.exit('usage: reopen Lxxxx [SESSION] --evidence "why it is not finished" (6+ chars)')
    with locked():
        head, items = load()
        it = find(items, ids[0])
        if it[1] not in CLOSED:
            sys.exit("%s is not closed (%s)" % (it[0], it[1]))
        who = caller()
        if who and who != "entry" and (len(ids) != 2 or os.path.normcase(ids[1]) != os.path.normcase(who)):
            sys.exit("only the entry reopens an item for another topic; %s may only take it back itself "
                     "(reopen %s %s --evidence ...) or ask the entry" % (who, it[0], who))
        was = "%s: %s" % (it[1], it[4]) if it[4] else it[1]
        it[1] = ("dispatched:" + ids[1]) if len(ids) == 2 else "open"
        it[4] = clean("reopened %s: %s / was %s" % (now(), why, was))
        save(head, items)
    print(it[0], "reopened ->", it[1])


def cmd_list(args):
    _, items = load()
    show_all = "--all" in args
    n = 0
    for lid, st, ts, text, ev in items:
        closed = st in CLOSED
        if closed and not show_all:
            continue
        n += 1
        flag = "  [STALE %dd]" % age_days(ts) if not closed and age_days(ts) >= 14 else ""
        print("%s  %-18s %s  %s%s%s" % (lid, st, ts[:10], text, ("  (ev: %s)" % ev) if closed else "", flag))
    if n == 0:
        print("nothing open")


def main():
    setup_output()
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "add":
        cmd_add(args)
    elif cmd == "list":
        cmd_list(args)
    elif cmd == "edit":
        cmd_edit(args)
    elif cmd == "dispatch":
        cmd_dispatch(args)
    elif cmd == "reopen":
        cmd_reopen(args)
    elif cmd in ("done", "drop", "verify"):
        cmd_close({"done": "done", "drop": "dropped", "verify": "verified"}[cmd], args)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
