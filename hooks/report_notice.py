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
  browser  a browser click or key whose action_summary says send / submit / post / publish / upload (not one that only
           opens something), or a file upload, on a page that is not an AI chat site (consulting ChatGPT or Gemini is
           the AI's own work; a subagent's tabs are read from its own transcript)
A message to the entry: SendMessage to its name (with or without the list's " [ref]"), send.py or session.py push.
Stop: such a step came after the last message to the entry in this turn -> mode block stops the turn once and asks for it
when the step is a to-do write, an outside post or a browser send (a closed item has had its note; the maintenance
session is never stopped, see blocking()); mode warn only writes the turn to the log. Once: the steps before that
request are not asked about again, whatever the answer.
Only in a topic session (its folder is <SBK_HOME>/managers/<name>, not the entry's). Modes (config.json
modes.report_notice): off; log (only logs/report_notice.log); warn (default: the note, Stop logs); block (warn + Stop).
A shell step is a to-do write when the file changed while it ran (its start from the transcript): a script that never
names owner-todo.md counts (seen: `python upd.py` wrote a row), a grep with 2>/dev/null does not. Stop takes a shell
step as a to-do write only if that PostToolUse check logged it so (its tool call id in the log), not from the command
text. Replay reads only the command (without text that `cat`/`tee` save to another file).

todo_dates (same PostToolUse, also in the entry; modes.todo_dates: off, log, warn = default): after a to-do write, the
rows of the to-do table it touched (row head in the tool input, or the topic column naming this session) whose deadline
column shows a date with no outside source next to it get a note: as due, show only a date a teacher, school, system,
form or organizer set, with its source; a date of the topic's own (a buffer, a recheck) is an alarm row, not his.
Seen: a topic wrote its own early dates into the deadline cell, the entry passed them on as due, and the user was asked
to send files nobody had asked for.

todo_checked (same place, and the entry's Read of the list through read_whole.py; modes.todo_checked: off, log, warn =
default): a row asking him to send, paste, pay or submit must name its check records after 「查核：」 in the files
column, and no file listed before that may have changed after the newest of them; else a note: do not tell him yet.
Seen 11-26..11-28: he was told to send or pay, then told to wait; replay of 368 past to-do writes: 16 such rows, 15 of
them sends; 12-02 a row said 查核通過 at 00:14 while the PDFs it uploads were remade at 00:54.
    python report_notice.py --replay <transcript.jsonl>...   the steps it would name and the turns it would stop
    python report_notice.py --dates <to-do file>             the rows todo_dates would name
    python report_notice.py --checked <to-do file>           the rows todo_checked would name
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
# a script path may be quoted ("C:/x/bin/ledger.py" done ...), as the kit's own start prompt writes session.py push
CLOSE = re.compile(r"(?i)(?:^|(?<=[\s;&|(\"'/\\]))(?:python[\w.]*|py)\s+(?:[^\s;&|]+\s+){0,3}?[^\s;&|]*\bledger\.py[\"']?\s+done\s+L\d+")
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
# 2>/dev/null, 2>&1 are not writes; nor LastWriteTime or Write-Host (12-03: a Get-Content of the list stopped a turn)
TODO_WRITE = re.compile(r"(?i)(?<![\w-])write(?!-(?:host|output|error|warning|verbose|debug|information|progress)\b)"
                        r"|open\(.*['\"][wa]|(?<![\d&])>>?(?!&)|Set-Content|Add-Content|Out-File|sed -i|(?<![\w-])tee\s")
FRESH = 900  # seconds: only a to-do file changed this recently makes a shell step look up when it began

# todo_dates: a deadline cell's dates and the words that name who set them
DUE_HEAD = re.compile(r"(?i)^(?:期限|截止|到期|deadline|due)")
TOPIC_HEAD = re.compile(r"(?i)^(?:主題|topic|session)$")
DATE = re.compile(r"(?<![\d/.:-])(?:20\d\d[/-])?(?:1[0-2]|0?[1-9])[/-](?:3[01]|[12]\d|0?[1-9])(?![\d/:])"
                  r"|(?<!\d)(?:1[0-2]|[1-9])\s*月\s*(?:3[01]|[12]\d|[1-9])\s*日")
SOURCE = re.compile(r"(?i)老師|教授|助教|課表|上課|系統|簡章|公告|官網|官方|規定|規則|表單|登記|報名頁|主辦|大會|Moodle|FAQ|"
                    r"截止|報到|放榜|招生|學校|系辦|系上|網站|頁面寫|信上|來信|通知|條款|章程|議程|行事曆|"
                    r"你說|本人說|你訂|你選|你要|\bteacher\b|\bschool\b|\bportal\b|\bsystem\b|\bform\b|\bdeadline\b|"
                    r"\bdue\b|\bcloses?\b|syllabus|organi[sz]er|announce")
CLAUSE_SPLIT = re.compile(r"[；;、，,。]")
PAREN = re.compile(r"([（(][^（）()]*[）)])")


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
        # "Opens the file picker for the upload", "Opens post insights": opening something sends nothing (seen 11-30)
        if SEND.search(said) and not re.search(r"(?i)\b(draft|preview|test)\b|草稿|預覽|^\s*open(s|ing)?\b", said):
            return "browser: " + said.strip()[:80] + " on " + (urls.get(tab) or "a page")[:60]
    return None


def todo_file():
    """The user's to-do file in this home, or None."""
    for n in TODO_FILES:
        p = home() / n
        if p.is_file():
            return p
    return None


def todo_changed(started=None):
    """The to-do file changed in the last FRESH seconds, and not before STARTED (when the step began) if known."""
    p = todo_file()
    try:
        mt = p.stat().st_mtime if p else 0
    except OSError:
        return False
    return bool(mt) and time.time() - mt < FRESH and (started is None or mt >= started - 2)


def step_start(path, tid, recs=None):
    """When the step TID began: the time of the transcript record holding its call, or None."""
    if not path or not tid:
        return None
    for rec in (recs if recs is not None else tail(path, 1000000)):
        if rec.get("type") == "assistant" and any(b.get("id") == tid for b in assistant_blocks(rec)):
            return _secs(rec.get("timestamp")) or None
    return None


SCRIPT = re.compile(r"""["']([^"'\n]+\.(?:py|ps1|sh|js|mjs|cjs|bat|cmd))["']|([^\s"'<>|;&()]+\.(?:py|ps1|sh|js|mjs|cjs|bat|cmd))(?![\w.])""", re.I)


def _norm(p):
    return os.path.normcase(os.path.normpath(str(p).replace("\\", "/")))


def runs_todo_script(cmd, recs=(), cwd=None):
    """A script the command runs names the to-do file: its text on disk, or, once it is gone, the last Write of
    that path in the transcript (records RECS)."""
    for m in SCRIPT.finditer(cmd or ""):
        p = Path(m.group(1) or m.group(2))
        if not p.is_absolute() and cwd:
            p = Path(cwd) / p
        try:
            text = p.read_text(encoding="utf-8", errors="replace")[:500000]
        except OSError:
            text = ""
            for rec in recs:
                for b in assistant_blocks(rec):
                    i = b.get("input") or {}
                    if b.get("name") == "Write" and i.get("file_path") and _norm(i["file_path"]) == _norm(p):
                        text = str(i.get("content") or "")
        if any(t in text for t in TODO_FILES):
            return True
    return False


def changed_by(path, tid, cmd="", cwd=None):
    """For a shell step that just ran: True if the to-do file changed while it ran and the step is the likely
    writer: the command names the file with a write in it, or runs a script that names it (seen: a topic wrote
    its row with `python upd.py`); a file another session changed meanwhile is not this step's (12-01: three
    writes at 10:02 reached four other topics, one of them only grepping the list). False if not, None if the
    step's start is unknown and the file changed lately (then the command decides, as in replay)."""
    if not todo_changed():
        return False
    recs = list(tail(path, 1000000)) if path else []  # read twice below; tail() is a generator
    started = step_start(path, tid, recs)
    if started is None:
        return None
    if not todo_changed(started):
        return False
    cmd = cmd or ""
    return names_todo_write(cmd) or runs_todo_script(cmd, recs, cwd)


HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n")
SHELL_PROG = re.compile(r"(?i)^(?:\w+=\S*\s+)*(?:\S*[/\\])?(?:sh|bash|zsh|pwsh|powershell)(?:\.exe)?(?![\w.-])")
PIPE_SHELL = re.compile(r"(?i)\|\s*(?:\S*[/\\])?(?:sh|bash|zsh|pwsh|powershell)(?:\.exe)?(?![\w.-])")


def run_part(cmd):
    """The command without the bodies of its heredocs, except a body fed to a shell (that body runs as commands).
    Seen 12-01 (contest): a Now text written with `cat > now.md <<'EOF'` and a `python - <<'EOF'` script that
    rewrote task.md both held the words 'python.exe -X utf8 post.py' as data and were counted as a post."""
    out, pos = [], 0
    while True:
        m = HEREDOC.search(cmd, pos)
        if not m:
            break
        end = re.compile(r"(?m)^[ \t]*" + re.escape(m.group(2)) + r"[ \t]*$").search(cmd, m.end())
        stop = end.start() if end else len(cmd)
        prog = re.split(r"[;&|(`]|\$\(", cmd[:m.start()].rsplit("\n", 1)[-1])[-1].strip()
        fed = SHELL_PROG.match(prog) or PIPE_SHELL.search(m.group(3))
        out.append(cmd[pos:stop] if fed else cmd[pos:m.end()])
        pos = stop
    return "".join(out) + cmd[pos:]


DATA_PROG = re.compile(r"(?i)^(?:cat|tee)\b")


def todo_text(cmd):
    """The command as the to-do check reads it: without the bodies of heredocs that `cat` or `tee` save to a file
    (that text is data; the file it goes to stays in the command). A script body fed to python or a shell stays: it
    may write the list. Seen 12-02 (pc): `cat > handover.py <<'EOF'` whose text named owner-todo.md stopped two turns."""
    out, pos = [], 0
    while True:
        m = HEREDOC.search(cmd, pos)
        if not m:
            break
        end = re.compile(r"(?m)^[ \t]*" + re.escape(m.group(2)) + r"[ \t]*$").search(cmd, m.end())
        stop = end.start() if end else len(cmd)
        prog = re.split(r"[;&|(`]|\$\(", cmd[:m.start()].rsplit("\n", 1)[-1])[-1].strip()
        out.append(cmd[pos:m.end()] if DATA_PROG.match(prog) else cmd[pos:stop])
        pos = stop
    return "".join(out) + cmd[pos:]


def names_todo_write(cmd):
    """The command text names the to-do file and writes something."""
    cmd = todo_text(cmd or "")
    return any(t in cmd for t in TODO_FILES) and bool(TODO_WRITE.search(cmd))


def todo_ids(path):
    """The tool calls of transcript PATH that the step-time check (PostToolUse, which saw the file change) logged as
    a to-do write. Stop reads these instead of judging the command text again: 12-02..03, five of ten Stop blocks
    for 'to-do list was changed' were steps that only named the file (a read, a script that wrote task.md, another
    session's write)."""
    p = home() / "logs" / "report_notice.log"
    try:
        with open(p, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 400000))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return set()
    key = ": %s: todo:" % path
    return {m.group(1) for line in data.splitlines() if key in line and ": step" in line
            for m in [re.search(r" \[tid=([^\]\s]+)\]\s*$", line)] if m}


