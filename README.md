# agent-skills

신규 프로젝트 설계, 기존 프로젝트 유지보수, 오픈소스 기여를 위한 에이전트 스킬 모음이다. Codex CLI와 Claude Code에서 같은 `skills/` 원본을 같은 흐름으로 사용한다.

기존 프로젝트의 작업은 `$goal`로 시작한다. 대략적인 목표를 말하면 에이전트가 필요한 결정만 묻고, 한 번 승인받은 뒤 이슈 생성부터 병합까지 자동으로 진행한다. 배포는 따로 승인받는다.

## 설치

`skills/`의 각 스킬을 두 CLI의 전역 스킬 경로에 심볼릭 링크로 연결한다. 기존 항목은 덮어쓰지 않는다.

```bash
cd ~/src/agent-skills
for dir in ~/.agents/skills ~/.claude/skills; do
  mkdir -p "$dir"
  for skill in skills/*/; do
    name=$(basename "$skill")
    [ -e "$dir/$name" ] || [ -L "$dir/$name" ] || ln -s "$PWD/skills/$name" "$dir/$name"
  done
done
```

- 요구 사항: Git, Python 3.10 이상, GitHub CLI(`gh auth login`). `$goal`은 Paseo와 아래 프로필이, `$explain-diff`는 Notion MCP가 필요하다. Linux, macOS, WSL에서 동작한다. systemd가 없으면 `$goal`의 실행기를 터미널에서 직접 실행한다.
- 호출: Codex는 `$skill-name`, Claude Code는 `/skill-name`. 아래 예시는 Codex 표기다. `$goal`과 `$explain-diff`는 직접 호출할 때만 실행된다.
- Codex는 작업할 저장소의 루트에서 실행하고, commit과 worktree 생성 및 `$create-pr`의 `git push -u` 승인 요청을 위한 규칙 파일을 한 번 설치한다. Push와 PR 게시는 `$create-pr`에 대한 명시적 요청이 필요하다.

```bash
mkdir -p ~/.codex/rules
sed "s|@AGENT_SKILLS@|$PWD|g" templates/codex/agent-workflow.rules > ~/.codex/rules/agent-workflow.rules
```

## 스킬

| Skill | 역할 |
| --- | --- |
| `$goal` | 대략적인 목표를 계약으로 합의하고 이슈 생성, 계획, 구현, 리뷰, 병합까지 진행한다. |
| `$plan-tasks` | 승인된 Issue나 계획 하나를 순차 Task로 나눈다. |
| `$execute-tasks` | Task를 하나씩 구현, 검증, commit한다. |
| `$create-pr` | 검증된 브랜치를 push하고 PR을 만든다. |
| `$repair-pr` | PR의 리뷰 지적, conflict, CI 실패를 고친다. |
| `$cleanup-branch` | 병합이 확인된 브랜치와 worktree를 정리한다. |
| `$explain-diff` | PR 전 변경을 설명하는 Notion 학습 페이지를 만든다. |
| `$init-project` | `PROJECT_BRIEF.md`로 신규 프로젝트의 PRD와 아키텍처를 설계한다. |
| `$contribute` | 지정한 upstream Issue 하나의 기여 방안을 설계한다. |
| `$write-ste` | 기술 문서와 Issue, PR 문구를 명확하게 다듬는다. |

## 사용 흐름

### 기존 프로젝트: `$goal`

Paseo의 `lead` 프로필로 대화를 열고 목표를 말한다.

```text
$goal 목록에서 선택한 필터가 새로고침 후에도 유지되게 해줘.
$goal resume <goal-id>
```

```text
① 대화   에이전트가 조사하고 필요한 결정만 모아서 묻는다
② 계약   결정, 완료 기준, 이슈(1개 이상)를 보여 주고 한 번 승인받는다
③ 배정   실행기가 이슈와 worktree를 만든다. 독립이면 동시에, 의존하거나 같은 파일을 쓰면 차례로
④ 계획   planner가 최신 base에서 이슈별 계획을 세운다
⑤ 구현   worker가 구현, 테스트, 커밋한다
⑥ PR     실행기가 push하고 PR을 만든 뒤 CI를 기다린다
⑦ 리뷰   구현에 참여하지 않은 reviewer가 계약과 diff만 보고 판정한다. 실패하면 같은 worker가 고친다
⑧ 병합   조건을 모두 채운 PR을 하나씩 병합하고, 기다리던 이슈를 시작한다
⑨ 보고   결과, 자동 결정, 남은 지적, 롤백 방법을 보고한다
⑩ 배포   사용자가 승인하면 저장소 문서의 절차로 배포한다
```

- 데이터 손실, 보안, 개인정보·법적 문구, 비용, 호환성, 계약 변경에 해당하는 결정만 사용자에게 묻는다. 그 이슈와 후속 이슈만 멈추고 나머지는 계속한다.
- 병합 조건: 리뷰한 커밋과 PR 커밋이 같고, 그 커밋에서 필수 CI가 통과하고, 모든 완료 기준이 확인되고, 차단 지적과 충돌이 없고, 계약이 바뀌지 않았을 것.
- 병합이 곧 배포인 저장소이거나 알 수 없으면 병합 전에 묻는다. 병합 커밋에 예상 밖 배포 흔적이 생기면 나머지 병합을 멈춘다. 첫 병합의 배포 자체를 막지는 못한다.
- 상태 관리, 대기, GitHub 작업은 스크립트가 한다. 모델은 계획, 구현, 리뷰에만 쓴다. 실행기는 대화 세션이 끝나도 계속 돌고, 다시 시작해도 이슈, PR, 작업자를 중복해서 만들지 않는다.
- 모델은 Paseo의 에이전트 프로필에서 바꾼다. 진행 중인 목표는 승인 당시 설정을 유지한다.

