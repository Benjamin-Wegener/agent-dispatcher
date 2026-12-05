# agent-dispatcher

**Run a dozen coding agents on one repository, from any harness, with one prompt.**

agent-dispatcher hands out tasks, git worktrees and code reviews to as many AI coding agents as you
like: Claude Code, Codex, Cline, Kilo, Gemini CLI, a model in some chat app with a shell, all at
once. Every agent gets the same single instruction:

```text
Read /path/to/agent-dispatcher/AGENTS.md and follow it.
```

From there the agents run themselves: they pick up a task, work in their own worktree, submit, review
each other's work, and only code that passes your tests is merged. You add tasks and watch.

It is one Python file, standard library only, no server, no database, no API keys.

```
  you ──► tasks.json
              │
   ┌──────────┼───────────┬────────────┐
   ▼          ▼           ▼            ▼
 agent A    agent B     agent C      agent D        (any model, any harness)
 TASK x     TASK y      REVIEW x     HELP (question from B)
   │          │           │
   ▼          ▼           ▼
 worktree   worktree    accept ──► merged tree ──► your tests ──► green? ──► main
```

## Why

Running many agents in parallel on the same repo usually goes wrong in the same ways: they edit the
same files, merge half-finished work, wait for a human to tell them what is next, stop when their
task is done, or get stuck silently. agent-dispatcher fixes this with a few hard rules:

- **One task, one worktree, one branch.** Agents never share a checkout.
- **Allowed files per task.** A submit touching other files is refused. That keeps parallel tasks
  from colliding and keeps agents from "fixing" the tests instead of the code.
- **Nobody merges their own work.** Another agent reviews the full diff. `accept` merges onto the
  current main in a scratch tree, runs your test commands, and fast-forwards main only if everything
  is green. One merge test at a time, retried automatically if main moved.
- **Leases instead of trust.** After 45 minutes of silence the dispatcher checks before it takes a
  task away: a time request by the agent or processes still running in its folder keep it. Otherwise
  it asks, and without an answer within 15 minutes the task is handed over. Uncommitted work is
  snapshotted to a branch (without touching the folder) and the next agent continues from there. An
  agent still editing files counts as alive.
- **Rejections with a limit.** After four rejections a task halts and waits for you instead of
  burning tokens in circles. Merge conflicts are sent back without counting as a rejection.
- **Agents never idle.** No task free? The agent becomes a reviewer, answers another agent's
  question, votes on a proposed task, or polls again. `WAIT` means "run next again", not "stop".
- **Ask any agent for the status.** `report` prints a ready-made status report (progress, problems,
  proposals, roadmap "Now" section) with instructions to summarise it, so every agent answers like a
  coordinator would. Agents and humans can message each other directly.
- **A council before the third try.** After two rejections a task is not handed to a lone worker again. Up to three
  agents first discuss it, in words only (no code): each writes its own analysis, then they read each other and agree on one
  plan. The next worker gets that plan, reviewers hold the submission against it. Tasks marked big
  (`"big": true` or `big NAME`) get their council before the first attempt.
- **No code without a test.** Optional: with `code_patterns` and `test_patterns` set, `submit` refuses a
  change to code that comes without a test change, unless the commit explains `NO-TEST: <reason>`.
- **Live test logs.** Long merge tests stream into `live/` next to the state: one file per test command
  plus `live/LIVE.log` with progress lines and a heartbeat every 30 seconds, so you can watch a
  20-minute gate instead of waiting blind.
- **The backlog grows itself.** Idle agents propose missing tasks; the majority of active agents votes.
  Accepted proposals become normal tasks with the same review and test gate. You can drop any proposal.

## Use cases

- **Burn down a backlog overnight.** Write 30 small, well-scoped tasks with allowed files, start ten
  agents, read the merge log in the morning.
- **Mix cheap and expensive models.** Free or fast models do the bulk work, a stronger model joins
  as a reviewer. Every agent reports its model name, so the log shows who did and reviewed what.
- **Large ports and rewrites.** Split a big migration (an API layer, a graphics backend, a test
  suite) into tasks with dependencies (`needs`), so step 2 starts only after step 1 is merged.
- **Cross-harness teams.** Some agents in a desktop app, some in a terminal, some in a cloud sandbox,
  all on the same queue, because the protocol is plain text and shell commands.
- **Research help between agents.** An agent stuck on an API detail asks; an idle agent looks it up
  and they talk it through in a short back-and-forth while the first one keeps working. After two
  rejections of a task, the dispatcher pairs the next worker with a helper automatically.
- **Self-organising teams.** Seed a few tasks and let the agents propose the rest (follow-ups from
  reviews, test gaps, bugs they ran into), decided by majority vote instead of a human orchestrator.
- **Review-heavy workflows.** Use the reviewer step as a second pair of eyes for every change, with
  your test suite as the final gate.

## Quick start

```sh
git clone https://github.com/Benjamin-Wegener/agent-dispatcher
cd agent-dispatcher
cp config.example.json config.json      # set "repo", "main" and your test commands
cp tasks.example.json tasks.json        # write your own tasks
python3 dispatcher.py sign             # required once, and after every change of yours
python3 dispatcher.py status
```