def classify(name, inp, urls, changed=None):
    """What the step changed for the user (one line), or None. CHANGED (shell steps that just ran, from changed_by):
    whether the to-do file changed during the step; None = judge by the command (replay can only read that)."""
    inp = inp or {}
    if name in ("Write", "Edit", "MultiEdit"):
        if Path(str(inp.get("file_path") or "")).name in TODO_FILES:
            return "todo: the user's to-do list was changed"
        return None
    if name in SHELL_TOOLS:
        cmd = str(inp.get("command") or "")
        if changed or (changed is None and names_todo_write(cmd)):
            return "todo: the user's to-do list was changed"
        cmd = run_part(cmd)  # the to-do check above keeps the whole text: a heredoc script may write the list
        m = CLOSE.search(cmd)
        if m:
            return "closed: " + re.sub(r"[\"']", "", m.group(0)[m.group(0).lower().find("ledger.py"):])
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


# send.py or session.py push run (not only named, as in grep "send.py entry" or echo): the same runner rule as OUT;
# the path may be quoted (12-03: `python -X utf8 "C:/.../session.py" push entry` was not counted, three turns stopped)
SEND_PY = re.compile(r"(?i)(?:^|(?<=[\s;&|(\"'/\\]))" + RUNNER + r"\s+(?:[^\s;&|]+\s+){0,4}?[^\s;&|]*?\b(?:send\.py[\"']?|session\.py[\"']?\s+push)\s+[\"']?(?:%s)(?![\w-])"
                     % "|".join(re.escape(n) for n in sorted(ENTRY)))
