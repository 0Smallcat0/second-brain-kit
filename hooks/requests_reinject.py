#!/usr/bin/env python3
"""Keep the user's words when a conversation gets long.

SessionStart (compact): after the main conversation is summarised, put the user's own messages back,
word for word, so the original requests are never reduced to a paraphrase. The full list is also
saved to <SBK_HOME>/requests/<session>.md. Subagent compaction leaves that archive in place.
The requests_reinject mode enables this behavior for every setting except off.

UserPromptSubmit (hand-over): when the conversation carries more than config "handover_tokens"
(default 150000) tokens, tell Claude once (again only after compaction) to write the hand-over
into ONE fixed task.md (<SBK_HOME>/task.md for the Basic main conversation, <SBK_HOME>/entry/task.md
for the entry), save the user's words to <SBK_HOME>/requests/<session>.md, and record both in
<SBK_HOME>/state/handover.json. This is for conversations in a window (the Basic main conversation,
an entry the user types into). A kit session running in the background (the entry or a topic, live
routing) is told to write the hand-over into its own task.md and to say nothing to the user; the hook
flags it in <SBK_HOME>/state/handover_due.json and the alarm tick replaces it once that file is written
and the session's turn has ended (entry/handover.py due). The user is never asked to open a conversation there.

SessionStart (startup, clear) in the notes folder or the entry folder: when a hand-over is waiting
in handover.json, say so and name the two files, so the new conversation continues without the user
having to say anything.
"""
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (HANDOVER_KEEP, add_context, config, conversation_tokens, find_vault, home,  # noqa: E402
                     human_text, iter_records, log, mode, read_input)

CAP = 8000          # additionalContext is limited to about 10000 characters
PER_MESSAGE = 1500


def collect(path):
    out = []
    for rec in iter_records(path):
        t = human_text(rec)
        if t:
            out.append(t)
    return out


def save(sid, msgs):
    try:
        d = home() / "requests"
        d.mkdir(parents=True, exist_ok=True)
        f = d / (sid + ".md")
        f.write_text("\n\n".join("## message %d\n\n%s" % (i + 1, m) for i, m in enumerate(msgs)),
                     encoding="utf-8")
        return str(f)
    except Exception:
        return ""


HAND_STATE = "handover.json"
HAND_DAYS = 7


def job_age_min():
    """Minutes since this background job started (createdAt in CLAUDE_JOB_DIR/state.json); None when unknown."""
    jd = os.environ.get("CLAUDE_JOB_DIR")
    if not jd:
        return None
    try:
        created = json.loads((Path(jd) / "state.json").read_text(encoding="utf-8")).get("createdAt") or ""
        import datetime
        t = datetime.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None
    return (time.time() - t) / 60


def in_background():
    """True in a session Claude Code runs as a background job (it sets CLAUDE_JOB_DIR there);
    SBK_BACKGROUND=1 or 0 overrides (tests)."""
    forced = os.environ.get("SBK_BACKGROUND")
    if forced in ("0", "1"):
        return forced == "1"
    return bool(os.environ.get("CLAUDE_JOB_DIR"))


def scope_of(cwd):
    """Which conversation this is: 'entry' (the entry folder), 'topic:<name>' (a topic or the maintenance
    folder under managers/), 'main' (inside the notes folder) or None. The folder the session started in
    (CLAUDE_PROJECT_DIR) decides first: a topic session that has cd'ed into the notes folder is still that
    topic (11-26: a topic's hand-over was filed as 'main' into <SBK_HOME>/task.md and never renewed)."""
    start = os.environ.get("CLAUDE_PROJECT_DIR")
    if start and Path(start).resolve() != Path(cwd).resolve():
        s = scope_of_dir(start)
        if s[0] and s[0] != "main":
            return s
    return scope_of_dir(cwd)


def scope_of_dir(cwd):
    """'main' only for a folder inside the notes folder: a vault named in config.json is found from any
    folder, so without this check a one-off worker in <SBK_HOME>/workers was filed as 'main' and the
    next worker was told to carry on from it (11-27)."""
    try:
        here = Path(cwd).resolve()
    except Exception:
        return None, None
    try:
        entry = (home() / "entry").resolve()
        if here == entry or entry in here.parents:
            return "entry", entry / "task.md"
        managers = (home() / "managers").resolve()
        if managers in here.parents:
            name = here.relative_to(managers).parts[0]
            return "topic:" + name, managers / name / "task.md"
    except Exception:
        pass
    v = find_vault(cwd)
    if v:
        try:
            vr = Path(v).resolve()
            if here == vr or vr in here.parents:
                return "main", home() / "task.md"
        except Exception:
            pass
    return None, None


