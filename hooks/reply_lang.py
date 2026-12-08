#!/usr/bin/env python3
"""Stop hook: a reply to the user written in English when the user's language is Chinese.

The rule "reply in the user's language" sits in every CLAUDE.md, and still the entry answered its user in
English five times in one evening, twice after being scolded for it (2026-11-27 20:14-21:09). Nothing
looked at an ordinary reply. This hook reads the text that ends the turn and, when config.json
"language" is Chinese, counts letters: a reply with 60+ Latin letters and fewer than 1 CJK character per
8 Latin letters (code, paths, links and quotes removed first) is English.

Which turns: one the user started with a message in their own language (a start or hand-over prompt the
kit or another session typed is English and its reply is internal); in the entry folder (<SBK_HOME>/entry)
every turn but a hand-over, since the user reads all of the entry's replies there.

Modes (config.json modes.reply_lang): off; log (default: one line per English reply in
<SBK_HOME>/logs/reply_lang.log); block (in the entry, stop once and ask for the same reply in the user's
language; elsewhere still log only).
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
    if HAND in start[:600] or start.lstrip().startswith(COURIER):
        return False
    return entry or (kind == "human" and not english(start, MIN_LATIN_START))


def in_entry(cwd):
    try:
        return Path(cwd).resolve() == (home() / "entry").resolve()
    except OSError:
        return False


def main():
    if "--scan" in sys.argv:
        p = sys.argv[sys.argv.index("--scan") + 1]
        entry = "--entry" in sys.argv or "sbk-entry" in p.replace("\\", "/")
        for kind, start, ts, t in turns(p):
            if english(t, reply=True) and counts(kind, start, entry):
                print("%s %s %s" % (ts, kind, " ".join(t.split())[:100]))
        return
    m = mode("reply_lang", "log")
    if m == "off" or not is_zh(config().get("language")):
        return
    data = read_input()
    if data.get("stop_hook_active"):
        return
    path = data.get("transcript_path") or ""
    tt = turns(path) if path else []
    if not tt:
        return
    kind, start, _, text = tt[-1]
    text = data.get("last_assistant_message") or text
    entry = in_entry(data.get("cwd") or os.getcwd())
    if not english(text, reply=True) or not counts(kind, start, entry):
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
