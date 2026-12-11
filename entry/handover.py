#!/usr/bin/env python3
"""Hand a long conversation over to a fresh one, without losing what was asked.

    handover.py check            every kit session in the background, running or stopped: ask the ones above the
                                 threshold that are idle for their hand-over and flag them (a stopped one is woken
                                 with it); it returns at once and the tick's `due` replaces each one later (the
                                 alarm row "handover" runs this)
    handover.py size NAME        how many tokens the running session NAME carries now
    handover.py run NAME         hand NAME over now, whatever its size
    handover.py due              replace the background sessions a hook flagged as too long, once their
                                 task.md is written and they are idle (the alarm tick runs this)
    handover.py words FILE.jsonl OUT.md      write the user's words of one transcript to OUT.md
    handover.py dropped [NAME]   open tracker items a topic's task.md no longer carries (the weekly review
                                 runs it; at every replacement they become inbox lines of that topic)

A session's state lives only in two files: its task.md and its words file. So a long conversation can
be replaced by a fresh one at any time:
  a) the running session is asked to write its hand-over into task.md (Now section:
     decisions still in force with the user's words and dates, work half done, next steps; finished
     items one line each under Closed, the long text appended to task-archive.md);
  b) once task.md has changed and the session is idle, the user's words (and the messages it got from
     the entry) are copied out of its transcript into old-<id>-words.md in its folder;
  c) the old session is stopped and removed from the list (its transcript stays on disk); Closed lines of
     task.md from before today and ticked inbox lines older than a day move to archive files (slim.py), so the
     fresh one reads less;
  d) a new session with the same name starts and reads task.md and the words file first.
Results: RENEWED, BUSY (it is working; try later), NO-HANDOVER (task.md did not change in time; the
old session is kept), NOT-RUNNING.
Size = the input of the session's last reply (input + cache read + cache creation + output tokens).
config.json: "handover_tokens" (default 150000), "handover_wait_min" (default 15, `run` only), "handover_per_tick"
(default 1: replacements per tick), "handover_min_age_min" (default 60: a session whose process started less than
this ago is not asked for its hand-over; a fresh one reads its task.md and files and works, and was renewed again
13-20 minutes after its start, one topic three times in 40 minutes on 2026-11-28; above the threshold before that,
Claude Code's own compaction keeps it going without a stop).
A stopped conversation counts too (the supervisor stops a finished session's process after about an
hour): it is woken with the hand-over request as its message, then replaced as above.
Sessions in a window (the Basic main conversation, an entry the user typed into) cannot be replaced
by a script: hooks/requests_reinject.py tells Claude there to write the hand-over into one fixed
task.md and records it in state/handover.json; the next conversation in that folder picks it up by itself.
"""
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
import send  # noqa: E402
import session  # noqa: E402
from _common import HANDOVER_KEEP, conversation_tokens, human_text, iter_records  # noqa: E402

HAND = ("Hand-over before this conversation is replaced by a fresh one (handover.py). Update task.md in "
        "this folder now (create it if missing): rewrite the top section \"Now\" with "
        "the decisions still in force and the user's words that set them (verbatim, with dates), work half "
        "done, background jobs and their output paths, next steps and dates. Every finished item becomes "
        "one line (date, result, evidence path) under \"Closed\" at the bottom; before shortening, append "
        "the long text to task-archive.md in the same folder. " + HANDOVER_KEEP + " Do only this, then end "
        "your turn: the fresh conversation starts a few minutes after your turn ends and carries on the work "
        "from task.md. A background command or agent still running holds that up for as long as an hour, so "
        "stop the ones you only wait on (TaskStop) once task.md says how to start them again. "
        "Do not reply to the entry and start nothing new.")

# A tracker id as task.md carries an item: a whole token, a letter suffix allowed (L0703a), not part of a
# file name (D:/x/L1007-team-table.md kept the id of an item the 12-01 hand-over had dropped)
LID = re.compile(r"(?<!\w)(L\d{4})[a-z]?(?!\w|[-_.]\w)")
CLOSED_HEAD = re.compile(r"(?m)^#+\s*Closed\b")
DONE_MARK = re.compile(r"\[[xX]\]")


