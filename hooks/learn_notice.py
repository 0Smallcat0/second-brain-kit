#!/usr/bin/env python3
"""UserPromptSubmit hook: the learning loop's trigger.

When the user's message looks like a correction ("不對", "我說過", "that's not what I asked") or a
confirmation ("就是這樣", "這樣可以", "perfect, that's it"), it adds one line of context reminding
Claude to answer first and then, as the last step of the turn, write ONE line into the 和 AI 協作 note with entry/learn.py:
    - date | correction or confirmed | kind | "the user's words"
It names the kinds already in the note so the same kind gets the same name (that is what lets the
weekly review count repeats). Claude decides whether the message really is one; the hook only reminds.

SessionStart (startup, resume, clear, fork, compact): puts the note's sorted preferences into the
conversation, so every new session follows them without first having to open the note. Not in
<SBK_HOME>/state (the courier's folder: a session there never talks to the user). When the preferences
do not fit in the cap, the starter lines go first, then the user's oldest: the newest never.

Mode: config.json "modes": {"learn_notice": "warn"} (default, Basic and Full: remind only);
"log" = only write logs/learn_notice.log; "off" = nothing. Silent when no 和 AI 協作 note exists.
Fails open.

    learn_notice.py --replay FILE [FILE...]   (no hook) classify each message and print the hit rate.
        FILE is a .jsonl transcript (the user's typed messages are read) or a text file with one
        message per line. Use it before trusting a change to the phrase lists.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (add_context, config, find_vault, home, human_text, iter_records,  # noqa: E402
                     log, mode, names, python_cmd, read_input)

STARTER_TAGS = ("（來自原作者，可刪）", "(from the original author; delete if you like)")


def rel():
    n = names()
    return Path(n["sys_dir"]) / n["ai_dir"] / n["ai_note"]


def in_state_folder(cwd):
    """The courier (claude -p) runs in <SBK_HOME>/state: it must not get the learning loop's lines."""
    try:
        here = Path(cwd).resolve()
        st = (home() / "state").resolve()
        return here == st or st in here.parents
    except Exception:
        return False


LINE = re.compile(r"^-\s*\d{4}-\d{2}-\d{2}\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|")
HEAD = 600          # long pasted messages: only the user's own opening is read
MAX_KINDS = 12
SHORT = 200        # a confirmation is only looked for in a short message
MAX_PREFS_CHARS = 5000  # SessionStart: the preferences put into the conversation, at most (the 12 starter lines take ~2700)