REF = re.compile(r"\s*\[[^\]]*\]\s*$")  # the " [ref]" the session list adds when two rows share a name
ASKED = "This turn changed what the user can see and the entry has not heard it"


def asked(rec):
    """This hook's own Stop request as the transcript keeps it (a user record with the hook's text): the steps before
    it were put to the session once; its answer (a line to the entry, or 'not his to see') stands. Seen 12-02..03:
    a task notification after that answer ended the turn again and the same steps stopped it a second time."""
    if rec.get("type") != "user":
        return False
    c = (rec.get("message") or {}).get("content")
    text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict)) \
        if isinstance(c, list) else ""
    return ASKED in text


def to_entry(name, inp):
    """A message to the entry: SendMessage (the name alone or with the list's " [ref]"), or the kit's send.py or
    session.py push (seen 12-01: "入口 [0ae261]" was not counted and a turn that had told the entry looked silent)."""
    inp = inp or {}
    if name == "SendMessage":
        return REF.sub("", str(inp.get("to") or "")).strip() in ENTRY
    return name in SHELL_TOOLS and bool(SEND_PY.search(run_part(str(inp.get("command") or ""))))


def sub_urls(path, agent_id, urls):
    """Add the tab addresses a subagent of this session opened: its navigate calls are in its own transcript
    (<session>/subagents/agent-<id>.jsonl), not the parent's (seen 12-01: a consult subagent's upload on chatgpt.com
    was named an upload on "a page"). AGENT_ID (a call made inside a subagent) picks its file and wins over the parent;
    without one, the subagents of the last hour only fill tabs the parent never opened."""
    d = Path(path).with_suffix("") / "subagents"
    own = d / ("agent-%s.jsonl" % agent_id) if agent_id else None
    try:
        files = [own] if own and own.is_file() else \
            [f for f in d.glob("agent-*.jsonl") if time.time() - f.stat().st_mtime < 3600]
    except OSError:
        return
    sub = {}
    for f in files:
        for rec in tail(str(f)):
            learn_urls(rec, sub)
    for k, v in sub.items():
        if agent_id or k not in urls:
            urls[k] = v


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


