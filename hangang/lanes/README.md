# 한강 차선(lanes)

2026-12-14~31 한강을 세 프로젝트가 한 계정으로 나눠 쓰는 도구. 칸(동시 job) 5개를 AnyDexRetarget 3 : haptic-play 1 : WrenchPlay 1로 나눈다. 칸 하나가 job 하나이고, job은 24h마다 스스로 다시 제출된다. job 안에서는 GPU마다 run을 줄 세워 돌린다. 프로젝트는 `sbatch`를 하지 않고 자기 줄에 run 항목만 넣는다.

| 파일 | 역할 |
|---|---|
| `lanectl.py` | CLI. jun에서 부르면 ssh(ControlMaster)로 한강 쪽 사본에 넘긴다 |
| `lanes-keeper.service` | jun의 systemd 사용자 서비스. keeper가 종료되면 30초 뒤 재시작 |
| `lane_runner.py` | 칸 job 한 구간: 슬롯 채우기, 산출물로 끝 판정, 구간 끝 저장·재제출 |
| `lanelib.py` | 공용: 설정, 줄·상태 파일, 프로세스 추적, Slurm 호출, 회수 목록 |
| `lane.sbatch` | 단일 노드는 runner를 exec, 멀티노드는 srun으로 노드마다 runner 하나 실행 |
| `config.example.json` | 설정 틀. `lanectl init`이 `~/.dinnno/hangang/lanes/config.json`으로 복사 |
| `tests/` | 가짜 Slurm·ssh로 하는 모의 운영: `python3 -m unittest discover -s hangang/lanes/tests -v` |

## 팀장용 사용법

run 항목 하나 = JSON 하나. 넣기: `lanectl add --project <프로젝트> -f run.json` (jun에서 실행. 같은 이름은 다시 쓸 수 없다).

```json
{
  "name": "xhand_s0",
  "cwd": "/appsdata/<ID>/AnyDexRetarget",
  "cmd": "bash scripts/hg_train.sh configs/v44_xhand_sdf_200_rb30gpu_s0.yaml",
  "resume_cmd": "bash scripts/hg_resume.sh configs/v44_xhand_sdf_200_rb30gpu_s0.yaml",
  "out": "runs/v44_xhand_s0",
  "gpu_mem_gb": 70, "ram_gb": 12, "hours": 11, "max_hours": 30,
  "done_check": "compgen -G 'runs/v44_xhand_s0*/final' > /dev/null",
  "save_check": "find runs -maxdepth 2 -path 'runs/v44_xhand_s0*/stop*' -newermt @$LANE_STOP_SENT_AT | grep -q .",
  "on_stop": "signal",
  "watch": {"cmd": "python scripts/hg_early_stop.py runs/v44_xhand_s0", "every_min": 30, "stop_exit": 10},
  "retries": 1,
  "collect": [{"dest": "jun:/home/jun/.../runs/hangang/{run}/", "include": ["**/train.log", "latest:**/step*"], "when": "always"}]
}
```

| 키 | 필수 | 뜻 |
|---|---|---|
| `name`, `cmd` | ✔ | 이름(영숫자·`._-`), 처음 띄울 셸 명령. `cwd`에서 `bash -c`로 돈다. 기본 `cwd`는 `{hg}/<프로젝트>` |
| `gpu_mem_gb`, `ram_gb` | ✔ | probe 최대치. 칸은 GPU 메모리·GPU당 run 수·노드 RAM 안에서만 run을 같이 둔다 |
| `resume_cmd` | | 두 번째부터 띄울 명령(구간 이어받기·실패 재시도). 없으면 `cmd`를 그대로 다시 낸다(haptic-play처럼 같은 명령·같은 output_dir로 잇는 프로젝트). 도구는 config를 건드리지 않는다 |
| `done_check` | | 종료 코드 0이면 끝. **프로세스가 안 죽어도**(Isaac Kit 멈춤) 이것만 통과하면 그룹에 SIGKILL하고 끝낸다. 없으면 프로세스 종료 코드 0이 끝 |
| `fail_check` | | 0이면 실패로 보고 끈다. `max_hours`(구간 합산 실행 시간) 넘어도 실패. done 없이 프로세스가 끝나도 실패 |
| `retries` | | 실패 뒤 다시 띄울 횟수(기본 1, `resume_cmd`로) |
| `on_stop` | | 구간 끝(24h−20분): `signal`(기본, `stop_signal` 기본 USR1을 보내고 `save_check` 통과 또는 프로세스 종료까지 최대 10분 기다린 뒤 SIGKILL) 또는 `kill`(바로 SIGKILL, 주기 ckpt로 잇는 프로젝트) |
| `save_check` | | 저장 끝 확인. 시간 안에 안 되면 SIGKILL하고 다음 구간에서 `resume_cmd`가 마지막 ckpt로 잇는다 |
| `watch` | | `every_min`분마다 `cmd`, 종료 코드가 `stop_exit`(기본 10)이면 그 run을 끄고(`watch_stop`, 끝) 슬롯에 다음 run. 주기는 run 단위로 센다: 재개하면 마지막 watch(`state.json`의 `last_watch_t`, 없으면 run 첫 시작)에서 `every_min` 뒤, 단 재개 뒤 `warmup_min`(기본 20, `every_min` 이하)은 기다린다 |
| `collect` | | 이 run만의 회수 규칙(없으면 설정의 프로젝트 규칙). `include`는 out 기준 glob, `latest:<glob>`은 가장 최근 것 하나만. `when: done`은 끝난 run에서 한 번만 |
| `hours`, `max_hours` | | 예상 학습 시간과 누적 실행 시간 상한. 둘 다 주면 새 `add`는 `max_hours >= hours × 1.1`일 때만 받는다 |
| `out`, `env`, `note` | | 출력 경로(cwd 기준, 회수 기준점), 추가 환경변수, 메모 |