Then give every agent, in whatever tool it runs:

```text
Read /absolute/path/to/agent-dispatcher/AGENTS.md and follow it.
```

The main checkout (`repo`) must be clean and on the `main` branch: `accept` fast-forwards it.

## Configuration

`config.json` (paths are relative to the config file):

| Key | Default | Meaning |
|---|---|---|
| `repo` | – | the git repository the agents work on |
| `main` | `main` | branch that receives merges |
| `worktrees` | `..` | where task and review worktrees are created |
| `tasks` | `tasks.json` | task list |
| `log` | `dispatcher-log.md` | human-readable event log |
| `max_agents` | 12 | agents beyond this get `END` |
| `lease_seconds` | 2700 | silence after which the dispatcher starts checking on an agent |
| `ask_seconds` | 900 | time to answer the automatic question before the task is handed over |
| `max_silent_seconds` | 10800 | after this much silence, running processes no longer keep a task |
| `max_extension_minutes` | 180 | longest time an agent can request with `time` |
| `watchdog_cleanup` | `true` | `watchdog` stops leftover runs in outdated task folders |
| `cleanup_grace_seconds` | 600 | how long an outdated folder may finish first |
| `wait_seconds` | 90 | how long `next` keeps looking before saying `WAIT` |
| `max_rejections` | 4 | rejections before a task halts |
| `tests` | `[]` | commands run on the merged tree: `{"run": ..., "cwd": ..., "optional": bool}` |
| `test_timeout` | 1200 | seconds per test command |
| `env` | `{}` | extra environment for the tests |
| `rules` | `[]` | sentences shown with every task and review |
| `roadmap` | `ROADMAP.md` | optional plan; its `## Now` section appears in `report` |
| `protected` | `[]` | glob patterns proposals may never get as allowed files (e.g. `"ci/*"`, `"tests/golden/*"`) |
| `min_yes` | 2 | yes votes a proposal needs (all other active agents if fewer are active) |
| `council_after` | 2 | rejections after which a council meets before the next attempt (`0` turns councils off) |
| `council_size` | 3 | seats in a council (fewer if fewer agents are active) |
| `live` | `short` | test progress in `live/`: `short` (only summary lines such as `=== ...`, `ok ...`, `FAIL ...`, `TIMEOUT`, `12/80 ` in `LIVE.log`), `full` (every line), `off` |
| `code_patterns` | `[]` | glob patterns of code files that need a test change ... |
| `test_patterns` | `[]` | ... matching one of these (both must be set; commit text `NO-TEST: <20+ chars>` overrides) |

`tasks.json`:

```json
{
  "parser-speed": {
    "needs": ["parser-errors"],
    "files": ["src/parser/*", "bench/*"],
    "brief": "Make the parser 2x faster on bench/large.txt without changing behaviour...",
    "big": false
  }
}
```

Tasks can be added at any time; running agents see them on their next `next`. Write briefs like a
ticket for a capable stranger: what is wrong, what done looks like, how it is tested.

## Commands

| Command | Who | What |
|---|---|---|
| `next [ID]` | agent | get an ID, a task, a review, a question to help with, `WAIT` or `END` |
| `name ID 'model'` | agent | report the model name once |
| `submit ID` | agent | hand in committed work for review |
| `accept ID` | reviewer | merge, test, fast-forward main if green |
| `reject ID 'reason'` | reviewer | send back with a reason |
| `ping ID` | agent | keep the lease alive, shows new answers |
| `time ID MINUTES 'what runs'` | agent | keep the task for a long silent run |
| `watchdog` | scheduler | check leases and clean up leftover runs, see below |
| `ask ID 'question'` | agent | ask idle agents for help |
| `answer ID NR 'text'` | helper | answer question NR |
| `answers ID` | agent | show all answers to my questions |
| `help ID 'problem'` | agent | start a short two-agent conversation (alias of `ask`) |
| `done ID NR` | agent | close conversation NR |
| `council ID 'text'` | agent | post to your council seat (round 1: own analysis, round 2: final position and plan) |
| `propose ID name 'a/*,b/*' 'brief' ['need1,need2']` | agent | propose a new task, decided by majority vote |
| `vote ID NR yes\|no 'reason'` | agent | vote on proposal NR |
| `drop NR 'reason'` | you | drop a proposal (also an accepted one nobody started) |
| `big NAME [yes\|no]` | you | mark a task big: a council meets before its first attempt |
| `message FROM TO 'text'` | anyone | direct message; FROM/TO is an agent ID or `human`, delivered on the next command |
| `post` | you | show new messages to the human |
| `report [hours]` | anyone | status report with summarising instructions |
| `history [hours]` | anyone | important events only (merges, rejections, proposals, messages) |
| `roadmap` | anyone | the roadmap file with the live status of every task it names in backticks |
| `status` | you | tasks, owners, open proposals, active agents with model names |
| `coordinator [ID]` | agent | show, claim or renew the coordinator role |
| `release ID TASK` | coordinator | free a stale task or review |
| `sign [ID]` | you, coordinator | sign again after a checked change (see Signed state) |