def steps(records, urls=None, skip_id=None, todo=None, failed_edits=()):
    """Walk transcript records: yields ("turn", ts, text) at each user message, ("step", ts, what) for a step the
    user can see, ("told", ts, "") for a message to the entry or this hook's Stop request (asked). SKIP_ID: the tool
    call being judged right now. TODO: the shell calls the step-time check logged as to-do writes (todo_ids); None =
    judge the command text."""
    urls = {} if urls is None else urls
    for rec in records:
        ts = str(rec.get("timestamp") or "")
        if asked(rec):
            yield "told", ts, ""
            continue
        if human_text(rec) is not None:
            yield "turn", ts, human_text(rec)
            continue
        for b in assistant_blocks(rec):
            if b.get("type") != "tool_use" or (skip_id and b.get("id") == skip_id):
                continue
            if to_entry(b.get("name"), b.get("input")):
                yield "told", ts, ""
                continue
            name = str(b.get("name") or "")
            if name == "Edit" and isinstance(b.get("id"), str) and b["id"] in failed_edits:
                continue
            what = classify(name, b.get("input"), urls,
                            (b.get("id") in todo) if todo is not None and name in SHELL_TOOLS else None)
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


HARD = ("todo", "out", "browser")


def blocking(left, topic):
    """The untold steps a Stop in block mode stops the turn for: a to-do write, an outside post or a browser send.
    A closed tracker item only gets its note (the entry sees the tracker), and the maintenance session is never
    stopped: its work is the kit itself and it closes every job with ledger done and a line to the entry (replay
    11-26..12-02: its stops and the closed-only ones were the false ones)."""
    if topic == "maintenance":
        return []
    return [w for w in left if w.split(":")[0] in HARD]