예상 학습 시간이 8시간이면 상한은 최소 8.8시간이다. 시작과 재개, 저장에 쓸 시간이 길면 더 넉넉히 잡는다. 10%는 최소 여유이며 완주를 보장하지 않는다. `hours`만 주면 상한이 생기지 않고 `max_hours`만 주면 그대로 적용된다. 기존 run은 바뀌지 않는다. 실행 중인 runner는 다음 launch에서 entry를 다시 읽는다. timeout 뒤 `retry`해도 이전 구간의 시간이 남으므로 상한과 체크포인트를 먼저 확인한다.

명령이 받는 환경변수: `CUDA_VISIBLE_DEVICES`(그 run의 GPU 하나), `LANE_OUT`, `LANE_RUN`, `LANE_PROJECT`, `LANE_LAUNCH`(fresh/resume/retry), `LANE_ATTEMPT`, `LANE_RUN_SEGMENT`, `LANE_FIRST_START`(이 run이 처음 시작한 epoch, 구간이 바뀌어도 그대로 — 체인 전체 종료 시각을 스스로 재는 프로젝트용), `LANE_SEGMENT_END`(이번 구간 저장 신호 시각), 검사 명령에는 `LANE_STOP_SENT_AT`(Lustre의 초 단위 mtime에서 같은 초에 만든 저장물도 잡도록 신호 epoch의 직전 정수 초).

자기 체인 종료 시각(예: 첫 시작 + max_wall_seconds)에 스스로 끝내는 프로젝트는, 그렇게 끝난 상태도 `done_check`가 통과하게 적는다. 아니면 "done 없이 종료"로 실패 처리되어 재시도된다.

그 밖: `lanectl status`(칸별 주인·빌린 프로젝트·슬롯별 run·줄 길이·GPU-시간), `lanectl rm P NAME`(대기면 빼고, 돌고 있으면 끔), `lanectl retry P NAME`, `lanectl collect [--project P] [--dry-run]`.

## 운영(wrapper)

