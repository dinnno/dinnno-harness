---
name: close-pane
description: >
  프로젝트의 메인 팀장(그 프로젝트 herdr workspace의 첫 번째 tab, 제일 왼쪽 pane)이 자기 workspace의
  나머지 pane, 곧 팀장2·팀장3 같은 다른 팀장 세션과 fanout 팀원 pane과 fo- tab을 하나씩 확인하고,
  일이 끝난 것은 미루지 않고 닫는다. 사용자에게 묻거나 표를 보여 주지 않고, 닫은 뒤 한 줄로만 보고한다.
  사용자가 "pane 정리", "안 쓰는 pane 닫아", "pane 너무 많아", "tab 정리해", "fo- tab 치워",
  "팀원 pane 닫아", "팀장2 끝났으면 닫아", "다른 팀장들 뭐 해"라고 하면 반드시 이 스킬을 쓴다.
  사용자가 말하지 않아도 fanout 통합을 마친 턴(fanout §8), 세션 시작 훅이 닫을·확인할 pane을
  띄웠을 때, 세션 close 직전에 메인 팀장이 먼저 쓴다. 메인 팀장이 아닌 세션, 다른 프로젝트
  workspace의 pane, 세션 마감(`close` 스킬), herdr 자체 조작(`herdr` 스킬)에는 쓰지 않는다.
  herdr 안(HERDR_ENV=1)에서만 동작한다.
---

# close-pane — 메인 팀장이 끝난 pane 거두기

한 프로젝트에는 팀장 세션이 여럿일 수 있다. **메인 팀장은 그 프로젝트 herdr workspace의 첫 번째 tab,
제일 왼쪽 pane이다.** 나머지 팀장 세션은 팀장2·팀장3이고, fo- tab에는 fanout 팀원이 있다. 메인 팀장은
이 pane들이 몇 개든 각각 무엇을 하는지 알고 있어야 하고, 일이 끝난 pane은 팀장2든 팀원이든 직접
확인하고 닫는다. "내가 만든 게 아니니 남긴다"며 미루지 않는다. 미룬 pane은 아무도 닫지 않는다.

pane을 닫아도 잃는 것은 거의 없다. 팀원의 성과물은 `~/.dinnno/fanout/<FO>/<이름>/`의 brief·report에,
팀장2의 성과물은 레포의 plan·done·progress·커밋에 있다. 대화 기록은 닫을 때 남기는 session id로
`claude --resume <id>` 하면 다시 연다. 그래서 사용자에게 묻지 않는다.

## 1. 훑기

프로젝트 루트에서 실행한다. 메인 팀장이 아닌 세션에서 돌리면 한 줄로 거절하고 끝난다.

```bash
PS=~/Workspace/dinnno-research-wrapper/tools/dinnno-harness/skills/close-pane/pane_scan.py
python3 $PS scan            # 다른 이름이면 --project <이름>, 방치 기준은 --stale-hours (기본 24)
python3 $PS lead --project <이름>   # 어느 프로젝트든 메인 팀장 pane id
```

세션 시작 훅(`dinnno check`)은 메인 팀장 세션에만 `[dinnno] 메인 팀장: 닫을 pane N개, 확인할 pane M개`
줄을 띄운다. 그 줄을 보면 사용자 요청을 기다리지 말고 이 스킬을 바로 쓴다.

스크립트는 메인 팀장 자신을 뺀, 같은 workspace의 pane을 전부 나열한다. 다른 프로젝트의 pane은
나오지 않는다. 그쪽은 그 프로젝트 메인 팀장의 몫이다. 각 pane에 종류와 판정이 붙는다.

종류:
- fanout 팀원(`<FO>/<이름>`): `fo-<FO>` tab에 있고 `pane_id` 파일로 몫과 짝지어진 pane.
- `[fo?]`: fo- tab인데 fanout 기록과 짝이 안 맞는 pane(옛 이름 형식, 디렉토리 없음).
- `[팀장]`: 그 밖의 pane. 팀장2·팀장3 세션이나 agent 없는 빈 shell이다.

판정:
- `close`: fanout 팀원인데 통합이 끝났거나(ledger 통합 칸이 `대기`가 아님), 마지막 brief의 report가
  들어온 뒤 3시간 넘게 아무 파일도 안 바뀌었거나(`--answered-hours`), 대기인데 24시간 넘게
  그대로이거나, 이미 `pane_closed` 표시가 있다.
