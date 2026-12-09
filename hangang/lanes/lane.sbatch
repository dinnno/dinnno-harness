#!/bin/bash
# 칸 job 본체(얇은 실행 스크립트). sbatch 옵션은 lanelib.sbatch_argv가 명령줄로 준다(-c/--mem/task 수 없음:
# 한강 단일 노드 GPU 잡 규칙). Slurm이 이 파일을 spool로 복사하므로 위치는 LANES_ROOT로 받는다.
# exec라서 Slurm의 USR1(--signal=B:USR1@...)이 lane_runner.py에 바로 간다.
exec "${LANES_PYTHON:-python3}" "$LANES_ROOT/bin/lane_runner.py" "$@"