- 칸 소유와 빌려주기는 설정의 `lanes`(`owner`, `lend_to`). 슬롯이 빌 때마다 주인 줄을 먼저 보고, 비었을 때만 `lend_to` 순서로 빌려준다. 주인 run이 줄에 있는데 자리가 없으면 기본 `reclaim: true`가 빌린 run을 필요한 수만큼 저장·중지하고 자기 프로젝트 줄 앞(prio 0)에 돌려보낸 뒤 주인 run을 즉시 시작한다. `reclaim: false`로 끌 수 있다. 가장 최근에 시작한 run부터 고르고, 선점된 run은 같은 칸에 다시 빌려 오지 않는다. 멀티노드에서는 주인 줄 표를 예약해 run 하나에 여러 노드가 동시에 선점하지 않게 한다. 선점 이력은 `lanectl status`의 최근 선점과 `status --json`의 `preempted_by`·`preempted_at`에 표시된다.
- 한 GPU에 싣는 run 수는 전역 `max_runs_per_gpu`, 칸마다 다르게 하려면 그 칸에 `"max_runs_per_gpu": N`. 어느 쪽이든 run이 신고한 `gpu_mem_gb` 합이 카드를, `ram_gb` 합이 노드를 넘으면 싣지 않는다. 바뀐 값은 다음 칸 job부터 먹는다(job은 시작할 때 설정을 읽는다).
- 전역 `nodes_per_job`은 기본 1이고 칸마다 덮어쓸 수 있다. 2 이상이면 한강 필수 조건인 `sbatch -N k --exclusive`로 노드를 받고 `srun`이 노드마다 runner 하나를 띄운다. 각 runner는 자기 노드의 GPU와 RAM 안에서 줄을 나눠 가져간다. `status`의 GPU 슬롯은 노드 이름을 함께 표시한다. 배치 셸이 모든 runner 종료 뒤 한 번만 다음 구간을 제출한다. 이미 실행 중인 단일노드 job은 그대로 끝나고 다음 job부터 새 노드 수를 쓴다.
- 멀티노드에서 줄이 비고 모든 노드에 실행 중인 run이 없으면 `idle_exit_s` 뒤 runner들이 종료한다. 다른 노드가 학습 중이면 빈 노드의 runner는 새 run을 받을 수 있게 기다린다. Slurm은 job 중 노드 일부를 반환하지 못하므로 전체 유휴일 때 job을 끝내 할당을 돌려준다.
- jun에서 `lanectl keep`을 하나 띄워 둔다(코드·설정 올리기, 2분마다 tick, 매일 `collect_hour`시에 회수). 칸은 스스로 재제출하므로 ssh 소켓이 끊겨도 돈다. 재제출이 한도에 막히거나 job이 죽으면 keeper가 다음 tick에 다시 낸다.
- 일일 회수는 별도 스레드에서 실행하므로 전송 중에도 tick과 상태 캐시 갱신이 계속된다. 같은 `state_dir`에서는 수동 회수와 일일 회수에 같은 잠금을 쓴다. 일일 회수가 반환한 뒤 시작일과 성공 건수를 `last_collect.json`에 쓴다. 예외로 중단되면 다음 정상 tick에 다시 시도한다. `keep --once`는 회수가 끝날 때까지 기다린다.
- runner는 매 tick에 칸 상태 파일(단일 노드 `state.json`, 여러 노드 `state-node<rank>.json`)의 `updated`를 갱신한다. job이 살아 있어도 같은 job과 노드의 이 시각과 해당 run의 상태 갱신이 모두 `runner_stale_s`(기본 900초) 이상 멈추면 tick이 다시 확인하고 이어받기 줄 앞에 넣는다. job이 사라지거나 갱신이 멈춰 고아로 확인된 run에 `lanectl rm`의 `CANCEL` 파일이 있으면 줄에 넣지 않고 `cancelled`로 확정한다. 칸 상태가 없거나 읽히지 않으면 이 판정을 보류한다. 긴 검사나 공유 파일시스템 지연으로 살아 있는 run이 중복 실행되지 않도록 정상적인 최장 갱신 간격보다 크게 설정한다.
- 원격 `lanectl --here` 명령은 `remote_timeout_s`(기본 240초)에 종료를 요청하고 10초 뒤 강제 종료한다. 로컬 SSH는 60초 더 기다린다. keeper의 배포나 tick이 실패하면 다음 접속 간격을 두 배씩 늘려 최대 10분까지 기다리고, 성공하면 `keeper_every_s`로 돌아간다.
- 설정을 바꾸면 다음 원격 명령 때 한강 사본도 바뀐다(도는 job은 다음 구간부터).
- `lanectl hold N` / `release N`: 칸 재제출을 막는다/푼다.

### jun에서 setsid keeper를 systemd로 전환

1. 검토한 코드와 unit이 아래 운영 경로에 있는지 확인한다. 시작과 자동 재시작 때마다 이 경로의 코드와 설정을 한강으로 배포한다. SSH ControlMaster가 연결돼 있고 디스크에 여유가 있을 때 먼저 unit만 준비한다.

   ```bash
   cd /home/jun/Workspace/dinnno-research-wrapper/tools/dinnno-harness/hangang/lanes || exit
   mkdir -p ~/.config/systemd/user ~/.dinnno/hangang/lanes
   install -m 0644 lanes-keeper.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user is-active lanes-keeper.service
   ps -eo pid,args | awk '$2=="python3" && $3=="lanectl.py" && $4=="keep" && NF==4'
   ```

2. 서비스가 이미 active면 전환을 중단한다. setsid 프로세스가 한 개일 때만 위 출력의 PID를 아래에 입력한다. `pgrep -f`는 명령 문자열이 들어간 자기 셸까지 잡을 수 있다.

   ```bash
   read -r -p '기존 setsid keeper PID: ' pid
   readlink -f "/proc/$pid/cwd"
   ps -p "$pid" -o pid,args
   ps --ppid "$pid" -o pid,args
   ```

   경로가 위 운영 경로이고 명령이 정확히 `python3 lanectl.py keep`인지 다시 확인한다. 회수와 tick이 끝나 자식 프로세스가 없는 시점에 확인한 keeper PID 하나에만 SIGTERM을 보낸다. `ps -eo pid,args | awk '$2 ~ /(^|\/)python3$/ && /lanectl[.]py keep/'`로 기존 keeper가 사라졌음을 확인한 뒤에만 다음 단계로 간다.

3. 서비스를 시작한다. 전환 후 수동 setsid 실행은 중단한다.

   ```bash
   systemctl --user enable --now lanes-keeper.service
   systemctl --user status lanes-keeper.service
   tail -n 10 ~/.dinnno/hangang/lanes/{keep,keeper}.log
   stat ~/.dinnno/hangang/lanes/status.json
   ```

   서비스의 MainPID와 `keeper.log`의 시작 PID를 맞춰 보고 다음 정상 tick에서 캐시 갱신을 확인한다. 표준 출력과 오류는 기존 `keep.log`에 이어 쓴다. 디스크 오류가 나면 가능한 경우 `keeper.log`에 남기고 재시도한다. 디스크가 가득 차면 로그도 빠질 수 있다. 서비스 상태와 캐시 갱신 시각을 함께 확인한다. 수동 운영으로 돌아갈 때는 `systemctl --user disable --now lanes-keeper.service` 후 프로세스가 사라진 것을 확인한다.
