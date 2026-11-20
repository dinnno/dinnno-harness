---
name: harness
description: dinnno 연구 프로젝트(docs/RESEARCH_SPEC.md가 있는 레포)에서 세션을 시작할 때. 현황을 읽고 이번 세션의 단위 하나를 사용자와 확인한 뒤 plan → 실행 → done으로 닫는다. 일반 코딩 레포에는 쓰지 않는다.
---

# harness — 연구 세션 하나

이 스킬을 부른 세션이 이 프로젝트의 팀장이다(전역 규약 "팀장과 팀원"). 사용자가 따로 말하지 않아도 그렇다. 이 세션이 Fable이나 Astra면 팀장 모델(Opus 5.5, gpt-6-sol) 세션을 한 줄로 권하고, 사용자가 그대로 하라면 진행한다.

한 세션 = 한 단위. 단위는 가설 하나(experiment), 또는 init·spec이다. 단위 안에서는 plan → 실행 → done이 자연스럽게 흐르고, 다음 가설은 사용자가 새로 연다.

## 1. 진입

`dinnno check`를 실행한다(세션 시작 훅이 이미 `[dinnno]` 줄을 출력했으면 생략). 크기 경고, placeholder, 미동기 CHANGELOG, 미결 결정이 거기 나온다.

그다음 읽는다: `docs/RESEARCH_SPEC.md`(§1 thesis, §4 비교 축) · `docs/ARCHITECTURE.md` · `docs/progress.md`의 헤더·타임라인·Matrix와 미체크 결정 큐 · `docs/LEARNINGS.md`의 "현재 유효" 절 · 진행 중인 `docs/plans/plan_v{N}_*.md`. 옛 plan/done, 세션 로그, 이력 절은 필요한 항목만 grep한다. check가 50K 초과로 표시한 파일은 통째로 읽지 않는다. check가 "v4 이관 필요"로 알린 절이나 파일은 그 세션에서 신설을 제안한다.

새 프로젝트이거나 이 머신에서 처음 작업하면 `dinnno hosts <이 머신>`(workspace·데이터·env 위치, 디스크 여유)과 `dinnno data ls --project <프로젝트>`(이 프로젝트가 쓰는 데이터가 어느 머신에 있는지)를 본다.

## 2. 단위 확인 (사용자 confirm 한 번)

현황을 몇 문장으로 말하고 하나를 추천한다.

- **init** — placeholder 채우기. `docs/_GUIDE.md`의 인터뷰 규약대로 사용자 발화에서 끌어낸다.
- **spec** — thesis나 비교 축 변경. 사용자 소유 결정이라 초안은 제안일 뿐이다. 가설이 틀려서 바꾸는 것이거나, 연구가 다른 레포로 넘어가거나 멈추거나 끝나는 것이면 `pivot` 스킬로 한다.
- **experiment v{N}** — 새 가설 또는 진행 중 가설 이어가기.
- **loop** — 사용자가 명시적으로 원할 때만 `loop` 스킬.
- **원고** — 논문 원고 작업이면 plan/done 대신 `paper` 스킬로 간다. 진행은 `writing/README.md` 섹션 표에 남는다.

모호하면 추측하지 말고 묻는다. 세션 중 사용자가 새 아이디어를 말하면 `progress.md` 결정 큐에 💡 한 줄로 적는다. 기록이지 채택이 아니니 그 자리에서 평가하지 않는다.

## 3. experiment

**plan.** `docs/plans/_plan_template.md`를 복사해 `plan_v{N}_{slug}.md`를 쓴다. 이어가는 plan의 절 번호가 템플릿과 다르면 절 이름(게이트, 세션 로그, TODO)으로 대응한다. §3 게이트 표에 성공 기준을 실행 가능한 명령과 기대 출력으로 적는다. 완성되면 "이 plan으로 실행 시작?"을 추천안과 최강 대안 하나를 붙여 한 번 묻는다. 설계 결정이 크면 `plan-redteam` 스킬로 fresh 리뷰를 먼저 받을 수 있다.

