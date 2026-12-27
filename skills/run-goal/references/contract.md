# Contract and runner

## Contract JSON

Pipe it to `goalctl.py draft` (no file needed). All fields are required unless noted. Unknown fields are refused.

```json
{
  "goal": "short-kebab-id",
  "title": "One line",
  "outcome": "What is true when this is done",
  "repo": "owner/name",
  "base": "main",
  "decisions": [{"id": "D1", "question": "", "answer": "", "source": "user, or file:line"}],
  "evidence": ["path:line or command -> fact the planner needs"],
  "open_questions": [],
  "acceptance": [{"id": "GOAL-1", "given": "", "when": "", "then": "", "check": "how to see the outcome with every issue merged"}],
  "permissions": {"issues": true, "push": true, "pr": true, "merge": true, "deploy": false},
  "issues": [{
    "key": "A",
    "title": "area: change",
    "summary": "Problem and intended result",
    "number": null,
    "acceptance": [{"id": "AC-1", "given": "", "when": "", "then": "", "check": "command or exact steps"}],
    "out_of_scope": [],
    "depends_on": [],
    "touches": ["src/area/**"]
  }]
}
```

- `open_questions` must be empty. `deploy` must be false. `merge: false` asks before each merge.
- Top-level `acceptance` proves the outcome of the whole goal on the merged result. It is required with two or more issues. With one issue, leave it out: the review checks the issue's criteria before the merge, and nothing else is merged with it.
- A `check` is a targeted command that ends in about a minute. Three or more agents run it. Do not name the full test suite, a full build or anything else that the required CI checks run: they already gate every merge.
- When the change adds a fixed delay, such as pacing or a retry wait, ask in the criterion for a way to shorten it, or every check waits for it.
- `number` reuses an existing open issue; otherwise the runner creates one. The runner does not read or edit the text of an existing issue, and agents have no GitHub login: put everything they need from it in `summary`, `acceptance`, `out_of_scope`, `depends_on` and `decisions`.
- `touches` accepts paths, globs, directories ending in `/` and `shared:<name>` for a shared resource such as a migration sequence.
- `approve` refuses a first contract with two or more issues until `critique` has returned a result for a draft of this goal (`critique: "required"`). A single-issue contract skips `critique` by default (`critique: "optional"`), because `plan` checks the code and asks the user about open decisions before implementation starts. A corrected draft needs no second critique, and neither does an amendment.
- Ids that start with `RISK-` are reserved for the runner.
- `draft` adds the repository policy. The digest covers both, so a later change needs a new approval.

## What the runner does

| Phase | Work | Leaves when |
| --- | --- | --- |
| waiting | Prerequisites merged, no shared paths, at most three active | `setup` |
| setup | Issue, worktree, lease, latest base | `plan` |
| plan | `planner`, read only, new session | `implement`, or a question |
| implement | `worker`, the only writer; repairs return to the same session | `publish` |
| publish | Push and PR | `review` |
| review | `reviewer` with the contract and diff only, while CI runs (once per plan; repairs and base syncs skip re-review and go to `ci`) | `ci`, or repair, which includes a CI check that is already red |
| ci | Required checks pass on the exact commit | `merge`, or repair with the log |
| merge | One at a time | `verify` |
| verify | No deployment trace on the merge commit, and its CI finished | `merged` |

Merge needs all of: the PR was reviewed on its current plan, PR head equals the commit the runner pushed, required checks pass on it, no conflict and an unchanged contract. The user must also allow the merge when `merge_deploys` is not `no`, no required check is registered, the diff changes CI configuration, a migration or a schema that `touches` does not name, a repair after a failed review made no new commit, or post-review changes leave any runner check unpassed or touched again. When the base changed the same files, the branch takes the base and passes CI again.

When CI on the merge commit fails, remaining merges and new issues pause and the user is asked. When the repository runs no CI on the base branch, the report says `base_ci: not run`; the combined result of changes to different files is then untested. The runner does not wait for the base CI when it would only repeat the PR: the merge left exactly the content of the PR head commit, every PR check passed on it without a skip, and no other workflow started. `base_ci` then says so.

## Time