def read_hand():
    try:
        return json.loads((home() / "state" / HAND_STATE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_hand(d):
    try:
        f = home() / "state" / HAND_STATE
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def task_mtime_ns(task):
    try:
        info = task.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info.st_mtime_ns if stat.S_ISREG(info.st_mode) else None


def handover_pickup(data):
    scope, _ = scope_of(data.get("cwd") or os.getcwd())
    if not scope or data.get("source") not in ("startup", "clear"):
        return
    hand = read_hand()
    rec = hand.get(scope)
    if not rec or rec.get("picked") or rec.get("session") == data.get("session_id"):
        return
    if time.time() - float(rec.get("ts", 0)) > HAND_DAYS * 86400:
        return
    mtime = task_mtime_ns(Path(rec.get("task", "")))
    if mtime is None or mtime == rec.get("previous_mtime_ns"):
        return
    rec["picked"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    hand[scope] = rec
    write_hand(hand)
    add_context("SessionStart",
                "[second-brain-kit] A hand-over is waiting from the earlier long conversation (%s). Read %s "
                "first (what is decided, half done and next), then the user's words in %s, and carry on "
                "from there; the user does not have to say \"continue\". If the user starts something "
                "unrelated, do that instead." % (rec.get("date", ""), rec["task"], rec.get("words") or "the requests folder"))
    log("requests_reinject", "hand-over picked up (%s)" % scope)


def handover_notice(data, sid):
    path = data.get("transcript_path")
    if not path:
        return
    limit = int(config().get("handover_tokens", 150000))
    n = conversation_tokens(path)
    if n < limit:
        return
    age = job_age_min()
    if in_background() and age is not None and age < float(config().get("handover_min_age_min", 60)):
        # a fresh background session is not asked yet (entry/handover.py too_young: renewed 13-20 minutes after
        # its start on 2026-11-28); compaction keeps it going until then
        log("requests_reinject", "hand-over not asked: %d tokens, started %d min ago" % (n, age))
        return
    # once per session: the notice stays in the conversation until it is compacted (L1077 D3: a repeat every
    # 50k tokens was 13 of the entry's 59 notices in 6 days); compaction forgets it (forget_notice)
    state = home() / "state" / "handover_notice.json"
    try:
        seen = json.loads(state.read_text(encoding="utf-8"))
    except Exception:
        seen = {}
    if sid in seen:
        return
    seen[sid] = 1
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(seen), encoding="utf-8")
    except Exception:
        pass
    scope, task = scope_of(data.get("cwd") or os.getcwd())
    if not scope and in_background():
        log("requests_reinject", "no hand-over for a background session outside the kit's folders (%d tokens)" % n)
        return
    saved = save(sid, collect(path))
    if scope and scope != "main" and in_background() and config().get("routing") == "live":
        name = "entry" if scope == "entry" else scope.split(":", 1)[1]
        flag = home() / "state" / "handover_due.json"
        try:
            due = json.loads(flag.read_text(encoding="utf-8"))
        except Exception:
            due = {}
        sid_now = str(data.get("session_id") or "")
        # the notice comes again after every compaction: a new time on the flag of the same conversation made a
        # hand-over already written stop counting (12-10: one topic flagged again at 12:30 and 12:53, its
        # hand-over of 12:44 lost that way)
        if (due.get(name) or {}).get("session") != sid_now:
            due[name] = {"ts": time.time(), "session": sid_now}
            try:
                flag.write_text(json.dumps(due, indent=1), encoding="utf-8")
            except Exception:
                pass
        add_context("UserPromptSubmit",
                    "This conversation now carries about %dk tokens (hand-over threshold %dk). After answering "
                    "this message, hand over: update %s (create it if missing; top section \"Now\": "
                    "decisions still in force with the user's words and dates, work half done, background "
                    "jobs and their output paths, next steps and dates; finished items one line each under "
                    "\"Closed\", the long text appended to task-archive.md next to it). %s The user's words are "
                    "saved in %s. Say nothing about this to the user and do not ask them to open anything: once "
                    "the file is written, end your turn; a few minutes later the kit replaces this conversation "
                    "with a fresh one of the same name that reads it and carries on the work. A background command "
                    "or agent still running holds that up for as long as an hour: stop the ones you only wait on "
                    "(TaskStop) once the file says how to start them again."
                    % (n // 1000, limit // 1000, task, HANDOVER_KEEP, saved or "the requests folder"))
        log("requests_reinject", "hand-over notice at %d tokens (%s, background: flagged for the tick)" % (n, name))
        return
    if scope:
        hand = read_hand()
        old = hand.get(scope) or {}
        # the notice comes again after a compaction: keep the time from before this conversation wrote the file
        again = old.get("session") == sid and not old.get("picked") and "previous_mtime_ns" in old
        hand[scope] = {"task": str(task), "words": saved, "date": time.strftime("%Y-%m-%d"),
                       "ts": time.time(), "session": sid,
                       "previous_mtime_ns": old["previous_mtime_ns"] if again else task_mtime_ns(task)}
        write_hand(hand)
        where = "the hand-over file %s (create it if missing)" % task
        close = ("Then tell the user, in one line in their language, to start a new conversation: it picks "
                 "the hand-over up by itself, nothing has to be said.")
    else:
        where = "task.md in this folder"
        close = ("Then tell the user, in one line in their language, to start a new conversation in the "
                 "same folder and say \"continue\"; the new one reads task.md and that file.")
    if in_background():
        # nobody is at a window to start one: the user is not asked to do anything (L1077 D4)
        close = ("Say nothing about this to the user and do not ask them to open anything: this conversation "
                 "goes on after compaction, and the next one of this name reads the file by itself.")
    add_context("UserPromptSubmit",
                "This conversation now carries about %dk tokens (hand-over threshold %dk). After answering "
                "this message, hand over: update %s (top section \"Now\": "
                "decisions still in force with the user's words and dates, work half done, next steps; "
                "finished items one line each under \"Closed\", the long text appended to task-archive.md "
                "next to it). %s The user's words are saved in %s. %s"
                % (n // 1000, limit // 1000, where, HANDOVER_KEEP, saved or "the requests folder", close))
    log("requests_reinject", "hand-over notice at %d tokens" % n)


def forget_notice(sid):
    """After compaction the hand-over notice is no longer in the conversation: let it come once more."""
    state = home() / "state" / "handover_notice.json"
    try:
        seen = json.loads(state.read_text(encoding="utf-8"))
        if seen.pop(sid, None) is not None:
            state.write_text(json.dumps(seen), encoding="utf-8")
    except Exception:
        pass


def main():
    data = read_input()
    if data.get("hook_event_name") == "UserPromptSubmit":
        try:  # the user's own prompt sets or clears the asleep state (asleep.py, its own mode); prints nothing
            import asleep
            asleep.on_prompt(data)
        except Exception:
            pass
    if mode("requests_reinject", "warn") == "off":
        return
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or "session"))[:60] or "session"
    if data.get("hook_event_name") == "UserPromptSubmit":
        return handover_notice(data, sid)
    if data.get("source") in ("startup", "resume", "clear", "fork"):
        return handover_pickup(data)
    if data.get("agent_id"):
        # a subagent's own context was compacted: transcript_path is the main conversation's, and its user
        # messages handed to the subagent as "what was asked" replace the brief it was given
        log("requests_reinject", "subagent %s compacted: nothing put back" % data.get("agent_id"))
        return
    forget_notice(sid)
    path = data.get("transcript_path")
    if not path:
        return
    msgs = collect(path)
    if not msgs:
        return
    saved = save(sid, msgs)

    def clip(m):
        return m if len(m) <= PER_MESSAGE else m[:PER_MESSAGE] + " ...[cut; full text in the saved file]"

    keep = {0}
    used = len(clip(msgs[0])) + 40
    for i in range(len(msgs) - 1, 0, -1):
        n = len(clip(msgs[i])) + 40
        if used + n > CAP:
            break
        keep.add(i)
        used += n
    lines = ["[The conversation was just compacted. These are the user's own messages, verbatim, "
             "oldest first. Treat them as the source of truth for what was asked; the summary may "
             "have lost or reworded requirements. Re-read them before continuing.]"]
    for i, m in enumerate(msgs):
        if i in keep:
            lines.append("%d. %s" % (i + 1, clip(m)))
        elif i - 1 in keep:
            lines.append("... (earlier messages omitted here)")
    if saved:
        lines.append("[Full list: %s]" % saved)
    add_context("SessionStart", "\n".join(lines))
    log("requests_reinject", "reinjected %d of %d messages (input: %s)" % (len(keep), len(msgs), " ".join(sorted(data))))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("requests_reinject", "error: %r" % (e,))
    sys.exit(0)
