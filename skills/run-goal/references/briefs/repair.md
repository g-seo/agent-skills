# Repair issue {{key}} (#{{number}}) of {{repo}}

Continue in `{{cwd}}` on `{{branch}}`. First run `pwd && git rev-parse HEAD`; HEAD must be `{{sha}}`. The same limits apply as before: no push, PR, merge, deploy or remote change.

## Findings
{{findings}}

## Acceptance criteria (frozen)
{{acceptance}}

## Decisions (frozen)
{{decisions}}

## Notes
{{notes}}

## Work
1. For each behavior finding, first add a test that fails because of it and run it. Then fix the cause, not only the reported input. Check the other callers and forms of the same problem.
2. If a finding is wrong, prove it with a run and leave the code as it is. Record the proof in `tests`.
3. Change only what the findings need. Run the affected criteria's checks, the tests of the changed code and the fast lint and type checks, commit, and leave the worktree clean. CI checks that gate the merge: {{ci}}. Leave the full test suite to them, unless this says `none` or a finding is about it. For a failed CI check, run only the part that failed.

`start_sha` is `{{sha}}`. Reply with exactly one JSON object in the same format as your previous result (`status`, `cwd`, `start_sha`, `head_sha`, `summary`, `tests`, `real_check`, `decisions`, `question`) and nothing else.
