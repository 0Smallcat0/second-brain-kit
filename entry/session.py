#!/usr/bin/env python3
"""Live routing (Full plan): get work into the session that owns it, now.

    session.py check                        can this computer route live? prints "routing: live" or "routing: inbox"
    session.py list                         the kit's sessions: running now (name, id, status), then stopped ones
                                            that can be resumed
    session.py names [--dry-run]            every kit conversation in the session list gets the name routes.md
                                            ("## Names in the session list") shows for its folder, in the local
                                            list and in the cloud list the Claude app and claude.ai/code show
    session.py cloud [--dry-run]            the cloud list only: one row per topic with its name; older rows of a
                                            topic (left by a resume, a renewal or `claude rm`) are archived
    session.py models [--dry-run]           every topic's kept conversation gets the model and effort config.json
                                            "session_models" gives it: a stopped one in its respawn flags, an idle
                                            one is stopped (it continues on the new model when work arrives), a
                                            busy one is listed and changed at its next resume or renewal
    session.py retire [--dry-run]           a topic whose work is over leaves the session list (transcript and
                                            folder kept): its end date in routes.md ("## When a topic ends") has
                                            passed and it has no open tracker item, inbox line, alarm still to
                                            come or owner-todo row; its routes.md row moves to "## Retired"
    session.py open NAME ["first message"]  start NAME in the background in its folder (respects max_sessions);
                                            if NAME has an earlier conversation that stopped, continue that one
    session.py push NAME "text"             put a short message into NAME; a failed entry push queues the report and exits 1
    session.py deliver NAME "text" [--ledger L0003] [--scheduled]
                                            a topic gets an inbox line first; then push to NAME if running, else continue its
                                            stopped conversation, else open a new one;
                                            --ledger ALARM: a fact or note that is not work (inbox
                                            line only for a topic; an undelivered entry note becomes an open tracker item)
    session.py deliver NAME --file PATH     the same, the text read from a UTF-8 file (for scripts: quotes and
                                            line breaks do not survive every command line)
    session.py stop NAME                    stop NAME; its conversation is kept, its state is its task.md
    session.py hot [NAME [HOURS]]           NAME is urgent for HOURS (default 6; 0 clears): a deadline today or
                                            the user in the middle of something there. Over the cap it gets a
                                            place first, is never stopped for a topic that is not hot, may go
                                            one over the cap, and while it waits no other topic takes the last
                                            place. Without NAME: list. config.json "session_priority" (a list
                                            of names, most important first) orders the rest.
    session.py trust                        mark the kit folder as trusted, so background sessions can start there

How it works. A session is Claude Code started in <SBK_HOME>/managers/<NAME>/ (the entry: <SBK_HOME>/entry/)
and named NAME. Background sessions are `claude --bg` (Claude Code's agent view); a message goes into a
running session through Claude Code's cross-session messaging (ListAgents / SendMessage). The entry is a
Claude session and sends with its own SendMessage tool; a script (the alarm tick) has no such tool, so
`push` asks one tiny `claude -p --model haiku` run to deliver the text, which uses a little quota.
For a topic the inbox line is always written first: if anything after it fails, the work still waits there and the
session sees it when it starts (hooks/inbox_notice.py). Nothing here asks a question.

config.json (<SBK_HOME>): "routing" live|inbox (set by `check` at install), "max_sessions" (sessions other
than the entry running at once), "wake_limits" {"per_day": N, "min_gap_min": M} (only for --scheduled, i.e.
the alarm tick: Claude calls it may start per day, and minutes between two for one session), "vault".
One conversation per topic. Claude Code stops the process of a finished session that nobody is attached
to after about an hour (agent view docs, "The supervisor process"); the conversation stays on disk and the
row stays in `claude agents --json --all` without pid/status. So `running()` lists with --all, and
a topic whose process stopped is continued with `claude --resume <full session id> --bg "<message>"` (same
conversation, same ID when Claude Code can) instead of starting a second empty conversation.
`claude respawn <id>` also restarts a stopped session with its conversation but takes no message, so it is
not used for delivery.

Sessions may run on more than one of the user's accounts (config.json "session_account", see account_for):
the entry stays on the home account, topics go to the other account while it has room. Each row carries its
account and every command about it (stop, rm, resume, the courier, the cloud list) runs on that account.

A session can be given its model and effort (config.json "session_models", see model_args), its
permission mode ("permission_modes", see permission_mode), and the kit's hooks without installing them
for every conversation ("session_hooks", see settings_arg).

Each role has its own tool allowlist (config.json "allowed_tools": {"entry": ..., "topic": ..., "maintenance":
...}; the defaults are below). A tool call outside it is refused without a prompt (dontAsk), which a
session must report to the entry in the same turn with the exact command.

Tests: SBK_SESSION_DRYRUN=1 prints the claude commands instead of running them; SBK_AGENTS_JSON=<file>
is read instead of `claude agents --json --all`.
"""
import contextlib
import datetime
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import send  # noqa: E402

MIN_VERSION = (2, 1, 234) if os.name == "nt" else (2, 1, 224)  # cross-session messaging, official docs
TOOLS = ("Read,Grep,Glob,Edit,Write,Bash(python:*),Bash(python3:*),Bash(py:*),"
         "PowerShell(python:*),PowerShell(python3:*),PowerShell(py:*),ToolSearch,ListAgents,SendMessage")
# a topic or maintenance session also searches the web, loads skills, hands work to a subagent and commits
# the notes it changed (git push stays refused: vault_guard asks, dontAsk turns that into a refusal)
_GIT = "Bash(git:*),PowerShell(git:*)"
TOOLS_BY_ROLE = {"entry": TOOLS,
                 "topic": TOOLS + ",WebSearch,WebFetch,Skill,Agent," + _GIT,
                 "maintenance": TOOLS + ",WebSearch,WebFetch,Skill,Agent," + _GIT}
# the courier (claude -p) only carries a message; hooks off for that run (hooks page: "turn hooks off
# for that run with --settings '{"disableAllHooks": true}'")
COURIER_SETTINGS = "{\"disableAllHooks\":true}"
# The courier needs three tools only. Without these flags each run loaded every MCP server, the skill list
# and all built-in tools: 44k tokens at start; with them 15k, and it still delivers (measured 11-27, ~40 runs
# in 3 hours). CLAUDE.md is still read (--bare would skip it but refuses the account login).
COURIER_TRIM = ["--strict-mcp-config", "--disable-slash-commands", "--tools", "ToolSearch,SendMessage,ListAgents",
                "--exclude-dynamic-system-prompt-sections"]
# dontAsk: a tool call outside TOOLS is refused instead of asked, so a background session never
# waits at a permission prompt nobody can see (seen in a clean test on Windows with acceptEdits).
INBOUND = '{"crossSessionInbound":"accept"}'


def cfg():
    try:
        return json.loads((send.home() / "config.json").read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def dry():
    return os.environ.get("SBK_SESSION_DRYRUN") == "1"


def exe():
    """The claude command: the absolute path `check` saved in config.json (a cron job or the Windows task
    has a minimal PATH and cannot find it), else the one on PATH."""
    saved = cfg().get("claude_path")
    if saved and Path(saved).exists():
        return saved
    return shutil.which("claude")


def role_of(name):
    return "entry" if name == "entry" else "maintenance" if name == "maintenance" else "topic"


def tools_for(name):
    """The allowlist of one role: config.json allowed_tools.<role> if set, else the default, plus the Python
    command setup found (python_cmd) when it is not one of the usual three."""
    given = (cfg().get("allowed_tools") or {}).get(role_of(name))
    base = given if isinstance(given, str) and given.strip() else TOOLS_BY_ROLE[role_of(name)]
    py = (cfg().get("python_cmd") or "").strip()
    if py and py.split()[0] not in ("python", "python3", "py"):
        exe_ = py.split()[0].replace("\\", "/")
        base += ",Bash(%s:*),PowerShell(%s:*)" % (exe_, exe_)
    return base


PERMISSION_MODES = ("default", "acceptEdits", "dontAsk", "bypassPermissions", "plan", "auto")


def permission_mode(name):
    """The permission mode of one session: config.json "permission_modes": {"<session name>" or "<role>":
    "<mode>"}, else dontAsk (a background session nobody watches must never wait at a prompt; a tool call
    outside its list, or one a guard hook asks about, is refused and reported to the entry). An entry the
    user sits in front of can be given a mode in which the prompts appear."""
    table = cfg().get("permission_modes")
    pick = None
    if isinstance(table, dict):
        pick = table.get(name) or table.get(role_of(name))
    return pick if pick in PERMISSION_MODES else "dontAsk"


def settings_arg(name=None):
    """The --settings value of a kit session. Default: only "accept messages from the user's other
    sessions". With config.json "session_hooks" (true = the kit's own hook set,
    templates/settings.hooks.example.json, which setup copies next to the hook files in <SBK_HOME>/hooks;
    or the path of a settings file of the user's), that file's
    content is given to the sessions the kit starts and to no other conversation. This is for a computer
    whose settings.json already carries hooks: installing the plugin there would put the kit's hooks on
    every conversation, next to the ones already running. "__KIT__" in the file becomes the kit's hooks
    folder. The merged file is written to <SBK_HOME>/state/session-settings.json at each start."""
    which = cfg().get("session_hooks")
    gd = gate_dir(name)
    if not which:
        return json.dumps({"crossSessionInbound": "accept", "env": {"PYTHONPATH": str(gd)}}) if gd else INBOUND
    up = Path(__file__).resolve().parent.parent  # the kit (entry/ next to hooks/) or SBK_HOME (bin/ next to hooks/)
    name = "settings.hooks.example.json"
    src = Path(str(which))
    if which is True:
        src = next((p for p in (up / "templates" / name, up / "hooks" / name) if p.exists()), up / "hooks" / name)
    try:
        data = json.loads(src.read_text(encoding="utf-8").replace("__KIT__", (up / "hooks").as_posix()))
        data.pop("_comment", None)
        data["crossSessionInbound"] = "accept"
        # skip_hooks through the settings: a session started with --bg runs under the background service,
        # which does not take the environment of the command that asked for it (seen 11-26: PYTHONPATH empty
        # in every kit session, so the older hooks ran there too); a settings "env" reaches its hooks
        if gd:
            data.setdefault("env", {})["PYTHONPATH"] = str(gd)
        out = send.home() / "state" / ("session-settings.json" if not gd or gd.name == "gate"
                                       else "session-settings-%s.json" % gd.name)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        return str(out)
    except Exception as e:
        print("session_hooks: cannot use %s (%r); the session starts without them" % (src, e))
        return INBOUND


def pid_alive(pid):
    """Is that process still running? (os.kill(pid, 0) must not be used on Windows: it ends the process.)"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def workers_file():
    return send.home() / "state" / "workers.json"


def worker_done(log):
    """Has that worker finished? A `claude -p` run ends its stream-json log with a record of type "result".
    One written while a background task still runs is not the end (the run goes on when the task reports
    back), so the result must be the last record and the last list of background tasks must be empty. The PID
    alone cannot tell: a process that lingers after finishing, or a later program given the same number,
    reads as alive, and the next day's run of the row was skipped for it."""
    last, background = "", ""
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    last = line
                    if '"background_tasks_changed"' in line:
                        background = line
        if json.loads(last).get("type") != "result":
            return False
    except (OSError, TypeError, ValueError, AttributeError):
        return False
    try:
        return not (background and json.loads(background).get("tasks"))
    except (ValueError, AttributeError):
        return True


def _epoch(iso):
    try:
        return datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _pct(window):
    """Percent used of one window of the usage answer, or None; 0 once its reset time has passed (an answer
    kept from before the reset)."""
    if not isinstance(window, dict) or window.get("utilization") is None:
        return None
    return 0.0 if 0 < _epoch(window.get("resets_at")) <= time.time() else float(window["utilization"])


def _used(data, now):
    pct = _pct(data["seven_day"])
    five = _pct(data.get("five_hour")) if now else None
    return pct if five is None else max(pct, five)  # a Pro account's 5-hour window runs out long before its week


def usage_data(cfg_dir):
    """The usage answer of the account logged in at config folder CFG_DIR, or None. Same endpoint and cache
    files (180 s) as usage_warn. A read that fails gives the last good answer up to 6 h old: the endpoint answers
    429 when asked often and 401 once the account's token ran out, and "unknown" counts as room."""
    import hashlib
    import urllib.request
    d = Path(cfg_dir)
    cache = send.home() / "state" / ("usage_" + hashlib.md5(str(d).encode("utf-8")).hexdigest()[:8] + ".json")
    old, age = None, 0
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        old, age = c["data"], time.time() - c.get("t", 0)
        if age < 180:
            return old
    except Exception:
        pass
    if dry():
        return None
    try:
        tok = json.loads((d / ".credentials.json").read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"]
        req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
            "Authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20", "User-Agent": "claude-code"})
        data = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
        data["seven_day"]["utilization"]
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"t": time.time(), "data": data}), encoding="utf-8")
        return data
    except Exception:
        return old if age < 6 * 3600 else None


