#!/usr/bin/env python3
"""PostToolUse + Stop hook: a topic session made a change the user can see; the entry hears it at that step.

Seen: a topic found its bot in a chat server, took the row off the user's to-do list and posted there; it told the
entry 11 minutes later, after the user had asked the entry why it did not know. The topics' CLAUDE.md already said
"report at once"; this check sits at the step instead. "The entry" below is sent to by the name it shows in the
session list (routes.md "## Names in the session list"), the name SendMessage takes.

PostToolUse: a step that changes something the user can see -> a note asking Claude to send the entry one line now (one
note per stretch of such steps: the next after a message to the entry, a new user message, or 10 minutes):
  todo     a write to the user's to-do list (owner-todo.md)
  closed   ledger.py done
  out      running a script or command that posts, uploads, submits or publishes (post*.py, upload*.ps1,
           gh pr create/merge, gh release create, git push, kaggle ... submit, npm publish, twine upload)
  browser  a browser click or key whose action_summary says send / submit / post / publish / upload, or a file
           upload, on a page that is not an AI chat site (consulting ChatGPT or Gemini is the AI's own work)
Stop: such a step came after the last message to the entry in this turn -> mode block stops the turn once and asks for it;
mode warn only writes the turn to the log.
Only in a topic session (its folder is <SBK_HOME>/managers/<name>, not the entry's). Modes (config.json
modes.report_notice): off; log (only logs/report_notice.log); warn (default: the note, Stop logs); block (warn + Stop).
    python report_notice.py --replay <transcript.jsonl>...   the steps it would name and the turns it would stop
"""
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (SHELL_TOOLS, add_context, assistant_blocks, emit, home, human_text, iter_records, log,  # noqa: E402
                     mode, read_input)

TODO_FILES = ("owner-todo.md", "todo-for-me.md")
CLOSE = re.compile(r"(?i)(?:^|(?<=[\s;&|(\"'/\\]))(?:python[\w.]*|py)\s+(?:[^\s;&|]+\s+){0,3}?[^\s;&|]*\bledger\.py\s+done\s+L\d+")
RUNNER = r"(?:python[\w.]*|py|node|sh|bash|pwsh|powershell(?:\.exe)?|-File)"
OUT = re.compile(r"(?i)(?:^|(?<=[\s;&|(\"'/\\]))" + RUNNER + r"\s+(?:[^\s;&|]+\s+){0,4}?[^\s;&|]*?\b(?:post|upload|submit|publish)[\w-]*\.(?:py|ps1|sh|js|mjs)\b"
                 r"|\bgh\s+(?:pr\s+(?:create|merge|comment|review)|issue\s+(?:create|comment)|release\s+create)\b"
                 r"|\bgit\s+(?:-C\s+\S+\s+)?push\b"
                 r"|\bkaggle\s+\w+\s+submit\b|\b(?:npm|pnpm)\s+publish\b|\btwine\s+upload\b")
SEND = re.compile(r"(?i)\b(send|sends|submit|submits|post|posts|publish|publishes|upload|uploads)\b|"
                  r"送出|發布|發佈|發文|提交|上傳|傳送")
AI_CHAT = re.compile(r"(?i)chatgpt\.com|chat\.openai|gemini\.google|aistudio\.google|notebooklm|claude\.ai|"
                     r"grok\.com|perplexity|deepseek|github\.com/copilot")
TAB_TEXT = re.compile(r'tabId:? (\d+): "(?:[^"\\]|\\.)*" \("([^"]+)"\)')
TAB_JSON = re.compile(r'"tabId":(\d+),"title":"(?:[^"\\]|\\.)*","url":"([^"]+)"')
CHROME = "mcp__claude-in-chrome__"
CLICKS = {"left_click", "double_click", "triple_click", "key"}


def entry_names():
    """"entry" and the name the entry shows in the session list (what SendMessage is sent to)."""
    names = {"entry"}
    try:
        text = (home() / "routes.md").read_text(encoding="utf-8")
        sec = re.split(r"(?m)^## Names in the session list[^\n]*\n", text, maxsplit=1)
        for line in (sec[1].split("\n## ")[0].splitlines() if len(sec) == 2 else []):
            cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and cells[0] == "entry" and cells[1] and not set(cells[1]) <= set("-: "):
                names.add(cells[1])
    except Exception:
        pass
    return names


ENTRY = entry_names()
SHOWN = next((n for n in sorted(ENTRY) if n != "entry"), "entry")


def topic_of(cwd):
    """The topic name when CWD is a topic folder of this kit, else None (the entry, other conversations)."""
    try:
        p = Path(cwd).resolve()
        if p.parent == (home() / "managers").resolve() and p.name != "entry":
            return p.name
    except Exception:
        pass
    return None