def carried(text):
    """Tracker ids on lines of task.md that are not done ([x]) and stand above the "Closed" heading."""
    m = CLOSED_HEAD.search(text)
    live = text[:m.start()] if m else text
    return {i for line in live.splitlines() if not DONE_MARK.search(line) for i in LID.findall(line)}


def dropped(name):
    """Open tracker items dispatched to NAME that its task.md no longer carries: [(id, text)].
    Measured 12-01 on 16 topics, 37 open items: 3 found, all real (one dropped by a hand-over at 09:43)."""
    task = session.folder(name) / "task.md"
    try:
        text = task.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    _head, items = send.ledger.load()
    have = carried(text)
    return [(it[0], it[3]) for it in items if it[1] == "dispatched:" + name and it[0] not in have]


def carry_dropped(name):
    """At the replacement: each open item the hand-over left out becomes an unticked inbox line, which the
    fresh conversation moves into its task.md first (a hand-over that drops an item must not lose it)."""
    lost = dropped(name)
    for lid, text in lost:
        send.deliver(name, "Hand-over check: open tracker item %s has no open line in task.md after the hand-over "
                     "(a date, an alarm or a file name does not count). Put it back under Now or Requests, or close "
                     "it with evidence. The item: %s" % (lid, text[:400]), lid)
    return [lid for lid, _t in lost]


def with_lost(res, lost):
    return res + ("; open items the hand-over left out of task.md, put back in its inbox: " + " ".join(lost) if lost else "")


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def transcript(session_id):
    if not session_id:
        return None
    hits = list((claude_dir() / "projects").glob("*/" + session_id + ".jsonl"))
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def size_of(path):
    """Tokens the conversation carries: the usage of its last assistant reply."""
    return conversation_tokens(path)


