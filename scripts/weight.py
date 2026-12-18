#!/usr/bin/env python3
"""What a session carries before the user has typed anything, and what every step costs.

    python scripts/weight.py                 the kit as shipped (templates, hooks/hooks.json)
    python scripts/weight.py --home ~/.sbk   a live install: every session kind, every hook, 30 days of logs
    ... --check                              exit 1 when a budget is passed (the self-test and the review use this)
    ... --json                               the same numbers as JSON

Why this file exists: rules and checks are added one at a time, each for a good reason, and nothing ever
weighs the pile. A session that starts with tens of thousands of tokens of rules, and starts several
programs around every command, does worse work whatever the model, and a cheaper model sooner. So the
pile has a number and a budget, and the rule for the one who maintains it is: over budget, nothing new
goes in until something comes out.

Three things are measured.
  1. Text every session of a kind reads at its start: the global rules, the notes folder's rules, the
     session's own CLAUDE.md, the sorted preferences, its task.md. Tokens are an estimate (ASCII
     characters / 4, other characters x 1.1): good enough to compare and to hold against a budget.
  2. Programs started per event: one user message, one shell command (before + after), one reply end.
  3. With --home: each hook's log lines in the last 30 days. A check that has not written a line in 30
     days is doing nothing a session would miss; one that writes all day is worth a replay to see how
     often it was right.
It also counts the rule lines that tell a story (a date, a quoted remark): those belong in the log,
not in text every session reads; a rule says what to do and why, in the present tense.

Budgets (config.json "weight_budget" overrides any of them):
  session_tokens 8000    rules + preferences one session kind reads at its start
  task_tokens    3000    its task.md (state read at start; older lines belong in task-archive.md)
  per_message    1       programs started by one user message
  per_command    2       programs started around one shell command
  per_reply      1       programs started when a reply ends
  story_lines    0       rule lines carrying a date or a quoted remark
Standard library only; reads, never writes.
"""
import datetime
import json
import os
import re
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
BUDGET = {"session_tokens": 8000, "task_tokens": 3000, "per_message": 1, "per_command": 2, "per_reply": 1,
          "story_lines": 0}
STORY = re.compile(r"\b20\d\d-\d\d-\d\d\b|\b\d{1,2}-\d{1,2} \d{1,2}:\d\d|(?<![\w/.-])1?\d-[0-3]?\d(?![\w/.-])\s*[:(：（]|「[^」]{6,}」")
RULE_LINE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\S")


def tokens(text):
    plain = sum(1 for c in text if ord(c) < 128)
    return int(round(plain / 4.0 + (len(text) - plain) * 1.1))


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        return None


def with_imports(path, seen=None):
    """A rules file plus the files its `@path` lines pull in (Claude Code loads those too)."""
    seen = seen if seen is not None else set()
    path = Path(path)
    text = read(path)
    if text is None or str(path) in seen:
        return []
    seen.add(str(path))
    out = [(path, text)]
    for m in re.finditer(r"^@(\S+)\s*$", text, re.M):
        target = Path(os.path.expanduser(m.group(1)))
        out += with_imports(target if target.is_absolute() else path.parent / target, seen)
    return out


def measure(label, files, task=None):
    rows, total, stories, rules = [], 0, [], 0
    for path, text in files:
        t = tokens(text)
        total += t
        fm = re.match(r"\A---\n.*?\n---\n", text, re.S)  # counted: whether a rules file's front matter is loaded is not documented
        rows.append({"file": str(path), "tokens": t, "lines": text.count("\n") + 1,
                     "front_matter_tokens": tokens(fm.group(0)) if fm else 0})
        for n, line in enumerate(text.splitlines(), 1):
            if RULE_LINE.match(line):
                rules += 1
                if STORY.search(line):
                    stories.append("%s:%d" % (Path(path).name, n))
    task_tokens = tokens(task[1]) if task else 0
    return {"session": label, "tokens": total, "task_tokens": task_tokens, "task": str(task[0]) if task else "",
            "rule_lines": rules, "story_lines": stories, "files": rows}


def sessions_kit():
    t = KIT / "templates"
    base = [t / "CLAUDE.md", t / "AGENTS.md"]
    prefs = t / "和AI協作.md"
    kinds = [("basic (one conversation)", []), ("entry", [t / "entry-CLAUDE.md"]),
             ("topic", [t / "manager-CLAUDE.md"]), ("maintenance", [t / "maintenance-CLAUDE.md"])]
    out = []
    for label, own in kinds:
        files = [(p, read(p) or "") for p in base + own + [prefs]]
        out.append(measure(label, files, (t / "task.md", read(t / "task.md") or "")))
    return out


