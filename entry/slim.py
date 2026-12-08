#!/usr/bin/env python3
"""Keep what a fresh session reads small.

A fresh conversation reads its whole task.md first and ticks inbox lines (which means reading the whole inbox
file). Measured on one setup: in a fresh session's first 15 minutes 40% of what it read was task.md and 8% the
inbox file; one task.md had grown to 120k characters (49k of them Closed lines, most older than a day) and inbox
files held 57-149k characters of ticked lines next to under 1.5k of open ones. Such a session reached the
hand-over threshold after a turn or two and compacted instead of working.

    closed(task_md)  lines under task.md's "Closed" heading dated before today (and anything past the newest
                     KEEP_CLOSED characters) move to task-archive.md next to it; one pointer line stays. Now,
                     Requests and every other section are left as they are. A day starts at DAY_STARTS o'clock,
                     so a hand-over at 02:00 keeps the lines closed the evening before.
    inbox(name)      ticked inbox lines whose time is before yesterday move to inbox/archive/<name>.md.
handover.replace() runs both after the old conversation stopped and before the fresh one starts; an alarm row
with target "slim" runs daily(). Nothing is deleted: moved text is appended to the archive files.

    python3 slim.py [--dry] [--all | <topic> ...]     (entry = the entry's own task.md and inbox)
"""
import datetime
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import send  # noqa: E402

KEEP_CLOSED = 3000      # characters of today's Closed lines that stay in task.md (finished work lives in the
                        # tracker and task-archive.md; a fresh session needs today's few lines, not yesterday's)
DAY_STARTS = 5          # hour: Closed lines from the evening before stay until then (before the 05:20 slim alarm)
MIN_MOVE = 1500         # moving less is not worth the pointer line and a changed file under the session
CLOSED_HEAD = re.compile(r"^#+\s*Closed\b")
HEAD = re.compile(r"^#{1,2}\s")
DATE = re.compile(r"^- (?:\[[ xX]\] )?(?:(20\d\d)-)?(\d\d)-(\d\d)\b")
POINTER = "- Older closed lines: task-archive.md"
ITIME = re.compile(r"^- \[[xX]\][^|]*\|\s*(\d{4}-\d\d-\d\d)T")


def _folder(name):
    return send.home() / ("entry" if name == "entry" else "managers/" + name)


def _cutoff(now):
    """Inbox lines: ticked ones from yesterday on stay."""
    return (now - datetime.timedelta(days=1)).date()


def _closed_cutoff(now):
    """Closed lines: those of the working day stay (today's, and before DAY_STARTS also yesterday's)."""
    return (now - datetime.timedelta(hours=DAY_STARTS)).date()