def _browser(name, inp, urls):
    tab = str(inp.get("tabId") or "")
    if AI_CHAT.search(urls.get(tab, "")):
        return None
    if name in ("file_upload", "upload_image"):
        return "browser: file upload on " + (urls.get(tab) or "a page")[:80]
    if name == "computer" and inp.get("action") in CLICKS:
        said = str(inp.get("action_summary") or "") + " " + (str(inp.get("text") or "") if inp.get("action") == "key" else "")
        if SEND.search(said) and not re.search(r"(?i)\b(draft|preview|test)\b|草稿|預覽", said):
            return "browser: " + said.strip()[:80] + " on " + (urls.get(tab) or "a page")[:60]
    return None


def classify(name, inp, urls):
    """What the step changed for the user (one line), or None."""
    inp = inp or {}
    if name in ("Write", "Edit", "MultiEdit"):
        if Path(str(inp.get("file_path") or "")).name in TODO_FILES:
            return "todo: the user's to-do list was changed"
        return None
    if name in SHELL_TOOLS:
        cmd = str(inp.get("command") or "")
        if any(t in cmd for t in TODO_FILES) and re.search(r"(?i)write|open\(.*['\"][wa]|>>?|Set-Content|Add-Content|Out-File|sed -i", cmd):
            return "todo: the user's to-do list was changed"
        if CLOSE.search(cmd):
            return "closed: " + cmd[cmd.find("ledger.py"):][:80].split("--evidence")[0].strip()
        m = OUT.search(cmd)
        if m:
            return "out: " + m.group(0)[:80]
        return None
    if name.startswith(CHROME):
        short = name[len(CHROME):]
        if short == "browser_batch":
            for a in inp.get("actions") or []:
                if isinstance(a, dict):
                    got = _browser(str(a.get("name") or ""), a.get("input") or {}, urls)
                    if got:
                        return got
            return None
        return _browser(short, inp, urls)
    return None


def learn_urls(rec, urls):
    """Keep tabId -> address from navigate calls and tab listings in the transcript."""
    for b in assistant_blocks(rec):
        if b.get("type") != "tool_use" or not str(b.get("name", "")).startswith(CHROME):
            continue
        inp = b.get("input") or {}
        acts = inp.get("actions") if b["name"].endswith("browser_batch") else [{"name": "navigate", "input": inp}]
        for a in acts or []:
            if isinstance(a, dict) and str(a.get("name", "")).endswith("navigate"):
                i = a.get("input") or {}
                if i.get("tabId") and i.get("url"):
                    urls[str(i["tabId"])] = str(i["url"])
    if rec.get("type") == "user":
        c = (rec.get("message") or {}).get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    r = b.get("content")
                    r = r if isinstance(r, str) else " ".join(x.get("text", "") for x in r if isinstance(x, dict)) \
                        if isinstance(r, list) else ""
                    if "tabId" in r:
                        for rx in (TAB_TEXT, TAB_JSON):
                            for tid, url in rx.findall(r):
                                urls[tid] = url


# send.py run (not only named, as in grep "send.py entry" or echo): the same runner rule as OUT
SEND_PY = re.compile(r"(?i)(?:^|(?<=[\s;&|(\"'/\\]))" + RUNNER + r"\s+(?:[^\s;&|]+\s+){0,4}?[^\s;&|]*?\bsend\.py\s+[\"']?(?:%s)(?![\w-])"
                     % "|".join(re.escape(n) for n in sorted(ENTRY)))


def to_entry(name, inp):
    """A message to the entry: SendMessage, or the kit's send.py."""
    inp = inp or {}
    if name == "SendMessage":
        return str(inp.get("to") or "").strip() in ENTRY
    return name in SHELL_TOOLS and bool(SEND_PY.search(str(inp.get("command") or "")))


