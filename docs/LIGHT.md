# Keeping the kit light

A kit like this grows one reasonable rule at a time. Every correction becomes a sentence, every repeated mistake a check, and nobody weighs the pile. The result is a session that reads tens of thousands of tokens of warnings before the first message, starts several programs around every command, and answers through two other sessions. It does worse work whatever the model, and a cheaper model sooner. Slimming the rules by hand does not hold: the next week's corrections put the weight back. So the kit carries its own limits.

Measured on one long-used install before these limits existed: about 50k tokens read before the first message; more than 20 hook scripts; a third of the entry's tool calls spent on its own bookkeeping; a keyword check on replies that stopped 20 of 20 bad answers and 6 to 9 of 20 good ones. The same question replayed in an empty conversation with one general line ("read each line of what the user sent before you plan") went from 0 of 3 right to 3 of 3.

## The six limits

1. **Answer first.** What the user sent is read whole before any tool, and the first thing they read answers what they asked. The tracker, the learning note, task.md and hand-overs are written after the reply. (`templates/CLAUDE.md`, "Answer first")
2. **One hop.** The entry answers what it can in a few minutes. Longer work goes to one topic with the user's message word for word and the files they attached; the topic's answer goes back as written. The entry does not reword, re-derive or narrate progress. The user may type to a topic directly and it answers directly. (`templates/entry-CLAUDE.md`, `templates/manager-CLAUDE.md`)
3. **A budget, checked by a program.** `python scripts/weight.py` (after setup: `~/.sbk/bin/weight.py --home ~/.sbk`) prints what each kind of session reads at its start, how many programs each step starts, and each hook's log lines in 30 days. `--check` fails when a budget is passed. Over budget, nothing new goes in until something comes out. Defaults: 8,000 tokens of rules per session, 3,000 for its task.md, one program per message, two per shell command, one per reply end; `weight_budget` in `config.json` changes them.
4. **A lesson replaces a line.** A correction rewrites the preference or the step it belongs to; it is not one more rule. Rules say what to do and why, in the present tense: no dates, no stories, no quoted anger (the log keeps those). A session that reads ten warnings stops answering and starts defending itself.
5. **A check is the last resort.** Only for an action a program can see exactly (a command, a path), never for what a reply says. It starts in `log` mode, is replayed on past conversations, and may block only when it catches the past mistakes and stops at most 1 good step in 20; failing that it is removed, not tuned again. All the hooks of one event run in one process (`hooks/dispatch.py`), so a check that stays costs no extra start.
6. **A hand-over never comes between a question and its answer.** The threshold is 100k tokens (`handover_tokens`), far enough below the context limit that one large tool result does not force a summary in the middle of the work.

## Slimming an install that has already grown

1. `python ~/.sbk/bin/weight.py --home ~/.sbk` and read the three lists: the heaviest files, the programs per step, the hooks by log lines.
2. Move out, into an `archive/` folder next to each file (nothing is deleted): hooks with no log line in 30 days; hooks that judge the text of a reply; every rule line that carries a date or a quoted remark (rewrite the few that still say something as one plain sentence); the closed lines of each task.md.
3. Run it again with `--check`. Repeat until it passes.
4. Take three past questions that went wrong and ask them again in a fresh session. Better or the same: keep the slim version. Worse on one: put back the one line that case needs, as a plain sentence.

The weekly review runs step 1 every week (`templates/maintenance-CLAUDE.md`), so the pile is weighed before it is added to.