def tail_tokens(path, chunk=1 << 20):
    """Like size_of, from the last MB of the transcript only (the tick looks at every running session)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - chunk))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        if '"usage"' not in line or '"assistant"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        u = (rec.get("message") or {}).get("usage") if rec.get("type") == "assistant" else None
        if isinstance(u, dict):
            return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                     "cache_creation_input_tokens", "output_tokens"))
    return 0


FINISHED = re.compile(r"<task-id>([\w-]+)</task-id>.*?<status>(completed|failed|killed|stopped|cancell?ed)</status>", re.S)
# In JSON text a Windows separator is doubled. A single escape (e.g. a newline)
# or the closing quote ends the field, while spaces belong to the path.
OUTFILE = re.compile(r'(?:output_file: |Output is being written to: )(?:\\")?((?:[^"\\]|\\\\)+?\.output)(?!/|\\\\)')
# A task the conversation stops itself sends no task notification: the answer of that call is the only trace
# that it ended. "No task found" is the answer for one that is already gone.
STOPPED = re.compile(r"(?:Successfully stopped task: |Error: No task found with ID: )([\w-]+)")


def running_work(path):
    """Background work the conversation started, has not heard back from and has not stopped: an Agent run
    in the background, a command moved to the background, a workflow. [(id, output file or "", start time)].
    A conversation replaced while these run loses their results (one topic 11-26, three times)."""
    started, done = {}, set()
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return []
    with fh:
        for line in fh:
            if "<task-id>" in line:
                done.update(m.group(1) for m in FINISHED.finditer(line.replace("\\n", "\n")))
            if '"toolUseResult"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            r = rec.get("toolUseResult")
            said = r.get("message") if isinstance(r, dict) else r
            m = STOPPED.match(said) if isinstance(said, str) else None
            if m:
                done.add(m.group(1))
            if not isinstance(r, dict):
                continue
            tid = r.get("backgroundTaskId") or (r.get("agentId") if r.get("isAsync") else None)
            if not tid and r.get("taskId") and r.get("status") in ("async_launched", "running", "started"):
                tid = r.get("taskId")
            if not tid:
                continue
            m = OUTFILE.search(json.dumps((rec.get("message") or {}).get("content"), ensure_ascii=False))
            started[str(tid)] = (m.group(1).replace("\\\\", "\\") if m else "", rec.get("timestamp") or "")
    return [(t, o, ts) for t, (o, ts) in started.items() if t not in done]


TURN_OVER = ("end_turn", "stop_sequence", "refusal")


def turn_ended(path, chunk=1 << 20):
    """True when the conversation's last turn is over, so no tool call is running: its last user or
    assistant record (a subagent's lines aside) is a reply that ended the turn."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - chunk))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return False
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("isSidechain") or rec.get("type") not in ("user", "assistant"):
            continue
        return rec["type"] == "assistant" and (rec.get("message") or {}).get("stop_reason") in TURN_OVER
    return False


def working(r):
    """In the middle of a turn now. `claude agents` says "busy" for as long as a background command is alive,
    turn or no turn: on 12-10 a topic wrote its hand-over, ended its turn at 13:34 and was still "working,
    waits" 15 minutes later because two shells were open; another waited 32 minutes the same way."""
    if not (r["alive"] and r["status"] == "busy"):
        return False
    return not turn_ended(transcript(r["sessionId"]))


def worker_wait(path, now=None):
    """'' when the conversation may be replaced now; else why it waits: background work still running
    that started less than config "handover_worker_max_min" (default 60) minutes ago. Older ones are
    written into the words file at the replacement, with their output files."""
    work = running_work(path) if path else []
    if not work:
        return ""
    now = now or time.time()
    limit = float(session.cfg().get("handover_worker_max_min", 60)) * 60
    young = []
    for tid, _o, ts in work:
        try:
            t0 = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except Exception:
            t0 = now
        if now - t0 < limit:
            young.append(tid)
    return ("%d background task(s) still running (%s)" % (len(young), ", ".join(young[:5]))) if young else ""


def words(path, out, replies=20, omit_refusal_replies=False):
    """The user's words, messages from other sessions (the entry), and the last replies, oldest first."""
    mine, other, said = [], [], []
    for rec in iter_records(path):
        t = human_text(rec)
        if t and (t.startswith("You take over from the earlier conversation")
                  or (t.startswith("You are the ") and "of second-brain-kit, started in the background" in t[:80])):
            other.append(t[:3000])  # the start prompt session.py/handover.py wrote, not the user's words
            continue
        if t:
            mine.append(t)
            continue
        o = rec.get("origin")
        if rec.get("type") == "user" and isinstance(o, dict) and o.get("kind") not in (None, "human"):
            # a message from another session: Claude Code 2.1.3xx stores it with isMeta true, origin.kind "peer"
            # and the plain text in origin.body (seen in a real transcript); the hand-over request is not kept
            c = o.get("body") or (rec.get("message") or {}).get("content")
            if isinstance(c, str) and c.strip() and not c.startswith(HAND[:40]):
                other.append(c.strip()[:3000])
        if rec.get("type") == "assistant":
            msg = rec.get("message") or {}
            if omit_refusal_replies and (msg.get("stop_details") or {}).get("type") == "refusal":
                continue
            texts = [b["text"].strip() for b in msg.get("content") or []
                     if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip()]
            if omit_refusal_replies:
                texts = [t for t in texts if not t.startswith(("Thinking:", "API Error:"))]
            said.extend(t[:1500] for t in texts)
    parts = ["# Words carried over from conversation %s" % Path(path).stem,
             "", "## The user's own words (verbatim, oldest first)", ""]
    parts += ["%d. %s" % (i + 1, m) for i, m in enumerate(mine)] or ["(none)"]
    parts += ["", "## Messages from other sessions and the kit's start prompts (not the user's words)", ""]
    parts += ["- " + m for m in other] or ["(none)"]
    work = running_work(path)
    if work:  # their results land in these files; the old conversation no longer hears of them
        parts += ["", "## Background work still running at the hand-over (read its output file when it ends)", ""]
        parts += ["- %s started %s, output: %s" % (t, ts, o or "(no file named)") for t, o, ts in work]
    parts += ["", "## Last replies of the old conversation", ""]
    parts += ["- " + m for m in said[-replies:]] or ["(none)"]
    Path(out).write_text("\n".join(parts) + "\n", encoding="utf-8")
    return len(mine)


def threshold():
    return int(session.cfg().get("handover_tokens", 150000))


def age_min(r, now=None):
    """Minutes since the session's process started (claude agents startedAt, ms); None when unknown."""
    try:
        started = float(r.get("startedAt") or 0)
    except (TypeError, ValueError):
        return None
    if started <= 0:
        return None
    started = started / 1000 if started > 1e11 else started
    return ((now or time.time()) - started) / 60


def too_young(r, now=None):
    a = age_min(r, now)
    return a is not None and a < float(session.cfg().get("handover_min_age_min", 60))


def latest(name, rows):
    """The conversation of NAME to look at: the one alive now, else the newest stopped one (the supervisor
    stops the process of a finished session after about an hour; its conversation is still there)."""
    alive = [r for r in rows if r["name"] == name and r["alive"]]
    return alive[0] if alive else session.resumable(name, rows)


def run(name, wait_min=None):
    rows = session.rows_all()
    old = latest(name, rows)
    if not old:
        return "NOT-RUNNING: " + name
    if working(old):
        return "BUSY: %s is working" % name
    why = worker_wait(transcript(old["sessionId"]))
    if why:
        return "BUSY: %s has %s" % (name, why)
    d = session.folder(name)
    task = d / "task.md"
    before = task.stat().st_mtime if task.exists() else 0
    if session.dry():
        return "RENEWED (dry run): %s" % name
    if old["alive"]:
        sent = session.push(name, HAND)
    else:  # a stopped conversation is continued with the hand-over request as its message
        sent = session.open_session(name, text=HAND) == 0
    if not sent:
        return "NO-HANDOVER: could not deliver the hand-over request to %s" % name
    wait = float(wait_min if wait_min is not None else session.cfg().get("handover_wait_min", 15))
    end = time.time() + wait * 60
    ok = False
    while time.time() < end:
        time.sleep(15)
        cur = session.find(name)
        changed = task.exists() and task.stat().st_mtime > before
        if changed and cur and not working(cur):
            ok = True
            break
    if not ok:
        return "NO-HANDOVER: task.md of %s did not change within %g minutes; the old session is kept" % (name, wait)
    old = session.find(name) or old  # a resumed conversation may have a new id
    lost = carry_dropped(name)
    res = replace(name, old)
    unflag(name)
    return with_lost(res, lost)


def replace(name, old, omit_refusal_replies=False):
    """Steps b to d: keep the words, stop and remove the old conversation, start the fresh one."""
    d = session.folder(name)
    src = transcript(old["sessionId"])
    out = d / ("old-%s-words.md" % old["id"])
    n = words(src, out, omit_refusal_replies=omit_refusal_replies) if src else 0
    acct = old.get("account", "")  # the row's account: its stop, rm and cloud row are there
    session.run_claude(["stop", old["id"]], timeout=60, account=acct)
    for _ in range(30):
        if not session.find(name):
            break
        time.sleep(2)
    session.archive_cloud(old["id"], acct)  # its row in the Claude app would stay as a second, "Offline" one
    session.run_claude(["rm", old["id"]], timeout=60, account=acct)
    # a fresh session reads its whole task.md first and ticks inbox lines (reading the whole inbox file);
    # with old Closed and ticked lines left in, it reached the threshold again after a turn or two
    size = "task.md ?"
    try:
        import slim
        moved = slim.closed(d / "task.md")
        size = "task.md %d chars (%d Closed chars moved), inbox %d chars moved" % (
            len(slim._read(d / "task.md")), moved, slim.inbox(name))
    except Exception as e:  # never block a renewal on the trim
        size = "slim failed: %r" % (e,)
    first = ("You take over from the earlier conversation %s of this session (its transcript is kept; "
             "claude --resume %s finds it). Read task.md and %s first (the user's words and the last "
             "replies), then carry on with what task.md lists as open; if nothing is open, stop and wait."
             % (old["id"], old["sessionId"], out.name))
    # the old one was stopped with `claude stop`, not session.stop(): if this tick had resumed it a moment
    # ago it is still in _OPENED, and open_session answered "running (started a moment ago)" without starting
    # anything - two topics and the entry were left with no conversation at 22:07 on 2026-11-27
    session._OPENED.discard(name)
    rc = session.open_session(name, first, replace_ok=True, fresh=True)
    new = None
    for _ in range(30):  # claude agents lists a new background session a few seconds after it starts
        new = session.find(name)
        if new or rc != 0:
            break
        time.sleep(2)
    if rc != 0 or not new:
        # an unticked inbox line is what makes the tick start a topic again; without it the topic stayed
        # off until new work arrived (a hot topic, 22:07-22:1x 2026-11-27)
        if name != "entry":
            send.deliver(name, "Your renewal did not start a new conversation. " + first, "RENEW")
        return "RENEW-FAILED: %s stopped, the new one did not start (its work waits in task.md and the inbox)" % name
    return "RENEWED: %s %s -> %s, %d user messages kept in %s; %s" % (name, old["id"], new["id"], n, out, size)


DUE = "handover_due.json"


def read_due():
    try:
        d = json.loads((send.home() / "state" / DUE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_due(d):
    f = send.home() / "state" / DUE
    try:
        if d:
            f.write_text(json.dumps(d, indent=1), encoding="utf-8")
        elif f.exists():
            f.unlink()
    except Exception:
        pass


def unflag(name):
    d = read_due()
    if name in d:
        d.pop(name)
        write_due(d)


def due(now=None, allow_replacement=True):
    """Background sessions that hooks/requests_reinject.py flagged as above the threshold. A flagged session
    was already told to write its hand-over; it is replaced when (a) it is still the flagged conversation,
    (b) its task.md changed after the flag, (c) it is not in the middle of a turn (working: a background
    command left running does not count), and (d) its transcript has been quiet for
    config "handover_quiet_min" minutes (default 3: the user may be typing to it). (d) is dropped once the
    flag is older than "handover_max_wait_min" (default 10): a session that keeps getting messages was never
    quiet for 3 minutes and waited 12 minutes past its hand-over (2026-11-26). Otherwise it waits for the
    next tick; one that never writes the hand-over is caught by the daily `check`."""
    now = now or time.time()
    flags = read_due()
    rows = session.rows_all()
    out = flag_large(flags, rows, now)
    if not flags:
        return "; ".join(out)
    quiet = float(session.cfg().get("handover_quiet_min", 3)) * 60
    max_wait = float(session.cfg().get("handover_max_wait_min", 10)) * 60
    busy_max = float(session.cfg().get("handover_busy_max_min", 30)) * 60
    # each replace stops one conversation and starts another (up to a few minutes when claude is slow);
    # the rest wait for the next tick so the tick itself keeps its 2-minute beat (L0928, 11-27)
    per_tick, done = int(session.cfg().get("handover_per_tick", 1)), 0
    for name, rec in list(flags.items()):
        r = latest(name, rows)
        if not r or (rec.get("session") and r["sessionId"] and rec["session"] != r["sessionId"]):
            flags.pop(name)
            out.append("%s: no longer that conversation, flag dropped" % name)
            continue
        task = session.folder(name) / "task.md"
        asked = float(rec.get("asked", 0))
        written = task.exists() and task.stat().st_mtime > max(float(rec.get("ts", 0)), asked)
        busy = working(r)
        if busy:
            # a session that is always working never reaches an idle moment (contest 11-26, flagged 15:27,
            # "working, waits" all evening): after handover_busy_max_min it is asked once more to write the
            # hand-over and stop; once that is written and another handover_busy_max_min has passed, it is
            # replaced although busy (what it was doing is in its task.md)
            if not asked and now - float(rec.get("ts", 0)) > busy_max:
                if session.dry() or session.push(name, HAND):
                    rec["asked"] = now
                    flags[name] = rec
                    write_due(flags)
                out.append("%s: working since the flag, asked again to write the hand-over" % name)
                continue
            if not (asked and written and now - asked > busy_max):
                out.append("%s: working, waits" % name)
                continue
        elif not written:
            out.append("%s: hand-over not written yet" % name)
            continue
        src = transcript(r["sessionId"])
        why = worker_wait(src, now)
        if why:
            out.append("%s: %s, waits" % (name, why))
            continue
        if not busy and src and now - src.stat().st_mtime < quiet and now - float(rec.get("ts", 0)) < max_wait:
            out.append("%s: active less than %g minutes ago, waits" % (name, quiet / 60))
            continue
        if not allow_replacement or done >= per_tick:
            out.append("%s: ready, replaced on the next tick (%d per tick)" % (name, per_tick))
            continue
        done += 1
        flags.pop(name)
        write_due(flags)
        lost = carry_dropped(name)
        out.append(with_lost("RENEWED (dry run): %s" % name if session.dry() else replace(name, r), lost))
    write_due(flags)
    return "; ".join(out)


STICKY_REFUSAL = ("reasoning_extraction",)
REFUSED = "refusal_renew.json"


def last_refusal(path, chunk=1 << 18):
    """The refusal category when the conversation's last assistant record is an API refusal of a kind that
    repeats on every later turn, else "". On 12-02 the entry put a visible "Thinking: ..." text into a
    reply; every reply after it was refused (reasoning_extraction) and the user's next question got no answer
    until another session renewed it by hand (two topics the same way on 11-30 and 12-01)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - chunk))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return ""
    for line in reversed(lines):
        if '"assistant"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") != "assistant":
            continue
        sd = (rec.get("message") or {}).get("stop_details") or {}
        cat = sd.get("category") if sd.get("type") == "refusal" else ""
        return cat if cat in STICKY_REFUSAL else ""
    return ""


def last_limit(path, chunk=1 << 18):
    """(reset time in epoch seconds or 0, record id) when the conversation's last assistant record is the plan
    limit's refusal ("You've hit your 5-hour limit ..."), else None."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - chunk))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return None
    for line in reversed(lines):
        if '"assistant"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") != "assistant" or rec.get("isSidechain"):
            continue
        text = " ".join(c.get("text", "") for c in (rec.get("message") or {}).get("content") or []
                        if isinstance(c, dict))
        if not (rec.get("isApiErrorMessage") and rec.get("error") == "rate_limit"
                and (rec.get("apiError") == "usage_limit_reached" or text.startswith("You've hit your"))):
            return None
        try:
            resets = float((rec.get("quotaLimits") or {}).get("resetsAt") or 0)
        except (TypeError, ValueError, AttributeError):
            resets = 0.0
        return resets, rec.get("uuid") or rec.get("timestamp") or ""
    return None


LIMITED = "limit_moved.json"


def limited(now=None):
    """A conversation refused for its account's plan limit stands still until the reset, in the middle of its
    work, although another account has room. Move it there (stop + resume) and tell it to carry on; when there
    is nowhere to go, tell it once the limit has reset. Each refusal is acted on once."""
    now = now or time.time()
    f = send.home() / "state" / LIMITED
    try:
        done = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        done = {}
    out = []
    rows = session.rows_all()
    for r in rows:
        if not r["alive"] or (r.get("kind") and r["kind"] != "background") or working(r):
            continue
        src = transcript(r["sessionId"])
        hit = last_limit(src) if src else None
        if not hit:
            continue
        resets, uid = hit
        name, acct = r["name"], r.get("account", "")
        if done.get(name) == uid:
            continue
        over = bool(resets) and now >= resets
        if not over:
            session.mark_spent(session.account_dir(acct), resets or now + 3600)
        want = session.account_for(name)
        if want is None or (want == acct and not over):
            continue  # nowhere to go yet: looked at again next tick
        msg = ("Your last turn was cut off by the plan limit of the account you ran on; %s. Carry on from where "
               "you stopped (first check what the cut-off step already did)."
               % ("that limit has reset" if want == acct else "you now run on another account"))
        if session.dry():
            out.append("%s: %s (dry run)" % (name, "told to carry on" if want == acct else
                                             "moved to " + session.acct_label(want)))
            continue
        done[name] = uid
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(done, indent=1), encoding="utf-8")
        if want == acct:
            ok = session.push(name, msg, rows)
        else:
            ok = session.stop(name, [r])
            if ok:
                session.forget_start(name)  # it may have started less than open_recent_sec ago
                ok = session.open_session(name, msg, replace_ok=True) == 0
        if not ok:
            send.deliver(name, msg, "ALARM")  # an unticked inbox line makes the tick start the topic again
        out.append("%s: %s%s" % (name, "told to carry on" if want == acct else
                                 "plan limit hit, moved to " + session.acct_label(want),
                                 "" if ok else " FAILED, left in its inbox"))
    return "; ".join(out)