def sessions_home(home, claude_dir):
    cfg = {}
    try:
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    names = cfg.get("names") or {}
    vault = Path(cfg["vault"]) if cfg.get("vault") else None
    shared = with_imports(claude_dir / "CLAUDE.md")
    if vault:
        seen = set()
        shared += with_imports(vault / "CLAUDE.md", seen) + with_imports(vault / "AGENTS.md", seen)
        note = vault / names.get("sys_dir", "00-09 系統與索引") / names.get("ai_dir", "03 和 AI 協作") / \
            names.get("ai_note", "03-01 和 AI 協作.md")
        text = read(note)
        if text is not None:  # only the sorted preferences are put into a session, not the log below them
            head = re.split(r"^## .*(?:紀錄|記錄|Log|log)\b.*$", text, maxsplit=1, flags=re.M)[0]
            shared.append((note, head))
    folders = [("entry", home / "entry")] + sorted(
        (("topic " + p.name) if p.name != "maintenance" else "maintenance", p)
        for p in (home / "managers").glob("*") if p.is_dir()) if (home / "managers").is_dir() or (home / "entry").is_dir() \
        else []
    if not folders:
        return [measure("basic (one conversation)", shared, _task(home))]
    out = []
    for label, d in folders:
        if not d.is_dir():
            continue
        own = with_imports(d / "CLAUDE.md") + with_imports(d / "CLAUDE.local.md")
        out.append(measure(label, shared + own, _task(d)))
    return out


def _task(folder):
    text = read(folder / "task.md")
    return (folder / "task.md", text) if text is not None else None


def hook_files(home, claude_dir, extra):
    if home is None:
        return [KIT / "hooks" / "hooks.json"] + extra
    found = [claude_dir / "settings.json", claude_dir / "settings.local.json"] + sorted((home / "hooks").glob("*.json"))
    found += sorted(home.glob("*/.claude/settings*.json")) + sorted(home.glob("managers/*/.claude/settings*.json"))
    found += sorted((claude_dir / "plugins").glob("**/hooks/hooks.json")) if (claude_dir / "plugins").is_dir() else []
    return [p for p in found if p.exists()] + extra


def hooks(files):
    """Programs started per event, and the names of the hook scripts behind them."""
    per = {"SessionStart": 0, "UserPromptSubmit": 0, "Stop": 0, "pre_shell": 0, "post_shell": 0}
    scripts, seen = set(), set()
    for f in files:
        try:
            block = json.loads(Path(f).read_text(encoding="utf-8-sig")).get("hooks") or {}
        except Exception:
            continue
        for event, groups in block.items():
            for g in groups if isinstance(groups, list) else []:
                matcher = g.get("matcher") or ""
                for h in g.get("hooks") or []:
                    cmd = " ".join([h.get("command") or ""] + [str(x) for x in (h.get("args") or [])]).strip()
                    key = (event, matcher, re.sub(r'"[^"]*[/\\]', '"', cmd))  # the same hook registered in two files counts once
                    if not cmd or key in seen:
                        continue
                    seen.add(key)
                    scripts.update(m for m in re.findall(r"([\w.-]+)\.(?:py|ps1|sh|js|cmd|bat)\b", cmd)
                                   if m not in ("run", "dispatch"))
                    try:
                        shell = (not matcher) or matcher == "*" or bool(re.search(matcher, "Bash"))
                    except re.error:
                        shell = "Bash" in matcher
                    if event == "PreToolUse" and shell:
                        per["pre_shell"] += 1
                    elif event == "PostToolUse" and shell:
                        per["post_shell"] += 1
                    elif event == "SessionStart":
                        per[event] = max(per[event], len(g.get("hooks") or []))
                    elif event in per:
                        per[event] += 1
    return per, sorted(scripts)


def log_counts(home, names, days=30, now=None):
    now = now or datetime.datetime.now()
    since = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    out = []
    logs = home / "logs"
    known = {p.stem for p in logs.glob("*.log")} if logs.is_dir() else set()
    for name in sorted(set(names) | known):
        n, last = 0, ""
        try:
            with open(logs / (name + ".log"), encoding="utf-8", errors="replace") as f:
                for line in f:
                    stamp = line[:19]
                    if re.match(r"\d{4}-\d\d-\d\dT", stamp):
                        last = max(last, stamp)
                        n += stamp >= since
        except OSError:
            pass
        out.append({"hook": name, "lines_%dd" % days: n, "last": last[:10], "registered": name in names})
    return out