def unlogged_writes(records, todo):
    """Shell calls with no step-time line (their PostToolUse check never ran: 12-02 a hung hook got 7,818 of them
    cancelled) whose command names a to-do write and while which the to-do file last changed."""
    p = todo_file()
    try:
        mt = p.stat().st_mtime if p else 0
    except OSError:
        mt = 0
    if not mt:
        return set()
    began, ended = {}, {}
    for rec in records:
        for b in assistant_blocks(rec):
            if (b.get("type") == "tool_use" and str(b.get("name") or "") in SHELL_TOOLS and b.get("id") not in todo
                    and names_todo_write(str((b.get("input") or {}).get("command") or ""))):
                began[b.get("id")] = _secs(rec.get("timestamp"))
        content = (rec.get("message") or {}).get("content") if rec.get("type") == "user" else None
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in began:
                ended[b["tool_use_id"]] = _secs(rec.get("timestamp"))
    return {i for i, s in began.items() if s and ended.get(i) and s - 2 <= mt <= ended[i] + 5}


def untold(records, todo=None):
    """The steps of the last turn that came after its last message to the entry (TODO as in steps)."""
    records = list(records)
    failed_edits = set()
    for rec in records:
        content = (rec.get("message") or {}).get("content") if rec.get("type") == "user" else None
        for b in content if isinstance(content, list) else ():
            if (isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error") is True
                    and isinstance(b.get("tool_use_id"), str) and b["tool_use_id"]):
                failed_edits.add(b["tool_use_id"])
    if todo is not None:
        todo = set(todo) | unlogged_writes(records, todo)
    left = []
    for kind, _, what in steps(records, todo=todo, failed_edits=failed_edits):
        if kind == "turn" or kind == "told":
            left = []
        else:
            left.append(what)
    return left


def clauses(cell):
    """A cell cut at ；;、，,。 — a bracket with a date of its own gives its own clauses, one without a date stays with the
    clause before it ("12/3 14:10（the teacher set only this）" is one clause, "12/4（portal closes 12/9）" two)."""
    out = []
    for part in PAREN.split(cell or ""):
        if PAREN.fullmatch(part):
            inner = part[1:-1]
            if DATE.search(inner):
                out.extend(c for c in CLAUSE_SPLIT.split(inner) if c.strip())
            elif out:
                out[-1] += part
            else:
                out.append(part)
        else:
            out.extend(c for c in CLAUSE_SPLIT.split(part) if c.strip())
    return out


def _md(d):
    m = re.search(r"(\d{1,2})\s*[/月-]\s*(\d{1,2})\s*日?$", d.strip())
    return (int(m.group(1)), int(m.group(2))) if m else d


def unsourced(cells, due):
    """Clauses of the deadline cell CELLS[DUE] holding a date with no source word, unless another clause of the row
    names the same date next to one."""
    sourced = {_md(d) for c in cells for cl in clauses(c) if SOURCE.search(cl) for d in DATE.findall(cl)}
    return [c.strip() for c in clauses(cells[due] if len(cells) > due else "")
            if DATE.search(c) and not SOURCE.search(c) and not all(_md(d) in sourced for d in DATE.findall(c))]


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def undated(text, touched=None, me=None):
    """Rows of the first to-do table with a deadline column whose deadline shows a date with no outside source:
    ["row head: clause / clause", ...]. Only rows whose head is in TOUCHED (the tool input) or whose topic cell is ME,
    unless both are None (all rows)."""
    out, due, topic = [], None, None
    for line in (text or "").splitlines():
        if not line.lstrip().startswith("|"):
            if due is not None:
                break  # that table ended
            continue
        cells = _cells(line)
        if due is None:
            heads = [i for i, c in enumerate(cells) if DUE_HEAD.match(c)]
            if heads:
                due = heads[0]
                topic = next((i for i, c in enumerate(cells) if TOPIC_HEAD.match(c)), None)
            continue
        if set("".join(cells)) <= set("-: "):
            continue
        head = cells[0]
        mine = me is not None and topic is not None and len(cells) > topic and cells[topic] == me
        if touched is not None or me is not None:
            if not (mine or (touched and head[:24] and head[:24] in touched)):
                continue
        bad = unsourced(cells, due)
        if bad:
            out.append("%s: %s" % (head[:40], " / ".join(b[:50] for b in bad[:3])))
    return out


