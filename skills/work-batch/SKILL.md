---
name: work-batch
description: Coordinate an explicitly requested Paseo batch from a desired outcome or fixed GitHub issue selection through decision-complete issues, parallel Sol worktrees, pinned Opus review, verified stacked PR publication and authorized merges. Neon owns coordination. Resume a named batch from its local ledger. Use work-issue for manual single-issue work.
disable-model-invocation: true
---

# Work Batch

Use in Neon in Paseo. Start with `$work-batch <desired outcome or issue selection>` or resume with `$work-batch resume <batch-id>`. Loading or editing the skill does not start a batch. Use [the execution contract](references/execution.md) for ledger commands, handoffs and external effects. Resolve bundled and sibling scripts from the real path of this skill.

## User-facing output

- Explain, ask, request approval and report in Korean. Use English for GitHub titles, bodies and evidence comments unless explicitly directed otherwise.
- Name skills in the current CLI's syntax, `/skill-name` in Claude Code and `$skill-name` in Codex CLI. This file uses the latter.
- Report the batch ID and each issue's outcome with links and current evidence. While working, report changed states and blockers.

## 1. Investigate and agree

- Resolve the repository, target branch, contribution rules and available verification environments. Read contracts, code, tests, issue templates and likely duplicate issues/PRs. For a bug, pin the observed revision and establish a reproducible symptom and causal evidence. For features and maintenance, establish current and desired behavior, affected boundary and material constraints.
- Track each applicable material decision with its answer or authoritative source. Ask grouped questions before implementation only for unresolved product behavior or design, including migration, compatibility, access or rollout when they change the outcome. Present concrete options, tradeoffs and a recommendation when there is a meaningful choice. Silence is not a decision. Continue independent investigation while waiting.
- Split into independently verifiable issues yourself. Use `Depends on: #N` for actual prerequisites and use the analysis behind `$order-issues` for the graph. Overlapping edits may need sequencing but do not alone justify stacked PRs. Write each English issue with scope, decisions, acceptance IDs and checks (setup, input, action, observable assertion), evidence, dependencies and out-of-scope items. Include a real behavior check or a specific reason it does not apply.
- Present the proposed fixed targets and intended external actions together. Record the user's approval for the targets and each explicitly granted action. Enter the exact issue payloads in the batch ledger or reference durable copies before authorized recording. Use existing matching issues and add missing acceptance or verification details when authorized. Obtain confirmed issue numbers before dispatch. Resolve an issue selector once and retain the approved result on resume.

## 2. Precheck and dispatch

- On the target branch's pinned SHA, run every acceptance check for already-resolved candidates. Save evidence per criterion and recheck the target before authorized closure. Reuse an existing PR only after confirming its identity, diff, base and full coverage at its actual SHAs. Track it without creating a competing PR. Where another owner controls it, observe it or obtain authority before changing it.
- Claim one `taskctl` worktree per active issue and dispatch each ready independent issue to its own Sol Paseo session. Neon controls scope, dependencies, allocation, evidence, publication and merge. Sol writes all product code. Never turn a blocked or uncertain dispatch into a second writer. Do not use the manual `$work-issue` as a worker.
- For a dependency chain, start the child at the verified parent head and target the parent branch in its PR. Publish the lower PR before the upper PR. Where multiple prerequisites cannot be represented by one ancestry chain or one verified same-repository base, wait for the other prerequisite(s) to land on target. Do not copy prerequisite changes across stacks.
- Sol runs the approved tests and actual behavior checks, commits, and records whole-plan evidence for the exact base/head. Publish passing layers as they become available. Start one independent Opus 5.5 review for each published pair. Return confirmed defects, relevant CI failures and merge conflicts to the original Sol. Re-verify repairs and affected descendants and replace stale review/CI evidence when either SHA or base identity changes.

## 3. Merge and resume

- Continuously process completed workers, repairs, reviews and CI while dispatching other ready issues. Wait in bounded intervals only when no independent step is ready. Hold only the affected dependency chain for a missing product decision, scope change, permission, environment or uncertain effect. Routine in-scope fixes do not require another decision.
- With merge authority, freshly verify every remaining layer and prefer a verified native whole-stack merge. With verified lack of whole-stack support, merge bottom-up and verify retargeting, diff, receipts, review and CI again before any further merge. Check that merges reached target and that each issue's full scope is satisfied before closure.
- Resume by batch ID from the same Git repository. Reconcile active Paseo IDs, pending remote writes and leases before dispatch or retry. Finish once each approved target is merged, verified on target, or has a specific blocker and independent work is exhausted. Without merge or close authority, retain eligible PRs or closure evidence and report the missing grant.