def plan_used(cfg_dir, now=False):
    """Percent of the 7-day plan limit used by the account logged in at config folder CFG_DIR, or None when
    it cannot be read (no network, an API key login). now=True: the higher of that and the 5-hour window
    (for a run that needs room now)."""
    try:
        return _used(usage_data(cfg_dir), now)
    except Exception:
        return None


def week_reset(cfg_dir):
    """When that account's week resets next (epoch seconds), or infinity when unknown."""
    try:
        at = _epoch(usage_data(cfg_dir)["seven_day"]["resets_at"])
    except Exception:
        at = 0.0
    return at if at > time.time() else float("inf")


def five_reset(cfg_dir):
    """When that account's 5-hour window resets next (epoch seconds), or 0 when unknown or already past."""
    try:
        at = _epoch(usage_data(cfg_dir)["five_hour"]["resets_at"])
    except Exception:
        at = 0.0
    return at if at > time.time() else 0.0


def _spent_file():
    return send.home() / "state" / "account_spent.json"


def _spent_all():
    try:
        d = json.loads(_spent_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def spent(cfg_dir):
    """A conversation on this account was refused for its plan limit and the limit has not reset yet."""
    try:
        return float(_spent_all().get(str(Path(cfg_dir)), 0)) > time.time()
    except (TypeError, ValueError):
        return False


def mark_spent(cfg_dir, until):
    """Start nothing on this account before UNTIL (epoch), whatever the cached reading still shows."""
    d = _spent_all()
    d[str(Path(cfg_dir))] = until
    _spent_file().parent.mkdir(parents=True, exist_ok=True)
    _spent_file().write_text(json.dumps(d, indent=1), encoding="utf-8")


def worker_account(w):
    """Config folder a claude worker runs in: the first of config worker.config_dir (one folder or a list,
    in the order the user wants them spent; "order": "reset" = the one whose week resets first) that is logged
    in and under worker.max_used percent (default 95) of its weekly limit and of its 5-hour window; None = this
    account, which is spent last. Usage that cannot be read counts as room."""
    dirs = w.get("config_dir")
    dirs = [dirs] if isinstance(dirs, str) else dirs if isinstance(dirs, list) else []
    try:
        cap = float(w.get("max_used", 95))
    except Exception:
        cap = 95.0
    return pick_account([d for d in dirs if isinstance(d, str) and d.strip()
                         and (Path(d) / ".credentials.json").exists()], cap, w.get("order"))


def pick_account(dirs, cap, order=None):
    """Of the config folders DIRS, the one to use now, or None: under CAP percent of both the week and the
    5-hour window and not just refused for its limit. The first listed one; ORDER "reset": the one whose week
    resets first, because what is left of a week at its reset is lost (a fixed order left the second account
    at 22 percent a day and a half before its reset, 12-10)."""
    room = []
    for i, d in enumerate(dirs):
        pct = plan_used(d, now=True)
        if (pct is None or pct < cap) and not spent(d):
            if order != "reset":
                return d
            room.append((week_reset(d), i, d))
    return min(room)[2] if room else None


def worker(name, row_id, text, now=None, once=False):
    """One-off worker for an alarm row whose text starts with [worker]: gathering that needs no judgement
    (read a mailbox, check a page, compare two files) is done by a fresh `claude -p` run on a cheap model
    instead of waking the topic's long conversation, which rereads its whole history at every wake. The
    worker writes what it found into the topic's task.md and starts the topic session only when something
    needs its judgement. `[worker] [chrome] ...` adds --chrome (the browser extension). config.json
    "worker": {"model": "sonnet", "effort": "medium", "config_dir": ["<folder of another account the user
    owns>", ...], "max_used": 95}: the first listed account with room takes the worker and this one comes
    last (worker_account); config_dir is not used for [chrome] rows (the extension belongs to the account
    signed in to it). It runs in <SBK_HOME>/workers, so the hooks do not take it for the topic session, with the topic's
    tool list and permission mode. Counted in wake_limits like a wake. ONCE (a row set to run one time) is
    not held by the daily limit. Returns a status line, or None when the work has to go the normal way (the
    topic's inbox): no live routing, no claude, or over the limit."""
    c = cfg()
    now = now or datetime.datetime.now().replace(second=0, microsecond=0)
    if (c.get("routing") != "live" or not exe()) and not dry():
        return None
    try:
        st = json.loads(workers_file().read_text(encoding="utf-8"))
    except Exception:
        st = {}
    old = st.get(row_id) or {}
    if pid_alive(old.get("pid")) and not worker_done(old.get("log")):
        return "skipped (the worker this alarm started at %s is still running)" % old.get("started")
    ok, _why, wst = wake_ok("worker:" + row_id, c, now, once)
    if not ok:
        return None
    w = c.get("worker") if isinstance(c.get("worker"), dict) else {}
    m = re.match(r"^\[worker\]\s*(\[chrome\]\s*)?", text, re.I)
    chrome, body = bool(m and m.group(1)), text[m.end():] if m else text
    # `[worker] [codex] ...`: mechanical work (run a script, compare files, copy numbers) goes to another
    # agent's own quota through config worker.codex_cmd, a command list with {brief} {cwd} {log}; without it
    # (or with [chrome]) the row runs on claude as before
    codex = None
    mc = re.match(r"^\[codex\]\s*", body, re.I)
    if mc:
        body = body[mc.end():]
        cmd = w.get("codex_cmd")
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd) and not chrome:
            codex = cmd
    stamp = now.strftime("%Y%m%d-%H%M")
    wdir = send.home() / "workers"
    wdir.mkdir(parents=True, exist_ok=True)
    brief = wdir / ("%s-%s.md" % (row_id, stamp))
    here = Path(__file__).resolve().parent
    py = (c.get("python_cmd") or "python3").strip()
    brief.write_text(
        "[alarm %s] %s\n\n"
        "You are a one-off worker for the topic \"%s\", not that topic's session, and nobody reads your replies.\n"
        "1. Read %s (the topic's rules) and %s (where its work stands).\n"
        "2. Do the work above to the end. When you wait for a page or a job, wait in one call of 60 seconds or "
        "more, not in repeated short ones (each short wait costs a turn).\n"
        "3. Append to that task.md a section headed \"%s worker %s\": what you opened and what you found "
        "(facts, paths, links). A reviewer reads this section without your session: put the output or page text "
        "that shows each claim next to it; \"done\" alone is not evidence.\n"
        "4. Only if something in it needs the topic's judgement or a decision of the user's, run\n"
        "   %s \"%s\" deliver %s \"<one line: what needs deciding and where the result is>\" --ledger ALARM\n"
        "   which starts the topic session for it. If nothing does, do not.\n"
        % (row_id, body, name, folder(name) / "CLAUDE.md", folder(name) / "task.md", row_id, stamp,
           py, here / "session.py", name), encoding="utf-8")
    args = ["-p", "--name", "%s-%s" % (name, row_id), "--permission-mode", permission_mode(name),
            "--settings", settings_arg(name), "--allowedTools", tools_for(name),
            "--output-format", "stream-json", "--verbose", "--add-dir", str(folder(name))]
    for key, default in (("model", "sonnet"), ("effort", "medium")):
        val = w.get(key, default)
        if isinstance(val, str) and re.fullmatch(r"[A-Za-z0-9._\[\]-]+", val.strip()):
            args += ["--" + key, val.strip()]
    if chrome:
        args.append("--chrome")
    if c.get("vault"):
        args += ["--add-dir", c["vault"]]
    prompt = "Read %s in full and carry it out to the end. Work autonomously." % brief
    note_sent("%s-%s" % (name, row_id), prompt)  # the worker's hooks must not take it for the user typing
    args += ["--", prompt]
    other = worker_account(w) if not chrome and not codex else None
    env = account_env(child_env(name), str(other) if other else "")  # "" = home, also from a session on another account
    if other or chrome:  # a token or key in the environment would override that login / disable the extension
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.pop("ANTHROPIC_API_KEY", None)
    log = send.home() / "logs" / ("worker-%s-%s.log" % (row_id, stamp))
    if codex:
        other = None
        cargs = [x.replace("{brief}", str(brief)).replace("{cwd}", str(folder(name))).replace("{log}", str(log))
                 for x in codex]
        if dry():
            print("dry run: " + " ".join(cargs))
            pid = 0
        else:
            log.parent.mkdir(parents=True, exist_ok=True)
            kw = {"start_new_session": True} if os.name != "nt" else {
                "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
            with open(str(log) + ".run", "ab") as f:
                pid = subprocess.Popen(cargs, cwd=str(wdir), stdin=subprocess.DEVNULL, stdout=f,
                                       stderr=subprocess.STDOUT, env=child_env(name), **kw).pid
    elif dry():
        run_claude(args)
        pid = 0
    else:
        log.parent.mkdir(parents=True, exist_ok=True)
        kw = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        with open(str(log), "ab") as f:
            pid = subprocess.Popen([exe()] + args, cwd=str(wdir), stdin=subprocess.DEVNULL, stdout=f,
                                   stderr=subprocess.STDOUT, env=env, **kw).pid
    st[row_id] = {"pid": pid, "started": now.strftime("%Y-%m-%dT%H:%M"), "brief": str(brief), "log": str(log)}
    workers_file().parent.mkdir(parents=True, exist_ok=True)
    workers_file().write_text(json.dumps(st, indent=1), encoding="utf-8")
    count_wake(wst, "worker:" + row_id, now)
    where = " on codex" if codex else " on the account in %s" % other if other else ""
    if not codex and not other and not chrome and w.get("config_dir"):
        where = " on this account (the others are at worker.max_used or not logged in)"
    return "worker started for %s%s (%s)" % (name, where, brief.name)


def _renewed_file():
    return Path(__file__).resolve().parent.parent / "state" / "renewed.json"


def model_args(name, new=False):
    """--model / --effort for one session, from config.json "session_models":
    {"<session name>" or "<role>": {"model": "...", "effort": "..."}} (a name wins over its role: entry,
    topic, maintenance). Nothing set: Claude Code's own default, as before.
    "session_models_renew" (asked 11-28: change the effort when a conversation renews anyway): a table that takes
    effect only when a topic starts a NEW conversation (renewal or first open; new=True); from then on that
    topic stays on it (state/renewed.json), while a resumed old conversation keeps "session_models"."""
    c = cfg()
    table = c.get("session_models")
    nxt = c.get("session_models_renew")
    if isinstance(nxt, dict):
        try:
            done = set(json.loads(_renewed_file().read_text(encoding="utf-8")))
        except Exception:
            done = set()
        if new and name not in done and not dry():
            try:
                _renewed_file().parent.mkdir(parents=True, exist_ok=True)
                _renewed_file().write_text(json.dumps(sorted(done | {name})), encoding="utf-8")
            except Exception:
                pass
        if new or name in done:
            table = nxt
    if not isinstance(table, dict):
        return []
    pick = table.get(name) if isinstance(table.get(name), dict) else table.get(role_of(name))
    out = []
    for key in ("model", "effort"):
        val = pick.get(key) if isinstance(pick, dict) else None
        if isinstance(val, str) and re.fullmatch(r"[A-Za-z0-9._\[\]-]+", val.strip()):
            out += ["--" + key, val.strip()]
    return out


GATE = """# Written by second-brain-kit (entry/session.py, config.json "skip_hooks"). Python imports a module named
# sitecustomize at start. This folder is on PYTHONPATH only in sessions the kit started, so only there:
# a script under one of the folders in UNDER (the user's older hooks) ends at once, exit 0 and no output,
# which Claude Code reads as "this hook did nothing". Every other Python program runs as usual.
import os
import sys

UNDER = %s
KEEP = %s
try:
    _me = os.path.realpath(sys.argv[0]).replace("\\\\", "/").lower() if sys.argv and sys.argv[0] else ""
except Exception:
    _me = ""
if _me and os.path.basename(_me) not in KEEP and any(_me.startswith(u) for u in UNDER):
    _log = os.environ.get("SBK_GATE_LOG")
    if _log:
        try:
            with open(_log, "a") as _f:
                _f.write(os.path.basename(_me) + "\\n")
        except Exception:
            pass
    os._exit(0)
"""


def gate(env, name=None):
    """config.json "skip_hooks": {"under": ["<folder of the user's older hooks>"], "keep": ["name.py"]}: for a
    computer whose settings.json already runs hooks of the user's own on every conversation. The kit's
    sessions bring their own hooks (session_hooks), and running both sets doubles every check. Nothing in
    settings.json and none of those hooks is edited, and conversations the kit did not start are not
    touched: the sessions the kit starts get a folder on PYTHONPATH whose sitecustomize.py ends a Python
    hook under one of those folders before it does anything. "keep" names hooks that stay on;
    "keep_for": {"topic": ["cap.py"], "<session name>": [...]} keeps a hook on for one role or one session
    only (a limit that should hold the topic sessions but not the entry the user talks to). Works for
    hooks started as `python <script>` (not with -I, -E or -S; not for hooks that are not Python). If the
    user's Python already has a sitecustomize of its own, that one is not loaded in these sessions."""
    d = gate_dir(name)
    if d:
        env["PYTHONPATH"] = os.pathsep.join([str(d)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    return env


def gate_dir(name=None):
    """The folder with the sitecustomize.py of gate() for session NAME (written here), or None when
    skip_hooks is not set up."""
    g = cfg().get("skip_hooks")
    under = [str(Path(u).resolve()).replace("\\", "/").lower().rstrip("/") + "/"
             for u in (g.get("under") or [])] if isinstance(g, dict) else []
    if not under:
        return None
    keep = [str(k).lower() for k in (g.get("keep") or [])]
    d = send.home() / "state" / "gate"
    extra = g.get("keep_for") if isinstance(g.get("keep_for"), dict) else {}
    key = name if name in extra else role_of(name) if name and role_of(name) in extra else None
    if key and re.fullmatch(r"[A-Za-z0-9_-]+", key):  # its own folder: sessions of other roles keep their own list
        keep = sorted(set(keep + [str(k).lower() for k in (extra.get(key) or [])]))
        d = d / key
    try:
        d.mkdir(parents=True, exist_ok=True)
        text = GATE % (json.dumps(under), json.dumps(keep))
        f = d / "sitecustomize.py"
        if not f.exists() or f.read_text(encoding="utf-8") != text:
            f.write_text(text, encoding="utf-8")
        return d
    except Exception as e:
        print("skip_hooks: not set up (%r); the older hooks will run in this session" % (e,))
        return None


def child_env(name=None):
    """The environment for claude (NAME: the session being started, for skip_hooks keep_for): a session started from cron or the Windows task inherits a minimal PATH
    (agent view docs: a background session runs with the PATH of the shell it was dispatched from), so put
    the folders of claude and of this Python, and the usual install folders, in front."""
    env = dict(os.environ)
    extra = []
    if exe():
        extra.append(str(Path(exe()).parent))
    extra.append(str(Path(sys.executable).parent))
    py = (cfg().get("python_cmd") or "").split()
    found = shutil.which(py[0]) if py else None
    if found:
        extra.append(str(Path(found).parent))
    for d in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")):
        if Path(d).is_dir():
            extra.append(d)
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return gate(env, name)


# Sessions on more than one account (config.json "session_account": {"config_dir": ["<config folder of another
# account the user owns>", ...], "max_used": 90, "home": ["entry"]}). Each account runs its own background
# service: `claude agents`, stop, rm, resume and the courier's SendMessage only reach sessions of the account
# whose CLAUDE_CONFIG_DIR they run with (measured 12-01, L1043). So every row carries its account ("" = home,
# the account the kit runs on) and every command about a row runs with that account's folder. New starts go to
# the first listed account under max_used percent of its weekly limit, else home; the names in "home" (the
# entry the user talks to in his app) always start at home. An idle session on the wrong account moves (stop +
# resume there) when work next arrives for it, so a move never cuts a turn and costs no extra one.

def _home_cfg():
    """Config folder of the home account ("" = Claude Code's default). A session started on another account
    carries SBK_HOME_CONFIG_DIR, so session.py run inside it still knows home (its CLAUDE_CONFIG_DIR is the other);
    session_account "home_dir" says it for a run started elsewhere (a worker another script put on that account)."""
    if "SBK_HOME_CONFIG_DIR" in os.environ:
        return os.environ["SBK_HOME_CONFIG_DIR"]
    sa = _sa()
    if isinstance(sa.get("home_dir"), str):
        return sa["home_dir"]
    return os.environ.get("CLAUDE_CONFIG_DIR", "")


def account_dir(acct=""):
    return Path(acct or _home_cfg() or Path.home() / ".claude")


def account_env(env, acct=""):
    """ENV made to run claude on account ACCT ("" = home)."""
    home = _home_cfg()
    env["SBK_HOME_CONFIG_DIR"] = home
    target = acct or home
    if target:
        env["CLAUDE_CONFIG_DIR"] = target
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    if acct:  # a token or key in the environment would override that folder's own login
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.pop("ANTHROPIC_API_KEY", None)
    return env


def _sa():
    s = cfg().get("session_account")
    return s if isinstance(s, dict) else {}


def _real(p):
    try:
        return os.path.normcase(os.path.realpath(str(p)))
    except Exception:
        return os.path.normcase(str(p))


def accounts():
    """"" (home) first, then each session_account.config_dir that is another folder, is logged in and shares
    home's projects folder (a link to it): `claude --resume` on another account finds the conversation only there."""
    dirs = _sa().get("config_dir")
    dirs = [dirs] if isinstance(dirs, str) else dirs if isinstance(dirs, list) else []
    out, home = [""], _norm(account_dir(""))
    proj = _real(account_dir("") / "projects")
    for d in dirs:
        if (isinstance(d, str) and d.strip() and d not in out and _norm(d) != home
                and (Path(d) / ".credentials.json").exists() and _real(Path(d) / "projects") == proj):
            out.append(d)
    return out


def acct_label(acct):
    return Path(acct).name if acct else "home"


def home_only(name):
    """NAME always runs on the home account: a name or a pattern in session_account "home" ("course-*": every course
    topic, also one started later; their school sites ask for a picture check only the home account's browser has
    passed)."""
    h = _sa().get("home", ["entry"])
    h = [h] if isinstance(h, str) else h if isinstance(h, list) else ["entry"]
    return any(isinstance(p, str) and fnmatch.fnmatchcase(name, p) for p in h)


def trusted(acct):
    """False when account ACCT's own .claude.json trusts neither this home folder nor the notes folder (or a parent
    of them): Claude Code refuses to start a background session there ("Added folder not trusted", 12-10: every
    start on a newly listed account failed), and giving that trust is the user's yes (`session.py trust`, or the
    prompt `claude` shows in the folder). A file that cannot be read counts as trusted: the start then says why."""
    try:
        projects = json.loads(_global_cfg_path(acct).read_text(encoding="utf-8")).get("projects") or {}
        ok = [_norm(k).replace("\\", "/").rstrip("/") for k, v in projects.items()
              if isinstance(v, dict) and v.get("hasTrustDialogAccepted")]
    except Exception:
        return True
    for need in (send.home(), cfg().get("vault")):
        if need:
            n = _norm(need).replace("\\", "/").rstrip("/")
            if not any(n == t or n.startswith(t + "/") for t in ok):
                return False
    return True


def account_for(name):
    """The account a start or resume of NAME uses now: another account under max_used (default 90) percent of
    its week and 5-hour window (the first listed; "order": "reset" = the one whose week resets first), else
    home; None = wait (home is past "home_max_used": its rest is kept for the names in "home"; last week main
    reached 99% on Sunday evening and the entry, on main, would have stopped too)."""
    if home_only(name):
        return ""
    sa = _sa()
    try:
        cap = float(sa.get("max_used", 90))
    except (TypeError, ValueError):
        cap = 90.0
    d = pick_account([a for a in accounts()[1:] if trusted(a)], cap, sa.get("order"))
    if d:
        return d
    try:
        keep = float(sa["home_max_used"]) if len(accounts()) > 1 and sa.get("home_max_used") is not None else None
    except (TypeError, ValueError):
        keep = None
    if keep is not None:
        pct = plan_used(account_dir(""))
        if pct is not None and pct >= keep:
            return None
    return ""


def projects_dirs():
    """Where the transcripts are: home's projects folder, which every account in accounts() shares."""
    return [account_dir("") / "projects"]


def display(name):
    """The name a session shows in the user's session list: routes.md section "## Names in the session list",
    a table | session | shown as |, in the user's language. The folder name stays the id everywhere else
    (inbox, tracker, alarms); without a row the folder name is shown. Sessions are found by folder, so a
    new name here needs no other change."""
    try:
        text = (send.home() / "routes.md").read_text(encoding="utf-8")
    except Exception:
        return name
    sec = re.split(r"(?m)^## Names in the session list[^\n]*\n", text, maxsplit=1)
    if len(sec) < 2:
        return name
    for line in sec[1].split("\n## ")[0].splitlines():
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0] == name and cells[1] and not set(cells[1]) <= set("-: "):
            return cells[1]
    return name


def folder(name):
    return send.home() / ("entry" if name == "entry" else "managers/" + name)


def _norm(p):
    try:
        return str(Path(p).resolve()).lower()
    except Exception:
        return str(p).lower()


def _owner(cwd):
    """The kit session a working folder belongs to (entry, or the NAME of managers/NAME), else "".
    Found from the folder, not the display name: a resumed or renamed conversation gets a title of its own
    (a topic showed under an unrelated auto title, 2026-11-26) and was then not found by name."""
    try:
        home = [x.lower() for x in send.home().resolve().parts]
        parts = list(Path(cwd).resolve().parts)
    except Exception:
        return ""
    if [x.lower() for x in parts[:len(home)]] != home:
        return ""
    rest = parts[len(home):]
    if rest and rest[0].lower() == "entry":
        return "entry"
    if len(rest) >= 2 and rest[0].lower() == "managers":
        return rest[1]
    return ""


def _helper(r):
    """A process that is not a background conversation, started in a folder BELOW a topic's own (a
    `claude -p` worker whose working folder is a task subfolder), is not that topic's conversation:
    counted as one it could take the topic's messages, and dedupe() could stop the real one as the extra."""
    if r.get("kind") in (None, "", "background") or not _owner(r.get("cwd", "")):
        return False
    try:
        rest = Path(r.get("cwd", "")).resolve().parts[len(send.home().resolve().parts):]
    except Exception:
        return False
    return len(rest) > (1 if rest[0].lower() == "entry" else 2)


def rows_all():
    """Every kit session `claude agents --json --all` lists, alive or not:
    [{name, id, status, state, alive, kind, startedAt, sessionId}]. pid and status exist only while the
    process is alive; a finished conversation whose process the supervisor stopped is still a row."""
    raws = []
    fake = os.environ.get("SBK_AGENTS_JSON")
    if fake:  # tests: one file; a row's "account" field says which account lists it
        try:
            raws.append((None, Path(fake).read_text(encoding="utf-8")))
        except Exception:
            pass
    elif exe():
        for acct in accounts():  # each account's background service lists only its own sessions
            try:
                raws.append((acct, subprocess.run([exe(), "agents", "--json", "--all"], capture_output=True, text=True,
                                                  encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL,
                                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                                  env=account_env(child_env(), acct)).stdout))
            except Exception:
                pass
    root = _norm(send.home())
    out = []
    for acct, raw in raws:
        try:
            rows = json.loads(raw) if raw else []
        except Exception:
            rows = []
        for r in rows if isinstance(rows, list) else []:
            if not r.get("name"):
                continue
            if not _norm(r.get("cwd", "")).startswith(root):
                continue  # a session of the user's own with the same name elsewhere is not ours
            if _helper(r):
                continue
            out.append({"name": _owner(r.get("cwd", "")) or r["name"], "title": r["name"], "id": r.get("id") or r.get("sessionId", "")[:8], "status": r.get("status", ""),
                        "state": r.get("state", ""), "waiting": r.get("waitingFor") or "",
                        "alive": bool(r.get("pid")) and (r.get("id") or r.get("sessionId", "")[:8]) not in _STOPPED_IDS,
                        "kind": r.get("kind", ""), "startedAt": r.get("startedAt", 0), "sessionId": r.get("sessionId", ""),
                        "account": (r.get("account") or "") if acct is None else acct})
    return out


def running():
    """Kit sessions alive now (status idle or busy)."""
    return [r for r in rows_all() if r["alive"]]


def _has_transcript(sid):
    try:
        return any(f.stat().st_size > 5000 for base in projects_dirs() for f in base.glob("*/%s.jsonl" % sid))
    except Exception:
        return False


def resumable(name, rows=None):
    """The stopped conversation of NAME (state done, stopped or failed, not alive) that worked last, or None.
    By the transcript's last write, not by start: a duplicate opened later but idle (one topic 11-27, acf9eb9c
    opened 12:00, stopped 12:08) was continued instead of the conversation doing the work (280f2b64)."""
    rows = rows if rows is not None else rows_all()
    # Any dead row is the topic's conversation: done/stopped, failed (crash, reboot) and also blocked or working
    # (12-01: contest ae7b1252 was 'blocked' waiting for input when the 02:01 reboot killed it; it was neither
    # continued nor removed, and a fresh conversation was opened beside it). Outside done/stopped it must have
    # saved a transcript: a start that failed before saving one cannot be resumed.
    cands = [r for r in rows if r["name"] == name and not r["alive"] and r["sessionId"]
             and (r["state"] in ("done", "stopped", "") or _has_transcript(r["sessionId"]))]
    return max(cands, key=_keep_key) if cands else None


def _keep_key(r):
    """Order of a topic's rows: a live one first, then the one whose transcript moved last, then the newest."""
    return (bool(r["alive"]), _last_active(r), r["startedAt"])


def old_rows(rows=None):
    """Dead rows of a topic that has a live row or a dead one that worked later: they only crowd the list."""
    rows = rows if rows is not None else rows_all()
    keep = {}
    for r in rows:
        if keep.get(r["name"]) is None or _keep_key(r) > _keep_key(keep[r["name"]]):
            keep[r["name"]] = r
    return [r for r in rows if not r["alive"] and keep[r["name"]] is not r]


def prune(rows=None, apply=True, name=None):
    """Remove the older rows of each topic (or of NAME) from the session list; their transcripts stay. The tick
    runs it: the entry's list showed two rows of one topic and two of the entry on 12-01 (a dead blocked row beside a fresh
    one, and an older dead entry row), and only `session.py names` removed such rows before."""
    said = []
    for r in old_rows(rows):
        if name and r["name"] != name:
            continue
        if apply:
            archive_cloud(r["id"], r.get("account", ""))  # before rm: the bridge id is read from the job rm removes
            run_claude(["rm", r["id"]], timeout=60, account=r.get("account", ""))
        said.append("%s %s (%s): an older row of the same topic, removed from the list (transcript kept)%s"
                    % (r["name"], r["id"], r["state"] or "-", "" if apply else " (dry run)"))
    return said


def hot_file():
    return send.home() / "state" / "hot.json"


def hot_all(now=None):
    """{name: until} of topics marked urgent whose time has not passed."""
    now = now or datetime.datetime.now()
    try:
        d = json.loads(hot_file().read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for n, u in (d.items() if isinstance(d, dict) else []):
        try:
            if datetime.datetime.strptime(u, "%Y-%m-%dT%H:%M") > now:
                out[n] = u
        except Exception:
            pass
    return out


def set_hot(name, hours=6.0, now=None):
    now = now or datetime.datetime.now()
    d = hot_all(now)
    if hours > 0:
        d[name] = (now + datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M")
    else:
        d.pop(name, None)
    hot_file().parent.mkdir(parents=True, exist_ok=True)
    hot_file().write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return d


def rank(name, hot=None):
    """Higher = gets a place first and is stopped last: hot topics, then config "session_priority" order."""
    hot = hot_all() if hot is None else hot
    pr = cfg().get("session_priority") or []
    pos = pr.index(name) if name in pr else len(pr)
    return (1 if name in hot else 0, -pos)


def find(name, rows=None):
    return next((r for r in (rows if rows is not None else running()) if r["name"] == name), None)


def _last_active(r):
    try:
        return max([f.stat().st_mtime for base in projects_dirs() for f in base.glob("*/%s.jsonl" % r["sessionId"])] or [0])
    except Exception:
        return 0


def dedupe(rows=None):
    """One live conversation per topic. find() sees only the first live row of a name, so a second one
    (11-27: a fresh open at 10:42 after the crash while the old conversation came back) ran unseen:
    it counted against the cap and every push failed (two sessions under one name). Stop the extra idle
    ones, keeping a busy one, else the one whose transcript moved last; two busy ones are reported, not stopped."""
    rows = rows if rows is not None else running()
    by = {}
    for r in rows:
        if r["alive"]:
            by.setdefault(r["name"], []).append(r)
    said = []
    for name, rs in sorted(by.items()):
        if len(rs) < 2:
            continue
        rs = sorted(rs, key=lambda r: (r["status"] != "idle", _last_active(r), r["startedAt"]), reverse=True)
        keep, extra = rs[0], rs[1:]
        busy = [r for r in extra if r["status"] != "idle"]
        for r in extra:
            if r["status"] == "idle":
                stop(name, [r])
        _STOPPED.discard(name)  # the topic is still running (the kept one)
        said.append("%s had %d live conversations: kept %s%s" % (name, len(rs), keep["id"],
                    "; also busy, left running: " + ", ".join(r["id"] for r in busy) if busy else ""))
    return said


def unticked(name):
    try:
        text = (send.home() / "inbox" / (name + ".md")).read_text(encoding="utf-8")
    except Exception:
        return 0
    return sum(1 for l in text.splitlines() if l.startswith("- [ ]"))


def version_ok(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return bool(m) and tuple(int(x) for x in m.groups()) >= MIN_VERSION


def check():
    """routing: live needs the claude command, a version with cross-session messaging, and agent view."""
    if ".claude" in [x.lower() for x in send.home().resolve().parts]:
        return "inbox", ("%s is inside a .claude folder, where Claude Code does not let a background session "
                         "write its task.md; move it to ~/.sbk" % send.home())
    if not exe():
        return "inbox", "no claude command here (the desktop app alone cannot start background sessions)"
    try:
        v = subprocess.run([exe(), "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=60, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception as e:
        return "inbox", "claude --version failed: %r" % (e,)
    if not version_ok(v):
        return "inbox", "Claude Code %s is older than %s; run claude update" % (v.strip(), ".".join(map(str, MIN_VERSION)))
    try:
        # utf-8 always: session names in the user's language made the system code page fail here, and a check
        # run without -X utf8 (a session does that) then switched a working computer to "inbox"
        r = subprocess.run([exe(), "agents", "--json", "--all"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        json.loads(r.stdout)
    except Exception:
        return "inbox", "claude agents --json --all did not answer (agent view unavailable here)"
    return "live", "Claude Code %s: background sessions and cross-session messaging" % v.strip()


def intro(name, first=""):
    who = "the entry" if name == "entry" else "the " + name + " session"
    txt = ("You are %s of second-brain-kit, started in the background. Follow this folder's CLAUDE.md: check the "
           "notes first (including the 和 AI 協作 note), read task.md (and the newest old-*-words.md here, if any), take the unticked lines of your inbox "
           "(the start-up notice shows them), do the work, close tracker items with evidence and report back to "
           "the entry (SendMessage to \"%s\" if it is running; if SendMessage does not find it, this session runs "
           "on another account: python \"%s\" push entry \"<one line>\"). Ask no questions: write what only the "
           "user can do as CLAUDE.md says." % (who, display("entry"), Path(__file__).resolve()))
    line = start_line()
    if line:
        txt += " " + line
    return txt + ((" " + first) if first else "")


def start_line():
    """Optional <SBK_HOME>/local/start_line.py: the first line it prints goes into every start message, so a
    session knows a fact it needs before it hands work out (for example which helper tools are out of quota
    until when). Missing, failing or slower than 30 s: nothing is added."""
    p = send.home() / "local" / "start_line.py"
    if not p.is_file():
        return ""
    try:
        r = subprocess.run([sys.executable, "-X", "utf8", str(p)], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return ""
    lines = (r.stdout or "").strip().splitlines()
    return lines[0].strip()[:300] if r.returncode == 0 and lines else ""


def _handover_flagged(c):
    """Sessions flagged for their hand-over less than config handover_hold_min (default 60) minutes ago."""
    try:
        d = json.loads((send.home() / "state" / "handover_due.json").read_text(encoding="utf-8"))
    except Exception:
        return set()
    limit = float(c.get("handover_hold_min", 60)) * 60
    out = set()
    for n, rec in (d.items() if isinstance(d, dict) else []):
        try:
            ts = float((rec or {}).get("ts", 0))
        except (TypeError, ValueError, AttributeError):
            ts = 0
        if time.time() - ts < limit:
            out.add(n)
    return out


def requested(name):
    """Unticked inbox lines that are requests from the entry (not ALARM rows)."""
    try:
        text = (send.home() / "inbox" / (name + ".md")).read_text(encoding="utf-8")
    except Exception:
        return 0
    return sum(1 for l in text.splitlines() if l.startswith("- [ ]") and not l.startswith("- [ ] ALARM"))


def wake_ok(name, c, now, once=False):
    """--scheduled only: per-day cap and minimum gap per session, both from config wake_limits. The limits are for
    scheduled work: a request from the entry waiting in the inbox is not held by them (four topics
    waited for midnight at 23:32 on 2026-11-28 with the user's requests in their inboxes). ONCE (the worker of a
    one-time alarm row) passes the daily cap: the row names a moment, such as a form due that day, and held
    until midnight it runs too late (12-10: the cap was reached at 17:3x with submit rows still to come)."""
    lim = c.get("wake_limits") if isinstance(c.get("wake_limits"), dict) else {}
    per_day = int(lim.get("per_day", 4))
    gap = datetime.timedelta(minutes=int(lim.get("min_gap_min", 120)))
    st = load_wakes()
    day = now.strftime("%Y-%m-%d")
    if st.get("day") != day:
        st = {"day": day, "count": 0, "last": st.get("last", {})}
    if name in hot_all(now):
        return True, "", st  # urgent: a limit must not hold it, and while it waits it keeps the last place
    if requested(name):
        return True, "", st
    if st["count"] >= per_day and not once:
        return False, "daily limit %d reached" % per_day, st
    last = st.get("last", {}).get(name)
    if last:
        try:
            if now - datetime.datetime.strptime(last, "%Y-%m-%dT%H:%M") < gap:
                return False, "woken less than %d minutes ago" % (gap.seconds // 60 + gap.days * 1440), st
        except ValueError:
            pass
    return True, "", st


def wakes_file():
    return send.home() / "state" / "wakes.json"


def load_wakes():
    try:
        return json.loads(wakes_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def count_wake(st, name, now):
    st["count"] = st.get("count", 0) + 1
    st.setdefault("last", {})[name] = now.strftime("%Y-%m-%dT%H:%M")
    wakes_file().parent.mkdir(parents=True, exist_ok=True)
    wakes_file().write_text(json.dumps(st, indent=1), encoding="utf-8")


def run_claude(args, cwd=None, timeout=300, name=None, account=""):
    """Run claude ARGS on ACCOUNT ("" = home; see account_env)."""
    if dry():
        shown = [a if (len(a) < 60 or (i and args[i - 1] == "--allowedTools")) else a[:57] + "..." for i, a in enumerate(args)]
        print("dry run: claude" + (" (%s)" % exe() if cfg().get("claude_path") else "") + " " + " ".join(shown)
              + (" [account %s]" % acct_label(account) if account else ""))
        return 0, ""
    r = subprocess.run([exe()] + args, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=account_env(child_env(name), account))
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# Names this process stopped or started. `claude agents` lists a session started a moment ago only some
# seconds later and may still list one just stopped: one tick that opened several sessions in a row counted
# from that list alone and went over max_sessions (7 of 6, 2026-11-26).
_OPENED = set()
_STOPPED = set()
# Rows this process stopped: the list may still show their pid a moment after `claude stop`, and a move
# (stop on one account, resume on the other) right after would find no stopped row and start an empty one.
_STOPPED_IDS = set()


def stop(name, rows=None, missing_ok=False):
    r = find(name, rows)
    if not r:
        print("not running: " + name)
        return missing_ok
    try:
        import handover
        src = handover.transcript(r.get("sessionId"))
        if src:
            handover.words(src, folder(name) / ("old-%s-words.md" % r["id"]))
    except Exception:
        pass
    rc, out = run_claude(["stop", r["id"]], timeout=60, account=r.get("account", ""))
    if rc:
        print("stop failed for %s (exit %d): %s" % (name, rc, out.strip()[-300:]))
        return False
    # `claude stop` archives the conversation's cloud row, and the topic vanished from the Claude app sidebar
    # although it was its only row; the user clicks into topics from there, so the row comes back (Offline)
    unarchive_cloud(r["id"], r.get("account", ""))
    _STOPPED.add(name)
    _STOPPED_IDS.add(r["id"])
    _OPENED.discard(name)
    print("stopped %s %s (its conversation is kept; the user's words are in old-%s-words.md)" % (name, r["id"], r["id"]))
    return True


def open_session(name, first="", replace_ok=False, text=None, fresh=False):
    """Start NAME in the background. Returns 0 opened / already running, 3 cap, 4 not possible here.
    NAME's earlier conversation, if its process stopped, is continued (one conversation per topic);
    fresh=True always starts a new one (the hand-over does, after it removed the old)."""
    c = cfg()
    if c.get("routing") != "live" and not dry():
        print("inbox: %s waits until the user opens it (routing is not live on this computer)" % name)
        return 4
    d = folder(name)
    if not d.is_dir():
        print("no session folder: %s" % d)
        return 4
    allrows = rows_all()
    rows = [r for r in allrows if r["alive"] and r["name"] not in _STOPPED]
    if find(name, rows):
        print("running: %s %s" % (name, find(name, rows)["id"]))
        return 0
    if name in _OPENED:
        print("running: %s (started a moment ago)" % name)
        return 0
    if not fresh and _recent_start(name, c):
        return 0
    others = [r for r in rows if r["name"] != "entry"]
    pending = sorted(n for n in _OPENED if n != "entry" and not find(n, rows))
    cap = int(c.get("max_sessions", 2))
    hot = hot_all()
    me = rank(name, hot)
    if name != "entry" and not replace_ok and name not in hot:
        # a hot topic waiting for a place keeps the last one: on 11-27 a topic (a deadline that day, the user
        # waiting) did not start for 10+ minutes because every place the entry freed was taken by the tick
        waits = sorted(n for n in hot if n != name and unticked(n) and not find(n, rows) and n not in _OPENED)
        if waits and len(others) + len(pending) + 1 >= cap:
            print("CAP: the last place is kept for %s (hot); %s waits in its inbox (the alarm tick retries)"
                  % (", ".join(waits), name))
            return 3
    if name != "entry" and not replace_ok and len(others) + len(pending) >= cap:
        # least important first, then oldest; a hot topic is never stopped for one that is not hot
        # a session waiting for its hand-over keeps its place: it is idle only because it was told to write the
        # hand-over and stop; the tick stopped one for two others (23:07, 23:32) on 2026-11-28 and
        # it stayed off until the next tick or the entry opened it, while the user waited for its PDF
        idle = sorted((r for r in others if r["status"] == "idle" and not unticked(r["name"])
                       and r["name"] not in _OPENED and not (r["name"] in hot and name not in hot)
                       and r["name"] not in _handover_flagged(c)),
                      key=lambda r: (rank(r["name"], hot), r["startedAt"]))
        # stop as many idle ones as it takes to get under the cap, not one per start: after the cap was
        # lowered (6 -> 4, 2026-11-27) one-for-one swaps kept 7-9 running for good on a PC short of RAM
        need = len(others) + len(pending) - cap + 1
        for r in idle[:need]:
            stop(r["name"], rows)
        left = len(others) + len(pending) - min(len(idle), need)
        if len(idle) < need and not (name in hot and left < cap + 1):
            print("CAP: %d of %d sessions are busy; %s waits in its inbox (the alarm tick retries)"
                  % (left, cap, name))
            return 3
        if len(idle) < need:
            print("CAP: %s is hot: started one over the cap (%d of %d)" % (name, left + 1, cap))
    if not exe() and not dry():
        print("inbox: no claude command; %s waits until the user opens it" % name)
        return 4
    with _open_lock(name, c) as got:
        if not got:
            print("running: %s (another call is opening it; the work waits in its inbox)" % name)
            return 0
        # another call (the entry's deliver, the alarm tick) may have opened it while this one waited:
        # on 2026-11-28 00:55 both found one topic stopped and resumed it 0.4 s apart (two live conversations)
        allrows = rows_all()
        now_rows = [r for r in allrows if r["alive"] and r["name"] not in _STOPPED]
        if find(name, now_rows):
            print("running: %s %s (opened by another call a moment ago)" % (name, find(name, now_rows)["id"]))
            return 0
        if not fresh and _recent_start(name, c):
            return 0
        rc = _launch(name, c, d, first, text, fresh, allrows)
        if rc == 0 and name in _OPENED:
            _mark_started(name)
        return rc


def _started_file(name):
    return send.home() / "state" / "opening" / (name + ".started")


def _mark_started(name):
    if dry() and os.environ.get("SBK_MARK_STARTS") != "1":
        return  # dry runs (the selftest) open the same topic many times in a row
    try:
        f = _started_file(name)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def forget_start(name):
    """NAME was just stopped on purpose: its next start is not the duplicate _recent_start guards against."""
    try:
        _started_file(name).unlink()
    except OSError:
        pass


def _recent_start(name, c):
    """True (and says so) if another call started NAME less than config "open_recent_sec" (180) ago.
    `claude agents` lists a conversation only some seconds after `claude --bg` returns, and the start lock
    is gone by then: on 2026-11-28 15:26 the entry's `session.py open <topic>` (07:26:51Z) and the alarm
    tick (07:27:01Z) each started one, two live conversations on one topic for 3 minutes."""
    try:
        age = time.time() - float(_started_file(name).read_text(encoding="utf-8").strip())
        limit = float(c.get("open_recent_sec", 180))
    except (OSError, ValueError, TypeError):
        return False
    if 0 <= age < limit:
        print("running: %s (started %d s ago by another call; `claude agents` lists it a little later)" % (name, age))
        return True
    return False


@contextlib.contextmanager
def _open_lock(name, c):
    """One start per topic at a time across processes: <SBK_HOME>/state/opening/<name>.lock, created
    exclusively, held while claude starts the conversation, removed after. A second caller waits up to
    config "open_lock_wait_sec" (150) and then re-reads the list; a lock older than 10 minutes is stale."""
    lock = send.home() / "state" / "opening" / (name + ".lock")
    try:
        wait = float(c.get("open_lock_wait_sec", 150))
    except (TypeError, ValueError):
        wait = 150.0
    got = False
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    end = time.time() + wait
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            got = True
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 600:
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.time() >= end:
                break
            time.sleep(1)
        except OSError:
            got = True  # cannot lock here (read-only state folder): start as before
            break
    try:
        yield got
    finally:
        if got:
            try:
                lock.unlink()
            except OSError:
                pass


def kit_sent_file():
    return send.home() / "state" / "kit-sent.jsonl"


def sent_head(text):
    """What kit-sent.jsonl keeps of a prompt and what the tick compares: its first 200 characters without white space."""
    return re.sub(r"\s+", "", text or "")[:200]


def note_sent(name, msg):
    """Remember a prompt the kit types into a session. In the transcript it is a record exactly like the user typing
    there himself (origin human, promptSource typed; one typed into a running session has no SessionStart before it),
    so the alarm tick tells the two apart by this list (alarm.py owner_words)."""
    try:
        f = kit_sent_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "name": name,
                                 "head": sent_head(msg)}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _launch(name, c, d, first, text, fresh, allrows):
    """The start itself (open_session holds the topic's lock)."""
    old = None if fresh else resumable(name, allrows)
    common = ["--permission-mode", permission_mode(name), "--settings", settings_arg(name),
              "--allowedTools", tools_for(name)]
    common += model_args(name)
    if c.get("vault"):
        common += ["--add-dir", c["vault"]]
    acct = account_for(name)
    if acct is None:
        print("CAP: every account is at its limit (the home account keeps its rest for %s); %s waits in its inbox "
              "until one resets (the alarm tick retries)" % (", ".join(_sa().get("home") or ["entry"]), name))
        return 3
    common += chrome_args(name, acct)
    where = " on %s" % acct_label(acct) if acct or len(accounts()) > 1 else ""
    if old:
        msg = text if text is not None else (first or "Your inbox has new work.")
        note_sent(name, msg)
        # on another account than the row's: the conversation moves (transcripts are shared, the row is per account)
        rc, out = run_claude(["--resume", old["sessionId"], "--bg", "-n", display(name)] + common + ["--", msg], cwd=d,
                             timeout=120, name=name, account=acct)
        if rc == 0 or dry():
            _OPENED.add(name)
            _STOPPED.discard(name)
            # a resumed background conversation is a new row with a new id; the old row would stay in the
            # user's list as a second one for the same topic (its transcript stays either way)
            archive_cloud(old["id"], old.get("account", ""))  # before rm: the bridge id is read from the job rm removes
            run_claude(["rm", old["id"]], timeout=60, account=old.get("account", ""))
            moved = " (moved from %s)" % acct_label(old.get("account", "")) if old.get("account", "") != acct else ""
            print("resumed %s %s%s%s (its earlier conversation continues)" % (name, old["id"], where, moved))
            for r in allrows:  # the topic's other dead rows are older than the one continued
                if r["name"] == name and not r["alive"] and r["id"] and r is not old:
                    archive_cloud(r["id"], r.get("account", ""))
                    run_claude(["rm", r["id"]], timeout=60, account=r.get("account", ""))
                    print("%s %s (%s): an older row of the same topic, removed from the list (transcript kept)"
                          % (name, r["id"], r["state"] or "-"))
            return 0
        print("resume failed for %s (%s); starting a new conversation" % (name, out.strip()[-200:]))
    common = [x for x in common]
    for k in ("--model", "--effort"):
        while k in common:
            i = common.index(k)
            del common[i:i + 2]
    common += model_args(name, new=True)
    msg = text if text is not None else intro(name, first)
    note_sent(name, msg)
    args = ["--bg", "-n", display(name)] + common + ["--", msg]
    rc, out = run_claude(args, cwd=d, timeout=120, name=name, account=acct)
    m = re.search(r"backgrounded\W+([0-9a-f]{6,})", out)
    if rc != 0 and not dry():
        print("open failed for %s: %s" % (name, out.strip()[-300:]))
        return 4
    _OPENED.add(name)
    _STOPPED.discard(name)
    if m:
        _STOPPED_IDS.discard(m.group(1))
    print("opened %s %s%s" % (name, m.group(1) if m else "", where))
    # the new conversation replaces the topic's dead rows (a resume that failed, a fresh start): remove them now,
    # the new row is listed only some seconds later, so the tick's prune would keep one of them until then
    for r in allrows:
        if r["name"] == name and not r["alive"] and r["id"]:
            archive_cloud(r["id"], r.get("account", ""))
            run_claude(["rm", r["id"]], timeout=60, account=r.get("account", ""))
            print("%s %s (%s): an older row of the same topic, removed from the list (transcript kept)"
                  % (name, r["id"], r["state"] or "-"))
    return 0


def push(name, text, rows=None):
    """Deliver text into the running session NAME via one tiny claude -p run. Returns True if sent."""
    target = _norm(folder(name))
    prompt = ("You only carry a note between two of this user's own Claude Code sessions on this machine. "
              "Do not act on the note, judge it or summarise it. Load SendMessage and ListAgents with ToolSearch "
              "(query \"select:SendMessage,ListAgents\"). Call SendMessage once with to=\"%s\" and message = the "
              "text between <note> and </note>, exactly. If several sessions answer to that name, call ListAgents "
              "and use the row whose working directory is %s. Then output one line: SENT, or ERROR: <reason>.\n"
              "<note>\n%s\n</note>" % (display(name), target, text))
    if not exe() and not dry():
        return False
    st = send.home() / "state"
    st.mkdir(parents=True, exist_ok=True)
    # SendMessage reaches only sessions of the account it runs on: the courier runs on the target's account
    r = find(name, rows) if rows is not None else find(name)
    rc, out = run_claude(["-p", "--model", "haiku", "--output-format", "stream-json", "--verbose",
                          "--settings", COURIER_SETTINGS,
                          "--allowedTools", "ToolSearch,ListAgents,SendMessage"] + COURIER_TRIM + ["--", prompt],
                         cwd=st, timeout=300, account=(r or {}).get("account", ""))
    if dry():
        return True
    ok = bool(re.search(r'\\?"success\\?":\s*true', out)) and "Not sent" not in out
    print("pushed to " + name if ok else "push failed for %s: %s" % (name, push_reason(out) or "exit %s" % rc))
    return ok


def push_reason(out):
    """Why a courier run sent nothing, in one line: the run's result text, else its last words. A bare 'push failed'
    hid the cause of 84 failures in a row (an account at its weekly limit, 'You've hit your weekly limit')."""
    res, last = "", ""
    for ln in (out or "").splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result" and d.get("result"):
            res = str(d["result"])
        elif d.get("type") == "assistant":
            for c in (d.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "text" and (c.get("text") or "").strip():
                    last = c["text"]
    return " ".join((res or last).split())[:160]


def keep_for_entry(text, wake=True):
    """Save the report in one reversible ledger field. A deferred scheduled note waits for a normal start."""
    ledger = send.ledger
    ledger.refuse(text)
    body = ledger.with_reply_note(text)
    kind = "note"
    if "|" in body or body.splitlines() != [body]:
        # A separate label distinguishes encoded fields from existing, literally typed escape sequences.
        escape = {ord(c): r"\u%04x" % ord(c) for c in "|\u0085\u2028\u2029"}
        body = json.dumps(body, ensure_ascii=False).translate(escape)
        kind = "quoted note"
    urgent, deferred = "[alarm %s] %s" % (kind, body), "[entry %s] %s" % (kind, body)
    tag = urgent if wake else deferred
    with ledger.locked():
        head, items = ledger.load()
        for i in items:
            if i[3] in (urgent, deferred) and i[1] not in ledger.CLOSED:
                if wake and i[3] == deferred and i[1] == "open":
                    i[2], i[3] = ledger.now(), urgent
                    ledger.save(head, items)
                return i[0]
        lid = "L%04d" % (max([int(i[0][1:]) for i in items] + [0]) + 1)
        items.append([lid, "open", ledger.now(), tag, ""])
        ledger.save(head, items)
    return lid


def deliver(name, text, lid=None, scheduled=False, now=None):
    """Inbox (+ tracker) first, then push into the running session or open it. Returns a short status.
    A note for the entry with no tracker item of its own that did not get through is kept as one."""
    res = _deliver(name, text, lid, scheduled, now)
    if name == "entry" and lid in (None, "ALARM") and res not in ("pushed", "opened"):
        wake = not res.startswith("scheduled wake deferred:")
        res += "; kept as tracker item " + keep_for_entry(text, wake)
    return res


def _deliver(name, text, lid=None, scheduled=False, now=None):
    now = now or datetime.datetime.now().replace(second=0, microsecond=0)
    ref = None
    if lid is None and name != "entry":
        # "new work in your inbox: L0003" without --ledger used to make a second tracker item for L0003
        # (49 of 172 items on the first day); point it at the item it names instead.
        m = re.match(r"\s*new work(?: in your inbox)?\s*[:(]?\s*(L\d{4,})\b", text, re.I)
        if m and any(i[0] == m.group(1).upper() for i in send.ledger.load()[1]):
            lid = ref = m.group(1).upper()
    if name == "entry":
        added = True
    elif lid == "ALARM":
        added = send.deliver(name, text, "ALARM")
    else:
        lid, added = send.dispatch(name, text, lid)
    wait = "delivery deferred" if name == "entry" else "waits in the inbox"
    if not added and not ref:
        return "already in the inbox"
    c = cfg()
    if c.get("routing") != "live" and not dry():
        return "live routing disabled" if name == "entry" else "inbox only (open %s to start it)" % name
    if scheduled:
        ok, why, st = wake_ok(name, c, now)
        if not ok:
            return ("scheduled wake deferred: " if name == "entry" else "waits in the inbox: ") + why
    rows = running()
    note = "New work in your inbox%s: %s" % ((" (" + lid + ")") if lid and lid != "ALARM" else "", send.ledger.clean(text))
    cur = find(name, rows)
    want = account_for(name) if cur and cur["status"] == "idle" and name not in _OPENED else ""
    if cur and want is not None and cur["status"] == "idle" and cur.get("account", "") != want and name not in _OPENED:
        # idle on the account it should no longer use (the pool has room again, or it is nearly spent):
        # move it now, between two turns; the note becomes the first message there, so the move costs no turn
        print("moving %s from %s to %s" % (name, acct_label(cur.get("account", "")), acct_label(want)))
        stop(name, rows)
        rows = [r for r in rows if r is not cur]
        cur = None
    if cur:
        res = "pushed" if push(name, note, rows) else "push failed, " + wait
    else:
        opened_before = name in _OPENED
        rc = open_session(name, note)
        if name == "entry" and rc == 0 and (opened_before or name not in _OPENED):
            return "entry start already pending"
        res = {0: "opened", 3: wait + ": session cap"}.get(rc, wait)
    if scheduled and res in ("pushed", "opened"):
        count_wake(st, name, now)
    return res


def rename_all(apply=True):
    """Give every kit conversation in the session list the name routes.md shows for its folder.
    Claude Code has no rename command; the list reads the name from <claude dir>/jobs/<id>/state.json
    (name, nameSource; respawnFlags keeps -n for a respawn), so that file is changed in place."""
    import ast
    done = 0
    rows = rows_all()
    for r in rows:
        want = display(r["name"])
        if r["title"] == want:
            continue
        p = _jobs_dir(r.get("account", "")) / r["id"] / "state.json"
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            print("%s %s: cannot read %s (%r)" % (r["name"], r["id"], p, e))
            continue
        flags = d.get("respawnFlags")
        try:
            fl = ast.literal_eval(flags) if isinstance(flags, str) else flags
        except Exception:
            fl = None
        if isinstance(fl, list):
            if "-n" in fl and fl.index("-n") + 1 < len(fl):
                fl[fl.index("-n") + 1] = want
            else:
                fl = ["-n", want] + fl
            d["respawnFlags"] = repr(fl) if isinstance(flags, str) else fl
        d["name"], d["nameSource"] = want, "user"
        print("%s %s: %s -> %s%s" % (r["name"], r["id"], r["title"], want, "" if apply else " (dry run)"))
        if apply and not dry():
            tmp = p.with_suffix(".json.sbk-tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(p))
        done += 1
    for line in prune(rows, apply):  # per topic keep a running row, else the one that worked last
        print(line)
        done += 1
    if not done:
        print("every kit conversation already shows its name, one row per topic")
    done += cloud_tidy(apply)
    return done


def _jobs_dir(account=""):
    return account_dir(account) / "jobs"  # per account (transcripts are shared, jobs are not)


def _job_state(job_id, account=""):
    try:
        return json.loads((_jobs_dir(account) / job_id / "state.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _flag_pairs(fl):
    out = {}
    for k in ("--model", "--effort"):
        if k in fl and fl.index(k) + 1 < len(fl):
            out[k[2:]] = fl[fl.index(k) + 1]
    return out


def apply_models(apply=True):
    """Make each topic's conversation run on the model and effort of config.json "session_models" (model_args).
    A new or resumed conversation gets them from its command line; one that already exists keeps what it
    started with (2026-11-26: a table change did not reach the running topics). Per topic the kept row
    (running, else newest): stopped -> its respawnFlags in state.json get the new --model/--effort; idle with
    nothing waiting in its inbox -> stopped, so the next work resumes it with the new flags; busy -> listed."""
    import ast
    rows = rows_all()
    keep = {}
    for r in rows:
        k = keep.get(r["name"])
        if k is None or (r["alive"], r["startedAt"]) > (k["alive"], k["startedAt"]):
            keep[r["name"]] = r
    changed = 0
    for name in sorted(keep):
        r = keep[name]
        want_l = model_args(name)
        want = _flag_pairs(want_l)
        p = _jobs_dir(r.get("account", "")) / r["id"] / "state.json"  # a pool topic's job lives under its account
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        flags = d.get("respawnFlags")
        try:
            fl = ast.literal_eval(flags) if isinstance(flags, str) else flags
        except Exception:
            fl = None
        fl = fl if isinstance(fl, list) else []
        have = _flag_pairs(fl)
        show = lambda x: "%s/%s" % (x.get("model", "default"), x.get("effort", "default"))
        if have == want:
            print("%-16s %-9s %s (as set)" % (name, r["id"], show(have)))
            continue
        changed += 1
        if r["alive"] and (r["status"] != "idle" or unticked(name)):
            print("%-16s %-9s %s -> %s: busy, changes at its next resume or renewal (run models again later)"
                  % (name, r["id"], show(have), show(want)))
            continue
        if r["alive"]:
            if apply:
                stop(name, rows)
        for k in ("--model", "--effort"):
            while k in fl:
                i = fl.index(k)
                del fl[i:i + 2]
        fl += want_l
        print("%-16s %-9s %s -> %s%s%s" % (name, r["id"], show(have), show(want),
                                        " (stopped; continues on it when work arrives)" if r["alive"] else "",
                                        "" if apply else " (dry run)"))
        if apply and not dry() and d:
            d["respawnFlags"] = repr(fl) if isinstance(flags, str) else fl
            tmp = p.with_suffix(".json.sbk-tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(p))
    if not changed:
        print("every topic runs on the model and effort session_models gives it")
    return changed


def _section_rows(text, title):
    """Cells of the table rows under '## <title>' (up to the next '## '), header and rule rows left out."""
    sec = re.split(r"(?m)^## " + re.escape(title) + r"[^\n]*\n", text, maxsplit=1)
    if len(sec) < 2:
        return []
    out = []
    for line in sec[1].split("\n## ")[0].splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if cells and not all(set(c) <= set("-: ") for c in cells) and cells[0] not in ("session", "主題"):
            out.append(cells)
    return out


def retire_check(name, now, text_routes=None):
    """Why NAME is still needed (a list of reasons; empty = it may be retired)."""
    import alarm
    why = []
    home = send.home()
    routes = text_routes if text_routes is not None else (home / "routes.md").read_text(encoding="utf-8")
    ends = {c[0]: c[1] for c in _section_rows(routes, "When a topic ends") if len(c) >= 2}
    end = ends.get(name, "")
    try:
        if not end:
            why.append("no end date in routes.md")
        elif datetime.datetime.strptime(end[:10], "%Y-%m-%d").date() >= now.date():
            why.append("ends " + end[:10])
    except ValueError:
        why.append("end date not readable: " + end)
    _, items = send.ledger.load()
    # an "open" item is still the entry's (not handed to a topic); counting it kept every topic forever
    mine = [i[0] for i in items if i[1].strip() == "dispatched:" + name]
    if mine:
        why.append("open tracker items " + ", ".join(mine[:5]) + ("..." if len(mine) > 5 else ""))
    if unticked(name):
        why.append("unticked inbox lines")
    for row in alarm.read_rows():
        if row["to"] != name:
            continue
        if not row["when"].lower().startswith("once"):
            why.append("alarm %s (%s)" % (row["id"], row["when"]))
            continue
        res = alarm.due_time(row["when"], now)
        if res and res[0] > now:
            why.append("alarm %s (%s)" % (row["id"], row["when"]))
    try:
        todo = (home / "owner-todo.md").read_text(encoding="utf-8")
    except Exception:
        todo = ""
    for line in todo.splitlines():
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if line.strip().startswith("|") and name in cells:
            why.append("owner-todo row")
            break
    return why


def retire_topics(apply=True, now=None):
    """Retire every topic whose work is over (retire_check). Retire = every row of it leaves the session list
    (its cloud row archived first, `claude rm`; the transcript stays on disk), its routes.md table row moves to
    "## Retired" (so the entry routes nothing there), its folder stays. A later request that fits it: the entry
    moves the row back and the next deliver resumes it."""
    now = now or datetime.datetime.now().replace(second=0, microsecond=0)
    rp = send.home() / "routes.md"
    text = rp.read_text(encoding="utf-8")
    table_rows = {}
    head = re.split(r"(?m)^## ", text, maxsplit=1)[0]
    for line in head.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.strip().startswith("|") and len(cells) >= 2 and re.fullmatch(r"[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*", cells[1]) \
                and cells[1] not in ("session", "maintenance"):
            table_rows[cells[1]] = line
    rows = rows_all()
    gone = 0
    for name in sorted(table_rows):
        why = retire_check(name, now, text)
        if why:
            print("%-16s kept: %s" % (name, "; ".join(why)))
            continue
        mine = [r for r in rows if r["name"] == name]
        print("%-16s retired: %d row(s) leave the session list, routes.md row to Retired, folder kept%s"
              % (name, len(mine), "" if apply else " (dry run)"))
        gone += 1
        if not apply:
            continue
        for r in mine:
            acct = r.get("account", "")
            if r["alive"]:
                run_claude(["stop", r["id"]], timeout=60, account=acct)
            archive_cloud(r["id"], acct)
            run_claude(["rm", r["id"]], timeout=60, account=acct)
        if dry():
            continue
        line = table_rows[name]
        text = text.replace(line + "\n", "", 1)
        stamp = "%s (retired %s)" % (line.rstrip(), now.strftime("%Y-%m-%d"))
        if re.search(r"(?m)^## Retired", text):
            text = re.sub(r"(?m)^(## Retired[^\n]*\n(?:[^\n#][^\n]*\n|\n)*?)(?=## |\Z)",
                          lambda m: m.group(1).rstrip("\n") + "\n" + stamp + "\n\n", text, count=1)
        else:
            text = text.rstrip("\n") + ("\n\n## Retired\nTopics whose work is over (`session.py retire`). A request that "
                                        "fits one: move its row back up into the table.\n\n" + stamp + "\n")
        tmp = rp.with_suffix(".md.sbk-tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(str(tmp), str(rp))
    if not gone:
        print("no topic to retire")
    return gone


class _Cloud:
    """The cloud record of each Remote Control conversation: the rows of the Claude app's sidebar and of
    claude.ai/code. `claude rm` and a resume change only the local list; the cloud row stayed and showed as
    a second, "Offline" row of the same topic (2026-11-26), and a name set in state.json did not reach it.
    Claude Code itself uses these calls (its bridge: PUT /v1/code/sessions/<cse id> {title},
    POST /v1/code/sessions/<cse id>/archive) with this computer's claude.ai sign-in. Archive keeps the
    conversation (claude.ai can still show archived ones); nothing is deleted."""
    BASE = "https://api.anthropic.com"

    def __init__(self, account=""):
        try:
            base = account_dir(account)
            self.token = json.loads((base / ".credentials.json").read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"]
        except Exception:
            self.token = None  # macOS keeps it in the keychain: the cloud list is then left as it is

    def call(self, method, path, body=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.BASE + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Content-Type": "application/json",
                                              "anthropic-version": "2023-06-01", "anthropic-client-platform": "cli",
                                              "User-Agent": "second-brain-kit"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            return e.code, None
        except Exception:
            return 0, None

    def sessions(self):
        out, cur = [], None
        for _ in range(10):
            st, d = self.call("GET", "/v1/code/sessions?limit=100" + ("&cursor=" + cur if cur else ""))
            if st != 200 or not isinstance(d, dict):
                return None
            out += d.get("data") or []
            cur = d.get("next_cursor")
            if not cur:
                break
        return out


def archive_cloud(job_id, account=""):
    """Archive the cloud row of local job JOB_ID (its bridge id is read before `claude rm` removes the job)."""
    b = _job_state(job_id, account).get("bridgeSessionId")
    if not b or dry() or os.environ.get("SBK_CLOUD_JSON"):
        return False
    c = _Cloud(account)
    if not c.token:
        return False
    st, _ = c.call("POST", "/v1/code/sessions/%s/archive" % b, {})
    return st in (200, 409)


def unarchive_cloud(job_id, account=""):
    """Bring back the cloud row of local job JOB_ID after `claude stop` archived it (POST .../unarchive)."""
    b = _job_state(job_id, account).get("bridgeSessionId")
    if not b or dry() or os.environ.get("SBK_CLOUD_JSON"):
        return False
    c = _Cloud(account)
    if not c.token:
        return False
    st, _ = c.call("POST", "/v1/code/sessions/%s/unarchive" % b, {})
    return st == 200


def cloud_tidy(apply=True, rows=None, quiet=False):
    """One cloud row per kit topic, with the name routes.md shows. A row belongs to a topic by its local job
    (state.json bridgeSessionId and cwd), or, once `claude rm` removed that job, by its title being the
    topic's name or folder id. Per topic the row of the kept local conversation (running, else newest)
    stays and gets its name; every other row of that topic is archived, except one still connected (a
    conversation that runs). Rows that are not the kit's are not touched. Each account has its own cloud
    list: a topic kept on another account has no row to keep in this one (it moved; its old rows go)."""
    test = os.environ.get("SBK_CLOUD_JSON")
    if dry() and not test:
        return 0
    rows = rows if rows is not None else rows_all()
    keep = {}
    for r in rows:
        k = keep.get(r["name"])
        if k is None or (r["alive"], r["startedAt"]) > (k["alive"], k["startedAt"]):
            keep[r["name"]] = r
    done = 0
    for acct in ([""] if test else accounts()):
        done += _cloud_tidy_account(acct, apply, keep, quiet, test)
    if not done and not quiet:
        print("cloud list: one row per topic, each with its name")
    return done


def _cloud_tidy_account(acct, apply, keep, quiet, test):
    c = _Cloud(acct)
    calls = []
    tag = "" if not acct else " [%s]" % acct_label(acct)
    if test:  # tests: the list from a file; calls are recorded in <file>.calls instead of sent
        sess = json.loads(Path(test).read_text(encoding="utf-8"))
        c.call = lambda m, pth, body=None: (calls.append([m, pth, body]), (200, None))[1]
    else:
        if not c.token:
            if not quiet:
                print("cloud list%s: no claude.ai sign-in file here; left as it is" % tag)
            return 0
        sess = c.sessions()
        if sess is None:
            if not quiet:
                print("cloud list%s: could not be read; left as it is" % tag)
            return 0
    here = {n for n, r in keep.items() if r.get("account", "") == acct}
    keep_bridge = {n: _job_state(r["id"], acct).get("bridgeSessionId") for n, r in keep.items() if n in here}
    by_bridge = {}
    try:
        for sp in _jobs_dir(acct).glob("*/state.json"):
            try:
                d = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if d.get("bridgeSessionId"):
                by_bridge[d["bridgeSessionId"]] = _owner(d.get("cwd", ""))
    except Exception:
        pass
    titles = {}
    for name in keep:
        titles[name] = name
        titles[display(name)] = name
    done = 0
    by_id = {s.get("id"): s for s in sess}
    for name in sorted(here):  # a topic's only row archived (by `claude stop` or by hand): bring it back
        s = by_id.get(keep_bridge.get(name))
        if s and s.get("status") == "archived":
            print("cloud%s %s %s: its only row was archived, brought back%s"
                  % (tag, name, s.get("id", "")[-8:], "" if apply else " (dry run)"))
            if apply:
                c.call("POST", "/v1/code/sessions/%s/unarchive" % s["id"], {})
                s["status"] = "active"
            done += 1
    mine = []
    for s in sess:
        if s.get("status") == "archived" or s.get("environment_kind", "bridge") != "bridge":
            continue
        sid, title = s.get("id", ""), s.get("title") or ""
        topic = by_bridge[sid] if sid in by_bridge else titles.get(title, "")
        if topic and topic in keep:
            mine.append((topic, s))
    for name in here:  # kept conversation without a known cloud row: keep that topic's newest row
        if not any(keep_bridge.get(name) == s.get("id") for t, s in mine if t == name):
            cands = [s for t, s in mine if t == name]
            if cands:
                keep_bridge[name] = max(cands, key=lambda s: s.get("updated_at") or "").get("id")
    for topic, s in mine:
        sid, title = s.get("id", ""), s.get("title") or ""
        want = display(topic)
        if keep_bridge.get(topic) == sid:
            if title != want:
                print("cloud%s %s %s: %s -> %s%s" % (tag, topic, sid[-8:], title, want, "" if apply else " (dry run)"))
                if apply:
                    c.call("PUT", "/v1/code/sessions/%s" % sid, {"title": want})
                done += 1
            continue
        if s.get("connection_status") == "connected":
            continue  # a conversation that runs is never archived; the next tidy sees it again
        print("cloud%s %s %s: an older row of the same topic (%s), archived%s"
              % (tag, topic, sid[-8:], title, "" if apply else " (dry run)"))
        if apply:
            c.call("POST", "/v1/code/sessions/%s/archive" % sid, {})
        done += 1
    if test:
        Path(test + ".calls").write_text(json.dumps(calls, ensure_ascii=False), encoding="utf-8")
    return done


def trust():
    """Add hasTrustDialogAccepted for <SBK_HOME> to Claude Code's global config of every account sessions use
    (only after the user's yes)."""
    for acct in accounts():
        _trust_one(acct)


def _global_cfg_path(acct=""):
    """Claude Code's global config file (.claude.json) of account ACCT ("" = home)."""
    base = acct or _home_cfg()
    return Path(base) / ".claude.json" if base else Path.home() / ".claude.json"


def chrome_args(name, acct):
    """["--chrome"] for a start of NAME on another account when the home account turns Claude in Chrome on by
    default and NAME may use its tools: that setting lives in each account's own .claude.json, so a topic moved to
    an account where it was never turned on started with no browser tool at all (measured 12-01)."""
    if not acct or "mcp__claude-in-chrome" not in tools_for(name):
        return []

    def on(a):
        try:
            return json.loads(_global_cfg_path(a).read_text(encoding="utf-8")).get("claudeInChromeDefaultEnabled") is True
        except Exception:
            return False
    return ["--chrome"] if on("") and not on(acct) else []


def _trust_one(acct):
    p = _global_cfg_path(acct)
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception as e:
        sys.exit("cannot read %s: %r" % (p, e))
    key = str(send.home().resolve()).replace("\\", "/")
    data.setdefault("projects", {}).setdefault(key, {})["hasTrustDialogAccepted"] = True
    tmp = p.with_suffix(".json.sbk-tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(p))
    print("trusted %s in %s" % (key, p))


def main():
    send.ledger.setup_output()
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    cmd = a[0]
    if cmd == "check":
        mode, why = check()
        p = send.home() / "config.json"
        if p.exists():  # keep every other value; only "routing" and "claude_path" change
            try:
                c = json.loads(p.read_text(encoding="utf-8-sig"))
                found = shutil.which("claude")
                changed = c.get("routing") != mode
                if found and c.get("claude_path") != str(Path(found).resolve()):
                    c["claude_path"] = str(Path(found).resolve())  # a cron job / scheduled task cannot find it by PATH
                    changed = True
                if changed:
                    c["routing"] = mode
                    tmp = p.with_suffix(".tmp")
                    tmp.write_text(json.dumps(c, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, p)
            except Exception as e:
                print("config.json not updated: %r" % (e,))
        print("routing: %s  (%s)" % (mode, why))
    elif cmd == "list":
        every = rows_all()
        rows = [r for r in every if r["alive"]]
        for r in rows:
            print("%-14s %-9s %-5s %s" % (r["name"], r["id"], r["status"], r["kind"]))
        if not rows:
            print("no kit sessions running")
        for name in sorted({r["name"] for r in every if not r["alive"]} - {r["name"] for r in rows}):
            old = resumable(name, every)
            if old:
                print("%-14s %-9s %-5s %s" % (name, old["id"], "stopped", "(continues when work arrives)"))
    elif cmd == "names":
        rename_all(apply="--dry-run" not in a)
    elif cmd == "cloud":
        cloud_tidy(apply="--dry-run" not in a)
    elif cmd == "models":
        apply_models(apply="--dry-run" not in a)
    elif cmd == "retire":
        now = None
        if "--now" in a:
            now = datetime.datetime.strptime(a[a.index("--now") + 1], "%Y-%m-%dT%H:%M")
        retire_topics(apply="--dry-run" not in a, now=now)
    elif cmd == "open" and len(a) >= 2:
        words = " ".join(a[2:])
        rc = open_session(a[1], words)
        if rc == 0 and words.strip() and a[1] not in _OPENED:
            # already running: open_session starts nothing, so the words went nowhere (seen: the entry's message
            # to a running topic printed "running: <topic> <id>" and never reached it)
            ok = push(a[1], words)
            if not ok and a[1] == "entry":
                print("kept for the entry: tracker item " + keep_for_entry(words))
            else:
                print(("words pushed into the running %s" if ok else
                       "NOT DELIVERED: %s runs and the push failed; use send.py") % a[1])
            rc = 0 if ok else 1
        sys.exit(rc)
    elif cmd == "push" and len(a) >= 3:
        words = " ".join(a[2:])
        ok = push(a[1], words)
        if not ok and a[1] == "entry":
            print("kept for the entry: tracker item " + keep_for_entry(words))
        sys.exit(0 if ok else 1)
    elif cmd == "deliver" and len(a) >= 3:
        rest = a[1:]
        lid = None
        if "--ledger" in rest:
            k = rest.index("--ledger")
            lid = rest[k + 1].upper()
            rest = rest[:k] + rest[k + 2:]
        sched = "--scheduled" in rest
        rest = [x for x in rest if x != "--scheduled"]
        if "--file" in rest:  # the text from a UTF-8 file: a script's message with quotes or line breaks survives
            k = rest.index("--file")
            if k + 1 >= len(rest):
                sys.exit("deliver: --file needs a path")
            try:
                body = Path(rest[k + 1]).read_text(encoding="utf-8-sig").strip()
            except Exception as e:
                sys.exit("deliver: cannot read %s: %r" % (rest[k + 1], e))
            rest = rest[:k] + rest[k + 2:] + [body]
        if len(rest) < 2 or not " ".join(rest[1:]).strip():
            sys.exit("deliver: no text")
        print("%s: %s" % (rest[0], deliver(rest[0], " ".join(rest[1:]), lid, sched)))
    elif cmd == "stop" and len(a) >= 2:
        sys.exit(0 if stop(a[1], missing_ok=True) else 1)
    elif cmd == "hot":
        if len(a) >= 2:
            try:
                hours = float(a[2]) if len(a) >= 3 else 6.0
            except ValueError:
                sys.exit("hot: HOURS must be a number")
            set_hot(a[1], hours)
        for n, u in sorted(hot_all().items()):
            print("%-14s hot until %s" % (n, u))
        if not hot_all():
            print("no topic is hot")
    elif cmd == "trust":
        trust()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