DUE_NOTE = ("[todo_dates] In the user's to-do list the deadline column shows a date nobody outside set, or without its "
            "source: {rows}. As due, show him only a date a teacher, school, system, form or organizer set, with that "
            "source next to it; a date of your own (an early date, a recheck) goes into an alarm row, never to him as "
            "due (seen: a topic's own early dates were passed on as due and he was asked to send files nobody wanted). "
            "Fix the row now; when the date is outside, write its source in; when nobody outside set one, write 沒有期限 "
            "there. Never put a source word next to a date of your own to get past this note: the note then goes "
            "quiet and the made-up date reaches him as due.")


NOTE = ("[report_notice] This step changed something the user can see ({what}). Tell the entry now in one SendMessage "
        "to \"{entry}\": what changed and the evidence (item id, link, file), and any other change it has not heard "
        "yet, before going on; he may ask the entry about it any minute (seen: a bot joined at 01:14, the entry heard at "
        "01:25, he asked it at 01:23). If it is not his to see (a test, a draft, an AI consult) or the entry already has "
        "this exact change, go on.")


def due_note(what, inp, cwd):
    """todo_dates: the note for a to-do write whose rows show a date with no outside source, or ""."""
    m = mode("todo_dates", "warn")
    if m == "off" or not (what or "").startswith("todo"):
        return ""
    me = topic_of(cwd)
    try:
        if me is None and Path(cwd).resolve() == (home() / "entry").resolve():
            me = "entry"
        target = Path(str(inp.get("file_path"))) if inp.get("file_path") else todo_file()
        text = target.read_text(encoding="utf-8")
    except Exception:
        return ""
    rows = undated(text, json.dumps(inp, ensure_ascii=False), me)
    if not rows:
        return ""
    log("todo_dates", "%s: %s: %s" % (m, me, " | ".join(rows)[:400]))
    more = " (and %d more row(s))" % (len(rows) - 4) if len(rows) > 4 else ""
    return DUE_NOTE.format(rows="; ".join(rows[:4]) + more) if m in ("warn", "block") else ""


# todo_checked: a row asking him to send, paste, pay or submit names its check records after 查核： in the files column;
# what he sends (the paths before 查核：) must not be newer than the newest of them
FILES_HEAD = re.compile(r"(?i)檔案|^files?\b|where")
# his act, not one done (已送出, 已寄), someone else's (Claude 已寄登入信, AI 上傳並讀回) or a date (12/3 前上傳, 上傳期限)
ASK_SEND = re.compile(r"(?<![已剛])寄(?!件)|傳送|傳給|傳出|貼(?:到|給|上)|繳(?:費|款)|報名費|轉帳|匯款|付款|(?<!已)送出"
                      r"|(?<![前已I])(?<!AI )上傳(?!期限|截止)|(?i:\b(?:send|submit|paste|pay)\b)")
HOLD = re.compile(r"先別|不打算|不用做任何事|不催")  # a row he put on hold is not passed on to send
# a send word right after 不／別／勿／免 asks for nothing (seen 12-08: 「也不寄信」); 要不要寄 asks him to decide, and
# 不寄就… says what follows if he does not, so both stay send rows
NEGATED = re.compile(r"(?:(?<![要用需會])不(?:用|必|要|需要|需)?再?|別再?|勿|無[需須]|(?<!避)免)$")
OR_ELSE = re.compile(r"^[信件款費]?(?:就|會|則|的話)")


