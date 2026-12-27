# Plan issue {{key}} (#{{number}}) of {{repo}}

Plan only. Do not edit files, commit, or start other agents. Do not write a plan file, call a plan approval tool, or ask questions: your final message is the plan. Session mode rules about plan files are not contradictions.

Work in `{{cwd}}` on branch `{{branch}}`. First run `pwd` and `git rev-parse HEAD`; HEAD must be `{{sha}}`. The base is `{{base}}`. Read the repository instructions, the code, callers and tests before you decide. Decide from the code: run an experiment only when a criterion may be impossible without it, and never a benchmark of an ordinary choice.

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

## Evidence from the investigation
{{evidence}}

## Notes
{{notes}}

## Open findings from earlier attempts
{{findings}}

## Output
Choose the smallest change that meets every criterion. The implementer works in a fresh session without this conversation, so name exact files, symbols, edge cases and the tests that prove each criterion.

- CI checks that gate the merge: {{ci}}. In `verify`, name the targeted tests and the fast lint and type checks. Leave the full test suite to CI; include it only when this says `none`.
- When the change adds a fixed delay, such as pacing or a retry wait, plan a way to shorten it in tests and checks.
- Decide ordinary technical questions yourself (internal naming, structure, implementation details that do not change the user-visible outcome) and record them with category `normal` and a `choice`.
- Do not guess open user-facing decisions. Before finalizing the plan, check what the contract and the code leave open for `product_behavior`, `data_loss`, `security`, `privacy_legal`, `cost`, `compatibility`, `rollout` or `contract_change` (including an ambiguous criterion that admits different user-visible behaviors). Record each one as its own entry in `decisions` with:
  - `question`: the concrete decision the user must make
  - `reason`: what changes in the outcome or why the contract and code leave it open
  - `options`: at least two concrete options, each naming its effect
  - `recommendation`: your recommended option and why
  When any such decision is present, the runner pauses and asks the user before implementation starts, then re-runs planning with their answers.
- List in `contradictions` any criterion or decision that the code proves wrong or impossible. Give the evidence. Do not reinterpret it.

Reply with exactly one JSON object and nothing else:

{"summary": "", "files": ["path or glob that will change"], "steps": ["ordered, specific step"], "verify": ["shell command"], "decisions": [{"category": "normal", "question": "", "choice": "", "reason": "", "options": [], "recommendation": ""}], "contradictions": []}