| 프로필 | 역할 | 기본 모델 | 추론 강도 | 모드 |
| --- | --- | --- | --- | --- |
| `lead` | 대화, 계약, 보고, 배포 | Gemini 4 Neon | high | auto |
| `planner` | 이슈별 계획 | Opus 5.5 | high | plan |
| `worker` | 구현, 수리 | GPT-6.2 Sol | medium | auto-review |
| `reviewer` | 첫 리뷰 | Opus 5.5 | high | auto |
| `re-reviewer` | 수정분 재리뷰 | Opus 5.5 | medium | auto |

[계약 형식과 실행기 동작](skills/goal/references/contract.md)

### 기존 이슈를 수동으로 처리

```text
$plan-tasks <Issue URL> → $execute-tasks <plan 경로> → $create-pr → (병합 후) $cleanup-branch
```

- Issue마다 worktree(`.worktrees/issue-<N>`)와 브랜치가 따로 있다. 다른 세션이나 목표가 점유한 이슈는 시작하지 않는다.
- 세션이 멈춰도 commit과 진행 기록은 남는다. `$execute-tasks`를 같은 plan으로 다시 실행하면 이어간다.
- 먼저 병합된 PR 때문에 conflict가 생기면 `$repair-pr <PR>`로 고친다.

### 신규 프로젝트

[PROJECT_BRIEF.template.md](templates/PROJECT_BRIEF.template.md)로 `PROJECT_BRIEF.md`를 준비한다.

```text
$init-project PROJECT_BRIEF.md를 바탕으로 PRD와 아키텍처를 설계하자.
$plan-tasks 승인된 docs/PRD.md와 docs/ARCHITECTURE.md로 Task를 작성해.
$execute-tasks docs/TASKS.md를 실행해.
$create-pr
```

### 오픈소스 기여

```text
$contribute https://github.com/OWNER/REPO/issues/123
$plan-tasks <$contribute가 알려 준 CONTRIBUTION_PLAN.md 경로>
$execute-tasks <TASKS.md 경로>
$create-pr
```

계획과 Task 파일은 upstream 저장소의 Git 추적 밖에 저장된다.

### 결정 기록

독립 세션이 이전의 중요한 결정을 뒤집거나 실패한 위험한 접근을 반복하지 않도록, 대상 저장소의 `AGENTS.md`에 `## Decisions` 섹션을 둔다. 두 CLI가 세션마다 자동으로 읽는다.

```markdown
## Decisions
- [2026-11-09] 401에서는 토큰을 한 번만 갱신한다. 반복 재시도 금지. Why: 인증 서버 장애 (#12)
```

- 어기면 치명적인 결정만 한 줄씩 기록한다. 진행 상황이나 일반 스타일 규칙은 기록하지 않는다.
- `$goal`과 `$plan-tasks`는 요청이나 계획이 항목과 모순되면 멈추고 묻는다. `$execute-tasks`는 위험한 실패나 새 결정을 발견하면 항목을 제안한다.
- 항목은 그 결정을 만든 Issue 브랜치에서 사용자 승인 후 추가, 변경, 삭제되고 코드와 함께 병합된다. 대체된 항목은 지운다.
- 규칙: [decisions.md](skills/execute-tasks/references/decisions.md). 항목이 20개를 넘으면 별도 저장소로 옮길지 검토한다.

### 선택 기능

- PR 전에 변경을 복습하려면 `$explain-diff`를 실행한다. 학습 자료일 뿐 검증이나 승인을 대신하지 않는다.

## 스킬 선택 평가

[evals/skill-selection/](evals/skill-selection/)은 Claude Code가 요청에 맞는 스킬을 고르는지 측정한다. 지표는 [METRICS.md](evals/skill-selection/METRICS.md), 결과는 [REPORT.md](evals/skill-selection/REPORT.md)에 있다. 기준선은 40개 요청 × 3회에서 120/120이다. 스킬을 제거하며 32개로 줄인 현재 데이터는 아직 측정하지 않았다([CHANGELOG.md](evals/skill-selection/CHANGELOG.md)).

```bash
python3 -m unittest discover -s evals/skill-selection/tests -p 'test_*.py' -v   # 단위 테스트, CLI 호출 없음
python3 evals/skill-selection/run_eval.py --preflight --out /tmp/preflight.jsonl # 실제 1회 사전 점검
python3 evals/skill-selection/run_eval.py --out evals/skill-selection/results/<name>.jsonl
python3 evals/skill-selection/score.py evals/skill-selection/results/<name>.jsonl
```

- `run_eval.py`는 저장소 밖의 빈 Git 저장소에서 `claude -p`를 실행하고 첫 `Skill` 호출을 기록한다. 이 checkout의 `skills/`를 측정하도록 `--setting-sources project`로 `~/.claude/skills`를 제외한다.
- 첫 실행 뒤에는 요청과 기대값을 바꾸지 않는다. 바꿔야 하면 `evals/skill-selection/CHANGELOG.md`에 이유를 기록한다.

## 규칙

- Issue 생성·닫기, push, PR 생성, 댓글, merge에는 사용자 승인이 필요하다. `$goal`은 승인된 계약 범위에서 병합까지 진행하며, 배포는 포함하지 않는다.
- 계획 스킬은 코드를 구현하지 않는다.
- 사용자의 작업을 자동으로 reset, clean, stash하지 않는다.
- 스킬이 사용자에게 하는 설명, 질문, 승인 요청, 보고는 한국어로, GitHub에 게시하는 제목과 본문은 영어로 쓴다.
- 스킬이 다음에 실행할 스킬을 안내할 때는 실행 중인 CLI 표기(Claude Code `/skill-name`, Codex `$skill-name`)를 쓴다.