def _date(line, today):
    m = DATE.match(line)
    if not m:
        return None
    y = int(m.group(1)) if m.group(1) else today.year
    try:
        d = datetime.date(y, int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if not m.group(1) and d > today + datetime.timedelta(days=1):
        d = d.replace(year=y - 1)
    return d


def _items(lines):
    """Group a section's lines into items: a '- ' line plus the indented/continuation lines under it."""
    items, cur = [], None
    for l in lines:
        if l.startswith("- ") or cur is None:
            cur = [l]
            items.append(cur)
        else:
            cur.append(l)
    return items


def _read(path):
    with open(path, encoding="utf-8", newline="") as fh:  # keep the file's own line endings (CRLF on Windows)
        return fh.read()


def _write(path, text):
    tmp = path.with_name(path.name + ".slim.tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, path)


def closed(task, now=None, dry=False, _again=True):
    """Move old Closed lines of TASK (a task.md path) to task-archive.md. Returns characters moved.
    Safe while its session runs: if the file changed while this ran, it starts over once (else gives up)."""
    now = now or datetime.datetime.now()
    task = Path(task)
    try:
        raw = _read(task)
    except OSError:
        return 0
    # each line keeps its own ending: a task.md edited by several tools can mix CRLF and LF
    nl = "\r\n" if raw.count("\r\n") * 2 > raw.count("\n") else "\n"
    lines = [l for l in re.split(r"(?<=\n)", raw) if l]
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += nl
    try:
        start = next(i for i, l in enumerate(lines) if CLOSED_HEAD.match(l))
    except StopIteration:
        return 0
    end = next((i for i in range(start + 1, len(lines)) if HEAD.match(lines[i])), len(lines))
    body = lines[start + 1:end]
    trail = []
    while body and not body[-1].strip():
        trail.insert(0, body.pop())
    lead = []
    while body and not body[0].startswith("- "):
        lead.append(body.pop(0))
    today, cut = now.date(), _closed_cutoff(now)
    keep, move, used = [], [], 0
    for it in _items(body):
        head = it[0].rstrip("\r\n")
        if head.startswith(POINTER):
            continue  # rewritten below
        if "task-archive" in head and len(head) < 200 and len(it) == 1:
            keep.append(it)  # a pointer the session wrote itself
            continue
        d = _date(head, today)
        size = sum(len(l) for l in it)
        if d is not None and d >= cut and used + size <= KEEP_CLOSED:
            keep.append(it)
            used += size
        else:
            move.append(it)
    moved = "".join(l for it in move for l in it)
    if len(moved) < MIN_MOVE:
        return 0
    stamp = now.strftime("%Y-%m-%dT%H:%M")
    if dry:
        return len(moved)
    if _read(task) != raw:  # the session wrote meanwhile: never overwrite its line
        return closed(task, now, dry, False) if _again else 0
    arch = task.with_name("task-archive.md")
    with open(arch, "a", encoding="utf-8", newline="") as fh:
        fh.write(nl + nl + "## Closed lines moved %s (slim.py, kept in task.md: dated %s or later, newest %d chars)"
                 % (stamp, cut.isoformat(), KEEP_CLOSED) + nl + moved)
    new_body = lead + [l for it in keep for l in it] + [POINTER + " (moved %s: %d items; search it by id)%s" % (stamp, len(move), nl)]
    out = lines[:start + 1] + new_body + trail + lines[end:]
    _write(task, "".join(out))
    return len(moved)


def inbox(name, now=None, dry=False):
    """Move ticked inbox lines of NAME dated before yesterday to inbox/archive/NAME.md. Returns characters moved."""
    now = now or datetime.datetime.now()
    f = send.home() / "inbox" / (name + ".md")
    for _ in range(2):
        try:
            raw = _read(f)
        except OSError:
            return 0
        cut = _cutoff(now).isoformat()
        keep, move = [], []
        for l in raw.split("\n"):
            m = ITIME.match(l)
            (move if m and m.group(1) < cut else keep).append(l)
        if not move:
            return 0
        if dry:
            return sum(len(l) + 1 for l in move)
        try:
            if _read(f) != raw:
                continue  # a line arrived meanwhile: read again
        except OSError:
            return 0
        a = f.parent / "archive" / f.name
        a.parent.mkdir(exist_ok=True)
        block = ("\n".join(move) + "\n").encode("utf-8")
        with open(a, "a+b") as fh:
            # A previous run may have archived this block before its inbox rewrite failed.
            start = fh.tell() - len(block)
            fh.seek(max(0, start - 1))
            if fh.read() != (b"\n" if start > 0 else b"") + block:
                fh.write(block)
        if _read(f) != raw:
            continue
        _write(f, "\n".join(keep))
        return sum(len(l) + 1 for l in move)
    return 0


def topic(name, now=None, dry=False):
    return closed(_folder(name) / "task.md", now, dry), inbox(name, now, dry)


def names():
    m = send.home() / "managers"
    return ["entry"] + (sorted(p.name for p in m.iterdir() if p.is_dir() and (p / "task.md").exists()) if m.is_dir() else [])


def daily(now=None):
    """The alarm row with target "slim": inbox() for every topic, closed() only where no conversation runs
    (a running one may be editing task.md; its own hand-over trims it)."""
    import session
    try:
        rows = session.running()
    except Exception:
        rows = None
    out = []
    for n in names():
        try:
            i = inbox(n, now)
            c = 0
            if rows is not None and not session.find(n, rows):
                c = closed(_folder(n) / "task.md", now)
        except Exception as e:
            out.append("%s error %r" % (n, e))
            continue
        if c or i:
            out.append("%s Closed %d, inbox %d chars" % (n, c, i))
    return "slim: " + ("; ".join(out) if out else "nothing to move")


if __name__ == "__main__":
    a = sys.argv[1:]
    dry = "--dry" in a
    a = [x for x in a if x != "--dry"]
    todo = names() if (not a or a == ["--all"]) else a
    tot = [0, 0]
    for n in todo:
        c, i = topic(n, dry=dry)
        tot[0] += c
        tot[1] += i
        if c or i:
            print("%-16s task.md Closed %7d chars, inbox %7d chars %s" % (n, c, i, "(dry)" if dry else "moved"))
    print("total: Closed %d, inbox %d chars%s" % (tot[0], tot[1], " (dry run)" if dry else ""))
