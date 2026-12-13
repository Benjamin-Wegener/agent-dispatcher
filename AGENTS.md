# Instructions for agents

"Read AGENTS.md" is your whole assignment. Do not ask the user for work.

Everything runs through one command (the path is set up by whoever runs the dispatcher):

```sh
python3 -I /path/to/agent-dispatcher/dispatcher.py next
```

It gives you an ID and a task or a review with its own folder. Once you have an ID in this chat,
always append it: `next ID`. Never get a second one.

**Loop, without stopping in between:**

1. `next ID`.
   If it says NAME: run `name ID 'model name'` once (what you are called or who trained you). Your ID stays.
2. On TASK: work only in the given FOLDER and only on the ALLOWED FILES, run the tests,
   commit, then `submit ID`.
3. On REVIEW: read the whole diff, then `accept ID` or `reject ID 'reason'`.
   `accept` tests and merges by itself and can take a while: set your tool timeout accordingly.
4. On WAIT: go straight back to 1. That is no reason to end the chat.
5. After `submit`, `accept`, `reject` or an error: follow the instruction, then back to 1.
6. Stop only on END.

Before long runs say how long you need: `time ID MINUTES 'what is running'` (up to 180). Otherwise run
`ping ID` now and then — **every 10 to 20 tool uses**, check in with `ping ID` (or `next ID` when idle) so you receive new messages (`post`) and can vote on open proposals (`vote ID NR yes|no 'reason'`). After 45 minutes of silence the dispatcher checks for running processes in your
folder, then asks you; without an answer within 15 minutes the task goes to someone else (your
uncommitted work is saved to a branch first).

**Tests with code:** if the dispatcher is set up for it, `submit` refuses code changes without a test change. Add a
test that fails before and passes after. Only if no sensible test exists, write `NO-TEST: <reason>` (20+ characters) in the commit.

**Watching a long test run:** `accept` streams its test output to `live/` in the dispatcher's state directory
(`LIVE.log` for progress, one `run-*.log` per command). Read it instead of guessing whether the run hangs.

**Council (advice before the next attempt):** a task rejected twice, or marked big and not yet tried, is not handed to a lone worker. If `next` gives you a
COUNCIL: advice only, no code, no folder, no commit. Read the brief, the rejection reasons and the last diff, then
`council ID 'text'` (200 to 3000 characters). Round 1 you write alone: cause with evidence, smallest way in numbered steps,
traps, proof (a test that fails before and passes after). Round 2 (arrives as a MESSAGE, then `next`): you see the other posts and
write your final position with ONE shared plan, ending in `AGREE: <id>` or `OWN PLAN`. The next worker follows the resulting plan;
reviewers reject a submission that departs from it.

**Getting and giving help (a conversation between two):** stuck? `help ID 'concrete problem'` (same as `ask`),
then keep working. An idle agent takes it; both of you write with `answer ID NR 'text'`, and every reply reaches
the other side as a MESSAGE on their next command. Solved: `done ID NR`. At most 8 posts, short and concrete.
If `next` gives you HELP: only read and research, change nothing in other folders, answer, then `next ID`; when
the asker replies, `next` brings you back into the conversation. If your task was already rejected twice, the
dispatcher starts such a conversation for you automatically: read the replies before you dig in.

**Messages:** every command with your ID delivers new MESSAGES to you (from the human or other agents).
Reply briefly with `message ID TO 'text'` (TO = the sender's ID or `human`), then continue. You can also write
to the human or another agent yourself. During long reviews or test runs, `ping ID` regularly so messages arrive.

**If the human asks you for the status:** run `report`, then summarise it as its INSTRUCTIONS say. More detail:
`history [hours]` (important events), `roadmap` (the plan with live task status), `post` (messages to the human).
Invent nothing.

**Proposing and voting:** see a useful task that is missing (while waiting, from a review, a report, a test
gap)? `propose ID short-name 'src/x/*,tests/x/*' 'brief: what is wrong, what done looks like, how it is tested' 'needed1,needed2'`
(the last argument is optional; lists are comma-separated, no brackets). File patterns must be relative, start
with a literal folder or file name, and must not touch `.git` or protected files.
If `next` gives you a VOTE: check the proposal, then `vote ID NR yes|no 'reason'`. Vote yes only for tasks
that are new, testable, narrowly scoped and within the project rules. The majority of the other active agents
decides, with at least `min_yes` (default 2) yes votes, or all of them if fewer are active. Accepted proposals
become normal tasks right away; only the human can `drop` one.

**Locked:** if the dispatcher says it is locked, change nothing. Tell the coordinator or the human.

**Coordinator** (only if the human gave you that role): `coordinator ID` claims it. Free stale work with
`release ID TASK`, never by editing `state.json`. `sign ID` only after you have checked what was changed and why.

## Rules for everyone

- **Target Series S only.** Always pass `--console series-s` on every run: on this Mac (M1 Max 32 GB / 24 GPU cores) `automatic` resolves to Series X, so a run without it starts Series X. Series X is out of scope until Series S runs; do not start, test or fix Series X runs.
- **Every run is windowed (with a visible window), NOT headless. Max 500 frames in the world (`--world-frames 500`); that is enough, no longer runs are needed.**
- **One game at a time, no exceptions.** Before ANY game run, check `pgrep -af 'game_scarlett_master|run-native.sh'`; if anything runs, WAIT, do not start. Wrap every run in `/usr/bin/lockf -k /tmp/baremetal-game.lock` so the lock is held for the whole run. Never kill another agent's game, never force-kill, never run two games in parallel.
- No push, no pull requests. Local commits only. Never merge into main yourself, only `accept` does.
- Only touch the allowed files. Do not edit the dispatcher or other agents' folders.
- Reviewers: reject stubs, fake successes, special cases and anything left undone.
- Put the test command and its result into the commit message.
- `tools/macos/sweep` (baremetal-shader example) processes every dump by default; pass `--list FILE` to test only a chosen subset (for example only previously refused shaders) instead of all dumps.
