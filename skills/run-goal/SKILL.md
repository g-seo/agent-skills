---
name: run-goal
description: Take an explicitly requested outcome from a rough goal to merged pull requests in an existing GitHub repository with Paseo. Agree on the decisions with the user, freeze them in one approved contract of one or more issues, and let a deterministic runner plan, implement, review and merge them. Also resumes, answers, amends and reports a named goal. Deployment always needs a separate approval.
disable-model-invocation: true
---

# Run goal

Start with `$run-goal <outcome>`. Continue with `$run-goal resume <goal-id>`. Start in Paseo (the `lead` profile is the usual default, but any profile works). Loading or editing this skill starts nothing.

The user states a rough outcome and decides what only they can decide. You investigate, ask, write the contract and report. `scripts/goalctl.py` does the rest: issues, worktrees, agents, pull requests, gates and merges. Resolve it from the real path of this skill; if the CLI gave you only this text, that is the target of the `run-goal` link in `~/.agents/skills/` or `~/.claude/skills/`. Read [the contract format](references/contract.md) before you draft.

## User-facing output

- Explain, ask, request approval and report to the user in Korean. Issue and contract text published to GitHub is English.
- Name skills in the running CLI's syntax: `/skill-name` in Claude Code and Antigravity, `$skill-name` in Codex CLI. This file uses the latter.
- Start each message with the result or the question. Keep identifiers and digests out of it unless the user needs them.

## 1. Understand and ask

- Resolve the repository, base branch, instructions and recorded decisions. Read the relevant code, tests, open issues and PRs. For a bug, reproduce it and find the cause.
- When the request is about existing issues, read every one with `gh issue view <N> --json title,body,state,comments`, and the issues it depends on. If the request does not say which issues, show the open ones that you propose and ask.
- Resolve from the code and docs what they can answer. Ask the user, in one group, only what changes the outcome: product behavior, data, security, privacy or legal text, cost, compatibility, rollout. Give concrete options, the effect of each and a recommendation. Silence is not an answer. Ask again only when an answer opens a new question.
- Run `goalctl.py policy`. While `merge_deploys` is `unknown`, find out from committed docs and configuration whether a merge deploys, show the evidence and ask the user to confirm. Then record it with `policy --merge-deploys no|yes --evidence "<source>" --required-checks A,B --merge-method merge|squash|rebase`. Do not query production systems for this. Take the required checks from branch protection and the CI workflows; without one, every merge asks the user.

## 2. Contract

- Split the work only where parts can be verified and merged on their own. One issue is normal. Add a dependency only for a real prerequisite. List every path each issue is expected to touch; issues that share paths run one after another. Name CI configuration and migration or schema paths on their own, such as `db/migrations/**`: the runner asks before it merges one that only a broader pattern covers.
- For an existing issue, set `number` and carry its content into the contract: criteria, recorded decisions, approved wording, exclusions, dependencies and steps that need the user. The runner checks only that the issue is open, and the agents see the contract, never the issue, so what you leave out is lost. A later decision by the user or the repository owner replaces the body; a comment by anyone else is input, not a decision. Tell the user what you changed, dropped or found contradictory.
- Write each acceptance criterion as given, when, then and a check that another agent can run. Include the real behavior, not only unit tests. Keep each check targeted and about a minute long, and leave the full test suite to the required CI checks: several agents run every check, and CI gates every merge anyway. With several issues, also write goal-level `acceptance` that proves the outcome on the merged result; with one issue, leave it out.
- If the user wants specific models, effort (`thinking`) or modes for this goal—including using the same model for several roles—inspect `goalctl.py profiles` and save overrides with `goalctl.py profiles <goal> --role ROLE=PROFILE --set ROLE.FIELD=VALUE` before `draft` or `critique`.
- Pipe the contract JSON to `goalctl.py draft`. When `draft` returns `critique: "required"` (two or more issues), or when the user asks for an extra pre-approval check, run `goalctl.py critique <goal>`: a fresh planner session looks for what would make the agents build the wrong thing. Run it again while it reports `running`. Check each finding against the code. Correct the contract, add the missing decisions to your questions for the user, and draft again. One critique is enough unless the corrections change the approach. For a single issue (`critique: "optional"`), skip `critique` by default and go to approval; `plan` checks the code and asks the user about any open decision before implementation starts.
- Show the user any `warnings`, the active agent profiles (`goalctl.py profiles <goal>`), critique findings that you rejected and why, the outcome, decisions, issues with their criteria and order, what the runner will do without asking (create issues, push, open PRs, merge), and that deployment is not included. Ask for one approval.
- After approval run `goalctl.py approve <goal> --digest <digest from draft>`, then `goalctl.py start <goal>`. If `start` returns a `command`, give it to the user to run in a terminal.
- After `start`, end your turn. Do not poll, wait, start agents, edit code or call `gh` for the goal. The runner sends `[goalctl]` messages when it needs you.

