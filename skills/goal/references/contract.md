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
- `number` reuses an existing open issue; otherwise the runner creates one.
- `touches` accepts paths, globs, directories ending in `/` and `shared:<name>` for a shared resource such as a migration sequence.
- Ids that start with `RISK-` are reserved for the runner.
- `draft` adds the repository policy. The digest covers both, so a later change needs a new approval.

## What the runner does

| Phase | Work | Leaves when |
| --- | --- | --- |
| waiting | Prerequisites merged, no shared paths, at most three active | `setup` |
| setup | Issue, worktree, lease, latest base | `plan` |
| plan | `planner`, read only, new session | `implement`, or a question |
| implement | `worker`, the only writer; repairs return to the same session | `publish` |
| publish | Push and PR | `ci` |
| ci | Required checks pass on the exact commit | `review`, or repair with the log |
| review | `reviewer` with the contract and diff only; later rounds by a new `re-reviewer` with the delta, open claims and affected criteria | `merge`, or repair |
| merge | One at a time | `verify` |
| verify | No deployment trace on the merge commit, and its CI finished | `merged` |

Merge needs all of: PR head equals the reviewed commit, required checks pass on it, every criterion and runner check `pass`, no blocking finding, no conflict and an unchanged contract. The user must also allow the merge when `merge_deploys` is not `no`, no required check is registered, or the diff changes CI configuration, a migration or a schema that `touches` does not name. When the base changed the same files, the branch takes the base and passes CI and review again.

When CI on the merge commit fails, remaining merges and new issues pause and the user is asked. When the repository runs no CI on the base branch, the report says `base_ci: not run`; the combined result of changes to different files is then untested.

Runner checks come from the diff, not from what agents report. The reviewer must give each one a status, and a missing status blocks.

| Id | Raised by |
| --- | --- |
| `RISK-CI` | CI configuration |
| `RISK-DATA` | Migration and schema files |
| `RISK-GUARD` | Code paths with words such as auth, secret or payment |
| `RISK-TESTS` | Deleted tests, removed test lines, added skips |
| `RISK-SCOPE` | Paths outside `touches` |

They match paths and names, so risky code in an ordinary file still depends on the reviewer.

Two failed repairs lead to one new plan. If that fails too, the issue and its dependents stop and the rest continues. Ordinary decisions are logged for the report. Only `data_loss`, `security`, `privacy_legal`, `cost`, `compatibility` and `contract_change` reach the user.

Agents run without GitHub login, push target, SSH or Railway token. This limits accidents; it is not a sandbox. The deployment check detects a trace after the first merge and pauses the rest; it cannot prevent that first one.

## Profiles

`planner`, `worker`, `reviewer` and `re-reviewer` come from `daemon.agentProfiles` in the Paseo configuration and are copied into the goal at approval. A missing profile is an error. `lead` is the profile of this conversation.

## State

`<git common dir>/agent-workflow/goals/<goal>/` holds `contract.json`, `state.json`, `events.jsonl` and agent replies. Only the runner writes `state.json`. The runner is a `systemd-run --user` service, so it outlives the conversation.
