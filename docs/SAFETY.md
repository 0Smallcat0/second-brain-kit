# Safety and your data

[繁體中文](zh-TW/安全與資料.md) · [Back to the README](../README.md)

The sixteen safety checks and where your data lives.

## The safety checks

The safety checks (hooks) are small programs Claude Code runs automatically, for example before Claude pushes to the internet or deletes a folder. They watch both shell tools Claude uses (Bash, and PowerShell on Windows). On Windows they need Git for Windows; if it is missing they stay off and nothing is blocked. What each one does:

- `vault_guard` - asks you before Claude pushes, deletes a whole folder, throws away git work, skips git checks, changes protected rule files or shrinks a note to a fraction of it. Basic: on.
- `read_whole` - in the notes folder, refuses a shell command that reads a note through `head`/`tail` and the like, and when Claude's Read of a note stops before its last line, tells it which lines it has and to read the rest. Basic: on.
- `requests_reinject` - when the main conversation is summarised, puts your own messages back word for word; when it gets too long, tells Claude to write a hand-over and you to start a fresh one. Basic: on.
- `stop_evidence` - notices when Claude says "done" after a change without looking at the result. Basic: on, writes a log line only.
- `report_notice` - in a Full topic session, when a step changes something you can see (your to-do list, an item closed, a post, an upload or a submit, outside AI chat sites), tells that session to send the entry one line at that step, so the entry knows before you ask it. Basic: on (`warn`); `block` also stops a turn that ends with such a change the entry has not heard.
- `todo_dates` - when a session (the entry too) writes your to-do table, names the rows it touched whose deadline column shows a date with no outside source next to it (a teacher, school, system, form or organizer), so a date the AI set itself (an early buffer, a recheck) goes into an alarm row and is never shown to you as due. Basic: on (`warn`, a note only).
- `level_notice` - about once a week, asks one yes/no question when what happened to you shows another part would help, and runs the light weekly review of the 和 AI 協作 lines (it proposes; nothing changes before your yes). Basic: on.
- `learn_notice` - when your message reads like a correction or a confirmation, reminds Claude to write one line in the 和 AI 協作 note; when a conversation starts, puts your sorted preferences into it, so they are followed without Claude having to remember to look. Basic: on.
- `inbox_notice` - shows the work waiting in a Full session's inbox, and in the entry the work done and waiting for its check. Basic: off (on with the Full sessions).
- `usage_warn` - warns once when your weekly Claude usage passes 80%. Basic: off (on if you ask).
- `vault_snapshot` - when each reply ends, commits the notes Claude changed in the notes folder (local git only, never pushed), so an older version can be brought back. Basic: on.
- `ask_guard` - in a background session, when your last message is more than 10 minutes old (config `ask_present_min`), refuses Claude's question dialog: a dialog holds the whole session until you answer, so Claude asks in plain text instead and goes on with the rest. Basic: on (`deny`).
- `path_escape` - notices a Windows path written inside the code of a command (a heredoc fed to python, `python -c "..."`), where the backslashes turn into control characters; the fix is to write the script to a file, or use forward slashes. Basic: on (`log`, a log line only); `deny` refuses the command.
- `clock_time` - checked by the same hook, on Write, Edit, Bash and PowerShell: an approximate clock time Claude newly writes (`10:2x`) whose window has not started yet; Claude has no clock and rounds up, so it records a time that has not come. Times on the search side of a replace or grep, in backticks, already in the file, or more than an hour ahead are left alone. Basic: on (`log`, a log line only); `deny` refuses the step and gives the real time.
- `asleep_uac` - while you sleep (the `asleep` state: set when you tell a session you are going to bed, cleared by your next message ten minutes or more later; `python hooks/asleep.py on|off|status` by hand), the same hook refuses a command that would raise a UAC or password prompt (an elevated start, an installer, winget, msiexec, sudo), also inside a script file the command runs. Nobody can answer such a prompt at night and the session would stall; the step goes on your to-do list for the morning instead. Basic: on (`deny`; it does nothing while you are awake).
- `reply_lang` - when the `language` in config.json is Chinese, notices a reply to you written in English. Basic: on (`log`, a log line only); `block` stops the entry once and asks for the same reply in your language. In `block` the entry is also asked, right after a tool call, to say again any line it wrote in another language between tool calls.
- `windows_left` - on Windows (with psutil installed), at the end of each reply lists the windows this session opened and left on your screen (never browsers, explorer or console windows). Basic: on (`log`, a log line only); `block` closes them.

## Where your data lives

- **Your notes:** the folder you chose (suggested: `second-brain` in your home folder). Plain text files you can open with any editor.
- **The tracker, logs and settings:** in a settings folder in your personal folder (`~/.sbk/`; before 0.2.5 it was `~/.claude/sbk/`, which keeps working until you move it; `~` means your personal folder, for example `C:\Users\your-name` on Windows).
- **Your own words, kept for long conversations:** when the main conversation gets summarised, the kit puts your own messages back word for word and keeps a copy in `requests` in the same settings folder, on this computer only.
- **Whether it reads your conversations:** only if you said yes at install. At install it only counts in how many different folders you used Claude in the last two weeks and whether a conversation got so long it was summarised twice or more; after that, about once a week, it looks only at conversations in your notes folder and counts how often you asked Claude to remind you or said things got mixed up. Yes or no, it counts the open items in the tracker and the done-check's log. Everything is counted on this computer and no setting is changed.
- **History:** the notes folder uses git, a tool that keeps the history of changes on this computer: when each reply ends, the notes Claude changed are committed (the `vault_snapshot` check), so an older version can be brought back. It is **not a backup**: if the disk dies, the history dies with it. Copy the notes folder to another disk or a cloud drive you trust from time to time.

The kit uploads nothing to GitHub (a website for code), sends nothing anywhere, and hands nothing to outside resources you did not tick. Claude itself is an online service, as always: what you tell it goes to Anthropic, the same as any Claude use.
