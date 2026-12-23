"""Shared helpers for the second-brain-kit hooks. Python 3 standard library only.

Every hook is fail-open: if anything in here raises, the hook exits 0 and Claude carries on.
"""
import json
import os
import sys
import time
from pathlib import Path

MODES = {"off", "log", "warn", "ask", "deny", "block"}

# The last check of every hand-over (handover.py's request and both notices of requests_reinject.py): a rewrite
# of Now once kept an open item only as a date-line mention and it was not done for 11 hours (12-01).
HANDOVER_KEEP = ("Before you stop, go through every open item of the old Now and Requests by its number and "
                 "name: each must still have its own open line in the new Now or Requests, or a line under "
                 "\"Closed\" with its result; an item left only as a date, an alarm or a file name counts as gone. "
                 # the fresh conversation reads all of task.md first; one grew to 120k characters (Now 40k, one
                 # line 6k) and fresh sessions reached the hand-over threshold within 15 minutes
                 "Size: the fresh conversation reads the whole file first, so keep Now under 6,000 characters "
                 "and each Requests item under 1,500: keep its open steps, decisions and the user's verbatim "
                 "words; move its history, evidence and past attempts to task-archive.md.")

# The shell tools: on Windows Claude Code routes shell commands through PowerShell when that tool is
# enabled, so a hook that matches only "Bash" never sees them (code.claude.com hooks page, PowerShell).
SHELL_TOOLS = ("Bash", "PowerShell")

# Folder and file names the kit creates in the notes folder. config.json "names" overrides any key; a
# key it lacks falls back to the Traditional Chinese name (what installs before 0.2.8 have). scripts that
# are copied elsewhere (level_check.py, gen_jdex.py, vault_lint.py) carry their own copy of the keys they
# need; the selftest checks those copies equal these.
NAMES_ZH = {
    "sys_dir": "00-09 系統與索引", "index_dir": "00 索引", "index_note": "00-01 JDex 索引.md",
    "rules_dir": "01 規則", "format_note": "01-01 筆記格式.md",
    "inbox_dir": "02 收件匣", "inbox_note": "02-01 收件匣.md", "todo_note": "02-02 我要做的事.md",
    "ai_dir": "03 和 AI 協作", "ai_note": "03-01 和 AI 協作.md", "archive_dir": "90-99 封存",
}
NAMES_EN = {
    "sys_dir": "00-09 System and index", "index_dir": "00 Index", "index_note": "00-01 JDex index.md",
    "rules_dir": "01 Rules", "format_note": "01-01 Note format.md",
    "inbox_dir": "02 Inbox", "inbox_note": "02-01 Inbox.md", "todo_note": "02-02 My to-dos.md",
    "ai_dir": "03 Working with AI", "ai_note": "03-01 Working with AI.md", "archive_dir": "90-99 Archive",
}


def home():
    """Runtime folder: tracker (ledger.md), alarms, routes, inbox, logs. Override with SBK_HOME.
    Default ~/.sbk. Before 0.2.5 it was ~/.claude/sbk; that folder is still used while ~/.sbk does not
    exist. Claude Code does not let Claude's own file tools write inside a .claude folder without asking,
    so a background session there could not even write its task.md."""
    env = os.environ.get("SBK_HOME")
    if env:
        return Path(env)
    new, old = Path.home() / ".sbk", Path.home() / ".claude" / "sbk"
    return old if (not new.exists() and old.exists()) else new


def read_input():
    _heartbeat()
    try:
        raw = sys.stdin.buffer.read().decode("utf-8-sig", "replace")
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def _heartbeat():
    """The stamp status.py reads, also when a settings file starts the hook with python directly instead of
    run.sh (run.sh's Python probe costs about 0.5 s per hook on Windows, measured 2026-12-02)."""
    try:
        st = home() / "state"
        if st.is_dir():
            tmp = st / ("hb.%d" % os.getpid())
            tmp.write_text(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                       "hook": Path(sys.argv[0]).name}), encoding="utf-8")
            os.replace(tmp, st / "hooks-heartbeat.json")
    except Exception:
        pass


