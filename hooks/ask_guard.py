#!/usr/bin/env python3
"""PreToolUse hook (AskUserQuestion): a question dialog only while the user is there.

In a background conversation the dialog holds the whole conversation until it is answered: nothing else
it was sent is read meanwhile. On 2026-11-28 the entry asked at 03:03 while the user was asleep and got the
answer at 14:17; about 40 topic reports and asks waited those 11 hours (11-26: 22:21 -> 04:12, the same).
Every dialog answered within minutes came right after a message the user typed. So: in a background
conversation, when the user's last typed message is older than config "ask_present_min" (10) minutes,
the dialog is refused and Claude asks in plain text instead and goes on with the rest.
Messages the kit itself writes into a conversation (start prompts, scheduled starts, hand-overs) do not
count as the user being there.
Modes (config.json modes.ask_guard): off; log (write what it would refuse to <SBK_HOME>/logs/ask_guard.log);
deny (default: refuse the call and say what to do instead).
    python ask_guard.py --replay <transcript.jsonl>...   list each dialog of past conversations: allowed or refused
"""
import datetime
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import config, human_text, iter_records, log, mode, pretool, read_input  # noqa: E402

KIT_TEXT = re.compile(r"^(You are (the entry|the [\w-]+ session) of second-brain-kit|Scheduled start:|"
                      r"Started again by the alarm tick|New work in your inbox|Hand-over before this conversation|"
                      r"Your inbox has (?:new work\.\Z|\d+ unticked line\(s\), the newest from .*?; you are idle\.))")


def _ts(rec):
    try:
        return datetime.datetime.fromisoformat(str(rec.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def last_typed(records, before=None):
    """Time of the user's last typed message (not one the kit wrote), or None."""
    last = None
    for rec in records:
        t = _ts(rec)
        if before is not None and t is not None and t >= before:
            break
        h = human_text(rec)
        if h is not None and t is not None and not KIT_TEXT.match(h):
            last = t
        elif t is not None and answered(rec):
            last = t  # he answered a dialog: he is there (4fbad415 11-27 04:12 answer, next dialog 04:19)
    return last


ANSWER = re.compile(r"^(The user answered|Your questions have been answered|User has answered)")


def answered(rec):
    if rec.get("type") != "user":
        return False
    c = (rec.get("message") or {}).get("content")
    for b in c if isinstance(c, list) else []:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            x = b.get("content")
            x = x if isinstance(x, str) else " ".join(i.get("text", "") for i in x if isinstance(i, dict)) if isinstance(x, list) else ""
            if ANSWER.match(x.strip()):
                return True
    return False


def background():
    import os
    forced = os.environ.get("SBK_BACKGROUND")
    if forced in ("0", "1"):
        return forced == "1"
    return bool(os.environ.get("CLAUDE_JOB_DIR"))


def limit():
    try:
        return float(config().get("ask_present_min", 10))
    except (TypeError, ValueError):
        return 10.0


REASON = ("The user has not typed in this conversation for %d minutes, so a question dialog would hold the whole "
          "conversation until he comes back (11-28: asked 03:03, answered 14:17; ~40 reports waited unread). Ask in "
          "plain text instead: write the question in your reply so it stands on its own (同意／不同意, or numbered "
          "options he can answer with one word), put it where your CLAUDE.md keeps questions for him, then go on with "
          "the rest of the work. His next message is the answer.")


def replay(paths):
    lim = limit()
    for p in paths:
        recs = list(iter_records(p))
        for i, rec in enumerate(recs):
            if rec.get("type") != "assistant":
                continue
            for b in (rec.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                    t = _ts(rec)
                    lt = last_typed(recs[:i])
                    gap = (t - lt) / 60 if (t and lt) else None
                    verdict = "allowed" if gap is not None and gap <= lim else "REFUSED"
                    print("%s %s %s last typed %s min before" % (Path(p).name[:8], rec.get("timestamp", "")[:16],
                                                                 verdict, "never" if gap is None else "%.0f" % gap))


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--replay":
        replay(sys.argv[2:])
        return
    m = mode("ask_guard", "deny")
    if m == "off":
        return
    data = read_input()
    if data.get("tool_name") != "AskUserQuestion" or not background():
        return
    lt = last_typed(iter_records(data.get("transcript_path") or ""))
    gap = (time.time() - lt) / 60 if lt else None
    if gap is not None and gap <= limit():
        return
    mins = int(gap) if gap is not None else 9999
    log("ask_guard", "%s %s: last typed %s min ago" % (m, data.get("session_id", "")[:8], mins))
    if m == "deny":
        pretool("deny", REASON % mins)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