def report(home=None, claude_dir=None, extra_hooks=(), now=None):
    budget = dict(BUDGET)
    if home is not None:
        try:
            budget.update({k: int(v) for k, v in (json.loads((home / "config.json").read_text(encoding="utf-8"))
                                                  .get("weight_budget") or {}).items() if k in BUDGET})
        except Exception:
            pass
    sessions = sessions_kit() if home is None else sessions_home(home, claude_dir)
    per, scripts = hooks(hook_files(home, claude_dir, list(extra_hooks)))
    costs = {"per_message": per["UserPromptSubmit"], "per_command": per["pre_shell"] + per["post_shell"],
             "per_reply": per["Stop"], "at_session_start": per["SessionStart"]}
    over = []
    for s in sessions:
        if s["tokens"] > budget["session_tokens"]:
            over.append("%s reads %d tokens of rules at its start (budget %d)" % (s["session"], s["tokens"], budget["session_tokens"]))
        if s["task_tokens"] > budget["task_tokens"]:
            over.append("%s: task.md is %d tokens (budget %d)" % (s["session"], s["task_tokens"], budget["task_tokens"]))
    stories = sorted({x for s in sessions for x in s["story_lines"]})
    if len(stories) > budget["story_lines"]:
        over.append("%d rule lines carry a date or a quoted remark (budget %d): %s"
                    % (len(stories), budget["story_lines"], ", ".join(stories[:8]) + (" ..." if len(stories) > 8 else "")))
    for key in ("per_message", "per_command", "per_reply"):
        if costs[key] > budget[key]:
            over.append("%s: %d programs started (budget %d)" % (key, costs[key], budget[key]))
    return {"budget": budget, "sessions": sessions, "programs": costs, "hook_scripts": scripts,
            "logs": log_counts(home, scripts, now=now) if home is not None else [], "over": over}


def show(r):
    print("Text read at the start of a session (tokens, estimated)")
    for s in sorted(r["sessions"], key=lambda s: -s["tokens"]):
        print("  %-28s rules %6d   task.md %6d   rule lines %4d   story lines %3d"
              % (s["session"][:28], s["tokens"], s["task_tokens"], s["rule_lines"], len(s["story_lines"])))
    files = {}
    for s in r["sessions"]:
        for f in s["files"]:
            files[f["file"]] = (f["tokens"], f.get("front_matter_tokens", 0))
    print("\nBy file")
    for f, (t, fm) in sorted(files.items(), key=lambda x: -x[1][0]):
        print("  %6d  %s%s" % (t, f, "  (%d of them in the front matter block at its top)" % fm if fm > 200 else ""))
    c = r["programs"]
    print("\nPrograms started: per user message %d, per shell command %d, per reply end %d, at session start %d  (%d hook scripts)"
          % (c["per_message"], c["per_command"], c["per_reply"], c["at_session_start"], len(r["hook_scripts"])))
    if r["logs"]:
        print("\nHook logs, last 30 days (0 lines: nothing a session would miss; many lines: replay it and count how often it was right)")
        for row in sorted(r["logs"], key=lambda x: -x["lines_30d"]):
            print("  %6d  %-24s last %s%s" % (row["lines_30d"], row["hook"], row["last"] or "never",
                                             "" if row["registered"] else "  (log only: not registered now)"))
    print("\nBudget: " + ", ".join("%s %d" % kv for kv in sorted(r["budget"].items())))
    if r["over"]:
        print("OVER BUDGET (take something out before anything new goes in):")
        for line in r["over"]:
            print("  - " + line)
    else:
        print("Within budget.")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    home = claude_dir = None
    extra = []
    while "--hooks" in argv:
        i = argv.index("--hooks")
        extra.append(Path(argv[i + 1]))
        del argv[i:i + 2]
    if "--home" in argv:
        home = Path(os.path.expanduser(argv[argv.index("--home") + 1]))
    if "--claude-dir" in argv:
        claude_dir = Path(os.path.expanduser(argv[argv.index("--claude-dir") + 1]))
    if home is not None and claude_dir is None:
        claude_dir = Path.home() / ".claude"
    r = report(home, claude_dir, extra)
    if "--json" in argv:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        show(r)
    return 1 if ("--check" in argv and r["over"]) else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main())