- `keep`: `working`·`blocked` 상태이거나 학습처럼 agent가 아닌 프로세스가 돌고 있다. 닫으면 일이나
  사용자 결정이 사라진다. 판정을 뒤집지 않는다.
- `judge`: 메인 팀장이 이번 턴에 읽고 정한다(§2). 팀장2와 `[fo?]` pane은 늘 여기로 온다.

## 2. judge 정하기 — 읽고, 이번 턴에 정한다

judge pane마다 화면을 읽는다. fanout 팀원이면 그 몫의 report와 ledger 행도 본다.

```bash
herdr pane read <pane_id> --source recent --lines 80
```

팀장2라면 그 화면에서 무슨 단위를 하고 있었는지, 마지막 턴이 어떻게 끝났는지를 본다. 필요하면 그
프로젝트의 `docs/progress.md`와 최근 plan·done도 본다. 그리고 바로 정한다.

닫는다:
- 마지막 턴이 끝맺음이다. 보고를 마쳤고, done을 썼거나 close를 했고, 사용자 답을 기다리는 질문이 없다.
- report가 들어왔고 남은 일이 메인 팀장의 대조뿐이다. 대조는 파일로 한다.
- 빈 shell이거나, 기록이 사라진 옛 fo- tab이고 화면에 진행 중인 일이 없다.
- ledger의 '유지' 메모에 적힌 이유(예: "P3 wiring 위해 유지")가 plan과 progress로 보아 이미 끝났다.

남긴다:
- 마지막 메시지가 사용자에게 결정을 묻고 있고 아직 답이 없다.
- 백그라운드 run이나 감시(Monitor, `run_in_background`)를 걸어 두고 결과가 오면 이어서 하겠다고 했다.
  foreground에 안 보여도 닫으면 그 감시가 죽는다.
- 이번 세션 안에 같은 팀원·팀장2에게 그 대화 맥락을 이어서 시킬 일이 메인 팀장에게 있다.
- 단위 중간이다. plan 실행 중이거나 다음 수를 이미 말해 두고 잠시 멈춘 상태다.

agent 상태가 `done`이면 사용자가 그 pane의 마지막 메시지를 아직 안 봤다는 뜻이다. 닫기 전에 그 메시지의
요지를 한 줄로 메인 팀장의 보고에 옮긴다. 사용자가 그 결론을 놓치지 않게 하려는 것이다.

## 3. 닫기

```bash
python3 $PS close <pane_id> [<pane_id> ...] --reason "v27wire 통합 끝"
```

`close`는 닫기 직전에 안전 조건(메인 팀장 자신, 다른 workspace, working·blocked, agent가 아닌 프로세스)을
다시 확인하고, 걸리면 닫지 않고 `kept`로 이유를 찍는다. 한 tab의 pane을 전부 닫게 되면 tab째로 닫는다.
닫기 전에 session id를 남긴다. fanout 팀원은 몫 디렉토리의 `pane_closed`에, 팀장2 같은 나머지 pane은
`~/.dinnno/closed_panes.log`에 적는다.

`herdr pane close`를 직접 부르거나 프로세스를 kill해서 pane을 없애지 않는다. 그렇게 하면 위 안전
확인과 기록을 건너뛰게 된다. 2026-11-03에는 부모 PID를 kill하다가 데스크톱 세션 전체가 로그아웃됐다
(fanout §4).

## 4. 보고

pane을 닫았다고 통합이 끝난 것은 아니다. ledger 통합 칸이 `대기`인 몫은 pane을 닫아도
`dinnno check`에서 계속 미회수로 나온다. 그 몫은 회수와 대조로 닫는다(fanout §6).

응답 끝에 짧게 알린다. 닫은 것은 개수로, 남긴 팀장2는 무엇을 하는 중인지 한 줄씩. 예:
"pane 6개 닫음(fo-v20·fo-v21 tab 통째로, 팀장2 wP:pG6은 v44 done까지 마친 상태라 닫음: 'v44 SR 0.62,
다음은 r2 설계'). 유지: 팀장3 wP:pH1은 v45 학습 감시 중, impl-spatial working."
닫을 것도 남긴 팀장2도 없으면 아무 말도 하지 않는다.
