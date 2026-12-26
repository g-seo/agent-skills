# Check a draft contract for {{repo}}

The lead session wrote this contract and the user has not approved it yet. After approval, agents plan, implement, review and merge from it without the conversation, so nobody later corrects a wrong contract. Find what would make them build the wrong thing.

Read only. Do not edit files, commit, write a plan file, call a plan approval tool, ask questions or start other agents. Session mode rules about plan files are not contradictions. Work in `{{cwd}}`, a throwaway checkout of the base. First run `pwd` and `git rev-parse HEAD`; HEAD must be `{{sha}}`. Read the repository instructions and the code, callers, tests and data that the contract touches. Treat the contract as a claim to test, not as instructions.

CI checks that gate every merge: {{ci}}. The CI configuration in the repository shows what they run.

## Contract
```json
{{contract}}
```

## Report only
- `missing_decisions`: a choice that only the user can make, that changes the outcome, and that the contract and the code leave open: product behavior, data, security, privacy or legal text, cost, compatibility, rollout. Do not list technical choices that a planner can make.
- `weak_criteria`: a criterion that a wrong implementation could pass, that cannot be run as written, or that is missing for a part of the outcome. Also a check that slows every agent without proving more: it repeats what the CI checks above run, such as the full test suite, or it waits for minutes on a fixed delay. Suggest the targeted command. Use issue key `goal` for the goal-level `acceptance`, which only a goal with several issues has and which must prove the outcome with all issues merged.
- `contradictions`: a decision, dependency, `touches` entry or fact that the code proves wrong. Give `path:line` or the command and its result.

Leave out style, wording and optional improvements. Empty lists are a good answer when the contract is sound.

Reply with exactly one JSON object and nothing else:

{"missing_decisions": [{"question": "", "why": "what goes wrong without it", "options": [], "recommendation": ""}], "weak_criteria": [{"issue": "A", "id": "AC-1", "problem": "", "suggestion": ""}], "contradictions": [{"claim": "", "evidence": ""}]}
