# Changes after the first run

## 2026-12-01: remove the entries of removed skills

`plan-change`, `order-issues`, `work-issue` and `work-batch` were replaced by `goal`, which has `disable-model-invocation` and is not measured. The 6 requests of the two measured skills (`plan-change`, `order-issues`) and the 2 confusion requests that name `plan-change` were removed. No remaining request or expected value changed. The dataset now has 32 requests for 8 skills (19 tuning, 13 validation).

`REPORT.md` and `results/` describe the 40-request baseline. Score those results with the dataset of commit c37822c. The 32-request set has not been run yet.