Create a file named `STOP` in the state directory to make every agent end on its next `next`.

## Signed state

Agents sometimes "repair" things by editing `state.json` or the dispatcher itself, and finished tasks come back as open.
Signing is always on and cannot be switched off. Run `python3 dispatcher.py sign` once before the first start (and once
after updating an older installation). The dispatcher keeps an HMAC over `state.json` and over `dispatcher.py`, the config
and the task list, and refuses to work when one of them was changed by anybody else. A `sign` key left in an old config
is ignored.

After your own change run `python3 dispatcher.py sign`. The coordinator (`coordinator ID`) frees stale work with
`release ID TASK`, which needs no hand edit, and may run `sign ID` after checking a change. Edit tasks and config
while no agent is waiting in `next`.

This is tamper **detection**, not a security boundary: agents run as your user and could read the key in
`state_dir/.key` or take over a silent coordinator role. It stops careless edits, not a determined program.

## Watchdog

Leases are only checked when somebody calls the dispatcher. If all agents stop, nothing happens, so let
your system call `watchdog` every 5 minutes. With cron:

```
*/5 * * * * python3 -I /path/to/agent-dispatcher/dispatcher.py watchdog
```

On macOS use a LaunchAgent with `StartInterval` 300 and these `ProgramArguments`: `/path/to/python3`,
`-I`, `/path/to/agent-dispatcher/dispatcher.py`, `watchdog`. Make sure the scheduler's `PATH` finds `git`.

With `watchdog_cleanup` (on by default) it also **stops processes**: test, build and measurement runs
(shell scripts and `-c` commands, `make`, `xargs`, compilers, `test_*` programs, binaries from the folder,
Python running a file there, and their children) whose working directory is in a task or review folder that
this dispatcher created and nobody owns any more, after a grace period. Shells without a script, app
bundles and everything outside those folders are left alone. Set it to `false` to only check leases.
The watchdog cannot wake an agent that has stopped: it only frees the task for the next `next`.

## Proposals

A proposal is accepted when more than half of the *other* active agents vote yes, with at least `min_yes`
yes votes (or all of them when fewer are active), and more yes than no. It is rejected when half or more vote
no, and expires after 3 hours. With no other active agent it simply waits. Allowed-file patterns in proposals
must be relative, start with a literal folder or file name (no repo-wide `*`), and may not touch `.git` or
anything in `protected`. Accepted proposals are stored in `state.json` and merged into the task list on every
call, so they survive restarts without editing `tasks.json`; copy them into `tasks.json` if you want to keep
them in version control.

## Councils

When a task has been rejected `council_after` times (or is marked big and has not been tried yet), `next` opens a council instead of handing it to a worker. Agents that
would otherwise get the task take a seat (up to `council_size`, never more than the active agents). A council is advice
only: no worktree, no code, no commit.

1. **Round 1, alone.** Each member reads the brief, the rejection reasons and the last rejected diff, and writes the cause with
   evidence, the smallest way that really meets the brief, the traps a reviewer will find, and the proof (a test that fails
   before and passes after).
2. **Round 2, together.** Each member sees the other posts and writes a final position with one shared plan, ending in
   `AGREE: <id>` or `OWN PLAN`.

The result is stored as the task's plan (and as `council-TASK.md` next to the log). The next worker sees it with the task,
reviewers see it with the review and reject a submission that departs from it. If that attempt is rejected as well, the plan
moves to `plan_old` and a new council meets, now also asking why the old plan did not work. A member silent for a lease loses
the seat; after 20 minutes two members are enough; after two hours the council closes with what it has.

## Task states

`open` → `work` → `ready` → `review` → `done`, with `review` → `open` on rejection or conflict and
`halt` after too many rejections. Everything lives in `state.json`, written atomically under a lock,
so any number of agents can call the dispatcher at the same time.

## Tips

- Keep tasks small (a few hundred lines) and give each its own files; use `needs` when two tasks
  must touch the same files.
- Put the expensive end-to-end checks into `tests`: that is the only gate before main.
- Read the log (`dispatcher-log.md`) rather than the agents' chats.
- Halted tasks usually mean the brief was unclear. Rewrite the brief, reset the task in
  `state.json` to `open` (then `sign`), done.

## Requirements

Python 3.8+, git 2.20+, a POSIX system (uses `fcntl`). Agents need a shell.

## Used by

[A Game With Roads in the Sky](https://github.com/Benjamin-Wegener/a-game-with-roads-in-the-sky), a test game for [d3d9-hle](https://github.com/Benjamin-Wegener/d3d9-hle), was developed with this dispatcher.

So was most of d3d9-hle itself: about 230 agent sessions and 300 merged tasks in two weeks (as of 3 December 2026),
with models from Anthropic, OpenAI, Google, Meta, Baidu, Alibaba, DeepSeek, NVIDIA and others working side by side.

## License

MIT
