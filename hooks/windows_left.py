#!/usr/bin/env python3
"""Stop hook: close the windows this conversation opened and left on the user's screen.

A program a Claude Code session starts (Start-Process, an .exe run from Bash) inherits the session's
environment, CLAUDE_CODE_SESSION_ID included (measured 2026-11-26 with notepad). So at the end of each
reply this hook lists the visible top-level windows on the desktop, reads each window's process
environment and picks the ones whose CLAUDE_CODE_SESSION_ID is this session's: windows nobody else
opened. Windows only; needs psutil (pip install psutil); without either it does nothing.

Modes (config.json modes.windows_left): off; log (default: only write what it would close to
<SBK_HOME>/logs/windows_left.log); block (send WM_CLOSE, then end a process after 3 s only if all
its remaining visible main windows were selected and no visible dialog was kept). Never touched: browsers, explorer,
console windows (they may be running work; logged only), and windows the session kept on purpose:
    python windows_left.py --keep <pid or part of the title>
(for a window left for the user to press or type in; the list is per session, in
<SBK_HOME>/state/windows_keep.json).
    python windows_left.py --list      what this session would close now
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import home, log, mode, read_input  # noqa: E402

SKIP_EXE = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "explorer.exe",
            "claude.exe", "applicationframehost.exe", "searchhost.exe", "shellexperiencehost.exe",
            "antigravity.exe"}  # another AI's workspace a session may start; closed by mistake 2026-12-01 08:49
CONSOLE = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "PseudoConsoleWindow"}
KEEP = "windows_keep.json"


def windows():
    """Visible titled windows, including dialogs and the main window that owns them."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.GetWindow.argtypes = u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u.GetWindow.restype = u.GetAncestor.restype = wintypes.HWND
    out = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        if not u.IsWindowVisible(h):
            return True
        n = u.GetWindowTextLengthW(h)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(h, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(h, cls, 256)
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        owner = u.GetWindow(h, 4)  # GW_OWNER
        out.append({"hwnd": int(h or 0), "pid": pid.value, "title": buf.value, "cls": cls.value,
                    "root_owner": (u.GetAncestor(h, 3) or owner) if owner else None})  # GA_ROOTOWNER
        return True

    u.EnumWindows(proto(cb), 0)
    return out


def enrich(wins):
    """Add exe and the CLAUDE_CODE_SESSION_ID of each window's process ("" when unreadable)."""
    import psutil
    seen = {}
    for w in wins:
        if w["pid"] not in seen:
            try:
                p = psutil.Process(w["pid"])
                seen[w["pid"]] = (p.name().lower(), p.environ().get("CLAUDE_CODE_SESSION_ID", ""))
            except Exception:
                seen[w["pid"]] = ("", "")
        w["exe"], w["sid"] = seen[w["pid"]]
    return wins


def kept(sid):
    try:
        return json.loads((home() / "state" / KEEP).read_text(encoding="utf-8")).get(sid, [])
    except Exception:
        return []


def is_kept(w, keep):
    return any(str(k) == str(w["pid"]) or (str(k) and str(k).lower() in w["title"].lower()) for k in keep)


def pick(wins, sid, keep=()):
    """(to_close, console_only) for session sid. Pure: the selftest feeds it made-up windows."""
    close, consoles = [], []
    if not sid:
        return close, consoles
    # Closing the main window also destroys its owned dialogs.
    keep_owners = {w["root_owner"] for w in wins
                   if w.get("root_owner") and w.get("sid") == sid and is_kept(w, keep)}
    for w in wins:
        if w.get("sid") != sid or w.get("exe", "") in SKIP_EXE:
            continue
        if w.get("root_owner") or w["hwnd"] in keep_owners or is_kept(w, keep):
            continue
        (consoles if w.get("cls") in CONSOLE else close).append(w)
    return close, consoles


def close_all(ws):
    import ctypes
    import psutil
    u = ctypes.windll.user32
    for w in ws:
        u.PostMessageW(w["hwnd"], 0x0010, 0, 0)  # WM_CLOSE
    time.sleep(3)
    targets = {(w["pid"], w["hwnd"]) for w in ws}
    visible = windows()
    remaining = {(w["pid"], w["hwnd"]) for w in visible if not w.get("root_owner")}
    stalled = {pid for pid, _ in remaining & targets}
    protected = {pid for pid, _ in remaining - targets}
    keep = kept(ws[0]["sid"]) if ws else ()
    protected.update(w["pid"] for w in visible if is_kept(w, keep))
    for pid in stalled - protected:
        try:
            psutil.Process(pid).terminate()
        except Exception:
            pass


def short(ws):
    return "; ".join("%s %s '%s'" % (w["exe"], w["pid"], w["title"][:50]) for w in ws)


def main():
    sid_env = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if len(sys.argv) >= 3 and sys.argv[1] == "--keep":
        p = home() / "state" / KEEP
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        d.setdefault(sid_env, []).append(" ".join(sys.argv[2:]))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        print("kept for this session: %s" % d[sid_env])
        return
    if len(sys.argv) == 2 and sys.argv[1] == "--list":
        c, k = pick(enrich(windows()), sid_env, kept(sid_env))
        print("would close: %s\nconsole windows (left alone): %s" % (short(c) or "-", short(k) or "-"))
        return
    data = read_input()
    m = mode("windows_left", "log")
    if m == "off" or os.name != "nt":
        return
    try:
        import psutil  # noqa: F401
    except ImportError:
        return
    sid = data.get("session_id") or sid_env
    c, k = pick(enrich(windows()), sid, kept(sid))
    if not c and not k:
        return
    if c and m == "block":
        close_all(c)
        log("windows_left", "close requested: %s" % short(c))
    elif c:
        log("windows_left", "%s: would close: %s" % (m, short(c)))
    if k:
        log("windows_left", "console windows left open by %s: %s" % (sid[:8], short(k)))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # fail open
        log("windows_left", "error: %r" % (e,))
    sys.exit(0)
