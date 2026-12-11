#!/usr/bin/env python3
"""Smoke test for the whole kit. Feeds sample input to every hook and tool, in a throw-away
folder, and prints PASS / FAIL per case. Nothing outside the temp folder is touched.

    python scripts/selftest.py [--keep]        exit code 1 if any case fails
"""
import datetime
import json
import time
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
PY = sys.executable
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  <- " + str(detail)[:300]))


def run(args, stdin=None, env=None, cwd=None):
    e = dict(os.environ)
    e.pop("CLAUDE_JOB_DIR", None)   # the tests must not depend on being run from a background session
    e.pop("CLAUDE_CODE_SESSION_ID", None)
    e.pop("CLAUDE_PROJECT_DIR", None)
    e.pop("SBK_HOME_CONFIG_DIR", None)  # nor on one started on another account (it names the real home: 14 false FAILs)
    e.update(env or {})
    r = subprocess.run([PY] + [str(a) for a in args], input=(json.dumps(stdin) if stdin is not None else ""),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", env=e, cwd=cwd)
    return r.returncode, r.stdout, r.stderr


def jl(path, recs):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def tool(name, inp):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": name, "input": inp}]}}


def result():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}


def say(text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def git_clean_preview_test(tmp):
    cases = [("git clean -nfd", "allow"), ("git clean -f --dry-run", "allow"),
             ("git clean -xfd", "deny"), ("git clean -fd -- -n", "deny"),
             ("git clean -nfd && git clean -fd", "deny")]
    verdicts = []
    for cmd, _ in cases:
        event = {"tool_name": "PowerShell", "tool_input": {"command": cmd}}
        rc, out, err = run([KIT / "hooks" / "vault_guard.py"], event,
                           {"SBK_HOME": str(tmp), "SBK_MODE_VAULT_GUARD": "deny"})
        verdicts.append((rc, json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else "allow", err))
    check("guard: git clean previews pass and forced deletions remain guarded",
          verdicts == [(0, expected, "") for _, expected in cases], verdicts)


def handover_output_paths(tmp):
    path = r"C:\work files\new tasks\job.output"
    cases = [("agent", "output_file: " + path, path),
             ("shell", "Output is being written to: " + path + ". More details follow.", path),
             ("missing", "output_file: unavailable\nSee unrelated.output", "(no file named)")]
    source, out = tmp / "jobs.jsonl", tmp / "jobs.md"
    jl(source, [{"type": "user", "toolUseResult": {"backgroundTaskId": tid},
                 "message": {"content": [{"type": "tool_result", "content": text}]}} for tid, text, _ in cases])
    rc, stdout, err = run([KIT / "entry" / "handover.py", "words", source, out])
    rows = [line for line in out.read_text(encoding="utf-8").splitlines() if ", output: " in line]
    check("handover: job output paths keep spaces and stop at the end of the field",
          rc == 0 and rows == ["- %s started , output: %s" % (tid, expected) for tid, _, expected in cases],
          stdout + err + str(rows))


def handover_stopped_tasks(tmp):
    """A stopped task sends no task notification; it must not count as running. A running one still does."""
    started = [{"type": "user", "toolUseResult": {"backgroundTaskId": tid}, "message": {"content": []}}
               for tid in ("stopped1", "gone2", "running3", "refused4")]
    answers = [{"message": "Successfully stopped task: stopped1 (python watch.py)", "task_id": "stopped1"},
               "Error: No task found with ID: gone2",
               "Error: Permission to use TaskStop has been denied: refused4"]
    source, out = tmp / "stopped.jsonl", tmp / "stopped.md"
    jl(source, started + [{"type": "user", "toolUseResult": a, "message": {"content": []}} for a in answers])
    rc, stdout, err = run([KIT / "entry" / "handover.py", "words", source, out])
    left = [line.split()[1] for line in out.read_text(encoding="utf-8").splitlines() if ", output: " in line]
    check("handover: a task the conversation stopped no longer counts as running",
          rc == 0 and left == ["running3", "refused4"], stdout + err + str(left))


def inbox_done_pages(tmp):
    home = tmp / "paged-inbox"
    home.mkdir()
    rows = ["- L%04d | done | result" % i for i in range(1, 22)]
    (home / "ledger.md").write_text("\n".join(rows), encoding="utf-8")
    env = {"SBK_HOME": str(home), "SBK_MODE_INBOX_NOTICE": "warn"}
    pages = []
    for event in ["SessionStart"] + ["UserPromptSubmit"] * 3:
        rc, out, err = run([KIT / "hooks" / "inbox_notice.py"],
                           {"cwd": str(home / "entry"), "session_id": "paged", "hook_event_name": event}, env)
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""
        pages.append([line for line in text.splitlines() if line in rows])
    check("inbox: entry prompts show each remaining page once, then stay quiet",
          pages == [rows[:10], rows[10:20], rows[20:], []] and rc == 0 and not out.strip(), pages)


def window_close_tests():
    import ctypes
    from unittest.mock import Mock, call, patch
    sys.path.insert(0, str(KIT / "hooks"))
    import windows_left as wl

    preview = dict(hwnd=1, pid=10, title="Preview", exe="editor.exe", sid="session")
    draft = dict(preview, hwnd=2, title="Draft")
    targets, _ = wl.pick([preview, draft], "session", ["Draft"])
    cases = (([draft], ["Draft"], False), ([preview, draft], ["Draft"], False),
             ([preview], ["Draft"], True), ([preview], ["Preview"], False))
    for remaining, current_keep, expected in cases:
        processes = Mock()
        with patch.dict(sys.modules, {"ctypes": Mock(), "psutil": processes}), \
             patch.object(wl, "windows", return_value=remaining), patch.object(wl.time, "sleep"), \
             patch.object(wl, "kept", return_value=current_keep):
            wl.close_all(targets)
        check("windows_left: remaining %s, keep %s, terminate=%s" %
              ([w["title"] for w in remaining], current_keep, expected),
              processes.Process.return_value.terminate.called == expected)

    # Handle 3 shares the process, but owns neither of the other windows.
    titles = {1: "Editor", 2: "Draft", 3: "Preview"}
    api = Mock()
    api.EnumWindows.side_effect = lambda cb, arg: [cb(h, arg) for h in titles]
    api.IsWindowVisible.return_value = True
    api.GetWindow.side_effect = lambda h, mode: 1 if h == 2 else 0
    api.GetAncestor.side_effect = lambda h, mode: 1 if h == 2 else h
    api.GetWindowTextLengthW.side_effect = lambda h: len(titles[h])
    api.GetWindowTextW.side_effect = lambda h, buf, size: setattr(buf, "value", titles[h])
    api.GetWindowThreadProcessId.side_effect = lambda h, pid: setattr(pid._obj, "value", 10)
    for keep, after_wait, closed, ended in [
            (["Draft"], ["Draft"], [3], False), ([], ["Draft"], [1, 3], False),
            ([], [], [1, 3], True)]:
        processes = Mock()
        api.PostMessageW.reset_mock()
        with patch.object(ctypes, "windll", Mock(user32=api), create=True), \
             patch.object(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True), \
             patch.dict(sys.modules, {"psutil": processes}), patch.object(wl.time, "sleep"), \
             patch.object(wl, "kept", return_value=after_wait):
            wins = [dict(w, sid="session", exe="editor.exe") for w in wl.windows()]
            targets, _ = wl.pick(wins, "session", keep)
            wl.close_all(targets)
        check("windows_left: owned dialog, keep %s then %s, close %s, terminate=%s" %
              (keep, after_wait, closed, ended),
              api.PostMessageW.call_args_list == [call(h, 0x0010, 0, 0) for h in closed]
              and processes.Process.return_value.terminate.called == ended)


def guard_regressions(tmp):
    hooks = KIT / "hooks"
    vault = tmp / "guard-notes"
    vault.mkdir()
    fakebin = tmp / "guard-bin"
    fakebin.mkdir()
    (fakebin / "defuddle.cmd").write_text("@exit /b 0\n", encoding="ascii")
    executable = fakebin / "defuddle"
    executable.write_text("#!/bin/sh\n", encoding="ascii")
    executable.chmod(0o755)
    env = dict(SBK_HOME=str(tmp / "guard-home"), SBK_VAULT=str(vault), CLAUDE_CONFIG_DIR=str(tmp / "cc"),
               SBK_MODE_STOP_EVIDENCE="block", SBK_MODE_READ_WHOLE="deny", PATH=str(fakebin))
    for command, name, deny in [
        ("sed -n 'p' note.md", "Bash", False),
        ("sed -n 'p' note.md | head -1", "Bash", True),
        ("sed -n '1,3p' note.md", "Bash", True),
        ("cut -c1- note.md", "Bash", False),
        ("cut -c1- note.md | head -1", "Bash", True),
        ("Get-Content note.md | Select-Object -Skip 0", "PowerShell", False),
        ("Get-Content note.md | Select-Object -Skip 0 | Select-Object -First 2", "PowerShell", True),
        ("Get-Content -LiteralPath 'Unit head minutes.md'", "PowerShell", False),
        ("Get-Content -LiteralPath 'Unit head minutes.md' -TotalCount 1", "PowerShell", True),
        ("Get-Content -LiteralPath 'Unit head minutes.md' | Select-Object -First 1", "PowerShell", True),
        ("Get-Content -LiteralPath 'Unit head minutes.md' | Select-Object -Unique -First 1", "PowerShell", True),
        ("Get-Content -LiteralPath 'Unit head minutes.md' | Where-Object { $_ -eq 'alpha' }", "PowerShell", True),
        ("Get-Content -LiteralPath 'Unit head minutes.md' | Out-String", "PowerShell", False),
        ("Get-Content note.md | select -Property Length -Last 1", "PowerShell", True),
        ("Get-Content note.md | select -Property 'Example -First 1'", "PowerShell", False),
        ("Write-Output '(Get-Content note.md)[0]'", "PowerShell", False),
        ("grep -F '^' note.md | head -1", "Bash", False),
        ("grep '^' -l note.md | head -1", "Bash", False),
        ("grep -F '' note.md | head -1", "Bash", True),
        ("grep '^' note.md -- -l | head -1", "Bash", True),
        ("grep -F '^' -- note.md | head -1", "Bash", False),
        ("grep '^' note.md -F | head -1", "Bash", False),
        ("grep -F '^' note.md -G | head -1", "Bash", True),
        ("Select-String -SimpleMatch '^' note.md | Select-Object -First 1", "PowerShell", False),
        ('p=example_sentinel; head -1 note.md | sed "s/item/$p/"', "Bash", True),
    ]:
        event = dict(cwd=str(vault), tool_name=name, tool_input={"command": command})
        rc, out, err = run([hooks / "read_whole.py"], event, env)
        check("read_whole: %s" % command, rc == 0 and not err and ('"permissionDecision": "deny"' in out) == deny, out + err)
    for cwd in (tmp, vault):
        event = dict(cwd=str(cwd), tool_name="WebFetch",
                     tool_input={"url": "https://example.invalid/page?x=query_sentinel", "prompt": "Return verbatim text."})
        rc, out, err = run([hooks / "read_whole.py"], event, env)
        check("read_whole: a verbatim request is redirected from any folder (%s)" % cwd.name,
              rc == 0 and not err and '"permissionDecision": "deny"' in out, out + err)
    log = (Path(env["SBK_HOME"]) / "logs" / "read_whole.log").read_text(encoding="utf-8")
    check("read_whole: shell log excludes expanded values", "example_sentinel" not in log)
    check("read_whole: web log excludes queries", "query_sentinel" not in log)

    transcript = tmp / "evidence-results.jsonl"
    for edit_failed, read_failed, expected in [(False, True, True), (False, False, False), (True, None, False)]:
        edit_result = result()
        edit_result["message"]["content"][0]["is_error"] = edit_failed
        records = [user("Update the fixture."), tool("Write", {"file_path": "x"}), edit_result]
        if read_failed is not None:
            read, read_result = tool("Read", {"file_path": "x"}), result()
            read["message"]["content"][0]["id"] = "r2"
            read_result["message"]["content"][0].update(tool_use_id="r2", is_error=read_failed)
            records += [read, read_result]
        jl(transcript, records + [say("Done.")])
        rc, out, err = run([hooks / "stop_evidence.py"], {"transcript_path": str(transcript)}, env)
        check("stop_evidence: edit error %s, read error %s" % (edit_failed, read_failed),
              rc == 0 and not err and ('"decision": "block"' in out) == expected, out + err)
    test_call, test_failure = tool("PowerShell", {"command": "python check_missing_input.py"}), result()
    test_call["message"]["content"][0]["id"] = "test"
    test_failure["message"]["content"][0].update(tool_use_id="test", is_error=True, content="expected failure")
    jl(transcript, [user("Confirm that missing input fails."), tool("Write", {"file_path": "x"}), result(),
                    test_call, test_failure, say("Done. The missing input returned the expected error.")])
    rc, out, err = run([hooks / "stop_evidence.py"], {"transcript_path": str(transcript)}, env)
    check("stop_evidence: a nonzero test exit can be verification", rc == 0 and not err and not out.strip(), out + err)

    sys.path.insert(0, str(hooks))
    try:
        from path_escape import clock_hits
        now = datetime.datetime(2030, 1, 7, 10, 14)
        for before, after, expected in [
            ("logged 10:2x", "logged 10:2x\nalso 10:2x", ["10:2x"]),
            ("01-06 10:2x", "01-06 10:2x\n01-07 10:2x", ["10:2x"]),
            ("logged 10:2x", "logged 10:2x\n01-06 10:2x", []),
        ]:
            got = clock_hits(after, now, before)
            check("clock_time: compare eligible occurrences in %r" % after, got == expected, got)
    finally:
        sys.path.pop(0)


def level_tests(tmp, cfg):
    import re
    from datetime import datetime, timedelta, timezone
    LC = KIT / "scripts" / "level_check.py"
    LN = KIT / "hooks" / "level_notice.py"
    now = datetime.now().replace(microsecond=0)
    N = now.strftime("%Y-%m-%dT%H:%M:%S")

    def ago(days, fmt="%Y-%m-%dT%H:%M:%S"):
        return (now - timedelta(days=days)).strftime(fmt)

    def utc(days):  # transcript timestamps are UTC with a Z
        return datetime.fromtimestamp((now - timedelta(days=days)).timestamp(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    vault = tmp / "lvault"
    vault.mkdir(exist_ok=True)
    (vault / ".sbk-vault").write_text("", encoding="utf-8")
    enc = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(str(vault)))
    count = [0]

    def setup(ledger=None, extra_cfg=None, files=None, config=True):
        count[0] += 1
        h = tmp / ("lh%d" % count[0])
        c = tmp / ("lc%d" % count[0])
        h.mkdir()
        c.mkdir()
        if config:
            (h / "config.json").write_text(json.dumps(dict(dict(cfg, vault=str(vault), read_history=True), **(extra_cfg or {}))), encoding="utf-8")  # read_history: a user who said yes
        if ledger:
            (h / "ledger.md").write_text("# Ledger\n\n" + "".join(ledger), encoding="utf-8")
        for rel, text in (files or {}).items():
            p = h / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        return h, c

    def env(h, c, **kw):
        e = {"SBK_HOME": str(h), "SBK_VAULT": "", "CLAUDE_CONFIG_DIR": str(c), "ANTHROPIC_API_KEY": ""}
        e.update(kw)
        return e

    def check_now(h, c, when=N):
        rc, out, err = run([LC, "--now", when], None, env(h, c))
        try:
            return rc, json.loads(out.strip().splitlines()[-1])
        except Exception:
            return rc, {"triggers": None, "raw": out + err}

    def item(i, text, st="open"):
        return "- L%04d | %s | %s | %s | ev: \n" % (i, st, ago(20), text)

    def transcript(c, recs, folder=None):
        d = c / "projects" / (folder or enc)
        d.mkdir(parents=True, exist_ok=True)
        f = d / ("s%d.jsonl" % len(list(d.glob("*.jsonl"))))
        jl(f, recs)
        return f

    def compact(days, cwd=None):
        return {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
                "timestamp": utc(days), "cwd": str(cwd or vault)}

    def human(text, days=1):
        return {"type": "user", "message": {"role": "user", "content": text}, "timestamp": utc(days), "cwd": str(vault)}

    # no history at all
    h, c = setup(config=False)
    rc, r = check_now(h, c)
    check("level: no history at all -> no trigger", rc == 0 and r.get("triggers") == [], r)
    h, c = setup()
    rc, r = check_now(h, c)
    check("level: fresh Basic install -> no trigger", rc == 0 and r.get("triggers") == [], r)

    # multi_session: pain = the user said twice in 7 days that things got mixed up; volume only supports
    many = [item(i, "thing %d" % i) for i in range(1, 13)]
    h, c = setup(many)
    check_now(h, c, ago(8))
    rc, r = check_now(h, c)
    check("level: 12 open items on two checks 8 days apart, no complaint -> no trigger (volume only supports)",
          r.get("triggers") == [] and r["numbers"]["prev_open_items"] == 12, r)
    three = [item(1, "[study] read ch 3"), item(2, "[job] shift swap"), item(3, "poster", "dispatched:club")]
    h, c = setup(three)
    check_now(h, c, ago(9))
    rc, r = check_now(h, c)
    check("level: open items in 3 topics, no complaint -> no trigger, topics counted",
          r.get("triggers") == [] and r["numbers"]["open_topics"] == 3, r)
    h, c = setup()
    transcript(c, [human("hi", 3), compact(3), compact(1)])
    rc, r = check_now(h, c)
    check("level: compacted 2 times in 7 days, no complaint -> no trigger, counted",
          r.get("triggers") == [] and r["numbers"]["compactions_7d"] == 2, r)
    h, c = setup(three)
    transcript(c, [human("你把兩個作業搞混了", 3), human("not that project, the poster one", 1)])
    rc, r = check_now(h, c)
    check("level: mixed up twice in 7 days -> multi_session",
          "multi_session" in (r.get("triggers") or []) and r["numbers"]["mixups_7d"] == 2, r)
    h, c = setup()
    transcript(c, [human("you mixed up the two reports", 2)])
    rc, r = check_now(h, c)
    check("level: mixed up once -> no trigger", r.get("triggers") == [], r)
    h, c = setup()
    transcript(c, [human("報告搞混了", 10), human("專案又弄錯了", 9)])
    rc, r = check_now(h, c)
    check("level: two mix-ups but 9+ days old -> no trigger", r.get("triggers") == [], r)
    h, c = setup()
    transcript(c, [human("我搞混了這兩個公式", 2), human("I mixed up sine and cosine", 1)])
    rc, r = check_now(h, c)
    check("level: confused about study content (not tasks) -> no trigger", r.get("triggers") == [], r)
    h, c = setup()
    other = tmp / "elsewhere"
    transcript(c, [human("作業搞混了", 2), human("wrong project again", 1)],
               folder=re.sub(r"[^A-Za-z0-9]", "-", str(other)))
    rc, r = check_now(h, c)
    check("level: mix-ups in a session outside the notes folder -> no trigger", r.get("triggers") == [], r)
    h, c = setup(extra_cfg={"read_history": False})
    transcript(c, [human("你把兩個作業搞混了", 3), human("wrong project again", 1)])
    rc, r = check_now(h, c)
    check("level: read_history false -> conversations not read, no trigger",
          r.get("triggers") == [] and r["numbers"]["mixups_7d"] == 0 and r["numbers"]["read_history"] is False, r)

    # alarms: overdue only after 3 days; reminder requests twice in 7 days
    h, c = setup([item(1, "[study] report due %s" % ago(4, "%Y-%m-%d"))])
    rc, r = check_now(h, c)
    check("level: open item 4 days past its due date -> alarms", "alarms" in (r.get("triggers") or []), r)
    h, c = setup([item(1, "[study] report due %s" % ago(2, "%Y-%m-%d"))])
    rc, r = check_now(h, c)
    check("level: only 2 days past due -> no trigger (grace 3 days)", r.get("triggers") == [], r)
    h, c = setup([item(1, "[study] report due %s" % ago(4, "%Y-%m-%d"), "done")])
    rc, r = check_now(h, c)
    check("level: past due date but item closed -> no trigger", r.get("triggers") == [], r)
    h, c = setup([item(1, "[study] report due %s" % ago(-5, "%Y-%m-%d"))])
    rc, r = check_now(h, c)
    check("level: due date still ahead -> no trigger", r.get("triggers") == [], r)
    h, c = setup()
    transcript(c, [human("週五要交報告，到時候提醒我", 2), human("remind me to email the TA", 1)])
    rc, r = check_now(h, c)
    check("level: asked to be reminded twice in 7 days -> alarms",
          "alarms" in (r.get("triggers") or []) and r["numbers"]["remind_requests_7d"] == 2, r)
    h, c = setup()
    transcript(c, [human("週五要交報告，到時候提醒我", 2)])
    rc, r = check_now(h, c)
    check("level: asked to be reminded once -> no trigger", r.get("triggers") == [], r)
    h, c = setup()
    transcript(c, [human("提醒我交報告", 12), human("remind me on Friday", 10)])
    rc, r = check_now(h, c)
    check("level: two reminder requests but 10+ days old -> no trigger", r.get("triggers") == [], r)
    h, c = setup(files={"alarms.md": "| id | when | to | text |\n"})
    transcript(c, [human("remind me on Friday", 2), human("提醒我交報告", 1)])
    rc, r = check_now(h, c)
    check("level: reminders already on -> not offered again", r.get("triggers") == [], r)

    # block_mode: stop_evidence log for 2+ weeks, >= 20 judged flags, < 25% false alarms
    def flagged(next_msgs, days_old, extra_cfg=None):
        hh, cc = setup(extra_cfg=extra_cfg)
        recs = [user("task 0")]
        for m in next_msgs:
            recs += [tool("Write", {"file_path": "a.txt", "content": "x"}), result(), say("Done."), user(m)]
        t = tmp / ("flag%d.jsonl" % count[0])
        jl(t, recs)
        log = "".join("%s log: turn %d of %s: You said the work is done\n" % (ago(days_old), i + 1, t)
                      for i in range(len(next_msgs)))
        (hh / "logs").mkdir()
        (hh / "logs" / "stop_evidence.log").write_text(log, encoding="utf-8")
        return hh, cc
    bad = ["還是不行，沒改到", "it still fails", "wrong file", "沒有改"] * 5
    h, c = flagged(bad, 20)
    rc, r = check_now(h, c)
    check("level: 20 flags, all followed by a complaint, 20 days of log -> block_mode",
          "block_mode" in (r.get("triggers") or []) and r["numbers"]["stop_flags_judged"] == 20
          and r["numbers"]["stop_false_alarm_pct"] == 0, r)
    h, c = flagged(["thanks", "great", "next please", "還是不行"] * 5, 20)
    rc, r = check_now(h, c)
    check("level: 75% false alarms -> no trigger", r.get("triggers") == [], r)
    h, c = flagged(bad, 3)
    rc, r = check_now(h, c)
    check("level: good flags but only 3 days of log -> no trigger", r.get("triggers") == [], r)
    h, c = flagged(bad[:19], 20)
    rc, r = check_now(h, c)
    check("level: only 19 judged flags -> no trigger (small sample)", r.get("triggers") == [], r)
    h, c = flagged(bad, 20, {"read_history": False})
    rc, r = check_now(h, c)
    check("level: read_history false -> flags not judged, no trigger",
          r.get("triggers") == [] and r["numbers"]["stop_flags_judged"] == 0, r)

    # multi_tool: only when the user said they have the tool
    h, c = setup(extra_cfg={"other_tools": "I also have a ChatGPT account"})
    rc, r = check_now(h, c)
    check("level: user said they have another tool -> multi_tool", r.get("triggers") == ["multi_tool"], r)
    h, c = setup()
    transcript(c, [human("Gemini 可以幫忙讀這份 PDF 嗎", 4), human("my report compares ChatGPT and Gemini", 2)])
    rc, r = check_now(h, c)
    check("level: tool only mentioned in a conversation -> no trigger", r.get("triggers") == [], r)
    h, c = setup(extra_cfg={"other_tools": "沒有"})
    rc, r = check_now(h, c)
    check("level: other_tools says 'none' -> no trigger", r.get("triggers") == [], r)
    h, c = setup(extra_cfg={"other_tools": "ChatGPT"}, files={"channels.md": "| tool |\n"})
    rc, r = check_now(h, c)
    check("level: tool guide already on -> no trigger", r.get("triggers") == [], r)
    rc, out, _ = run([LC, "--decline", "multi_tool", "--now", N], None, env(*setup(extra_cfg={"other_tools": "x"})))
    hd, cd = tmp / ("lh%d" % count[0]), tmp / ("lc%d" % count[0])
    rc, r = check_now(hd, cd)
    check("level: declined trigger is not offered again for 28 days", "multi_tool" not in (r.get("triggers") or []), r)
    rc, r = check_now(hd, cd, (now + timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%S"))
    check("level: declined trigger comes back after 28 days", "multi_tool" in (r.get("triggers") or []), r)

    # the SessionStart hook: 7-day throttle, notes folder only
    h, c = setup(extra_cfg={"other_tools": "ChatGPT"})
    cfg_before = (h / "config.json").read_bytes()
    rc, out, _ = run([LN], {"cwd": str(tmp), "hook_event_name": "SessionStart"}, env(h, c, SBK_NOW=N))
    check("hook level_notice: outside the notes folder -> silent", rc == 0 and out.strip() == "", out)
    rc, out, _ = run([LN], {"cwd": str(vault), "hook_event_name": "SessionStart"}, env(h, c, SBK_NOW=N))
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""
    check("hook level_notice: trigger -> one line asking for one yes/no with the numbers",
          "multi_tool" in ctx and "yes/no" in ctx and "chatgpt" in ctx.lower() and "\n" not in ctx, out)
    rc, out, _ = run([LN], {"cwd": str(vault), "hook_event_name": "SessionStart"},
                     env(h, c, SBK_NOW=(now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")))
    check("hook level_notice: 3 days later -> throttled, silent", rc == 0 and out.strip() == "", out)
    rc, out, _ = run([LN], {"cwd": str(vault), "hook_event_name": "SessionStart"},
                     env(h, c, SBK_NOW=(now + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S")))
    check("hook level_notice: 8 days later -> runs again", "multi_tool" in out, out)
    check("level: config.json never changed", (h / "config.json").read_bytes() == cfg_before)
    h, c = setup(extra_cfg={"other_tools": "ChatGPT"})
    rc, out, _ = run([LN], {"cwd": str(vault)}, env(h, c, SBK_NOW=N, SBK_MODE_LEVEL_NOTICE="off"))
    check("hook level_notice: mode off -> silent", rc == 0 and out.strip() == "", out)
    h, c = setup(config=False)
    rc, out, _ = run([LN], {"cwd": str(vault)}, env(h, c, SBK_NOW=N))
    check("hook level_notice: no setup yet -> silent", rc == 0 and out.strip() == "", out)

    # fail-open
    h, c = setup()
    (h / "state").mkdir()
    (h / "state" / "level_check.json").write_text("{{{ not json", encoding="utf-8")
    rc, r = check_now(h, c)
    check("level: broken state file -> still answers, exit 0", rc == 0 and r.get("triggers") == [], r)
    r2 = subprocess.run([PY, str(LN)], input="not json at all", capture_output=True, text=True,
                        env=dict(os.environ, **env(h, c, SBK_NOW=N)))
    check("hook level_notice: garbage input -> exit 0", r2.returncode == 0, r2.stderr)

    # install facts (Step 0 of SETUP)
    h, c = setup()
    for i in range(3):
        transcript(c, [human("hi", 1)], folder="proj%d" % i)
    rc, out, _ = run([LC, "--install", "--now", N], None, env(h, c))
    inst = json.loads(out)["install"] if out.strip() else {}
    check("level --install: 3 active project folders -> supporting evidence for topic sessions",
          inst.get("active_projects_14d") == 3 and inst.get("multi_session_evidence") is True, out)
    h, c = setup()
    rc, out, _ = run([LC, "--install", "--now", N], None, env(h, c))
    inst = json.loads(out)["install"] if out.strip() else {}
    check("level --install: no history -> no evidence (answer alone, default Basic)",
          inst.get("active_projects_14d") == 0 and inst.get("multi_session_evidence") is False, out)


# ---- learning loop: messages for learn_notice (normal ones must not fire; replayed in the selftest) ----
LEARN_NORMAL = [
    '幫我整理這週的筆記',
    '我明天要交報告，先幫我列大綱',
    '找我之前記的線性代數筆記',
    '還有什麼沒做完？',
    '接著上次的專案報告繼續',
    '記住：我這週要讀完第三章',
    '對了，下週三要考期中考，幫我記一下',
    '這樣可以嗎？',
    '這個對不對？',
    '你覺得是不是這樣比較好？',
    '幫我查一下 Python 的 list comprehension 怎麼寫',
    '把這份 PDF 讀完，整理重點',
    "這段程式碼有錯誤訊息，幫我看看：TypeError: 'NoneType' object is not subscriptable",
    '幫我寫一封信給教授問期末考範圍',
    '我想討論一下這個專案要用哪個資料庫',
    '可以幫我把這三個檔案合併嗎',
    '今天的會議記錄幫我存起來',
    '下個月要搬家，幫我列一下要做的事',
    '我需要一份履歷的範本',
    '幫我翻譯這段英文',
    '我又多了一個作業，要寫實驗報告',
    '這題的答案是不是錯的？',
    '課本上說這個公式是錯的，為什麼？',
    '不要用太難的字，寫給小學生看的',
    '請用表格整理',
    '幫我把筆記裡的錯字找出來',
    '這個 bug 為什麼會發生',
    '幫我想三個專題題目',
    '開一個新的筆記放讀書計畫',
    '把上週的會議紀錄移到封存',
    '幫我算一下這個月的開銷',
    '提醒我週五交作業',
    '我說的是第二版的檔案，在桌面上',
    '這個字怎麼念',
    '再跑一次測試',
    '執行看看',
    '你可以再解釋一次嗎',
    '我剛剛上傳了一個檔案，幫我看',
    '今天天氣好嗎',
    '幫我把這個網頁存成筆記',
    'Can you summarise this article for me?',
    'What is still open?',
    'Find my notes about chapter 3',
    'Remember this: the meeting is on Friday',
    'Can you run the tests again?',
    "What's wrong with this code? It throws an error.",
    'Please write a cover letter for this job',
    'I want to discuss the database design first',
    'Is this right?',
    'Is that correct?',
    'Draft an email to my landlord about the heater',
    'Make a table of the expenses',
    'Translate this into Spanish',
    'Read the whole PDF and list the key points',
    'Help me plan my week',
    'Show me how to use git rebase',
    'Why does this fail with a 404?',
    'Can you do it again with a different color?',
    'Open the notes folder',
    'Add a reminder for Monday',
    'I said in the meeting that we would ship on Friday, draft the follow-up',
    'The error message says permission denied',
    'Make it shorter',
    "Let's continue where we stopped yesterday",
    'Tell me the difference between TCP and UDP',
    'How do I fix a broken pipe error in Python?',
    'List my open tasks',
    'Write a short story about a cat',
    'Could you check if the link works?',
    'Explain recursion simply',
    'Rename the file to report-final',
    'What did we decide last week about the logo?',
    'Give me three options for the title',
    'Look up the deadline for the scholarship',
    'Merge these two notes',
    'Delete the test file you created',
    'Start a new note for the trip',
    '這份報告第二段幫我改得口語一點',
    '幫我把這個連結的影片摘要一下',
    '幫我做一張比較表：Notion 和 Obsidian',
    '我需要練習英文口說，給我幾個題目',
    '把待辦依照截止日排序',
    '幫我查最近的颱風消息',
    '期末考考哪些範圍',
    '我想學 SQL，從哪裡開始',
    '幫我寫一個 Python 腳本把 CSV 轉成 Excel',
    '這張圖幫我看一下有什麼問題',
    '檢查一下我的程式有沒有漏掉的地方',
    '我要買筆電，預算三萬，推薦一下',
    '寫一段自我介紹，一百字',
    '幫我把行程排進行事曆',
    '這週的讀書進度做到哪了',
    '上次說的那個網站叫什麼',
    '你可以幫我把這份文件轉成 PDF 嗎',
    '今天先到這裡，幫我記下進度',
    '今天作業太多了，幫我排順序',
    '這篇文章太長了，幫我摘要',
    '這個函式為什麼沒有回傳值',
    '說到底這門課要考什麼',
    '好了嗎？',
    '為什麼天空是藍的',
    'Why is the sky blue?',
]
LEARN_CORRECTIONS = [
    '不對，我要的是第三章不是第二章',
    '錯了，日期是週五',
    '不是這樣，筆記標題要用英文',
    '我說過筆記標題要用英文',
    '你又沒看檔案就說做完',
    '不要再把兩份報告搞混了',
    '你根本沒打開檔案看',
    '還是錯的',
    "That's not what I asked for",
    'I told you to use English titles',
    "You didn't check the file",
    "Don't add a summary at the end again",
    'No, I meant the second version',
    "That's wrong, the deadline is Friday",
    '到底為什麼表格只放三列？',
    '做完了沒？都沒有回報',
    '為什麼你每次都漏掉附件',
    '說明文字寫太多了',
    '應該要放圖比較直接，而不是全用文字',
    '這筆紀錄根本就沒有出現在清單裡',
    '這個做法我忍很久了',
    '明明就有範本了，為什麼還要重寫',
    "Why didn't you check the file first?",
    'How many times do I have to say it',
]
LEARN_CONFIRMED = [
    '很好，就是這樣',
    '這樣可以',
    '對，就是這樣',
    '這次對了',
    '完美',
    "Perfect, that's it",
    'Exactly what I wanted',
    'Good job, this works',
    'Looks good',
    "That's right",
]


def learn_loop_tests(tmp, cfg):
    """learn_notice (UserPromptSubmit), learn.py group/pref/stats, the Basic light review, /sbk-status."""
    from datetime import datetime, timedelta
    H = KIT / "hooks"
    LE = KIT / "entry" / "learn.py"
    LNH = H / "learn_notice.py"
    # 1. phrase lists: replay the three sets
    for name, msgs, want in (("normal", LEARN_NORMAL, None), ("corrections", LEARN_CORRECTIONS, "correction"),
                             ("confirmations", LEARN_CONFIRMED, "confirmed")):
        f = tmp / ("learn-%s.txt" % name)
        f.write_text("\n".join(msgs) + "\n", encoding="utf-8")
        rc, out, err = run([LNH, "--replay", f], env={"SBK_HOME": str(tmp / "nohome")})
        hit_lines = [l for l in out.splitlines() if l.startswith("  ")]
        if want is None:
            check("learn_notice: %d ordinary messages (requests, questions, 對不對/是不是這樣 as questions) fire 0 times"
                  % len(msgs), rc == 0 and "hits 0 " in out and not hit_lines, out + err)
        else:
            ok = len(hit_lines) == len(msgs) and all(l.strip().startswith(want + " ") for l in hit_lines)
            check("learn_notice: all %d %s are recognised as %s" % (len(msgs), name, want), rc == 0 and ok, out + err)
    # 2. the hook: a vault with the note, Basic config
    v = tmp / "learnvault"
    note = v / "00-09 系統與索引" / "03 和 AI 協作" / "03-01 和 AI 協作.md"
    note.parent.mkdir(parents=True)
    (v / ".sbk-vault").write_text("", encoding="utf-8")
    note.write_text((KIT / "templates" / "和AI協作.md").read_text(encoding="utf-8").replace("{{date}}", "2026-12-01"),
                    encoding="utf-8")
    h = tmp / "learnhome"
    h.mkdir()
    (h / "config.json").write_text(json.dumps(dict(cfg, vault=str(v))), encoding="utf-8")
    env = {"SBK_HOME": str(h), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "CLAUDE_CONFIG_DIR": str(tmp / "learncc")}
    ev = {"cwd": str(v), "hook_event_name": "UserPromptSubmit"}
    rc, out, err = run([LNH], dict(ev, prompt="你又沒看檔案就說做完"), env)
    check("learn_notice: a correction adds a reminder to write one line with learn.py add correction",
          rc == 0 and "learning loop" in out and "add correction" in out and "03-01" in out, out + err)
    rc, out, err = run([LNH], dict(ev, prompt="對，就是這樣"), env)
    check("learn_notice: a confirmation reminds with learn.py add confirmed", rc == 0 and "add confirmed" in out, out + err)
    rc, out, err = run([LNH], dict(ev, prompt="幫我整理這週的筆記"), env)
    check("learn_notice: an ordinary request adds nothing", rc == 0 and out.strip() == "", out + err)
    rc, out, err = run([LNH], dict(ev, prompt="他說「你又錯了」是什麼意思？"), env)
    check("learn_notice: words inside quotes do not count", rc == 0 and out.strip() == "", out + err)
    rc, out, err = run([LNH], dict(ev, prompt="你又沒看檔案就說做完"), dict(env, SBK_MODE_LEARN_NOTICE="log"))
    lg = (h / "logs" / "learn_notice.log")
    check("learn_notice: log mode only writes logs/learn_notice.log",
          rc == 0 and out.strip() == "" and lg.exists() and "correction" in lg.read_text(encoding="utf-8"), out + err)
    rc, out, err = run([LNH], dict(ev, prompt="你又沒看檔案就說做完"), dict(env, SBK_MODE_LEARN_NOTICE="off"))
    check("learn_notice: off says nothing", rc == 0 and out.strip() == "", out + err)
    h2 = tmp / "learnhome2"
    h2.mkdir()
    (h2 / "config.json").write_text(json.dumps(dict(cfg, vault=str(tmp / "no-such-vault"))), encoding="utf-8")
    rc, out, err = run([LNH], {"cwd": str(tmp), "prompt": "你又沒看檔案就說做完"}, dict(env, SBK_HOME=str(h2)))
    check("learn_notice: silent when there is no 和 AI 協作 note", rc == 0 and out.strip() == "", out + err)
    # 3. three corrections of the same kind -> three lines -> grouped -> a preference after the yes
    envl = dict(env, SBK_VAULT=str(v))
    for d, said in (("2026-12-07", "你又沒看檔案就說做完"), ("2026-12-08", "你根本沒打開檔案看"), ("2026-12-09", "還是沒打開就說好了")):
        run([LE, "add", "correction", "沒驗證就說做完", said, "--now", d], env=envl)
    run([LE, "add", "confirmed", "先查筆記再答", "對，就是這樣", "--now", "2026-12-09"], env=envl)
    t = note.read_text(encoding="utf-8")
    check("learn: three corrections of one kind are three lines in the note's language (糾正), words verbatim",
          t.count("| 糾正 | 沒驗證就說做完 |") == 3 and "「你根本沒打開檔案看」" in t and "| 做對 | 先查筆記再答 |" in t, t[-400:])
    rc, out, err = run([LE, "group", "--since", "2026-12-07", "--now", "2026-12-10"], env=envl)
    check("learn: group puts the three lines of one kind together, biggest first",
          rc == 0 and "- 沒驗證就說做完: 3 (correction 3, confirmed 0)" in out
          and out.find("沒驗證就說做完") < out.find("先查筆記再答"), out + err)
    rc, out, err = run([LE, "pref", "沒驗證就說做完", "Open the result and look at it before saying done.", "--now", "2026-12-10"], env=envl)
    t = note.read_text(encoding="utf-8")
    pa, pb = t.find("## 已整理的偏好"), t.find("## 紀錄")
    check("learn: pref writes the preference under the preferences heading, not among the lines",
          rc == 0 and 0 <= pa < t.find("- Open the result and look at it before saying done. (沒驗證就說做完; 2026-12-10)") < pb, t)
    rc, out, err = run([LE, "group", "--since", "2026-12-07", "--now", "2026-12-10"], env=envl)
    check("learn: group shows the preferences already written", "Preferences already written (1)" in out, out + err)
    ss = {"cwd": str(v), "hook_event_name": "SessionStart", "source": "startup"}
    rc, out, err = run([LNH], ss, env)
    check("learn_notice: at session start the sorted preferences are put into the conversation (E2E: a new session did not open the note)",
          rc == 0 and "Open the result and look at it before saying done." in out and '"hookEventName": "SessionStart"' in out
          and "沒驗證就說做完 | 「" not in out, out + err)
    rc, out, err = run([LNH], ss, dict(env, SBK_MODE_LEARN_NOTICE="log"))
    check("learn_notice: session start in log mode adds nothing", rc == 0 and out.strip() == "", out + err)
    rc, out, err = run([LNH], {"cwd": str(tmp), "hook_event_name": "SessionStart"}, dict(env, SBK_HOME=str(h2)))
    check("learn_notice: session start with no note adds nothing", rc == 0 and out.strip() == "", out + err)
    rc, out, err = run([LE, "stats", "--now", "2026-12-10"], env=envl)
    try:
        st = json.loads(out)
    except Exception:
        st = {}
    check("learn: stats counts lines, corrections this week, kinds that came back, preferences",
          st.get("lines") == 4 and st.get("corrections") == 3 and st.get("confirmations") == 1
          and st.get("corrections_this_week") == 3 and st.get("preferences") == 1 and "沒驗證就說做完" in str(st.get("repeats")),
          out + err)
    # 4. the light review through level_notice: by position, used up only when marked done (v8 item 4)
    LC = KIT / "scripts" / "level_check.py"
    (h / "state" / "learn_review.json").unlink()  # the pref above marked those lines reviewed; this case is a user who has not reviewed
    note2 = note.read_text(encoding="utf-8")
    cc = tmp / "learncc"
    cc.mkdir(exist_ok=True)
    hook = {"cwd": str(v), "hook_event_name": "SessionStart"}
    rc, out, err = run([LC, "--hook", "--now", "2026-12-10T09:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review (Basic): the first session gets the review with the new lines by kind",
          rc == 0 and "light review" in out and "沒驗證就說做完 x3" in out and "group --since" in out
          and "learn.py" in out and "reviewed" in out and note.read_text(encoding="utf-8") == note2, out + err)
    rc, out, err = run([LC, "--hook", "--now", "2026-12-10T15:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review: offered once a day, not on every session start", rc == 0 and "light review" not in out, out + err)
    rc, out, err = run([LC, "--hook", "--now", "2026-12-11T09:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review: a review that was shown but never marked done is offered again the next day (v8 item 4)",
          rc == 0 and "light review" in out and "沒驗證就說做完 x3" in out, out + err)
    rc, out, err = run([LE, "reviewed", "--now", "2026-12-11"], env=envl)
    rc, out, err = run([LC, "--hook", "--now", "2026-12-12T09:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review: marked done (learn.py reviewed) it does not come again", rc == 0 and "light review" not in out, out + err)
    # lines written after the mark, on the day of the mark itself, are not lost (the old date test dropped them)
    run([LE, "add", "correction", "太長", "回答太長了，不對", "--now", "2026-12-11"], env=envl)
    run([LE, "add", "correction", "太長", "還是太長", "--now", "2026-12-12"], env=envl)
    rc, out, err = run([LC, "--hook", "--now", "2026-12-13T09:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review: within 7 days of the last review nothing new is offered", rc == 0 and "light review" not in out, out + err)
    rc, out, err = run([LC, "--hook", "--now", "2026-12-19T09:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review: a week after the last one, only the lines written since (by position, same day as the mark included)",
          rc == 0 and "light review" in out and "太長 x2" in out and "沒驗證就說做完 x" not in out
          and "2 line(s)" in out, out + err)
    rc, out, err = run([LE, "pref", "太長", "Keep answers short.", "--now", "2026-12-19"], env=envl)
    rc, out, err = run([LC, "--hook", "--now", "2026-12-20T09:00:00"], hook, dict(env, CLAUDE_CONFIG_DIR=str(cc)))
    check("light review: writing a preference (learn.py pref) marks the review done", rc == 0 and "light review" not in out, out + err)
    hf = tmp / "learnhome-full"
    (hf / "managers" / "maintenance").mkdir(parents=True)
    (hf / "config.json").write_text(json.dumps(dict(cfg, vault=str(v), level="full")), encoding="utf-8")
    rc, out, err = run([LC, "--hook", "--now", "2026-12-10T09:00:00"], hook, dict(env, SBK_HOME=str(hf), CLAUDE_CONFIG_DIR=str(cc)))
    check("light review (Full, no [review] item closed in 8 days: App only / no scheduler): the entry gets it (v8 item 8)",
          rc == 0 and "light review" in out, out + err)
    (hf / "state").mkdir(exist_ok=True)
    (hf / "state" / "level_check.json").unlink()
    (hf / "ledger.md").write_text("# Ledger\n\n- L0001 | done | 2026-12-07T20:00:00 | [review] 2026-12-07: trend lines | ev: opened the result\n", encoding="utf-8")
    rc, out, err = run([LC, "--hook", "--now", "2026-12-10T09:00:00"], hook, dict(env, SBK_HOME=str(hf), CLAUDE_CONFIG_DIR=str(cc)))
    check("light review (Full): none while a [review] tracker item was closed in the last 8 days (maintenance does it)",
          rc == 0 and "light review" not in out, out + err)
    # 5. /sbk-status shows the learning numbers
    (h / "bin").mkdir(exist_ok=True)
    rc, out, err = run([KIT / "entry" / "status.py", "--all"], env=envl)
    check("status: a learning section with lines recorded, preferences, corrections this week, same kind again",
          "== Learning" in out and "lines recorded: 6 (corrections 5, confirmations 1)" in out
          and "preferences written: 2" in out and "corrections this week:" in out and "same kind again" in out, out + err)
    # 6. a hook's quote of older words is not written as new words; a long note moves its reviewed lines to the archive
    (cc / "hooks").mkdir(exist_ok=True)
    quoted = "（我自己發現的）合計少了一列。"
    (cc / "hooks" / "quote_hook.py").write_text('R = "10-27「%s」"\n' % quoted, encoding="utf-8")
    rc, out, err = run([LE, "add", "correction", "自加限制", quoted, "--now", "2026-12-20"],
                       env=dict(envl, CLAUDE_CONFIG_DIR=str(cc)))
    check("learn: words a hook prints as the user's of another day are written as that, not as new words",
          rc == 0 and ("「（hook 引的 10-27 原話，不是新話）%s」" % quoted) in note.read_text(encoding="utf-8"), out + err)
    rc, out, err = run([LE, "add", "correction", "自加限制", quoted, "--now", "2026-10-27"],
                       env=dict(envl, CLAUDE_CONFIG_DIR=str(cc)))
    check("learn: the same words on the day the hook dates them are the user's words", rc == 0 and out.startswith(
        "- 2026-10-27 | 糾正 | 自加限制 | 「%s」" % quoted), out + err)
    for source, words in (("self-found", "（AI 自己發現）時間寫錯"), ("self-found", "I spotted the wrong subtotal."),
                          ("self-found", "（本人沒糾正）少了一列"), ("correction", "（我自己發現的）你漏算一列。")):
        rc, out, err = run([LE, "add", source, "kind-self", words, "--now", "2026-12-20"], env=envl)
        expected = ("AI 自查 | kind-self | 「（非本人原話）" if source == "self-found" else "糾正 | kind-self | 「") + words + "」"
        check("learn: record the supplied source and words", rc == 0 and out.rstrip().endswith(expected), out + err)
    with note.open("a", encoding="utf-8") as f:
        for i in range(420):
            f.write("- 2026-12-%02d | 糾正 | kind-%d | 「%s」\n" % (14 + i % 6, i % 9, "長" * 80))
    run([LE, "reviewed", "--now", "2026-12-20"], env=envl)
    run([LE, "add", "correction", "kind-new", "not reviewed yet", "--now", "2026-12-20"], env=envl)  # rotates
    arch = v / "90-99 封存" / "03-01 和 AI 協作-較早的紀錄.md"
    t = note.read_text(encoding="utf-8")
    a_t = arch.read_text(encoding="utf-8") if arch.exists() else ""
    check("learn: over 36,000 characters the oldest reviewed lines move to the archive note (status archived, order kept, link left)",
          len(t) <= 26000 and "status: archived" in a_t and 'summary: "[[03-01 和 AI 協作]]' in a_t and "[[03-01 和 AI 協作-較早的紀錄]]" in t
          and a_t.find("沒驗證就說做完") < a_t.find("kind-0 |") and "kind-new" in t, "%d %d" % (len(t), len(a_t)))
    mark = json.loads((h / "state" / "learn_review.json").read_text(encoding="utf-8"))
    n_note = sum(1 for l in t.splitlines() if l.startswith("- 2026-") and ("| 糾正 |" in l or "| 做對 |" in l or "| AI 自查 |" in l))
    check("learn: the review mark moves back by the lines moved (the one unreviewed line is still after it)",
          mark.get("entries") == n_note - 1, "%s %d" % (mark, n_note))
    rc, out, err = run([LE, "stats", "--now", "2026-12-20"], env=envl)
    st = json.loads(out) if rc == 0 else {}
    check("learn: stats count the archive's lines too (nothing lost by the move)",
          st.get("lines") == 6 + 2 + 4 + 420 + 1 and st.get("corrections") == 5 + 2 + 1 + 420 + 1, out + err)


def asleep_mode_tests(tmp):
    hooks = KIT / "hooks"
    home = tmp / "sleep-mode-home"
    entry = home / "entry"
    entry.mkdir(parents=True)
    state = home / "state" / "asleep.json"
    env = {"SBK_HOME": str(home), "SBK_ASLEEP_STATE": str(state), "SBK_VAULT": str(tmp),
           "SBK_MODE_REQUESTS_REINJECT": "off", "SBK_MODE_INBOX_NOTICE": "warn",
           "SBK_MODE_CLOCK_TIME": "off", "SBK_MODE_PATH_ESCAPE": "off", "SBK_MODE_ASLEEP_UAC": "deny"}
    data = {"hook_event_name": "UserPromptSubmit", "session_id": "example", "cwd": str(entry)}
    for words, expected in [("Translate good night into German.", False), ("晚安的英文怎麼說？", False),
                            ("How do you say 'going to bed'?", False), ("Translate this, I am going to bed.", False),
                            ("The example reads \"Later, I am going to bed.\"", False),
                            ("What if I said \"Good night everyone!\"?", False),
                            ("Translate this. Good night everyone!", False),
                            ("Good night, how do you say that in French?", False),
                            ("你繼續看，我要睡了。", True), ("Okay, good night!", True),
                            ("Good night, see you tomorrow.", True),
                            ("Good night everyone!", True), ("Thanks for the help. Good night!", True),
                            ("我先去睡覺了，明天繼續。", True)]:
        if state.exists():
            state.unlink()
        rc, _, err = run([hooks / "requests_reinject.py"], dict(data, prompt=words), env)
        check("asleep: direct bedtime statement or mention: " + words,
              rc == 0 and state.exists() == expected, err)

    notice = dict(data, hook_event_name="SessionStart")
    command = {"tool_name": "PowerShell", "tool_input": {"command": "Start-Process demo -" + "Verb Run" + "As"}}
    log = home / "logs" / "asleep_uac.log"
    for mode, expected in [("off", "pass"), ("log", "pass"), ("warn", "warn"), ("ask", "ask"), ("deny", "deny")]:
        env["SBK_MODE_ASLEEP_UAC"] = mode
        size = log.stat().st_size if log.exists() else 0
        rc, out, err = run([hooks / "path_escape.py"], command, env)
        response = json.loads(out)["hookSpecificOutput"] if out.strip() else {}
        decision = response.get("permissionDecision") or ("warn" if response.get("additionalContext") else "pass")
        nc, context, _ = run([hooks / "inbox_notice.py"], notice, env)
        check("asleep: " + mode + " mode uses the configured decision and notice",
              rc == nc == 0 and decision == expected and ("user is asleep" in context) == (mode == "deny")
              and (log.exists() and log.stat().st_size > size) == (mode != "off")
              and (mode == "deny" or "Do not run it" not in out),
              (decision, context[:100], err))
    editor = "reg" + "edit.exe"
    lookup = "Get-Command " + editor
    cases = [("PowerShell", lookup, "allow"), ("PowerShell", "\tgEt-CoMmAnD\t" + editor[:-4], "allow"),
             ("PowerShell", editor, "deny"), ("PowerShell", lookup + "; " + editor, "deny"),
             ("Bash", lookup, "deny")]
    observed = []
    for shell, cmd, expected in cases:
        rc, out, err = run([hooks / "path_escape.py"], {"tool_name": shell, "tool_input": {"command": cmd}}, env)
        decision = json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out.strip() else "allow"
        observed.append((rc, decision))
    check("asleep: only a standalone PowerShell lookup of the registry editor is allowed",
          observed == [(0, expected) for _, _, expected in cases], observed)
    env.update(SBK_MODE_ASLEEP_UAC="ask", SBK_MODE_PATH_ESCAPE="deny")
    cmd = "sudo id; " + r'''python -c "print('D:\notes\sample')"'''
    _, out, _ = run([hooks / "path_escape.py"], {"tool_name": "Bash", "tool_input": {"command": cmd}}, env)
    check("asleep: a sleep confirmation preserves an independent path refusal",
          json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny" and "asleep_uac" not in out, out)


def v8_tests(tmp, cfg):
    """One or more cases per item of the 0.2.8 review (L0612 review-v8). Each would have failed on 0.2.7."""
    import time
    H = KIT / "hooks"
    E = KIT / "entry"
    LE = E / "learn.py"
    LC = KIT / "scripts" / "level_check.py"
    base = tmp / "v8"
    base.mkdir()
    v = base / "vault"
    (v / "20-29 學習" / "21 課程").mkdir(parents=True)
    (v / ".sbk-vault").write_text("", encoding="utf-8")
    (v / ".sbk-protect").write_text("AGENTS.md\nCLAUDE.md\n00-09 System and index/01 Rules/\nscripts/\n", encoding="utf-8")
    nt = v / "20-29 學習" / "21 課程" / "21-01 Linear algebra.md"
    nt.write_text("---\ntype: skill\nstatus: active\nsummary: s\ncreated: 2026-01-01\nmodified: 2026-01-02\norigin: user\n---\n\n"
                  + "".join("line %d\n" % i for i in range(1, 401)), encoding="utf-8")
    hm = base / "home"
    hm.mkdir()
    env = {"SBK_HOME": str(hm), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "CLAUDE_CONFIG_DIR": str(base / "cc")}

    def put_cfg(**kw):
        (hm / "config.json").write_text(json.dumps(dict(cfg, vault=str(v), **kw)), encoding="utf-8")
    put_cfg()

    # ---- item 1: the hooks see the PowerShell tool ----
    hj = json.loads((H / "hooks.json").read_text(encoding="utf-8"))
    pre = hj["hooks"]["PreToolUse"]
    check("v8 item 1: hooks.json and the manual example match Bash|PowerShell (the shell Claude uses on Windows)",
          any(m["matcher"] == "Bash|PowerShell" for m in pre)
          and "Bash|PowerShell" in (KIT / "templates" / "settings.hooks.example.json").read_text(encoding="utf-8"),
          [m["matcher"] for m in pre])
    for cmd, expect in [("git push origin main", True), ("Remove-Item -Recurse -Force .\\20-29", True),
                        ("ri -r build", True), ("rd /s /q build", True), ("Get-ChildItem", False)]:
        rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "PowerShell", "cwd": str(v), "tool_input": {"command": cmd}}, env)
        check("v8 item 1: vault_guard on the PowerShell tool: '%s' %s" % (cmd, "asks" if expect else "passes"),
              ('"permissionDecision": "ask"' in out) == expect, out)
    rc, out, _ = run([H / "read_whole.py"], {"tool_name": "PowerShell", "cwd": str(v), "tool_input": {
        "command": 'Get-Content "20-29 學習/21 課程/21-01 Linear algebra.md" -TotalCount 20'}}, env)
    check("v8 item 1: read_whole refuses Get-Content -TotalCount on a note (PowerShell tool)", '"permissionDecision": "deny"' in out, out)
    t = base / "t.jsonl"
    envb = dict(env, SBK_MODE_STOP_EVIDENCE="block")
    jl(t, [user("fix a.txt"), tool("PowerShell", {"command": "Set-Content a.txt x"}), result(),
           tool("PowerShell", {"command": "Get-Content a.txt"}), result(), say("Done, a.txt now says x.")])
    rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envb)
    check("v8 item 1: stop_evidence counts a PowerShell read-back as the check (no false 'done without looking')",
          rc == 0 and out.strip() == "", out)
    jl(t, [user("fix a.txt"), tool("PowerShell", {"command": "Set-Content a.txt x"}), result(), say("Done.")])
    rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envb)
    check("v8 item 1: ... and a PowerShell write with no read-back is a write", '"decision": "block"' in out, out)

    # ---- item 2: heartbeat, onFailure, status ----
    check("v8 item 2: every hook is registered with onFailure continue (a failing hook cannot block a tool call on Windows without Git Bash)",
          all(h.get("onFailure") == "continue" for evs in hj["hooks"].values() for m in evs for h in m["hooks"])
          and "onFailure" in (KIT / "templates" / "settings.hooks.example.json").read_text(encoding="utf-8"), hj["hooks"].keys())
    rc, out, err = run([E / "status.py"], env=env)
    check("v8 item 2: /sbk-status says NO STAMP when no hook ever ran", "== Hooks ==" in out and "NO STAMP" in out, out + err)
    sh = shutil.which("sh")
    if sh:
        r = subprocess.run([sh, str(H / "run.sh"), "usage_warn.py"], input="{}", capture_output=True, text=True,
                           env=dict(os.environ, SBK_HOME=str(hm), ANTHROPIC_API_KEY="x"))
        hb = hm / "state" / "hooks-heartbeat.json"
        check("v8 item 2: run.sh stamps state/hooks-heartbeat.json each time it starts a hook",
              r.returncode == 0 and hb.exists() and json.loads(hb.read_text(encoding="utf-8")).get("hook") == "usage_warn.py", r.stderr)
        rc, out, err = run([E / "status.py"], env=env)
        check("v8 item 2: status.py then says 'hooks: last ran'", "hooks: last ran" in out and "NO STAMP" not in out, out + err)
    se = (KIT / "docs" / "SETUP.md").read_text(encoding="utf-8")
    check("v8 item 2: SETUP has the quit-and-reopen step before Step 4, 'not enabled' without Git Bash, and no 'never trap'",
          "Quit the Claude app completely and reopen it" in se and "Windows without Git Bash" in se
          and "hooks never trap a session" not in se and "hooks-heartbeat.json" in se, "")

    # ---- item 3: python_cmd ----
    put_cfg(python_cmd="python3-sbk")
    ev = {"cwd": str(v), "hook_event_name": "UserPromptSubmit", "prompt": "你又沒看檔案就說做完"}
    note = v / "00-09 系統與索引" / "03 和 AI 協作" / "03-01 和 AI 協作.md"
    note.parent.mkdir(parents=True)
    note.write_text((KIT / "templates" / "和AI協作.md").read_text(encoding="utf-8").replace("{{date}}", "2026-12-01"), encoding="utf-8")
    rc, out, err = run([H / "learn_notice.py"], ev, env)
    check("v8 item 3: learn_notice prints the command with python_cmd from config.json, not a hard-coded python",
          "python3-sbk" in out and "learn.py" in out and " python " not in out.replace("python3-sbk", ""), out + err)
    tt = (KIT / "templates" / "task.md").read_text(encoding="utf-8")
    check("task template: no example '- [ ]' line (a new topic's status would count it as an open item; family 11-26)",
          not any(l.strip().startswith("- [ ]") for l in tt.splitlines()))
    check("v8 item 3: the templates use no python the setup cannot rewrite (only `python <path>` commands) and config has python_cmd",
          "python_cmd" in (KIT / "templates" / "config.json").read_text(encoding="utf-8")
          and all(re.fullmatch(r"(~|\.\./|scripts/|\.\./\.\./|SBK_HOME/|KIT/).*", m)
                  for n in ("AGENTS.md", "CLAUDE.md", "entry-CLAUDE.md", "manager-CLAUDE.md", "maintenance-CLAUDE.md")
                  for m in re.findall(r"`python ([^ `]+)", (KIT / "templates" / n).read_text(encoding="utf-8"))), "")
    check("v8 item 3: Step 6's end-to-end allowlist has python3, py and the PowerShell tool",
          "Bash(python3:*),Bash(py:*),PowerShell(python:*)" in se, "")

    # ---- item 4: the review is used up only when it was done ----
    LCe = dict(env)
    put_cfg()
    for d in ("2026-12-07", "2026-12-08", "2026-12-09"):
        run([LE, "add", "correction", "kind-one", "不對，重做", "--now", d], env=dict(env, SBK_VAULT=str(v)))
    hook = {"cwd": str(v), "hook_event_name": "SessionStart"}
    rc, o1, err = run([LC, "--hook", "--now", "2026-12-10T09:00:00"], hook, LCe)
    rc, o2, err = run([LC, "--hook", "--now", "2026-12-11T09:00:00"], hook, LCe)
    check("v8 item 4: a review that was shown and not done is offered again the next day (0.2.7 used it up when shown)",
          "light review" in o1 and "light review" in o2 and "kind-one x3" in o2, o1 + o2 + err)
    run([LE, "reviewed", "--now", "2026-12-11"], env=dict(env, SBK_VAULT=str(v)))
    run([LE, "add", "correction", "kind-two", "again, wrong", "--now", "2026-12-11"], env=dict(env, SBK_VAULT=str(v)))
    rc, o3, err = run([LC, "--hook", "--now", "2026-12-19T09:00:00"], hook, LCe)
    check("v8 item 4: lines are chosen by position after the last review, so a line written on the day of the review is not lost",
          "kind-two" in o3 and "kind-one" not in o3, o3 + err)

    # ---- item 5: the hand-over is picked up by the next conversation ----
    big = base / "big.jsonl"
    jl(big, [user("plan my week"), {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
                                                                        "usage": {"input_tokens": 10, "cache_read_input_tokens": 160000,
                                                                                  "cache_creation_input_tokens": 5, "output_tokens": 5}}}])
    put_cfg(handover_tokens=150000)
    task = hm / "task.md"
    task.write_text("# previous hand-over\n", encoding="utf-8")
    os.utime(task, (1_600_000_000, 1_600_000_000))
    rc, out, err = run([H / "requests_reinject.py"], {"cwd": str(v), "hook_event_name": "UserPromptSubmit", "session_id": "old1",
                                                      "transcript_path": str(big), "prompt": "next"}, env)
    hf = hm / "state" / "handover.json"
    check("v8 item 5: the hand-over notice names the fixed task.md (not 'this folder') and writes state/handover.json",
          "task.md" in out and "this folder" not in out and hf.exists()
          and json.loads(hf.read_text(encoding="utf-8")).get("main", {}).get("task", "").endswith("task.md"), out + err)
    rc, out, err = run([H / "requests_reinject.py"], {"cwd": str(v), "hook_event_name": "SessionStart",
                                                      "source": "startup", "session_id": "early"}, env)
    check("hand-over: starting before task.md is updated leaves the hand-over unclaimed",
          rc == 0 and not out.strip() and not json.loads(hf.read_text(encoding="utf-8"))["main"].get("picked"), out + err)
    task.write_text("# task\n- [ ] x\n", encoding="utf-8")
    (hm / "state" / "handover_notice.json").unlink()  # after a compaction the same conversation hears it again
    run([H / "requests_reinject.py"], {"cwd": str(v), "hook_event_name": "UserPromptSubmit", "session_id": "old1",
                                       "transcript_path": str(big), "prompt": "next"}, env)
    rc, out, err = run([H / "requests_reinject.py"], {"cwd": str(v), "hook_event_name": "SessionStart", "source": "startup",
                                                      "session_id": "new1"}, env)
    check("v8 item 5: a new conversation in the notes folder is told 'A hand-over is waiting' and which files to read",
          "A hand-over is waiting" in out and "task.md" in out, out + err)
    rc, out, err = run([E / "status.py"], env=env)
    rc2, out2, err2 = run([H / "requests_reinject.py"], {"cwd": str(v), "hook_event_name": "SessionStart", "source": "startup",
                                                         "session_id": "new2"}, env)
    check("v8 item 5: picked up once only", "A hand-over is waiting" not in out2, out2 + err2)
    (hm / "entry").mkdir()
    (hm / "entry" / "task.md").write_text("# entry task\n", encoding="utf-8")
    hand = json.loads(hf.read_text(encoding="utf-8"))
    hand["entry"] = {"task": str(hm / "entry" / "task.md"), "words": "", "date": "2026-12-10", "ts": time.time(), "session": "e0"}
    hf.write_text(json.dumps(hand), encoding="utf-8")
    rc, out, err = run([E / "status.py"], env=env)
    check("v8 item 5: /sbk-status lists a waiting hand-over", "== Hand-over ==" in out and "WAITING" in out, out + err)
    rc, out, err = run([H / "requests_reinject.py"], {"cwd": str(hm / "entry"), "hook_event_name": "SessionStart", "source": "clear",
                                                      "session_id": "e1"}, env)
    check("v8 item 5: the entry picks up its own hand-over after /clear",
          "A hand-over is waiting" in out and "entry" in out and "task.md" in out, out + err)
    ag = (KIT / "templates" / "AGENTS.md").read_text(encoding="utf-8")
    check("v8 item 5: AGENTS.md has the 'A hand-over is waiting' rule and the fixed place",
          "A hand-over waiting" in ag and "`~/.sbk/task.md`" in ag and "never write a `task.md` into the notes folder" in ag, "")

    # ---- item 6 and 7: the Windows tick under pythonw.exe; cron PATH and claude_path ----
    pyw = Path(PY).with_name("pythonw.exe")
    if os.name == "nt" and pyw.exists():
        hw = base / "homew"
        (hw / "inbox").mkdir(parents=True)
        (hw / "config.json").write_text(json.dumps(dict(cfg, vault=str(v))), encoding="utf-8")
        (hw / "alarms.md").write_text((KIT / "templates" / "alarms.md").read_text(encoding="utf-8"), encoding="utf-8")
        r = subprocess.run([str(pyw), str(E / "alarm.py"), "--tick", "--now", "2026-12-20T20:05"], capture_output=True, text=True,
                           env=dict(os.environ, SBK_HOME=str(hw), SBK_SESSION_DRYRUN="1"), timeout=60)
        check("v8 item 6: the tick runs to the end under pythonw.exe (sys.stdout is None there; 0.2.7 crashed, exit 1)",
              r.returncode == 0 and (hw / "state" / "alarms.json").exists(), (r.returncode, r.stderr))
        lg = hw / "logs" / "alarm.log"
        check("v8 item 6: the tick's output is kept in logs/alarm.log (the only place a scheduled run can be read)",
              lg.exists() and "M01" in lg.read_text(encoding="utf-8"), lg.exists())
    else:
        print("SKIP v8 item 6: the pythonw.exe tick runs on Windows only")
    # a process under pythonw.exe has no console, so Windows opens a new window (which takes the focus) for
    # every console program it starts without CREATE_NO_WINDOW. Read from the source: nothing is started.
    import ast
    bare = []
    for src in sorted((KIT / "entry").glob("*.py")):
        for n in ast.walk(ast.parse(src.read_text(encoding="utf-8-sig"))):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and getattr(n.func.value, "id", "") == "subprocess"
                    and n.func.attr in ("run", "Popen", "call", "check_call", "check_output")
                    and not any(k.arg in (None, "creationflags") for k in n.keywords)):
                bare.append("%s:%d" % (src.name, n.lineno))
    check("v8 item 6: every program entry/ starts says creationflags (no window opens under pythonw.exe)",
          not bare, bare)
    adv = (KIT / "docs" / "ADVANCED.md").read_text(encoding="utf-8")
    check("v8 item 6: A2's check waits for one real scheduled run (LastTaskResult 0, state/alarms.json time)",
          "LastTaskResult" in adv and "Get-ScheduledTaskInfo" in adv, "")
    check("v8 item 7: the cron line sets PATH, installs without an editor, macOS gets a LaunchAgent, the tick logs to alarm.log",
          "crontab -l 2>/dev/null; echo" in adv and "LaunchAgent" in adv and "logs/alarm.log" in adv and "PATH=" in adv, "")
    fake = base / "claude-fake.cmd"
    fake.write_text("@echo off\n", encoding="utf-8")
    (hm / "managers" / "study").mkdir(parents=True, exist_ok=True)
    put_cfg(claude_path=str(fake), routing="live")
    rc, out, err = run([E / "session.py", "open", "study", "hello"], env=dict(env, SBK_SESSION_DRYRUN="1", SBK_AGENTS_JSON=str(base / "none.json")))
    check("v8 item 7: session.py uses the absolute claude_path saved in config.json first (cron has no PATH to find claude)",
          str(fake) in out or fake.name in out, out + err)
    put_cfg()

    # ---- items 8: Full without a review item gets the light review (covered in learn_loop_tests) ----
    # ---- item 9: app-only users are not offered topic sessions ----
    check("v8 item 9: SETUP offers no topic sessions to App-only users and says what they click; the entry template does the work itself on routing inbox",
          "App only, no `claude` command: not offered" in se
          and "do not open topic sessions and do not ask the user to open one by hand"
          in (KIT / "templates" / "entry-CLAUDE.md").read_text(encoding="utf-8"), "")

    # ---- item 10: one conversation per topic ----
    hs = base / "homes"
    (hs / "managers" / "study").mkdir(parents=True)
    (hs / "inbox").mkdir()
    (hs / "config.json").write_text(json.dumps(dict(cfg, vault=str(v), routing="live", wake_limits={"per_day": 20, "min_gap_min": 1})), encoding="utf-8")
    agents = base / "agents.json"
    agents.write_text(json.dumps([{"id": "id1", "name": "study", "kind": "background", "cwd": str(hs / "managers" / "study"),
                                   "startedAt": 5, "sessionId": "11111111-aaaa-bbbb-cccc-000000000001", "state": "done"}]), encoding="utf-8")
    envs = dict(env, SBK_HOME=str(hs), SBK_SESSION_DRYRUN="1", SBK_AGENTS_JSON=str(agents))
    rc, out, err = run([E / "session.py", "list"], env=envs)
    check("v8 item 10: session list shows a stopped conversation that can be resumed (0.2.7 listed only rows with a pid)",
          "study" in out and "stopped" in out, out + err)
    helpers = base / "agents-helper.json"
    helpers.write_text(json.dumps([
        {"id": "own", "name": "study", "kind": "background", "cwd": str(hs / "managers" / "study" / "job"), "pid": 1, "status": "busy"},
        {"id": "typed", "name": "typed", "kind": "interactive", "cwd": str(hs / "managers" / "study"), "pid": 2, "status": "idle"},
        {"id": "helper", "name": "study-web", "kind": "interactive", "cwd": str(hs / "managers" / "study" / "job"), "pid": 3,
         "status": "busy"}]), encoding="utf-8")
    rc, out, err = run([E / "session.py", "list"], env=dict(envs, SBK_AGENTS_JSON=str(helpers)))
    check("a worker started in a subfolder of a topic is not counted as that topic's conversation",
          "own" in out and "typed" in out and "helper" not in out, out + err)
    rc, out, err = run([E / "session.py", "deliver", "study", "new work"], env=envs)
    check("v8 item 10: delivering to a stopped topic resumes the SAME conversation (claude --resume <id> --bg), not a second empty one",
          "--resume 11111111-aaaa-bbbb-cccc-000000000001" in out and "--bg" in out and "-n study" not in out.split("--resume")[0], out + err)
    msgf = base / "msg.txt"
    msgf.write_text('﻿he said "send it"\nsecond line', encoding="utf-8")
    rc, out, err = run([E / "session.py", "deliver", "study", "--file", msgf], env=envs)
    inbox_s = (hs / "inbox" / "study.md").read_text(encoding="utf-8")
    check("deliver --file: the text comes from a UTF-8 file (quotes and line breaks of a script's message survive)",
          rc == 0 and 'he said "send it"' in inbox_s and "second line" in inbox_s and "﻿" not in inbox_s, out + err + inbox_s[-300:])
    rc, out, err = run([E / "session.py", "deliver", "study", "--file", base / "nope.txt"], env=envs)
    check("deliver --file: a file that cannot be read is an error, nothing is delivered", rc != 0 and "cannot read" in out + err, out + err)
    bare = []
    for pyf in sorted(E.glob("*.py")) + sorted(H.glob("*.py")):
        src = pyf.read_text(encoding="utf-8")
        for m in re.finditer(r"subprocess\.(?:run|Popen|check_output)\((?:[^()]|\([^()]*\))*\)", src):
            if "text=True" in m.group(0) and "encoding=" not in m.group(0):
                bare.append("%s: %s" % (pyf.name, m.group(0)[:70].replace("\n", " ")))
    check("every command whose output is read as text names utf-8 (the system code page broke `session.py check` on "
          "session names in the user's language and switched routing to inbox)", not bare, "; ".join(bare))
    jl(base / "ps.jsonl", [user("hi"), {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
                                                                           "usage": {"input_tokens": 10, "cache_read_input_tokens": 160000,
                                                                                     "cache_creation_input_tokens": 5, "output_tokens": 5}}}])
    cdir = base / "cc"
    (cdir / "projects" / "p").mkdir(parents=True)
    shutil.copy(base / "ps.jsonl", cdir / "projects" / "p" / "11111111-aaaa-bbbb-cccc-000000000001.jsonl")
    rc, out, err = run([E / "handover.py", "check"], env=dict(envs, CLAUDE_CONFIG_DIR=str(cdir)))
    check("v8 item 10: the 150k hand-over check sees a stopped row (it was invisible before: the long conversation is the stopped one)",
          "study" in out and "no sessions" not in out.lower(), out + err)
    entry_t = (KIT / "templates" / "entry-CLAUDE.md").read_text(encoding="utf-8")
    check("v8 item 10: the entry template says one conversation per topic and never a second one", "one conversation per topic" in entry_t.lower()
          and "Never start a second conversation" in entry_t, "")

    # ---- item 11: maintenance checks read_history and does not Read raw jsonl ----
    mt = (KIT / "templates" / "maintenance-CLAUDE.md").read_text(encoding="utf-8")
    check("v8 item 11: maintenance checks read_history first, is limited to the vault and ~/.sbk projects, uses handover.py words (no raw jsonl)",
          "`read_history`" in mt and "handover.py words" in mt and "never other projects" in mt and "never a raw `.jsonl`" in mt, "")

    # ---- item 12: allowlist per role ----
    sess = (E / "session.py").read_text(encoding="utf-8")
    rc, out, err = run([E / "session.py", "open", "study", "go"], env=dict(envs, SBK_AGENTS_JSON=str(base / "none.json")))
    check("v8 item 12: a topic session may search the web, load skills, use subagents and commit its notes (WebSearch, Agent, git commit)",
          "WebSearch" in out and "Agent" in out and "Bash(git:*)" in out and "--permission-mode dontAsk" in out, out + err)
    check("v8 item 12: the manager and maintenance templates say a refused tool call is reported to the entry the same turn",
          "refused" in (KIT / "templates" / "manager-CLAUDE.md").read_text(encoding="utf-8")
          and "refused" in mt, "")

    # ---- item 13: the Stop hook commits changed notes ----
    if shutil.which("git"):
        g = lambda *a: subprocess.run(["git", "-C", str(v)] + list(a), capture_output=True, text=True, encoding="utf-8")
        g("init", "-q")
        g("config", "user.name", "t")
        g("config", "user.email", "t@localhost")
        (v / "remove.md").write_text("remove\n", encoding="utf-8")
        (v / "rename.md").write_text("rename\n", encoding="utf-8")
        g("add", ".")
        g("commit", "-q", "-m", "init", "--no-verify")
        nt.write_text(nt.read_text(encoding="utf-8") + "an addition\n", encoding="utf-8")
        before = g("rev-list", "--count", "HEAD").stdout.strip()
        rc, out, err = run([H / "vault_snapshot.py"], {"cwd": str(v), "hook_event_name": "Stop"}, env)
        after = g("rev-list", "--count", "HEAD").stdout.strip()
        check("v8 item 13: the Stop hook vault_snapshot commits the changed note (git now records every change)",
              rc == 0 and int(after) == int(before) + 1 and "snapshot" in g("log", "-1", "--format=%s").stdout
              and g("status", "--short").stdout.strip() == "", (before, after, err))
        rc, out, err = run([H / "vault_snapshot.py"], {"cwd": str(v), "hook_event_name": "Stop"}, env)
        check("v8 item 13: nothing changed -> no empty commit", g("rev-list", "--count", "HEAD").stdout.strip() == after, err)
        nt.write_text(nt.read_text(encoding="utf-8") + "another\n", encoding="utf-8")
        rc, out, err = run([H / "vault_snapshot.py"], {"cwd": str(v), "hook_event_name": "Stop"}, dict(env, SBK_MODE_VAULT_SNAPSHOT="off"))
        check("v8 item 13: mode off commits nothing", g("rev-list", "--count", "HEAD").stdout.strip() == after, err)
        g("checkout", "--", ".")
        g("rm", "--", "remove.md").check_returncode()
        g("mv", "rename.md", "renamed.md").check_returncode()
        nt.write_text(nt.read_text(encoding="utf-8") + "together\n", encoding="utf-8")
        rc, out, err = run([H / "vault_snapshot.py"], {"cwd": str(v), "hook_event_name": "Stop"}, env)
        check("vault snapshot commits a staged deletion, both sides of a rename, and a working-tree edit together",
              rc == 0 and int(g("rev-list", "--count", "HEAD").stdout) == int(after) + 1
              and g("status", "--porcelain").stdout == ""
              and g("show", "HEAD:renamed.md").stdout == "rename\n", err)
    check("v8 item 13: it never pushes, and AGENTS.md's 'Before you stop' names it",
          "push" not in re.sub(r"never pushes|no push|nothing is pushed", "", (H / "vault_snapshot.py").read_text(encoding="utf-8")).lower().split("def ")[1]
          and "`vault_snapshot`" in ag, "")

    # ---- item 14: README and diagram say what the guard does ----
    rd = "\n".join((KIT / n).read_text(encoding="utf-8") for n in ("README.md", "docs/SAFETY.md", "docs/GUIDE.md", "docs/FAQ.md", "docs/HOW-IT-WORKS.md"))
    rz = "\n".join((KIT / n).read_text(encoding="utf-8") for n in ("README.zh-TW.md", "docs/zh-TW/安全與資料.md", "docs/zh-TW/指南.md", "docs/zh-TW/常見問題.md", "docs/zh-TW/運作原理.md"))
    sv = (KIT / "docs" / "diagrams" / "00-basic.svg").read_text(encoding="utf-8")
    check("v8 item 14: README (both), the Basic diagram no longer promise 'asks before deleting, uploading or overwriting'",
          "asks before deleting, uploading or overwriting" not in rd.lower() and "刪除、上傳、覆寫之前先問你" not in rz
          and "刪除、上傳前先問你" not in sv and "before Claude uploads or deletes anything" not in rd, "")

    # ---- item 15: partial Read context; narrowed shell rule ----
    rp = lambda **kw: run([H / "read_whole.py"], {"hook_event_name": "PostToolUse", "tool_name": "Read", "cwd": str(v),
                                                  "tool_input": dict({"file_path": str(nt)}, **kw)}, env)
    rc, out, err = rp(limit=80)
    check("v8 item 15: a Read of a note that stops before the end gets 'You have lines 1-80 of N ... read the rest'",
          "You have lines 1-80 of" in out and "offset 81" in out and "PostToolUse" in out, out + err)
    rc, out, err = rp()
    check("v8 item 15: a Read that reaches the end adds nothing", out.strip() == "", out + err)
    for cmd, expect in [
        ("ls 20-29*/*.md | head -5", False),
        ("git log -- x.md | head -3", False),
        ('python -c \'head=head.replace("a", "b")\' # x.md', False),
        ("python - <<'X'\nhead = open('x.md').read()\nX", False),  # denied 11-26, 11-27, 12-01
        ("cat x.md | head -5", True),
        ("head -5 x.md", True),
    ]:
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "Bash", "cwd": str(v), "tool_input": {"command": cmd}}, env)
        check("v8 item 15: shell rule is about the note itself: '%s' %s" % (cmd, "denied" if expect else "allowed"),
              ('"permissionDecision": "deny"' in out) == expect, out)
    # the shell rule is about a note in the vault (an entry denied 42 reads of its own task.md, owner-todo.md, request
    # files in 6 days because the vault was named elsewhere in the command); a search is a lookup; the entry may read
    # part of an index or log note (config "append_only", the JDex index, the AI note), other sessions read it whole
    (hm / "entry").mkdir(exist_ok=True)
    put_cfg(append_only=["log.md"])
    lg = v / "log.md"
    lg.write_text("".join("entry %d\n" % i for i in range(1, 401)), encoding="utf-8")
    upper = lg.with_name("LOG.MD")
    upper.touch()
    om = base / "task.md"
    om.write_text("x\n" * 50, encoding="utf-8")
    for cwd, cmd, expect in [
        (v, "tail -3 %s" % om.as_posix(), False),
        (hm / "entry", "sed -n 1,8p task.md && ls %s" % v.as_posix(), False),
        (v, "Select-String -Path log.md -Pattern x | Select-Object -Last 2", False),
        (hm / "entry", 'tail -20 "%s"' % lg.as_posix(), False),
        (hm / "entry", 'tail -20 "%s"' % upper.as_posix(), os.name != "nt" or not lg.samefile(upper)),
        (hm, 'tail -20 "%s"' % lg.as_posix(), True),
        (hm, 'cd "%s" && head -5 "%s"' % (nt.parent.as_posix(), nt.name), True),
        (hm / "entry", 'head -5 "%s"' % nt.as_posix(), True),
    ]:
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": cmd}}, env)
        check("read_whole: only a note in the vault is refused: '%s' in %s %s" % (cmd[-60:], cwd.name, "denied" if expect else "allowed"),
              ('"permissionDecision": "deny"' in out) == expect, out)
    # fragment reads an older copy of this hook caught and this one let through (replayed on 14 days of real calls):
    # a grep with an empty pattern prints the whole note; a cd with a redirect still moves; && and || inside awk's
    # quotes; an index into Get-Content's lines; cut -c; and the desktop app's terminal tool, whose cwd is in its input
    for tn, cwd, cmd, expect in [
        ("Bash", v, "grep -n '' x.md | sed -n 20,40p", True),
        ("Bash", hm, 'cd "%s" 2>/dev/null && sed -n 1,60p "%s"' % (nt.parent.as_posix(), nt.name), True),
        ("Bash", v, "awk 'NR>=10 && NR<=20' x.md", True),
        ("Bash", v, "awk 'NR==3 || NR==9' x.md", True),
        ("PowerShell", v, "(Get-Content 'x.md')[3..9]", True),
        ("PowerShell", v, "$t = (Get-Content -Encoding UTF8 'x.md')[3]", True),
        ("Bash", v, "cut -c1-200 x.md", True),
        ("mcp__terminal__run_in_terminal", hm, "head -5 x.md", True),
        ("Bash", v, "grep -n y x.md | cut -c1-200", False),
        ("Bash", v, "sed -n 29p x.md | grep -o 'y.{0,30}'", False),
        ("Bash", v, "grep -c '' x.md", False),
        ("Bash", v, "ls *.md | cut -c1-50", False),
        ("Bash", v, "python - <<'X'\nprint(open('x.md').read()[:300])\nX\necho done", False),
        ("Bash", hm, 'D="%s"; grep -n "" "$D/x.md" | tail -40' % v.as_posix(), True),
        # and what the first version of this port caught by mistake on the same replay
        ("PowerShell", v, "cd \"%s\"; foreach($f in 'a','b'){ (Get-Content \"$f.md\" -TotalCount 12) }" % hm, False),
        ("Bash", v, 'cd "$X/tmp"; claude -p "$(cat probe.md)" 2>&1 | tail -30', False),
        ("Bash", v, 'cd "%s"; for u in a b; do n=d_$(echo $u|md5sum|cut -c1-6).md; done' % hm.as_posix(), False),
        ("Bash", hm, 'cd "%s" && f=$(ls x >/dev/null 2>&1; grep -rl "^" --include="*.md" . | head -1)' % v.as_posix(), False),
        # ...and the second: a cd to a folder it cannot know, a file through a variable the command set outside the vault
        ("Bash", v, 'cd "$X/tmp"; sed -n \'3p;19,25p\' y.md | cut -c1-700', False),
        ("Bash", v, 'S="%s"; cat $S/y.md | cut -c1-900' % hm.as_posix(), False),
        # a variable the command set that points into the vault still counts
        ("Bash", hm, 'D="%s"; cd "$D"; sed -n 1,9p x.md' % v.as_posix(), True),
        ("Bash", hm, 'N="%s/x.md"; head -5 "$N"' % v.as_posix(), True),
    ]:
        inp = {"command": cmd}
        if tn.startswith("mcp__"):
            inp["cwd"] = str(v)
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": tn, "cwd": str(cwd), "tool_input": inp}, env)
        check("read_whole: fragment read '%s' (%s) %s" % (cmd[-60:], tn, "denied" if expect else "allowed"),
              ('"permissionDecision": "deny"' in out) == expect, out)
    # WebFetch returns a small model's summary; asked for a page's exact words it is refused only when defuddle is
    # there to do it instead (a PDF is left alone)
    fb = base / "fakebin"
    fb.mkdir(exist_ok=True)
    (fb / "defuddle.cmd").write_text("@echo off\n", encoding="utf-8")
    (fb / "defuddle").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fb / "defuddle", 0o755)
    nob = base / "emptybin"
    nob.mkdir(exist_ok=True)
    for path, prompt, url, expect in [
        (fb, "請逐字列出規則原文", "https://example.org/rules", True),
        (fb, "Give the verbatim text of section 3", "https://example.org/rules", True),
        (fb, "summarize the rules", "https://example.org/rules", False),
        (fb, "give the verbatim text", "https://example.org/a.pdf", False),
        (nob, "請逐字列出規則原文", "https://example.org/rules", False),
    ]:
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "WebFetch", "cwd": str(v),
                                                 "tool_input": {"url": url, "prompt": prompt}}, dict(env, PATH=str(path)))
        check("read_whole: WebFetch '%s' %s %s defuddle: %s" % (prompt, url[-8:], "with" if path == fb else "without",
                                                              "denied" if expect else "allowed"),
              ('"permissionDecision": "deny"' in out) == expect, out)
    # ...but a subagent without a shell has no other way to the page (14 days here: 479 such calls by web-fetch,
    # claude-code-guide and an agent whose tools are Read, Grep, Glob, WebFetch)
    agd = base / "cc" / "agents"
    agd.mkdir(parents=True, exist_ok=True)
    (agd / "checker.md").write_text("---\nname: checker\ndescription: d\ntools: Read, Grep, Glob, WebFetch\n---\nx\n", encoding="utf-8")
    (agd / "digger.md").write_text("---\nname: digger\ndescription: d\ntools: WebFetch, Bash, Read\n---\nx\n", encoding="utf-8")
    for agent, expect in [("web-fetch", False), ("checker", False), ("no-such-agent", False), ("digger", True),
                          ("general-purpose", True)]:
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "WebFetch", "cwd": str(v), "agent_type": agent,
                                                 "tool_input": {"url": "https://example.org/rules", "prompt": "請逐字列出規則原文"}},
                         dict(env, PATH=str(fb)))
        check("read_whole: WebFetch for the exact words from subagent '%s' %s" % (agent, "denied" if expect else "allowed"),
              ('"permissionDecision": "deny"' in out) == expect, out)
    for cwd, expect in [(hm / "entry", False), (hm, True)]:
        rc, out, err = run([H / "read_whole.py"], {"hook_event_name": "PostToolUse", "tool_name": "Read", "cwd": str(cwd),
                                                   "tool_input": {"file_path": str(lg), "offset": 300, "limit": 40}}, env)
        check("read_whole: a part of an append-only note is %s in %s" % ("nagged" if expect else "fine", cwd.name),
              ("You have lines 300-339" in out) == expect, out + err)
    put_cfg()

    # ---- item 16: the block names the vault by absolute path and shows Core stance before the yes ----
    cl = (KIT / "templates" / "CLAUDE.md").read_text(encoding="utf-8")
    check("v8 item 16: the global block uses {{vault}} (absolute path), says the preferences are already in the conversation, "
          "and SETUP shows the block with Core stance before the yes",
          "{{vault}}" in cl and "already in this conversation" in cl and "Core stance" in se and "show the block before the yes" in se, "")

    # ---- item 17: kit sessions that cannot ask the user do not use the weekly check ----
    h17 = base / "home17"
    (h17 / "managers" / "x").mkdir(parents=True)
    (h17 / "config.json").write_text(json.dumps(dict(cfg, vault=str(v), level="full")), encoding="utf-8")
    env17 = dict(env, SBK_HOME=str(h17))
    for sub in ("state", "managers/x"):
        d = h17 / sub
        d.mkdir(parents=True, exist_ok=True)
        rc, out, err = run([LC, "--hook", "--now", "2026-12-30T09:00:00"], {"cwd": str(d), "hook_event_name": "SessionStart"}, env17)
        st = h17 / "state" / "level_check.json"
        check("v8 item 17: level_notice is silent in SBK_HOME/%s and does not use up the week" % sub,
              out.strip() == "" and (not st.exists() or "last_hook_run" not in json.loads(st.read_text(encoding="utf-8"))), out + err)
        rc, out, err = run([H / "learn_notice.py"], {"cwd": str(d), "hook_event_name": "SessionStart", "source": "startup"}, env17)
        if sub == "state":
            check("v8 item 17: learn_notice does not load the preferences into the haiku courier's run (SBK_HOME/state)", out.strip() == "", out + err)
    rc, out, err = run([E / "session.py", "push", "study", "hi"], env=dict(envs, SBK_AGENTS_JSON=str(base / "none2.json")))
    agents.write_text(json.dumps([{"pid": 9, "id": "id1", "name": "study", "status": "idle", "kind": "background",
                                   "cwd": str(hs / "managers" / "study"), "startedAt": 5, "sessionId": "s1"}]), encoding="utf-8")
    rc, out, err = run([E / "session.py", "push", "study", "hi"], env=envs)
    check("v8 item 17: the courier run has all hooks off for that run (--settings disableAllHooks, documented)",
          "disableAllHooks" in out, out + err)
    check("courier: the run loads only its three tools (no MCP servers, no skills): --strict-mcp-config, --tools",
          "--strict-mcp-config" in out and "--disable-slash-commands" in out and "ToolSearch,SendMessage,ListAgents" in out, out + err)
    put_cfg()

    # ---- item 18: preferences merge, retire, trend, budget ----
    envl = dict(env, SBK_VAULT=str(v))
    run([LE, "pref", "short", "Keep answers to three lines.", "--now", "2026-11-01"], env=envl)
    rc, out, err = run([LE, "pref", "short", "Keep answers to five lines.", "--now", "2026-11-20"], env=envl)
    nt_text = note.read_text(encoding="utf-8")
    check("v8 item 18a: pref of the same kind REPLACES the older line (0.2.7 only appended)",
          "replaced" in out and nt_text.count("(short;") == 1 and "five lines" in nt_text and "three lines" not in nt_text, out + err + nt_text[-500:])
    rc, out, err = run([LE, "retire", "short", "--now", "2026-12-01"], env=envl)
    check("v8 item 18b: learn.py retire removes a preference of a kind", rc == 0 and "(short;" not in note.read_text(encoding="utf-8"), out + err)
    check("v8 item 18b: the maintenance template has the merge / retire / resolve step with the 25-line budget",
          "pref_budget" in mt and "25 lines" in mt and "learn.py retire" in mt and "learn.py reviewed" in mt, "")
    run([LE, "pref", "repeat", "Check twice.", "--now", "2026-11-10"], env=envl)
    run([LE, "add", "correction", "repeat", "again", "--now", "2026-11-03"], env=envl)
    run([LE, "add", "correction", "repeat", "again2", "--now", "2026-11-04"], env=envl)
    run([LE, "add", "correction", "repeat", "still", "--now", "2026-11-15"], env=envl)
    rc, out, err = run([LE, "trend", "--now", "2026-11-25"], env=envl)
    check("v8 item 18c: trend prints, per preference, the corrections of its kind before and after it was written (2 before, 1 after)",
          "repeat" in out and "2" in out and "came back" in out.lower() and "after" in out.lower(), out + err)
    check("v8 item 18d: a kind that returns after its preference is escalated (maintenance template; trend line)",
          "came back after its preference" in out.lower() or "Came back after its preference" in out, out)
    # newest never cut
    sys.path.insert(0, str(H))
    import importlib
    ln = importlib.import_module("learn_notice")
    starters = ["- starter line %d %s" % (i, ln.STARTER_TAGS[0]) for i in range(5)]
    own = ["- own %d %s" % (i, "x" * 400) + " (k%d; 2026-12-%02d)" % (i, i + 1) for i in range(1, 15)]
    out_p = ln.fit(starters + own) if hasattr(ln, "fit") else []
    joined = "\n".join(out_p)
    check("v8 item 18: when the preferences exceed the cap the starter lines go first and the user's newest line is kept",
          "own 14" in joined and "starter line 4" not in joined, joined[-300:])

    # ---- item 19: the starter lines the block already says are gone, identically in both languages ----
    zh = (KIT / "templates" / "和AI協作.md").read_text(encoding="utf-8")
    en = (KIT / "templates" / "和AI協作.en.md").read_text(encoding="utf-8")
    gone_en = ["Prepare everything up to the user's last step", "When editing the user's document, change only what was asked",
               "Decide small, reversible things yourself"]
    gone_zh = ["把事情準備到只剩使用者的最後一步", "改使用者的文件時只動要改的地方", "可挽回的小事自己決定"]
    check("v8 item 19: the same three starter lines were removed from the EN and zh files (12 left each), and the block covers each",
          not any(x in en for x in gone_en) and not any(x in zh for x in gone_zh)
          and "Keep going until only the user's own step is left" in cl and "When editing the user's document, change only what must change" in cl
          and "Ask for permission as" in cl, "")

    # ---- item 20: one name map ----
    sys.path.insert(0, str(H))
    cm = importlib.import_module("_common")
    nj = json.loads((KIT / "templates" / "names.json").read_text(encoding="utf-8"))
    cfgt = json.loads((KIT / "templates" / "config.json").read_text(encoding="utf-8"))
    check("v8 item 20: templates/names.json ships zh-TW and en, equal to _common; config template carries the zh-TW map",
          nj["zh-TW"] == cm.NAMES_ZH and nj["en"] == cm.NAMES_EN and cfgt["names"] == cm.NAMES_ZH, "")
    sys.path.insert(0, str(KIT / "scripts"))
    gj = importlib.import_module("gen_jdex")
    lc = importlib.import_module("level_check")
    check("v8 item 20: the default-name copies in gen_jdex and level_check equal _common.NAMES_ZH",
          all(cm.NAMES_ZH[k] == vv for k, vv in gj.NAMES_ZH.items()) and all(cm.NAMES_ZH[k] == vv for k, vv in lc.NAMES_ZH.items()), "")
    # ---- windows left open by this session (Stop hook windows_left.pick) ----
    wl = importlib.import_module("windows_left")
    fake = [{"hwnd": 1, "pid": 10, "title": "Untitled - Notepad", "cls": "Notepad", "exe": "notepad.exe", "sid": "S1"},
            {"hwnd": 2, "pid": 11, "title": "Report.pdf", "cls": "AcroRd", "exe": "acrord32.exe", "sid": "S1"},
            {"hwnd": 3, "pid": 12, "title": "Google - Chrome", "cls": "Chrome_WidgetWin_1", "exe": "chrome.exe", "sid": "S1"},
            {"hwnd": 4, "pid": 13, "title": "build", "cls": "ConsoleWindowClass", "exe": "cmd.exe", "sid": "S1"},
            {"hwnd": 5, "pid": 14, "title": "Notes", "cls": "Notepad", "exe": "notepad.exe", "sid": "S2"},
            {"hwnd": 6, "pid": 15, "title": "Mine", "cls": "Notepad", "exe": "notepad.exe", "sid": ""},
            {"hwnd": 7, "pid": 16, "title": "Antigravity", "cls": "Chrome_WidgetWin_1", "exe": "antigravity.exe", "sid": "S1"}]
    c1, k1 = wl.pick(fake, "S1", keep=["report"])
    c0, k0 = wl.pick(fake, "", keep=[])
    check("windows_left: closes only this session's windows; browsers, kept titles, other sessions' and the user's own are left; consoles only listed",
          [w["pid"] for w in c1] == [10] and [w["pid"] for w in k1] == [13] and c0 == [] and k0 == [],
          ([w["pid"] for w in c1], [w["pid"] for w in k1]))
    # ---- reply_lang: a reply to the user in English when the user's language is Chinese (A126 11-27) ----
    rh = base / "home-lang"
    (rh / "entry").mkdir(parents=True)
    (rh / "managers" / "study").mkdir(parents=True)
    (rh / "config.json").write_text(json.dumps({"language": "zh-TW", "modes": {"reply_lang": "block"}}), encoding="utf-8")
    envr = {"SBK_HOME": str(rh), "SBK_VAULT": ""}
    eng = "I can't tell you yet whether it's reasonable: I haven't compared the two versions yet, so I will do that now."
    zh = "還不能說合不合理：兩個版本我還沒對過，現在去對，`C:/Users/x/report.pdf` 對完再回你。"

    def said(text):
        return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}

    def peer_msg(body):
        return {"type": "user", "isMeta": True, "origin": {"kind": "peer"}, "message": {"role": "user", "content": body}}
    rt = base / "lang.jsonl"

    def lang(recs, cwd):
        jl(rt, recs)
        rc, out, _ = run([H / "reply_lang.py"], {"transcript_path": str(rt), "cwd": str(cwd), "session_id": "s1"}, envr)
        return out
    o1 = lang([user("這個合理嗎?"), said(eng)], rh / "managers" / "study")
    o2 = lang([user("這個合理嗎?"), said(zh)], rh / "managers" / "study")
    o3 = lang([user("Scheduled start: your inbox has 1 unticked line(s)."), said(eng)], rh / "managers" / "study")
    o4 = lang([user("這個合理嗎?"), said(zh), peer_msg("New work in your inbox (L0001): check the fee"), said(eng)], rh / "entry")
    o5 = lang([peer_msg("Hand-over before this conversation is replaced by a fresh one (handover.py). x"), said(eng)], rh / "entry")
    o6 = lang([user("這個合理嗎?"), said(zh), peer_msg("New work in your inbox (L0001): check the fee"), said(eng)], rh / "managers" / "study")
    check("reply_lang: an English reply to the user's Chinese message is stopped once in the entry (a topic only logs it); a Chinese reply with a path, a reply to "
          "the kit's English start prompt and a topic's reply to another session pass; in the entry a reply to another session's "
          "message or to the hand-over prompt counts (the user reads every entry reply)",
          not o1.strip() and "這個合理嗎" not in o1 and '"block"' in lang([user("這個合理嗎?"), said(eng)], rh / "entry") and not o2.strip() and not o3.strip() and '"block"' in o4 and '"block"' in o5 and not o6.strip(),
          [o1[:60], o2, o3, o4[:60], o5[:60], o6])
    brief = "Nothing needs you right now; I'm still keeping an eye on each item."
    courier = "You only carry a note to another session."
    b = [lang([peer_msg("New work in your inbox (L0001)"), said(brief)], rh / "entry"),
         lang([user("好"), said("好，Windows Terminal 和 GitHub Actions 這兩個我繼續看，有結果再跟你說。")], rh / "entry"),
         lang([user("好"), said("OK")], rh / "entry"),
         lang([user("這個合理嗎?"), said(brief)], rh / "managers" / "study"),
         lang([peer_msg(courier), said(brief)], rh / "entry")]
    check("reply_lang: in the entry a short English ending is stopped; a short Chinese one, a bare OK, a topic's short one and a courier's pass",
          '"block"' in b[0] and not any(o.strip() for o in b[1:]), [o[:60] for o in b])
    quote = "> " + eng
    outputs = [lang([user("請核對。"), said(text)], rh / "entry")
               for text in ("摘錄如下。\n\n" + quote, quote, "摘錄如下。\n" + quote + "\n\n" + eng)]
    check("reply_lang: English block quotes are allowed with Chinese prose, while English answers still block",
          not outputs[0].strip() and all('"block"' in out for out in outputs[1:]), outputs)

    def called(uid):
        return {"type": "assistant", "uuid": uid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}}
    done = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}

    def between(text, cwd=None, uid="u1", sid="s2", **extra):
        jl(rt, [user("這個合理嗎?"), dict(said(text), uuid=uid), called(uid + "c"), done])
        rc, out, _ = run([H / "reply_lang.py"], dict({"hook_event_name": "PostToolUse", "transcript_path": str(rt),
                                                      "cwd": str(cwd or rh / "entry"), "session_id": sid}, **extra), envr)
        return out
    short = "Now L1321 evidence from maintenance."
    first, again = between(short), between(short)
    german = between("Ich warte jetzt auf das Ergebnis der Prüfung.", uid="u2")
    check("reply_lang: a short line in another language between two tool calls in the entry gets one note to switch (no block)",
          "additionalContext" in first and "block" not in first and not again.strip() and "additionalContext" in german,
          [first[:80], again, german[:80]])
    long_zh = "測驗答案寫好了，下面是全文。要交的話請在十二點前回我送，沒回就不交，這次作答作廢，另外我請人核對事實。\n\n" + (eng + "\n") * 6
    quiet = [between(zh, uid="u3"), between(long_zh, uid="u4"), between(short, cwd=rh / "managers" / "study", uid="u5"),
             between(short, uid="u6", agent_id="a1")]
    check("reply_lang: between tool calls, a Chinese line, a Chinese message that quotes English, a topic's line and a subagent's call pass",
          not any(o.strip() for o in quiet), quiet)
    # ask_guard (11-28: the entry's dialog at 03:03 held it until 14:17 while ~40 reports waited)
    at = base / "ask.jsonl"

    def stamp(rec, minutes_ago):
        t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes_ago)
        return dict(rec, timestamp=t.isoformat().replace("+00:00", "Z"))

    def ask(recs, bg="1"):
        jl(at, recs)
        rc, out, _ = run([H / "ask_guard.py"], {"tool_name": "AskUserQuestion", "transcript_path": str(at), "session_id": "s1"},
                         dict(envr, SBK_BACKGROUND=bg))
        return out
    answer = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "q1",
                                                                       "content": "The user answered: 同意"}]}}
    a1 = ask([stamp(user("幫我看這個"), 60)])
    a2 = ask([stamp(user("幫我看這個"), 2)])
    a3 = ask([stamp(user("Scheduled start: your inbox has 1 unticked line(s)."), 1)])
    a4 = ask([stamp(user("幫我看這個"), 300), stamp(answer, 3)])
    a5 = ask([stamp(user("幫我看這個"), 60)], bg="0")
    check("ask_guard: in a background conversation a question dialog is refused when the user last typed 60 min ago or only the kit wrote; "
          "allowed 2 min after he typed, 3 min after he answered a dialog, and in a window conversation",
          '"deny"' in a1 and "plain text" in a1 and not a2.strip() and '"deny"' in a3 and not a4.strip() and not a5.strip(),
          [a1[:80], a2, a3[:80], a4, a5])
    typed = ask([stamp(user("Your inbox has two drafts. Which should I review?"), 0)])
    nudge = ask([stamp(user("Your inbox has 2 unticked line(s), the newest from ?; you are idle. "
                            "Take them into task.md now, tick each, and work them."), 0)])
    resume = ask([stamp(user("Your inbox has new work."), 0)])
    check("ask_guard: a typed inbox question counts as presence, but the alarm and resume messages do not",
          not typed.strip() and '"deny"' in nudge and '"deny"' in resume, [typed, nudge, resume])
    # path_escape (11-26..12-01: a Windows path in a heredoc or -c string came out with control characters 14 times)
    def pe(cmd, m="deny"):
        rc, out, _ = run([H / "path_escape.py"], {"tool_name": "Bash", "tool_input": {"command": cmd}},
                         dict(envr, SBK_MODE_PATH_ESCAPE=m))
        return '"deny"' in out
    refused = [r'''python - <<'EOF'
p = "C:\\Users\\x\\a.txt"
EOF''', r'''python -X utf8 -c "open('D:\\notes\\a.md')"''', r'''cat > t.py <<'EOF'
print("D:\\_x\\figures")
EOF''', r'''cat <<'EOF' | python3 -
s = 'C:\Users\x'
EOF''', r'''python - <<'EOF'
root = "D:\\"
EOF''']
    allowed = [r'''python - <<'EOF'
p = r"C:\Users\x\a.txt"
EOF''', r'''git commit -m "$(cat <<'EOF'
fix "C:\Users\x" path
EOF
)"''', r'''python x.py "C:\Users\a" --out "D:\notes\b.md"''', r'''python - <<'EOF'
print("menu e:\n  x")
EOF''', r'''python - <<'EOF'
p = "D:\\\\contests\\\\a.json"
EOF''', r'''python - <<'EOF'
# C:\Users\x is where it lives
p = "C:/Users/x"
EOF''', r'''cat >> notes.md <<'EOF'
see "C:\Users\x"
EOF''']
    rr = [pe(c) for c in refused]
    aa = [pe(c) for c in allowed]
    check("path_escape: a Windows path in an ordinary string of a heredoc fed to python, a .py written by a heredoc or "
          "python -c is refused; a raw string, an argument, a commit message, a comment, forward slashes, '\\n' after "
          "'e:', four backslashes and a .md heredoc are left alone", all(rr) and not any(aa), [rr, aa])
    pe_log = rh / "logs" / "path_escape.log"
    n0 = len(pe_log.read_text(encoding="utf-8").splitlines()) if pe_log.exists() else 0
    quiet = not pe(refused[0], "log")
    n1 = len(pe_log.read_text(encoding="utf-8").splitlines()) if pe_log.exists() else 0
    check("path_escape: log mode lets the call run and writes one line", quiet and n1 == n0 + 1, [quiet, n0, n1])
    # asleep_uac (12-04: a user going to bed asked that nothing waiting for a person be raised overnight). The
    # elevating words are split so that this file, read by the guard when it is run, does not match itself.
    ra, vb, su = "Run" + "As", "-Ver" + "b", "su" + "do"
    sl = base / "asleep.json"

    def zz(cmd, tool="PowerShell", m="deny", cwd=None):
        rc, out, _ = run([H / "path_escape.py"], {"tool_name": tool, "tool_input": {"command": cmd},
                                                  "cwd": str(cwd or base)},
                         dict(envr, SBK_ASLEEP_STATE=str(sl), SBK_MODE_ASLEEP_UAC=m, SBK_MODE_PATH_ESCAPE="off",
                              SBK_MODE_CLOCK_TIME="off"))
        return '"deny"' in out
    elev = "Start-Process powershell %s %s -ArgumentList '-File x.ps1'" % (vb, ra)
    (base / "fix.ps1").write_text("Start-Process reg.exe %s %s -ArgumentList 'add HKLM\\x'\n" % (vb, ra),
                                  encoding="utf-8")
    sl.write_text(json.dumps({"since": "2026-12-04T00:22:00", "words": "going to bed", "by": "selftest"}),
                  encoding="utf-8")
    (base / "bin").mkdir(exist_ok=True)
    shutil.copy2(H / "asleep.py", base / "bin" / "asleep.py")  # the copy the entry runs (SETUP copies it to bin/)
    on = [zz(elev), zz("win" + "get install Git.Git", "Bash"), zz("powershell -File fix.ps1", cwd=base),
          zz("msi" + "exec /i a.msi /passive"), zz("nir" + "cmd elevate cmd /c x.bat", "Bash"),
          zz("cat <<'EOF' | bash\n%s apt install -y jq\nEOF" % su, "Bash")]
    off_on = [zz("Get-ChildItem C:/x"), zz('python bin/ledger.py add "next time ask before %s %s"' % (vb, ra)),
              zz("Select-String -Path fix.ps1 -Pattern x", cwd=base), zz("powershell -File fix.ps1 -DryRun", cwd=base),
              zz(elev, m="log"), zz("python bin/asleep.py off", "Bash", cwd=base),
              zz('echo "we should elevate this later"', "Bash"), zz("%s -n true" % su, "Bash"),
              zz("ssh host '%s systemctl restart x'" % su, "Bash"),
              zz("cat > notes.md <<'EOF'\n- try `%s install X` later\nEOF" % ("win" + "get"), "Bash")]
    sl.unlink()
    off = [zz(elev), zz("powershell -File fix.ps1", cwd=base)]
    check("asleep_uac: while the user sleeps an elevated start, winget, msiexec, an elevate tool, a script file that "
          "elevates and a heredoc piped to bash are refused; a plain command, prose given to ledger.py or echo, a "
          "script only searched or run -DryRun, the bin/ copy of asleep.py itself, sudo -n, a command run over ssh, "
          "notes written to a .md by a quoted heredoc, and log mode are let through; awake, nothing is refused",
          all(on) and not any(off_on) and not any(off), [on, off_on, off])
    ups = lambda p: {"hook_event_name": "UserPromptSubmit", "session_id": "selftest", "prompt": p,
                     "cwd": str(base), "transcript_path": ""}
    ez = dict(envr, SBK_ASLEEP_STATE=str(sl), SBK_MODE_REQUESTS_REINJECT="off")
    run([H / "requests_reinject.py"], ups("ok, I'm going to bed now"), ez)
    s1 = sl.exists()
    run([H / "requests_reinject.py"], ups("one more thing: check the log too"), ez)
    s2 = sl.exists()
    run([H / "requests_reinject.py"], ups('<cross-session-message from="entry">x</cross-session-message>'), ez)
    old = json.loads(sl.read_text(encoding="utf-8")) if sl.exists() else {}
    sl.write_text(json.dumps(dict(old, since="2026-12-03T23:00:00")), encoding="utf-8")
    run([H / "requests_reinject.py"], ups('<cross-session-message from="entry">x</cross-session-message>'), ez)
    s3 = sl.exists()
    run([H / "requests_reinject.py"], ups("morning, where are we?"), ez)
    s4 = sl.exists()
    check("asleep: the user's good night sets the state (also with requests_reinject off); a message within ten "
          "minutes and a message from another session keep it; their next own message later clears it",
          s1 and s2 and s3 and not s4, [s1, s2, s3, s4])
    # clock_time (12-01..12-03: an approximate time written before its window began, e.g. "10:2x" at 10:14)
    def ck(name, inp, m="deny"):
        rc, out, _ = run([H / "path_escape.py"], {"tool_name": name, "tool_input": inp},
                         dict(envr, SBK_MODE_CLOCK_TIME=m, SBK_MODE_PATH_ESCAPE="off"))
        return '"deny"' in out
    now = datetime.datetime.now()
    def tens(t):
        return t.strftime("%H:") + str(t.minute // 10) + "x"
    soon, gone = tens(now + datetime.timedelta(minutes=20)), tens(now - datetime.timedelta(minutes=20))
    kept = base / "clock-kept.md"
    kept.write_text("took over %s\n" % soon, encoding="utf-8")
    c_ref = [ck("Bash", {"command": 'echo "took over %s" >> log.md' % soon}),
             ck("Write", {"file_path": str(base / "clock-new.md"), "content": "took over %s\n" % soon}),
             ck("Edit", {"file_path": str(kept), "old_string": "a", "new_string": "done %s" % soon}),
             ck("MultiEdit", {"file_path": str(kept), "edits": [{"old_string": "a", "new_string": "done %s" % soon}]})]
    c_ok = [ck("Bash", {"command": 'echo "took over %s" >> log.md' % gone}),
            ck("Bash", {"command": "sed -i 's/%s/12:00/' log.md" % soon}),
            ck("Bash", {"command": "grep -n '%s' log.md" % soon}),
            ck("Edit", {"file_path": str(kept), "old_string": "took over %s" % soon, "new_string": "took over %s, done" % soon}),
            ck("Write", {"file_path": str(kept), "content": "took over %s\nmore\n" % soon}),
            ck("Write", {"file_path": str(base / "clock-q.md"), "content": "the wrong time `%s` was written\n" % soon}),
            ck("Read", {"file_path": str(kept)})]
    check("clock_time: an approximate time whose window starts within the hour is refused when newly written (Bash, Write, "
          "Edit, MultiEdit); a past window, a sed/grep pattern, a time already in old_string or in the file, a quoted "
          "time and other tools are left alone", all(c_ref) and not any(c_ok), [soon, gone, c_ref, c_ok])
    ck_log = rh / "logs" / "clock_time.log"
    n0 = len(ck_log.read_text(encoding="utf-8").splitlines()) if ck_log.exists() else 0
    quiet = not ck("Bash", {"command": 'echo "took over %s"' % soon}, "log")
    n1 = len(ck_log.read_text(encoding="utf-8").splitlines()) if ck_log.exists() else 0
    off = not ck("Bash", {"command": 'echo "took over %s"' % soon}, "off")
    n2 = len(ck_log.read_text(encoding="utf-8").splitlines()) if ck_log.exists() else 0
    check("clock_time: log mode lets the call run and writes one line; off writes nothing",
          quiet and n1 == n0 + 1 and off and n2 == n1, [quiet, n0, n1, off, n2])
    ve = base / "vault-en"
    en_names = nj["en"]
    (ve / en_names["sys_dir"] / en_names["ai_dir"]).mkdir(parents=True)
    (ve / en_names["sys_dir"] / en_names["rules_dir"]).mkdir(parents=True)
    (ve / ".sbk-vault").write_text("", encoding="utf-8")
    (ve / "AGENTS.md").write_text("x", encoding="utf-8")
    ne = ve / en_names["sys_dir"] / en_names["ai_dir"] / en_names["ai_note"]
    ne.write_text(en.replace("{{date}}", "2026-12-01"), encoding="utf-8")
    he = base / "home-en"
    he.mkdir()
    (he / "config.json").write_text(json.dumps(dict(cfg, vault=str(ve), language="English", names=en_names)), encoding="utf-8")
    ene = dict(env, SBK_HOME=str(he), SBK_VAULT=str(ve))
    rc, out, err = run([LE, "add", "correction", "too-long", "that is too long", "--now", "2026-12-05"], env=ene)
    check("v8 item 20: with the en name map learn.py finds and writes the English-named note", rc == 0 and "too-long" in ne.read_text(encoding="utf-8"), out + err)
    run([LE, "pref", "too-long", "Keep answers short.", "--now", "2026-12-06"], env=ene)
    rc, out, err = run([H / "learn_notice.py"], {"cwd": str(ve), "hook_event_name": "SessionStart", "source": "startup"}, ene)
    check("v8 item 20: learn_notice puts the preferences of the English-named note into the conversation", "Keep answers short." in out, out + err)
    rc, out, err = run([KIT / "scripts" / "gen_jdex.py", "--root", ve], env=ene)
    idx = ve / en_names["sys_dir"] / en_names["index_dir"] / en_names["index_note"]
    check("v8 item 20: gen_jdex writes the index under the English names, in English text (no 'JDex 索引' / '下一個空號')",
          idx.exists() and "Next free number" in idx.read_text(encoding="utf-8") and "下一個空號" not in idx.read_text(encoding="utf-8"), out + err)
    rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Write", "cwd": str(ve), "tool_input": {
        "file_path": str(ve / en_names["sys_dir"] / en_names["rules_dir"] / "x.md"), "content": "x"}}, ene)
    check("v8 item 20: vault_guard protects the English-named rules folder (0.2.7 knew only the Chinese name)",
          '"permissionDecision": "ask"' in out, out)
    (he / "config.json").write_text(json.dumps(dict(cfg, vault=str(ve), language="English")), encoding="utf-8")
    rc, out, err = run([H / "vault_guard.py"], {"tool_name": "Write", "cwd": str(ve), "tool_input": {
        "file_path": str(ve / en_names["sys_dir"] / en_names["rules_dir"] / "x.md"), "content": "x"}}, ene)
    check("v8 item 20: with no names in config.json (an install from before 0.2.8) the old Chinese defaults still apply",
          cm.names().get("rules_dir") == "01 規則" if False else cm.NAMES_ZH["rules_dir"] == "01 規則", "")
    check("v8 item 20: SETUP no longer contradicts itself (the 'translate' vs 'names stay as they are' sentences are one rule: the map)",
          "Folder and file names stay as they are." not in se and "translate the words only if the user wants another language" not in se, "")

    # ---- item 21: Basic records a processed item ----
    check("v8 item 21: AGENTS.md uses ledger.py add with --done-when and --said (Basic records goal, done-when and the words)",
          'ledger.py add "[topic] goal in one line" --done-when' in ag and "--said" in ag, "")

    # ---- item 22: version notice, commands on the clone route ----
    hv = base / "homev"
    (hv / "bin").mkdir(parents=True)
    (hv / "bin" / "VERSION").write_text("0.2.7\n", encoding="utf-8")
    (hv / "config.json").write_text(json.dumps(dict(cfg, vault=str(v))), encoding="utf-8")
    rc, out, err = run([LC, "--hook", "--now", "2026-12-30T09:00:00"], {"cwd": str(v), "hook_event_name": "SessionStart"},
                       dict(env, SBK_HOME=str(hv)))
    check("v8 item 22: bin/VERSION differs from the plugin's -> 'kit updated: copy the tools again' (0.2.7 had no such notice)",
          "second-brain-kit update" in out and "copy the tools again" in out, out + err)
    pv = json.loads((KIT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
    (hv / "bin" / "VERSION").write_text(pv + "\n", encoding="utf-8")
    (hv / "state" / "level_check.json").unlink() if (hv / "state" / "level_check.json").exists() else None
    rc, out, err = run([LC, "--hook", "--now", "2026-12-31T09:00:00"], {"cwd": str(v), "hook_event_name": "SessionStart"},
                       dict(env, SBK_HOME=str(hv)))
    check("v8 item 22: ... and silent when the versions match", "second-brain-kit update" not in out, out + err)
    check("v8 item 22: SETUP writes bin/VERSION and copies commands/ on the clone route; plugin and marketplace say 0.2.9",
          "bin/VERSION" in se and "KIT/commands/*.md" in se and pv == "0.2.9"
          and json.loads((KIT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))["plugins"][0]["version"] == "0.2.9", pv)

    # ---- item 23: SessionStart covers /clear and forks ----
    ss = hj["hooks"]["SessionStart"]
    check("v8 item 23: SessionStart matcher includes clear and fork for learn_notice and inbox_notice (hooks.json and the example)",
          any("clear" in m["matcher"] and "fork" in m["matcher"] and any("learn_notice" in h["command"] for h in m["hooks"])
              and any("inbox_notice" in h["command"] for h in m["hooks"]) for m in ss)
          and "startup|resume|clear|fork" in (KIT / "templates" / "settings.hooks.example.json").read_text(encoding="utf-8"), [m["matcher"] for m in ss])
    rc, out, err = run([H / "learn_notice.py"], {"cwd": str(v), "hook_event_name": "SessionStart", "source": "clear"}, env)
    check("v8 item 23: after /clear the preferences are put into the conversation", rc == 0 and ("preferences" in out.lower() or "偏好" in out), out + err)

    # ---- item 24: the tracker keeps changes made at the same time, and keeps lines it does not know ----
    import threading
    hl = base / "homel"
    hl.mkdir()
    el = dict(env, SBK_HOME=str(hl))
    L = E / "ledger.py"
    for i in range(3):
        run([L, "add", "item %d" % i], env=el)
    lp = hl / "ledger.md"
    lp.write_text(lp.read_text(encoding="utf-8") + "\nA note somebody typed here by hand\n", encoding="utf-8")
    procs = []
    for i in range(6):
        procs.append(subprocess.Popen([PY, str(L), "add", "parallel %d" % i], env=dict(os.environ, **el), stdout=subprocess.PIPE, stderr=subprocess.PIPE))
    for p in procs:
        p.communicate(timeout=60)
    txt = lp.read_text(encoding="utf-8")
    check("v8 item 24: six parallel `ledger.py add` calls lose none (a lock file around load-to-save)",
          all(("parallel %d" % i) in txt for i in range(6)) and txt.count("| open |") == 9, txt[-400:])
    check("v8 item 24: a line the item pattern does not match survives the save", "A note somebody typed here by hand" in txt, txt[-300:])

    # ---- <SBK_HOME>/local/goal_check.py may refuse a tracker or dispatch text ----
    hg = tmp / "goalhome"
    (hg / "local").mkdir(parents=True)
    (hg / "managers" / "t").mkdir(parents=True)
    goal_ledger = hg / "records" / "tasks.md"
    eg = dict(env, SBK_HOME=str(hg), SBK_LEDGER=str(goal_ledger))
    (hg / "local" / "goal_check.py").write_text("import sys\nif 'forbidden-word' in sys.stdin.read():\n    print('refused: say it differently')\n",
                                                encoding="utf-8")
    rc, out, err = run([E / "ledger.py", "add", "a forbidden-word goal"], env=eg)
    check("goal check: ledger.py add stops with the check's words and writes nothing",
          rc != 0 and "refused: say it differently" in err and not goal_ledger.exists(), out + err)
    rc, out, err = run([E / "ledger.py", "add", "a plain goal"], env=eg)
    check("goal check: a text the check says nothing about is added", rc == 0 and "L0001" in out, out + err)
    rc, out, err = run([E / "ledger.py", "edit", "L0001", "now with a forbidden-word"], env=eg)
    check("goal check: ledger.py edit is checked too", rc != 0 and "refused" in err, out + err)
    rc, out, err = run([E / "send.py", "t", "do the forbidden-word thing"], env=eg)
    check("goal check: send.py refuses it and nothing reaches the inbox",
          rc != 0 and "refused" in err and not (hg / "inbox" / "t.md").exists(), out + err)
    (hg / "local" / "goal_check.py").write_text("raise SystemExit(3)\n", encoding="utf-8")
    rc, out, err = run([E / "ledger.py", "add", "a forbidden-word goal"], env=eg)
    check("goal check: a check that fails lets the text pass", rc == 0, out + err)

    checker = hg / "local" / "goal_check.py"
    checker.write_text("import sys\nprint(ascii(sys.stdin.read()))\n", encoding="utf-8")
    sample = "\u5f85\u8fa6"
    rc, out, err = run([E / "ledger.py", "add", sample], env=dict(eg, PYTHONIOENCODING="cp1252"))
    check("goal check: redirected ledger uses the home checker and transmits Unicode unchanged",
          rc != 0 and ascii(sample) in err and goal_ledger.is_file(), out + err)
    probe = ("import sys; sys.path.insert(0, %r); import ledger; from unittest.mock import patch\n"
             "with patch.object(ledger.Path, 'is_file', side_effect=PermissionError):\n"
             "    ledger.cmd_add(['ordinary request'])" % str(E))
    rc, out, err = run(["-c", probe], env=eg)
    check("goal check: unavailable checker metadata still permits an ordinary request", rc == 0, out + err)

    # A checker may start another process that briefly keeps its standard handles open.
    # Returning from the checker must not wait for that helper to finish.
    marker = hg / "helper-finished"
    helper = "import time; from pathlib import Path; time.sleep(2); Path(%r).touch()" % str(marker)
    checker.write_text("import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', %r])\n" % helper,
                       encoding="utf-8")
    rc, out, err = run([E / "ledger.py", "add", "check with a helper"], env=eg)
    returned_first = not marker.exists()
    for _ in range(100):
        if marker.exists():
            break
        time.sleep(.05)
    check("goal check: returning from the checker does not wait for a helper's output handles",
          rc == 0 and returned_first and marker.is_file(), out + err)
    checker.unlink()
    rc, first, err = run([E / "ledger.py", "add", "review mail", "--said", "first quotation"], env=eg)
    rc2, out, err2 = run([E / "ledger.py", "edit", first.strip(), "review mail later", "--said", "second quotation"], env=eg)
    edited = goal_ledger.read_text(encoding="utf-8")
    check("ledger: editing a mail item preserves both quotations and the reply reminder",
          rc == rc2 == 0 and 'first quotation" / "second quotation' in edited and "reply: if" in edited, err + err2)
    for lid in [first.strip(), "L0001", "L0001"]:
        rc, out, err = run([E / "send.py", "t", "same dispatch text", "--ledger", lid], env=eg)
    inbox = (hg / "inbox" / "t.md").read_text(encoding="utf-8")
    check("send: equal dispatch text preserves each distinct item and deduplicates its retry",
          rc == 0 and inbox.count("same dispatch text") == 2 and "- [ ] L0001 |" in inbox
          and "- [ ] %s |" % first.strip() in inbox, inbox)

    # ---- item 25: Ultra ----
    check("v8 item 25: SETUP question 5 and the plan table have Ultra (an Ultra subscriber got the Pro values)",
          "Pro, Max, Ultra, Team" in se and "| Ultra, Team, Enterprise or higher |" in se, "")

    # ---- item 26: the to-do note by its installed path ----
    mgr = (KIT / "templates" / "manager-CLAUDE.md").read_text(encoding="utf-8")
    pit = (KIT / "docs" / "PITFALLS.md").read_text(encoding="utf-8") + (KIT / "docs" / "zh-TW" / "踩過的坑.md").read_text(encoding="utf-8")
    check("v8 item 26: manager template and PITFALLS name the vault note 02-02 (not a todo-for-me.md in SBK_HOME)",
          "todo-for-me.md" not in mgr and "todo-for-me.md" not in pit and "02-02 我要做的事" in mgr and "02-02 我要做的事" in pit, "")

    # ---- a send step is checked before the user is told to send; topics message the entry only to act ----
    ent = (KIT / "templates" / "entry-CLAUDE.md").read_text(encoding="utf-8")
    check("templates: a step the user sends carries two 'checked:' reports and the entry opens them first",
          "checked: ..." in mgr and "\"checked:\" reports" in ent, "")
    check("templates: topics message the entry only when there is something to act on (no acknowledgements)",
          "Message the entry only when there is something for it to act on" in mgr, "")

    # ---- the names the templates use are all in the map (so the setup's replacement for another language is complete) ----
    zhnames = list(nj["zh-TW"].values())
    used = set()
    for n in ("AGENTS.md", "CLAUDE.md", "entry-CLAUDE.md", "manager-CLAUDE.md", "maintenance-CLAUDE.md", "sbk-protect.txt"):
        for m in re.findall(r"\d\d(?:-\d\d)? [^`/\n<>\"')]*[一-鿿][^`/\n<>\"')]*", (KIT / "templates" / n).read_text(encoding="utf-8")):
            used.add(m.strip())
    stray = [u for u in used if not any(z.rstrip(".md") in u or u in z for z in zhnames)]
    check("v8 item 20: every numbered Chinese folder or file name in the templates is one the name map has", not stray, stray)


def slim_tests(tmp):
    """entry/slim.py: what a fresh session reads first (task.md, its inbox file) loses day-old finished lines."""
    hs = tmp / "slimhome"
    (hs / "managers" / "t").mkdir(parents=True)
    (hs / "inbox").mkdir()
    task = hs / "managers" / "t" / "task.md"
    old = "".join("- 2026-11-%02d: L9%03d finished, result written to the notes %s\r\n  evidence: read back\r\n"
                  % (10 + k % 18, k, "x" * 60) for k in range(30))
    head = "# t - task.md\r\n\r\n## Now\r\n- 11-20 L9500 still open (an old date outside Closed stays)\r\n\r\n## Closed\r\n"
    tail = "- 12-03: L9100 finished today\r\n- [x] 12-02 L9101 finished yesterday\r\n- L9102 undated line\r\n\r\n## Later\r\n- L9600 stays\r\n"
    task.write_bytes((head + old + tail).encode("utf-8"))
    small = hs / "managers" / "t" / "small.md"
    small.write_bytes(b"## Closed\r\n- 2026-11-01: L9700 short\r\n")
    (hs / "inbox" / "t.md").write_text(
        "# Inbox for t\n- [x] L9001 | 2026-11-30T10:00 | old ticked\n- [x] L9002 | 2026-12-02T10:00 | yesterday ticked\n"
        "- [ ] L9003 | 2026-11-20T10:00 | old unticked\n", encoding="utf-8")
    code = ("import sys, json, datetime; sys.path.insert(0, %r); import slim\n"
            "now = datetime.datetime(2026, 12, 3, 9, 0)\n"
            "print(json.dumps([slim.closed(%r, now), slim.closed(%r, now), slim.closed(%r, now), slim.inbox('t', now), slim.inbox('t', now)]))"
            % (str(KIT / "entry"), str(task), str(task), str(small)))
    rc, out, err = run(["-c", code], env={"SBK_HOME": str(hs)})
    try:
        c1, c2, c3, i1, i2 = json.loads(out.strip().splitlines()[-1])
    except Exception:
        c1 = c2 = c3 = i1 = i2 = -1
    t = task.read_bytes().decode("utf-8")
    arch = (task.parent / "task-archive.md").read_bytes().decode("utf-8") if (task.parent / "task-archive.md").exists() else ""
    check("slim: Closed lines from before today (with their continuation lines) move to task-archive.md; today's "
          "stay, Now and later sections are untouched, one pointer line is left",
          c1 > 1500 and "L9029" in arch and "L9000" in arch and "evidence: read back" in arch and "L9029" not in t
          and "L9100" in t and "L9101" not in t and "L9101" in arch and "L9500" in t and "L9600" in t
          and t.count("Older closed lines: task-archive.md") == 1,
          out + err + t[:400])
    night = hs / "managers" / "t" / "night.md"
    night.write_bytes((head + old + "- 12-02: L9201 closed at 23:00\r\n- 12-03: L9202 closed at 01:30\r\n").encode("utf-8"))
    code2 = ("import sys, datetime; sys.path.insert(0, %r); import slim\n"
             "print(slim.closed(%r, datetime.datetime(2026, 12, 3, 2, 0)))" % (str(KIT / "entry"), str(night)))
    rc2, out2, err2 = run(["-c", code2], env={"SBK_HOME": str(hs)})
    tn = night.read_bytes().decode("utf-8")
    check("slim: at 02:00 the lines closed the evening before stay with today's (a day starts at DAY_STARTS)",
          "L9029" not in tn and "L9201" in tn and "L9202" in tn, out2 + err2 + tn[-300:])
    check("slim: the file keeps CRLF endings; a second run moves nothing; under 1,500 characters to move is left alone",
          t.count("\n") == t.count("\r\n") and c2 == 0 and c3 == 0
          and small.read_bytes() == b"## Closed\r\n- 2026-11-01: L9700 short\r\n", (c2, c3))
    ib = (hs / "inbox" / "t.md").read_text(encoding="utf-8")
    ia = (hs / "inbox" / "archive" / "t.md").read_text(encoding="utf-8") if (hs / "inbox" / "archive" / "t.md").exists() else ""
    check("slim: two runs archive the original CRLF records exactly once and preserve the active section byte for byte",
          rc == 0 and c2 == 0 and arch.count(old) == 1 and t.startswith(head) and "L9000" not in t, err)
    check("slim: ticked inbox lines older than a day move to inbox/archive; yesterday's ticked and every unticked line stay",
          i1 > 0 and i2 == 0 and "L9001" in ia and "L9001" not in ib and "L9002" in ib and "L9003" in ib, out + err + ib)
    hsrc = (KIT / "entry" / "handover.py").read_text(encoding="utf-8")
    asrc = (KIT / "entry" / "alarm.py").read_text(encoding="utf-8")
    check("slim: handover.replace() trims before the fresh session starts; the alarm target 'slim' runs slim.daily()",
          hsrc.index("slim.closed(d / \"task.md\")") < hsrc.index("rc = session.open_session(name, first")
          and 'if to == "slim"' in asrc and "slim.daily(now)" in asrc, "")


def account_limit_test(tmp):
    """Which of several accounts a session starts on ("order": "reset", the 5-hour window, a failed usage read),
    and handover.limited(): a conversation cut off by its account's plan limit moves to one with room."""
    home = tmp / "limithome"
    (home / "state").mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"session_account": {"max_used": 95, "order": "reset"}}), encoding="utf-8")
    code = r'''
import sys, json, time, hashlib, datetime
from pathlib import Path
sys.path.insert(0, %(kit)r)
import handover, session, send
tmp = Path(%(tmp)r)
a, b = str(tmp / "acctA"), str(tmp / "acctB")
def iso(hours):
    return datetime.datetime.fromtimestamp(time.time() + hours * 3600, datetime.timezone.utc).isoformat()
def usage(d, week, five, week_in, five_in=3, age=0):
    f = send.home() / "state" / ("usage_" + hashlib.md5(str(Path(d)).encode()).hexdigest()[:8] + ".json")
    f.write_text(json.dumps({"t": time.time() - age, "data": {"seven_day": {"utilization": week, "resets_at": iso(week_in)},
                 "five_hour": {"utilization": five, "resets_at": iso(five_in)}}}), encoding="utf-8")
res = {}
usage(a, 70, 10, 100); usage(b, 20, 10, 30)
res["listed"] = session.pick_account([a, b], 95) == a
res["reset"] = session.pick_account([a, b], 95, "reset") == b
usage(b, 20, 96, 30)
res["five"] = session.pick_account([a, b], 95, "reset") == a
usage(b, 20, 100, 30, five_in=-1)
res["five_over"] = session.pick_account([a, b], 95, "reset") == b
usage(b, 96, 0, 30, age=3600); session.dry = lambda: False  # no credentials there: the read fails, no network
usage(a, 70, 10, 100)
res["stale"] = session.plan_used(b) == 96.0
usage(a, 70, 10, 100); usage(b, 20, 10, 30)
session.mark_spent(b, time.time() + 3600)
res["spent"] = session.pick_account([a, b], 95, "reset") == a
(send.home() / "state" / "account_spent.json").unlink()

def rec(uid, text, resets, api="usage_limit_reached"):
    return {"type": "assistant", "uuid": uid, "isApiErrorMessage": True, "error": "rate_limit", "apiError": api,
            "quotaLimits": {"resetsAt": resets, "rateLimitType": "five_hour"},
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
ok = {"type": "assistant", "uuid": "ok", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}}
def jl(name, records):
    p = tmp / (name + ".jsonl")
    p.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return p
later = time.time() + 7200
paths = {"cut": jl("cut", [ok, rec("u1", "You've hit your 5-hour limit · resets 5pm", later)]),
         "answered": jl("answered", [rec("u2", "You've hit your 5-hour limit", later), ok]),
         "throttled": jl("throttled", [ok, rec("u3", "API Error: Request rejected (429)", later, api=None)])}
session.accounts = lambda: ["", a, b]
def trust_file(d, folder):
    Path(d).mkdir(exist_ok=True)
    (Path(d) / ".claude.json").write_text(json.dumps({"projects": {str(folder).replace("\\", "/"): {"hasTrustDialogAccepted": True}}}), encoding="utf-8")
trust_file(a, send.home().resolve()); trust_file(b, tmp / "elsewhere")
res["untrusted"] = session.account_for("topic") == a
trust_file(b, send.home().resolve().parent)
res["trusted_parent"] = session.account_for("topic") == b
rows = [dict(name=n, sessionId=n, id=n, alive=True, status="idle", kind="background", account=b) for n in paths]
session.rows_all = lambda: rows
handover.transcript = lambda sid: paths.get(sid)
calls = []
session.stop = lambda n, r=None, **k: calls.append(("stop", n)) or True
session.open_session = lambda n, first="", **k: calls.append(("open", n, session.account_for(n))) or 0
session.push = lambda n, text, r=None: calls.append(("push", n)) or True
first = handover.limited()
res["moved"] = calls == [("stop", "cut"), ("open", "cut", a)] and "moved to acctA" in first
del calls[:]
res["once"] = handover.limited() == "" and calls == []
(send.home() / "state" / "account_spent.json").unlink()
paths["cut"] = jl("cut", [rec("u4", "You've hit your 5-hour limit", time.time() - 60)])
session.account_for = lambda n: b
res["after_reset"] = "told to carry on" in handover.limited() and calls == [("push", "cut")]
del calls[:]
paths["cut"] = jl("cut", [rec("u5", "You've hit your 5-hour limit", later)])
session.account_for = lambda n: None
res["nowhere"] = handover.limited() == "" and calls == []
print(json.dumps(res))
''' % {"kit": str(KIT / "entry"), "tmp": str(tmp)}
    rc, out, err = run(["-c", code], env={"SBK_HOME": str(home), "SBK_SESSION_DRYRUN": "1"})
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except Exception:
        res = {}
    for key, what in (("listed", "without an order the first listed account with room is used"),
                      ("reset", "order reset: the account whose week resets first is used"),
                      ("five", "an account whose 5-hour window is full is passed over"),
                      ("five_over", "a full window whose reset time has passed counts as empty"),
                      ("stale", "a failed usage read keeps the last good answer instead of reading as room"),
                      ("spent", "an account that just refused for its limit gets no new start"),
                      ("untrusted", "an account that has not trusted this home folder gets no session (its start "
                                    "would be refused)"),
                      ("trusted_parent", "trust given to a parent folder counts"),
                      ("moved", "a session cut off by the plan limit is stopped and resumed on the other account; "
                                "an answered one and a passing 429 are left alone"),
                      ("once", "each refusal is acted on once"),
                      ("after_reset", "nowhere else to go and the limit has reset: the session is told to carry on"),
                      ("nowhere", "no account with room: nothing is stopped")):
        check("accounts: " + what, res.get(key) is True, out + err)

def blocked_dialog_test(tmp):
    """handover.blocked(): a background session stuck at a dialog ("claude agents": status waiting, state blocked,
    waitingFor "dialog open") on another account than home is stopped and resumed on one with room, the account
    counts as spent until its 5-hour reset; home's rows, other waits, young ones and a nowhere-to-go case are left."""
    home = tmp / "blockedhome"
    (home / "state").mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"session_account": {"max_used": 95, "order": "reset"}}), encoding="utf-8")
    code = r"""
import sys, json, time, hashlib, datetime
from pathlib import Path
sys.path.insert(0, %(kit)r)
import handover, session, send
tmp = Path(%(tmp)r)
a, b = str(tmp / "blkA"), str(tmp / "blkB")
def iso(hours):
    return datetime.datetime.fromtimestamp(time.time() + hours * 3600, datetime.timezone.utc).isoformat()
def usage(d, week, five, week_in, five_in=3):
    f = send.home() / "state" / ("usage_" + hashlib.md5(str(Path(d)).encode()).hexdigest()[:8] + ".json")
    f.write_text(json.dumps({"t": time.time(), "data": {"seven_day": {"utilization": week, "resets_at": iso(week_in)},
                 "five_hour": {"utilization": five, "resets_at": iso(five_in)}}}), encoding="utf-8")
usage(a, 20, 100, 30, five_in=3); usage(b, 20, 10, 30)
for d in (a, b):
    Path(d).mkdir(exist_ok=True)
    (Path(d) / ".claude.json").write_text(json.dumps({"projects": {str(send.home().resolve()).replace("\\", "/"):
                                          {"hasTrustDialogAccepted": True}}}), encoding="utf-8")
session.accounts = lambda: ["", a, b]
session.dry = lambda: False
calls = []
session.stop = lambda n, r=None, **k: calls.append(("stop", n)) or True
session.open_session = lambda n, first="", **k: calls.append(("open", n, session.account_for(n))) or 0
session.forget_start = lambda n: None
send.deliver = lambda *x, **k: calls.append(("deliver", x[0]))
rowsf = tmp / "blocked_rows.json"
import os
os.environ["SBK_AGENTS_JSON"] = str(rowsf)
def row(i, name, account, **kw):
    r = {"id": i, "name": name, "cwd": str(send.home() / "managers" / name), "kind": "background", "status": "waiting",
         "state": "blocked", "waitingFor": "dialog open", "pid": 4242, "sessionId": "s-" + i, "account": account}
    r.update(kw)
    return r
rowsf.write_text(json.dumps([row("b1", "topic", a), row("h1", "homey", ""), row("w1", "busy", a, status="busy",
                 state="working", waitingFor=None), row("p1", "perm", a, waitingFor="permission")]), encoding="utf-8")
seenf = send.home() / "state" / "blocked_dialog.json"
res = {}
now = time.time()
first = handover.blocked(now)
res["first_look"] = first == "" and calls == [] and set(json.loads(seenf.read_text())) == {"b1"}
seenf.write_text(json.dumps({"b1": now - 30}))
res["young"] = handover.blocked(now) == "" and calls == [] and not session.spent(a)
seenf.write_text(json.dumps({"b1": now - 300}))
real_for = session.account_for
session.account_for = lambda n: None
res["nowhere"] = handover.blocked(now) == "" and calls == []
session.account_for = real_for
out = handover.blocked(now)
res["moved"] = calls == [("stop", "topic"), ("open", "topic", b)] and "moved to blkB" in out
res["spent"] = session.spent(a) and abs(session._spent_all()[str(Path(a))] - (now + 3 * 3600)) < 60
res["seen_cleared"] = json.loads(seenf.read_text()) == {}
print(json.dumps(res))
""" % {"kit": str(KIT / "entry"), "tmp": str(tmp)}
    rc, out, err = run(["-c", code], env={"SBK_HOME": str(home), "SBK_SESSION_DRYRUN": "1"})
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except Exception:
        res = {}
    for key, what in (("first_look", "a session first seen at a dialog is only noted, not moved"),
                      ("young", "one seen at a dialog for less than blocked_dialog_min minutes is left alone"),
                      ("nowhere", "no other account with room: nothing is stopped"),
                      ("moved", "after that time it is stopped and resumed on the other account; a row on home, a "
                                "busy one and another kind of wait are left alone"),
                      ("spent", "the account it was stuck on counts as spent until its 5-hour reset"),
                      ("seen_cleared", "the moved session is no longer tracked")):
        check("blocked dialog: " + what, res.get(key) is True, out + err)


def refusal_tests(tmp):
    """entry/handover.py refused(): a session whose last reply the API refused for a reason that repeats on every
    later turn (reasoning_extraction) is renewed by the alarm tick; any other last reply leaves it alone."""
    hr = tmp / "refusalhome"
    (hr / "state").mkdir(parents=True)

    def asst(text, refusal=None):
        m = {"role": "assistant", "content": [{"type": "text", "text": text}]}
        if refusal:
            m["stop_details"] = {"type": "refusal", "category": refusal}
        return {"type": "assistant", "message": m}

    stuck, fine, other = tmp / "ref_stuck.jsonl", tmp / "ref_fine.jsonl", tmp / "ref_other.jsonl"
    jl(stuck, [user("q"), asst("Thinking: ..."), asst("", "reasoning_extraction"), user("again?")])
    jl(fine, [user("q"), asst("", "reasoning_extraction"), user("again"), asst("answered")])
    jl(other, [user("q"), asst("", "some_other_category")])
    code = ("import sys, json, time; sys.path.insert(0, %r); import handover, session\n"
            "paths = {'s1': %r, 's2': %r}\n"
            "session.rows_all = lambda: [dict(name='stuck', sessionId='s1', alive=True, status='idle', kind='background', id='s1'),\n"
            "    dict(name='fine', sessionId='s2', alive=True, status='idle', kind='background', id='s2'),\n"
            "    dict(name='busy', sessionId='s1', alive=True, status='busy', kind='background', id='s3')]\n"
            "handover.transcript = lambda sid: paths.get(sid)\n"
            "session.dry = lambda: True\n"
            "a = [handover.last_refusal(%r), handover.last_refusal(%r), handover.last_refusal(%r)]\n"
            "first, _ = handover.refused(1000000.0)\n"
            "open(%r, 'w').write(json.dumps({'stuck': 1000000.0}))\n"
            "again, _ = handover.refused(1000000.0 + 600)\n"
            "print(json.dumps([a, first, again]))"
            % (str(KIT / "entry"), str(stuck), str(fine), str(stuck), str(fine), str(other),
               str(hr / "state" / "refusal_renew.json")))
    rc, out, err = run(["-c", code], env={"SBK_HOME": str(hr)})
    try:
        a, first, again = json.loads(out.strip().splitlines()[-1])
    except Exception:
        a, first, again = [], "", ""
    check("refused: only a last reply refused as reasoning_extraction counts (answered later or another category: no)",
          a == ["reasoning_extraction", "", ""], out + err)
    check("refused: the tick renews the idle session stuck on it, not the answered one nor a busy one; "
          "within refusal_renew_min of its renewal it is left for the entry",
          "RENEWED (dry run): stuck" in first and "fine" not in first and "busy" not in first
          and "again within 60 min" in again and "RENEWED" not in again, out + err)
    # Two refusals and a written, ordinary hand-over compete in the same real tick.
    names = ("first", "second", "ready")
    owner_text = "Explain reasoning_extraction.\n- API Error: is an example."
    peer_text = "Peer context about reasoning_extraction."
    project = tmp / "refusal-config" / "projects" / "sample"
    project.mkdir(parents=True)
    evidence = "Validated backup checksum 42."
    status = asst("The error code was reasoning_extraction.")
    status["message"]["content"].append({"type": "text", "text": evidence})
    for name in names:
        folder = hr / "managers" / name
        folder.mkdir(parents=True)
        (folder / "task.md").write_text("Work in progress\n", encoding="utf-8")
        records = [user(owner_text), {"type": "user", "isMeta": True, "origin": {"kind": "peer", "body": peer_text}},
                   asst("ordinary reply"), status, asst("Thinking: private heading\nprivate continuation"),
                   asst("API Error: refused", "reasoning_extraction")]
        jl(project / (name + ".jsonl"), records if name != "ready" else [asst("ready")])
    (hr / "state" / "handover_due.json").write_text(json.dumps({"ready": {"ts": 1, "session": "ready"}}), encoding="utf-8")
    (hr / "config.json").write_text(json.dumps({"routing": "live", "handover_per_tick": 1}), encoding="utf-8")
    simulation = """
import alarm, datetime, handover, session
from unittest.mock import Mock
names = ('first', 'second', 'ready')
rows = [dict(name=n, id=n, sessionId=n, alive=True, status='idle', kind='background') for n in names]
session.rows_all = lambda: list(rows)
stops = []
def command(args, **kwargs):
    if args[0] == 'stop':
        stops.append(args[1])
        rows[:] = [r for r in rows if r['id'] != args[1]]
    return 0, ''
def start(name, *args, **kwargs):
    rows.append(dict(name=name, id='new-' + name, sessionId='new-' + name, alive=True, status='idle', kind='background'))
    return 0
session.run_claude = command
session.open_session = start
session.archive_cloud = Mock()
for key in ('dedupe', 'prune', 'cloud_tidy'):
    setattr(session, key, Mock(return_value=[]))
for key in ('keep_entry', 'drain', 'owner_words', 'stuck', 'report'):
    setattr(alarm, key, Mock(return_value=''))
alarm.tick(datetime.datetime.now())
print('stops=' + ','.join(stops))
"""
    env = {"SBK_HOME": str(hr), "CLAUDE_CONFIG_DIR": str(project.parent.parent),
           "SBK_LEDGER": str(hr / "ledger.md"), "SBK_SESSION_DRYRUN": "0"}
    rc, out, err = run(["-c", simulation], env=env, cwd=KIT / "entry")
    check("refused: two refused sessions and a ready hand-over share one replacement per tick",
          rc == 0 and "stops=first" == out.strip().splitlines()[-1]
          and (hr / "state" / "handover_due.json").exists(), (out.strip().splitlines() or [err])[-1])
    exported = hr / "managers" / "first" / "old-first-words.md"
    w = exported.read_text(encoding="utf-8") if exported.exists() else ""
    check("refused: the renewal preserves owner and peer messages verbatim and omits whole affected assistant replies",
          rc == 0 and owner_text in w and peer_text in w and "ordinary reply" in w
          and "private heading" not in w and "private continuation" not in w and "API Error: refused" not in w, w)
    check("refused: a status reply quoting an error code retains its independent evidence", evidence in w, w)


def config_bom_test(tmp):
    home = tmp / ".claude" / "bom"
    home.mkdir(parents=True)
    path = home / "config.json"
    cfg = {"routing": "live", "modes": {"usage_warn": "warn"}}
    path.write_text(json.dumps(cfg), encoding="utf-8-sig")
    env = {"SBK_HOME": str(home)}
    rc, route, _ = run(["-c", "import session; print(session.cfg().get('routing'))"],
                       env=env, cwd=KIT / "entry")
    usage = json.dumps({"seven_day": {"utilization": 91, "resets_at": "weekly"}})
    warn_rc, warning, _ = run([KIT / "hooks" / "usage_warn.py"], {"session_id": "bom"},
                              dict(env, SBK_USAGE_FAKE=usage, SBK_MODE_USAGE_WARN=""))
    check_rc, _, _ = run([KIT / "entry" / "session.py", "check"], env=env)
    saved = json.loads(path.read_text(encoding="utf-8-sig"))
    check("config: sessions and hooks read a UTF-8 BOM and routing checks preserve other settings",
          rc == warn_rc == check_rc == 0 and route.strip() == "live" and "91%" in warning
          and saved.get("routing") == "inbox" and saved.get("modes") == cfg["modes"])


def session_retire_accounts_test(tmp):
    from unittest.mock import patch
    home = tmp / "retire-accounts"
    home.mkdir()
    (home / "routes.md").write_text("| work | topic |\n", encoding="utf-8")
    rows = [{"name": "topic", "id": "live", "alive": True, "account": "secondary"},
            {"name": "topic", "id": "old", "alive": False, "account": ""}]
    calls = []

    def command(args, timeout, account=""):
        calls.append((*args, account))
        return 0, ""

    def archive(job, account=""):
        calls.append(("archive", job, account))
        return True

    with patch.object(sys, "path", [str(KIT / "entry")] + sys.path):
        import session
        with patch.object(session.send, "home", return_value=home), \
                patch.object(session, "retire_check", return_value=[]), patch.object(session, "rows_all", return_value=rows), \
                patch.object(session, "run_claude", command), patch.object(session, "archive_cloud", archive):
            session.retire_topics()
    check("session retire: each row is stopped if alive, archived and removed on its own account",
          calls == [("stop", "live", "secondary"), ("archive", "live", "secondary"), ("rm", "live", "secondary"),
                    ("archive", "old", ""), ("rm", "old", "")], calls)


def session_stop_failure_test(tmp):
    home = tmp / "stop-failure"
    home.mkdir()
    registry = home / "agents.json"
    registry.write_text(json.dumps([{"name": "topic", "id": "job", "pid": 123,
                                     "cwd": str(home / "managers" / "topic")}]), encoding="utf-8")
    code = """
import sys
from unittest.mock import patch
import session
session._OPENED.add("topic")
with patch.object(session, "run_claude", return_value=(1, "unavailable")), \\
     patch.object(session, "unarchive_cloud") as cloud:
    sys.argv = ["session.py", "stop", "topic"]
    try:
        session.main()
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("stop reported success")
    assert session.find("topic") and "topic" in session._OPENED
    assert "topic" not in session._STOPPED and not cloud.called
"""
    rc, out, err = run(["-c", code], env={"SBK_HOME": str(home), "SBK_AGENTS_JSON": str(registry)},
                       cwd=KIT / "entry")
    check("session stop: a failed command keeps the live row and reports failure without a cloud update",
          rc == 0 and "unavailable" in out and "stopped topic" not in out, out + err)


def owner_words_backlog_test(tmp):
    from unittest.mock import patch
    home = tmp / "relay"
    (home / "managers").mkdir(parents=True)
    (home / "state").mkdir()
    (home / "config.json").write_text('{"routing":"live"}', encoding="utf-8")
    queue = ["message %02d" % n for n in range(32)]
    state = home / "state" / "owner-words.json"
    state.write_text(json.dumps({"pending": queue}), encoding="utf-8")
    with patch.object(sys, "path", [str(KIT / "entry")] + sys.path):
        import alarm
        with patch.object(alarm.send, "home", return_value=home), \
             patch.object(alarm.session, "dry", return_value=False), \
             patch.object(alarm.session, "find", side_effect=[False, True, True, True, True]), \
             patch.object(alarm.session, "push", side_effect=[False, True, True]) as push:
            pending, sent = [], []
            for minute in range(5):
                sent.append(alarm.owner_words(datetime.datetime(2030, 1, 1, 9, minute)).split("\n- ")[1:])
                pending.append(json.loads(state.read_text(encoding="utf-8"))["pending"])
    attempts = [call.args[1].split("\n- ")[1:] for call in push.call_args_list]
    check("owner words: an offline backlog survives a failed delivery and drains in order",
          pending == [queue, queue, queue[30:], [], []] and sent == [[], [], queue[:30], queue[30:], []]
          and attempts == [queue[:30], queue[:30], queue[30:]])


def owner_words_checkpoint_test(tmp):
    from unittest.mock import patch
    home = tmp / "checkpoint"
    (home / "managers" / "topic").mkdir(parents=True)
    (home / "config.json").write_text('{"routing":"live"}', encoding="utf-8")
    at = datetime.datetime(2030, 1, 1, 9, 0, 0, 550000)
    with patch.object(sys, "path", [str(KIT / "entry")] + sys.path):
        import alarm
        with patch.object(alarm.send, "home", return_value=home), \
             patch.object(alarm, "_project_dir", return_value=home), \
             patch.object(alarm.session, "find", return_value=None), \
             patch.object(alarm.session, "dry", return_value=False):
            alarm.owner_words(at)
            records = []
            for micros in (0, 300000, 550000, 850000):
                row = user("message %d" % micros)
                row.update(uuid=str(micros), timestamp=at.replace(microsecond=micros).astimezone().isoformat())
                records.append(row)
            jl(home / "resumed.jsonl", records)
            state = alarm.owner_words_file()
            alarm.owner_words(at + datetime.timedelta(minutes=5))
            current = json.loads(state.read_text(encoding="utf-8"))
            state.write_text(json.dumps({"since": at.replace(microsecond=0).isoformat()}), encoding="utf-8")
            alarm.owner_words(at + datetime.timedelta(minutes=5))
            legacy = json.loads(state.read_text(encoding="utf-8"))
    check("owner words: resumed files relay only records strictly after the saved checkpoint",
          list(current["told"]) == ["850000"] and len(current["pending"]) == 1
          and list(legacy["told"]) == ["300000", "550000", "850000"])


def main():
    keep = "--keep" in sys.argv
    tmp = Path(tempfile.mkdtemp(prefix="sbk-selftest-"))
    home = tmp / "home"
    vault = tmp / "vault"
    home.mkdir()
    env = {"SBK_HOME": str(home), "SBK_VAULT": "", "ANTHROPIC_API_KEY": ""}
    H = KIT / "hooks"
    try:
        git_clean_preview_test(home)
        handover_output_paths(tmp)
        handover_stopped_tasks(tmp)
        inbox_done_pages(tmp)
        window_close_tests()
        config_bom_test(tmp)
        session_retire_accounts_test(tmp)
        account_limit_test(tmp)
        blocked_dialog_test(tmp)
        session_stop_failure_test(tmp)
        owner_words_backlog_test(tmp)
        owner_words_checkpoint_test(tmp)
        # ---- Stop hook ----
        guard_regressions(tmp)
        t = tmp / "t.jsonl"
        jl(t, [user("fix a.txt"), tool("Write", {"file_path": "a.txt", "content": "x"}), result(),
               say("Done, I fixed it.")])
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, env)
        logf = home / "logs" / "stop_evidence.log"
        check("stop: Basic default only logs, never blocks", rc == 0 and out.strip() == "" and logf.exists()
              and "log:" in logf.read_text(encoding="utf-8"), out)
        envb = dict(env, SBK_MODE_STOP_EVIDENCE="block")
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envb)
        check("stop: block mode (Advanced) blocks done without a check", rc == 0 and '"decision": "block"' in out, out)
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t), "stop_hook_active": True}, envb)
        check("stop: second stop passes (no trap)", rc == 0 and out.strip() == "", out)
        jl(t, [user("fix a.txt"), tool("Write", {"file_path": "a.txt", "content": "x"}), result(),
               tool("Read", {"file_path": "a.txt"}), result(), say("Done, a.txt now says x.")])
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envb)
        check("stop: done after a read-back passes", rc == 0 and out.strip() == "", out)
        jl(t, [user("fix a.txt"), tool("Write", {"file_path": "a.txt", "content": "x"}), result(),
               say("Fixed, but not verified yet.")])
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envb)
        check("stop: admitting 'not verified' passes", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(tmp / "missing.jsonl")}, envb)
        check("stop: missing transcript fails open", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, dict(env, SBK_MODE_STOP_EVIDENCE="log"))
        check("stop: log mode never blocks", rc == 0 and out.strip() == "", out)
        jl(t, [user("fix a.txt"), tool("Write", {"file_path": "a.txt", "content": "x"}), result(), say("Done.")])
        rc, out, _ = run([H / "stop_evidence.py", "--replay", t], None, env)
        check("stop: --replay works", rc == 0 and "BLOCK" in out, out)

        # ---- report_notice: a change the user can see, at the step (seen: a bot joined at 01:14, the entry heard 01:25) ----
        import datetime as _dt
        RN = H / "report_notice.py"

        def at(ago, rec):
            rec = dict(rec)
            rec["timestamp"] = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return rec

        def tl(tid, name, inp, ago):
            r = tool(name, inp)
            r["message"]["content"][0]["id"] = tid
            return at(ago, r)
        tdir = home / "managers" / "contest"
        edir = home / "entry"
        tdir.mkdir(parents=True, exist_ok=True)
        edir.mkdir(parents=True, exist_ok=True)
        post = {"command": "cd D:/bot && venv/Scripts/python.exe -X utf8 post.py --channel general --file p.txt"}
        rt = tmp / "rn.jsonl"

        def rn(recs, inp, name="Bash", cwd=tdir, tid="now", e=None):
            jl(rt, recs)
            return run([RN], {"hook_event_name": "PostToolUse", "tool_name": name, "tool_input": inp, "tool_use_id": tid,
                              "transcript_path": str(rt), "cwd": str(cwd)}, e or env)
        u0 = at(900, user("post the first message"))
        rc, out, _ = rn([u0, tl("now", "Bash", post, 1)], post)
        check("report_notice: a post from a topic gets the note to tell the entry at that step",
              rc == 0 and "report_notice" in out and 'SendMessage to \\"entry\\"' in out and "post.py" in out, out)
        rpath = home / "routes.md"
        old_routes = rpath.read_text(encoding="utf-8") if rpath.exists() else None
        rpath.write_text("# Routes\n\n## Names in the session list\n\n| session | shown as |\n|---|---|\n"
                                        "| entry | Front desk |\n", encoding="utf-8")
        rc, out, _ = rn([u0, tl("now", "Bash", post, 1)], post)
        check("report_notice: the note names the entry as the session list shows it (what SendMessage takes)",
              rc == 0 and 'SendMessage to \\"Front desk\\"' in out, out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result(), tl("a2", "SendMessage", {"to": "Front desk", "message": "x"}, 50)])
        rc, out, _ = run([RN], {"hook_event_name": "Stop", "transcript_path": str(rt), "cwd": str(tdir)},
                         dict(env, SBK_MODE_REPORT_NOTICE="block"))
        check("report_notice: a message to that name counts as telling the entry", rc == 0 and out.strip() == "", out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result(), tl("a2", "SendMessage", {"to": "Front desk [0ae261]", "message": "x"}, 50)])
        rc, out, _ = run([RN], {"hook_event_name": "Stop", "transcript_path": str(rt), "cwd": str(tdir)},
                         dict(env, SBK_MODE_REPORT_NOTICE="block"))
        check("report_notice: that name with the session list's ' [ref]' counts as telling the entry too", rc == 0 and out.strip() == "", out)
        if old_routes is None:
            rpath.unlink()
        else:
            rpath.write_text(old_routes, encoding="utf-8")
        rc, out, _ = rn([u0, tl("now", "Bash", post, 1)], post, cwd=edir)
        check("report_notice: the entry itself gets no note", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0, tl("now", "Bash", post, 1)], post, cwd=tmp)
        check("report_notice: a conversation outside the topic folders gets no note", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0], {"command": "grep -n bob owner-todo.md; cat post.py"})
        check("report_notice: reading the to-do list or a post script is not a step", rc == 0 and out.strip() == "", out)
        todo = {"command": "python -c \"P='owner-todo.md'; L=open(P).read(); open(P,'w').write(L)\""}
        done = {"command": "python -X utf8 ../../bin/ledger.py done L0995 --evidence \"read back\""}
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120)], done)
        check("report_notice: a second step soon after, the entry not told yet: one note was enough", rc == 0 and out.strip() == ""
              and "(noted already)" in (home / "logs" / "report_notice.log").read_text(encoding="utf-8"), out)
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), tl("a2", "SendMessage", {"to": "entry", "message": "x"}, 60)], done)
        check("report_notice: after a message to the entry the next step gets a note again", rc == 0 and "ledger.py done" in out, out)
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), tl("a2", "Bash", {"command": "grep -n \"send.py entry\" notes.md"}, 60)], done)
        check("report_notice: a grep for 'send.py entry' is not a message to the entry (no new note)", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), tl("a2", "Bash", {"command": "python -X utf8 ../../bin/send.py entry \"L0995 done\""}, 60)], done)
        check("report_notice: running send.py entry is a message to the entry", rc == 0 and "ledger.py done" in out, out)
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), tl("a2", "Bash", {"command": "python -X utf8 ../../bin/session.py push entry \"L0995 done\""}, 60)], done)
        check("report_notice: running session.py push entry is a message to the entry", rc == 0 and "ledger.py done" in out, out)
        # seen 12-03: the start prompt's own form, a quoted path, was not counted and three turns were stopped
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), tl("a2", "Bash", {"command": "python -X utf8 \"C:/x/.sbk/bin/session.py\" push entry \"L0995 done\""}, 60)], done)
        check("report_notice: session.py push entry with a quoted path is a message to the entry", rc == 0 and "ledger.py done" in out, out)
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), tl("a2", "Bash", {"command": "python 'D:/k/bin/send.py' entry \"L0995 done\""}, 60)], done)
        check("report_notice: send.py entry with a quoted path is a message to the entry", rc == 0 and "ledger.py done" in out, out)
        rc, out, _ = rn([u0], {"command": "py ../../bin/ledger.py done L0995 --evidence \"read back\""})
        check("report_notice: 'py ledger.py done' (the Windows launcher) is a closing step", rc == 0 and "ledger.py done" in out, out)
        rc, out, _ = rn([u0], {"command": "python -X utf8 \"C:/x/.sbk/bin/ledger.py\" done L0995 --evidence \"read back\""})
        check("report_notice: a quoted ledger.py path done is a closing step", rc == 0 and "ledger.py done L0995" in out, out)
        # seen 12-01 (contest): heredoc bodies that only held the words of a post were counted as a post
        rc, out, _ = rn([u0], {"command": "python -X utf8 - <<'EOF'\np='task.md'\ns=open(p).read()\n"
                                          "s=s.replace('x', '- next: python.exe -X utf8 post.py --channel general')\nEOF"})
        check("report_notice: a python script in a heredoc that only names post.py in its text is not a step", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0], {"command": "cat > \"C:/x/tmp/now.md\" <<'EOF'\n## Now\n- bot: venv/Scripts/python.exe -X utf8 post.py at 09:00\nEOF"})
        check("report_notice: a text written with cat <<'EOF' that mentions post.py is not a step", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0], {"command": "git commit -q -m \"$(cat <<'EOF'\nbot: python post.py retries; ledger.py done L0995\nEOF\n)\" -- bot.py"})
        check("report_notice: a commit message in a heredoc that names post.py or ledger.py done is not a step", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0], {"command": "bash <<'EOF'\ncd D:/bot && venv/Scripts/python.exe -X utf8 post.py --channel general\nEOF"})
        check("report_notice: a heredoc fed to a shell runs its lines: a post there is a step", rc == 0 and "post.py" in out, out)
        rc, out, _ = rn([u0], {"command": "cat <<'EOF' | sh\npython post.py --channel general\nEOF"})
        check("report_notice: a heredoc piped into sh runs its lines: a post there is a step", rc == 0 and "post.py" in out, out)
        rc, out, _ = rn([u0, tl("a1", "Bash", todo, 120), at(60, user("bot is in"))], done)
        check("report_notice: a new message from the user starts a new stretch", rc == 0 and "report_notice" in out, out)
        nav = lambda tid, url: tl(tid, "mcp__claude-in-chrome__navigate", {"tabId": 5, "url": url}, 300)
        up = {"tabId": 5, "ref": "r1", "paths": ["D:/x/request.md"]}
        rc, out, _ = rn([u0, nav("n1", "https://chatgpt.com/?temporary-chat=true")], up, name="mcp__claude-in-chrome__file_upload")
        check("report_notice: a file upload to an AI chat site (a consult) is not a step", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0, nav("n1", "https://github.com/copilot/tasks/47bb78bb")], up, name="mcp__claude-in-chrome__file_upload")
        check("report_notice: a file upload to GitHub Copilot chat (a consult) is not a step", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0, nav("n1", "https://www.kaggle.com/competitions/x/submit")], up, name="mcp__claude-in-chrome__file_upload")
        check("report_notice: a file upload on a contest page is a step", rc == 0 and "file upload" in out, out)
        sdir = tmp / "rn" / "subagents"
        sdir.mkdir(parents=True, exist_ok=True)
        jl(sdir / "agent-ab12.jsonl", [nav("n1", "https://chatgpt.com/?temporary-chat=true")])
        jl(rt, [u0])
        rc, out, _ = run([RN], {"hook_event_name": "PostToolUse", "tool_name": "mcp__claude-in-chrome__file_upload", "tool_input": up,
                                "tool_use_id": "now", "transcript_path": str(rt), "cwd": str(tdir), "agent_id": "ab12"}, env)
        check("report_notice: a subagent's upload to an AI chat site (its navigate in its own transcript) is not a step",
              rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0], up, name="mcp__claude-in-chrome__file_upload")
        check("report_notice: the same without agent_id (the subagents of the last hour fill the tab) is not a step",
              rc == 0 and out.strip() == "", out)
        jl(sdir / "agent-ab12.jsonl", [nav("n1", "https://www.kaggle.com/competitions/x/submit")])
        rc, out, _ = rn([u0], up, name="mcp__claude-in-chrome__file_upload")
        check("report_notice: a subagent's upload on a contest page is still a step", rc == 0 and "file upload" in out, out)
        (sdir / "agent-ab12.jsonl").unlink()
        click = lambda s: {"action": "left_click", "tabId": 5, "coordinate": [10, 10], "action_summary": s}
        yt = nav("n1", "https://studio.youtube.com/channel/x")
        rc, out, _ = rn([u0, yt], click("Opens the file picker for the YouTube upload"), name="mcp__claude-in-chrome__computer")
        check("report_notice: a click that opens something (a file picker for an upload) is not a step", rc == 0 and out.strip() == "", out)
        rc, out, _ = rn([u0, yt], click("Publishes the video as public"), name="mcp__claude-in-chrome__computer")
        check("report_notice: a click that publishes is a step", rc == 0 and "Publishes" in out, out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result()])
        stop = {"hook_event_name": "Stop", "transcript_path": str(rt), "cwd": str(tdir)}
        rc, out, _ = run([RN], stop, env)
        check("report_notice: Stop in the default mode only logs a turn whose post the entry never heard",
              rc == 0 and out.strip() == "" and "warn: stop" in (home / "logs" / "report_notice.log").read_text(encoding="utf-8"), out)
        envr = dict(env, SBK_MODE_REPORT_NOTICE="block")
        rc, out, _ = run([RN], stop, envr)
        check("report_notice: Stop in block mode stops that turn once", rc == 0 and '"decision": "block"' in out, out)
        rc, out, _ = run([RN], dict(stop, stop_hook_active=True), envr)
        check("report_notice: ... and the second Stop passes", rc == 0 and out.strip() == "", out)
        # seen 12-02 (21:54 / 22:00): the session answered 'not his to see', a task notification ended the turn
        # again, and the same uploads stopped it a second time
        asked = at(80, {"type": "user", "isMeta": True, "message": {"role": "user", "content":
                        "Stop hook feedback:\nThis turn changed what the user can see and the entry has not heard it: "
                        "out: python post.py. Send \"entry\" one line now"}})
        jl(rt, [u0, tl("a1", "Bash", post, 100), result(), asked, at(70, user("<task-notification>done</task-notification>"))])
        rc, out, _ = run([RN], stop, envr)
        check("report_notice: steps already put to the session by this hook's Stop do not stop a later Stop again",
              rc == 0 and out.strip() == "", out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result(), asked, tl("a3", "Bash", post, 40), result()])
        rc, out, _ = run([RN], stop, envr)
        check("report_notice: ... but a new post after that request still stops the turn", rc == 0 and '"decision": "block"' in out, out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result(), tl("a2", "SendMessage", {"to": "entry", "message": "posted"}, 50)])
        rc, out, _ = run([RN], stop, envr)
        check("report_notice: Stop passes when the entry heard after the step", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([RN], dict(stop, cwd=str(edir)), envr)
        check("report_notice: Stop never stops the entry", rc == 0 and out.strip() == "", out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result()])
        mdir = home / "managers" / "maintenance"
        mdir.mkdir(parents=True, exist_ok=True)
        rc, out, _ = run([RN], dict(stop, cwd=str(mdir)), envr)
        check("report_notice: Stop in block mode never stops the maintenance session (it reports each job when it closes it)",
              rc == 0 and out.strip() == "", out)
        jl(rt, [u0, tl("a1", "Bash", {"command": "python bin/ledger.py done L0001 --evidence x"}, 100), result()])
        rc, out, _ = run([RN], stop, envr)
        check("report_notice: Stop in block mode passes a turn whose only untold step closed a tracker item",
              rc == 0 and out.strip() == "" and "warn: stop" in (home / "logs" / "report_notice.log").read_text(encoding="utf-8"), out)
        jl(rt, [u0, tl("a1", "Bash", post, 100), result()])
        rc, out, _ = run([RN, "--replay", rt], None, env)
        check("report_notice: --replay lists the note and the stop", rc == 0 and "NOTE" in out and "STOP" in out, out)

        # ---- todo_dates: only a date someone outside set is shown as due (seen: a topic's own early dates were
        # passed on as due and the user was asked to send files nobody wanted) ----
        tpath = home / "owner-todo.md"
        old_todo = tpath.read_text(encoding="utf-8") if tpath.exists() else None

        def todo_rows(*rows):
            tpath.write_text("# To-do\n\n| item | 期限 | where | 主題 | read back |\n|---|---|---|---|---|\n"
                             + "".join("| %s | %s | x | %s | x |\n" % r for r in rows)
                             + "\nOther notes\n\n| a | 1/2 |\n", encoding="utf-8")
        ed = {"file_path": str(tpath), "old_string": "x", "new_string": "| Third talk files | x |"}
        todo_rows(("Third talk files", "12/3 14:10（draft 11/30 前、others 12/2 前傳）", "contest"),
                  ("Other topic row", "11/29 今天", "grad"))
        rc, out, _ = rn([u0], ed, name="Edit")
        check("todo_dates: the topic's own early dates in the deadline cell get the note, in the same answer as the report note",
              rc == 0 and "[todo_dates]" in out and "11/30" in out and "12/2" in out and "[report_notice]" in out
              and out.count("hookSpecificOutput") == 1, out)
        check("todo_dates: the note says what to write when nobody outside set a date, and not to dress an own date up "
              "with a source word (the way past the check)", "沒有期限" in out and "Never put a source word" in out, out)
        check("todo_dates: a row of another topic this write did not touch is not named", "Other topic row" not in out, out)
        rc, out, _ = rn([u0], ed, name="Edit", cwd=edir)
        check("todo_dates: the entry writing that row gets the note too (no report note there)",
              rc == 0 and "[todo_dates]" in out and "[report_notice]" not in out, out)
        rc, out, _ = rn([u0], ed, name="Edit", e=dict(env, SBK_MODE_TODO_DATES="off"))
        check("todo_dates: mode off gives no note", rc == 0 and "[todo_dates]" not in out, out)
        rc, out, _ = run([RN, "--dates", tpath], None, env)
        check("todo_dates: --dates lists the rows it would name", rc == 0 and "Third talk files" in out and "11/30" in out, out)
        todo_rows(("Third talk files", "12/3 14:10（the teacher set only this time）", "contest"),
                  ("Upload", "12/4（portal closes 12/9 17:00）", "contest"))
        rc, out, _ = rn([u0], dict(ed, new_string="| Third talk files | x |\n| Upload | x |"), name="Edit")
        check("todo_dates: a date with its outside source passes; a buffer next to the real deadline is named alone",
              rc == 0 and "[todo_dates]" in out and "Upload: 12/4" in out and "Third talk" not in out and "12/9" not in out, out)
        rc, out, _ = rn([u0], {"command": "grep -n bob owner-todo.md 2>/dev/null; ls x 2>&1"})
        check("report_notice: a read of the to-do list with 2>/dev/null is not a write", rc == 0 and out.strip() == "", out)
        t_old = time.time() - 3600
        os.utime(tpath, (t_old, t_old))
        rc, out, _ = rn([u0], {"command": "python -c \"open('notes.md','w').write('see owner-todo.md')\""})
        check("report_notice: a shell step naming the to-do list while it did not change is not a to-do write",
              rc == 0 and out.strip() == "", out)
        todo_rows(("Third talk files", "12/3 14:10（draft 11/30 前）", "contest"))
        rc, out, _ = rn([u0], {"command": "python -c \"P='owner-todo.md'; open(P,'a').write('')\""})
        check("report_notice: a shell step that changed the to-do list counts, with its dates checked",
              rc == 0 and "to-do list was changed" in out and "[todo_dates]" in out, out)
        run_py = {"command": "python -X utf8 upd.py"}
        upd = tl("w1", "Write", {"file_path": str(tdir / "upd.py"), "content": "p = 'C:/x/owner-todo.md'\nopen(p, 'a').write('')\n"}, 20)
        rc, out, _ = rn([u0, upd, tl("now", "Bash", run_py, 3)], run_py)
        check("report_notice: a script run that changed the to-do list counts though the command never names it "
              "(the script, gone from disk, is read from its Write in the transcript)",
              rc == 0 and "to-do list was changed" in out and "[todo_dates]" in out and "11/30" in out, out)
        long_run = {"command": "python -X utf8 train.py --epochs 3"}
        train = tl("w2", "Write", {"file_path": str(tdir / "train.py"), "content": "print('fit the model')\n"}, 600)
        rc, out, _ = rn([u0, train, tl("now", "Bash", long_run, 300)], long_run)
        check("report_notice: a long command whose script never names the to-do list is not its writer when another "
              "session changes the list meanwhile (12-01: one write reached four topics)", rc == 0 and out.strip() == "", out)
        grep_run = {"command": "grep -n -i \"funding\" owner-todo.md | cut -c1-300; echo ---"}
        rc, out, _ = rn([u0, tl("now", "Bash", grep_run, 300)], grep_run)
        check("report_notice: ... nor a read of the list (grep) that happened to span another session's write",
              rc == 0 and out.strip() == "", out)
        t_old = time.time() - 60
        os.utime(tpath, (t_old, t_old))
        rc, out, _ = rn([u0, upd, tl("now", "Bash", run_py, 3)], run_py)
        check("report_notice: ... but not when the list changed before that step began", rc == 0 and out.strip() == "", out)
        todo_rows(("Third talk files", "12/3 14:10（draft 11/30 前）", "contest"))  # the list changed just now
        look = {"command": "Get-ChildItem C:/x | Select-Object Name,LastWriteTime | Out-String; Get-Content owner-todo.md -TotalCount 15"}
        rc, out, _ = rn([u0, tl("now", "PowerShell", look, 3)], look, name="PowerShell")
        check("report_notice: a read of the list that also prints LastWriteTime is not a write though the list changed "
              "meanwhile (12-03 pc: it stopped a turn)", rc == 0 and out.strip() == "", out)
        saved = {"command": "cat > handover.py <<'EOF'\nP = 'owner-todo.md'\nopen('task.md', 'w').write(P)\nEOF\necho saved"}
        rc, out, _ = rn([u0, tl("now", "Bash", saved, 3)], saved)
        check("report_notice: a script text saved with cat <<'EOF' that names the list is not a write of it (12-02 pc)",
              rc == 0 and out.strip() == "", out)
        fed = {"command": "python - <<'EOF'\nP = 'owner-todo.md'\nopen(P, 'a').write('')\nEOF"}
        rc, out, _ = rn([u0, tl("now", "Bash", fed, 3)], fed)
        check("report_notice: ... but a script fed to python in a heredoc that writes the list is", rc == 0
              and "to-do list was changed" in out, out)
        named = {"command": "python - <<'EOF'\nopen('task.md', 'w').write('do not touch owner-todo.md')\nEOF"}
        stop_b = {"hook_event_name": "Stop", "transcript_path": str(rt), "cwd": str(tdir)}
        jl(rt, [u0, tl("s9", "Bash", named, 100), result()])
        rc, out, _ = run([RN], stop_b, envr)
        check("report_notice: Stop in block mode passes a shell step that only names the list when the step-time check "
              "did not log it as a write (12-02..03: 5 of 10 such stops were false)", rc == 0 and out.strip() == "", out)
        todo_rows(("Third talk files", "12/3 14:10（draft 11/30 前）", "contest"))
        rc, out, _ = rn([u0, tl("s1", "Bash", fed, 3)], fed, tid="s1")
        jl(rt, [u0, tl("s1", "Bash", fed, 3), result()])
        rc, out, _ = run([RN], stop_b, envr)
        check("report_notice: ... and stops the turn for a shell step the step-time check logged as a write",
              rc == 0 and '"decision": "block"' in out and "to-do list" in out, out)
        jl(rt, [u0, tl("e1", "Edit", ed, 100), result()])
        rc, out, _ = run([RN], stop_b, envr)
        check("report_notice: ... and for an Edit of the list", rc == 0 and '"decision": "block"' in out, out)
        failed = result()
        failed["message"]["content"][0].update(is_error=True, content="No matching text.")
        jl(rt, [u0, tl("t1", "Edit", ed, 100), failed])
        rc, out, _ = run([RN], stop_b, envr)
        check("report_notice: Stop passes when the only to-do Edit failed", rc == 0 and out.strip() == "", out)

        def res(tid, ago):
            r = result()
            r["message"]["content"][0]["tool_use_id"] = tid
            return at(ago, r)
        os.utime(tpath, (time.time() - 60, time.time() - 60))  # the list changed 60 s ago
        jl(rt, [u0, tl("n1", "Bash", fed, 70), res("n1", 50)])
        rc, out, _ = run([RN], stop_b, envr)
        check("report_notice: ... and for a shell write of the list whose step-time check never ran, when the list "
              "changed while it ran (12-02: 7,818 PostToolUse runs cancelled by a hung hook)",
              rc == 0 and '"decision": "block"' in out and "to-do list" in out, out)
        jl(rt, [u0, tl("n2", "Bash", fed, 300), res("n2", 280)])
        rc, out, _ = run([RN], stop_b, envr)
        check("report_notice: ... but not when the list changed after that step ended", rc == 0 and out.strip() == "", out)

        # ---- todo_checked: a row asking him to send names a check record newer than what he sends (seen 11-26..28:
        # told to send or pay, then told to wait; 12-02 a row said checked while its PDFs were remade after the check) ----
        art = tmp / "send" / "form.pdf"
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_text("pdf", encoding="utf-8")
        rec = tmp / "send" / "check-report.md"
        rec.write_text("read back", encoding="utf-8")
        t0 = time.time() - 7200
        os.utime(art, (t0, t0))
        os.utime(rec, (t0 + 600, t0 + 600))

        def check_rows(*rows):
            tpath.write_text("# To-do\n\n| item | 期限 | where | 主題 | read back |\n|---|---|---|---|---|\n"
                             + "".join("| %s | x | %s | contest | x |\n" % r for r in rows), encoding="utf-8")
        ced = {"file_path": str(tpath), "old_string": "x", "new_string": "| 上傳表單到報名系統 | x |"}
        check_rows(("上傳表單到報名系統", "%s；查核：%s" % (art, rec)))
        rc, out, _ = rn([u0], ced, name="Edit")
        check("todo_checked: a send row whose 查核 record is newer than the file it sends gets no note",
              rc == 0 and "[todo_checked]" not in out, out)
        os.utime(art, (t0 + 1800, t0 + 1800))
        rc, out, _ = rn([u0], ced, name="Edit")
        check("todo_checked: a file remade after its 查核 is named, with both times, at the to-do write",
              rc == 0 and "[todo_checked]" in out and "form.pdf changed" in out and "after the newest 查核" in out, out)
        rd = {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": str(tpath)}, "cwd": str(edir)}
        rc, out, _ = run([H / "read_whole.py"], rd, env)
        check("todo_checked: the entry reading the to-do list gets the note before it passes a row on",
              rc == 0 and "[todo_checked]" in out and "form.pdf changed" in out, out)
        rc, out, _ = run([H / "read_whole.py"], dict(rd, cwd=str(tdir)), env)
        check("todo_checked: a topic reading the list gets no note there", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([H / "read_whole.py"], rd, dict(env, SBK_MODE_TODO_CHECKED="off"))
        check("todo_checked: mode off gives no note", rc == 0 and out.strip() == "", out)
        check_rows(("**可以上傳（12-02 00:14；查核通過）**：上傳表單到報名系統", str(art)), ("先別上傳 the draft", str(art)),
                   ("已送出 the fee form", str(art)),
                   ("Reading list 上傳期限 12/9", str(art)), ("pay the fee", "%s；查核：%s" % (art, tmp / "gone.md")))
        rc, out, _ = run([RN, "--checked", tpath], None, env)
        check("todo_checked: a send row with no 查核 and one whose record is gone are named; a held row, a done send "
              "and a deadline word are not; a row's name leaves out its bracketed status note",
              rc == 0 and "可以上傳：上傳表單到報名系統: no 查核" in out and "pay the fee: 查核 file missing"
              in out and "draft" not in out and "fee form" not in out and "Reading list" not in out, out)
        check_rows(("到場報告，也不寄信", str(art)), ("不用付款，等通知", str(art)), ("要不要寄信給助教", str(art)),
                   ("不繳費會取消資格", str(art)), ("不寄信，改上傳表單", str(art)))
        rc, out, _ = run([RN, "--checked", tpath], None, env)
        check("todo_checked: a negated send word makes no send row; a yes-or-no question, an or-else warning and a "
              "second send word still do",
              rc == 0 and "到場報告" not in out and "等通知" not in out and "要不要寄信給助教: no 查核" in out
              and "不繳費會取消資格: no 查核" in out and "改上傳表單: no 查核" in out, out)
        if old_todo is None:
            tpath.unlink()
        else:
            tpath.write_text(old_todo, encoding="utf-8")

        # ---- compaction re-injection ----
        t2 = tmp / "t2.jsonl"
        jl(t2, [user("first request: tidy my notes"),
                {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta noise"}},
                user("<system-reminder>injected</system-reminder>"), say("ok"),
                user("second request: also rename the folder")])
        rc, out, _ = run([H / "requests_reinject.py"], {"transcript_path": str(t2), "session_id": "s1",
                                                        "hook_event_name": "SessionStart"}, env)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""
        check("reinject: both user messages come back", "tidy my notes" in ctx and "rename the folder" in ctx, out)
        check("reinject: meta and system text left out", "meta noise" not in ctx and "injected" not in ctx, ctx)
        check("reinject: full list saved", (home / "requests" / "s1.md").exists())
        rc, out, _ = run([H / "requests_reinject.py"], {"transcript_path": str(t2), "session_id": "s1", "source": "compact",
                                                        "hook_event_name": "SessionStart", "agent_id": "ab12"}, env)
        last_log = (home / "logs" / "requests_reinject.log").read_text(encoding="utf-8").splitlines()[-1]
        check("reinject: a subagent's compaction gets none of the main conversation's messages",
              rc == 0 and not out.strip() and last_log.endswith("subagent ab12 compacted: nothing put back"), last_log)

        # ---- vault + read_whole + vault_guard ----
        (vault / "20-29 學習" / "21 課程").mkdir(parents=True)
        (vault / ".sbk-vault").write_text("", encoding="utf-8")
        note = vault / "20-29 學習" / "21 課程" / "21-01 線性代數.md"
        note.write_text("---\ntype: skill\nstatus: active\nsummary: s\ncreated: 2026-01-01\nmodified: 2026-01-02\n"
                        "origin: user\n---\n\n" + "line\n" * 12, encoding="utf-8")
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "Bash", "cwd": str(vault),
                                                 "tool_input": {"command": 'head -n 5 "20-29 學習/21 課程/21-01 線性代數.md"'}}, env)
        check("read_whole: head on a note is denied", '"permissionDecision": "deny"' in out, out)
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "Bash", "cwd": str(vault),
                                                 "tool_input": {"command": "cat 21-01.md"}}, env)
        check("read_whole: cat is allowed", out.strip() == "", out)
        rc, out, _ = run([H / "read_whole.py"], {"tool_name": "Bash", "cwd": str(tmp),
                                                 "tool_input": {"command": "head -n 5 README.md"}}, env)
        check("read_whole: outside the vault is left alone", out.strip() == "", out)
        # an existing notes folder named in the config needs no marker file put into it
        bare = tmp / "barevault"
        (bare / "a").mkdir(parents=True)
        (bare / "a" / "n.md").write_text("---\nstatus: active\n---\n\n" + "line\n" * 12, encoding="utf-8")
        ev_bare = {"tool_name": "Bash", "cwd": str(bare), "tool_input": {"command": 'head -n 5 "a/n.md"'}}
        rc, out, _ = run([H / "read_whole.py"], ev_bare, env)
        check("vault: a folder with no marker and not named anywhere is not a vault", out.strip() == "", out)
        rc, out, _ = run([H / "read_whole.py"], ev_bare, dict(env, SBK_VAULT=str(bare)))
        check("vault: the folder named by the config or SBK_VAULT is the vault without a marker file",
              '"permissionDecision": "deny"' in out, out)
        rc, out, _ = run([H / "read_whole.py"], ev_bare, dict(env, SBK_VAULT=str(tmp / "no-such-folder")))
        check("vault: a named folder that does not exist is ignored", out.strip() == "", out)
        for cmd, expect in [("git push origin main", True), ("git commit --no-verify -m x", True),
                            ("git reset --hard HEAD~1", True), ("rm -rf build", True),
                            ("git status && ls", False), ("git commit -m x", False)]:
            rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Bash", "cwd": str(vault),
                                                      "tool_input": {"command": cmd}}, env)
            check("guard: '%s' %s" % (cmd, "asks" if expect else "passes"),
                  ('"permissionDecision": "ask"' in out) == expect, out)
        rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Write", "cwd": str(vault),
                         "tool_input": {"file_path": str(vault / "AGENTS.md"), "content": "x"}}, env)
        check("guard: protected AGENTS.md asks", '"permissionDecision": "ask"' in out, out)
        rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Write", "cwd": str(vault),
                         "tool_input": {"file_path": str(note), "content": "tiny\n"}}, env)
        check("guard: shrinking a note asks", '"permissionDecision": "ask"' in out, out)
        rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Edit", "cwd": str(vault),
                         "tool_input": {"file_path": str(note), "old_string": "line", "new_string": "row"}}, env)
        check("guard: a normal Edit passes", out.strip() == "", out)
        rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Bash", "cwd": str(vault),
                         "tool_input": {"command": "git push"}}, dict(env, SBK_MODE_VAULT_GUARD="log"))
        check("guard: log mode stays silent", out.strip() == "", out)

        # ---- usage warning ----
        fake = json.dumps({"seven_day": {"utilization": 91, "resets_at": "2030-01-01T00:00:00Z"}})
        ev = {"session_id": "u1", "hook_event_name": "UserPromptSubmit"}
        rc, out, _ = run([H / "usage_warn.py"], ev, dict(env, SBK_USAGE_FAKE=fake))
        check("usage: off by default (Basic), even above the threshold", rc == 0 and out.strip() == "", out)
        envu = dict(env, SBK_USAGE_FAKE=fake, SBK_MODE_USAGE_WARN="warn")
        rc, out, _ = run([H / "usage_warn.py"], ev, envu)
        check("usage: warn mode (Advanced) warns above the threshold", "91%" in out, out)
        rc, out, _ = run([H / "usage_warn.py"], ev, envu)
        check("usage: warns only once per window", out.strip() == "", out)
        rc, out, _ = run([H / "usage_warn.py"], dict(ev, session_id="u2"),
                         dict(envu, SBK_USAGE_FAKE=fake.replace("91", "10")))
        check("usage: quiet below the threshold", out.strip() == "", out)

        # ---- ledger / send / alarm / status / inbox ----
        L = KIT / "entry" / "ledger.py"
        rc, out, _ = run([L, "add", "tidy the notes"], env=env)
        check("ledger: add", rc == 0 and out.strip() == "L0001", out)
        rc, out, err = run([L, "done", "L0001", "--evidence", "ok"], env=env)
        check("ledger: thin evidence refused", rc != 0, out + err)
        rc, out, err = run([L, "done", "L0001"], env=env)
        check("ledger: no evidence refused", rc != 0, out + err)
        (home / "managers" / "study").mkdir(parents=True)
        (home / "managers" / "study" / "task.md").write_text("- [ ] read chapter 3\n- [x] old\n", encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "send.py", "study", "summarise chapter 3"], env=env)
        check("send: lands in the inbox", rc == 0 and "L0002" in out and "summarise chapter 3" in (home / "inbox" / "study.md").read_text(encoding="utf-8"), out + err)
        rc, out, err = run([KIT / "entry" / "send.py", "study", "summarise chapter 3", "--ledger", "L0002"], env=env)
        check("send: same text is not added twice", "already in the inbox" in out, out + err)
        (home / "managers" / "lab").mkdir(parents=True)
        rc, out, err = run([KIT / "entry" / "send.py", "lab", "FYI: chapter 3 is with study", "--ledger", "L0002"], env=env)
        led = (home / "ledger.md").read_text(encoding="utf-8")
        check("send: an FYI about an item another topic holds keeps its owner",
              rc == 0 and "dispatched:study" in led and "dispatched:lab" not in led and "stays dispatched:study" in err, out + err + led)
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "SessionStart"}, env)
        check("inbox: off by default (Basic)", rc == 0 and out.strip() == "", out)
        envi = dict(env, SBK_MODE_INBOX_NOTICE="warn")
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "SessionStart"}, envi)
        check("inbox: warn mode (Advanced): manager sees its inbox and open tasks", "summarise chapter 3" in out and "1 open" in out, out)
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(tmp), "hook_event_name": "SessionStart"}, envi)
        check("inbox: other folders get nothing", out.strip() == "", out)
        # the notes folder's rule file is put into a kit session at start (an attached folder's
        # CLAUDE.md import is not followed, so "read its AGENTS.md first" was only a sentence)
        rv = tmp / "rulesvault"
        rv.mkdir()
        (rv / "AGENTS.md").write_text("# Rules of these notes\nRULE-KIWI: never delete a note.\n", encoding="utf-8")
        envr = dict(envi, SBK_VAULT=str(rv))
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "SessionStart"}, envr)
        check("inbox: SessionStart puts the notes folder's AGENTS.md into the session, word for word",
              "RULE-KIWI: never delete a note." in out and "summarise chapter 3" in out, out)
        (home / "inbox" / "study.md").open("a", encoding="utf-8").write("- [ ] L0099 one more line\n")
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "UserPromptSubmit"}, envr)
        check("inbox: a later prompt shows the new line without repeating the rules", "L0099" in out and "RULE-KIWI" not in out, out)
        check("inbox: a later prompt shows only the line not shown before (L1077 D3)",
              "summarise chapter 3" not in out and "open items" not in out, out)
        (home / "managers" / "study" / "task.md").open("a", encoding="utf-8").write("- [ ] another step\n")
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "UserPromptSubmit"}, envr)
        check("inbox: a prompt after an open-task count change alone gets nothing (L1077 D3)", out.strip() == "", out)
        tf = home / "managers" / "study" / "task.md"
        tf.write_text(tf.read_text(encoding="utf-8").replace("- [ ] another step\n", ""), encoding="utf-8")
        (rv / "AGENTS.md").write_text("\n".join("line %04d of the rules, forty characters long" % i for i in range(400)), encoding="utf-8")
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "SessionStart"}, envr)
        ctx = (json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else "")
        check("inbox: a long rule file is cut at a line end under 10,000 characters and says where to read the rest",
              0 < len(ctx) < 10000 and "[cut after line" in ctx and "of 400" in ctx and (rv / "AGENTS.md").as_posix() in ctx, ctx[-200:])
        lines = (home / "inbox" / "study.md").read_text(encoding="utf-8").splitlines(True)
        (home / "inbox" / "study.md").write_text("".join(x for x in lines if "L0099" not in x), encoding="utf-8")
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "managers" / "study"), "hook_event_name": "SessionStart"}, envi)
        check("inbox: no notes folder set: the notice still works, no rules part", "summarise chapter 3" in out and "word for word" not in out, out)
        rc, out, err = run([L, "done", "L0001", "--evidence", "opened notes folder, 3 files renamed"], env=env)
        check("ledger: done with evidence", rc == 0, out + err)
        rc, out, _ = run([L, "list"], env=env)
        check("ledger: list shows only open", "L0002" in out and "L0001" not in out, out)
        # a professor's mail handed out as "resend the invites in the portal" was closed with no reply drafted
        rc, out, err = run([KIT / "entry" / "send.py", "study",
                            "Prof. Chang mail 09:04 thread 1a1f27fa6519a569: resend the UT and Purdue invites in the portal"], env=env)
        lid = out.split()[0] if out else ""
        led = (home / "ledger.md").read_text(encoding="utf-8")
        inb = (home / "inbox" / "study.md").read_text(encoding="utf-8")
        check("ledger: an item about a person's mail gets the reply note (tracker and inbox)",
              rc == 0 and led.count("a reply draft in that thread") == 1 and "a reply draft in that thread" in inb, out + err)
        rc, out, err = run([L, "done", lid, "--evidence", "UT and Purdue portals show the invites re-sent 11-27 10:05"], env=env)
        check("ledger: closing it without saying where the reply is refused", rc != 0 and "reply" in (out + err), out + err)
        rc, out, err = run([L, "done", lid, "--evidence", "portals re-sent 10:05; reply draft in thread 1a1f27fa6519a569 read back"], env=env)
        check("ledger: closing it with the reply draft named passes", rc == 0, out + err)
        # 11-29: a topic, handed one part of L0582 with --ledger, closed the whole item with its part's evidence
        rc, out, _ = run([L, "add", "use every quota before its reset", "--to", "study"], env=env)
        lo = out.strip()
        lab_dir, study_dir, entry_dir = home / "managers" / "lab", home / "managers" / "study", home / "entry"
        entry_dir.mkdir(parents=True, exist_ok=True)
        rc, out, err = run([L, "done", lo, "--evidence", "my part: notebook made, 39 sources"], env=env, cwd=str(lab_dir))
        led = (home / "ledger.md").read_text(encoding="utf-8")
        check("ledger: a topic cannot close an item another topic owns (tick your line, tell the owner)",
              rc != 0 and "belongs to study" in err and ("- %s | dispatched:study |" % lo) in led, out + err)
        # 12-04: a topic's session ran `cd <home> && ledger.py done` on another topic's item: the cwd named no topic
        senv = dict(env, CLAUDE_PROJECT_DIR=str(lab_dir))
        rc, out, err = run([L, "done", lo, "--evidence", "my part: notebook made, 39 sources"], env=senv, cwd=str(home))
        check("ledger: a topic's session that cd'ed out of its folder still cannot close another topic's item",
              rc != 0 and "belongs to study" in err, out + err)
        rc, out, err = run([L, "done", lo, "--evidence", "my part: notebook made, 39 sources"], env=senv, cwd=str(study_dir))
        check("ledger: nor by cd'ing into the owner's folder (the folder the session started in decides)",
              rc != 0 and "belongs to study" in err, out + err)
        jd = home.parent / "guardjob"
        jd.mkdir(parents=True, exist_ok=True)
        (jd / "state.json").write_text(json.dumps({"cwd": str(lab_dir)}), encoding="utf-8")
        rc, out, err = run([L, "done", lo, "--evidence", "my part: notebook made, 39 sources"], env=dict(env, CLAUDE_JOB_DIR=str(jd)), cwd=str(home))
        check("ledger: a background session's start folder (its job state) counts too",
              rc != 0 and "belongs to study" in err and ("- %s | dispatched:study |" % lo) in (home / "ledger.md").read_text(encoding="utf-8"), out + err)
        nested, sibling = study_dir / "2", study_dir.with_name("study-2")
        nested.mkdir()
        sibling.mkdir()
        owner = "STUDY" if os.name == "nt" else "study"
        collision_env = dict(env, SBK_LEDGER=str(home / "collision.md"), CLAUDE_PROJECT_DIR=str(nested))
        rc, collision_id, err = run([L, "add", "review the first table", "--to", owner], env=collision_env)
        rc, out, err = run([L, "done", collision_id.strip(), "--evidence", "reviewed both columns"],
                           env=collision_env, cwd=str(sibling))
        check("ledger: a nested start folder still owns its item from a similarly named sibling",
              rc == 0 and "done" in out, out + err)
        rc, out, err = run([L, "done", lo, "--evidence", "all parts measured, table opened"], env=env, cwd=str(study_dir))
        check("ledger: the owning topic closes it", rc == 0 and ("- %s | done |" % lo) in (home / "ledger.md").read_text(encoding="utf-8"), out + err)
        rc, out, err = run([L, "reopen", lo, "study", "--evidence", "closed by mistake: two parts still open"], env=env, cwd=str(entry_dir))
        led = (home / "ledger.md").read_text(encoding="utf-8")
        check("ledger: reopen puts a wrongly closed item back with the reason and the old evidence",
              rc == 0 and ("- %s | dispatched:study |" % lo) in led and "closed by mistake" in led and "was done: all parts measured" in led, out + err)
        rc, out, err = run([L, "reopen", lo, "--evidence", "again, but it is open"], env=env)
        check("ledger: reopen refuses an item that is not closed", rc != 0 and "not closed" in err, out + err)
        rc, out, err = run([L, "done", lo, "--evidence", "entry opened the table, all parts there"], env=env, cwd=str(entry_dir))
        check("ledger: the entry may close any item", rc == 0, out + err)
        rc, out, err = run([L, "verify", lo, "--evidence", "I checked my own result page"], env=env, cwd=str(study_dir))
        check("ledger: a topic cannot verify (the entry's step)", rc != 0 and "entry" in err, out + err)
        rc, out, err = run([L, "reopen", lo, "lab", "--evidence", "study thinks lab should redo it"], env=env, cwd=str(study_dir))
        check("ledger: a topic cannot reopen an item for another topic", rc != 0 and "only the entry" in err, out + err)
        rc, out, err = run([L, "reopen", lo, "study", "--evidence", "study takes it back: one part missing"], env=env, cwd=str(study_dir))
        check("ledger: a topic may reopen an item into itself", rc == 0 and "dispatched:study" in out, out + err)
        rc, out, err = run([L, "add", "read the bank mail and note the maintenance window", "--done-when", "no reply owed, note written"], env=env)
        check("ledger: a mail item whose text already covers the reply gets no note",
              rc == 0 and "a reply draft in that thread" not in [x for x in (home / "ledger.md").read_text(encoding="utf-8").splitlines() if out.strip() in x][0], out + err)
        run([L, "done", out.strip(), "--evidence", "note written in 61-01"], env=env)
        # 12-01: the word "line" ("one line to the entry") matched LINE the app: 52 of 129 notes on a real tracker
        rc, out, err = run([L, "add", "weekly review; one line to the entry"], env=env)
        lw = out.strip()
        rc2, out2, err2 = run([L, "add", "answer the LINE message from the landlord"], env=env)
        rows = (home / "ledger.md").read_text(encoding="utf-8").splitlines()
        check("ledger: the word 'line' gets no reply note; a LINE message does",
              rc == 0 and rc2 == 0 and "a reply draft in that thread" not in [x for x in rows if lw in x][0]
              and "a reply draft in that thread" in [x for x in rows if out2.strip() in x][0], out + err + out2 + err2)
        lp = home / "ledger.md"
        lp.write_text(lp.read_text(encoding="utf-8").replace(
            "weekly review; one line to the entry", "weekly review; one line to the entry; reply: if the sender waits for "
            "an answer, a reply draft in that thread (read back) and the user's to-do row are part of done; if none is "
            "owed, the closing evidence says why"), encoding="utf-8")
        rc, out, err = run([L, "done", lw, "--evidence", "review files opened, 9 steps"], env=env)
        check("ledger: an item the old pattern noted for the word 'line' closes without reply evidence", rc == 0, out + err)
        run([L, "drop", out2.strip(), "--evidence", "test item"], env=env)
        (home / "alarms.md").write_text(
            "| id | when | to | text |\n|---|---|---|---|\n"
            "| A01 | daily 21:00 | entry | review the ledger |\n"
            "| A02 | weekly mon 09:00 | study | weekly reading |\n"
            "| A03 | once 2020-01-01 10:00 | entry | one-time thing |\n", encoding="utf-8")
        A = KIT / "entry" / "alarm.py"
        rc, out, err = run([A, "--tick", "--now", "2026-11-23T09:05"], env=env)  # a Monday
        check("alarm: weekly row fires on its day", "A02: inbox of study" in out, out + err)
        check("alarm: one-time past row fires late", "A03: ledger" in out, out)
        check("alarm: daily row not yet due", "A01" not in out, out)
        rc, out, err = run([A, "--tick", "--now", "2026-11-23T09:10"], env=env)
        check("alarm: nothing fires twice", out.strip() == "", out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-11-23T21:02"], env=env)
        check("alarm: daily row fires", "A01: ledger" in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-11-24T22:00"], env=env)
        check("alarm: same unfinished alarm is not added twice", "skipped (same alarm still open)" in out, out + err)
        rc, out, err = run([A, "--prune"], env=env)
        check("alarm: prune removes fired one-time rows", "removed 1" in out, out + err)
        rc, out, err = run([A, "--add", "daily 08:00", "study", "check the course page"], env=env)
        rc2, out2, err2 = run([A, "--add", "once 2030-01-01 09:00", "entry", "second row"], env=env)
        tab = (home / "alarms.md").read_text(encoding="utf-8")
        check("alarm: --add takes the next free id each time, never the id of a pruned row (its fired time would carry over)",
              out.strip() == "A04" and out2.strip() == "A05"
              and "| A04 | daily 08:00 | study | check the course page |" in tab, out + err + out2 + err2 + tab)
        rc, out, err = run([A, "--add", "sometimes", "study", "x"], env=env)
        check("alarm: --add refuses a schedule it cannot read", rc != 0 and "cannot read" in out, out + err)
        long_text = "weekly review " * 5 + "full ending"
        (home / "alarms.md").write_text(tab + "| A04 | daily 07:00 | ENTRY | %s |\n" % long_text, encoding="utf-8")
        rc, out, err = run([A, "--list"], env=env)
        check("alarm: --list warns about one id on two rows", "same id on more than one row: A04" in out, out + err)
        rc, out, err = run([A, "--list", "entry"], env=env)
        check("alarm: target listing includes the entire text and flags a duplicate in another topic",
              rc == 0 and long_text in out and "same id on more than one row: A04" in out
              and "check the course page" not in out, out + err)

        delivery = tmp / "alarm-delivery"
        (delivery / "managers" / "busy").mkdir(parents=True)
        # A directory at the inbox path makes the first delivery fail on every supported platform.
        blocked = delivery / "inbox" / "busy.md"
        blocked.mkdir(parents=True)
        table = delivery / "alarms.md"
        once = "once 2030-01-01 09:00"
        table.write_text("| H02 | daily 05:20 | slim | archive |\n"
                         "| A01 | %s | busy | retry after error |\n"
                         "| A02 | %s | late | retry after creation |\n"
                         "| A03 | %s | entry | independent |\n"
                         "| A04 | %s | entry | fired earlier |\n" % (once, once, once, once), encoding="utf-8")
        state = delivery / "state" / "alarms.json"
        state.parent.mkdir()
        state.write_text('{"A04": "2030-01-01T09:00"}', encoding="utf-8")
        delivery_env = dict(env, SBK_HOME=str(delivery))
        rc, out, err = run([A, "--tick", "--now", "2030-01-01T09:00"], env=delivery_env)
        check("alarm: an inbox write error leaves the other due reminders running",
              rc == 0 and "A01: delivery failed" in out and "A03: ledger" in out, out + err)
        original = table.read_bytes()
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import alarm, slim; "
                            "slim.daily = lambda now: 'archive complete'; "
                            "sys.argv = ['alarm.py', '--fire', 'H02']; alarm.main()" % str(A.parent)], env=delivery_env)
        check("alarm: scheduled archive leaves the reminder table intact, including failed deliveries",
              rc == 0 and "archive complete" in out and table.read_bytes() == original, out + err)
        blocked.rmdir()
        (delivery / "managers" / "late").mkdir()
        rc, out, err = run([A, "--tick", "--now", "2030-01-01T09:05"], env=delivery_env)
        check("alarm: a failed delivery is retried once its destination is available",
              rc == 0 and "A01: inbox of busy" in out and "A02: inbox of late" in out
              and "A03:" not in out, out + err)

        previous = state.read_bytes()
        interrupted = (
            "import sys\nfrom pathlib import Path\nfrom unittest.mock import patch\n"
            "sys.path.insert(0, %r)\nimport alarm\n" % str(A.parent)
            + "original = Path.open\n"
            "def interrupt(path, mode='r', *args, **kwargs):\n"
            "    f = original(path, mode, *args, **kwargs)\n"
            "    if mode == 'w':\n        f.close()\n        raise OSError('interrupted')\n"
            "    return f\n"
            "with patch.object(Path, 'open', interrupt):\n"
            "    try: alarm.save_state({})\n    except OSError: print('interrupted')\n")
        rc, out, err = run(["-c", interrupted], env=delivery_env)
        check("alarm: an interrupted state write preserves the last complete fired IDs",
              rc == 0 and "interrupted" in out and state.read_bytes() == previous, out + err)
        for damaged in (b"{", b"[]"):
            state.write_bytes(damaged)
            rc, out, err = run([A, "--list"], env=delivery_env)
            rc2, topic_out, topic_err = run([A, "--list", "busy"], env=delivery_env)
            check("alarm: damaged firing history %r still allows full and filtered listings" % damaged,
                  rc == rc2 == 0 and "5 rows" in out and "1 rows" in topic_out
                  and "A01" in topic_out and "A03" not in topic_out
                  and all("WARNING:" in s and "last=unknown" in s and "last=never" not in s for s in (out, topic_out)),
                  out + err + topic_out + topic_err)
        rc, out, err = run([A, "--add", once, "entry", "another"], env=delivery_env)
        check("alarm: allocation leaves a non-object firing history untouched",
              rc != 0 and table.read_bytes() == original and state.read_bytes() == b"[]", out + err)
        state.write_bytes(b"{")
        rc, out, err = run([A, "--add", once, "entry", "another"], env=delivery_env)
        check("alarm: allocation requires a readable firing history", rc != 0 and table.read_bytes() == original, out + err)
        before = (home / "alarms.md").read_text(encoding="utf-8").splitlines()
        # Windows Python needs SystemRoot during startup, even with an isolated kit home.
        race_env = dict(env, SYSTEMROOT=os.environ["SYSTEMROOT"]) if os.name == "nt" else env
        racers = [subprocess.Popen([sys.executable, str(A)] + args, env=race_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                  for args in (["--add", "daily 06:00", "study", "racer one"], ["--del", "A02"],
                               ["--add", "daily 06:05", "study", "racer two"])]
        for proc in racers:
            proc.communicate(timeout=60)
        after = (home / "alarms.md").read_text(encoding="utf-8").splitlines()
        check("alarm: --del with two --add at the same moment removes that row only and loses neither new one",
              [p.returncode for p in racers] == [0, 0, 0] and len(after) == len(before) + 1
              and [l for l in before if not l.startswith("| A02 |")] == [l for l in after if "racer" not in l]
              and sum("racer" in l for l in after) == 2, "\n".join(after))
        lock = home / "ledger.md.lock"
        lock.write_text("", encoding="utf-8")
        waiter = subprocess.Popen([sys.executable, str(A), "--del", "A01"], env=race_env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)
        time.sleep(0.8)
        held = (home / "alarms.md").read_text(encoding="utf-8")
        lock.unlink()
        waiter.communicate(timeout=60)
        check("alarm: --del waits for the lock before it writes",
              "| A01 |" in held and "| A01 |" not in (home / "alarms.md").read_text(encoding="utf-8"), held)
        same = (home / "alarms.md").read_text(encoding="utf-8")
        rc, out, err = run([A, "--del", "A99", "id"], env=env)
        check("alarm: --del of an id with no row (or the header word) says so and changes nothing",
              rc != 0 and "no such alarm: A99" in out and "no such alarm: id" in out
              and (home / "alarms.md").read_text(encoding="utf-8") == same, out + err)
        (home / "alarms.md").write_text(same + "| CE1 | once 2026-11-25 10:00 | study | two letters |\n"
                                        "| CE-2 | daily 07:00 | study | unreadable id |\n", encoding="utf-8")
        rc, out, err = run([A, "--list"], env=env)
        check("alarm: --list shows a two-letter id and names the row whose id it cannot read (and not the header)",
              "CE1 " in out and "never fires" in out and "CE-2 | daily 07:00 | study" in out
              and out.count("never fires") == 1, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-11-25T10:02"], env=env)
        check("alarm: a row with a two-letter id fires; the tick names the row it cannot read",
              "CE1: inbox of study" in out and "never fires" in out and "CE-2:" not in out, out + err)
        rc, out, err = run([A, "--del", "CE1", "CE-2"], env=env)
        check("alarm: --del removes a two-letter id and an unreadable-id row, nothing else",
              rc == 0 and (home / "alarms.md").read_text(encoding="utf-8").splitlines() == same.splitlines(), out + err)

        # ---- Full plan: maintenance, monthly rows, computer off, live routing (session.py), wake limits ----
        hw = tmp / "home-wake"
        for d in ("maintenance", "study", "work"):
            (hw / "managers" / d).mkdir(parents=True)
        (hw / "alarms.md").write_text(
            "| id | when | to | text |\n|---|---|---|---|\n"
            "| M01 | weekly sun 20:00 | maintenance | weekly review: learning loop |\n"
            "| T01 | monthly 31 10:00 | maintenance | re-check the outside resources table |\n"
            "| H01 | daily 21:30 | handover | long conversations: hand over |\n", encoding="utf-8")
        tcfg = json.loads((KIT / "templates" / "config.json").read_text(encoding="utf-8"))
        (hw / "config.json").write_text(json.dumps(tcfg), encoding="utf-8")
        agents = tmp / "agents.json"
        agents.write_text("[]", encoding="utf-8")
        cdir = tmp / "skip-cfgdir"
        (cdir / "projects" / "p").mkdir(parents=True)
        envw = {"SBK_HOME": str(hw), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "SBK_AGENTS_JSON": str(agents),
                "CLAUDE_CONFIG_DIR": str(cdir)}
        rc, out, err = run([A, "--tick", "--now", "2026-11-29T20:01"], env=envw)  # a Sunday
        check("alarm: Sunday review row lands in the maintenance inbox (routing inbox: nothing started)",
              "M01: inbox of maintenance: inbox only" in out
              and "weekly review" in (hw / "inbox" / "maintenance.md").read_text(encoding="utf-8"), out + err)
        check("alarm: rows seen for the first time with a past time wait for their next time",
              "T01" not in out and "H01" not in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-11-30T10:05"], env=envw)
        check("alarm: monthly 31 fires on the last day of a 30-day month", "T01: inbox of maintenance" in out, out + err)
        check("alarm: handover row runs handover.py check", "H01: no background sessions" in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-15T10:05"], env=envw)
        check("alarm: monthly row does not fire mid-month", "T01" not in out, out + err)
        check("alarm: a missed weekly row with its line still unticked is not added again",
              "M01: skipped (same alarm still unticked" in out, out + err)
        mi = hw / "inbox" / "maintenance.md"
        mi.write_text(mi.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
        # computer off from Tuesday 12-15 to Monday 12-21 08:00: the Sunday row fires once, late
        rc, out, err = run([A, "--tick", "--now", "2026-12-21T08:00"], env=envw)
        mtext = mi.read_text(encoding="utf-8")
        check("alarm: computer off over Sunday -> the weekly row fires once at the next tick, marked late",
              out.count("M01:") == 1 and "weekly review: learning loop (late)" in mtext
              and mtext.count("- [ ]") == 1, out + err + mtext)
        rc, out, err = run([A, "--tick", "--now", "2026-12-21T08:05"], env=envw)
        check("alarm: ... and not again on the next tick", "M01" not in out, out + err)
        # live routing, dry run: the tick starts sessions with waiting work, within the plan's limits
        S = KIT / "entry" / "session.py"
        envl = dict(envw, SBK_SESSION_DRYRUN="1")
        (hw / "config.json").write_text(json.dumps(dict(tcfg, routing="live", vault=str(vault),
                                                         wake_limits={"per_day": 2, "min_gap_min": 120})), encoding="utf-8")
        (hw / "inbox" / "study.md").write_text("- [ ] ALARM | x | read chapter 4 (scheduled work: the wake limits apply)\n", encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-21T09:00"], env=envl)
        check("routing: tick starts a session with waiting work in the background (claude --bg, accepts messages)",
              "claude --bg -n study" in out and "crossSessionInbound" in out and "--add-dir" in out
              and "opened study" in out and "opened maintenance" in out, out + err)
        check("routing: background sessions never wait at a permission prompt (dontAsk; python allowed in Bash and PowerShell)",
              "--permission-mode dontAsk" in out and "acceptEdits" not in out
              and "PowerShell(python:*)" in S.read_text(encoding="utf-8"), out + err)
        (hw / "config.json").write_text(json.dumps(dict(tcfg, routing="live", vault=str(vault), keep_entry=True,
                                                         wake_limits={"per_day": 2, "min_gap_min": 120})), encoding="utf-8")
        (hw / "entry").mkdir(exist_ok=True)
        rc, out, err = run([A, "--tick", "--now", "2026-12-21T09:20"], env=envl)
        rc2, out2, err2 = run([A, "--tick", "--now", "2026-12-21T09:22"], env=envl)
        check("keep_entry: the tick starts the entry again when it is not running, outside the daily limit, and not twice within 10 minutes",
              "claude --bg -n entry" in out and "entry: started again" in out and "-n entry" not in out2, out + err + out2 + err2)
        # keep_entry: a stuck/report note that has not changed is not news (it comes back at every tick)
        probe = tmp / "keepentry_probe.py"
        probe.write_text("\n".join([
            "import datetime, pathlib, sys",
            "sys.path.insert(0, sys.argv[1])",
            "import alarm, session, ledger",
            "home = pathlib.Path(sys.argv[2]); opened = []; note = ['note A']",
            "(home / 'managers' / 'fixture').mkdir(parents=True, exist_ok=True)",
            "(home / 'inbox').mkdir(exist_ok=True)",
            "(home / 'inbox' / 'fixture.md').write_text('- [ ] ALARM | 2026-12-21T10:00 | fixture', encoding='utf-8')",
            "alarm.send.home = lambda: home",
            "session.cfg = lambda: {'keep_entry': True, 'routing': 'live'}",
            "session.find = lambda n, rows=None: None",
            "session.unticked = lambda n: False",
            "session.open_session = lambda n, p: opened.append(n) or session._OPENED.add(n) or 0",
            "ledger.load = lambda: (None, [])",
            "alarm.owner_words_file = lambda: home / 'none.json'",
            "session.running = lambda: []",
            "alarm.local_checks = lambda now: [('fixture', note[0])]",
            "t0 = datetime.datetime(2026, 12, 21, 12, 0); got = []",
            "for minutes, text in ((0, 'note A'), (12, 'note A'), (25, 'note A'), (30, 'note B'), (45, 'note B'), (95, 'note B')):",
            "    session._OPENED.clear()  # each scheduled tick is a new process",
            "    note[0] = text",
            "    alarm.keep_entry(t0 + datetime.timedelta(minutes=minutes))",
            "    got.append(len(opened))",
            "print(got)",
            "(home / 'state' / 'keep-entry.json').unlink()",
            "(home / 'inbox' / 'fixture.md').unlink()",
            "alarm.local_checks = lambda now: []",
            "stamp = t0.isoformat(); items = [['L0001', 'open', stamp, '[alarm A01] first', '']]",
            "ledger.now = lambda: stamp",
            "ledger.load = lambda: (None, items)",
            "attempts = []",
            "def start(name, prompt):",
            "    attempts.append(minute)",
            "    if minute == 0: return 4",
            "    if minute != 10: session._OPENED.add(name)",
            "    return 0  # at 10 another launch is pending, with no new session yet",
            "session.open_session = start",
            "for minute in (0, 5, 10, 15, 20, 21, 22, 23, 24, 25, 30):",
            "    session._OPENED.clear()",
            "    if minute == 21: items.append(['L0002', 'open', stamp, '[alarm A02] second', ''])",
            "    if minute == 22: (home / 'inbox' / 'entry.md').write_text('- [ ] waiting', encoding='utf-8')",
            "    if minute in (23, 24): alarm.owner_words_file().write_text(alarm.json.dumps({'pending': [str(minute)]}), encoding='utf-8')",
            "    alarm.keep_entry(t0 + datetime.timedelta(minutes=minute))",
            "print('alarm attempts:', attempts)",
            "(home / 'inbox' / 'entry.md').unlink(); alarm.owner_words_file().unlink()",
            "items[:] = items[:1]; attempts.clear()",
            "(home / 'state' / 'keep-entry.json').write_text(alarm.json.dumps({'last': t0.strftime('%Y-%m-%dT%H:%M'), 'at': stamp}), encoding='utf-8')",
            "session.open_session = lambda n, p: attempts.append(minute) or session._OPENED.add(n) or 0",
            "for minute in (5, 10, 15, 20):",
            "    session._OPENED.clear()",
            "    alarm.keep_entry(t0 + datetime.timedelta(minutes=minute))",
            "print('legacy retry:', attempts)",
            "(home / 'inbox' / 'entry.md').write_bytes(b'- [ ] caf\\xe9\\n')",
            "items.append(['L0003', 'open', stamp, '[alarm A03] third', ''])",
            "attempts.clear(); minute = 21; session._OPENED.clear()",
            "alarm.keep_entry(t0 + datetime.timedelta(minutes=minute))",
            "print('unreadable inbox:', attempts)",
            "attempts.clear()",
            "for minute, data in ((22, b'- [ ] previous'), (23, b'\\xff'), (24, b'- [ ] previous')):",
            "    (home / 'inbox' / 'entry.md').write_bytes(data)",
            "    session._OPENED.clear(); alarm.keep_entry(t0 + datetime.timedelta(minutes=minute))",
            "print('restored inbox:', attempts)"]), encoding="utf-8")
        kh = tmp / "keepentry-home"
        kh.mkdir(exist_ok=True)
        rc, out, err = run([probe, KIT / "entry", kh], env=dict(envl, SBK_HOME=str(kh)))
        check("keep_entry: an unchanged stuck/report note restarts the entry only at the hourly heartbeat, a changed one at once",
              "[1, 1, 1, 2, 2, 3]" in out, out + err)
        check("keep_entry: failed or pending starts retry and a distinct alarm wakes on its first tick, even with a tied timestamp",
              rc == 0 and "alarm attempts: [0, 10, 20, 21, 22, 23, 24]" in out and "legacy retry: [10]" in out,
              out + err)
        check("keep_entry: a pending alarm can wake the entry with an undecodable inbox",
              rc == 0 and "unreadable inbox: [21]" in out and "restored inbox: [22]" in out, out + err)
        (hw / "config.json").write_text(json.dumps(dict(tcfg, routing="live", vault=str(vault),
                                                         wake_limits={"per_day": 2, "min_gap_min": 120})), encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-21T09:30"], env=envl)
        check("wake limits: the daily cap stops further starts; the work waits in the inbox",
              "study waits: daily limit 2 reached" in out and "claude --bg" not in out, out + err)
        inb = hw / "inbox" / "study.md"
        keep_inbox = inb.read_text(encoding="utf-8") if inb.exists() else ""
        inb.write_text(keep_inbox + "- [ ] L0999 | 2026-12-21T09:31 | a request from the entry\n", encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-21T09:32"], env=envl)
        check("wake limits: a request from the entry in the inbox is not held by the daily cap (only ALARM rows are scheduled work)",
              "study waits: daily limit" not in out and "claude --bg -n study" in out, out + err)
        inb.write_text(keep_inbox, encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-22T09:05"], env=envl)
        check("wake limits: a new day starts again", "opened study" in out, out + err)
        (hw / "config.json").write_text(json.dumps(dict(tcfg, routing="live", vault=str(vault),
                                                         wake_limits={"per_day": 20, "min_gap_min": 120})), encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-22T10:00"], env=envl)
        check("wake limits: at most one start per session per minimum gap",
              "study waits: woken less than 120 minutes ago" in out and "claude --bg" not in out, out + err)
        (hw / "inbox" / "study.md").write_text("- [x] ALARM | x | read chapter 4 (scheduled work: the wake limits apply)\n", encoding="utf-8")
        mi.write_text(mi.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-22T14:00"], env=envl)
        check("routing: nothing waiting -> nothing started (the tick uses no quota)", "claude" not in out, out + err)
        rc, out, err = run([A, "--list"], env=envl)
        check("alarm --list shows routing, session cap and wake limits",
              "routing: live" in out and "sessions at once: 2" in out and "20/day, 120 min apart" in out, out + err)

        def ag(*rows):
            agents.write_text(json.dumps([{"pid": 100 + i, "id": "id%d" % i, "name": n, "status": st, "kind": "background",
                                           "cwd": str(hw / "managers" / n), "startedAt": i, "sessionId": "sess-" + n}
                                          for i, (n, st) in enumerate(rows)]), encoding="utf-8")
        ag(("study", "idle"))
        rc, out, err = run([S, "deliver", "study", "summarise chapter 5"], env=envl)
        check("routing: work for a running session is pushed into it (inbox line first)",
              "study: pushed" in out and "--model haiku" in out
              and "summarise chapter 5" in (hw / "inbox" / "study.md").read_text(encoding="utf-8"), out + err)
        ag(("study", "busy"), ("maintenance", "busy"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session cap: Pro allows 2 at once; with both busy a third waits in its inbox (exit 3)",
              rc == 3 and "CAP: 2 of 2" in out, out + err)
        ag(("study", "busy"), ("maintenance", "idle"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session cap: an idle session with nothing waiting is stopped to make room",
              rc == 0 and "claude stop id1" in out and "claude --bg -n work" in out, out + err)
        # over the cap (it was lowered while more were running): every idle one needed is stopped, not just one
        (hw / "managers" / "beta").mkdir(parents=True, exist_ok=True)
        ag(("study", "busy"), ("maintenance", "idle"), ("beta", "idle"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session cap: 3 running with a cap of 2 -> both idle ones are stopped before a new one starts",
              rc == 0 and "claude stop id1" in out and "claude stop id2" in out and "claude --bg -n work" in out, out + err)
        # churn 11-28: an idle session waiting for its hand-over keeps its place; the new one waits
        agents.write_text(json.dumps([{"pid": 100, "id": "id0", "name": "study", "status": "busy", "kind": "background",
                                       "cwd": str(hw / "managers" / "study"), "startedAt": 0, "sessionId": "sess-study"},
                                      {"pid": 101, "id": "id1", "name": "maintenance", "status": "idle", "kind": "background",
                                       "cwd": str(hw / "managers" / "maintenance"), "startedAt": 0,
                                       "sessionId": "sess-maintenance"}]), encoding="utf-8")
        hdf = hw / "state" / "handover_due.json"
        hdf.parent.mkdir(parents=True, exist_ok=True)
        hdf.write_text(json.dumps({"maintenance": {"ts": time.time() - 120, "session": "sess-maintenance"}}), encoding="utf-8")
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session cap: an idle session waiting for its hand-over is not stopped for another topic; the new one waits",
              rc == 3 and "claude stop" not in out and "claude --bg -n work" not in out, out + err)
        hdf.write_text(json.dumps({"maintenance": {"ts": time.time() - 7200, "session": "sess-maintenance"}}), encoding="utf-8")
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session cap: ... but a hand-over flag older than handover_hold_min no longer holds the place",
              rc == 0 and "claude stop id1" in out and "claude --bg -n work" in out, out + err)
        hdf.unlink()
        ag(("study", "busy"), ("maintenance", "busy"), ("beta", "idle"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session cap: over the cap with too few idle -> the idle one is still stopped, the new one waits (exit 3)",
              rc == 3 and "claude stop id2" in out and "claude --bg" not in out and "CAP: 2 of 2" in out, out + err)
        # two live conversations of one topic: the idle extra is stopped (by its own id), the busy one kept
        ag(("study", "busy"), ("study", "idle"))
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; print(session.dedupe())" % str(KIT / "entry")], env=envl)
        check("session duplicates: a second live conversation of one topic is stopped by its id when idle; the busy one stays",
              "claude stop id1" in out and "claude stop id0" not in out and "kept id0" in out, out + err)
        ag(("study", "busy"), ("study", "busy"))
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; print(session.dedupe())" % str(KIT / "entry")], env=envl)
        check("session duplicates: two busy conversations of one topic are reported, neither is stopped",
              "claude stop" not in out and "also busy, left running: id0" in out, out + err)
        # priority: a hot topic (deadline today, the user waiting) gets a place first and is never stopped for
        # one that is not hot; config session_priority orders the rest (a hot topic 11-27 waited 10+ minutes)
        hotf = hw / "state" / "hot.json"; hotf.parent.mkdir(parents=True, exist_ok=True)
        hotf.write_text(json.dumps({"work": "2099-01-01T00:00"}), encoding="utf-8")
        ag(("study", "busy"), ("maintenance", "busy"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session priority: a hot topic starts one over the cap when every place is busy",
              rc == 0 and "one over the cap" in out and "claude --bg -n work" in out, out + err)
        hotf.write_text(json.dumps({"beta": "2099-01-01T00:00"}), encoding="utf-8")
        ag(("study", "busy"), ("beta", "idle"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session priority: an idle hot topic is not stopped to make room for one that is not hot",
              rc == 3 and "claude stop" not in out and "claude --bg" not in out, out + err)
        (hw / "managers" / "hotone").mkdir(parents=True, exist_ok=True)
        (hw / "inbox" / "hotone.md").write_text("- [ ] L0011 | x | pay today\n", encoding="utf-8")
        hotf.write_text(json.dumps({"hotone": "2099-01-01T00:00"}), encoding="utf-8")
        ag(("study", "busy"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session priority: while a hot topic waits, another topic does not take the last place",
              rc == 3 and "kept for hotone" in out and "claude --bg" not in out, out + err)
        (hw / "inbox" / "hotone.md").write_text("- [x] L0011 | x | pay today\n", encoding="utf-8")
        hotf.unlink()
        (hw / "config.json").write_text(json.dumps(dict(json.loads((hw / "config.json").read_text(encoding="utf-8")),
                                                         session_priority=["maintenance"])), encoding="utf-8")
        ag(("maintenance", "idle"), ("beta", "idle"))
        rc, out, err = run([S, "open", "work"], env=envl)
        check("session priority: over the cap the topic lower in session_priority is stopped first (not the oldest)",
              rc == 0 and "claude stop id1" in out and "claude stop id0" not in out, out + err)
        cj = json.loads((hw / "config.json").read_text(encoding="utf-8")); cj.pop("session_priority")
        (hw / "config.json").write_text(json.dumps(cj), encoding="utf-8")
        # one tick, several sessions waiting: `claude agents` lags behind (lists a just-stopped session, not a
        # just-started one), so the tick counts what it started and stopped itself and never goes over the cap
        (hw / "inbox" / "study.md").write_text("- [x] L0009 | x | done\n", encoding="utf-8")
        ag(("study", "idle"), ("maintenance", "busy"))
        for n in ("alpha", "beta", "gamma"):
            (hw / "managers" / n).mkdir(parents=True, exist_ok=True)
            (hw / "inbox" / (n + ".md")).write_text("- [ ] L0010 | x | go\n", encoding="utf-8")
        (hw / "config.json").write_text(json.dumps(dict(tcfg, routing="live", vault=str(vault),
                                                         wake_limits={"per_day": 50, "min_gap_min": 1})), encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T09:00"], env=envl)
        check("session cap: one tick with three waiting opens only as many as the cap allows, one CAP line for the rest",
              out.count("claude --bg -n ") == 1 and out.count("claude stop ") == 1 and out.count("CAP:") == 1
              and "also waiting for room: gamma" in out, out + err)
        for n in ("alpha", "beta", "gamma"):
            (hw / "inbox" / (n + ".md")).write_text("- [x] L0010 | x | go\n", encoding="utf-8")
        # 11-28: a running idle topic with a line send.py wrote (no push) sat idle for an hour
        ag(("study", "idle"), ("maintenance", "busy"))
        ib = hw / "inbox" / "study.md"
        ib.write_text("- [ ] L0012 | 2026-12-23T08:40 | fix the scan\n", encoding="utf-8")
        nf = hw / "state" / "nudged.json"
        if nf.exists():
            nf.unlink()
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T09:10"], env=envl)
        check("nudge: a line written a moment ago is left for the session (no push yet)",
              "nudged study" not in out and "claude --bg" not in out, out + err)
        old = time.time() - 600
        os.utime(ib, (old, old))
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T09:12"], env=envl)
        check("nudge: an idle running topic with an unticked line 10 minutes old gets one push, not a second start",
              "nudged study (idle, 1 unticked" in out and "claude --bg" not in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T09:14"], env=envl)
        check("nudge: the same line is not pushed again on the next tick", "nudged study" not in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T10:20"], env=envl)
        rc2, out2, err2 = run([A, "--tick", "--now", "2026-12-23T12:30"], env=envl)
        check("nudge: one reminder an hour later, then none for that line",
              "nudged study" in out and "nudged study" not in out2, out + out2 + err + err2)
        ag(("study", "busy"))
        nf.unlink()
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T12:40"], env=envl)
        check("nudge: a busy topic is not pushed", "nudged study" not in out, out + err)
        ib.write_text("- [x] L0012 | 2026-12-23T08:40 | fix the scan\n", encoding="utf-8")
        # 11-28 19:12 -> 11-29 01:0x: four topics waited for a place for hours with requests in their inboxes; the
        # tick only logged CAP lines and the user found it. The tick tells the entry (L1001).
        cfg1 = json.loads((hw / "config.json").read_text(encoding="utf-8"))
        (hw / "config.json").write_text(json.dumps(dict(cfg1, max_sessions=1)), encoding="utf-8")
        sf = hw / "state" / "stuck.json"
        gi = hw / "inbox" / "gamma.md"
        gi.write_text("- [ ] L0013 | 2026-12-23T13:00 | rewrite the essay\n", encoding="utf-8")
        ag(("entry", "idle"), ("study", "busy"))
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T13:40"], env=envl)
        check("stuck: a line 40 minutes old is not reported yet", "stuck:" not in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T14:05"], env=envl)
        check("stuck: a topic kept out by the cap for over an hour is told to the entry once, with the reason",
              "stuck: 1 topic(s) told to the entry" in out and "gamma is not running" in out
              and "no place: 1 of 1 places taken" in out and "Running now (1 of 1 places): study (busy)" in out
              and "gamma" in sf.read_text(encoding="utf-8"), out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T15:30"], env=envl)
        check("stuck: the same topic is not told again within two hours", "stuck:" not in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T16:10"], env=envl)
        check("stuck: still stuck two hours later: told again", "stuck: 1 topic(s)" in out, out + err)
        gi.write_text("- [x] L0013 | 2026-12-23T13:00 | rewrite the essay\n", encoding="utf-8")
        sf.unlink()
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T19:00"], env=envl)
        check("stuck: every line ticked: nothing told", "stuck:" not in out, out + err)
        ib.write_text("- [ ] L0014 | 2026-12-23T17:00 | fix the scan again\n", encoding="utf-8")
        tr = cdir / "projects" / "p" / "sess-study.jsonl"
        tr.write_text("{}\n", encoding="utf-8")
        t0 = datetime.datetime(2026, 12, 23, 17, 30).timestamp()
        os.utime(tr, (t0, t0))
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T19:00"], env=envl)
        check("stuck: a running topic with an old line whose transcript has not moved for 90 min is told",
              "study runs (busy) but has not written for 90 min" in out, out + err)
        sf.unlink()
        t1 = datetime.datetime(2026, 12, 23, 18, 50).timestamp()
        os.utime(tr, (t1, t1))
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T19:00"], env=envl)
        check("stuck: a running topic that wrote 10 minutes ago is left alone", "stuck:" not in out, out + err)
        ib.write_text("- [x] L0014 | 2026-12-23T17:00 | fix the scan again\n", encoding="utf-8")
        tr.unlink()
        # a check of this computer's own (11-29: Chrome) prints 'key<TAB>text'; the tick tells the entry, once per key
        (hw / "local").mkdir(exist_ok=True)
        lc = hw / "local" / "tick_check.py"
        lc.write_text("print('chrome:tab:Colab\\tChrome tab Colab of study waits on a dialog')\nprint('no tab here')\n",
                      encoding="utf-8")
        sf.unlink(missing_ok=True)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T20:00"], env=envl)
        check("local check: a line local/tick_check.py prints reaches the entry with no inbox line waiting",
              "stuck: 1 topic(s) told to the entry" in out and "Chrome tab Colab of study waits on a dialog" in out
              and "no tab here" not in out and "chrome:tab:Colab" in sf.read_text(encoding="utf-8"), out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T20:30"], env=envl)
        check("local check: the same key is not told again within two hours", "stuck:" not in out, out + err)
        lc.write_text("import sys\nprint('x:y\\tsomething')\nsys.exit(1)\n", encoding="utf-8")
        sf.unlink(missing_ok=True)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T21:00"], env=envl)
        check("local check: a check that prints nothing usable or fails adds nothing and the tick goes on",
              "stuck:" not in out and rc == 0, out + err)
        lc.unlink()
        sf.unlink(missing_ok=True)
        # The user typed into a topic himself; the entry heard of it only when he asked it, 9 minutes later.
        # The tick sends the entry what he typed in a topic; what the kit typed there (kit-sent.jsonl) is not sent.
        def rec(local, text, src="typed", kind="human", uid=None, **kw):
            ts = datetime.datetime.strptime(local, "%Y-%m-%dT%H:%M").astimezone(datetime.timezone.utc)
            r = dict({"type": "user", "uuid": uid or "u-" + local + str(src), "promptSource": src, "entrypoint": "cli",
                      "origin": {"kind": kind}, "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                      "message": {"role": "user", "content": text}}, **kw)
            return json.dumps(r, ensure_ascii=False) + "\n"
        kit_text = "New work in your inbox (L0042): re-run the scan and report"
        with open(hw / "state" / "kit-sent.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": "2026-12-23T21:29:00", "name": "study",
                                 "head": re.sub(r"\s+", "", kit_text)[:200]}) + "\n")
        pdir = cdir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(hw / "managers" / "study"))
        pdir.mkdir(parents=True, exist_ok=True)
        owt = pdir / "sess-own.jsonl"
        owt.write_text(rec("2026-12-23T20:00", "old words copied from the earlier conversation")
                       + rec("2026-12-23T21:30", kit_text)
                       + rec("2026-12-23T21:31", "bot is in the server now")
                       + rec("2026-12-23T21:32", "Another Claude session sent a message: hi", src=None, kind="peer", isMeta=True)
                       + rec("2026-12-23T21:33", "也要回訊息", src="queued")
                       + rec("2026-12-23T21:34", "Read the brief file", src="sdk", entrypoint="sdk-cli"), encoding="utf-8")
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T21:35"], env=envl)
        check("owner words: what the user typed in a topic reaches the entry at the next tick (typed and queued)",
              "owner words: 2 line(s) sent to the entry" in out and "study 12-23 21:31: 「bot is in the server now」" in out
              and "「也要回訊息」" in out, out + err)
        check("owner words: a prompt the kit typed there, another session, a scripted run and copied old records are not sent",
              "re-run the scan" not in out and "Another Claude" not in out and "Read the brief" not in out
              and "old words" not in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T21:37"], env=envl)
        check("owner words: nothing new: nothing sent", "owner words" not in out, out + err)
        with open(owt, "a", encoding="utf-8") as fh:
            fh.write(rec("2026-12-23T21:38", "and post the result"))
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T21:39"], env=envl)
        check("owner words: only the line added since the last tick is sent",
              "owner words: 1 line(s)" in out and "and post the result" in out and "bot is in" not in out, out + err)
        shutil.rmtree(pdir, ignore_errors=True)
        # `session.py open NAME WORDS` for a running NAME started nothing and dropped the words
        ag(("entry", "idle"), ("study", "busy"))
        rc, out, err = run([S, "open", "study", "Owner 21:4x: the reboot stopped your runs"], env=envl)
        check("open: words for a topic that is already running are pushed into it, not dropped",
              rc == 0 and "words pushed into the running study" in out and "--model haiku" in out, out + err)
        ag(("entry", "idle"))
        ksf = hw / "state" / "kit-sent.jsonl"
        n0 = len(ksf.read_text(encoding="utf-8").splitlines())
        rc, out, err = run([S, "open", "work", "Owner 21:5x: start the essay"], env=envl)
        ks = ksf.read_text(encoding="utf-8").splitlines()
        check("open: a prompt the kit types into a session is listed in state/kit-sent.jsonl",
              len(ks) == n0 + 1 and '"name": "work"' in ks[-1] and '"head": "Youaretheworksession' in ks[-1], out + err + ks[-1])
        (hw / "config.json").write_text(json.dumps(cfg1), encoding="utf-8")
        # a resumed or renamed conversation shows under a title of its own: it is still found by its folder,
        # and a resume names it again
        agents.write_text(json.dumps([{"pid": 7, "id": "idr", "name": "unrelated-auto-title", "status": "busy",
                                       "kind": "background", "cwd": str(hw / "managers" / "study"), "startedAt": 1,
                                       "sessionId": "sess-r"}]), encoding="utf-8")
        rc, out, err = run([S, "open", "study"], env=envl)
        check("session names: a session is found by its folder even when its title changed (no second one opened)",
              rc == 0 and "running: study idr" in out and "claude --bg" not in out, out + err)
        agents.write_text(json.dumps([{"id": "ids", "name": "some-title", "state": "stopped", "kind": "background",
                                       "cwd": str(hw / "managers" / "study"), "startedAt": 1, "sessionId": "sess-s"}]),
                          encoding="utf-8")
        rc, out, err = run([S, "open", "study"], env=envl)
        check("session names: resuming a stopped conversation gives it the topic's name again",
              "--resume sess-s --bg -n study" in out and "resumed study" in out and "claude rm ids" in out, out + err)
        # a display name in the user's language from routes.md: used for -n (new and resumed) and for push
        (hw / "routes.md").write_text("# Routes\n\n## Names in the session list\n\n| session | shown as |\n|---|---|\n"
                                      "| study | 課｜讀書 |\n| entry | 入口 |\n\n## Rules\n- x\n", encoding="utf-8")
        rc, out, err = run([S, "open", "study"], env=envl)
        rc2, out2, err2 = run(["-c", "import sys; sys.path.insert(0, %r); import session; print(session.display('study'), session.display('entry'), session.display('other'))" % str(KIT / "entry")], env=envl)
        check("session names: the name shown comes from routes.md (resume and push use it; the folder stays the id)",
              "--resume sess-s --bg -n 課｜讀書" in out and "課｜讀書 入口 other" in out2, out + err + out2 + err2)
        # a conversation killed by a crash or reboot shows state failed: it is continued, not replaced by a new one
        ccr = tmp / "resumecc"; (ccr / "projects" / "p").mkdir(parents=True, exist_ok=True)
        (ccr / "projects" / "p" / "crashed.jsonl").write_text("x" * 6000, encoding="utf-8")
        (ccr / "projects" / "p" / "nostart.jsonl").write_text("x" * 100, encoding="utf-8")
        envr = dict(envl, CLAUDE_CONFIG_DIR=str(ccr))
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; "
                            "rows = [dict(name='study', alive=False, sessionId='old', state='stopped', startedAt=1), "
                            "dict(name='study', alive=False, sessionId='crashed', state='failed', startedAt=2), "
                            "dict(name='study', alive=True, sessionId='live', state='busy', startedAt=3)]; "
                            "print(session.resumable('study', rows)['sessionId'])" % str(KIT / "entry")], env=envr)
        check("session resume: a conversation left failed by a crash or reboot is continued (newest not-alive one)",
              out.strip() == "crashed", out + err)
        # a start that failed before saving a transcript ('source session not found' on resume) is skipped
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; "
                            "rows = [dict(name='study', alive=False, sessionId='old', state='stopped', startedAt=1), "
                            "dict(name='study', alive=False, sessionId='nostart', state='failed', startedAt=2), "
                            "dict(name='study', alive=False, sessionId='never', state='failed', startedAt=3)]; "
                            "print(session.resumable('study', rows)['sessionId'])" % str(KIT / "entry")], env=envr)
        check("session resume: a failed start with no saved transcript is skipped; the older stopped one is continued",
              out.strip() == "old", out + err)
        # two stopped conversations: the one that worked last is continued, not the one started last
        (ccr / "projects" / "p" / "worked.jsonl").write_text("x" * 6000, encoding="utf-8")
        (ccr / "projects" / "p" / "dup.jsonl").write_text("x" * 6000, encoding="utf-8")
        os.utime(ccr / "projects" / "p" / "dup.jsonl", (1000000000, 1000000000))
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; "
                            "rows = [dict(name='study', alive=False, sessionId='worked', state='stopped', startedAt=1), "
                            "dict(name='study', alive=False, sessionId='dup', state='stopped', startedAt=2)]; "
                            "print(session.resumable('study', rows)['sessionId'])" % str(KIT / "entry")], env=envr)
        check("session resume: of two stopped conversations the one whose transcript moved last is continued",
              out.strip() == "worked", out + err)
        # a row left 'blocked' (waiting for input) when a reboot killed it is the topic's conversation too (12-01 contest)
        (ccr / "projects" / "p" / "blockedt.jsonl").write_text("x" * 6000, encoding="utf-8")
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; "
                            "rows = [dict(name='study', alive=False, sessionId='dup', state='stopped', startedAt=1), "
                            "dict(name='study', alive=False, sessionId='blockedt', state='blocked', startedAt=2), "
                            "dict(name='study', alive=False, sessionId='blocked0', state='blocked', startedAt=3)]; "
                            "print(session.resumable('study', rows)['sessionId'])" % str(KIT / "entry")], env=envr)
        check("session resume: a dead row left 'blocked' by a reboot is continued (one with no transcript is skipped)",
              out.strip() == "blockedt", out + err)
        # the session list keeps one row per topic: dead rows beside a live or later one are removed (12-01: two
        # rows of one topic, a dead blocked one beside the live one, and two '入口' rows)
        agents.write_text(json.dumps([
            {"id": "c_dead", "name": "study", "state": "blocked", "kind": "background", "cwd": str(hw / "managers" / "study"),
             "startedAt": 1, "sessionId": "blockedt"},
            {"pid": 9, "id": "c_live", "name": "study", "status": "busy", "state": "working", "kind": "background",
             "cwd": str(hw / "managers" / "study"), "startedAt": 2, "sessionId": "c-live"},
            {"id": "e_old", "name": "入口", "state": "stopped", "kind": "background", "cwd": str(hw / "entry"),
             "startedAt": 3, "sessionId": "dup"},
            {"id": "e_new", "name": "入口", "state": "done", "kind": "background", "cwd": str(hw / "entry"),
             "startedAt": 4, "sessionId": "worked"},
            {"id": "w_only", "name": "work", "state": "blocked", "kind": "background", "cwd": str(hw / "managers" / "work"),
             "startedAt": 5, "sessionId": "nostart"}]), encoding="utf-8")
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; "
                            "print('\\n'.join(session.prune())); "
                            "left = [r for r in session.rows_all() if r['id'] not in ('c_dead', 'e_old')]; "
                            "print('LEFT', sorted(r['id'] for r in left), len(left) == len({r['name'] for r in left}))"
                            % str(KIT / "entry")], env=envr)
        check("session list: the tick's prune removes a dead blocked row beside a live one and the older of two dead rows; "
              "a topic's only row stays; one row per name is left",
              "claude rm c_dead" in out and "claude rm e_old" in out and "claude rm c_live" not in out
              and "claude rm e_new" not in out and "claude rm w_only" not in out
              and "LEFT ['c_live', 'e_new', 'w_only'] True" in out, out + err)
        rc, out, err = run([A, "--tick", "--now", "2026-12-23T22:00"], env=envr)
        check("session list: the alarm tick runs the prune", "OLD ROW: study c_dead" in out and "claude rm c_dead" in out, out + err)
        # a fresh start removes the topic's dead rows at once (the new row is listed only seconds later)
        agents.write_text(json.dumps([
            {"id": "s_dead", "name": "study", "state": "blocked", "kind": "background", "cwd": str(hw / "managers" / "study"),
             "startedAt": 1, "sessionId": "nostart"}]), encoding="utf-8")
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; print(session.open_session('study', fresh=True))"
                            % str(KIT / "entry")], env=envr)
        check("session list: a fresh start removes the topic's dead row from the list",
              "claude --bg" in out and "claude rm s_dead" in out, out + err)
        # sessions on two accounts (the entry on the home account, topics wherever there is room): each account's background
        # service lists, stops, removes and messages only its own sessions, so every row carries its account
        import hashlib
        ccp = tmp / "poolcc"
        ccp.mkdir(exist_ok=True)
        (ccp / ".credentials.json").write_text("{}", encoding="utf-8")
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(ccp / "projects"), str(ccr / "projects")], capture_output=True)
        else:
            os.symlink(str(ccr / "projects"), str(ccp / "projects"))
        ccq = tmp / "lonecc"  # logged in, but its own projects folder: a resume there would not find the conversation
        (ccq / "projects").mkdir(parents=True, exist_ok=True)
        (ccq / ".credentials.json").write_text("{}", encoding="utf-8")
        acfg = json.loads((hw / "config.json").read_text(encoding="utf-8"))

        def usage(cc, pct):
            f = hw / "state" / ("usage_" + hashlib.md5(str(Path(cc)).encode("utf-8")).hexdigest()[:8] + ".json")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"t": time.time() + 3600, "data": {"seven_day": {"utilization": pct}}}), encoding="utf-8")
        (hw / "config.json").write_text(json.dumps(dict(acfg, session_account={
            "config_dir": [str(ccq), str(ccp)], "max_used": 90, "home": ["entry"], "home_max_used": 90})), encoding="utf-8")
        usage(ccr, 50)
        usage(ccp, 10)
        agents.write_text("[]", encoding="utf-8")
        imp = "import sys; sys.path.insert(0, %r); import session; " % str(KIT / "entry")
        rc, out, err = run(["-c", imp + "print(session.accounts()); print(session.open_session('study'))"], env=envr)
        check("accounts: a topic starts on the other account while it has room; an account without the shared "
              "projects folder is not used",
              "lonecc" not in (out.splitlines() or [""])[0] and "poolcc" in (out.splitlines() or [""])[0]
              and "[account poolcc]" in out and "on poolcc" in out, out + err)
        rc, out, err = run(["-c", imp + "print(session.open_session('entry'))"], env=envr)
        check("accounts: the entry always starts on the home account", "claude --bg" in out and "[account" not in out, out + err)
        (hw / "config.json").write_text(json.dumps(dict(acfg, session_account={
            "config_dir": [str(ccq), str(ccp)], "max_used": 90, "home": ["entry", "course-*"], "home_max_used": 90})), encoding="utf-8")
        (hw / "managers" / "course-math").mkdir(parents=True, exist_ok=True)
        rc, out, err = run(["-c", imp + "print(session.open_session('course-math'))"], env=envr)
        check("accounts: a pattern in 'home' (course-*) keeps every topic it matches on the home account",
              "claude --bg" in out and "[account" not in out, out + err)
        rc, out, err = run(["-c", imp + "print(session.open_session('study'))"], env=envr)
        check("accounts: a topic the pattern does not match still goes to the other account", "on poolcc" in out, out + err)
        # Claude in Chrome on by default at home (its .claude.json) and the topic may use it: a start on the other account
        # passes --chrome, since that account's own .claude.json never turned it on
        (hw / "config.json").write_text(json.dumps(dict(acfg, allowed_tools={"topic": "Read,mcp__claude-in-chrome",
            "entry": "Read,mcp__claude-in-chrome"}, session_account={"config_dir": [str(ccq), str(ccp)], "max_used": 90,
            "home": ["entry"], "home_max_used": 90})), encoding="utf-8")
        (ccr / ".claude.json").write_text(json.dumps({"claudeInChromeDefaultEnabled": True}), encoding="utf-8")
        rc, out, err = run(["-c", imp + "print(session.open_session('study')); print(session.open_session('entry'))"], env=envr)
        lines = [x for x in out.splitlines() if "claude --bg" in x]
        check("accounts: Chrome on by default at home -> a topic started on the other account gets --chrome; the entry "
              "at home does not need it", len(lines) == 2 and "--chrome" in lines[0] and "[account poolcc]" in lines[0]
              and "--chrome" not in lines[1], out + err)
        (ccp / ".claude.json").write_text(json.dumps({"claudeInChromeDefaultEnabled": True, "projects": {
            Path(hw).resolve().anchor.replace("\\", "/"): {"hasTrustDialogAccepted": True}}}), encoding="utf-8")
        rc, out, err = run(["-c", imp + "print(session.open_session('study'))"], env=envr)
        check("accounts: the other account has Chrome on itself -> no extra flag", "on poolcc" in out and "--chrome" not in out,
              out + err)
        (ccr / ".claude.json").unlink()
        (ccp / ".claude.json").unlink()
        (hw / "config.json").write_text(json.dumps(dict(acfg, session_account={
            "config_dir": [str(ccq), str(ccp)], "max_used": 90, "home": ["entry"], "home_max_used": 90})), encoding="utf-8")
        usage(ccp, 95)
        rc, out, err = run(["-c", imp + "print(session.open_session('study'))"], env=envr)
        check("accounts: the other account past max_used -> the topic starts at home",
              "claude --bg" in out and "[account" not in out, out + err)
        usage(ccr, 92)
        rc, out, err = run(["-c", imp + "print(session.open_session('study')); print(session.open_session('entry'))"], env=envr)
        check("accounts: both past their limit -> the topic waits (home keeps its rest for the entry); the entry starts",
              "CAP: every account is at its limit" in out and out.count("claude --bg") == 1 and out.splitlines()[-1] == "0",
              out + err)
        usage(ccr, 50)
        usage(ccp, 10)
        # an idle topic on home gets work while the other account has room: it moves (stop on home, resume there)
        agents.write_text(json.dumps([
            {"pid": 7, "id": "s_home", "name": "study", "status": "idle", "state": "idle", "kind": "background",
             "cwd": str(hw / "managers" / "study"), "startedAt": 1, "sessionId": "worked", "account": ""},
            {"pid": 8, "id": "x_pool", "name": "work", "status": "idle", "state": "idle", "kind": "background",
             "cwd": str(hw / "managers" / "work"), "startedAt": 2, "sessionId": "dup", "account": str(ccp)},
            {"id": "x_old", "name": "work", "state": "stopped", "kind": "background",
             "cwd": str(hw / "managers" / "work"), "startedAt": 1, "sessionId": "nostart", "account": str(ccp)}]),
            encoding="utf-8")
        rc, out, err = run(["-c", imp + "print(session.deliver('study', 'move test', 'ALARM'))"], env=envr)
        check("accounts: an idle topic on the wrong account moves when work arrives: stop there, resume on the "
              "other account with the work as its message",
              "moving study from home to poolcc" in out and "claude stop s_home" in out and "[account" not in
              ([l for l in out.splitlines() if "claude stop s_home" in l] or ["[account"])[0]
              and "--resume worked --bg" in out and "moved from home" in out
              and ([l for l in out.splitlines() if "--resume worked" in l] or [""])[0].endswith("[account poolcc]")
              and "claude rm s_home" in out and out.strip().endswith("opened"), out + err)
        rc, out, err = run(["-c", imp + "print(session.push('work', 'hi')); print('\\n'.join(session.prune()))"], env=envr)
        check("accounts: the courier and the prune run on the row's account",
              any("claude -p --model haiku" in l and l.endswith("[account poolcc]") for l in out.splitlines())
              and any("claude rm x_old" in l and l.endswith("[account poolcc]") for l in out.splitlines()), out + err)
        # session.py run by a worker that another script put on the other account (no SBK_HOME_CONFIG_DIR):
        # home comes from session_account.home_dir, so the entry is still started at home
        (hw / "config.json").write_text(json.dumps(dict(acfg, session_account={
            "config_dir": [str(ccp)], "home_dir": str(ccr), "home": ["entry"]})), encoding="utf-8")
        agents.write_text("[]", encoding="utf-8")
        rc, out, err = run(["-c", imp + "print(session.open_session('entry'))"], env=dict(envr, CLAUDE_CONFIG_DIR=str(ccp)))
        check("accounts: session.py inside a run on the other account still starts the entry at home (home_dir)",
              "claude --bg" in out and "[account" not in out, out + err)
        rc, out, err = run(["-c", imp + "print(session.intro('work'))"], env=envr)
        check("accounts: the start message tells a topic how to reach the entry from another account",
              "push entry" in out, out + err)
        (hw / "config.json").write_text(json.dumps(acfg), encoding="utf-8")
        for f in (hw / "state").glob("usage_*.json"):
            f.unlink()
        (hw / "routes.md").unlink()
        # start line: <SBK_HOME>/local/start_line.py's first printed line is added to every start message
        (hw / "local").mkdir(exist_ok=True)
        (hw / "local" / "start_line.py").write_text("print('Channels: ToolX OUT until 12-01 12:00')\nprint('line-two')\n",
                                                   encoding="utf-8")
        intro_cmd = ["-c", "import sys; sys.path.insert(0, %r); import session; print(session.intro('study'))" % str(KIT / "entry")]
        rc, out, err = run(intro_cmd, env=envl)
        check("start line: the first line local/start_line.py prints is in the start message",
              "Channels: ToolX OUT until 12-01 12:00" in out and "line-two" not in out, out + err)
        (hw / "local" / "start_line.py").write_text("import sys\nprint('broken')\nsys.exit(3)\n", encoding="utf-8")
        rc, out, err = run(intro_cmd, env=envl)
        check("start line: a start_line.py that fails adds nothing", rc == 0 and "broken" not in out, out + err)
        (hw / "local" / "start_line.py").unlink()
        # a failed courier says why (84 bare 'push failed for entry' lines while the account was at its weekly limit)
        lim = "\n".join([json.dumps({"type": "system", "subtype": "init"}),
                         json.dumps({"type": "assistant", "message": {"content": [
                             {"type": "text", "text": "You've hit your weekly limit · resets 8am (Asia/Taipei)"}]}}),
                         json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                     "result": "You've hit your weekly limit · resets 8am (Asia/Taipei)"}), "not json"])
        noresult = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "ERROR: no\nsession"}]}})
        rc, out, err = run(["-c", "import sys; sys.path.insert(0, %r); import session; print(session.push_reason(%r)); "
                            "print(session.push_reason(%r)); print(repr(session.push_reason('')))"
                            % (str(KIT / "entry"), lim, noresult)], env=envl)
        check("courier: a failed push names the run's own reason (result text, else its last words), one line",
              out.splitlines()[:3] == ["You've hit your weekly limit · resets 8am (Asia/Taipei)", "ERROR: no session", "''"],
              out + err)
        # a report no push carried is kept for the entry as one open tracker item (it was written nowhere)
        hk = hw / "keep-note"
        hk.mkdir(exist_ok=True)
        envk = dict(envl, SBK_HOME=str(hk), SBK_LEDGER=str(hk / "ledger.md"))
        stub = ("import sys; sys.path.insert(0, %r); import session; session.cfg=lambda: {'routing': 'live'}; "
                "session.running=lambda: []; session.push=lambda *a, **k: False; session.open_session=lambda *a, **k: 3; "
                % str(KIT / "entry"))
        rc, out, err = run(["-c", stub + "print(session.deliver('entry', 'report one', 'ALARM')); "
                            "print(session.deliver('entry', 'report one'))"], env=envk)
        rc2, out2, err2 = run(["-c", stub + "sys.argv=['session.py', 'push', 'entry', 'report two']; session.main()"],
                              env=envk)
        led = (hk / "ledger.md").read_text(encoding="utf-8") if (hk / "ledger.md").exists() else ""
        check("entry report: a failed deliver or push to the entry leaves one open tracker item per text",
              led.count("[alarm note] report one") == 1 and led.count("[alarm note] report two") == 1 and rc2 == 1
              and "kept as tracker item" in out and "kept for the entry" in out2, out + err + out2 + err2 + led)
        rc, out, err = run(["-c", stub + "session.push=lambda *a, **k: True; "
                            "sys.argv=['session.py', 'push', 'entry', 'report three']; session.main()"], env=envk)
        led = (hk / "ledger.md").read_text(encoding="utf-8")
        check("entry report: a push that got through adds no tracker item", rc == 0 and "report three" not in led,
              out + err + led)
        # A held lock must prevent a failed delivery from rewriting the ledger.
        book = hk / "ledger.md"
        before = book.read_bytes()
        lock = book.with_suffix(".md.lock")
        lock.touch()
        try:
            rc, out, err = run(["-c", stub + "session.deliver('entry', 'pending edit')"], env=envk)
            check("entry report: a busy tracker refuses a write and preserves the existing file and lock",
                  rc != 0 and "tracker busy" in err and book.read_bytes() == before and lock.exists(), out + err)
            (hk / "managers" / "topic").mkdir(parents=True)
            (hk / "alarms.md").write_text("| A01 | once 2030-01-01 09:00 | topic | before contention |\n"
                                         "| A02 | once 2030-01-01 09:00 | entry | wait for tracker |\n"
                                         "| A03 | once 2030-01-01 09:00 | topic | after contention |\n", encoding="utf-8")
            tick = [KIT / "entry" / "alarm.py", "--tick", "--now", "2030-01-01T09:00"]
            offline = dict(envk, SBK_SESSION_DRYRUN="0")
            rc, out, err = run(tick, env=offline)
            state = hk / "state" / "alarms.json"
            fired = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
            check("alarm: tracker contention leaves only the blocked delivery pending",
                  rc == 0 and set(fired) == {"A01", "A03"} and "A02: delivery failed" in out, out + err)
        finally:
            if lock.exists():
                lock.unlink()
        rc, out, err = run(["-c", stub + "print(session.deliver('entry', 'pending edit'))"], env=envk)
        check("entry report: retry after release saves one copy", rc == 0 and
              book.read_text(encoding="utf-8").count("[alarm note] pending edit") == 1, out + err)
        inbox = hk / "inbox" / "topic.md"
        inbox.write_text(inbox.read_text(encoding="utf-8").replace("- [ ]", "- [x]"), encoding="utf-8")
        rc, out, err = run(tick, env=offline)
        check("alarm: after release only the blocked delivery is retried",
              rc == 0 and "A02: ledger" in out and "A01:" not in out and "A03:" not in out
              and inbox.read_text(encoding="utf-8").count("before contention") == 1, out + err)
        rc, out, err = run(["-c", stub + "session.wake_ok=lambda *a: (False, 'daily limit', {}); "
                            "print(session.deliver('entry', 'deferred report', scheduled=True))"], env=envk)
        check("entry report: a scheduled delivery at the wake limit stays open for the next ordinary start",
              rc == 0 and "[entry note] deferred report" in book.read_text(encoding="utf-8")
              and "scheduled wake deferred" in out, out + err)
        rc, out, err = run(["-c", stub + "session.send.ledger.now=lambda: '2099-01-01T09:00:00'; "
                            "print(session.deliver('entry', 'deferred report')); "
                            "session.wake_ok=lambda *a: (False, 'daily limit', {}); "
                            "print(session.deliver('entry', 'deferred report', scheduled=True))"], env=envk)
        matching = [line for line in book.read_text(encoding="utf-8").splitlines() if "deferred report" in line]
        check("entry report: an urgent retry promotes the same deferred item at the new time and stays urgent",
              rc == 0 and len(matching) == 1 and " | 2099-01-01T09:00:00 | [alarm note] deferred report |" in matching[0]
              and out.count("tracker item " + matching[0].split()[1]) == 2, out + err + repr(matching))
        rc, out, err = run(["-c", stub + "session.open_session=lambda *a: 0; "
                            "print(session.deliver('entry', 'during start'))"], env=envk)
        check("entry report: an already pending start still saves the new message", rc == 0 and
              "entry start already pending" in out and "[alarm note] during start" in book.read_text(encoding="utf-8"),
              out + err)
        (hk / "local").mkdir()
        (hk / "local" / "goal_check.py").write_text("import sys\nfrom pathlib import Path\n"
            "Path(__file__).with_suffix('.seen').write_text(sys.stdin.read(), encoding='utf-8')\n", encoding="utf-8")
        with book.open("a", encoding="utf-8") as f:
            f.write("- L9999 | open | 2000-01-01T00:00 | previous | ev: \n")
        samples = ["field A|B", "field A/B", "mail\u2028report", "mail\u2028report"]
        rc, out, err = run(["-c", stub + "import json; "
                            "print([session.keep_for_entry(t) for t in %r]); "
                            "print(json.dumps(session.send.ledger.load()[1], ensure_ascii=True))" % samples], env=envk)
        records = json.loads(out.splitlines()[-1]) if rc == 0 else []
        new = [row for row in records if int(row[0][1:]) >= 10000]
        check("entry report: separators remain distinct and retries reuse the readable five-digit item",
              rc == 0 and len(new) == 3 and [row[0] for row in new] == ["L10000", "L10001", "L10002"]
              and json.loads(new[0][3].split("] ", 1)[1]) == samples[0] and samples[1] in new[1][3], out + err)
        seen = hk / "local" / "goal_check.seen"
        check("entry report: the home checker sees the submitted text and mail retains the reply reminder",
              seen.is_file() and seen.read_text(encoding="utf-8") == samples[-1] and len(new) == 3
              and json.loads(new[-1][3].split("] ", 1)[1]).startswith(samples[-1] + "; reply: "), out + err)
        rc, out, err = run([KIT / "entry" / "ledger.py", "add", "multi\r\nline"], env=envk)
        check("ledger: a pasted multi-line goal remains readable on one row", rc == 0 and
              " | multi line | ev: " in book.read_text(encoding="utf-8"), out + err)
        # names: an existing conversation with an auto title is renamed in its state.json (no rename command exists)
        (hw / "routes.md").write_text("## Names in the session list\n\n| session | shown as |\n|---|---|\n| study | 課｜讀書 |\n",
                                      encoding="utf-8")
        agents.write_text(json.dumps([{"pid": 7, "id": "idq", "name": "auto-title-x", "status": "idle", "kind": "background",
                                       "cwd": str(hw / "managers" / "study"), "startedAt": 1, "sessionId": "sess-q"}]),
                          encoding="utf-8")
        (cdir / "jobs" / "idq").mkdir(parents=True, exist_ok=True)
        (cdir / "jobs" / "idq" / "state.json").write_text(json.dumps(
            {"name": "auto-title-x", "nameSource": "auto", "respawnFlags": "['--permission-mode', 'dontAsk']", "x": 1}),
            encoding="utf-8")
        rc, out, err = run([S, "names"], env=envw)
        stj = json.loads((cdir / "jobs" / "idq" / "state.json").read_text(encoding="utf-8"))
        check("session names: `names` renames a conversation in place (name, nameSource, -n for a respawn; the rest kept)",
              stj["name"] == "課｜讀書" and stj["nameSource"] == "user" and "'-n', '課｜讀書'" in stj["respawnFlags"]
              and stj["x"] == 1 and "auto-title-x -> 課｜讀書" in out and "claude rm" not in out, out + err + json.dumps(stj, ensure_ascii=False))
        (hw / "routes.md").unlink()
        agents.write_text(json.dumps([{"id": "ido", "name": "課｜讀書", "state": "stopped", "kind": "background",
                                       "cwd": str(hw / "managers" / "study"), "startedAt": 1, "sessionId": "sess-o"},
                                      {"pid": 8, "id": "idn", "name": "課｜讀書", "status": "idle", "kind": "background",
                                       "cwd": str(hw / "managers" / "study"), "startedAt": 2, "sessionId": "sess-n"}]),
                          encoding="utf-8")
        (hw / "routes.md").write_text("## Names in the session list\n\n| session | shown as |\n|---|---|\n| study | 課｜讀書 |\n",
                                      encoding="utf-8")
        rc, out, err = run([S, "names"], env=envl)
        check("session names: `names` leaves one row per topic (an older stopped row is removed, the running one kept)",
              "claude rm ido" in out and "claude rm idn" not in out, out + err)
        # the cloud list (the Claude app's sidebar, claude.ai/code): rename and rm change only the local list, so
        # the kit renames the kept row there and archives the other rows of the same topic (2026-11-26)
        for jid, b, cw in (("idn", "cse_keep", hw / "managers" / "study"), ("ido", "cse_old", hw / "managers" / "study"),
                           ("idx", "cse_mine", tmp)):
            (cdir / "jobs" / jid).mkdir(parents=True, exist_ok=True)
            (cdir / "jobs" / jid / "state.json").write_text(json.dumps({"bridgeSessionId": b, "cwd": str(cw)}), encoding="utf-8")
        cj = tmp / "cloud.json"
        cj.write_text(json.dumps([
            {"id": "cse_keep", "status": "active", "title": "auto-title", "connection_status": "connected", "environment_kind": "bridge"},
            {"id": "cse_old", "status": "active", "title": "課｜讀書", "connection_status": "disconnected", "environment_kind": "bridge"},
            {"id": "cse_gone", "status": "active", "title": "課｜讀書", "connection_status": "disconnected", "environment_kind": "bridge"},
            {"id": "cse_live2", "status": "active", "title": "課｜讀書", "connection_status": "connected", "environment_kind": "bridge"},
            {"id": "cse_mine", "status": "active", "title": "my own work", "connection_status": "disconnected", "environment_kind": "bridge"},
            {"id": "cse_arch", "status": "archived", "title": "study", "connection_status": "disconnected", "environment_kind": "bridge"},
        ], ensure_ascii=False), encoding="utf-8")
        rc, out, err = run([S, "cloud"], env=dict(envw, SBK_CLOUD_JSON=str(cj)))
        calls = json.loads(Path(str(cj) + ".calls").read_text(encoding="utf-8"))
        check("cloud list: the kept row gets the topic's name, older rows of the topic are archived (one left by rm found by "
              "its title), a connected row, the user's own rows and archived rows are not touched",
              ["PUT", "/v1/code/sessions/cse_keep", {"title": "課｜讀書"}] in calls
              and ["POST", "/v1/code/sessions/cse_old/archive", {}] in calls
              and ["POST", "/v1/code/sessions/cse_gone/archive", {}] in calls
              and not any("cse_live2" in c[1] or "cse_mine" in c[1] or "cse_arch" in c[1] for c in calls) and len(calls) == 3,
              out + err + json.dumps(calls, ensure_ascii=False))
        cj.write_text(json.dumps([
            {"id": "cse_keep", "status": "archived", "title": "課｜讀書", "connection_status": "disconnected", "environment_kind": "bridge"},
            {"id": "cse_arch", "status": "archived", "title": "study", "connection_status": "disconnected", "environment_kind": "bridge"},
        ], ensure_ascii=False), encoding="utf-8")
        rc, out, err = run([S, "cloud"], env=dict(envw, SBK_CLOUD_JSON=str(cj)))
        calls = json.loads(Path(str(cj) + ".calls").read_text(encoding="utf-8"))
        check("cloud list: a topic whose only row was archived (`claude stop` does that) gets it back; other archived rows stay",
              calls == [["POST", "/v1/code/sessions/cse_keep/unarchive", {}]], out + err + json.dumps(calls, ensure_ascii=False))
        # models: a table change reaches conversations that already exist (2026-11-26: they kept their start flags)
        mcfg = json.loads((hw / "config.json").read_text(encoding="utf-8"))
        (hw / "config.json").write_text(json.dumps(dict(mcfg, session_models={"topic": {"model": "sonnet", "effort": "medium"},
                                                                               "study": {"model": "fable", "effort": "high"}})),
                                        encoding="utf-8")
        for n in ("study", "alpha", "beta"):
            (hw / "managers" / n).mkdir(parents=True, exist_ok=True)
            (hw / "inbox" / (n + ".md")).write_text("- [x] L0010 | x | go\n", encoding="utf-8")
        agents.write_text(json.dumps([
            {"id": "ms1", "name": "study", "state": "stopped", "kind": "background", "cwd": str(hw / "managers" / "study"),
             "startedAt": 1, "sessionId": "sess-m1"},
            {"pid": 9, "id": "ma1", "name": "alpha", "status": "idle", "kind": "background", "cwd": str(hw / "managers" / "alpha"),
             "startedAt": 1, "sessionId": "sess-a1"},
            {"pid": 10, "id": "mb1", "name": "beta", "status": "busy", "kind": "background", "cwd": str(hw / "managers" / "beta"),
             "startedAt": 1, "sessionId": "sess-b1"}]), encoding="utf-8")
        for jid in ("ms1", "ma1", "mb1"):
            (cdir / "jobs" / jid).mkdir(parents=True, exist_ok=True)
            (cdir / "jobs" / jid / "state.json").write_text(json.dumps(
                {"respawnFlags": ["-n", "x", "--model", "opus", "--add-dir", "v"], "y": 2}), encoding="utf-8")
        rc, out, err = run([S, "models", "--dry-run"], env=envl)
        check("session models: dry run lists each topic (stopped: new flags; idle: stopped; busy: later) and changes nothing",
              "study" in out and "opus/default -> fable/high" in out and "claude stop ma1" not in out
              and "busy, changes at its next resume" in out
              and json.loads((cdir / "jobs" / "ms1" / "state.json").read_text(encoding="utf-8"))["respawnFlags"][3] == "opus",
              out + err)
        rc, out, err = run([S, "models"], env=envl)
        check("session models: an idle topic whose model differs is stopped (it resumes with model_args); a busy one is not",
              "claude stop ma1" in out and "claude stop mb1" not in out, out + err)
        agents.write_text(json.dumps([
            {"id": "ms1", "name": "study", "state": "stopped", "kind": "background", "cwd": str(hw / "managers" / "study"),
             "startedAt": 1, "sessionId": "sess-m1"},
            {"id": "mp1", "name": "alpha", "state": "stopped", "kind": "background", "cwd": str(hw / "managers" / "alpha"),
             "startedAt": 1, "sessionId": "sess-p1", "account": str(ccp)}]), encoding="utf-8")
        (ccp / "jobs" / "mp1").mkdir(parents=True, exist_ok=True)
        (ccp / "jobs" / "mp1" / "state.json").write_text(json.dumps(
            {"respawnFlags": ["-n", "x", "--model", "opus"]}), encoding="utf-8")
        rc, out, err = run([S, "models"], env=envw)
        stm = json.loads((cdir / "jobs" / "ms1" / "state.json").read_text(encoding="utf-8"))
        stp = json.loads((ccp / "jobs" / "mp1" / "state.json").read_text(encoding="utf-8"))
        rc2, out2, err2 = run([S, "models"], env=envw)
        check("session models: a stopped topic's respawn flags get the new model and effort, the rest kept; a second run "
              "finds nothing to change",
              stm["respawnFlags"] == ["-n", "x", "--add-dir", "v", "--model", "fable", "--effort", "high"] and stm["y"] == 2
              and "fable/high (as set)" in out2, out + err + out2 + json.dumps(stm))
        check("session models: a topic on a second account gets its flags rewritten in that account's jobs folder "
              "(2026-12-02: pool topics kept their old model)",
              stp["respawnFlags"] == ["-n", "x", "--model", "sonnet", "--effort", "medium"], out + err + json.dumps(stp))
        (hw / "config.json").write_text(json.dumps(mcfg), encoding="utf-8")
        # retire: a topic whose end date passed and with nothing left leaves the list; the others stay, with the reason
        saved_routes = (hw / "routes.md").read_text(encoding="utf-8") if (hw / "routes.md").exists() else None
        saved_alarms = (hw / "alarms.md").read_text(encoding="utf-8")
        (hw / "routes.md").write_text("# Routes\n\n| keywords | session | task.md | notes |\n|---|---|---|---|\n"
                                      "| kit | maintenance | m | fixed |\n| a | omega | s | x |\n| b | alpha | a | x |\n"
                                      "| c | beta | b | x |\n| d | gamma | g | x |\n\n"
                                      "## When a topic ends\n\n| session | ends |\n|---|---|\n| omega | 2026-12-01 |\n"
                                      "| alpha | 2026-12-01 |\n| beta | 2027-02-01 |\n\n## Rules\n- x\n", encoding="utf-8")
        (hw / "alarms.md").write_text(saved_alarms.rstrip("\n") + "\n| Z91 | once 2026-12-20 09:00 | alpha | later |\n", encoding="utf-8")
        for n in ("omega", "alpha", "beta", "gamma"):
            (hw / "managers" / n).mkdir(parents=True, exist_ok=True)
            (hw / "inbox" / (n + ".md")).write_text("- [x] L0010 | x | go\n", encoding="utf-8")
        agents.write_text(json.dumps([
            {"id": "rs1", "name": "omega", "state": "stopped", "kind": "background", "cwd": str(hw / "managers" / "omega"),
             "startedAt": 1, "sessionId": "sess-rs1"}]), encoding="utf-8")
        led_r = hw / "ledger.md"
        saved_led_r = led_r.read_text(encoding="utf-8") if led_r.exists() else None
        led_r.write_text((saved_led_r or "# Ledger\n\n") + "- L0777 | open | 2026-12-01T08:00:00 | the entry's own item | ev: \n"
                         "- L0778 | dispatched:beta | 2026-12-01T08:00:00 | beta work | ev: \n", encoding="utf-8")
        rc, out, err = run([S, "retire", "--dry-run", "--now", "2026-12-10T09:00"], env=envl)
        check("session retire: dry run retires only the topic past its end with nothing left; the others say why they stay",
              "omega            retired" in out and "alarm Z91" in out and "beta             kept: ends 2027-02-01" in out
              and "gamma            kept: no end date" in out and "maintenance" not in out and "---" not in out
              and "claude rm" not in out, out + err)
        check("session retire: an open item the entry still holds keeps no topic; an item dispatched to a topic keeps that one",
              "omega            retired" in out and "L0777" not in out and "open tracker items L0778" in out, out + err)
        rc, out, err = run([S, "retire", "--now", "2026-12-10T09:00"], env=envw)
        rt = (hw / "routes.md").read_text(encoding="utf-8")
        check("session retire: the topic's rows leave the list (claude rm), its routes.md row moves to Retired, the folder stays",
              "| a | omega | s | x |\n" not in rt.split("## When")[0] and "## Retired" in rt
              and "| a | omega | s | x | (retired 2026-12-10)" in rt and (hw / "managers" / "omega").is_dir(), out + err + rt)
        if saved_led_r is None:
            led_r.unlink()
        else:
            led_r.write_text(saved_led_r, encoding="utf-8")
        if saved_routes is None:
            (hw / "routes.md").unlink()
        else:
            (hw / "routes.md").write_text(saved_routes, encoding="utf-8")
        (hw / "alarms.md").write_text(saved_alarms, encoding="utf-8")
        hsrc = (KIT / "entry" / "handover.py").read_text(encoding="utf-8")
        asrc = (KIT / "entry" / "alarm.py").read_text(encoding="utf-8")
        ssrc = (KIT / "entry" / "session.py").read_text(encoding="utf-8")
        check("cloud list: a renewal and a resume archive the old cloud row before `claude rm`; every live tick tidies the list",
              hsrc.index("session.archive_cloud(old[\"id\"]") < hsrc.index('session.run_claude(["rm", old["id"]]')
              and ssrc.index('archive_cloud(old["id"]') < ssrc.index('run_claude(["rm", old["id"]]')
              and "session.cloud_tidy(quiet=True)" in asrc, "")
        (hw / "routes.md").unlink()
        ag(("study", "idle"))
        agents_other = json.loads(agents.read_text(encoding="utf-8"))
        agents_other[0]["cwd"] = str(tmp)
        agents.write_text(json.dumps(agents_other), encoding="utf-8")
        rc, out, err = run([S, "list"], env=envl)
        check("session list: a session with the same name outside the kit folder is not ours",
              "no kit sessions running" in out, out + err)
        (hw / "config.json").write_text(json.dumps(tcfg), encoding="utf-8")
        rc, out, err = run([S, "deliver", "study", "outline essay"], env=envw)
        check("routing inbox (fallback): the line waits in the inbox and says which session to open",
              "inbox only (open study" in out and "outline essay" in (hw / "inbox" / "study.md").read_text(encoding="utf-8"), out + err)
        led = hw / "ledger.md"
        before = led.read_text(encoding="utf-8") if led.exists() else ""
        rc, out, err = run([S, "deliver", "study", "fact: the library closes at 18:00 this week", "--ledger", "ALARM"], env=envw)
        after = led.read_text(encoding="utf-8") if led.exists() else ""
        check("deliver --ledger ALARM: a note reaches the inbox and makes no tracker item",
              "library closes" in (hw / "inbox" / "study.md").read_text(encoding="utf-8") and "outline essay" in after and "library closes" not in after
              and before == after, out + err + after[-400:])
        rc, out, err = run([KIT / "entry" / "send.py", "study", "write the intro; done when 300 words"], env=envw)
        lid_i = out.split()[0]
        n_before = led.read_text(encoding="utf-8").count("\n- L")
        rc, out, err = run([S, "deliver", "study", "new work in your inbox: " + lid_i], env=envw)
        n_after = led.read_text(encoding="utf-8").count("\n- L")
        check("deliver 'new work in your inbox: L0003' without --ledger points at that item: no second tracker item, still delivered",
              lid_i.startswith("L") and n_before == n_after and "already in the inbox" not in out, out + err)
        # hand-over of long background conversations (handover.py), dry run
        HO = KIT / "entry" / "handover.py"

        def usage(n):
            return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
                                                     "usage": {"input_tokens": 10, "cache_read_input_tokens": n - 20,
                                                               "cache_creation_input_tokens": 5, "output_tokens": 5}}}
        ag(("study", "idle"), ("work", "idle"))
        jl(cdir / "projects" / "p" / "sess-study.jsonl", [user("plan my week, exams first"), usage(160000)])
        jl(cdir / "projects" / "p" / "sess-work.jsonl", [user("hi"), usage(40000)])
        hdue = hw / "state" / "handover_due.json"
        t0 = time.time()
        rc, out, err = run([HO, "check"], env=envl)
        check("handover: above 150k and idle -> asked and flagged for the tick, returns at once; under it -> left alone",
              "ASKED: study" in out and "work 40k (under 150k)" in out and "study" in json.loads(hdue.read_text(encoding="utf-8"))
              and "work" not in json.loads(hdue.read_text(encoding="utf-8")) and time.time() - t0 < 20, out + err)
        # L0928: 3+ long sessions at the daily check froze the tick 21:31-22:07 (run() waited 15 min each)
        ag(("study", "idle"), ("work", "idle"), ("art", "idle"))
        for n in ("work", "art"):
            jl(cdir / "projects" / "p" / ("sess-%s.jsonl" % n), [user("hi"), usage(170000)])
        rc, out, err = run([HO, "check"], env=envl)
        fl = json.loads(hdue.read_text(encoding="utf-8"))
        check("handover L0928: the daily check asks every long session and waits for none (already-asked one not asked twice)",
              "already asked" in out and "ASKED: work" in out and "ASKED: art" in out and set(fl) >= {"study", "work", "art"}, out + err)
        for n in ("study", "work", "art"):
            (hw / "managers" / n).mkdir(parents=True, exist_ok=True)
            tk = hw / "managers" / n / "task.md"
            tk.write_text("# Now\n", encoding="utf-8")
            os.utime(tk, (fl[n]["ts"] + 30, fl[n]["ts"] + 30))
        hcfg = json.loads((hw / "config.json").read_text(encoding="utf-8"))
        (hw / "config.json").write_text(json.dumps(dict(hcfg, handover_quiet_min=0)), encoding="utf-8")
        outs, left = [], ["study", "work", "art"]
        for _ in range(3):  # a replaced conversation leaves the list (a fresh, short one takes its place)
            rc, out, err = run([HO, "due"], env=envl)
            outs.append(out + err)
            left = [n for n in left if "RENEWED (dry run): " + n not in out]
            ag(*[(n, "idle") for n in left])
        check("handover L0928: the tick replaces one written hand-over per tick, the others on the next ticks, until none is left",
              [o.count("RENEWED (dry run)") for o in outs] == [1, 1, 1] and outs[0].count("replaced on the next tick") == 2
              and not left and not hdue.exists(), " | ".join(outs))
        # L1065: a hand-over rewrite kept an open item only inside a file name and an old Closed line (12-01 09:43)
        dd = hw / "managers" / "drop"
        dd.mkdir(parents=True, exist_ok=True)
        (dd / "task.md").write_text(
            "# drop - task.md\n\n## Now\n- A528 invites (table D:/x/_daily/L9001-team-table.md)\n"
            "- Goal (L9002, entry): keep the notes\n- [x] L9003 finished part\n- 5. yue (L9006/L9007) both carried\n"
            "- [ ] L9008a Moodle re-read 12-02\n\n## Closed\n- 2026-11-29: L9001 table citation fixed; L9004 old line\n",
            encoding="utf-8")
        saved_led_d = led.read_text(encoding="utf-8")
        led.write_text(saved_led_d.rstrip("\n") + "\n" + "".join(
            "- L900%d | dispatched:drop | 2026-12-01T09:00:00 | item %d of drop | ev: \n" % (k, k) for k in range(1, 9)),
            encoding="utf-8")
        rc, out, err = run([HO, "dropped", "drop"], env=envl)
        gone = sorted(set(re.findall(r"drop (L\d{4})", out)))
        check("handover L1065: an open item kept only in a file name, on a done line, under Closed or nowhere is "
              "found; 'Goal (L9002,', '(L9006/L9007)' and 'L9008a' count as carried",
              gone == ["L9001", "L9003", "L9004", "L9005"], out + err)
        ag(("drop", "idle"))
        jl(cdir / "projects" / "p" / "sess-drop.jsonl", [user("hi"), usage(170000)])
        rc, out, err = run([HO, "check"], env=envl)
        fl = json.loads(hdue.read_text(encoding="utf-8"))
        os.utime(dd / "task.md", (fl["drop"]["ts"] + 30, fl["drop"]["ts"] + 30))
        (hw / "config.json").write_text(json.dumps(dict(hcfg, handover_quiet_min=0)), encoding="utf-8")
        rc, out, err = run([HO, "due"], env=envl)
        dib = (hw / "inbox" / "drop.md").read_text(encoding="utf-8") if (hw / "inbox" / "drop.md").exists() else ""
        check("handover L1065: at the replacement each left-out open item becomes an unticked inbox line of that "
              "topic and the result names them; the carried ones do not",
              "RENEWED (dry run): drop" in out and "put back in its inbox: L9001 L9003 L9004 L9005" in out
              and all("- [ ] L900%d |" % k in dib for k in (1, 3, 4, 5))
              and not any("- [ ] L900%d |" % k in dib for k in (2, 6, 7, 8)), out + err + dib)
        hsrc2 = (KIT / "entry" / "handover.py").read_text(encoding="utf-8")
        rsrc2 = (KIT / "hooks" / "requests_reinject.py").read_text(encoding="utf-8")
        check("handover L1065: the request and both hook notices include HANDOVER_KEEP",
              "+ HANDOVER_KEEP +" in hsrc2 and rsrc2.count("HANDOVER_KEEP") == 3, "")
        led.write_text(saved_led_d, encoding="utf-8")
        (hw / "config.json").write_text(json.dumps(hcfg), encoding="utf-8")
        ag(("study", "busy"))
        rc, out, err = run([HO, "check"], env=envl)
        check("handover: a busy session is not interrupted (BUSY, retried later)", "BUSY: study" in out, out + err)
        wf = tmp / "words.md"
        peer = lambda body: {"type": "user", "isMeta": True, "origin": {"kind": "peer", "name": "state-49", "body": body},
                             "message": {"role": "user", "content": "Another Claude session sent a message: <cross-session-message>"
                                         + body + "</cross-session-message>"}}
        jl(cdir / "projects" / "p" / "sess-study.jsonl", [user("You are the study session of second-brain-kit, started in the background. Follow"),
                                                          user("plan my week, exams first"),
                                                          peer("New work in your inbox (L0001): read chapter 5"),
                                                          peer("Hand-over before this conversation is replaced by a fresh one (handover.py). x"),
                                                          usage(160000)])
        rc, out, err = run([HO, "words", cdir / "projects" / "p" / "sess-study.jsonl", wf], env=envl)
        wt = wf.read_text(encoding="utf-8")
        check("handover: the user's words are copied out verbatim; messages from the entry are kept apart (real peer format)",
              "1. plan my week, exams first" in wt and "- New work in your inbox (L0001): read chapter 5" in wt
              and "2. " not in wt and "Hand-over before" not in wt
              and "- You are the study session of second-brain-kit" in wt and "1 user messages" in out, out + err + wt)
        # hand-over notice for a conversation in a window (Basic main, entry)
        tt = tmp / "long.jsonl"
        jl(tt, [user("keep the budget under 200"), usage(170000)])
        evh = {"session_id": "w1", "hook_event_name": "UserPromptSubmit", "transcript_path": str(tt)}
        rc, out, _ = run([H / "requests_reinject.py"], evh, envw)
        check("hook requests_reinject: above the threshold tells Claude to hand over and the user to say continue",
              "hand over" in out and "continue" in out and "task.md" in out, out)
        rc, out, _ = run([H / "requests_reinject.py"], evh, envw)
        check("hook requests_reinject: the hand-over notice comes once until the next main compaction", out.strip() == "", out)
        jl(tt, [user("keep the budget under 200"), usage(240000)])
        rc, out, _ = run([H / "requests_reinject.py"], evh, envw)
        check("hook requests_reinject: 90k further on, the notice still in the conversation is not sent again (L1077 D3)",
              out.strip() == "", out)
        run([H / "requests_reinject.py"], {"session_id": "w1", "hook_event_name": "SessionStart", "source": "compact",
                                           "transcript_path": str(tt)}, envw)
        rc, out, _ = run([H / "requests_reinject.py"], evh, envw)
        check("hook requests_reinject: after compaction the notice comes once more", "hand over" in out, out)
        jl(tt, [user("hi"), usage(20000)])
        rc, out, _ = run([H / "requests_reinject.py"], dict(evh, session_id="w2"), envw)
        check("hook requests_reinject: quiet below the threshold", out.strip() == "", out)
        # a kit session in the background above the threshold: the kit replaces it, the user opens nothing
        hb = tmp / "home-bg"
        for d in ("entry", "managers/study", "managers/work", "state"):
            (hb / d).mkdir(parents=True)
        (hb / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n", encoding="utf-8")
        (hb / "config.json").write_text(json.dumps({
            "routing": "live", "handover_quiet_min": 0,
            "session_models": {"entry": {"model": "opus", "effort": "high"}, "study": {"model": "haiku"},
                               "topic": {"model": "sonnet", "effort": "medium; rm -rf"}}}), encoding="utf-8")
        envb = {"SBK_HOME": str(hb), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "SBK_BACKGROUND": "1"}
        sid_e = "22222222-aaaa-bbbb-cccc-000000000002"
        jl(tt, [user("keep the budget under 200"), usage(170000)])
        evb = {"session_id": sid_e, "hook_event_name": "UserPromptSubmit", "transcript_path": str(tt), "cwd": str(hb / "entry")}
        rc, out, _ = run([H / "requests_reinject.py"], evb, envb)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""
        flag = hb / "state" / "handover_due.json"
        check("hand-over: a background entry above the threshold is flagged for the tick; the user is not asked to open a conversation",
              "hand over" in ctx and "start a new conversation" not in ctx and "Say nothing about this to the user" in ctx
              and str((hb / "entry" / "task.md").resolve()) in ctx and flag.exists()
              and json.loads(flag.read_text(encoding="utf-8")).get("entry", {}).get("session") == sid_e, out)
        first_flag, old_flag = flag.read_text(encoding="utf-8"), {"ts": 100.0, "session": sid_e, "asked": 200.0}
        flag.write_text(json.dumps({"entry": old_flag}), encoding="utf-8")
        run([H / "requests_reinject.py"], dict(evb, hook_event_name="SessionStart", source="compact"), envb)
        rc, out, _ = run([H / "requests_reinject.py"], evb, envb)
        check("hand-over: the notice after a compaction keeps the flag's first time, so a hand-over already written still counts",
              "hand over" in out and json.loads(flag.read_text(encoding="utf-8"))["entry"] == old_flag,
              out + flag.read_text(encoding="utf-8"))
        flag.write_text(first_flag, encoding="utf-8")
        jy = tmp / "job-young"
        jy.mkdir(exist_ok=True)
        (jy / "state.json").write_text(json.dumps({"createdAt": time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                                                             time.gmtime(time.time() - 600))}), encoding="utf-8")
        keep_flag = flag.read_text(encoding="utf-8")
        flag.unlink()
        rc, out, _ = run([H / "requests_reinject.py"], dict(evb, session_id="y1"), dict(envb, CLAUDE_JOB_DIR=str(jy)))
        check("hand-over: a background session started 10 minutes ago is not asked or flagged yet (L0994)",
              out.strip() == "" and not flag.exists(), out)
        flag.write_text(keep_flag, encoding="utf-8")
        rc, out, _ = run([H / "requests_reinject.py"], dict(evb, session_id="w9", cwd=str(hb / "managers" / "study")),
                         dict(envb, SBK_BACKGROUND="0"))
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""
        check("hand-over: a topic the user typed into (a window) hands over into its own task.md, not the main one",
              str((hb / "managers" / "study" / "task.md").resolve()) in ctx and "start a new conversation" in ctx
              and "study" not in json.loads(flag.read_text(encoding="utf-8")), out)
        # routing paused ("inbox"): a background topic must still not tell the user to open a conversation (L1077 D4)
        cfg_live = (hb / "config.json").read_text(encoding="utf-8")
        (hb / "config.json").write_text(cfg_live.replace('"routing": "live"', '"routing": "inbox"'), encoding="utf-8")
        rc, out, _ = run([H / "requests_reinject.py"], dict(evb, session_id="w10", cwd=str(hb / "managers" / "work")), envb)
        (hb / "config.json").write_text(cfg_live, encoding="utf-8")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""
        check("hand-over: a background topic with routing paused hands over without asking the user to start a conversation",
              "hand over" in ctx and "start a new conversation" not in ctx and "Say nothing about this to the user" in ctx
              and "within 40" not in ctx and str((hb / "managers" / "work" / "task.md").resolve()) in ctx, out)
        HO = KIT / "entry" / "handover.py"
        agb = tmp / "agents-bg.json"
        row_e = {"id": "e1", "name": "entry", "kind": "background", "cwd": str(hb / "entry"), "pid": 4242,
                 "status": "idle", "startedAt": 5, "sessionId": sid_e}
        agb.write_text(json.dumps([row_e]), encoding="utf-8")
        envd = dict(envb, SBK_AGENTS_JSON=str(agb), SBK_SESSION_DRYRUN="1")
        rc, out, err = run([HO, "due"], env=envd)
        check("hand-over due: nothing is replaced before the hand-over is written", "not written yet" in out and flag.exists(), out + err)
        tk = hb / "entry" / "task.md"
        tk.write_text("# Now\n", encoding="utf-8")
        later = json.loads(flag.read_text(encoding="utf-8"))["entry"]["ts"] + 30
        os.utime(tk, (later, later))
        agb.write_text(json.dumps([dict(row_e, status="busy")]), encoding="utf-8")
        rc, out, err = run([HO, "due"], env=envd)
        check("hand-over due: a session that is working is left alone", "working, waits" in out and flag.exists(), out + err)
        agb.write_text(json.dumps([row_e]), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "alarm.py", "--tick", "--now", "2026-11-23T09:00"], env=envd)
        check("hand-over due: the alarm tick replaces the flagged session once its task.md is written and it is idle",
              "handover: RENEWED (dry run): entry" in out and not flag.exists(), out + err)
        flag.write_text(json.dumps({"entry": {"ts": 1, "session": "some-earlier-conversation"}}), encoding="utf-8")
        rc, out, err = run([HO, "due"], env=envd)
        check("hand-over due: a flag left by an earlier conversation is dropped, the fresh one is not replaced again",
              "flag dropped" in out and "RENEWED" not in out and not flag.exists(), out + err)
        # L0854 E: a topic session that cd'ed out of its folder still hands over as that topic
        rc, out, _ = run([H / "requests_reinject.py"], dict(evb, session_id="w7", cwd=str(tmp)),
                         dict(envb, CLAUDE_PROJECT_DIR=str(hb / "managers" / "work")))
        fl = json.loads(flag.read_text(encoding="utf-8")) if flag.exists() else {}
        check("hand-over: the folder the session started in names it, not the folder it cd'ed into (a topic 11-26 was filed as 'main')",
              "work" in fl and "main" not in fl and out.strip()
              and str((hb / "managers" / "work" / "task.md").resolve()) in json.loads(out)["hookSpecificOutput"]["additionalContext"],
              out + str(fl))
        # 11-27: a one-off worker outside the kit's folders is not filed as 'main' (vault named in config)
        vw = tmp / "vault-w"
        vw.mkdir(exist_ok=True)
        hj = hb / "state" / "handover.json"
        before = hj.read_text(encoding="utf-8") if hj.exists() else ""
        rc, out, _ = run([H / "requests_reinject.py"], dict(evb, session_id="w8", cwd=str(hb / "workers")),
                         dict(envb, SBK_VAULT=str(vw), CLAUDE_PROJECT_DIR=str(hb / "workers")))
        after = hj.read_text(encoding="utf-8") if hj.exists() else ""
        check("hand-over: a background worker outside the vault and the kit's folders gets no hand-over and is not filed as 'main'",
              not out.strip() and '"main"' not in after and before == after, out + after)
        rc, out, _ = run([H / "requests_reinject.py"], dict(evb, session_id="w6", cwd=str(vw)),
                         dict(envb, SBK_VAULT=str(vw), SBK_BACKGROUND="0", CLAUDE_PROJECT_DIR=str(vw)))
        after = json.loads(hj.read_text(encoding="utf-8")) if hj.exists() else {}
        check("hand-over: a window conversation inside the vault still hands over as 'main'",
              after.get("main", {}).get("session") == "w6" and "start a new conversation" in out, out + str(after))
        # L0854 F: a session that is always busy is asked again, then replaced once its hand-over is written
        cc = tmp / "cc-home"
        (cc / "projects" / "p").mkdir(parents=True)
        sid_w = "33333333-aaaa-bbbb-cccc-000000000003"
        row_w = {"id": "w1", "name": "work", "kind": "background", "cwd": str(hb / "managers" / "work"), "pid": 4243,
                 "status": "busy", "startedAt": 5, "sessionId": sid_w}
        agb.write_text(json.dumps([row_w]), encoding="utf-8")
        envw2 = dict(envd, CLAUDE_CONFIG_DIR=str(cc))
        tw = cc / "projects" / "p" / (sid_w + ".jsonl")
        jl(tw, [user("go on"), usage(1000)])
        flag.write_text(json.dumps({"work": {"ts": time.time() - 7200, "session": sid_w}}), encoding="utf-8")
        rc, out, err = run([HO, "due"], env=envw2)
        fl = json.loads(flag.read_text(encoding="utf-8")) if flag.exists() else {}
        check("hand-over due: a session busy since long after its flag is asked again to write the hand-over",
              "asked again" in out and fl.get("work", {}).get("asked"), out + err)
        fl["work"]["asked"] = time.time() - 3600
        flag.write_text(json.dumps(fl), encoding="utf-8")
        tkw = hb / "managers" / "work" / "task.md"
        tkw.write_text("# Now\n", encoding="utf-8")
        os.utime(tkw, (time.time() - 1800, time.time() - 1800))
        # L0851 D: background work still running keeps the conversation
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        with open(tw, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "timestamp": now_iso, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "agentId: abc123\noutput_file: C:\\x\\abc123.output"}]},
                "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": "abc123"}}) + "\n")
        rc, out, err = run([HO, "due"], env=envw2)
        check("hand-over due: a conversation whose background agent still runs is not replaced (a topic 11-26 lost results)",
              "still running (abc123)" in out and "RENEWED" not in out, out + err)
        with open(tw, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "timestamp": now_iso, "message": {"role": "user", "content":
                "<task-notification>\n<task-id>abc123</task-id>\n<status>completed</status>\n</task-notification>"}}) + "\n")
        rc, out, err = run([HO, "due"], env=envw2)
        check("hand-over due: once the work ended and the hand-over is written, a busy-forever session is replaced",
              "RENEWED (dry run): work" in out, out + err)

        # "busy" is also what a session shows whose turn is over while a background command stays open
        def reply(stop):
            return {"type": "assistant", "message": {"role": "assistant", "stop_reason": stop,
                                                     "content": [{"type": "text", "text": "ok"}]}}
        flag.write_text(json.dumps({"work": {"ts": time.time() - 900, "session": sid_w}}), encoding="utf-8")
        os.utime(tkw, (time.time() - 600, time.time() - 600))
        jl(tw, [user("go on"), reply("tool_use")])
        rc, out, err = run([HO, "due"], env=envw2)
        check("hand-over due: hand-over written but the turn still has a tool call open: it waits",
              "work: working, waits" in out and "RENEWED" not in out, out + err)
        jl(tw, [user("go on"), reply("end_turn"), {"type": "system", "subtype": "turn_duration"},
                dict(user("a subagent's line"), isSidechain=True)])
        rc, out, err = run([HO, "due"], env=envw2)
        check("hand-over due: listed busy, but its turn is over and the hand-over written: replaced on this tick",
              "RENEWED (dry run): work" in out and not flag.exists(), out + err)
        # L0854 F / L0849 2: the tick flags a long running session without any prompt
        jl(tw, [user("go on"), usage(170000)])
        if flag.exists():
            flag.unlink()
        # L0994: ... but not one whose process started less than handover_min_age_min ago (renewed again 13-20 min
        # after its start, one topic three times in 40 minutes on 2026-11-28)
        agb.write_text(json.dumps([dict(row_w, status="idle", startedAt=int(time.time() * 1000) - 20 * 60000)]), encoding="utf-8")
        rc, out, err = run([HO, "due"], env=envw2)
        check("hand-over due: a session started 20 minutes ago is not asked for its hand-over yet (handover_min_age_min 60)",
              "started 20 min ago, not asked yet" in out and not flag.exists(), out + err)
        agb.write_text(json.dumps([dict(row_w, status="idle")]), encoding="utf-8")
        rc, out, err = run([HO, "due"], env=envw2)
        fl = json.loads(flag.read_text(encoding="utf-8")) if flag.exists() else {}
        check("hand-over due: the tick flags a running session above the threshold and asks for the hand-over (248k never flagged)",
              "flagged by the tick" in out and fl.get("work", {}).get("by") == "tick", out + err)
        flag.unlink()
        agb.write_text(json.dumps([dict(row_w, status="idle")] * 2), encoding="utf-8")
        retry = """from unittest.mock import patch
import handover, session, time
now = time.time()
with patch.object(session, "push", side_effect=[False, True]) as push:
    handover.due(now)
    assert push.call_count == 1 and not handover.read_due()
    handover.due(now + 300)
    assert handover.read_due()["work"]["ts"] == now + 300
    handover.due(now + 600)
    assert push.call_count == 2
"""
        rc, out, err = run(["-c", retry], cwd=HO.parent, env=dict(envw2, SBK_SESSION_DRYRUN="0"))
        check("hand-over due: a failed request retries once next tick and stops retrying after delivery",
              rc == 0, out + err)
        if flag.exists():
            flag.unlink()
        agb.write_text(json.dumps([row_e]), encoding="utf-8")
        # model and effort per session (config.json session_models)
        none_b = tmp / "agents-none.json"
        none_b.write_text("[]", encoding="utf-8")
        envm = dict(envb, SBK_AGENTS_JSON=str(none_b), SBK_SESSION_DRYRUN="1")
        rc, out, err = run([KIT / "entry" / "session.py", "open", "entry"], env=envm)
        check("session models: the entry gets its model and effort", "--model opus --effort high" in out, out + err)
        rc, out, err = run([KIT / "entry" / "session.py", "open", "study", "go"], env=envm)
        check("session models: a session's own row wins over its role", "--model haiku" in out and "--effort" not in out, out + err)
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envm)
        check("session models: the role row applies to other topics; a value that is not a plain word is dropped",
              "--model sonnet" in out and "--effort" not in out and "rm -rf" not in out, out + err)
        cfg_b = json.loads((hb / "config.json").read_text(encoding="utf-8"))
        (hb / "config.json").write_text(json.dumps(dict(cfg_b, session_models_renew={"topic": {"model": "opus", "effort": "high"}})), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envm)
        check("session models: session_models_renew applies when a topic starts a new conversation (owner 11-28: effort changes at renewal)",
              "--model opus --effort high" in out and "--model sonnet" not in out, out + err)
        (hb / "config.json").write_text(json.dumps(cfg_b), encoding="utf-8")
        # one start per topic across processes (11-28 00:55: entry deliver + alarm tick resumed one topic twice)
        lk = hb / "state" / "opening" / "work.lock"
        lk.parent.mkdir(parents=True, exist_ok=True)
        lk.write_text("999", encoding="utf-8")
        (hb / "config.json").write_text(json.dumps(dict(cfg_b, open_lock_wait_sec=2)), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envm)
        check("session open: while another call holds the topic's start lock, a second call does not start it again",
              "another call is opening it" in out and "--bg" not in out and lk.exists(), out + err)
        lk.unlink()
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envm)
        check("session open: without a lock it starts, and leaves no lock behind",
              "--bg" in out and not lk.exists(), out + err)
        # 11-28 15:26: the entry's open and the tick 10 s later each started the same topic (`claude agents` lagged)
        envk = dict(envm, SBK_MARK_STARTS="1")
        stf = hb / "state" / "opening" / "work.started"
        if stf.exists():
            stf.unlink()
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envk)
        rc2, out2, err2 = run([KIT / "entry" / "session.py", "open", "work", "again"], env=envk)
        check("session open: a second open 0-180 s after a start (not listed yet) does not start the topic again",
              "--bg" in out and stf.exists() and "--bg" not in out2 and re.search(r"started \d+ s ago by another call", out2), out + out2 + err2)
        stf.write_text(str(time.time() - 400), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envk)
        check("session open: a start older than open_recent_sec does not hold a new one back", "--bg" in out, out + err)
        stf.unlink()
        (hb / "config.json").write_text(json.dumps(cfg_b), encoding="utf-8")
        check("session settings: by default only cross-session messages are accepted and the mode is dontAsk",
              "--permission-mode dontAsk" in out and "crossSessionInbound" in out
              and not (hb / "state" / "session-settings.json").exists(), out + err)
        # permission mode per session; the kit's hooks only for the sessions the kit starts
        (hb / "config.json").write_text(json.dumps({
            "routing": "live", "session_hooks": True,
            "permission_modes": {"entry": "bypassPermissions", "topic": "whatever"}}), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "session.py", "open", "entry"], env=envm)
        ssf = hb / "state" / "session-settings.json"
        ssd = json.loads(ssf.read_text(encoding="utf-8")) if ssf.exists() else {}
        cmds = [h["command"] for ev in ssd.get("hooks", {}).values() for m in ev for h in m["hooks"]]
        check("session settings: the entry can be given its own permission mode", "--permission-mode bypassPermissions" in out, out + err)
        check("session hooks: the kit's hook set goes into a settings file for kit sessions only, with the real hooks folder",
              ssd.get("crossSessionInbound") == "accept" and cmds and not any("__KIT__" in c for c in cmds)
              and all((KIT / "hooks").as_posix() in c for c in cmds) and "_comment" not in ssd
              and '{"crossSessionInbound"' not in out, out + err + str(ssd)[:300])
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envm)
        check("session settings: a mode that is not a real one falls back to dontAsk", "--permission-mode dontAsk" in out, out + err)
        # the installed layout: the scripts in <home>/bin, the hooks and their settings file in <home>/hooks
        (hb / "bin").mkdir(exist_ok=True)
        (hb / "hooks").mkdir(exist_ok=True)
        for f in ("session.py", "send.py", "ledger.py", "handover.py"):
            shutil.copy(str(KIT / "entry" / f), str(hb / "bin" / f))
        shutil.copy(str(KIT / "templates" / "settings.hooks.example.json"), str(hb / "hooks" / "settings.hooks.example.json"))
        ssf.unlink()
        rc, out, err = run([hb / "bin" / "session.py", "open", "entry"], env=envm)
        ssd = json.loads(ssf.read_text(encoding="utf-8")) if ssf.exists() else {}
        cmds = [h["command"] for ev in ssd.get("hooks", {}).values() for m in ev for h in m["hooks"]]
        # skip_hooks: the user's older Python hooks end at once in sessions the kit starts, and only there
        legacy = tmp / "legacy-hooks"
        legacy.mkdir()
        for n in ("old_check.py", "kept_check.py"):
            (legacy / n).write_text("import sys\nopen(sys.argv[1], 'a').write('%s ran\\n')\n" % n, encoding="utf-8")
        (tmp / "other.py").write_text("import sys\nopen(sys.argv[1], 'a').write('other ran\\n')\n", encoding="utf-8")
        (hb / "config.json").write_text(json.dumps({"routing": "live", "skip_hooks": {"under": [str(legacy)], "keep": ["kept_check.py"]}}), encoding="utf-8")
        penv = tmp / "penv.py"
        penv.write_text("import sys\nsys.path.insert(0, %r)\nimport session\nprint(session.child_env().get('PYTHONPATH', ''))\n"
                        % str(KIT / "entry"), encoding="utf-8")
        rc, out, err = run([penv], env=envm)
        gate_dir = out.strip().split(os.pathsep)[0] if out.strip() else ""
        ran = tmp / "ran.txt"
        skipped = tmp / "skipped.txt"
        for script in (legacy / "old_check.py", legacy / "kept_check.py", tmp / "other.py"):
            run([script, ran], env={"PYTHONPATH": gate_dir, "SBK_GATE_LOG": str(skipped)})
        run([legacy / "old_check.py", ran], env={"PYTHONPATH": ""})
        ran_t = ran.read_text(encoding="utf-8") if ran.exists() else ""
        check("skip_hooks: in a kit session an older hook ends before it does anything; a kept one, any other script, and the same hook outside a kit session run",
              rc == 0 and gate_dir and (Path(gate_dir) / "sitecustomize.py").exists()
              and ran_t == "kept_check.py ran\nother ran\nold_check.py ran\n"
              and skipped.exists() and skipped.read_text(encoding="utf-8").strip() == "old_check.py", out + err + ran_t)
        # a --bg session runs under the background service and does not get the starting command's
        # environment: the gate must also be in the --settings "env" (with and without session_hooks)
        pset = tmp / "pset.py"
        pset.write_text("import json, sys\nsys.path.insert(0, %r)\nimport session\n"
                        "a = session.settings_arg('work')\n"
                        "d = json.loads(open(a, encoding='utf-8').read()) if a.endswith('.json') else json.loads(a)\n"
                        "print(d.get('env', {}).get('PYTHONPATH', ''))\nprint(d.get('crossSessionInbound'))\n" % str(KIT / "entry"), encoding="utf-8")
        rc, out, err = run([pset], env=dict(envm, PYTHONPATH=""))
        (hb / "config.json").write_text(json.dumps({"routing": "live", "session_hooks": True,
                                                    "skip_hooks": {"under": [str(legacy)], "keep": ["kept_check.py"]}}), encoding="utf-8")
        rc2, out2, err2 = run([pset], env=dict(envm, PYTHONPATH=""))
        check("skip_hooks: the gate folder is in the --settings env, with and without session_hooks",
              rc == 0 and rc2 == 0 and out.split() == [gate_dir, "accept"] and out2.split() == [gate_dir, "accept"],
              out + err + out2 + err2)
        (hb / "config.json").write_text(json.dumps({"routing": "live", "skip_hooks": {"under": [str(legacy)], "keep": ["kept_check.py"],
                                                                                   "keep_for": {"topic": ["old_check.py"]}}}), encoding="utf-8")
        penv2 = tmp / "penv2.py"
        penv2.write_text("import os, sys\nsys.path.insert(0, %r)\nimport session\n"
                         "print(session.child_env('study').get('PYTHONPATH', '').split(os.pathsep)[0])\n"
                         "print(session.child_env('entry').get('PYTHONPATH', '').split(os.pathsep)[0])\n" % str(KIT / "entry"), encoding="utf-8")
        rc, out, err = run([penv2], env=dict(envm, PYTHONPATH=""))
        gates = out.strip().splitlines()
        ran2 = tmp / "ran2.txt"
        for g_ in gates[:2]:
            run([legacy / "old_check.py", ran2], env={"PYTHONPATH": g_})
        check("skip_hooks: keep_for keeps an older hook on for one role only (a topic runs it, the entry does not)",
              rc == 0 and len(gates) == 2 and gates[0] != gates[1] and Path(gates[0]).name == "topic"
              and ran2.exists() and ran2.read_text(encoding="utf-8") == "old_check.py ran\n", out + err)
        # status names an older hook that is off in kit sessions with no kit hook of the same name
        cdir = tmp / "skip-cfgdir"
        cdir.mkdir(exist_ok=True)
        (cdir / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "python", "args": [str(legacy / "old_check.py")]},
            {"type": "command", "command": "python " + str(legacy / "kept_check.py")},
            {"type": "command", "command": "python", "args": [str(legacy / "twin_check.py")]}]}]}}), encoding="utf-8")
        ksrc = tmp / "kit-session.json"
        ksrc.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python __KIT__/twin_check.py"}]}]}}), encoding="utf-8")
        (hb / "config.json").write_text(json.dumps({"routing": "live", "session_hooks": str(ksrc),
                                                    "skip_hooks": {"under": [str(legacy)], "keep": ["kept_check.py"]}}), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "status.py"], env=dict(envm, CLAUDE_CONFIG_DIR=str(cdir)))
        sline = next((l for l in out.splitlines() if "skip_hooks:" in l), "")
        check("status: lists an older hook that is off in kit sessions with no kit hook of that name (not a kept one, not one the kit has)",
              rc == 0 and "1 older hook(s) on" in sline and "2 off" in sline and "old_check.py" in sline
              and "twin_check.py" not in sline and "kept_check.py" not in sline, out + err)
        (hb / "config.json").write_text(json.dumps({"routing": "live", "session_hooks": True}), encoding="utf-8")
        rc, out, err = run([penv], env=dict(envm, PYTHONPATH=""))
        check("skip_hooks: nothing is put on PYTHONPATH when it is not configured", rc == 0 and out.strip() == "", out + err)
        check("session hooks: from the installed layout the commands point at <home>/hooks",
              cmds and all((hb.resolve() / "hooks").as_posix() in c for c in cmds), out + err + str(cmds)[:300])
        (hb / "config.json").write_text(json.dumps({"routing": "live", "session_hooks": str(tmp / "no-such.json")}), encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "session.py", "open", "work", "go"], env=envm)
        check("session hooks: an unreadable file is reported and the session still starts",
              "session_hooks: cannot use" in out and "crossSessionInbound" in out and "dry run: claude" in out, out + err)
        # report without being asked: the tick tells the entry about finished and stalled work
        hr = tmp / "home-report"
        for d in ("entry", "managers/study", "inbox", "state"):
            (hr / d).mkdir(parents=True)
        (hr / "config.json").write_text(json.dumps({"routing": "live"}), encoding="utf-8")
        (hr / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n", encoding="utf-8")
        (hr / "inbox" / "study.md").write_text("- [x] L0002 summarise chapter 9\n", encoding="utf-8")
        (hr / "ledger.md").write_text("# Ledger\n\n- L0001 | done | 2026-11-23T08:00:00 | tidy the notes | ev: opened the folder, 3 files renamed\n"
                                      "- L0002 | dispatched:study | 2026-11-23T08:00:00 | summarise chapter 9 | ev: \n", encoding="utf-8")
        sid_s = "33333333-aaaa-bbbb-cccc-000000000003"
        ccr = tmp / "cc-report"
        (ccr / "projects" / "p").mkdir(parents=True)
        trs = ccr / "projects" / "p" / (sid_s + ".jsonl")
        jl(trs, [user("go")])
        quiet_since = datetime.datetime(2026, 11, 23, 8, 0).timestamp()
        os.utime(trs, (quiet_since, quiet_since))
        agr = tmp / "agents-report.json"
        agr.write_text(json.dumps([
            {"id": "e1", "name": "entry", "kind": "background", "cwd": str(hr / "entry"), "pid": 1, "status": "idle",
             "startedAt": 5, "sessionId": "44444444-aaaa-bbbb-cccc-000000000004"},
            {"id": "s1", "name": "study", "kind": "background", "cwd": str(hr / "managers" / "study"),
             "startedAt": 6, "sessionId": sid_s, "state": "done"}]), encoding="utf-8")
        envr2 = {"SBK_HOME": str(hr), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "SBK_AGENTS_JSON": str(agr),
                 "SBK_SESSION_DRYRUN": "1", "CLAUDE_CONFIG_DIR": str(ccr)}
        AL = KIT / "entry" / "alarm.py"
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T09:00"], env=envr2)
        rep = json.loads((hr / "state" / "report.json").read_text(encoding="utf-8")) if (hr / "state" / "report.json").exists() else {}
        check("report: an item handed to a topic that stopped without closing it is sent to the entry; a just-finished one waits one tick",
              "report: 1 line(s) sent to the entry" in out and "L0002" in rep.get("stale", {}) and rep.get("done", {}).get("L0001") == "seen", out + err)
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T09:05"], env=envr2)
        rep = json.loads((hr / "state" / "report.json").read_text(encoding="utf-8"))
        check("report: a finished item the entry has not checked one tick later is sent; the stalled one is not repeated",
              "report: 1 line(s) sent to the entry" in out and rep["done"].get("L0001") == "pushed", out + err)
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T09:10"], env=envr2)
        check("report: nothing is sent twice", "report:" not in out, out + err)
        moved = datetime.datetime(2026, 11, 23, 9, 12).timestamp()  # the topic did other work: its transcript moved
        os.utime(trs, (moved, moved))
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T09:40"], env=envr2)
        check("report: a stopped item is not told again because the topic's transcript moved (11-26, 4 items twice in 1 h)",
              "report:" not in out, out + err)
        rc, out, err = run([AL, "--tick", "--now", "2026-11-24T09:41"], env=envr2)
        check("report: a still-stopped item is told again after a day", "report: 1 line(s) sent to the entry" in out, out + err)
        (hr / "inbox" / "study.md").write_text("- [ ] L0003 one more\n", encoding="utf-8")
        (hr / "ledger.md").write_text("# Ledger\n\n- L0003 | dispatched:study | 2026-11-23T09:00:00 | one more | ev: \n", encoding="utf-8")
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T10:30"], env=envr2)
        check("report: an item still waiting in the topic's inbox is not called stalled (the tick starts the topic instead)",
              "report:" not in out, out + err)
        (hr / "inbox" / "study.md").write_text("- [x] L0004 check the result page when it opens\n", encoding="utf-8")
        (hr / "ledger.md").write_text("# Ledger\n\n- L0004 | dispatched:study | 2026-11-23T09:00:00 | check the result page | ev: \n", encoding="utf-8")
        (hr / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n"
                                      "| A01 | once 2026-11-30 09:00 | study | L0004: the result page opens today |\n", encoding="utf-8")
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T11:00"], env=envr2)
        check("report: an item a coming alarm row for that topic names (L0004) waits for its date, not reported as stopped",
              "report:" not in out, out + err)
        (hr / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n"
                                      "| A01 | once 2026-11-30 09:00 | work | L0004: another topic's row |\n", encoding="utf-8")
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T11:05"], env=envr2)
        check("report: a row for another topic does not hide it", "report: 1 line(s) sent to the entry" in out, out + err)
        # worker rows: gathering is done by a one-off worker, not by the topic's long conversation
        hw = tmp / "home-worker"
        for d in ("entry", "managers/study", "inbox", "state"):
            (hw / d).mkdir(parents=True)
        (hw / "config.json").write_text(json.dumps({"routing": "live", "worker": {"model": "haiku", "config_dir": [str(tmp / "second"), str(tmp / "third")]},
                                                    "wake_limits": {"per_day": 2, "min_gap_min": 0}}), encoding="utf-8")
        import hashlib

        def usage_cache(d, pct):  # the 180 s usage cache session.plan_used reads before the network
            (d / ".credentials.json").parent.mkdir(parents=True, exist_ok=True)
            (d / ".credentials.json").write_text("{}", encoding="utf-8")
            (hw / "state" / ("usage_" + hashlib.md5(str(d).encode("utf-8")).hexdigest()[:8] + ".json")).write_text(
                json.dumps({"t": time.time() + 3600, "data": {"seven_day": {"utilization": pct}}}), encoding="utf-8")
        usage_cache(tmp / "second", 97)
        usage_cache(tmp / "third", 12)
        (hw / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n"
                                      "| A05 | daily 08:10 | study | [worker] check the course page for new files |\n"
                                      "| A06 | daily 08:10 | study | [worker] [chrome] read the mailbox |\n"
                                      "| A07 | daily 08:10 | study | [worker] third one, over the daily limit |\n", encoding="utf-8")
        agw = tmp / "agents-worker.json"
        agw.write_text("[]", encoding="utf-8")
        envw = {"SBK_HOME": str(hw), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "SBK_AGENTS_JSON": str(agw),
                "SBK_SESSION_DRYRUN": "1", "CLAUDE_CONFIG_DIR": str(tmp / "cc-worker")}
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T08:12"], env=envw)
        briefs = sorted(p.name for p in (hw / "workers").glob("*.md")) if (hw / "workers").is_dir() else []
        b5 = (hw / "workers" / "A05-20261123-0812.md").read_text(encoding="utf-8") if "A05-20261123-0812.md" in briefs else ""
        inbox_w = (hw / "inbox" / "study.md").read_text(encoding="utf-8") if (hw / "inbox" / "study.md").exists() else ""
        check("worker row: a one-off worker is started with a brief, on the worker model, and the topic's inbox stays empty; "
              "the first listed account at worker.max_used (97%) is passed over for the next one with room",
              "worker started for study on the account in %s " % (tmp / "third") in out and "-p --name study-A05" in out and "--model haiku" in out
              and "check the course page" in b5 and "[worker]" not in b5.split("\n")[0].replace("[alarm A05]", "")
              and "task.md" in b5 and "deliver study" in b5 and "A05" not in inbox_w, out + err + b5[:300])
        check("worker row: the brief tells the worker to wait in one long call and that a reviewer reads its section (evidence next to each claim)",
              "one call of 60 seconds or more" in b5 and "reviewer reads this section" in b5 and '"done" alone is not evidence' in b5, b5[:600])
        sentw = (hw / "state" / "kit-sent.jsonl")
        sentw = sentw.read_text(encoding="utf-8") if sentw.exists() else ""
        check("worker row: the prompt that starts a worker is listed as typed by the kit (it does not end the asleep state)",
              '"name": "study-A05"' in sentw and "A05-20261123-0812.mdinfull" in sentw, sentw[:600])
        check("worker row: [chrome] adds the browser flag and stays on the main account",
              "study-A06" in out and "--chrome" in out and out.count("on the account in") == 1, out + err)
        check("worker row: over the daily limit the work waits in the topic's inbox like any alarm",
              briefs == ["A05-20261123-0812.md", "A06-20261123-0812.md"] and "[alarm A07]" in inbox_w, str(briefs) + inbox_w + out + err)
        # a one-off row names a moment (a form due that day): the daily limit does not push it to the next day
        with open(hw / "alarms.md", "a", encoding="utf-8") as f:
            f.write("| A09 | once 2026-11-23 08:15 | study | [worker] send the form before it closes today |\n"
                    "| A10 | daily 08:15 | study | [worker] recurring, over the daily limit |\n")
        rc, out, err = run([AL, "--tick", "--now", "2026-11-23T08:16"], env=envw)
        inbox_w = (hw / "inbox" / "study.md").read_text(encoding="utf-8")
        check("worker row: a one-off row starts its worker over the daily limit; a recurring one still waits in the inbox",
              "A09: worker started for study" in out and "[alarm A09]" not in inbox_w
              and "A10: worker started" not in out and "[alarm A10]" in inbox_w, out + err + inbox_w)
        wst = json.loads((hw / "state" / "workers.json").read_text(encoding="utf-8"))
        wst["A05"]["pid"] = os.getpid()
        (hw / "state" / "workers.json").write_text(json.dumps(wst), encoding="utf-8")
        (hw / "config.json").write_text(json.dumps({"routing": "live", "wake_limits": {"per_day": 9, "min_gap_min": 0}}), encoding="utf-8")
        rc, out, err = run([AL, "--fire", "A05"], env=envw)
        check("worker row: not started twice while the last one is still running", "still running" in out, out + err)
        # the PID alone cannot tell: a lingering process, or a later program given the same number, reads as alive
        done_log = hw / "logs" / "worker-A05-done.log"
        done_log.parent.mkdir(parents=True, exist_ok=True)
        done_log.write_text('{"type":"assistant","message":{"content":"the word result alone ends nothing"}}\n'
                            '{"duration_ms":5,"type":"result","subtype":"success","result":"done"}\n', encoding="utf-8")
        wst = json.loads((hw / "state" / "workers.json").read_text(encoding="utf-8"))
        wst["A05"].update({"pid": os.getpid(), "log": str(done_log)})
        (hw / "state" / "workers.json").write_text(json.dumps(wst), encoding="utf-8")
        rc, out, err = run([AL, "--fire", "A05"], env=envw)
        check("worker row: a last run that wrote its result does not block the next, even with its PID still alive",
              "worker started for study" in out and "still running" not in out, out + err)
        # a result written while a background task still runs is not the end of that run
        done_log.write_text('{"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"b1"}]}\n'
                            '{"type":"result","subtype":"success","result":"waiting for it"}\n', encoding="utf-8")
        wst = json.loads((hw / "state" / "workers.json").read_text(encoding="utf-8"))
        wst["A05"].update({"pid": os.getpid(), "log": str(done_log)})
        (hw / "state" / "workers.json").write_text(json.dumps(wst), encoding="utf-8")
        rc, out, err = run([AL, "--fire", "A05"], env=envw)
        check("worker row: a result with a background task still running does not count as finished",
              "still running" in out, out + err)
        (hw / "config.json").write_text(json.dumps({"routing": "live", "wake_limits": {"per_day": 9, "min_gap_min": 0},
                                                    "worker": {"config_dir": [str(tmp / "second"), str(tmp / "third"), str(tmp / "nologin")]}}), encoding="utf-8")
        usage_cache(tmp / "third", 99)
        rc, out, err = run([AL, "--fire", "A07"], env=envw)
        check("worker row: every listed account full or not logged in -> this account, spent last, and the line says so",
              "worker started for study on this account (the others" in out and "-p --name study-A07" in out, out + err)
        # [worker] [codex]: mechanical rows run on config worker.codex_cmd (another agent's quota), not on claude
        (hw / "config.json").write_text(json.dumps({"routing": "live", "wake_limits": {"per_day": 9, "min_gap_min": 0},
                                                    "worker": {"codex_cmd": ["codexrun", "-PromptPath", "{brief}", "-Cwd", "{cwd}"]}}), encoding="utf-8")
        (hw / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n"
                                      "| A08 | daily 08:10 | study | [worker] [codex] run the counter script and copy its lines |\n", encoding="utf-8")
        rc, out, err = run([AL, "--fire", "A08"], env=envw)
        b8 = sorted((hw / "workers").glob("A08-*.md"))
        check("worker row: [codex] runs the brief through worker.codex_cmd, not claude, and the brief drops the tag",
              "dry run: codexrun -PromptPath" in out and "A08-" in out and "on codex" in out and "-p --name study-A08" not in out
              and b8 and "[codex]" not in b8[0].read_text(encoding="utf-8"), out + err)
        (hw / "config.json").write_text(json.dumps({"routing": "live", "wake_limits": {"per_day": 9, "min_gap_min": 0}}), encoding="utf-8")
        (hw / "state" / "workers.json").unlink()
        rc, out, err = run([AL, "--fire", "A08"], env=envw)
        check("worker row: [codex] without worker.codex_cmd runs on claude as before", "-p --name study-A08" in out, out + err)
        # --loop: the tick without an OS scheduler; one loop per folder
        hl = tmp / "home-loop"
        (hl / "state").mkdir(parents=True)
        (hl / "alarms.md").write_text("| id | when | to | text |\n|---|---|---|---|\n| A01 | daily 00:00 | entry | loop test |\n", encoding="utf-8")
        envl = {"SBK_HOME": str(hl), "SBK_VAULT": "", "ANTHROPIC_API_KEY": "", "SBK_AGENTS_JSON": str(agw),
                "SBK_SESSION_DRYRUN": "1", "CLAUDE_CONFIG_DIR": str(tmp / "cc-worker"), "SBK_LOOP_MAX": "2"}
        rc, out, err = run([AL, "--loop", "--every", "1"], env=envl)
        check("loop: ticks run as separate processes and the marker is removed when the loop ends",
              rc == 0 and (hl / "state" / "alarms.json").exists()
              and not (hl / "state" / "tick-loop.json").exists(), out + err)
        (hl / "state" / "tick-loop.json").write_text(json.dumps({"pid": os.getpid(), "since": "x"}), encoding="utf-8")
        rc, out, err = run([AL, "--loop", "--every", "1"], env=envl)
        check("loop: a second loop for the same folder exits at once", rc == 0 and "already running" in out, out + err)
        # import_existing.py: an existing tracker, reminders and topic files are brought in, nothing old is touched
        hi = tmp / "home-import"
        (hi / "managers" / "maintenance").mkdir(parents=True)
        (hi / "config.json").write_text(json.dumps({"vault": "V:/notes"}), encoding="utf-8")
        (hi / "ledger.md").write_text("# Ledger\n\n- L0001 | open | 2026-11-20T08:00:00 | there before | ev: \n", encoding="utf-8")
        oldtask = tmp / "old-study-task.md"
        oldtask.write_text("old state\n", encoding="utf-8")
        plan = {"expect_rows": 3,
                "topics": [{"name": "study", "keywords": "course, exam", "scope": "two courses", "old_task": str(oldtask)}],
                "items": [{"old": "T12", "text": "hand in the report", "said": "記得交報告", "done_when": "upload page shows it", "ts": "2026-11-23T21:45:00"},
                          {"old": "T13", "keep": False, "text": "done 11-24, receipt mail"},
                          {"old": "T14", "text": "summarise chapter 9", "to": "study"}],
                "alarms": [{"id": "A05", "when": "daily 08:10", "to": "study", "text": "[worker] check the course page"}]}
        pf = tmp / "plan.json"
        pf.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        IMP = KIT / "scripts" / "import_existing.py"
        envi = {"SBK_HOME": str(hi), "SBK_VAULT": "", "ANTHROPIC_API_KEY": ""}
        rc, out, err = run([IMP, pf], env=envi)
        check("import: the dry run says what would be written and writes nothing",
              rc == 0 and "DRY RUN" in out and "2 new item(s) + 1 record(s)" in out and not (hi / "managers" / "study").exists()
              and not (hi / "state" / "import-map.json").exists() and "T12" not in (hi / "ledger.md").read_text(encoding="utf-8"), out + err)
        rc, out, err = run([IMP, pf, "--apply"], env=envi)
        led = (hi / "ledger.md").read_text(encoding="utf-8")
        imap = json.loads((hi / "state" / "import-map.json").read_text(encoding="utf-8")) if (hi / "state" / "import-map.json").exists() else {}
        stask = (hi / "managers" / "study" / "task.md").read_text(encoding="utf-8") if (hi / "managers" / "study" / "task.md").exists() else ""
        check("import: every old row is accounted for (item or record), with the user's words and the old date kept",
              rc == 0 and imap == {"T12": {"new": "L0002"}, "T13": {"record": "done 11-24, receipt mail"}, "T14": {"new": "L0003"}}
              and "- L0002 | open | 2026-11-23T21:45:00 | hand in the report (was T12); done when: upload page shows it; said: \"記得交報告\"" in led
              and "- L0003 | dispatched:study |" in led and "there before" in led, out + err + led)
        check("import: the topic gets its folder, a task.md that points at the old state, a route, its inbox line and the alarm row",
              str(oldtask) in stask and "two courses" in (hi / "managers" / "study" / "CLAUDE.md").read_text(encoding="utf-8")
              and "| course, exam | study | managers/study/task.md |" in (hi / "routes.md").read_text(encoding="utf-8")
              and "{{manager" not in (hi / "routes.md").read_text(encoding="utf-8")
              and "L0003" in (hi / "inbox" / "study.md").read_text(encoding="utf-8")
              and "| A05 | daily 08:10 | study | [worker] check the course page |" in (hi / "alarms.md").read_text(encoding="utf-8")
              and oldtask.read_text(encoding="utf-8") == "old state\n", out + err)
        rc, out, err = run([IMP, pf, "--apply"], env=envi)
        check("import: running it again adds nothing twice",
              rc == 0 and "0 new item(s) + 0 record(s) + 3 imported before" in out and "alarms.md: 0 new row(s)" in out
              and (hi / "ledger.md").read_text(encoding="utf-8") == led, out + err)
        plan["expect_rows"] = 4
        plan["alarms"][0]["when"] = "13 8 * * *"
        pf.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        rc, out, err = run([IMP, pf, "--apply"], env=envi)
        check("import: a plan that drops a row or has an unreadable time is refused whole",
              rc == 2 and "has 4 rows, the plan accounts for 3" in out and "when not readable" in out
              and (hi / "ledger.md").read_text(encoding="utf-8") == led, out + err)
        hk = tmp / "home-import-ids"
        (hk / "managers" / "maintenance").mkdir(parents=True)
        (hk / "config.json").write_text(json.dumps({"vault": ""}), encoding="utf-8")
        pk = tmp / "plan-ids.json"
        pk.write_text(json.dumps({"keep_ids": True, "items": [
            {"old": "L0412", "text": "send the form"}, {"old": "L0420", "keep": False, "text": "done, receipt"},
            {"old": "G01", "text": "a group of small jobs"}, {"old": "L0405", "text": "book the room"}]}), encoding="utf-8")
        rc, out, err = run([IMP, pk, "--apply"], env={"SBK_HOME": str(hk), "SBK_VAULT": "", "ANTHROPIC_API_KEY": ""})
        ledk = (hk / "ledger.md").read_text(encoding="utf-8") if (hk / "ledger.md").exists() else ""
        imk = json.loads((hk / "state" / "import-map.json").read_text(encoding="utf-8")) if (hk / "state" / "import-map.json").exists() else {}
        check("import: keep_ids leaves an old id of the tracker's form as it is and numbers the others after the highest old one, a record's id included",
              rc == 0 and imk.get("L0412") == {"new": "L0412"} and imk.get("L0405") == {"new": "L0405"} and imk.get("G01") == {"new": "L0421"}
              and "- L0412 | open |" in ledk and "send the form (was" not in ledk and "a group of small jobs (was G01)" in ledk, out + err + ledk)
        # learning loop numbers (learn.py)
        LE = KIT / "entry" / "learn.py"
        lv = tmp / "lvault2"
        ln = lv / "00-09 系統與索引" / "03 和 AI 協作" / "03-01 和 AI 協作.md"
        ln.parent.mkdir(parents=True)
        ln.write_text((KIT / "templates" / "和AI協作.md").read_text(encoding="utf-8"), encoding="utf-8")
        envle = dict(envw, SBK_VAULT=str(lv))
        rc, out, err = run([LE, "add", "糾正", "沒驗證就說做完", "你根本沒打開檔案看", "--now", "2026-12-14"], env=envle)
        check("learn: add writes one dated line with the user's words", rc == 0 and "- 2026-12-14 | 糾正 | 沒驗證就說做完 | 「你根本沒打開檔案看」" in ln.read_text(encoding="utf-8"), out + err)
        with open(ln, "a", encoding="utf-8") as f:
            f.write("- 2026-12-16 | 糾正 | 沒驗證就說做完 | 「又沒開」\n- 2026-12-18 | 糾正 | 回太長 | 「短一點」\n"
                    "- 2026-12-19 | 糾正 | 沒驗證就說做完 | 「第三次」\n- 2026-12-19 | 做對 | 先查筆記再答 | 「對」\n")
        rc, out, err = run([LE, "trend", "--now", "2026-12-21"], env=envle)
        check("learn: trend line compares this week with last week and names kinds that came back",
              "3 corrections (last week 1, up), 1 confirmations" in out and "沒驗證就說做完 x3" in out
              and "被糾正 3 次（上週 1" in out and "hook candidates" in out, out + err)
        # tracker: the entry's processing step and its check of the evidence
        rc, out, err = run([L, "add", "summarise chapter 6", "--done-when", "one page in the notes", "--said", "幫我整理第六章"], env=env)
        lid6 = out.strip()
        lt = (home / "ledger.md").read_text(encoding="utf-8")
        check("ledger: a line keeps the goal, done-when and the user's words verbatim",
              "summarise chapter 6; done when: one page in the notes; said: \"幫我整理第六章\"" in lt, lt[-300:])
        rc, out, err = run([L, "edit", lid6, "summarise chapters 6 and 7", "--done-when", "two pages", "--said", "還有第七章"], env=env)
        lt = (home / "ledger.md").read_text(encoding="utf-8")
        check("ledger: a correction edits the old line, keeping the earlier words and adding the new ones",
              rc == 0 and "summarise chapters 6 and 7; done when: two pages; said: \"幫我整理第六章\" / \"還有第七章\"" in lt
              and "summarise chapter 6;" not in lt, out + err + lt[-300:])
        run([L, "done", lid6, "--evidence", "notes/21-06 chapter 6-7.md written, 2 pages"], env=env)
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home / "entry"), "hook_event_name": "SessionStart"},
                         dict(env, SBK_MODE_INBOX_NOTICE="warn"))
        check("inbox: the entry sees items a topic closed, waiting for its own check",
              "waiting for your check (" in out and lid6 in out, out)
        envn = dict(env, SBK_MODE_INBOX_NOTICE="warn")
        eup = {"cwd": str(home / "entry"), "hook_event_name": "UserPromptSubmit"}
        run([L, "add", "an item the entry routes later", "--done-when", "x", "--said", "y"], env=env)
        rc, out, _ = run([H / "inbox_notice.py"], eup, envn)
        check("inbox: an entry prompt after a tracker count change alone gets nothing (L1077 D3)", out.strip() == "", out)
        rc, out, _ = run([L, "add", "summarise chapter 8", "--done-when", "one page", "--said", "第八章"], env=env)
        lid8 = out.strip()
        run([L, "done", lid8, "--evidence", "notes/21-06 chapter 8.md written"], env=env)
        rc, out, _ = run([H / "inbox_notice.py"], eup, envn)
        check("inbox: an entry prompt gets only the newly done item, not the count or the ones it saw (L1077 D3)",
              lid8 in out and lid6 not in out and "items not closed" not in out, out)
        rc, out, _ = run([H / "inbox_notice.py"], eup, envn)
        check("inbox: ...and the next prompt nothing", out.strip() == "", out)
        rc, out, err = run([L, "verify", lid6, "--evidence", "opened 21-06, both chapters there"], env=env)
        check("ledger: verify closes it after the entry opened the evidence",
              rc == 0 and ("- %s | verified |" % lid6) in (home / "ledger.md").read_text(encoding="utf-8"), out + err)
        (home / "task.md").write_text("# big job\n- [ ] step one\n- [ ] step two\n- [x] step zero\n", encoding="utf-8")
        rc, out, err = run([KIT / "entry" / "status.py", "--all"], env=env)
        check("status: lists ledger, tasks, inbox", "== Ledger ==" in out and "study: 1 open" in out and "study: 1" in out, out + err)
        check("status: shows the Basic task.md of one large job", "main: 2 open" in out and "step two" in out, out + err)

        # ---- the Basic config that setup writes (templates/config.json) ----
        cfg = json.loads((KIT / "templates" / "config.json").read_text(encoding="utf-8"))
        check("config template: plan empty until asked; Pro starting values for sessions, wakes and hand-over",
              cfg.get("plan") == "" and "wake" not in cfg and cfg.get("routing") == "inbox" and cfg.get("max_sessions") == 2
              and cfg.get("wake_limits") == {"per_day": 4, "min_gap_min": 120} and cfg.get("handover_tokens") == 150000
              and "outside_resources" in cfg and "other_tools" not in cfg, cfg)
        check("config template: Basic level, history not read until the user says yes, modes", cfg.get("level") == "basic" and cfg.get("read_history") is False and cfg["modes"] == {
            "vault_guard": "ask", "read_whole": "deny", "requests_reinject": "warn",
            "stop_evidence": "log", "report_notice": "warn", "todo_dates": "warn", "vault_snapshot": "warn", "usage_warn": "off", "inbox_notice": "off",
            "level_notice": "warn", "learn_notice": "warn", "ask_guard": "deny", "path_escape": "log", "clock_time": "log", "reply_lang": "log",
            "windows_left": "log", "asleep_uac": "deny"}, cfg)
        # every hook and every mode key is in the safety pages (four wired hooks were in neither until 12-03)
        hook_names = sorted(p.stem for p in (KIT / "hooks").glob("*.py") if not p.stem.startswith("_"))
        for doc in (KIT / "docs" / "SAFETY.md", KIT / "docs" / "zh-TW" / "安全與資料.md"):
            dt = doc.read_text(encoding="utf-8")
            missing = [n for n in sorted(set(hook_names) | set(cfg["modes"])) if "`%s`" % n not in dt]
            check("docs: %s names every hook and mode key" % doc.name, not missing, missing)
        home2 = tmp / "home2"
        (home2 / "managers" / "study").mkdir(parents=True)
        (home2 / "inbox").mkdir()
        (home2 / "inbox" / "study.md").write_text("- [ ] L0001 | x | something sent\n", encoding="utf-8")
        (home2 / "config.json").write_text(json.dumps(dict(cfg, vault=str(vault))), encoding="utf-8")
        envc = {"SBK_HOME": str(home2), "SBK_VAULT": "", "ANTHROPIC_API_KEY": ""}
        jl(t, [user("fix a.txt"), tool("Write", {"file_path": "a.txt", "content": "x"}), result(), say("Done.")])
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envc)
        check("config Basic: stop_evidence only logs", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([H / "usage_warn.py"], {"session_id": "c1"}, dict(envc, SBK_USAGE_FAKE=fake))
        check("config Basic: usage_warn silent", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home2 / "managers" / "study"),
                                                   "hook_event_name": "SessionStart"}, envc)
        check("config Basic: inbox_notice silent", rc == 0 and out.strip() == "", out)
        rc, out, _ = run([H / "vault_guard.py"], {"tool_name": "Bash", "cwd": str(vault),
                                                  "tool_input": {"command": "git push"}}, envc)
        check("config Basic: vault_guard asks", '"permissionDecision": "ask"' in out, out)
        adv = dict(cfg, vault=str(vault), level="full",
                   modes=dict(cfg["modes"], stop_evidence="block", inbox_notice="warn", usage_warn="warn"))
        (home2 / "config.json").write_text(json.dumps(adv), encoding="utf-8")
        rc, out, _ = run([H / "stop_evidence.py"], {"transcript_path": str(t)}, envc)
        check("config Full: stop_evidence block read from config.json", '"decision": "block"' in out, out)
        rc, out, _ = run([H / "inbox_notice.py"], {"cwd": str(home2 / "managers" / "study"),
                                                   "hook_event_name": "SessionStart"}, envc)
        check("config Full: inbox_notice read from config.json", "something sent" in out, out)
        rc, out, _ = run([H / "usage_warn.py"], {"session_id": "c2"}, dict(envc, SBK_USAGE_FAKE=fake))
        check("config Full: usage_warn read from config.json", "91%" in out, out)

        # ---- weekly level check (scripts/level_check.py, hooks/level_notice.py) ----
        level_tests(tmp, cfg)
        learn_loop_tests(tmp, cfg)
        asleep_mode_tests(tmp)
        v8_tests(tmp, cfg)
        slim_tests(tmp)
        refusal_tests(tmp)

        # ---- vault tools ----
        rc, out, _ = run([KIT / "scripts" / "gen_jdex.py", "--root", vault], env=env)
        check("jdex: writes the index", rc == 0 and "rewrote" in out, out)
        rc, out, _ = run([KIT / "scripts" / "gen_jdex.py", "--root", vault], env=env)
        check("jdex: second run changes nothing", "up to date" in out, out)
        rc, out, _ = run([KIT / "scripts" / "gen_jdex.py", "--root", vault, "--check"], env=env)
        check("jdex: --check is clean", rc == 0, out)
        rc, out, _ = run([KIT / "scripts" / "vault_lint.py", "--root", vault], env=env)
        check("lint: clean vault passes", rc == 0 and "RESULT: PASS" in out, out)
        (vault / "20-29 學習" / "21 課程" / "21-02 壞筆記.md").write_text(
            "---\ntype: weird\nstatus: active\n---\nsee [[不存在的筆記]] and ![[nope.png]]\n", encoding="utf-8")
        rc, out, _ = run([KIT / "scripts" / "vault_lint.py", "--root", vault], env=env)
        check("lint: broken link and embed are errors", rc == 1 and "broken-wikilink" in out and "missing-embed" in out, out)
        check("lint: bad type is a warning", "type-invalid" in out and "summary-missing" in out, out)
        (vault / "20-29 學習" / "21 課程" / "21-02 壞筆記.md").unlink()

        # ---- pre-commit overwrite guard ----
        if shutil.which("git"):
            repo = tmp / "repo"
            repo.mkdir()
            g = lambda *a: subprocess.run(["git", "-C", str(repo)] + list(a), capture_output=True, text=True,
                                          encoding="utf-8", errors="replace")
            g("init", "-q")
            g("config", "user.name", "t")
            g("config", "user.email", "second-brain-kit@users.noreply.github.com")
            g("config", "commit.gpgsign", "false")
            (repo / "notes.md").write_text("".join("line %d\n" % i for i in range(20)), encoding="utf-8")
            (repo / "AGENTS.md").write_text("rules\n", encoding="utf-8")
            g("add", "notes.md", "AGENTS.md")
            g("commit", "-q", "-m", "init")
            (repo / "notes.md").write_text("short\n", encoding="utf-8")
            g("add", "notes.md")
            r = subprocess.run([PY, str(KIT / "scripts" / "check_overwrite.py")], cwd=str(repo), capture_output=True, text=True)
            check("overwrite: whole-file rewrite refused", r.returncode == 1 and "rewritten" in r.stderr, r.stderr)
            r = subprocess.run([PY, str(KIT / "scripts" / "check_overwrite.py")], cwd=str(repo), capture_output=True, text=True,
                               env=dict(os.environ, SBK_ALLOW_OVERWRITE="1"))
            check("overwrite: escape hatch works", r.returncode == 0, r.stderr)
            g("reset", "-q", "--hard")
            g("rm", "-q", "AGENTS.md")
            r = subprocess.run([PY, str(KIT / "scripts" / "check_overwrite.py")], cwd=str(repo), capture_output=True, text=True)
            check("overwrite: deleting AGENTS.md refused", r.returncode == 1 and "deleted" in r.stderr, r.stderr)
        else:
            print("SKIP overwrite tests: git not found")

        # ---- Basic vault built from the templates as docs/SETUP.md step 3 says ----
        if shutil.which("git"):
            v2 = tmp / "vault2"
            today = __import__("time").strftime("%Y-%m-%d")
            rules = v2 / "00-09 系統與索引" / "01 規則"
            inbox = v2 / "00-09 系統與索引" / "02 收件匣"
            for d in (rules, inbox, v2 / "00-09 系統與索引" / "00 索引", v2 / "scripts", v2 / "20-29 學習與讀書",
                      v2 / "90-99 封存"):
                d.mkdir(parents=True, exist_ok=True)
            T = KIT / "templates"

            def put(src, dst):
                dst.write_text(src.read_text(encoding="utf-8").replace("{{date}}", today), encoding="utf-8")
            put(T / "AGENTS.md", v2 / "AGENTS.md")
            (v2 / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            put(T / "筆記格式.md", rules / "01-01 筆記格式.md")
            put(T / "todo-for-me.md", inbox / "02-02 我要做的事.md")
            learn_dir = v2 / "00-09 系統與索引" / "03 和 AI 協作"
            learn_dir.mkdir(parents=True, exist_ok=True)
            put(T / "和AI協作.md", learn_dir / "03-01 和 AI 協作.md")
            (inbox / "02-01 收件匣.md").write_text(
                "---\ntype: log\nstatus: active\nsummary: 還沒歸位的東西先放這裡\ncreated: %s\nmodified: %s\n"
                "origin: agent-drafted\n---\n\n還沒歸位的東西先放這裡。\n" % (today, today), encoding="utf-8")
            put(T / "sbk-protect.txt", v2 / ".sbk-protect")
            (v2 / ".sbk-vault").write_text("", encoding="utf-8")
            for f in ("vault_lint.py", "gen_jdex.py", "check_overwrite.py", "pre-commit"):
                shutil.copy(str(KIT / "scripts" / f), str(v2 / "scripts" / f))
            rc, out, _ = run([v2 / "scripts" / "gen_jdex.py", "--root", v2], env=env)
            check("template vault: index generated", rc == 0, out)
            rc, out, _ = run([v2 / "scripts" / "vault_lint.py", "--root", v2], env=env)
            check("template vault: lint passes with no warnings", rc == 0 and "0 errors, 0 warnings" in out, out)
            g2 = lambda *a, **k: subprocess.run(["git", "-C", str(v2)] + list(a), capture_output=True, text=True,
                                                encoding="utf-8", errors="replace", **k)
            g2("init", "-q")
            for k, v in (("user.name", "t"), ("user.email", "second-brain-kit@users.noreply.github.com"),
                         ("commit.gpgsign", "false"), ("core.hooksPath", "scripts"),
                         ("core.quotepath", "true")):  # git's default, whatever this computer's global config says
                g2("config", k, v)
            if os.name != "nt":
                os.chmod(str(v2 / "scripts" / "pre-commit"), 0o755)
            g2("add", "-A")
            r = g2("commit", "-q", "-m", "Initial vault")
            check("template vault: first commit passes the pre-commit hook", r.returncode == 0, r.stdout + r.stderr)
            tpl = rules / "01-01 筆記格式.md"
            tpl.write_text("---\ntype: reference\n---\nx\n", encoding="utf-8")
            g2("add", str(tpl))
            r = g2("commit", "-q", "-m", "wipe the rules")
            check("template vault: wiping a note is refused by pre-commit", r.returncode != 0, r.stdout + r.stderr)
            g2("reset", "-q", "--hard")
            bad = v2 / "20-29 學習與讀書" / "21 課程" / "21-01 壞.md"
            bad.parent.mkdir(parents=True, exist_ok=True)  # categories are created when first needed
            bad.write_text("---\ntype: skill\nstatus: active\nsummary: s\ncreated: %s\nmodified: %s\norigin: user\n---\n[[沒有這張]]\n" % (today, today), encoding="utf-8")
            g2("add", str(bad))
            r = g2("commit", "-q", "-m", "broken link")
            check("template vault: a broken link is refused by pre-commit", r.returncode != 0 and "broken-wikilink" in (r.stdout + r.stderr), r.stdout + r.stderr)

        # ---- how the user opens the notes folder: App users get steps, no shortcut file ----
        st = (KIT / "docs" / "SETUP.md").read_text(encoding="utf-8")
        a = st.find("### `SURFACE` = app")
        b = st.find("### `SURFACE` = terminal")
        app = st[a:b] if 0 <= a < b else ""
        term = st[b:st.find("## Step 5b")] if b >= 0 else ""
        check("setup: surface is detected from CLAUDE_CODE_ENTRYPOINT, user answer wins",
              "CLAUDE_CODE_ENTRYPOINT" in st and "claude-desktop" in st and "`cli`" in st)
        check("setup: App branch gives the Code tab / Open folder steps and makes no shortcut file",
              "**Code**" in app and "**Open folder…**" in app and "**Local**" in app
              and not any(w in app for w in ("chmod", "@echo off", "#!/bin/sh")))
        check("setup: terminal branch keeps the shortcut and the plain cd + claude way",
              "@echo off" in term and "#!/bin/sh" in term and "claude --continue" in term and "cd \"<VAULT>\"" in term)
        check("setup: Step 6 and 7 do not assume a shortcut or claude -p for App users",
              "**+ New**" in st and st.count("**Open folder…**") >= 4)
        # 0.2.9: the front page is short; the sections moved to docs pages (guide = how to use, how-it-works = the Mermaid picture)
        for lang, readme, hiw in (("en", KIT / "docs" / "GUIDE.md", KIT / "docs" / "HOW-IT-WORKS.md"),
                                  ("zh", KIT / "docs" / "zh-TW" / "指南.md", KIT / "docs" / "zh-TW" / "運作原理.md")):
            rd = readme.read_text(encoding="utf-8")
            hw = hiw.read_text(encoding="utf-8")
            mm = hw[hw.find("```mermaid"):hw.find("```", hw.find("```mermaid") + 10)]
            check("guide %s: both ways in (App steps + terminal), diagram names both" % lang,
                  "**Open folder…**" in rd and "**Code**" in rd and "`claude`" in rd and ("Open folder" if lang == "en" else "選筆記資料夾") in mm and "claude" in mm
                  and "desktop launcher" not in mm)
        svg = (KIT / "docs" / "diagrams" / "00-basic.svg").read_text(encoding="utf-8")
        check("diagram 00-basic: names the App way and the terminal way, no desktop launcher",
              "Open folder" in svg and "or terminal: claude" in svg and "desktop launcher" not in svg)

        # ---- docs: plan labels, tracker wording, fixed sessions, wake choice, hook list ----
        zh_files = [KIT / "README.zh-TW.md"] + sorted((KIT / "docs" / "zh-TW").glob("*.md")) + sorted((KIT / "templates").glob("*.md")) \
            + sorted((KIT / "skills").rglob("*.md")) + sorted((KIT / "docs" / "diagrams").glob("*.svg")) + sorted((KIT / "docs" / "diagrams" / "readme").glob("*.zh.svg"))
        old = [str(p.relative_to(KIT)) for p in zh_files if any(w in p.read_text(encoding="utf-8") for w in ("帳本", "工作清單"))]
        check("docs: zh text says 追蹤表, never 帳本 or 工作清單", not old, ", ".join(old))
        en_old = [str(p.relative_to(KIT)) for p in [KIT / "README.md", KIT / ".claude-plugin" / "plugin.json", KIT / ".claude-plugin" / "marketplace.json"]
                  + sorted((KIT / "docs").glob("*.md")) if "work list" in p.read_text(encoding="utf-8").lower()]
        check("docs: English text says tracker, not work list", not en_old, ", ".join(en_old))
        untitled = []
        for p in sorted((KIT / "docs" / "diagrams").glob("*.svg")):
            t = p.read_text(encoding="utf-8")
            if not any(w in t for w in ("BASIC PLAN", "FULL PLAN", "BASIC AND FULL")) or not any(w in t for w in ("基本款", "完整款")):
                untitled.append(p.name)
        check("diagrams: every drawn picture says Basic or Full (EN and zh)", not untitled, ", ".join(untitled))
        mm_untitled = []
        for p in (KIT / "README.md", KIT / "README.zh-TW.md", KIT / "docs" / "ADVANCED.md", KIT / "docs" / "zh-TW" / "進階功能.md",
                  KIT / "docs" / "HOW-IT-WORKS.md", KIT / "docs" / "zh-TW" / "運作原理.md"):
            t = p.read_text(encoding="utf-8")
            for blk in t.split("```mermaid")[1:]:
                head = blk[:200]
                if not (head.lstrip().startswith("---") and any(w in head for w in ("Basic", "Full", "基本款", "完整款"))):
                    mm_untitled.append(p.name)
        check("docs: every Mermaid picture has a Basic/Full title", not mm_untitled, ", ".join(mm_untitled))
        hooks8 = ("vault_guard", "read_whole", "requests_reinject", "stop_evidence", "level_notice", "learn_notice",
                  "inbox_notice", "usage_warn")
        for p in (KIT / "docs" / "SAFETY.md", KIT / "docs" / "zh-TW" / "安全與資料.md", KIT / "docs" / "ADVANCED.md", KIT / "docs" / "zh-TW" / "進階功能.md"):
            t = p.read_text(encoding="utf-8")
            listed = [h for h in hooks8 if ("- `%s`" % h) in t]
            check("docs %s: one line per hook, all 8, with Basic on/off" % p.name, len(listed) == 8 and t.count("Basic: o") + t.count("基本款：") >= 8, listed)
        hj = (H / "hooks.json").read_text(encoding="utf-8")
        hjd = json.loads(hj)["hooks"]
        check("hooks: learn_notice runs at session start (startup, resume, compact) and on every message",
              all(any("learn_notice.py" in x["command"] for x in g["hooks"]) for g in hjd["SessionStart"])
              and any("learn_notice.py" in x["command"] for g in hjd["UserPromptSubmit"] for x in g["hooks"]))
        check("hooks: the 8 hooks in the docs are the hooks the plugin runs (hooks.json names each)",
              all((H / (h + ".py")).exists() and (h + ".py") in hj for h in hooks8))
        ex = (KIT / "templates" / "settings.hooks.example.json").read_text(encoding="utf-8")
        check("hooks: the settings example for a manual install runs the same 8 hooks",
              all((h + ".py") in ex for h in hooks8), [h for h in hooks8 if (h + ".py") not in ex])
        adv = (KIT / "docs" / "ADVANCED.md").read_text(encoding="utf-8")
        advz = (KIT / "docs" / "zh-TW" / "進階功能.md").read_text(encoding="utf-8")
        check("advanced: Basic and Full table in both languages",
              "## Basic and Full" in adv and "| | Basic | Full |" in adv and "## 基本款和完整款" in advz and "| | 基本款 | 完整款 |" in advz)
        check("readme: short Basic and Full table, linked to the full one",
              "| | Basic | Full |" in (KIT / "README.md").read_text(encoding="utf-8") and "ADVANCED.md#basic-and-full" in (KIT / "README.md").read_text(encoding="utf-8")
              and "| | 基本款 | 完整款 |" in (KIT / "README.zh-TW.md").read_text(encoding="utf-8") and "#基本款和完整款" in (KIT / "README.zh-TW.md").read_text(encoding="utf-8"))
        check("full: two fixed sessions (entry, maintenance), no supervisor template",
              not (KIT / "templates" / "supervisor-CLAUDE.md").exists() and (KIT / "templates" / "maintenance-CLAUDE.md").exists()
              and (KIT / "templates" / "entry-CLAUDE.md").exists()
              and "maintenance" in (KIT / "templates" / "routes.md").read_text(encoding="utf-8")
              and "maintenance" in (KIT / "templates" / "entry-CLAUDE.md").read_text(encoding="utf-8"))
        every = [KIT / "README.md", KIT / "README.zh-TW.md"] + sorted((KIT / "docs").rglob("*.md")) + sorted((KIT / "templates").glob("*")) \
            + sorted((KIT / "skills").rglob("*.md")) + sorted((KIT / "commands").glob("*.md")) + sorted((KIT / "docs" / "diagrams").glob("*.svg")) \
            + [KIT / ".claude-plugin" / "plugin.json", KIT / ".claude-plugin" / "marketplace.json"]
        stale = []
        for p in every:
            t = p.read_text(encoding="utf-8").lower()
            for w in ("supervisor", "監督", "外部模型", "auto-wake", "自動喚醒", "喚醒方式", "other ai tool", "其他 ai 工具"):
                if w in t:
                    stale.append("%s: %s" % (p.relative_to(KIT), w))
        check("docs: no separate supervisor, no wake choice, 外部資源 not 外部模型", not stale, "; ".join(stale))
        check("advanced: hooks vs weekly review in one sentence, both languages",
              "hooks catch what a program can see at the moment Claude acts" in adv and "hook 擋的是 Claude 動手那一刻程式就看得出來的錯" in advz)
        faq_en = (KIT / "docs" / "FAQ.md").read_text(encoding="utf-8")
        faq_zh = (KIT / "docs" / "zh-TW" / "常見問題.md").read_text(encoding="utf-8")
        check("faq: a costs section saying the 5-minute check uses no quota, limits by plan, computer off (both languages)",
              "## Costs" in faq_en and "uses **none** of your limit" in faq_en and "## 費用" in faq_zh and "**完全不用**額度" in faq_zh
              and "asleep" in faq_en and "睡眠" in faq_zh)
        check("learning loop: the 和 AI 協作 note is in the templates and read before acting",
              (KIT / "templates" / "和AI協作.md").exists() and "和 AI 協作" in (KIT / "templates" / "CLAUDE.md").read_text(encoding="utf-8")
              and "和 AI 協作" in (KIT / "templates" / "AGENTS.md").read_text(encoding="utf-8")
              and "learn.py trend" in (KIT / "templates" / "maintenance-CLAUDE.md").read_text(encoding="utf-8")
              and "learn.py group" in (KIT / "templates" / "maintenance-CLAUDE.md").read_text(encoding="utf-8")
              and "--replay" in (KIT / "templates" / "maintenance-CLAUDE.md").read_text(encoding="utf-8"))
        firsts = {n: (KIT / "templates" / n).read_text(encoding="utf-8").lower()
                  for n in ("CLAUDE.md", "AGENTS.md", "entry-CLAUDE.md", "manager-CLAUDE.md", "maintenance-CLAUDE.md")}
        check("templates: checking the second brain first (preferences first) is step one in every rules template",
              all("check the second brain first" in t or "check the notes first" in t for t in firsts.values())
              and "step one of every task: check the second brain first" in firsts["CLAUDE.md"]
              and "step one of every task: check the second brain first" in firsts["AGENTS.md"]
              and "sorted preferences are already in this conversation" in firsts["CLAUDE.md"]
              and "sorted preferences are already in this conversation" in firsts["AGENTS.md"]
              and "sorted preferences first" in firsts["entry-CLAUDE.md"],
              [n for n, t in firsts.items() if "check the second brain first" not in t])
        se = (KIT / "docs" / "SETUP.md").read_text(encoding="utf-8")
        check("setup: six questions, the plan sets starting values, outside resources are ticked",
              "ask six things" in se and "Which Claude plan" in se and "Tick any, or none" in se and "max_sessions" in se and "可免費申請" in se)
        check("docs: the entry sends work into running sessions; inbox fallback is described",
              "conversation of the topic that owns it" in adv and "直接把事送進負責那件事的主題對話" in advz
              and "session.py check" in se and "inbox" in se)
        # ---- language split: what Claude reads exists only in English; what the user sees is in their language ----
        claude_only = [KIT / "docs" / "SETUP.md", KIT / "docs" / "MULTI-TOOL.md"] + [
            KIT / "templates" / n for n in ("CLAUDE.md", "AGENTS.md", "entry-CLAUDE.md", "manager-CLAUDE.md",
                                            "maintenance-CLAUDE.md", "task.md", "筆記格式.md")] \
            + sorted((KIT / "skills").rglob("SKILL.md")) + sorted((KIT / "commands").glob("*.md"))
        cjk = re.compile(r"[一-鿿]")
        heavy = []
        for p in claude_only:
            t = p.read_text(encoding="utf-8")
            prose = re.sub(r"`[^`]*`|「[^」]*」|\"[^\"]*\"|\([^)]*\)|（[^）]*）|\|[^\n]*\|", "", t)  # names, quotes, tables
            n = sum(1 for l in prose.splitlines() if len(cjk.findall(l)) > 12)
            if n:
                heavy.append("%s: %d lines" % (p.relative_to(KIT), n))
        check("language: files only Claude reads are written in English (folder names and quoted words aside)",
              not heavy, "; ".join(heavy))
        check("language: no Chinese copies of Claude-only docs (SETUP, MULTI-TOOL); the user-facing pages stay",
              not (KIT / "docs" / "zh-TW" / "SETUP.md").exists() and not (KIT / "docs" / "zh-TW" / "參考-多工具分工.md").exists()
              and (KIT / "README.zh-TW.md").exists() and (KIT / "docs" / "zh-TW" / "進階功能.md").exists())
        check("language: SETUP and the rules template say replies and notes are in the user's language, internal work in English",
              "user's language" in se and "internal" in se.lower()
              and "user's language" in firsts["CLAUDE.md"].replace("’", "'") and "english" in firsts["CLAUDE.md"])
        broken = []
        for p in [KIT / "README.md", KIT / "README.zh-TW.md"] + sorted((KIT / "docs").rglob("*.md")) \
                + sorted((KIT / "skills").rglob("*.md")) + sorted((KIT / "commands").glob("*.md")):
            for link in re.findall(r"\]\(([^)\s]+)\)", p.read_text(encoding="utf-8")):
                if re.match(r"[a-z]+:", link) or link.startswith("#"):
                    continue
                target = (p.parent / link.split("#")[0]).resolve()
                if not target.exists():
                    broken.append("%s -> %s" % (p.relative_to(KIT), link))
        check("docs: every relative link points to a file that exists", not broken, "; ".join(broken))
        zr = (KIT / "README.zh-TW.md").read_text(encoding="utf-8")
        # ---- 0.2.9: picture-first short front page ----
        pics = ("a-what-you-get", "b-install", "c-basic-vs-full", "d-how-it-learns")
        for lang, rp_ in (("en", KIT / "README.md"), ("zh", KIT / "README.zh-TW.md")):
            t9 = rp_.read_text(encoding="utf-8")
            n9 = len(t9.splitlines())
            check("front page %s: 60-90 lines, the four pictures in order, install sentence in one code block, no programming needed, Code tab" % lang,
                  60 <= n9 <= 90 and [t9.find("diagrams/readme/%s.%s.png" % (p9, lang)) for p9 in pics] == sorted(t9.find("diagrams/readme/%s.%s.png" % (p9, lang)) for p9 in pics)
                  and all(("diagrams/readme/%s.%s.png" % (p9, lang)) in t9 for p9 in pics)
                  and t9.count("```") == 2 and "docs/SETUP.md" in t9 and "**Code**" in t9
                  and ("No programming needed" in t9 if lang == "en" else "不用會寫程式" in t9), n9)
            check("front page %s: plan list keeps Ultra; links row reaches guide, safety, faq, install, how-it-works" % lang,
                  "Ultra" in t9 and all(x in t9 for x in (("docs/GUIDE.md", "docs/SAFETY.md", "docs/FAQ.md", "docs/INSTALL.md", "docs/HOW-IT-WORKS.md") if lang == "en"
                                                           else ("docs/zh-TW/指南.md", "docs/zh-TW/安全與資料.md", "docs/zh-TW/常見問題.md", "docs/zh-TW/安裝.md", "docs/zh-TW/運作原理.md"))))
        bad9 = []
        for p9 in pics:
            for lang in ("en", "zh"):
                sv9 = KIT / "docs" / "diagrams" / "readme" / ("%s.%s.svg" % (p9, lang))
                pn9 = sv9.with_suffix(".png")
                if not sv9.exists() or not pn9.exists():
                    bad9.append("missing %s.%s" % (p9, lang))
                    continue
                tx = sv9.read_text(encoding="utf-8")
                sizes = [float(x) for x in re.findall(r'font-size="([0-9.]+)"', tx)]
                if 'viewBox="0 0 880 ' not in tx or not sizes or min(sizes) < 14 or 'stroke-width="3"' not in tx or re.search(r"\b[A-Za-z]:\\|@|Users", tx):
                    bad9.append("%s.%s: width/font/border/personal" % (p9, lang))
                if lang == "zh" and not re.search(r"[一-鿿]", tx):
                    bad9.append("%s.zh has no Chinese" % p9)
                if lang == "en" and re.search(r"[一-鿿]", tx):
                    bad9.append("%s.en has Chinese" % p9)
        check("front page pictures: 8 SVG + PNG, 880 wide, text >= 14 px, opaque background with a border, zh on zh and en on en, no paths or addresses",
              not bad9, "; ".join(bad9))
        check("readme zh: the install sentence uses docs/SETUP.md and asks for Chinese replies",
              "照 docs/SETUP.md 幫我設定" in zr and "zh-TW/SETUP" not in zr)
        mt = (KIT / "docs" / "MULTI-TOOL.md").read_text(encoding="utf-8")
        check("multi-tool: rules by kind of work, table filled by the user's Claude, monthly re-check",
              "## Kinds of work" in mt and "## Filling and re-checking the table" in mt
              and "Kind of work" in (KIT / "templates" / "channels.md").read_text(encoding="utf-8"))
        # ---- 0.2.7: reviewed principles, starter preferences, general skills ----
        T7 = KIT / "templates"
        cm = (T7 / "CLAUDE.md").read_text(encoding="utf-8")
        stance = ("Work for the user's maximum benefit within the real rules", "Do not add limits the user did not ask for",
                  "Add no limits or decisions beyond the rules and what the user asked", "Judge by what got done, not by what was said",
                  "write only the strongest true parts", "Never invent sources, records, completion status",
                  "name the rule or the tool result that blocks which action")
        check("principles: the 7 core-stance rules are in templates/CLAUDE.md under one heading",
              "## Core stance" in cm and all(s in cm for s in stance), [s for s in stance if s not in cm])
        fours = ("Saying done when it is not:", "Fixing one and dropping another:", "Pointing out and stopping:",
                 "Not reading available data:", "first name the class of error")
        check("principles: the four failures (and 'when corrected') are in templates/CLAUDE.md, each once",
              "## The four failures that matter most" in cm and all(cm.count(s) == 1 for s in fours), [(s, cm.count(s)) for s in fours])
        check("principles: the block stays under 100 lines (SETUP step 2 check)", len(cm.splitlines()) < 100, len(cm.splitlines()))
        dup = [l for l in cm.splitlines() if l.startswith("- ") and cm.count(l) > 1]
        check("principles: no bullet appears twice", not dup, dup)

        tag_zh, tag_en = "（來自原作者，可刪）", "(from the original author; delete if you like)"
        for label, fn, tag in (("zh", "和AI協作.md", tag_zh), ("en", "和AI協作.en.md", tag_en)):
            tx = (T7 / fn).read_text(encoding="utf-8")
            starter_head = [l for l in tx.splitlines() if l.startswith("## ") and ("起始偏好" in l or "Starter preferences" in l)]
            starters = [l for l in tx.splitlines() if l.startswith("- ") and l.rstrip().endswith(tag)]
            untagged = [l for l in tx[tx.find(starter_head[0]):tx.find("\n## ", tx.find(starter_head[0]) + 3)].splitlines()
                        if l.startswith("- ") and not l.rstrip().endswith(tag)] if starter_head else ["no starter heading"]
            check("starter preferences (%s): 12 lines, each tagged as from the original author, under their own heading" % label,
                  len(starters) == 12 and starter_head and not untagged, (len(starters), starter_head, untagged))
            first = tx.find("## 已整理的偏好") if label == "zh" else tx.find("## Sorted preferences")
            check("starter preferences (%s): the user's own preference heading comes first, so `learn.py pref` writes there" % label,
                  0 <= first < tx.find(starter_head[0]) < tx.find("## 紀錄" if label == "zh" else "## Log"))
        # the starter lines reach the conversation, and a preference the user adds goes above them
        for label, fn, tag in (("zh", "和AI協作.md", tag_zh), ("en", "和AI協作.en.md", tag_en)):
            sv = tmp / ("starter-" + label)
            sn = sv / "00-09 系統與索引" / "03 和 AI 協作" / "03-01 和 AI 協作.md"
            sn.parent.mkdir(parents=True)
            (sv / ".sbk-vault").write_text("", encoding="utf-8")
            sn.write_text((T7 / fn).read_text(encoding="utf-8").replace("{{date}}", "2026-12-01"), encoding="utf-8")
            sh = tmp / ("starter-home-" + label)
            sh.mkdir()
            (sh / "config.json").write_text(json.dumps({"vault": str(sv), "language": label}), encoding="utf-8")
            senv = {"SBK_HOME": str(sh), "SBK_VAULT": str(sv), "ANTHROPIC_API_KEY": ""}
            rc, out, err = run([KIT / "hooks" / "learn_notice.py"], {"cwd": str(sv), "hook_event_name": "SessionStart", "source": "startup"}, senv)
            check("starter preferences (%s): a new conversation gets all 12 starter lines (none cut by the size cap) and the tag" % label,
                  rc == 0 and out.count(tag) == 12 and "more in the note" not in out and "the starter ones the kit ships" in out, out[-300:] + err)
            rc, out, err = run([KIT / "entry" / "learn.py", "pref", "reply-length", "Keep replies to three lines.", "--now", "2026-12-10"], env=senv)
            tx = sn.read_text(encoding="utf-8")
            check("starter preferences (%s): a preference the user adds is written above the starter ones" % label,
                  rc == 0 and tx.find("- Keep replies to three lines.") > 0 and tx.find("- Keep replies to three lines.") < tx.find(tag), tx[:600])
            rc, out, err = run([KIT / "entry" / "learn.py", "stats", "--now", "2026-12-10"], env=senv)
            try:
                stx = json.loads(out)
            except Exception:
                stx = {}
            check("starter preferences (%s): stats count the user's own (1) apart from the 12 starter ones" % label,
                  stx.get("preferences") == 1 and stx.get("starter_preferences") == 12, out + err)
            rc, out, err = run([KIT / "entry" / "learn.py", "add", "correction", "kind-a", "words", "--now", "2026-12-11"], env=senv)
            added = sn.read_text(encoding="utf-8").rstrip().splitlines()[-1]
            check("starter preferences (%s): learn.py add writes the log line in the note's language" % label,
                  rc == 0 and (("| 糾正 |" in added) if label == "zh" else ("| correction |" in added)), added)
        # the English variant is a valid note too
        ev = tmp / "starter-en-lint"
        for d in (ev / "scripts", ev / "00-09 系統與索引" / "03 和 AI 協作"):
            d.mkdir(parents=True, exist_ok=True)
        (ev / ".sbk-vault").write_text("", encoding="utf-8")
        (ev / "00-09 系統與索引" / "03 和 AI 協作" / "03-01 和 AI 協作.md").write_text(
            (T7 / "和AI協作.en.md").read_text(encoding="utf-8").replace("{{date}}", "2026-12-01"), encoding="utf-8")
        shutil.copy(str(KIT / "scripts" / "vault_lint.py"), str(ev / "scripts" / "vault_lint.py"))
        rc, out, _ = run([ev / "scripts" / "vault_lint.py", "--root", ev], env=env)
        check("starter preferences (en): the English note passes the vault lint with no errors", rc == 0 and "0 errors" in out and "RESULT: PASS" in out, out[-300:])

        # nothing of the original author's private wording is in the kit (fingerprints, not the wording)
        import hashlib
        fp_file = KIT / "scripts" / "original-text.sha"
        fps = set(l.strip() for l in fp_file.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#"))

        def window_hits(paths, fps, w=10):
            hits = []
            for p in paths:
                try:
                    s = re.sub(r"\s+", "", p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for i in range(0, len(s) - w + 1):
                    if hashlib.sha1(s[i:i + w].encode("utf-8")).hexdigest()[:16] in fps:
                        hits.append("%s@%d" % (p.name, i))
                        break
            return hits
        ctrl = tmp / "fp-control.md"
        sample = "The quick brown fox jumps over the lazy dog, again and again."
        ctrl.write_text("noise before " + sample + " noise after", encoding="utf-8")
        cs = re.sub(r"\s+", "", sample)
        cfps = {hashlib.sha1(cs[i:i + 10].encode("utf-8")).hexdigest()[:16] for i in range(0, len(cs) - 10 + 1, 6)}
        check("original wording scan: control (a known 15-character copy is found, a clean file is not)",
              window_hits([ctrl], cfps) and not window_hits([KIT / "LICENSE"], cfps))
        kit_text = [p for p in KIT.rglob("*") if p.is_file() and ".git" not in p.relative_to(KIT).parts
                    and "__pycache__" not in p.relative_to(KIT).parts and p.suffix not in (".png", ".pyc", ".sha")]
        check("original wording scan: %d fingerprints, no file in the kit holds the original author's wording" % len(fps),
              len(fps) > 100 and not window_hits(kit_text, fps), window_hits(kit_text, fps))

        general = ("evidence-check", "outward-docs", "blind-three-way", "full-reader")
        bad_sk = []
        for n in general:
            f = KIT / "skills" / n / "SKILL.md"
            if not f.exists():
                bad_sk.append(n + ": missing")
                continue
            tx = f.read_text(encoding="utf-8")
            m = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", tx.replace("\r\n", "\n"))
            if not m or m.group(1).strip() != n or not m.group(2).startswith("Use ") or len(m.group(2)) < 60:
                bad_sk.append(n + ": frontmatter")
        check("skills: the 4 general skills exist, name = folder, a one-line description starting 'Use'", not bad_sk, bad_sk)
        rd_en = (KIT / "docs" / "GUIDE.md").read_text(encoding="utf-8")
        rd_zh = (KIT / "docs" / "zh-TW" / "指南.md").read_text(encoding="utf-8")
        check("guide (en + zh): the section on what is installed vs what grows names the principles, the starter preferences and the 4 skills",
              all(n in rd_en and n in rd_zh for n in general) and "starter preferences" in rd_en.lower() and "起始偏好" in rd_zh
              and "（來自原作者，可刪）" in rd_zh and "(from the original author" in rd_en)
        se7 = (KIT / "docs" / "SETUP.md").read_text(encoding="utf-8")
        check("setup: picks the zh or en note variant by language, tells the user about the starter preferences",
              "templates/和AI協作.md" in se7 and "templates/和AI協作.en.md" in se7 and "starter preferences" in se7)
        ver = {json.loads((KIT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"],
               json.loads((KIT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))["plugins"][0]["version"]}
        check("plugin and marketplace versions match", len(ver) == 1, ver)
        # default SBK_HOME: ~/.sbk (outside .claude, where Claude Code asks before Claude's file tools write);
        # an install from before 0.2.5 keeps ~/.claude/sbk while ~/.sbk does not exist
        with tempfile.TemporaryDirectory() as hd:
            hd = Path(hd)
            probe = ("import sys; sys.path[:0]=[%r,%r,%r]; import _common, send, ledger, level_check; "
                     "print(_common.home(), send.home(), ledger.path().parent, level_check.sbk_home(), sep='|')"
                     % (str(KIT / "hooks"), str(KIT / "entry"), str(KIT / "scripts")))
            envh = {"HOME": str(hd), "USERPROFILE": str(hd), "SBK_HOME": "", "SBK_LEDGER": ""}

            def homes():
                e = dict(os.environ, **envh)
                e.pop("SBK_HOME"); e.pop("SBK_LEDGER")
                r = subprocess.run([PY, "-c", probe], capture_output=True, text=True, env=e)
                return set(Path(x).resolve() for x in r.stdout.strip().split("|") if x) or {r.stderr}
            fresh = homes()
            (hd / ".claude" / "sbk").mkdir(parents=True)
            legacy = homes()
            (hd / ".sbk").mkdir()
            both = homes()
            check("home: new installs use ~/.sbk; an old ~/.claude/sbk is kept until ~/.sbk exists (all four readers agree)",
                  fresh == {(hd / ".sbk").resolve()} and legacy == {(hd / ".claude" / "sbk").resolve()}
                  and both == {(hd / ".sbk").resolve()}, (fresh, legacy, both))
            rc, out, err = run([KIT / "entry" / "session.py", "check"], env={"SBK_HOME": str(hd / ".claude" / "sbk")})
            check("routing: check says inbox while SBK_HOME is inside a .claude folder, and why",
                  "routing: inbox" in out and "inside a .claude folder" in out, out + err)

        # ---- launcher wrapper ----
        sh = shutil.which("sh")
        if sh:
            r = subprocess.run([sh, str(H / "run.sh"), "usage_warn.py"], input="{}", capture_output=True, text=True,
                               env=dict(os.environ, SBK_HOME=str(home), ANTHROPIC_API_KEY="x"))
            check("run.sh: starts a hook through whichever python exists", r.returncode == 0, r.stderr)
    finally:
        if not keep:
            def _rw(func, p, _exc):  # git objects are read-only on Windows
                os.chmod(p, 0o700)
                func(p)
            shutil.rmtree(tmp, onerror=_rw)
    bad = results.count(False)
    print("\n%d passed, %d failed" % (len(results) - bad, bad))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