CORRECTION = [
    r"(?<!對)不對(?!稱|應|外|面)",                    # not 對不對 ("right?"), 不對稱
    r"(?<!沒)錯了|搞錯|弄錯|你錯|寫錯|改錯|看錯|做錯",
    r"(?<!是)不是這樣|不是這個意思|不是我要的|不是我說的|我不是(?:說|要)",
    r"我(?:剛剛?|已經|之前|早就)?(?:說|講)過|跟你(?:說|講)過|說了(?:幾|好幾|多少)次",
    r"(?:你|怎麼)又(?!是誰)|又(?:錯|忘|漏|犯|沒|來了)",
    r"不要再|別再|不准再",
    r"你(?:根本|都|還是|又|也)?沒(?:有)?(?:改|做|看|讀|驗|測|跑|存|記|照|打開|開|檢查|確認|給|列|放|寫|處理|附)",
    r"還是(?:錯|不對|沒(?:改|好|變)|一樣)",
    r"我(?:之前|剛剛|剛才|已經)?不是(?:有)?(?:說過|講過|讓你|叫你|要你|請你)",
    r"搞什麼|到底在(?:搞|幹|做什麼)|不夠(?:全面|仔細|完整)|(?:你|都|還|根本)沒(?:有)?做(?:好|完)(?!了?[嗎?？的])",
    r"下次(?:你)?(?:應該|要記得|記得|不要|別)|你(?:應該|要)自己|你(?:不應該|不該)|回去(?:檢查|看|改|重做)",
    # complaints said as questions or remarks, with no "wrong" in them (measured on 53 real messages to an
    # entry session: the lists above caught 2 of 12 complaints; the commonest form is the impatient question)
    r"到底(?:為什麼|怎麼|是怎樣|有沒有|要不要|還要)|到底.{0,10}(?:了沒|沒有|好了嗎)|根本(?:就)?(?:沒|不)",
    r"為什麼你|為什麼(?:又|還是)(?!要)|為什麼.{0,10}(?:都沒|沒有)[啊阿呀]?[?？!！]*\s*$|明明(?:就)?(?:有|說|是|已經)",
    r"都沒(?:有)?(?:主動)?(?:回報|回覆|通知|更新|檢查|處理|改)",
    r"(?:好|完|完成|結束|送出|處理|更新|上傳)了沒",
    r"(?:寫|放|給|列|講|說|做|回答|回覆|敘述|文字|內容|字).{0,6}太(?:多|少|長|短|亂|雜|複雜|囉嗦|冗長|簡略)|太慢了",
    r"應該(?:要|是)?.{0,40}而不是",
    r"忍(?:耐|了)?很久|受夠了",
    r"(?i)\bwhy (?:didn'?t|haven'?t|aren'?t|don'?t|can'?t|won'?t) you\b|\bwhy (?:is|are|was|were) (?:there|it|this|they) still\b",
    r"(?i)\bhow many times\b|\b(?:is|are) (?:it|you|this|that) (?:done|finished|ready) (?:yet|or not)\b|\bwhat(?:'s| is) taking so long\b",
    r"(?i)\bthat'?s (?:wrong|not (?:it|right|what i (?:asked|said|wanted|meant)))",
    r"(?i)\bnot what i (?:asked|said|wanted|meant)\b",
    r"(?i)\bi (?:already |just )?told you\b|\bi (?:already|just) said\b|\bas i said\b",
    r"(?i)\byou (?:didn'?t|did not|forgot|missed|ignored)\b",
    r"(?i)\b(?:same|this) (?:mistake|error) again\b|\byou did it again\b|\bnot again\b",
    r"(?i)\b(?:don'?t|do not|never)\b[^.?!\n]{0,30}\bagain\b|\bstop (?:doing|adding|using|asking)\b",
    r"(?i)(?<!what )(?<!what's )\b(?:that'?s|it'?s|this is|still) (?:wrong|incorrect|broken)\b",
    r"(?i)^\s*no[,.!]\s+(?:i|you|that|it|not)\b",
]
CONFIRMED = [
    r"很好|很棒|太好了|做得好|好棒|很讚|超讚|好讚|^\s*讚|完美|沒錯(?!誤)",
    r"(?:這次|終於|現在|這樣|全部|都)對了",
    r"就是這樣|就是這個|這樣就對|這樣(?:就)?可以(?![嗎吧?？])|可以了(?![嗎吧?？])|這個好",
    r"(?i)^\s*(?:perfect|exactly)\b|\bexactly what i (?:wanted|meant|asked)\b"
    r"|\b(?:spot on|you got it|well done|nice work|nice job|good job|great job)\b",
    r"(?i)\bthat'?s (?:right|it|correct|perfect|great)\b|\bthis (?:works|is (?:right|great|perfect))\b",
    r"(?i)\b(?:works|working) now\b|\blooks (?:good|great|right)\b",
]
CORR_RE = [re.compile(p) for p in CORRECTION]
GOOD_RE = [re.compile(p) for p in CONFIRMED]
QUOTED = re.compile(r"```.*?```|`[^`\n]*`|「[^」\n]*」|\"[^\"\n]*\"|<[a-z_-]+>.*?</[a-z_-]+>", re.S)


def clean(text):
    text = text if len(text) <= HEAD * 2 else text[:HEAD]
    text = QUOTED.sub(" ", text)       # quoted words are not the user correcting this session
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">"))


def classify(text):
    """('correction'|'confirmed'|None, matched phrase). A correction wins when both appear."""
    t = clean(text or "")
    for kind, pats in (("correction", CORR_RE), ("confirmed", GOOD_RE)):
        if kind == "confirmed" and len(t.strip()) > SHORT:
            continue                   # praise is short; a long message is a new request
        for p in pats:
            m = p.search(t)
            if m:
                return kind, m.group(0).strip()
    return None, ""


def note_path(data):
    v = config().get("vault")
    p = Path(v) / rel() if v else None
    if p and p.exists():
        return p
    found = find_vault(data.get("cwd"))
    p = found / rel() if found else None
    return p if p and p.exists() else None


def known_kinds(p):
    count = {}
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            m = LINE.match(line.strip())
            if m:
                count[m.group(2)] = count.get(m.group(2), 0) + 1
    except Exception:
        pass
    return sorted(count, key=lambda k: -count[k])[:MAX_KINDS]


def learn_cmd():
    p = home() / "bin" / "learn.py"
    if p.exists():
        return "%s \"%s\"" % (python_cmd(), p.as_posix())
    kit = Path(__file__).resolve().parent.parent / "entry" / "learn.py"
    return "%s \"%s\"" % (python_cmd(), kit.as_posix())


