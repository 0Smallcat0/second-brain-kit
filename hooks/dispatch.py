#!/usr/bin/env python3
"""Run several hooks of one event in ONE process and give Claude Code one answer.

    run.sh dispatch.py inbox_notice.py requests_reinject.py learn_notice.py   (stdin: the event, as always)

Why: every registered hook is a process (on Windows: sh, a Python probe, then Python; about 0.5 s
each, see _common._heartbeat). Three checks before each shell command and one after it were four
starts per command, five more at the end of each reply. Here an event costs one start however many
checks listen to it, so adding or keeping a check is no longer paid for on every tool call.

Each hook still is its own file with its own mode, log and --replay, and still runs alone
(`python vault_guard.py < event.json`) exactly as before; this file only calls their main() in turn.

How the answers are joined (what Claude Code would do with several hooks, done here):
  PreToolUse   deny wins over ask; the reasons of the winning kind are joined
  Stop         one block; the reasons are joined
  other        additionalContext texts are joined with a blank line
A hook that raises, exits or prints something that is not JSON is skipped (fail open), and the rest still run.
"""
import importlib
import io
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _common  # noqa: E402


def run_all(names, raw):
    """Call main() of each hook with the same input bytes; return the JSON objects they printed, in order.
    Each hook gets its own stdin and stdout (both with .buffer, as the real ones), so a hook file needs
    no change to run here."""
    out = []
    real = sys.argv, sys.stdin, sys.stdout
    for name in names:
        mod = name[:-3] if name.endswith(".py") else name
        if not mod.replace("_", "").isalnum() or not (HERE / (mod + ".py")).exists():
            continue
        got = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="replace")
        try:
            sys.argv = [str(HERE / (mod + ".py"))]
            sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="replace")
            sys.stdout = got
            importlib.import_module(mod).main()
        except SystemExit:
            pass
        except Exception as e:  # fail open: one broken hook never takes the others with it
            _common.log("dispatch", "%s failed: %s: %s" % (mod, type(e).__name__, e))
        finally:
            sys.argv, sys.stdin, sys.stdout = real
        try:
            got.flush()
            for line in got.buffer.getvalue().decode("utf-8", "replace").splitlines():
                if line.strip().startswith("{"):  # anything else a hook printed is not an answer
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except Exception:
            pass
    return out


def join(objs):
    """One answer from several. Returns None when no hook said anything."""
    objs = [o for o in objs if isinstance(o, dict)]
    if not objs:
        return None
    if len(objs) == 1:
        return objs[0]
    blocks = [o.get("reason", "") for o in objs if o.get("decision") == "block"]
    spec = [o["hookSpecificOutput"] for o in objs if isinstance(o.get("hookSpecificOutput"), dict)]
    answer = {}
    for o in objs:  # keys this file does not know are kept (first one wins)
        for k, val in o.items():
            if k not in ("decision", "reason", "hookSpecificOutput"):
                answer.setdefault(k, val)
    if blocks:
        answer["decision"], answer["reason"] = "block", "\n\n".join(b for b in blocks if b)
    if spec:
        event = spec[0].get("hookEventName", "")
        hso = {"hookEventName": event}
        for kind in ("deny", "ask", "allow"):
            reasons = [s.get("permissionDecisionReason", "") for s in spec if s.get("permissionDecision") == kind]
            if reasons:
                hso["permissionDecision"] = kind
                hso["permissionDecisionReason"] = "\n\n".join(r for r in reasons if r)
                break
        ctx = [s["additionalContext"] for s in spec if s.get("additionalContext")]
        if ctx:
            hso["additionalContext"] = "\n\n".join(ctx)
        answer["hookSpecificOutput"] = hso
    return answer


def main():
    try:
        raw = sys.stdin.buffer.read()
    except Exception:
        raw = b""
    answer = join(run_all(sys.argv[1:], raw))
    if answer:
        sys.stdout.buffer.write((json.dumps(answer, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