`report` splits the total into `working_minutes` and `waiting_minutes`, the time in which a question was open and nothing else could run. It gives the minutes of each issue by phase; `ci` there is only the wait that is left after the review. `failed_reviews`, `repairs`, `replans`, `blocked` and `turns` count the whole run, including the part before an amendment; `repairs` includes the return of a merge conflict to the worker, and `blocked` counts how often a worker or reviewer could not go on. The runner reports an agent turn that runs for over 30 minutes.

Runner checks come from the diff, not from what agents report. The reviewer must give each one a status, and a missing status blocks.

| Id | Raised by |
| --- | --- |
| `RISK-CI` | CI configuration |
| `RISK-DATA` | Migration and schema files |
| `RISK-GUARD` | Code paths with words such as auth, secret or payment |
| `RISK-TESTS` | Deleted tests, removed test lines, added skips |
| `RISK-SCOPE` | Paths outside `touches` |

They match paths and names, so risky code in an ordinary file still depends on the reviewer.

A criterion with status `pass` must carry evidence; otherwise the reviewer is asked again. Status `environment` means that the check could not run because the session lacks a service, port or network access. It never passes and never goes to the worker as a finding: real findings are repaired first and reviewed again, and when only the environment is left, the runner asks. After `--allow`, the review runs again. A worker that cannot finish for the same reason is asked about at once, without a new plan.

When every issue is merged, a new `reviewer` session checks the goal-level `acceptance` on the final base. The result is `pass`, `fail`, `unverified`, `not run` (an issue stopped or the user declined to continue) or `not needed` (no goal-level criteria). An approved amendment repeats it.

Two failed repairs lead to one new plan. If that fails too, the issue and its dependents stop and the rest continues. Ordinary decisions are logged for the report. Only `product_behavior`, `data_loss`, `security`, `privacy_legal`, `cost`, `compatibility`, `rollout` and `contract_change` reach the user; a planner question for the user must include at least two concrete options and a recommendation.

Agents run without GitHub login, push target, SSH or Railway token. This limits accidents; it is not a sandbox. The deployment check detects a trace after the first merge and pauses the rest; it cannot prevent that first one.

## Profiles

`planner` (also the critique), `worker` and `reviewer` (also the goal check) are read by default from `daemon.agentProfiles` in the Paseo configuration and copied into the goal at approval. `lead` is the usual profile for the conversation, but any profile works.

Only `provider` is required on a profile; `model`, `modeId` and `thinkingOptionId` are optional, and omitted values leave the corresponding `paseo run` flag unset so Paseo uses the provider default. Roles may share the same provider and model (including `worker` and `reviewer`): independence comes from separate sessions, throwaway worktrees and context isolation. Using a read-only mode (`plan`, `read-only`) on `worker` or `reviewer` produces a warning in `profiles` and `draft`.

Use `goalctl.py profiles [goal]` to inspect resolved profiles, available Paseo profiles and warnings, or to override roles for one goal before approval or mid-run without amending the contract:

- `--role ROLE=PROFILE`: map `planner`, `worker`, `reviewer` or `all` to any named Paseo profile.
- `--set ROLE.FIELD=VALUE`: override `provider`, `model`, `mode` or `effort` (`thinking`) for a role or `all`. Set an optional field to `""`, `-` or `unset` to clear it; literal `default` is preserved.
- `--reload`: reload base profiles from current Paseo configuration (before applying any `--role` or `--set` in the same command).
- `--reset`: revert to current Paseo defaults (and remove pre-approval overrides).

Pre-approval overrides apply to `critique` and are copied into `state.json` at `approve`. Mid-goal updates go through the runner inbox, apply to future turns (in-flight turns finish normally), and clear retry backoff; changing `worker` starts a fresh worker session on the next implement/repair turn. Active profiles appear in `status` and `report`.

## State

`<git common dir>/agent-workflow/goals/<goal>/` holds `contract.json`, `state.json`, `events.jsonl` and agent replies. Only the runner writes `state.json`. The runner is a `systemd-run --user` service, so it outlives the conversation but not a restart of WSL or the computer. `status` then shows `attention`, and `resume` continues.