def tail(path, size=3000000):
    """The records of the last SIZE bytes of a transcript (a turn is far shorter; a whole file can be 30 MB)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            n = fh.tell()
            fh.seek(max(0, n - size))
            data = fh.read()
    except OSError:
        return
    if n > size:
        data = data[data.find(b"\n") + 1:]
    for line in data.splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict):
            yield rec


def steps(records, urls=None, skip_id=None):
    """Walk transcript records: yields ("turn", ts, text) at each user message, ("step", ts, what) for a step the
    user can see, ("told", ts, "") for a message to the entry. SKIP_ID: the tool call being judged right now."""
    urls = {} if urls is None else urls
    for rec in records:
        ts = str(rec.get("timestamp") or "")
        if human_text(rec) is not None:
            yield "turn", ts, human_text(rec)
            continue
        for b in assistant_blocks(rec):
            if b.get("type") != "tool_use" or (skip_id and b.get("id") == skip_id):
                continue
            if to_entry(b.get("name"), b.get("input")):
                yield "told", ts, ""
                continue
            what = classify(str(b.get("name") or ""), b.get("input"), urls)
            if what:
                yield "step", ts, what
        learn_urls(rec, urls)


def _secs(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


GAP = 600  # seconds: one note per stretch of steps; again after a message to the entry, a new turn, or 10 minutes


class Notes:
    """Which steps get a note: the first one after a new turn or a message to the entry, then one per GAP seconds."""

    def __init__(self):
        self.noted = self.told = 0.0

    def see(self, kind, ts):
        if kind == "turn":
            self.noted = 0.0
        elif kind == "told":
            self.told = _secs(ts)

    def note(self, at):
        if self.noted > self.told and at - self.noted < GAP:
            return False
        self.noted = at
        return True


def untold(records):
    """The steps of the last turn that came after its last message to the entry."""
    left = []
    for kind, _, what in steps(records):
        if kind == "turn" or kind == "told":
            left = []
        else:
            left.append(what)
    return left


NOTE = ("[report_notice] This step changed something the user can see ({what}). Tell the entry now in one SendMessage "
        "to \"{entry}\": what changed and the evidence (item id, link, file), and any other change it has not heard "
        "yet, before going on; he may ask the entry about it any minute (seen: a bot joined at 01:14, the entry heard at "
        "01:25, he asked it at 01:23). If it is not his to see (a test, a draft, an AI consult) or the entry already has "
        "this exact change, go on.")


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--replay":
        replay(sys.argv[2:])
        return
    data = read_input()
    m = mode("report_notice", "warn")
    if m == "off" or not topic_of(data.get("cwd") or os.getcwd()):
        return
    event = data.get("hook_event_name") or ""
    path = data.get("transcript_path") or ""
    if event == "PostToolUse":
        name, inp = str(data.get("tool_name") or ""), data.get("tool_input") or {}
        what = classify(name, inp, {})
        if not what or not path:
            return
        urls, notes = {}, Notes()  # only now read the transcript: tab addresses, and was a note given already
        for kind, ts, _ in steps(tail(path), urls, skip_id=data.get("tool_use_id")):
            notes.see(kind, ts)
            if kind == "step":
                notes.note(_secs(ts))
        if what.startswith("browser"):
            what = classify(name, inp, urls)  # an AI chat site: the AI's own consult
            if not what:
                return
        give = notes.note(time.time())
        log("report_notice", "%s: step%s: %s: %s" % (m, "" if give else " (noted already)", path, what))
        if m in ("warn", "block") and give:
            add_context("PostToolUse", NOTE.format(what=what, entry=SHOWN))
    elif event == "Stop":
        if data.get("stop_hook_active") or not path:
            return
        left = untold(tail(path))
        if not left:
            return
        log("report_notice", "%s: stop: %s: %s" % (m, path, " | ".join(left)[:300]))
        if m == "block":
            emit({"decision": "block", "reason": "This turn changed what the user can see and the entry has not heard "
                  "it: " + "; ".join(left[:5]) + ". Send \"%s\" one line now (what changed, the evidence), then "
                  "finish. If none of it is his to see, say so in one line and finish." % SHOWN})


def replay(paths, since=""):
    """Print what the hook would have done; returns (steps, notes, turns stopped). Same rules as main()."""
    tot = [0, 0, 0]
    for p in paths:
        n = [0, 0, 0]
        left, turn_ts, notes = [], "", Notes()
        for kind, ts, what in steps(iter_records(p)):
            notes.see(kind, ts)
            if kind == "turn":
                if left:
                    n[2] += 1
                    print("  STOP  turn from %s: %s" % (turn_ts[:19], " | ".join(left)[:200]))
                left, turn_ts = [], ts
            elif kind == "told":
                print("  told  %s" % ts[:19])
                left = []
            else:
                give = notes.note(_secs(ts))
                if ts < since:
                    continue
                n[0] += 1
                n[1] += give
                left.append(what)
                print("  %s %s %s" % ("NOTE" if give else "step", ts[:19], what[:150]))
        if left:
            n[2] += 1
            print("  STOP  turn from %s: %s" % (turn_ts[:19], " | ".join(left)[:200]))
        print("%s: %d step(s) named, %d note(s) given, %d turn(s) would stop" % (p, n[0], n[1], n[2]))
        tot = [a + b for a, b in zip(tot, n)]
    return tot


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # fail open
        log("report_notice", "error: %r" % (e,))
    sys.exit(0)