def asks_send(head):
    """A row head that asks him to send, paste, pay or submit."""
    return not HOLD.search(head) and any(
        not NEGATED.search(head[:m.start()]) or OR_ELSE.match(head[m.end():]) for m in ASK_SEND.finditer(head))


CHECKED = re.compile(r"查核\s*[:：]")
DRIVE = re.compile(r"[A-Za-z]:[\\/]")
PATH_END = re.compile(r"[；;、，,（(）)`\n]")
SLACK = 60  # seconds a check record may be older than the file it checked (it is written right after reading it)


def _paths(part):
    """The local paths in a cell part: each runs from a drive letter to a separator; a path may hold spaces, so trailing
    words ("x.md 檔尾事實表") are cut back to the longest prefix that exists. [(path text, Path or None)]."""
    out = []
    starts = [m.start() for m in DRIVE.finditer(part)]
    for i, s in enumerate(starts):
        tok = part[s:starts[i + 1] if i + 1 < len(starts) else len(part)]
        e = PATH_END.search(tok)
        tok = (tok[:e.start()] if e else tok).strip().rstrip("。.")
        cands = [tok] + [tok[:j].rstrip() for j in range(len(tok) - 1, 2, -1) if tok[j] == " "]
        out.append((tok, next((Path(c) for c in cands if Path(c).exists()), None)))
    return out


def _newest(p):
    """(last change, what changed): a file, or a folder and the files right in it (adding or editing a file there)."""
    try:
        ts = [(p.stat().st_mtime, p)]
        if p.is_dir():
            ts += [(c.stat().st_mtime, c) for c in p.iterdir() if c.is_file()]
        return max(ts)
    except OSError:
        return (0.0, p)


def _hm(t):
    return datetime.datetime.fromtimestamp(t).strftime("%m-%d %H:%M")


def unchecked(text, touched=None, me=None):
    """Rows of the first to-do table with a files column that ask the user to send, paste, pay or submit and whose check
    does not cover what he sends: no 查核：, a 查核 file missing, or a listed file changed after the newest 查核 file.
    Rows he put on hold are skipped. TOUCHED / ME pick rows as in undated(). ["row head: why", ...]."""
    out, col, topic = [], None, None
    for line in (text or "").splitlines():
        if not line.lstrip().startswith("|"):
            if col is not None:
                break
            continue
        cells = _cells(line)
        if col is None:
            heads = [i for i, c in enumerate(cells) if FILES_HEAD.search(c)]
            if heads:
                col = heads[0]
                topic = next((i for i, c in enumerate(cells) if TOPIC_HEAD.match(c)), None)
            continue
        if set("".join(cells)) <= set("-: ") or len(cells) <= col:
            continue
        head = cells[0]
        mine = me is not None and topic is not None and len(cells) > topic and cells[topic] == me
        if (touched is not None or me is not None) and not (mine or (touched and head[:24] and head[:24] in touched)):
            continue
        if not asks_send(head):
            continue
        name = head.replace("**", "")
        for _ in range(3):  # side notes in brackets (a status, a time; nested too) are not the row's name
            name = re.sub(r"\s*[（(【][^（）()【】]*[）)】]", "", name)
        name = name.strip(" ：:")[:40]
        parts = CHECKED.split(cells[col], maxsplit=1)
        if len(parts) < 2:
            out.append("%s: no 查核：" % name)
            continue
        sent = [p for _, p in _paths(parts[0]) if p]
        same = {str(p.resolve()).lower() for p in sent}
        checks = [(t, p) for t, p in _paths(parts[1]) if not p or str(p.resolve()).lower() not in same]
        gone = [t for t, p in checks if not p]
        if gone or not checks:
            out.append("%s: 查核 file missing: %s" % (name, Path(gone[0]).name if gone else "(no path after 查核：)"))
            continue
        last = max(_newest(p)[0] for _, p in checks)
        newer = sorted((x for x in map(_newest, sent) if x[0] > last + SLACK), reverse=True)
        if newer:
            t, f = newer[0]
            where = f.name if f in sent else "%s/%s" % (f.parent.name, f.name)
            out.append("%s: %s changed %s, after the newest 查核 (%s)" % (name, where, _hm(t), _hm(last)))
    return out