BLOCKED = "blocked_dialog.json"


def blocked(now=None):
    """A background session on another account than home can sit at a dialog before its first turn (`claude agents`
    says status waiting, state blocked, waitingFor "dialog open"; 12-11: three topics resumed on an account whose
    5-hour window was full stood 25 minutes with their inbox untaken, and limited() missed them because no refusal
    is in the transcript). Nobody answers a dialog in a background session: seen so for "blocked_dialog_min"
    (default 2) minutes, the account counts as spent until its 5-hour reset (else "blocked_dialog_spent_min", default
    60 minutes), the session is stopped and resumed on the account account_for gives, with a note to carry on."""
    now = now or time.time()
    need = float(session.cfg().get("blocked_dialog_min", 2)) * 60
    f = send.home() / "state" / BLOCKED
    try:
        seen = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        seen = {}
    rows = session.rows_all()
    hit = [r for r in rows if r["alive"] and (not r.get("kind") or r["kind"] == "background") and r.get("account")
           and r["status"] == "waiting" and r["state"] == "blocked" and r.get("waiting") == "dialog open"]
    kept = {r["id"]: float(seen.get(r["id"], now)) for r in hit}
    out = []
    for r in hit:
        if now - kept[r["id"]] < need:
            continue  # may be a dialog that closes by itself: looked at again next tick
        name, acct = r["name"], r["account"]
        until = session.five_reset(acct) or now + float(session.cfg().get("blocked_dialog_spent_min", 60)) * 60
        if not session.dry():
            session.mark_spent(session.account_dir(acct), until)
        want = session.account_for(name)
        if want is None or want == acct:
            continue  # nowhere to go yet: looked at again next tick
        msg = ("You were stopped at a dialog before your first turn on the account you were resumed on (%s). You now "
               "run on another account. Read your inbox and task.md and carry on as usual." % session.acct_label(acct))
        if session.dry():
            out.append("%s: blocked at a dialog on %s, moved to %s (dry run)" % (name, session.acct_label(acct),
                                                                                  session.acct_label(want)))
            continue
        ok = session.stop(name, [r])
        if ok:
            session.forget_start(name)  # it may have started less than open_recent_sec ago
            ok = session.open_session(name, msg, replace_ok=True) == 0
        if not ok:
            send.deliver(name, msg, "ALARM")  # an unticked inbox line makes the tick start the topic again
        kept.pop(r["id"], None)
        out.append("%s: blocked at a dialog on %s, moved to %s%s" % (
            name, session.acct_label(acct), session.acct_label(want), "" if ok else " FAILED, left in its inbox"))
    if not session.dry():
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(kept, indent=1), encoding="utf-8")
        except OSError:
            pass
    return "; ".join(out)