def config():
    try:
        c = json.loads((home() / "config.json").read_text(encoding="utf-8"))
        if not isinstance(c.get("modes", {}), dict):
            c["modes"] = {}
        return c
    except Exception:
        return {}


def names():
    """The folder and file name map: config.json "names" over the Traditional Chinese defaults."""
    out = dict(NAMES_ZH)
    given = config().get("names")
    if isinstance(given, dict):
        out.update({k: v for k, v in given.items() if isinstance(v, str) and v})
    return out


def is_zh(language):
    """True when the user's language setting is Chinese (or unset: installs before 0.2.8)."""
    t = (language or "").strip().lower()
    return (not t) or any(w in t for w in ("chinese", "中文", "繁", "zh", "mandarin", "taiwan", "台", "臺"))


def python_cmd():
    """The command that runs Python 3 on this computer, found at setup (config.json python_cmd)."""
    return config().get("python_cmd") or "python"


def mode(name, default):
    """How strict a hook is. Order: env SBK_MODE_<NAME>, config.json modes.<name>, default.

    off   = do nothing
    log   = only write a line to the log (use this first when a check is new)
    warn  = tell Claude, never stop it
    ask   = ask the user to confirm (PreToolUse)
    deny  = refuse the tool call and tell Claude why (PreToolUse)
    block = stop Claude from finishing once (Stop)
    """
    val = os.environ.get("SBK_MODE_" + name.upper())
    if not val:
        val = (config().get("modes") or {}).get(name)
    return val if val in MODES else default


def log(name, message):
    try:
        d = home() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(d / (name + ".log"), "a", encoding="utf-8") as f:
            f.write(stamp + " " + message.replace("\n", " ")[:500] + "\n")
    except Exception:
        pass


def emit(obj):
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.flush()


def pretool(decision, reason):
    """Answer a PreToolUse hook. decision: ask | deny."""
    emit({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason}})


def add_context(event, text):
    emit({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


def find_vault(start=None):
    """The vault: the folder named by SBK_VAULT or config.json "vault" when it exists (the user named it,
    so an existing notes folder needs no marker file added to it), else the nearest folder at or above
    `start` holding a file named .sbk-vault."""
    env = os.environ.get("SBK_VAULT") or config().get("vault")
    if env:
        try:
            if Path(env).is_dir():
                return Path(env)
        except Exception:
            pass
    try:
        p = Path(start or os.getcwd()).resolve()
    except Exception:
        return None
    for d in [p] + list(p.parents):
        if (d / ".sbk-vault").exists():
            return d
    return None


# ---------- transcript helpers ----------

def iter_records(path):
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    continue
    except Exception:
        return


SKIP_PREFIXES = ("<system-reminder>", "<command-", "<local-command", "<task-notification",
                 "Caveat:", "[Request interrupted", "<bash-", "<user-prompt-submit-hook>")


def human_text(rec):
    """Return the text the person typed, or None if this record is not a human message."""
    if rec.get("type") != "user":
        return None
    if rec.get("isMeta") or rec.get("isSidechain") or rec.get("isCompactSummary"):
        return None
    origin = rec.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    else:
        return None
    text = text.strip()
    if not text or text.startswith(SKIP_PREFIXES):
        return None
    return text


def assistant_blocks(rec):
    if rec.get("type") != "assistant":
        return []
    content = (rec.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def conversation_tokens(path):
    """Tokens a conversation carries now: the usage of its last assistant reply (0 if unknown)."""
    last = 0
    for rec in iter_records(path):
        u = (rec.get("message") or {}).get("usage") if rec.get("type") == "assistant" else None
        if isinstance(u, dict):
            last = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                     "cache_creation_input_tokens", "output_tokens"))
    return last
