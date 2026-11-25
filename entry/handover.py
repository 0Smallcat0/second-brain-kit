#!/usr/bin/env python3
"""Hand a long conversation over to a fresh one, without losing what was asked.

    handover.py check            every kit session in the background, running or stopped: hand over the ones
                                 above the threshold that are idle (a stopped one is woken first) (the alarm row "handover" runs this)
    handover.py size NAME        how many tokens the running session NAME carries now
    handover.py run NAME         hand NAME over now, whatever its size
    handover.py due              replace the background sessions a hook flagged as too long, once their
                                 task.md is written and they are idle (the alarm tick runs this)
    handover.py words FILE.jsonl OUT.md      write the user's words of one transcript to OUT.md

A session's state lives only in two files: its task.md and its words file. So a long conversation can
be replaced by a fresh one at any time:
  a) the running session is asked to write its hand-over into task.md (Now section within 40 lines:
     decisions still in force with the user's words and dates, work half done, next steps; finished
     items one line each under Closed, the long text appended to task-archive.md);
  b) once task.md has changed and the session is idle, the user's words (and the messages it got from
     the entry) are copied out of its transcript into old-<id>-words.md in its folder;
  c) the old session is stopped and removed from the list (its transcript stays on disk);
  d) a new session with the same name starts and reads task.md and the words file first.
Results: RENEWED, BUSY (it is working; try later), NO-HANDOVER (task.md did not change in time; the
old session is kept), NOT-RUNNING.
Size = the input of the session's last reply (input + cache read + cache creation + output tokens).
config.json: "handover_tokens" (default 150000), "handover_wait_min" (default 15).
A stopped conversation counts too (the supervisor stops a finished session's process after about an
hour): it is woken with the hand-over request as its message, then replaced as above.
Sessions in a window (the Basic main conversation, an entry the user typed into) cannot be replaced
by a script: hooks/requests_reinject.py tells Claude there to write the hand-over into one fixed
task.md and records it in state/handover.json; the next conversation in that folder picks it up by itself.
"""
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
from _common import conversation_tokens, human_text, iter_records  # noqa: E402

HAND = ("Hand-over before this conversation is replaced by a fresh one (handover.py). Update task.md in "
        "this folder now (create it if missing): rewrite the top section \"Now\" in at most 40 lines with "
        "the decisions still in force and the user's words that set them (verbatim, with dates), work half "
        "done, background jobs and their output paths, next steps and dates. Every finished item becomes "
        "one line (date, result, evidence path) under \"Closed\" at the bottom; before shortening, append "
        "the long text to task-archive.md in the same folder. Do only this, then stop. Do not reply to the "
        "entry and start nothing new.")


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


def words(path, out, replies=20):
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
            for b in (rec.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                    said.append(b["text"].strip()[:1500])
    parts = ["# Words carried over from conversation %s" % Path(path).stem,
             "", "## The user's own words (verbatim, oldest first)", ""]
    parts += ["%d. %s" % (i + 1, m) for i, m in enumerate(mine)] or ["(none)"]
    parts += ["", "## Messages from other sessions and the kit's start prompts (not the user's words)", ""]
    parts += ["- " + m for m in other] or ["(none)"]
    parts += ["", "## Last replies of the old conversation", ""]
    parts += ["- " + m for m in said[-replies:]] or ["(none)"]
    Path(out).write_text("\n".join(parts) + "\n", encoding="utf-8")
    return len(mine)


def threshold():
    return int(session.cfg().get("handover_tokens", 150000))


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
    if old["alive"] and old["status"] == "busy":
        return "BUSY: %s is working" % name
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
        if changed and cur and cur["status"] == "idle":
            ok = True
            break
    if not ok:
        return "NO-HANDOVER: task.md of %s did not change within %g minutes; the old session is kept" % (name, wait)
    old = session.find(name) or old  # a resumed conversation may have a new id
    res = replace(name, old)
    unflag(name)
    return res


def replace(name, old):
    """Steps b to d: keep the words, stop and remove the old conversation, start the fresh one."""
    d = session.folder(name)
    src = transcript(old["sessionId"])
    out = d / ("old-%s-words.md" % old["id"])
    n = words(src, out) if src else 0
    session.run_claude(["stop", old["id"]], timeout=60)
    for _ in range(30):
        if not session.find(name):
            break
        time.sleep(2)
    session.archive_cloud(old["id"])  # its row in the Claude app would stay as a second, "Offline" one
    session.run_claude(["rm", old["id"]], timeout=60)
    first = ("You take over from the earlier conversation %s of this session (its transcript is kept; "
             "claude --resume %s finds it). Read task.md and %s first (the user's words and the last "
             "replies), then carry on with what task.md lists as open; if nothing is open, stop and wait."
             % (old["id"], old["sessionId"], out.name))
    rc = session.open_session(name, first, replace_ok=True, fresh=True)
    new = None
    for _ in range(30):  # claude agents lists a new background session a few seconds after it starts
        new = session.find(name)
        if new or rc != 0:
            break
        time.sleep(2)
    if rc != 0 or not new:
        return "RENEW-FAILED: %s stopped, the new one did not start (its work waits in task.md and the inbox)" % name
    return "RENEWED: %s %s -> %s, %d user messages kept in %s" % (name, old["id"], new["id"], n, out)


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


def due(now=None):
    """Background sessions that hooks/requests_reinject.py flagged as above the threshold. A flagged session
    was already told to write its hand-over; it is replaced when (a) it is still the flagged conversation,
    (b) its task.md changed after the flag, (c) it is not working, and (d) its transcript has been quiet for
    config "handover_quiet_min" minutes (default 3: the user may be typing to it). (d) is dropped once the
    flag is older than "handover_max_wait_min" (default 10): a session that keeps getting messages was never
    quiet for 3 minutes and waited 12 minutes past its hand-over (2026-11-26). Otherwise it waits for the
    next tick; one that never writes the hand-over is caught by the daily `check`."""
    flags = read_due()
    if not flags:
        return ""
    now = now or time.time()
    quiet = float(session.cfg().get("handover_quiet_min", 3)) * 60
    max_wait = float(session.cfg().get("handover_max_wait_min", 10)) * 60
    rows = session.rows_all()
    out = []
    for name, rec in list(flags.items()):
        r = latest(name, rows)
        if not r or (rec.get("session") and r["sessionId"] and rec["session"] != r["sessionId"]):
            flags.pop(name)
            out.append("%s: no longer that conversation, flag dropped" % name)
            continue
        if r["alive"] and r["status"] == "busy":
            out.append("%s: working, waits" % name)
            continue
        task = session.folder(name) / "task.md"
        if not (task.exists() and task.stat().st_mtime > float(rec.get("ts", 0))):
            out.append("%s: hand-over not written yet" % name)
            continue
        src = transcript(r["sessionId"])
        if src and now - src.stat().st_mtime < quiet and now - float(rec.get("ts", 0)) < max_wait:
            out.append("%s: active less than %g minutes ago, waits" % (name, quiet / 60))
            continue
        flags.pop(name)
        write_due(flags)
        out.append("RENEWED (dry run): %s" % name if session.dry() else replace(name, r))
    write_due(flags)
    return "; ".join(out)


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
        out.append(run(r["name"]))
    return "; ".join(out) if out else "no background sessions"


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
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