def refused(now=None):
    """Return the status and whether a refusal renewal took this tick's replacement slot."""
    if int(session.cfg().get("handover_per_tick", 1)) <= 0:
        return "", False
    now = now or time.time()
    try:
        done = json.loads((send.home() / "state" / REFUSED).read_text(encoding="utf-8"))
    except Exception:
        done = {}
    gap = float(session.cfg().get("refusal_renew_min", 60)) * 60
    out = []
    for r in session.rows_all():
        if not r["alive"] or (r.get("kind") and r["kind"] != "background") or working(r):
            continue
        src = transcript(r["sessionId"])
        cat = last_refusal(src) if src else ""
        if not cat:
            continue
        name = r["name"]
        if now - float(done.get(name, 0)) < gap:
            out.append("%s: refused (%s) again within %d min of its renewal, left for the entry" % (name, cat, gap // 60))
            continue
        if session.dry():
            out.append("RENEWED (dry run): %s, last reply refused (%s)" % (name, cat))
            return "; ".join(out), True
        done[name] = now
        try:
            (send.home() / "state" / REFUSED).write_text(json.dumps(done, indent=1), encoding="utf-8")
        except Exception:
            pass
        lost = carry_dropped(name)
        res = with_lost(replace(name, r, omit_refusal_replies=True), lost)
        unflag(name)
        send.deliver(name, "You were renewed by the alarm tick because the earlier conversation %s was refused by "
                     "the API (%s) on every reply. Its last visible text likely copied its reasoning (e.g. a "
                     "'Thinking:' label): keep visible text to plain status lines. Answer anything in its words "
                     "file that got no reply." % (r["id"], cat), "ALARM")
        out.append(res + " (last reply refused: %s)" % cat)
        return "; ".join(out), True
    return "; ".join(out), False


def flag_large(flags, rows, now):
    """The hook flags a long conversation only when a prompt arrives; one that keeps working on its own
    tools and wake-ups was never flagged (one at 248k, 11-26). The tick flags every running background
    session above the threshold and asks it for the hand-over."""
    out, limit = [], threshold()
    attempted = set(flags)
    for r in rows:
        name = r["name"]
        if not r["alive"] or name in attempted or (r.get("kind") and r["kind"] != "background"):
            continue
        src = transcript(r["sessionId"])
        n = tail_tokens(src) if src else 0
        if n < limit:
            continue
        if too_young(r, now):
            out.append("%s: %dk tokens, started %d min ago, not asked yet" % (name, n // 1000, age_min(r, now)))
            continue
        attempted.add(name)
        if not (session.dry() or session.push(name, HAND)):
            out.append("%s: hand-over request failed; retry next tick" % name)
            continue
        flags[name] = {"ts": now, "session": r["sessionId"] or "", "by": "tick"}
        write_due(flags)
        out.append("%s: %dk tokens, flagged by the tick" % (name, n // 1000))
    return out


def check_all():
    """Background sessions above the threshold and idle are handed over; the rest are listed."""
    out = []
    limit = threshold()
    rows = session.rows_all()
    names = []
    for r in rows:
        if r["name"] not in names:
            names.append(r["name"])
    for name in names:  # alive ones and stopped-but-resumable ones: a long conversation is exactly the one that stopped
        r = latest(name, rows)
        if not r:
            continue
        if r.get("kind") and r["kind"] != "background":
            continue  # a window the user types into: the hook handles it
        src = transcript(r["sessionId"])
        n = size_of(src) if src else 0
        if n < limit:
            out.append("%s %dk (under %dk)" % (r["name"], n // 1000, limit // 1000))
            continue
        if r["alive"] and too_young(r):
            out.append("%s %dk, started %d min ago, not asked yet" % (r["name"], n // 1000, age_min(r)))
            continue
        out.append(ask(r["name"], r))
    return "; ".join(out) if out else "no background sessions"


def ask(name, r, now=None):
    """Ask NAME for its hand-over and flag it; the alarm tick (due) replaces it once task.md is written.
    The daily check used to call run(), which waits up to handover_wait_min (15) for each long session in
    turn inside the tick: with six topics long at 21:30 on
    2026-11-27, the tick logged nothing from 21:31 to 22:07 (no alarms, no dispatch, no starts)."""
    now = now or time.time()
    if working(r):
        return "BUSY: %s is working" % name
    why = worker_wait(transcript(r["sessionId"]))
    if why:
        return "BUSY: %s has %s" % (name, why)
    flags = read_due()
    if name in flags:
        return "%s: already asked, the tick replaces it once its hand-over is written" % name
    if r["alive"]:
        sent = session.push(name, HAND)
    else:  # a stopped conversation is continued with the hand-over request as its message (it may get a new id)
        sent = session.open_session(name, text=HAND) == 0
    if not sent:
        return "NO-HANDOVER: could not deliver the hand-over request to %s" % name
    flags[name] = {"ts": now, "session": (r["sessionId"] or "") if r["alive"] else "", "by": "check"}
    write_due(flags)
    return "ASKED: %s (the tick replaces it once its hand-over is written)" % name


def main():
    session.send.ledger.setup_output()
    a = sys.argv[1:]
    if a[:1] == ["check"]:
        print(check_all())
    elif a[:1] == ["size"] and len(a) == 2:
        r = latest(a[1], session.rows_all())
        src = transcript(r["sessionId"]) if r else None
        print("%s: %s tokens (threshold %d)" % (a[1], size_of(src) if src else "not running /", threshold()))
    elif a[:1] == ["run"] and len(a) >= 2:
        res = run(a[1], float(a[a.index("--wait") + 1]) if "--wait" in a else None)
        print(res)
        sys.exit(0 if res.startswith("RENEWED") else 1)
    elif a[:1] == ["due"]:
        print(due() or "nothing flagged")
    elif a[:1] == ["words"] and len(a) == 3:
        print("%d user messages -> %s" % (words(a[1], a[2]), a[2]))
    elif a[:1] == ["dropped"] and len(a) <= 2:
        _head, items = send.ledger.load()
        names = [a[1]] if len(a) == 2 else sorted({it[1][len("dispatched:"):] for it in items
                                                    if it[1].startswith("dispatched:")})
        lines = ["%s %s: %s" % (n, lid, t[:120]) for n in names for lid, t in dropped(n)]
        print("\n".join(lines) if lines else "every open tracker item is carried in its topic's task.md")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
