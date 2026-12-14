#!/bin/bash
# 칸 job 본체. Slurm이 이 파일을 spool로 복사하므로 위치는 LANES_ROOT로 받는다.
# 단일 노드는 기존처럼 exec하여 배치 USR1을 runner가 직접 받는다.
if [ "${LANE_NODES:-1}" -eq 1 ]; then
    exec "${LANES_PYTHON:-python3}" "$LANES_ROOT/bin/lane_runner.py" "$@"
fi

# B:USR1은 배치 셸에만 온다. 모든 runner는 같은 절대 deadline으로 멈춘다.
export LANE_DEADLINE_EPOCH=$(( $(date +%s) + LANE_TIME_S - LANE_STOP_MARGIN_S ))
echo "[lane$1] srun $LANE_NODES nodes, deadline $LANE_DEADLINE_EPOCH"
# --cpus-per-task가 없으면 task/affinity가 노드당 runner와 그 자식 run 전부를 코어 1개에 묶는다(12-14 lane12·13 실측).
srun --nodes="$LANE_NODES" --ntasks="$LANE_NODES" --ntasks-per-node=1 \
    --cpus-per-task="$SLURM_CPUS_ON_NODE" --cpu-bind=none \
    "${LANES_PYTHON:-python3}" "$LANES_ROOT/bin/lane_runner.py" "$@" &
step=$!
interrupted=0
trap 'interrupted=1' USR1
while :; do
    wait "$step"
    rc=$?
    if [ "$interrupted" -eq 1 ]; then
        interrupted=0
        if kill -0 "$step" 2>/dev/null; then
            continue
        fi
    fi
    break
done
if [ "$rc" -eq 0 ]; then
    "${LANES_PYTHON:-python3}" "$LANES_ROOT/bin/lane_runner.py" "$1" --finalize
fi
exit "$rc"
