#!/usr/bin/env python3
"""Alarm runner over the table in <SBK_HOME>/alarms.md.

    alarm.py --tick [--now 2000-01-31T21:05]   fire what is due (run this every 5 minutes)
    alarm.py --loop [--every 300]              stay running and tick every N seconds (see below)
    alarm.py --list [TO]                       show rows and when each last fired (with TO: only that
                                            target's rows, text in full)
    alarm.py --fire A01                        fire one row now
    alarm.py --prune                           manually remove one-time rows matching a recorded firing time
    alarm.py --add "WHEN" TO "TEXT"            add a row with the next free A-id (taken under a lock, so two
                                            sessions adding at once never get the same id); prints the id
    alarm.py --del A07 [A08 ...]               delete those rows and no other, under the same lock; prints each
                                            removed line (to replace a row: --add successfully before --del)

Table rows:   | A01 | daily 21:00 | entry | text |
              | A02 | weekly mon 09:00 | study | text |
              | M01 | weekly sun 20:00 | maintenance | text |
              | A03 | monthly 1 10:00 | maintenance | text |   (day 1-31; a short month uses its last day)
              | A04 | once 2030-01-31 18:00 | entry | text |
              | H01 | daily 21:30 | handover | long conversations: hand over to a fresh one |
              | A05 | daily 08:10 | study | [worker] check the course page for new files |
              | A06 | daily 08:15 | admin | [worker] [chrome] read the mailbox, list what needs an answer |
A row whose text starts with [worker] is gathering that needs no judgement: a one-off worker on a cheap
model does it, writes what it found into that topic's task.md, and starts the topic session only when
something needs deciding (session.py worker). [chrome] gives the worker the browser extension.
Firing first writes: to "entry" a tracker item (ledger.md), to a session (maintenance or a topic) a
line in its inbox. The same unfinished alarm is never added twice, so a missed reply cannot make
alarms pile up. Then, with live routing (config "routing": "live"), the work goes in at once: into
the running session, or the session is started in the background (session.py, same path as the
entry's routing). "handover" runs handover.py check (long conversations hand over to fresh ones);
"slim" runs slim.daily() (ticked inbox lines older than a day and Closed lines from before today move to archive
files).

Cost: the tick itself reads local files and uses no Claude quota. Only starting or messaging a
session does, so those are limited by config "wake_limits" {"per_day": N, "min_gap_min": M}: at most
N per day in total and M minutes between two for the same session; over the limit the work simply
waits in the inbox and a later tick (or the user opening the session) picks it up.

Report without being asked (live routing, the entry running): each tick also looks at the tracker.
(a) An item a topic closed ("done") that the entry has not checked one tick later is sent to the entry.
(b) An item handed to a topic that took it from its inbox and then stopped working for config
"report_idle_min" minutes (default 10) without closing it is sent to the entry, once per idle period.
(b) is skipped while an alarm row still to come, addressed to that topic, names the item (L0003): the
topic is waiting for a date, not stopped. Both are found by reading files and the session list; no model
is used to find them. The entry then
opens the evidence or the topic's task.md and tells the user what they need to know.
(c) What the user typed himself in a topic conversation is sent to the entry at the next tick (owner_words); the
prompts the kit types there are listed in state/kit-sent.jsonl and are not sent.

Computer off or asleep: nothing runs then. At the next tick a recurring row that was missed fires
once, marked "(late)", however many periods were missed; a one-time row fires late too. A row seen
for the first time (just added) only fires if it is due within the last 10 minutes.

Run it from the OS scheduler every 5 minutes (docs/ADVANCED.md A2 has the exact commands):
    Windows:  Register-ScheduledTask ... -RepetitionInterval 5 minutes, with "start when available"
    macOS:    a LaunchAgent (StartInterval 300) with PATH set; Linux: crontab with PATH set:
              */5 * * * * PATH=... python3 <bin>/alarm.py --tick
The tick appends what it prints to <SBK_HOME>/logs/alarm.log (a scheduled run has no screen).
Where no scheduled task can be registered (no administrator rights, or a policy forbids it), start
`alarm.py --loop` once at sign-in instead (a shortcut in the Startup folder, a login item): it runs
`--tick` every 5 minutes as a separate process, so an error in one tick does not stop the next. Only
one loop runs per SBK_HOME: a second one sees <SBK_HOME>/state/tick-loop.json and exits.
"""
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402
import send  # noqa: E402
import session  # noqa: E402

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LATE = datetime.timedelta(minutes=20)     # fired this much after its time: marked (late)
FIRST_SIGHT = datetime.timedelta(minutes=10)
MAX_ROWS = 20
ROW_ID = re.compile(r"^[A-Za-z]+\d+$")     # A01, M01, CE1
RETIRED_ID = re.compile(r"^<!-- retired alarm ([A-Za-z]+\d+) -->$")


def alarms_file():
    return send.home() / "alarms.md"


def table_lock():
    lock = alarms_file().with_suffix(".md.lock")

    def same_owner(pid):
        if not session.pid_alive(pid):
            return False
        if os.name != "nt":
            return True
        import ctypes
        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, int(pid)))
        if not handle:
            return True
        try:
            created, exited, system, user = (ctypes.c_ulonglong() for _ in range(4))
            if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                          ctypes.byref(system), ctypes.byref(user)):
                return True
            # FILETIME is in 100-ns ticks since 1601. A newer process inherited the PID.
            return created.value / 10000000 - 11644473600 <= lock.stat().st_mtime
        finally:
            kernel.CloseHandle(handle)

    return ledger.locked(lock=lock, owner_alive=same_owner)