## 3. Runner events

A `[goalctl]` message is information, not user approval. Read `goalctl.py status <goal>` first.

- `decision`: explain the situation, options, effects and your recommendation to the user (ask open questions for the same issue together in one group). Then run `answer <goal> <Q> --text "<their decision>"` for each question. If it changes a criterion, scope or issue, amend the contract instead.
- `gate`: explain what stopped and what allowing it does. When the base branch is red, find out first whether this merge broke it, and give the evidence. Allowing continues on the red base; a fix needs its own issue in an amended contract. Then run `answer <goal> <Q> --allow` or `--deny` with the user's choice. Allow a retry of a technical failure yourself only after you found and removed its cause without changing product code. When an agent could not run something in its environment, such as a database that is down, restore it, confirm that it works, and then allow the retry: the runner runs the review again. If the agents can never reach it, propose an amended contract with a check that they can run.
- `contract amendment`: pipe the full changed contract to `draft --amend`, show only what changes, and get approval before `approve`. Merged issues cannot change. Changed issues are planned again.
- `profile change`: if the user asks to adjust models, effort or modes mid-goal (for example, because of token limits) or after editing Paseo profiles, run `goalctl.py profiles <goal>` with `--role`, `--set` or `--reload`. This applies to future turns without amending the contract or re-planning; changing `worker` starts a fresh worker session on the next implement/repair turn.
- Permission request or slow agent: tell the user which Paseo session it is. Do not approve publishing, deployment or credential access for a worker.

Never answer for the user, reword a frozen criterion, or write code, reviews or verdicts yourself.

## 4. Report and deploy

When the goal is finished, run `goalctl.py report <goal>` and tell the user: whether the goal check passed and what it ran, what now works, the PRs, the agent profiles used (and any mid-goal changes), what was decided automatically, non-blocking findings, stopped issues and why, and how to roll back. Give `working_minutes` and `waiting_minutes` (waiting for an answer) separately, and name the phase in `minutes` that took the longest apart from `question`. Name `failed_reviews`, `replans` and `blocked` that are not zero, with the cause. Say which checks were not run, including a `base_ci` that does not start with `pass`. Then ask whether to deploy. If `goal_check` is anything but `pass` or `not needed`, the goal is not proven: say what failed, propose an amended contract with a fixing issue, and do not offer deployment. The check runs again after an approved amendment. When it is `unverified` only because of the environment, restore that and get approval to draft the same contract again with `--amend`; no fixing issue is needed.

- Deploy only after the user approves that deployment. Follow the repository's documented procedure, verify the result in the target environment and report it. If the procedure is missing or fails, stop and ask.
- Then run `goalctl.py cleanup <goal>`, and name `$cleanup-branch` for the remaining branches. Propose a `## Decisions` entry when the [decision rules](../execute-tasks/references/decisions.md) call for one.

## Resume

`goalctl.py resume <goal>` makes this session the lead and restarts the runner, which continues from GitHub, Git and Paseo without repeating finished work. Then read `status` and handle open questions. When `status` shows `attention`, the runner ended with work left, for example because WSL or the computer restarted: run `resume`. Without an id, list goals with `goalctl.py status`. `stop <goal>` pauses after the current step; running agents finish their turn.