**실행.** 파일 한두 개, 30분 안에 끝나는 변경은 팀장이 직접 한다(sj 계정 팀장은 `fanout`의 "sj 팀장" 규칙대로 작아도 prime pane에 넘긴다). 그보다 크거나 나눌 수 있는 plan §2의 변경은 `fanout` 스킬로 pane에 넘기고, 브리프에는 ARCHITECTURE와 plan 경로를 적는다. 회수한 몫은 plan §7 위임 대장에 한 줄씩 적고, 통합 후 합쳐진 상태에서 게이트나 테스트를 팀장이 한 번 돌린다. pane을 보내거나 긴 run을 시작할 때는 한 줄 알리고 진행한다. 긴 학습은 백그라운드로 돌리고 기다리는 동안 eval·plot·done 골격을 준비한다. plan §3 예산 안에서는 code-level 수정과 재실행을 묻지 않고 반복하되, 예산을 넘거나 수 시간 GPU가 드는 재실행은 먼저 보고한다. experiment-level 이상(발산, 가설 반증, 한 번 고친 뒤 재실패)은 원문 출력과 함께 보고하고 멈춘다.

**done.** `docs/done/_done_template.md`를 복사해 `done_v{N}.md`. `dinnno gates docs/plans/plan_v{N}_{slug}.md`(리뷰 파일 `*_codex.md` 말고 plan 본문) 결과가 §2의 근거다. done을 쓰면 그 자리에서 `close` 스킬의 1~3단계(게이트 실행, 이 대화를 모르는 검토자의 근거 확인, 반영)를 수행한다. 쓴 사람이 자기 결과를 검토하지 않는다는 원칙이라 close를 따로 부르지 않아도 한다. negative 결과는 kill이 아니다. 주장 범위와 실측 범위가 같은지, metric이 목표 품질과 같은 방향인지, seed×rollout이 그 효과를 감지할 수 있었는지, baseline·config·데이터가 깨끗한지 네 가지를 스스로 확인하기 전에는 "insufficient evidence"로 쓴다. kill과 thesis 변경은 사용자 결정이다. 다음 후보가 thesis 수정·무대 교체·중단 쪽이면 다음 단위로 `pivot`을 추천한다.

## 4. 위임과 모델

- 설계와 verdict는 이 세션이 하고, 팀원(pane·서브에이전트) 결과의 책임도 이 세션이 진다. 독립 검토는 팀장과 다른 모델로 받는다. 기본은 Astra(`dinnno review --with codex`)나 Fable(`dinnno review --with claude`)이다. 리뷰어에게는 파일 경로와 목표만 주고 이 세션의 결론은 주지 않는다.
- thesis, 비교 축, kill처럼 논문을 바꾸는 판단은 사용자에게 올린다. 더 큰 모델의 세션이 필요하다고 보이면 그렇게 말한다.
- 넓은 코드 탐색은 런타임의 read-only 탐색 서브에이전트에, PDF·대용량 로그 요약은 `dinnno review`에 맡긴다.
- 가설이 정체되면(연속 no-improve, 다음 후보 고갈) `research-second-brain` 스킬로 선행연구 힌트를 두세 개만 가져와 결정 큐에 💡로 둔다.

## 5. 종료

사용자가 "close/마무리"라고 하면 `close` 스킬. 아니어도 아래는 채운 뒤 끝낸다. 다음 세션은 이 대화가 아니라 이 파일들만 읽는다.

- plan §6 체크와 §5 로그 한 줄. §7 위임 대장에 통합 열이 빈 행이 없어야 한다. 남으면 done §3에 왜 통합 못 했는지 적는다.
- done을 쓴 단위면 `progress.md` 타임라인 행, Matrix 셀, 헤더(Stage, anchored commit).
- thesis나 방법론이 움직였으면 `RESEARCH_SPEC.md` §0 현재 방향.
- 미룬 결정은 `progress.md` 결정 큐에 한 줄.
- 영구 문서(plan, done, progress)에 `/tmp`나 세션 scratch 경로를 인용하지 않는다. 필요하면 프로젝트 경로로 복사한 뒤 인용한다.

종료 보고는 결론(수치 포함)을 먼저, 그다음 실제 한 것, 예상과의 차이, 다음 후보 두세 개.

## 런타임 메모

Claude `/harness`, Codex `$harness`, Grok `/harness`. 서브에이전트, 백그라운드 실행, 병렬 워크플로는 각 런타임의 것을 쓴다. Claude에서 30분 넘는 run을 시작하면 `/remote-control` 전환을 한 줄로 안내하고, 푸시 알림이 켜져 있으면 확인이 필요한 지점·run 완료·이상 발생 때 한 줄씩 보낸다.