def state_file():
    return send.home() / "state" / "alarms.json"


def read_rows():
    rows = []
    try:
        lines = alarms_file().read_text(encoding="utf-8").splitlines()
    except Exception:
        return rows
    for line in lines:
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4 or not ROW_ID.match(cells[0]):
            continue
        rows.append({"id": cells[0], "when": cells[1], "to": cells[2], "text": "|".join(cells[3:]).strip()})
    return rows


def unread_rows(now):
    """Table lines that carry a readable schedule but an id read_rows() does not take: they would never fire, so
    --list and --tick name them (a hand-written two-letter id was dropped without a word)."""
    try:
        lines = alarms_file().read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    out = []
    for line in lines:
        s = line.strip()
        cells = [c.strip() for c in s.strip("|").split("|")]
        if s.startswith("|") and len(cells) >= 4 and not ROW_ID.match(cells[0]) and due_time(cells[1], now):
            out.append("WARNING: this row never fires, its id is not letters then digits: %s | %s | %s"
                       % (cells[0] or "(no id)", cells[1], cells[2]))
    return out


def load_state():
    try:
        state = json.loads(state_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("alarm firing history must be a JSON object")
    return state


def replace_text(path, text, newline=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".%d.tmp" % os.getpid())
    try:
        with tmp.open("w", encoding="utf-8", newline=newline) as out:
            out.write(text)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_state(st):
    replace_text(state_file(), json.dumps(st, indent=1))


def _month_before(now, day):
    prev = now.replace(day=1) - datetime.timedelta(days=1)
    return prev.replace(day=min(day, prev.day))


def due_time(when, now):
    """Return (latest scheduled datetime <= now, kind), or None if unreadable. "once" returns its time."""
    w = when.lower().split()
    try:
        if w[0] == "daily":
            hh, mm = map(int, w[1].split(":"))
            t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            return (t if t <= now else t - datetime.timedelta(days=1)), "daily"
        if w[0] == "weekly":
            hh, mm = map(int, w[2].split(":"))
            day = DAYS.index(w[1][:3])
            base = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            t = base - datetime.timedelta(days=(now.weekday() - day) % 7)
            return (t if t <= now else t - datetime.timedelta(days=7)), "weekly"
        if w[0] == "monthly":
            day = int(w[1])
            hh, mm = map(int, w[2].split(":"))
            if not 1 <= day <= 31:
                return None
            nxt = (now.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
            last = (nxt - datetime.timedelta(days=1)).day
            t = now.replace(day=min(day, last), hour=hh, minute=mm, second=0, microsecond=0)
            if t > now:
                t = _month_before(now, day).replace(hour=hh, minute=mm, second=0, microsecond=0)
            return t, "monthly"
        if w[0] == "once":
            return datetime.datetime.strptime(w[1] + " " + w[2], "%Y-%m-%d %H:%M"), "once"
    except Exception:
        return None
    return None


def fire(row, late=False, now=None):
    text = row["text"] + (" (late)" if late else "")
    tag = "[alarm %s] %s" % (row["id"], text)
    to = row["to"].lower()
    if to == "handover":
        import handover
        return handover.check_all()
    if to == "slim":
        import slim
        return slim.daily(now)
    if to == "entry":
        mark = "[alarm %s]" % row["id"]
        with ledger.locked():
            head, items = ledger.load()
            if any(i[3].startswith(mark) and i[1] not in ledger.CLOSED for i in items):
                return "skipped (same alarm still open)"
            nxt = max([int(i[0][1:]) for i in items] + [0]) + 1
            items.append(["L%04d" % nxt, "open", ledger.now(), ledger.clean(tag), ""])
            ledger.save(head, items)
        res = "ledger L%04d" % nxt
        if session.cfg().get("routing") == "live" and session.find("entry"):
            res += ", " + session.deliver("entry", tag, "L%04d" % nxt, scheduled=True, now=now)
        return res
    if not (send.home() / "managers" / row["to"]).is_dir():
        return "no session folder: " + row["to"]
    if row["text"].lower().startswith("[worker]"):
        res = session.worker(row["to"], row["id"], text, now)
        if res:
            return res  # None: no live routing or over the limit, so it waits in the inbox like any alarm
    try:
        inbox = (send.home() / "inbox" / (row["to"] + ".md")).read_text(encoding="utf-8").splitlines()
    except Exception:
        inbox = []
    if any(l.startswith("- [ ]") and ("[alarm %s]" % row["id"]) in l for l in inbox):
        return "skipped (same alarm still unticked in the inbox of %s)" % row["to"]
    return "inbox of %s: %s" % (row["to"], session.deliver(row["to"], tag, "ALARM", scheduled=True, now=now))


def nudge(name, c, now):
    """A running session that sits idle with unticked inbox lines gets one note to take them (send.py
    writes only the inbox line; drain() skipped every running session, so one topic sat idle 14:27-15:2x
    on 11-28 with L0950/L0957 waiting). Only after the newest line is "nudge_idle_min" (default 5)
    minutes old, and at most twice per newest line, the second time an hour after the first."""
    inbox = send.home() / "inbox" / (name + ".md")
    try:
        lines = [l for l in inbox.read_text(encoding="utf-8").splitlines() if l.startswith("- [ ]")]
        age = (time.time() - inbox.stat().st_mtime) / 60
    except Exception:
        return
    if not lines or age < float(c.get("nudge_idle_min", 5)):
        return
    sf = send.home() / "state" / "nudged.json"
    try:
        st = json.loads(sf.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    rec = st.get(name) or {}
    last = lines[-1]
    if rec.get("line") == last:
        try:
            gap = (now - datetime.datetime.strptime(rec.get("at", ""), "%Y-%m-%dT%H:%M")).total_seconds() / 60
        except Exception:
            gap = 1e9
        if rec.get("n", 0) >= 2 or gap < 60:
            return
        n = rec.get("n", 0) + 1
    else:
        n = 1
    note = ("Your inbox has %d unticked line(s), the newest from %s; you are idle. Take them into task.md now, "
            "tick each, and work them." % (len(lines), (last.split("|")[1].strip() if last.count("|") >= 2 else "?")))
    ok = session.push(name, note)
    print(("nudged %s (idle, %d unticked line(s))" if ok else "nudge failed for %s (idle, %d unticked line(s))") % (name, len(lines)))
    if ok:
        st[name] = {"line": last, "at": now.strftime("%Y-%m-%dT%H:%M"), "n": n}
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def drain(now):
    """Live routing: a session with unticked inbox lines that is not running is started (within limits)."""
    c = session.cfg()
    managers = send.home() / "managers"
    if (c.get("routing") != "live" and not session.dry()) or not managers.is_dir():
        return
    waiting = [d.name for d in sorted(managers.iterdir()) if d.is_dir() and session.unticked(d.name)]
    hot = session.hot_all()
    waiting.sort(key=lambda n: session.rank(n, hot), reverse=True)  # hot first, then session_priority
    if not waiting:
        return  # nothing waits: no claude call, no quota
    rows = session.running()
    for i, name in enumerate(waiting):
        r = session.find(name, rows)
        if r:
            if r.get("status") == "idle":
                nudge(name, c, now)
            continue
        ok, why, st = session.wake_ok(name, c, now)
        if not ok:
            print("%s waits: %s" % (name, why))
            continue
        rc = session.open_session(name, "Scheduled start: your inbox has %d unticked line(s)." % session.unticked(name))
        if rc == 0:
            session.count_wake(st, name, now)
        elif rc == 3:
            rest = [n for n in waiting[i + 1:] if not session.find(n, rows)]
            if rest:
                print("also waiting for room: " + ", ".join(rest))
            break  # full: one CAP line per tick, not one per waiting session


def stuck_file():
    return send.home() / "state" / "stuck.json"


def _inbox_times(name):
    """[(time, line)] of NAME's unticked inbox lines that carry a time ('- [ ] L0012 | 2026-12-23T08:40 | ...')."""
    try:
        text = (send.home() / "inbox" / (name + ".md")).read_text(encoding="utf-8")
    except Exception:
        return []
    out = []
    for line in text.splitlines():
        m = re.match(r"- \[ \][^|]*\|\s*(\d{4}-\d\d-\d\dT\d\d:\d\d)", line)
        if m:
            try:
                out.append((datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M"), line))
            except ValueError:
                pass
    return out


def local_checks(now):
    """Optional <SBK_HOME>/local/tick_check.py: checks of this computer's own (a browser, a disk) that the kit cannot
    know. Each line it prints is one problem, 'key<TAB>text'; the key names the thing (one notice per key per
    stuck_repeat_hours). Missing, failing or slower than 90 s: nothing."""
    p = send.home() / "local" / "tick_check.py"
    if not p.is_file():
        return []
    try:
        r = subprocess.run([sys.executable, "-X", "utf8", str(p), "--now", now.strftime("%Y-%m-%dT%H:%M")],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                           stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return []
    if r.returncode != 0:
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        key, tab, text = line.partition("\t")
        if tab and key.strip() and text.strip():
            out.append((key.strip()[:120], text.strip()[:600]))
    return out


def stuck(now, news=None, checks=None):
    """Tell the entry, without being asked, when work is stuck: (1) a topic not running while an unticked inbox
    line of it is older than stuck_min (60): no place under the cap, a wake limit, a start that failed; (2) a
    running topic with such a line whose transcript has not moved for stuck_min; (3) what local/tick_check.py
    reports (local_checks). One notice per topic or key per stuck_repeat_hours (2). Only files and `claude agents`
    are read; Claude is called (one courier push) only when something is stuck. On 2026-11-28 four topics
    waited from 19:12-22:09 to past 01:00 with requests in their inboxes while six
    topics held every place; the tick wrote a CAP line every two minutes and the user found it himself."""
    c = session.cfg()
    if c.get("routing") != "live" and not session.dry():
        return ""
    managers = send.home() / "managers"
    if not managers.is_dir():
        return ""
    limit = float(c.get("stuck_min", 60))
    old = {}
    for d in sorted(managers.iterdir()):
        if not d.is_dir() or d.name == "entry":
            continue
        lines = _inbox_times(d.name)
        aged = [t for t, _ in lines if (now - t).total_seconds() / 60 >= limit]
        if aged:
            old[d.name] = (min(aged), [line for _, line in lines])
    extra = local_checks(now) if checks is None else checks
    if not old and not extra:
        return ""  # nothing old waits: no claude call at all
    try:
        st = json.loads(stuck_file().read_text(encoding="utf-8"))
    except Exception:
        st = {}
    repeat = float(c.get("stuck_repeat_hours", 2)) * 3600

    def due(key):
        return now.timestamp() - float(st.get(key, 0) or 0) >= repeat

    old = {n: v for n, v in old.items() if due(n)}
    extra = [(k, t) for k, t in extra if due(k)]
    if not old and not extra:
        return ""
    rows = session.running()
    cap = int(c.get("max_sessions", 2))
    others = [r for r in rows if r["name"] != "entry"]
    hot = session.hot_all(now)
    import handover
    notes, told = [], []
    for name, (first, lines) in sorted(old.items()):
        n = len(lines)
        mins = int((now - first).total_seconds() // 60)
        r = session.find(name, rows)
        if r:
            src = handover.transcript(r.get("sessionId"))
            quiet = (now.timestamp() - src.stat().st_mtime) / 60 if src else None
            if quiet is None or quiet < limit:
                continue  # running and writing: it works, perhaps on something else first
            notes.append("%s runs (%s) but has not written for %d min; %d unticked inbox line(s), the oldest from %s (%d min)"
                         % (name, r.get("status") or "?", quiet, n, first.strftime("%m-%d %H:%M"), mins))
        else:
            ok, why, _ = session.wake_ok(name, c, now)
            if not ok:
                reason = why
            elif len(others) >= cap:
                reason = "no place: %d of %d places taken" % (len(others), cap)
            else:
                reason = "not started although a place is free (the start failed or is held)"
            notes.append("%s is not running: %d unticked inbox line(s), the oldest from %s (%d min); %s"
                         % (name, n, first.strftime("%m-%d %H:%M"), mins, reason))
        told.append(name)
        if news is not None:
            news.append(("stuck", name, lines))
    for key, text in extra:
        notes.append(text)
        told.append(key)
    if news is not None:
        news.extend(("local", key, text) for key, text in extra)
        return ""
    if not notes:
        return ""
    running = ", ".join("%s (%s%s)" % (r["name"], r.get("status") or "?", ", hot" if r["name"] in hot else "")
                        for r in others) or "none"
    text = ("Stuck work found by the alarm tick (nobody asked for it). Act now, do not wait for the user: make room "
            "(hand over or stop a running topic that can wait), mark the waiting topic hot (session.py hot <name>) "
            "so it gets the next place, open it, or tell the user only what they must do.\n- " + "\n- ".join(notes)
            + "\nRunning now (%d of %d places): %s" % (len(others), cap, running))
    if not (session.find("entry", rows) or session.dry()):
        return ""  # keep_entry starts the entry; the next tick tells it
    if not session.push("entry", text):
        return ""
    for name in told:
        st[name] = int(now.timestamp())
    try:
        stuck_file().parent.mkdir(parents=True, exist_ok=True)
        stuck_file().write_text(json.dumps(st, indent=1), encoding="utf-8")
    except Exception:
        pass
    return text


def owner_words_file():
    return send.home() / "state" / "owner-words.json"


def _project_dir(folder):
    """Where Claude Code keeps the transcripts of conversations started in FOLDER."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    return base / re.sub(r"[^A-Za-z0-9]", "-", str(folder))


def _local_time(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except Exception:
        return None


def _kit_heads(now, days=3):
    """sent_head() of every prompt the kit typed into a session in the last DAYS days (session.note_sent)."""
    f = session.kit_sent_file()
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except Exception:
        return set()
    cut = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    keep, heads = [], set()
    for line in lines:
        try:
            j = json.loads(line)
        except Exception:
            continue
        if str(j.get("at", "")) >= cut:
            keep.append(line)
            heads.add(j.get("head", ""))
    if len(keep) < len(lines) and f.stat().st_size > 200000:
        try:  # lines note_sent appended since the read above stay (else they would be taken for the user's own words)
            keep += f.read_text(encoding="utf-8").splitlines()[len(lines):]
            f.write_text("\n".join(keep) + "\n", encoding="utf-8")
        except Exception:
            pass
    return heads


OWNER_SKIP = ("Another Claude session sent a message", "<cross-session-message", "This session is being continued")


def _owner_text(rec, heads, human_text):
    """The user's own words in a topic transcript record, or None (kit prompts, other sessions, scripted runs)."""
    t = human_text(rec)
    if not t or t.startswith(OWNER_SKIP):
        return None
    if str(rec.get("entrypoint") or "").startswith("sdk") or rec.get("promptSource") in ("sdk", "system"):
        return None
    if session.sent_head(t) in heads:
        return None
    return t


def owner_words(now):
    """Tell the entry what the user wrote directly in a topic conversation (he opened it and typed there), at the next
    tick: the entry does not see those words otherwise (seen: he told a topic that a bot had joined a server; the topic
    told the entry 11 minutes later, after he had asked the entry why it did not know). A prompt the kit typed there
    looks the same in the transcript and is told apart by state/kit-sent.jsonl. Reads only what the transcripts
    gained since the last tick (state/owner-words.json); the first run only notes where each file ends. One courier
    push for all topics, only when there is something; words not delivered wait for the next tick."""
    c = session.cfg()
    if c.get("routing") != "live" and not session.dry():
        return ""
    managers = send.home() / "managers"
    if not managers.is_dir():
        return ""
    import handover  # puts the hooks folder on the path; human_text is the same rule the hand-over uses
    try:
        st = json.loads(owner_words_file().read_text(encoding="utf-8"))
    except Exception:
        st = {}
    first = "since" not in st
    since = st.get("since") or ""
    pos, told, pending = st.get("pos") or {}, st.get("told") or {}, list(st.get("pending") or [])
    stamp = now.strftime("%Y-%m-%dT%H:%M:%S")
    heads = _kit_heads(now)
    new_pos, found = {}, []
    for d in sorted(managers.iterdir()):
        if not d.is_dir() or d.name == "entry":
            continue
        pdir = _project_dir(d)
        for f in (sorted(pdir.glob("*.jsonl")) if pdir.is_dir() else []):
            key = str(f)
            try:
                size = f.stat().st_size
            except OSError:
                continue
            start = pos.get(key)
            new_pos[key] = size
            if first or start == size:
                continue
            known = start is not None and start <= size
            start = start if known else 0  # a new file: a resumed conversation copies the old records into it
            try:
                with open(f, "rb") as fh:
                    fh.seek(start)
                    data = fh.read(size - start)
            except OSError:
                new_pos[key] = pos.get(key, 0)
                continue
            end = data.rfind(b"\n") + 1
            new_pos[key] = start + end  # a line still being written is read at the next tick
            for line in data[:end].splitlines():
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                text = _owner_text(rec, heads, handover.human_text)
                if not text:
                    continue
                when = _local_time(rec.get("timestamp"))
                if not when or (not known and when.strftime("%Y-%m-%dT%H:%M:%S") <= since):
                    continue
                uid = rec.get("uuid") or "%s:%s" % (key, rec.get("timestamp"))
                if uid in told:
                    continue
                told[uid] = stamp
                one = " ".join(text.split())
                found.append((when, "%s %s: 「%s」" % (d.name, when.strftime("%m-%d %H:%M"),
                                                       one if len(one) <= 600 else one[:600] + "…")))
    pending += [line for _, line in sorted(found)]
    sent = ""
    if pending and (session.find("entry") or session.dry()):
        text = ("The user wrote directly in a topic conversation, not through you (found by the alarm tick). Bring "
                "your picture of that topic up to date (its task.md, the tracker) and act on what concerns you or "
                "another topic; the topic itself acts on his words, so do not pass them to it again.\n- "
                + "\n- ".join(pending[-30:]))
        if session.push("entry", text):
            sent, pending = text, []
    cut = (now - datetime.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
    st = {"since": stamp, "pos": new_pos, "told": {k: v for k, v in told.items() if v >= cut},
          "pending": pending[-30:]}
    try:
        owner_words_file().parent.mkdir(parents=True, exist_ok=True)
        owner_words_file().write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return sent


def keep_entry(now, checks=None):
    """config.json "keep_entry": true (live routing): the entry is the conversation the user talks to, also
    from another device, and the supervisor may stop an idle one (low memory, a restart of the computer).
    When no entry is running, the tick starts it again; the stopped conversation continues. With something
    new for it, try on this tick. Retry the same undelivered work after 10 minutes; with nothing new
    try every "keep_entry_idle_min" minutes (default 60). Outside the daily wake limit."""
    c = session.cfg()
    if not c.get("keep_entry") or (c.get("routing") != "live" and not session.dry()):
        return ""
    if session.find("entry"):
        return ""
    mark = send.home() / "state" / "keep-entry.json"
    try:
        rec = json.loads(mark.read_text(encoding="utf-8"))
        last = datetime.datetime.strptime(rec["last"], "%Y-%m-%dT%H:%M")
    except Exception:
        rec, last = {}, None
    news = []
    complete = True
    try:
        lines = (send.home() / "inbox" / "entry.md").read_text(encoding="utf-8").splitlines()
        news.extend(("inbox", line) for line in lines if line.startswith("- [ ]"))
    except UnicodeDecodeError:
        complete = False
    except OSError:
        pass
    try:
        pending = json.loads(owner_words_file().read_text(encoding="utf-8")).get("pending") or []
        news.extend(("words", line) for line in pending)
    except (OSError, ValueError):
        pass
    stuck(now, news, checks)
    try:
        items = ledger.load()[1]
        news.extend(("alarm", i[0], i[2]) for i in items if i[1] == "open" and i[3].startswith("[alarm "))
        report(now, news, items)
    except (OSError, UnicodeError) as err:
        complete = False
        print("entry: cannot check tracker (%r)" % (err,))
    # Persist hashes, not the contents of pending messages. An attempted start is not a successful one.
    keys = {hashlib.sha256(json.dumps(item).encode()).hexdigest(): item for item in news}
    seen = set(rec.get("seen", ()))
    attempted = set(rec.get("attempted", ()))
    if "seen" not in rec:  # an older marker was written before the start returned
        since = rec.get("at") or rec.get("last") or ""
        attempted.update(k for k, item in keys.items() if item[0] == "alarm" and item[2] <= since)

    def save(stamp, tried, confirmed):
        try:
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(json.dumps({"last": stamp, "attempted": sorted(tried),
                                        "seen": sorted(confirmed)}), encoding="utf-8")
        except OSError:
            pass

    fresh = keys.keys() - attempted - seen
    waiting = [item[0] for k, item in keys.items() if k not in seen or item[0] in ("inbox", "words")]
    elapsed = abs(now - last).total_seconds() / 60 if last else float("inf")
    if not fresh and elapsed < (10 if waiting else float(c.get("keep_entry_idle_min", 60))):
        if complete and (seen | attempted) - keys.keys():
            save(rec["last"], keys.keys() & attempted, keys.keys() & seen)
        return ""
    if complete:
        seen.intersection_update(keys)
    stamp = now.strftime("%Y-%m-%dT%H:%M")
    tried = keys.keys() if complete else keys.keys() | attempted
    save(stamp, tried, seen)
    already_opened = "entry" in session._OPENED
    rc = session.open_session("entry", "Started again by the alarm tick: the entry was not running. "
                                       "Read task.md and the tracker (status.py) and carry on with what is open.")
    started = rc == 0 and not already_opened and "entry" in session._OPENED
    if started and keys.keys() - seen:
        save(stamp, tried, seen | keys.keys())
    if rc == 0 and not started:
        return "entry: start already pending"
    why = " (new: %s)" % ", ".join(sorted(set(waiting))) if waiting else " (idle heartbeat)"
    return ("entry: started again" if rc == 0 else "entry: not running and could not be started (rc %s)" % rc) + why


def report_file():
    return send.home() / "state" / "report.json"


def report(now, news=None, items=None):
    """See "Report without being asked" above. Returns the text sent to the entry, or ""."""
    c = session.cfg()
    if c.get("routing") != "live" and not session.dry():
        return ""
    if items is None:
        _, items = ledger.load()
    done = [i for i in items if i[1] == "done"]
    handed = [i for i in items if i[1].startswith("dispatched:")]
    try:
        st = json.loads(report_file().read_text(encoding="utf-8"))
    except Exception:
        st = {}
    seen = {k: v for k, v in (st.get("done") or {}).items() if k in {i[0] for i in done}}
    stale = {k: v for k, v in (st.get("stale") or {}).items() if k in {i[0] for i in handed}}
    notes, mark_done, mark_stale = [], [], {}
    for lid, _st, _ts, text, ev in done:
        if lid not in seen:
            seen[lid] = "seen"      # first sight: the topic's own message to the entry gets one tick
        elif seen[lid] == "seen":
            notes.append("Done by a topic, not checked by you yet: %s %s (ev: %s)" % (lid, text[:200], ev[:200]))
            mark_done.append(lid)
    rows = session.rows_all() if handed else []
    idle = float(c.get("report_idle_min", 10)) * 60
    if handed:
        import handover
    waiting = set()  # an item a row still to come will wake its topic for: it waits for a date, not stopped
    for row in read_rows() if handed else []:
        res = due_time(row["when"], now)
        if res and (res[1] != "once" or res[0] > now):
            waiting.update((row["to"], m) for m in re.findall(r"\bL\d{3,}\b", row["text"]))
    repeat = float(c.get("report_repeat_hours", 24)) * 3600
    for lid, status, its, text, _ev in handed:
        name = status.split(":", 1)[1].strip()
        if (name, lid) in waiting:
            continue
        if session.unticked(name):
            continue                # not taken from the inbox yet: drain() starts the session
        alive = [r for r in rows if r["name"] == name and r["alive"]]
        r = alive[0] if alive else session.resumable(name, rows)
        if not r or (r["alive"] and r["status"] == "busy"):
            continue
        src = handover.transcript(r["sessionId"])
        if not src:
            continue
        last = int(src.stat().st_mtime)
        if now.timestamp() - last < idle:
            continue
        prev = stale.get(lid)
        if isinstance(prev, (int, float)):  # the older format: the transcript time it was reported at
            prev = {"item": its, "at": prev}
        # once reported, an item is told again only when the item itself changed or after a day: the
        # topic's transcript moves with any other work, which re-reported the same items within the hour
        # (one topic, 4 items twice, 11-26)
        if isinstance(prev, dict) and prev.get("item") == its and now.timestamp() - float(prev.get("at", 0)) < repeat:
            continue
        notes.append("Handed to %s, which stopped working at %s without closing it: %s %s"
                     % (name, datetime.datetime.fromtimestamp(last).strftime("%m-%d %H:%M"), lid, text[:200]))
        mark_stale[lid] = {"item": its, "at": int(now.timestamp())}
    if news is not None:
        news.extend(("report", note) for note in notes)
        return ""
    sent = ""
    if notes and (session.find("entry") or session.dry()):
        text = ("Report from the alarm tick (nobody asked for it). For a finished item: open the evidence itself; "
                "if it holds, ledger.py verify and give the user the result now. For a stopped one: read that "
                "topic's task.md; if the work is finished have it closed, if it waits for something tell the "
                "user only what they must do or decide.\n- " + "\n- ".join(notes))
        if session.push("entry", text):
            sent = text
            for lid in mark_done:
                seen[lid] = "pushed"
            stale.update(mark_stale)
    try:
        report_file().parent.mkdir(parents=True, exist_ok=True)
        report_file().write_text(json.dumps({"done": seen, "stale": stale}, indent=1), encoding="utf-8")
    except Exception:
        pass
    return sent


def tick(now):
    st = load_state()
    rows = read_rows()
    for line in unread_rows(now):
        print(line)
    for row in rows:
        res = due_time(row["when"], now)
        if not res:
            print("%s: cannot read '%s'" % (row["id"], row["when"]))
            continue
        sched, kind = res
        key = sched.strftime("%Y-%m-%dT%H:%M")
        if now < sched or st.get(row["id"]) == key:
            continue
        if row["id"] not in st and kind != "once" and now - sched > FIRST_SIGHT:
            st[row["id"]] = key  # a row just added: start from its next time, do not fire a past one
            continue
        try:
            result = fire(row, late=now - sched > LATE, now=now)
        except (OSError, ledger.TrackerBusy) as exc:
            print("%s: delivery failed: %s" % (row["id"], exc))
            continue
        print("%s: %s" % (row["id"], result))
        if result.startswith("no session folder: "):
            continue
        st[row["id"]] = key
    save_state(st)
    cfg = session.cfg()
    recovery = cfg.get("keep_entry") and (cfg.get("routing") == "live" or session.dry())
    said = owner_words(now) if recovery else ""
    checks = local_checks(now) if recovery and (send.home() / "managers").is_dir() else None
    kept = keep_entry(now, checks)
    if kept:
        print(kept)
    if session.cfg().get("routing") == "live" or session.dry():
        for line in session.dedupe():
            print("DUPLICATE: " + line)
        for line in session.prune():  # dead rows beside a newer one (12-01: two rows of one topic, two of the entry)
            print("OLD ROW: " + line)
    drain(now)
    if not recovery or (not said and kept.startswith("entry: started again")):
        said = owner_words(now)  # send words queued by this tick before the entry was available
    if said:
        print("owner words: %d line(s) sent to the entry:\n  " % said.count("\n- ") + said.replace("\n", "\n  "))
    jam = stuck(now, checks=checks)
    if jam:
        print("stuck: %d topic(s) told to the entry:\n  " % jam.count("\n- ") + jam.replace("\n", "\n  "))
    told = report(now)
    if told:
        print("report: %d line(s) sent to the entry" % told.count("\n- "))
    if session.cfg().get("routing") == "live" or (send.home() / "state" / "handover_due.json").exists():
        import handover  # also flags running sessions above the hand-over size (no prompt needed)
        dead, attempted = handover.refused(now.timestamp())
        if dead:
            print("refused: " + dead)
        res = handover.due(now.timestamp(), allow_replacement=not attempted)
        if res:
            print("handover: " + res)
    try:  # one row per topic, with its name, in the Claude app's list too (rows a renewal or resume left)
        if session.cfg().get("routing") == "live" and session.cloud_tidy(quiet=True):
            print("cloud list tidied")
    except Exception as e:
        print("cloud list: %r" % (e,))
    if len(rows) > int(session.cfg().get("alarm_rows_warn", MAX_ROWS)):
        print("WARNING: %d alarm rows. Alarms multiply; delete the ones nobody acts on." % len(rows))


def listing(now, to=None):
    """All rows with their text cut to 50 characters, or one target's rows in full (a topic finds its own
    rows without opening the whole table)."""
    try:
        st = load_state()
        default_last = "never"
    except (OSError, ValueError) as exc:
        print("WARNING: cannot read alarm firing history: %s" % exc)
        st = {}
        default_last = "unknown"
    rows = read_rows()
    ids = [r["id"] for r in rows]
    if to:
        normalize = str.lower if to.lower() in ("entry", "handover", "slim") else os.path.normcase
        rows = [r for r in rows if normalize(r["to"]) == normalize(to)]
    for row in rows:
        res = due_time(row["when"], now)
        print("%-4s %-24s -> %-10s last=%s  %s" % (row["id"], row["when"], row["to"],
                                                 st.get(row["id"], default_last), row["text"] if to else row["text"][:50]))
        if not res:
            print("     ^ cannot read the schedule")
    print("%d rows" % len(rows))
    for line in unread_rows(now):
        print(line)
    dup = sorted({r["id"] for r in rows if ids.count(r["id"]) > 1})
    if dup:
        print("WARNING: the same id on more than one row: %s (they share one fired state; give one a new id with --add)" % ", ".join(dup))
    c = session.cfg()
    lim = c.get("wake_limits") or {}
    print("routing: %s  sessions at once: %s  wake limits: %s/day, %s min apart" % (
        c.get("routing", "inbox"), c.get("max_sessions", 2), lim.get("per_day", 4), lim.get("min_gap_min", 120)))
    warn = int(c.get("alarm_rows_warn", MAX_ROWS))  # the same number the tick warns at
    if len(rows) > warn:
        print("WARNING: more than %d rows" % warn)


def retired_ids(lines):
    matches = (RETIRED_ID.fullmatch(line.strip()) for line in lines)
    return {match[1] for match in matches if match}


def add(when, to, text, now):
    """Append | Ann | WHEN | TO | TEXT | with the next free A-number. Ids were taken by reading the last row,
    and sessions adding rows at the same minute took the same id."""
    if not due_time(when, now):
        print("cannot read the schedule: %s (see the table header for the forms)" % when)
        return None
    if not to.strip() or not text.strip():
        print("TO and TEXT must not be empty")
        return None
    with table_lock():
        p = alarms_file()
        lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
        # ids in the fired state count too: a pruned row's id given out again would carry its old fired time
        ids = {r["id"] for r in read_rows()} | retired_ids(lines) | set(load_state())
        nums = [int(i[1:]) for i in ids if i[:1] == "A" and i[1:].isdigit()]
        rid = "A%02d" % (max(nums, default=0) + 1)
        row = "| %s | %s | %s | %s |" % (rid, when.strip(), to.strip(), " ".join(text.split()))
        last = max((i for i, ln in enumerate(lines) if ln.strip().startswith("|")), default=None)
        if last is None:
            lines += ["", "| id | when | to | text |", "|---|---|---|---|", row]
        else:
            lines.insert(last + 1, row)
        try:
            replace_text(p, "\n".join(lines) + "\n")
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or last != len(lines) - 2:
                raise
            # Windows readers can allow writes while refusing rename. For a final row,
            # one append preserves all existing bytes, including the table's line endings.
            with p.open("rb+") as out:
                out.seek(-1, os.SEEK_END)
                separator = b"" if out.read(1) in (b"\n", b"\r") else os.linesep.encode("ascii")
                out.write(separator + (row + os.linesep).encode("utf-8"))
    print(rid)
    return rid


def prune(now):
    """Remove one-time rows whose schedule matches the recorded firing time, on an explicit prune."""
    with table_lock():
        st = load_state()
        p = alarms_file()
        if not p.exists():
            return "removed 0 fired one-time rows"
        keep, dropped = [], 0
        for line in p.read_text(encoding="utf-8").splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if line.strip().startswith("|") and len(cells) >= 4 and cells[1].lower().startswith("once"):
                res = due_time(cells[1], now)
                if res and st.get(cells[0]) == res[0].strftime("%Y-%m-%dT%H:%M"):
                    dropped += 1
                    continue
            keep.append(line)
        if dropped:
            replace_text(p, "\n".join(keep) + "\n")
    return "removed %d fired one-time rows" % dropped


def delete(ids):
    """Delete the rows with these ids and nothing else, under the lock add() takes. With no command for this,
    a session copied the table, edited the copy and wrote the whole file back, which dropped a row another
    session had added meanwhile. Prints every removed line; False when an id has no row."""
    ids = list(dict.fromkeys(ids))
    gone = {}
    with table_lock():
        p = alarms_file()
        lines, keep = [], []
        if p.exists():
            with p.open(encoding="utf-8", newline="") as src:
                lines = src.readlines()
        for line in lines:
            s = line.strip()
            cells = [c.strip() for c in s.strip("|").split("|")] if s.startswith("|") else [""]
            first = cells[0]
            # a row the runner cannot read (unread_rows) can be removed too; the header and the rule line cannot
            if first in ids and len(cells) >= 4 and (ROW_ID.match(first) or due_time(cells[1], datetime.datetime.now())):
                gone.setdefault(first, []).append(line)
            else:
                keep.append(line)
        retired = retired_ids(lines)
        for rid in ids:
            if rid not in gone:
                print("no such alarm: " + rid)
            elif rid in retired:
                print("retired alarm id: " + rid)
            elif len(gone[rid]) > 1:
                print("ambiguous alarm id: " + rid)
        if any(rid in retired or len(gone.get(rid, [])) != 1 for rid in ids):
            return False
        # Reserve each importable ID in the same atomic write that removes its row.
        markers = ["<!-- retired alarm %s -->\n" % rid for rid in ids if ROW_ID.fullmatch(rid)]
        replace_text(p, "".join(markers + keep), newline="")
    for rid in ids:
        print("deleted " + gone[rid][0].rstrip("\r\n"))
    return True


def loop(every):
    """Tick every `every` seconds until the process is ended. One loop per SBK_HOME."""
    mark = send.home() / "state" / "tick-loop.json"
    try:
        old = json.loads(mark.read_text(encoding="utf-8"))
    except Exception:
        old = {}
    if old.get("pid") != os.getpid() and session.pid_alive(old.get("pid")):
        print("a tick loop is already running for this folder (pid %s, since %s)" % (old.get("pid"), old.get("since")))
        return 0
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(json.dumps({"pid": os.getpid(), "since": ledger.now(), "every": every}), encoding="utf-8")
    left = int(os.environ.get("SBK_LOOP_MAX", "0"))  # the selftest stops it after N ticks
    while True:
        try:
            subprocess.run([sys.executable, str(Path(__file__).resolve()), "--tick"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass  # the tick writes its own log; the next one runs anyway
        if left:
            left -= 1
            if not left:
                break
        time.sleep(every)
    try:
        mark.unlink()
    except Exception:
        pass
    return 0


def main():
    a = sys.argv[1:]
    # --tick runs from the OS scheduler: its output is also kept in <SBK_HOME>/logs/alarm.log. Under
    # pythonw.exe (the Windows task) there is no stdout at all, and before 0.2.8 the next line crashed.
    ledger.setup_output("alarm" if "--tick" in a else None)
    now = datetime.datetime.now().replace(second=0, microsecond=0)
    if "--now" in a:
        now = datetime.datetime.strptime(a[a.index("--now") + 1], "%Y-%m-%dT%H:%M")
    if "--loop" in a:
        every = int(a[a.index("--every") + 1]) if "--every" in a else 300
        sys.exit(loop(max(1, every)))
    elif "--tick" in a:
        tick(now)
    elif "--list" in a:
        i = a.index("--list")
        listing(now, a[i + 1] if len(a) > i + 1 and not a[i + 1].startswith("--") else None)
    elif "--prune" in a:
        print(prune(now))
    elif "--add" in a:
        i = a.index("--add")
        if len(a) < i + 4:
            sys.exit('usage: alarm.py --add "WHEN" TO "TEXT"')
        sys.exit(0 if add(a[i + 1], a[i + 2], a[i + 3], now) else 1)
    elif "--del" in a:
        ids = a[a.index("--del") + 1:]
        if not ids:
            sys.exit("usage: alarm.py --del A07 [A08 ...]")
        sys.exit(0 if delete(ids) else 1)
    elif "--fire" in a:
        rid = a[a.index("--fire") + 1]
        row = next((r for r in read_rows() if r["id"] == rid), None)
        print(fire(row, now=now) if row else "no such alarm: " + rid)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