CHECK_NOTE = ("[todo_checked] In the user's to-do list these rows ask him to send, paste, pay or submit, and their 查核 "
              "does not cover what he would send: {rows}. Do not tell him to do them yet: have the topic check the current "
              "files and put the record's path after 查核： in that row first (seen: the user was told to send, then told to wait; "
              "told to pay before what he sends was checked).")


def check_note(text, touched=None, me=None, who=""):
    """todo_checked: the note for rows unchecked() names, or "" (modes.todo_checked: off, log, warn = default)."""
    m = mode("todo_checked", "warn")
    if m == "off":
        return ""
    rows = unchecked(text, touched, me)
    if not rows:
        return ""
    log("todo_checked", "%s: %s: %s" % (m, who or me, " | ".join(rows)[:400]))
    more = " (and %d more row(s))" % (len(rows) - 5) if len(rows) > 5 else ""
    return CHECK_NOTE.format(rows="; ".join(rows[:5]) + more) if m in ("warn", "block") else ""


def todo_check(what, inp, cwd):
    """After a to-do write: check_note for the rows it touched (or this topic's rows)."""
    if not (what or "").startswith("todo"):
        return ""
    me = topic_of(cwd)
    try:
        if me is None and Path(cwd).resolve() == (home() / "entry").resolve():
            me = "entry"
        target = Path(str(inp.get("file_path"))) if inp.get("file_path") else todo_file()
        text = target.read_text(encoding="utf-8")
    except Exception:
        return ""
    return check_note(text, json.dumps(inp, ensure_ascii=False), me, me)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--replay":
        replay(sys.argv[2:])
        return
    if len(sys.argv) >= 3 and sys.argv[1] in ("--dates", "--checked"):
        for r in (undated if sys.argv[1] == "--dates" else unchecked)(Path(sys.argv[2]).read_text(encoding="utf-8")):
            print(r)
        return
    data = read_input()
    cwd = data.get("cwd") or os.getcwd()
    event = data.get("hook_event_name") or ""
    path = data.get("transcript_path") or ""
    m = mode("report_notice", "warn")
    if event == "PostToolUse":
        name, inp = str(data.get("tool_name") or ""), data.get("tool_input") or {}
        changed = changed_by(path, data.get("tool_use_id"), str(inp.get("command") or ""), cwd) if name in SHELL_TOOLS else None
        what = classify(name, inp, {}, changed)
        dated = "\n".join(x for x in (due_note(what, inp, cwd), todo_check(what, inp, cwd)) if x)
        if m == "off" or not topic_of(cwd) or not what or not path:
            if dated:
                add_context("PostToolUse", dated)
            return
        urls, notes = {}, Notes()  # only now read the transcript: tab addresses, and was a note given already
        for kind, ts, _ in steps(tail(path), urls, skip_id=data.get("tool_use_id")):
            notes.see(kind, ts)
            if kind == "step":
                notes.note(_secs(ts))
        if what.startswith("browser"):
            sub_urls(path, data.get("agent_id"), urls)
            what = classify(name, inp, urls)  # an AI chat site: the AI's own consult
            if not what:
                return
        give = notes.note(time.time())
        log("report_notice", "%s: step%s: %s: %s [tid=%s]" % (m, "" if give else " (noted already)", path, what[:200],
                                                               data.get("tool_use_id") or "-"))
        text = [NOTE.format(what=what, entry=SHOWN)] if m in ("warn", "block") and give else []
        if dated:
            text.append(dated)
        if text:
            add_context("PostToolUse", "\n".join(text))  # one JSON answer per hook run
    elif event == "Stop":
        if m == "off" or not topic_of(cwd):
            return
        if data.get("stop_hook_active") or not path:
            return
        left = untold(tail(path), todo_ids(path))
        if not left:
            return
        hard = blocking(left, topic_of(cwd))
        log("report_notice", "%s: stop: %s: %s" % (m if hard else "warn", path, " | ".join(left)[:300]))
        if m == "block" and hard:
            emit({"decision": "block", "reason": ASKED + ": " + "; ".join(hard[:5]) + ". Send \"%s\" one line now (what changed, the evidence), then "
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
