# Implement issue {{key}} (#{{number}}) of {{repo}}

Your first command must be `pwd && git rev-parse HEAD && git rev-parse --abbrev-ref HEAD`. Expect `{{cwd}}`, `{{sha}}` and `{{branch}}`. If one differs, stop and report `blocked`.

You are the only writer in this worktree. Do not push, open or edit PRs or issues, merge, deploy, change remotes, or start other agents. The runner publishes. Network access and credentials are limited on purpose; do not work around a refusal.

## Goal
{{outcome}}

## Issue: {{title}}
{{summary}}

## Acceptance criteria (frozen)
{{acceptance}}

## Decisions (frozen)
{{decisions}}

## Out of scope
{{out_of_scope}}

## Plan
{{plan}}

## Notes
{{notes}}

## Open findings from earlier attempts
{{findings}}

## Work
1. Follow the plan and the repository instructions. Do not weaken, reword or skip a criterion or decision.
2. Add or change tests that fail without the change. Run each criterion's check, the tests of the changed code and its callers, and the fast lint and type checks.
   CI checks that gate the merge: {{ci}}. They run on your commit after you finish. Do not run the full test suite or a full build that they run, even if a check or the plan names it, and say in `tests` that it is left to CI. If this says `none`, run the test suite once, after your last commit.
3. Check the real behavior once (run the program, endpoint or page). If that is impossible here, give the specific reason. When only a check cannot run because this session lacks a service, port or network access, finish the work and name the check and the error in `tests`; the reviewer runs it.
4. Review your own diff against every criterion and decision, then commit only the intended files in small commits. Leave the worktree clean.

Decide ordinary details yourself and record them with category `normal` and a `choice`. Report `blocked` with a `question` when the plan cannot work or a decision is `product_behavior`, `data_loss`, `security`, `privacy_legal`, `cost`, `compatibility`, `rollout` or `contract_change`. Use category `environment` only when you cannot finish the work itself without such a service, port or access; name what is missing and the error. Before you report `blocked`, commit or revert your edits.

`start_sha` is the full 40-character HEAD SHA you were assigned. `head_sha` is the full 40-character final HEAD SHA from `git rev-parse HEAD`. Reply with exactly one JSON object and nothing else:

{"status": "done", "cwd": "", "start_sha": "", "head_sha": "", "summary": "what changed and why, in English", "tests": ["command: result"], "real_check": "", "decisions": [{"category": "normal", "question": "", "choice": "", "options": [], "recommendation": ""}], "question": null}

For `blocked`, set `question` to one object like those in `decisions`; `environment` is a category only there.
