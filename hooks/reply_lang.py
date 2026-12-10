#!/usr/bin/env python3
"""Stop hook: a reply to the user written in English when the user's language is Chinese.

The rule "reply in the user's language" sits in every CLAUDE.md, and still the entry answered its user in
English five times in one evening, twice after being scolded for it (2026-11-27 20:14-21:09). Nothing
looked at an ordinary reply. This hook reads the text that ends the turn and, when config.json
"language" is Chinese, counts letters: a reply with 60+ Latin letters and fewer than 1 CJK character per
8 Latin letters (code, paths, links and quotes removed first) is English.

Which turns: one the user started with a message in their own language (a start or hand-over prompt the
kit or another session typed is English and its reply is internal); in the entry folder (<SBK_HOME>/entry)
every turn, hand-overs included, since the user reads all of the entry's replies there. There the floor is
the one for lines between tool calls (15 letters): "Nothing needs you right now" is 52 letters, and it and a
hand-over reply were the two English endings that got through on 2026-12-11.

It also runs after each tool call (PostToolUse) in the entry: the lines written between tool calls are on
the user's screen too, and the Stop check never sees them.

Modes (config.json modes.reply_lang): off; log (default: one line per English reply in
<SBK_HOME>/logs/reply_lang.log); block (in the entry, stop once and ask for the same reply in the user's
language, and after a tool call add a note asking to switch; elsewhere still log only).
    python reply_lang.py --scan <transcript.jsonl> [--entry]   list the English replies of a transcript (replay;
    an entry transcript is told by its project folder name or --entry)
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import config, emit, home, human_text, is_zh, log, mode, read_input  # noqa: E402

CJK = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")
LATIN = re.compile(r"[A-Za-z]")
STRIP = re.compile(r"```.*?```|`[^`\n]*`|https?://\S+|[A-Za-z]:[\\/][^\s，。、）)]*|(?:~|\.{1,2})?/[\w.~-]+(?:/[\w.~-]+)+"
                   r"|「[^」]*」|『[^』]*』|“[^”]*”|<[^>\n]{1,200}>", re.S)
MIN_LATIN, MIN_LATIN_START, RATIO = 60, 15, 8


def english(text, min_latin=MIN_LATIN, *, reply=False):
    """True when the text, with code, paths, links and quotes removed, is written in English."""
    t = STRIP.sub(" ", text or "")
    if reply and ">" in t:
        prose = re.sub(r"(?m)^ {0,3}>[^\n]*", "", t)
        if CJK.search(prose):
            t = prose
    lat, cjk = len(LATIN.findall(t)), len(CJK.findall(t))
    return lat >= min_latin and cjk * RATIO < lat


def _text(rec):
    c = (rec.get("message") or {}).get("content")
    if isinstance(c, list):
        return "\n".join(x.get("text") or "" for x in c if isinstance(x, dict) and x.get("type") == "text")
    return ""


def _starts_turn(rec):
    """'human', 'peer' (another session's message, a tick) or None (tool results, hook feedback, notices)."""
    if human_text(rec) is not None:
        return "human"
    if rec.get("type") == "user" and (rec.get("origin") or {}).get("kind") == "peer":
        return "peer"
    return None


HAND = "Hand-over before this conversation"
COURIER = "You only carry a note"  # session.push: a one-shot run that passes a message on


def turns(path):
    """[(started_by, start text, timestamp of the reply, reply text)] for every turn of a transcript: the
    reply is the last assistant text before the next turn starts."""
    out, kind, start, last = [], None, "", None
    try:
        lines = open(path, "rb").read().split(b"\n")
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        k = _starts_turn(rec)
        if k:
            if kind and last:
                out.append((kind, start) + last)
            kind, last = k, None
            start = human_text(rec) if k == "human" else _text(rec) or str((rec.get("message") or {}).get("content") or "")
        elif rec.get("type") == "assistant" and not rec.get("isSidechain"):
            t = _text(rec)
            if t.strip():
                last = (rec.get("timestamp") or "", t)
    if kind and last:
        out.append((kind, start) + last)
    return out


def counts(kind, start, entry):
    """Is this turn's reply one the user reads as an answer to them?"""
    if start.lstrip().startswith(COURIER):
        return False
    return entry or (HAND not in start[:600] and kind == "human" and not english(start, MIN_LATIN_START))


def in_entry(cwd):
    try:
        return Path(cwd).resolve() == (home() / "entry").resolve()
    except OSError:
        return False


def foreign_line(text):
    """A text block between two tool calls written in another language. Such lines are short, so the floor
    is low; one with 40+ Chinese characters is a Chinese message that quotes English."""
    return english(text, MIN_LATIN_START, reply=True) and len(CJK.findall(text or "")) < 40


def foreign_reply(text, entry):
    """The text that ends a turn. In the entry a short one counts like a line between tool calls."""
    return english(text, reply=True) or (entry and foreign_line(text))


def last_line(path):
    """(uuid, text) of the newest thing Claude said in the turn that is running, or None."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            lines = f.read().split(b"\n")
    except OSError:
        return None
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if _starts_turn(rec):
            return None
        if rec.get("type") == "assistant" and not rec.get("isSidechain") and _text(rec).strip():
            return rec.get("uuid") or "", _text(rec)
    return None


def after_tool(data, m):
    """PostToolUse, entry only: the Stop check sees only the reply that ends a turn, and the lines the user
    reads while the work goes on slipped into English (or German) 15 times in one day. One note per line."""
    if data.get("agent_id") or not in_entry(data.get("cwd") or os.getcwd()):
        return
    found = last_line(data.get("transcript_path") or "")
    if not found or not foreign_line(found[1]):
        return
    uid, text = found
    sid = str(data.get("session_id", ""))[:8]
    seen = home() / "state" / "reply_lang-line.txt"
    key = sid + " " + uid
    try:
        if seen.read_text(encoding="utf-8") == key:
            return
    except OSError:
        pass
    try:
        seen.parent.mkdir(parents=True, exist_ok=True)
        seen.write_text(key, encoding="utf-8")
    except OSError:
        pass
    short = " ".join(text.split())[:160]
    log("reply_lang", "%s line: %s" % (sid, short))
    if m == "block":
        emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext":
              "The line you just wrote (\"%s\") is not in the user's language, and the user reads every line "
              "here. Say it again now in %s, one short sentence, and write every further line in %s, progress "
              "notes included." % (short[:80], config().get("language"), config().get("language"))}})


def main():
    if "--scan" in sys.argv:
        p = sys.argv[sys.argv.index("--scan") + 1]
        entry = "--entry" in sys.argv or "sbk-entry" in p.replace("\\", "/")
        for kind, start, ts, t in turns(p):
            if foreign_reply(t, entry) and counts(kind, start, entry):
                print("%s %s %s" % (ts, kind, " ".join(t.split())[:100]))
        return
    m = mode("reply_lang", "log")
    if m == "off" or not is_zh(config().get("language")):
        return
    data = read_input()
    if data.get("hook_event_name") == "PostToolUse":
        return after_tool(data, m)
    if data.get("stop_hook_active"):
        return
    path = data.get("transcript_path") or ""
    tt = turns(path) if path else []
    if not tt:
        return
    kind, start, _, text = tt[-1]
    text = data.get("last_assistant_message") or text
    entry = in_entry(data.get("cwd") or os.getcwd())
    if not foreign_reply(text, entry) or not counts(kind, start, entry):
        return
    log("reply_lang", "%s %s: %s" % (data.get("session_id", "")[:8], kind, " ".join(text.split())[:160]))
    if m == "block" and entry:  # block stops only the entry, the one the user reads; topics are logged
        emit({"decision": "block", "reason": "This reply to the user is in English; the user's language is "
              + str(config().get("language")) + ". Send the same reply again in that language (code, paths and "
              "quotes may stay as they are), short, answer first."})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
