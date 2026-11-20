---
name: gpu-status
description: >
  여러 머신(jun·prime·prime2·prime4·tako·hangang)의 GPU 현황과 예약을 `dinnno gpu ls`로 모아
  사용자가 처리할 것부터 쉬운 말로 요약한다. 사용자가 "GPU 현황", "GPU 상황 어때", "예약 상황",
  "누가 뭐 돌려", "어디 비었어", "tako 요청 뭐 있어", "tako 예약해야 할 거 있어?", "언제 끝나"라고
  하면 반드시 이 스킬을 쓴다. 팀장이 run을 띄울 머신을 고를 때(`dinnno gpu where`)의 GPU 메모리
  기준표와 tako 웹 예약 요청(`dinnno gpu request`·`grant`) 흐름도 여기 있다. 이 머신 한 대의
  프로세스별 점유만 보려면 `dinnno res`, 데이터·workspace 위치는 `data-atlas` 스킬이다.
---

# gpu-status — 머신별 GPU 현황과 예약

GPU 장부는 머신마다 그 머신 안(`~/.dinnno/gpu/ledger.json`)에 있고, `dinnno gpu ls`가 ssh로
모아 보여준다. 출력은 길다. 사용자는 그것을 다 읽고 싶은 게 아니라 "내가 지금 손댈 게
있나, 어디가 비었나"를 알고 싶다. 그래서 요약은 사용자가 할 일부터 시작한다.

## 1. 현황 보고 (사용자가 물었을 때)

`dinnno gpu ls`를 돌리고(특정 머신만 물었으면 `dinnno gpu ls <머신>`) 다음 순서로 말한다.

1. **사용자가 처리할 것.** 없으면 "처리할 것 없음" 한 문장.
   - tako의 "예약 요청 (사용자 처리 대기)" 줄마다: 어느 프로젝트가, 몇 장 × 몇 G를, 언제부터
     언제까지, 왜. 사용자가 웹에서 예약한 뒤 알려 주면 팀장이
     `dinnno gpu grant <id> --gpu <번호들> [--until "YYYY-MM-DD HH:MM"]`로 장부에 옮긴다는 것도 한 줄.
   - "⚠ 예상 종료 지남"이 붙은 run: 프로젝트와 얼마나 넘겼는지. 멈춘 건지 길어진 건지는
     그 프로젝트 팀장이 확인할 일이라고 말한다. 끄는 것은 사용자 확인 뒤에만.
   - "장부밖" 점유: 장부에 없이 GPU를 쓰는 프로세스. 오래된 것(몇 시간 이상)이나 큰 것부터.
     다른 사용자의 프로세스면 그렇게 말한다(공용 tako에서는 흔하다).
   - 사용 종료 임박: 머리줄의 `사용 종료 … (D-N)`. D-3 이내면 그 머신에 남은 job과
     결과를 옮겨야 하는지 말한다.
   - 접속 실패한 머신.
2. **머신별 한두 문장.** 지금 빈 GPU와 여유 메모리, 돌고 있는 run의 프로젝트와 예상 종료,
   다가오는 예약. GPU 번호 나열보다 "prime2는 한 장이 haptic-play로 24일까지 차 있고 한 장은 비었다"처럼.
3. 사용자가 머신을 고르려는 중이면 §2의 기준표로 한 줄 추천.

장부 내용을 고치지 않는다. 보고만 한다.

## 2. 머신 고르기 — GPU 메모리가 1순위

run의 probe 최대 GPU 메모리(G)가 기준이다. 카드 한 장에 그 메모리가 들어가야 하고, 장부는
1.5배 여유가 있을 때 시작시킨다. CPU는 jun을 빼면 다 넉넉하다.

| probe 최대치 | 들어가는 머신 (카드) |
|---|---|
| 48G 초과 | prime4 (RTX PRO 6000 96G) 뿐. VLA 같은 큰 모델 full fine-tune은 무조건 여기 |
| 32~48G | prime4, tako (RTX 6000 Ada 48G) |
| 24~32G | prime2·jun (RTX 5090 32G), tako, prime4 |
| 24G 이하 | 위 전부 + prime (RTX 4090 24G) |

- 등급 경계는 `config/gpu_hosts.json`의 머신별 `gpus.mem`에서 나온다. 카드가 바뀌면 그 파일만 고친다.
- `dinnno gpu where --mem <probe 최대치> --hours <예상>`이 이 표를 실제 상태와 합쳐 보여준다.
  작은 카드 등급부터, 같은 등급 안에서는 지금 들어가는 쪽·줄이 짧은 쪽이 위다. 큰 카드는 큰 run 몫으로 남긴다.
- tako는 GPU당 300W 상한·느린 CPU다. 큰 env GPU 시뮬레이션 RL(env 수만 개)은 prime2 5090보다
  약 2.7배 느렸고, 작은 env RL은 비슷했다(2026-11-20 실측). 메모리가 32G 이하로 들어가는 큰 시뮬레이션은 5090을 먼저 본다.
- hangang은 Slurm(`sbatch`)이고 사용 종료일을 넘기는 job은 내지 않는다.

## 3. tako 예약 요청 흐름

tako는 사용자가 웹에서 예약한다. 팀장은 직접 예약할 수 없으니 요청을 장부에 남긴다.

1. 팀장: `dinnno gpu request --host tako --gpus N --mem G --from "YYYY-MM-DD HH:MM"|now --hours H --why "<plan과 이유>"`.
   `--why`에는 사용자가 판단할 수 있게 plan 이름과 왜 tako여야 하는지(메모리, 장수)를 쓴다.
   그리고 사용자에게 요청했다고 한 문장으로 알린다.
2. 사용자: 웹에서 예약하고 몇 번 GPU를 언제까지 잡았는지 알려 준다.
3. 팀장: `dinnno gpu grant <id> --gpu 2,3 [--until "YYYY-MM-DD HH:MM"]` → GPU마다 hold가 생긴다.
   그 뒤 그 GPU에서만 `dinnno gpu run --host tako --gpu <번호> …`로 띄운다(장부는 자기 프로젝트 hold 안에서만 시작시킨다).
4. 필요 없어지면 `dinnno gpu cancel --host tako <id>`. 요청은 원하는 시간대가 지나면 저절로 사라진다.

request는 tako(kind=manual)에만 낸다. 장부 머신은 `run`·`hold`, hangang은 `sbatch`.