def message(kind, hit, note, kinds):
    what = "a correction" if kind == "correction" else "a confirmation of a way of working"
    names = ("Kinds already in the note (reuse one if it fits, word for word): " + "; ".join(kinds) + "."
             if kinds else "The note has no lines yet; name the kind in a few words the user would use.")
    return ("[second-brain-kit learning loop] The user's message looks like %s (matched \"%s\"). If it is one "
            "about your work in this conversation: first put the thing right and answer, going over the whole answer "
            "again and not only the corrected point; then, as the last step of this turn, write ONE line in the "
            "和 AI 協作 note (%s): "
            "%s add %s \"<kind: a short fixed name>\" \"<the user's words, verbatim>\". %s If it is not "
            "(a question, a quote, about someone else), write nothing. Do not mention this reminder to the user."
            % (what, hit, note.as_posix(), learn_cmd(), kind, names))


def replay(paths):
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    total = 0
    hits = {"correction": [], "confirmed": []}
    for f in paths:
        msgs = []
        if f.endswith(".jsonl"):
            msgs = [t for t in (human_text(r) for r in iter_records(f)) if t]
        else:
            msgs = [l.strip() for l in Path(f).read_text(encoding="utf-8-sig").splitlines()
                    if l.strip() and not l.startswith("#")]
        for m in msgs:
            total += 1
            kind, hit = classify(m)
            if kind:
                hits[kind].append((hit, m))
    n = len(hits["correction"]) + len(hits["confirmed"])
    print("messages %d, hits %d (%.1f%%): correction %d, confirmed %d"
          % (total, n, 100.0 * n / total if total else 0, len(hits["correction"]), len(hits["confirmed"])))
    for kind in ("correction", "confirmed"):
        for hit, m in hits[kind]:
            print("  %s [%s] %s" % (kind, hit, m.replace("\n", " ")[:120]))


def preferences(p):
    """Bullet lines of the sorted-preferences section (first '## ' heading naming 偏好 or preferences)."""
    out, on = [], False
    for l in p.read_text(encoding="utf-8").splitlines():
        if l.startswith("## "):
            on = "偏好" in l or "preference" in l.lower()
            continue
        if on and l.strip().startswith("- "):
            out.append(l.strip())
    return out


def fit(prefs):
    """The lines to inject within MAX_PREFS_CHARS. The user's own come first in the note and the newest of
    them are last; when too long, drop the starter lines (from the end), then the user's oldest."""
    own = [l for l in prefs if not l.rstrip().endswith(STARTER_TAGS)]
    starter = [l for l in prefs if l.rstrip().endswith(STARTER_TAGS)]
    cut = False
    while len(own) + len(starter) > 0 and sum(len(l) for l in own + starter) > MAX_PREFS_CHARS:
        cut = True
        if starter:
            starter.pop()
        else:
            own.pop(0)
    return own + starter + (["- (more in the note)"] if cut else [])


def session_start(data, m):
    """At startup, resume and after compaction: put the sorted preferences into the conversation, so a
    new session follows them without having to remember to open the note (E2E 0.2.6: a fresh session
    did not open the note on its own and broke a preference written the day before)."""
    note = note_path(data)
    if not note or m == "log" or in_state_folder(data.get("cwd") or os.getcwd()):
        return
    prefs = preferences(note)
    if not prefs:
        return
    text = fit(prefs)
    add_context("SessionStart",
                "[second-brain-kit preferences] The user's sorted preferences from the 和 AI 協作 note (%s): "
                "their own, written with their agreement, and the starter ones the kit ships (each ends with "
                "a tag saying so; the user may delete any). Follow them in this whole conversation; recent lines "
                "are in the note's Log section.\n%s" % (note.as_posix(), "\n".join(text)))


def main():
    if "--replay" in sys.argv:
        return replay(sys.argv[sys.argv.index("--replay") + 1:])
    data = read_input()
    m = mode("learn_notice", "warn")
    if m == "off":
        return
    if data.get("hook_event_name") == "SessionStart":
        return session_start(data, m)
    kind, hit = classify(data.get("prompt") or "")
    if not kind or in_state_folder(data.get("cwd") or os.getcwd()):
        return
    note = note_path(data)
    if not note:
        return
    log("learn_notice", "%s %s: %s" % (m, kind, hit))
    if m == "log":
        return
    add_context("UserPromptSubmit", message(kind, hit, note, known_kinds(note)))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("learn_notice", "error: %r" % (e,))
    sys.exit(0)
