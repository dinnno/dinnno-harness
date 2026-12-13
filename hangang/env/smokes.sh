#!/bin/bash
# 프로젝트별 학습 1스텝 smoke(BOARD §4 ⑦을 컨테이너 안 명령으로 옮긴 것). first_hour.sh가 source한다. 직접도 쓴다:
#   source smokes.sh; smoke_anydex <variant> <venv> <code> <outdir>
# variant: default | norender | novulkan (kit_shim) | icdbind (cexec가 ICD를 직접 bind, kit은 default)
# 끝 판정은 프로세스 종료가 아니라 산출물로 한다. AnyDex는 학습이 끝나도 Kit 종료에서 멈추고 SIGTERM을 무시하므로
# (BOARD §4 AnyDex ⑦) 산출물이 나온 뒤 GRACE초 기다려 안 끝나면 프로세스 그룹에 SIGKILL을 보낸다(SIGTERM은 보내지 않는다). 결과는 <outdir>/result.txt.
# 필요한 환경변수: SIF, BINDS(데이터·출력 폴더), 프로젝트별 HP_RUN_ROOT(haptic-play)
SMOKES_HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GRACE=${GRACE:-60}

# watch_run <outdir> <timeout초> <done 판정 명령(문자열)> -- <명령...>
# setsid로 새 프로세스 그룹에서 띄우고, done이 참이 되면 GRACE초 안에 스스로 끝나는지 본 뒤 남아 있으면 SIGKILL.
watch_run() {
    local out=$1 to=$2 done_cmd=$3; shift 4
    mkdir -p "$out"
    setsid "$@" < /dev/null > "$out/stdout.log" 2>&1 &
    local pid=$! t0=$SECONDS st=TIMEOUT exitmode=- rc=-
    while kill -0 "$pid" 2>/dev/null; do
        if eval "$done_cmd"; then st=DONE; break; fi
        [ $((SECONDS - t0)) -ge "$to" ] && break
        sleep 5
    done
    if ! kill -0 "$pid" 2>/dev/null; then
        wait "$pid"; rc=$?; exitmode=self
        eval "$done_cmd" && st=DONE
    else
        local t1=$SECONDS
        while kill -0 "$pid" 2>/dev/null && [ $((SECONDS - t1)) -lt "$GRACE" ]; do sleep 2; done
        if kill -0 "$pid" 2>/dev/null; then
            # SIGTERM은 보내지 않는다: Kit 종료 중 SIGTERM이 carb 단정 대화창(입력 대기)을 띄워 멈춘다(r3 실측)
            kill -KILL -- "-$pid" 2>/dev/null; exitmode="SIGKILL(완료 뒤 ${GRACE}s 안에 안 끝남)"
            wait "$pid" 2>/dev/null; rc=killed
        else wait "$pid"; rc=$?; exitmode=self; fi
    fi
    echo "status=$st exit=$exitmode rc=$rc wall=$((SECONDS - t0))s" | tee "$out/result.txt"
    [ "$st" = DONE ]
}

_cx() { bash "$SMOKES_HERE/cexec.sh" "$@"; }   # <variant> <venv> <python 인자...>

# AnyDex ⑦: teacher smoke, 390 iteration. 완료 = 진행바 390/390 + run-dir/final/flashsac.pt 저장 끝.
# 진행바는 stdout이 아니라 run-dir/train.log로 간다(FDR이 stdout·stderr를 복제). 390/390 뒤에도 최종 평가·final/ 저장이
# 1~4분 이어진다. 그 사이에 SIGTERM을 보내면 Kit이 carb 단정 오류("Recursion not allowed … Press ABORT/RETRY/IGNORE")를
# 내고 입력을 기다리며 멈춘다(r3 실측) — 그래서 진행바가 아니라 final/ 저장 완료 메시지를 기다린다.
ANYDEX_CFG=${ANYDEX_CFG:-configs/v44_xhand_sdf_200_rb30gpu_s0.yaml}
smoke_anydex() {
    local v=$1 venv=$2 code=$3 out=$4
    cd "$code" || return 2
    watch_run "$out" "${SMOKE_TIMEOUT:-1200}" \
        "[ -s '$out/run/final/flashsac.pt' ] && grep -q 'Successfully saved checkpoint .* at .*/final' '$out/run/train.log' 2>/dev/null" -- \
        bash "$SMOKES_HERE/cexec.sh" "$v" "$venv" -m src.fdr_ext.hand_port.train "$ANYDEX_CFG" --smoke --run-dir "$out/run" --override num_env_steps=100000
}

# AnyDex 요청(addendum1): 학습 중 USR1 → stop<N>/(망 + replay buffer) 저장 → 프로세스가 스스로 끝나는가.
# chain.sbatch와 같은 규약: 배치 셸이 python 프로세스에 USR1을 전달한다. 여기서는 컨테이너 안 python pid에 직접 보낸다.
usr1_anydex() {
    local v=$1 venv=$2 code=$3 out=$4
    cd "$code" || return 2
    mkdir -p "$out"
    setsid bash "$SMOKES_HERE/cexec.sh" "$v" "$venv" -m src.fdr_ext.hand_port.train "$ANYDEX_CFG" --smoke --run-dir "$out/run" \
        --override num_env_steps=2000000 > "$out/stdout.log" 2>&1 &
    local pid=$! t0=$SECONDS
    until [ "$(grep -c '^\[train\] step' "$out/run/train.log" 2>/dev/null)" -ge 2 ] || ! kill -0 "$pid" 2>/dev/null \
          || [ $((SECONDS - t0)) -ge 900 ]; do sleep 5; done
    local py; py=$(pgrep -g "$pid" -f 'src.fdr_ext.hand_port.train' | while read -r p; do
        [ "$(ps -o comm= -p "$p")" != starter ] && grep -q python "/proc/$p/cmdline" 2>/dev/null && echo "$p"; done | tail -1)
    echo "usr1 → pid $py (pgid $pid) at $((SECONDS - t0))s" | tee "$out/result.txt"
    kill -USR1 "$py"
    local t1=$SECONDS
    while kill -0 "$pid" 2>/dev/null && [ $((SECONDS - t1)) -lt 600 ]; do sleep 2; done
    if kill -0 "$pid" 2>/dev/null; then kill -KILL -- "-$pid"; echo "exit: 600s 안에 안 끝남 → SIGKILL" | tee -a "$out/result.txt"
    else wait "$pid"; echo "exit: 스스로 끝남 rc=$? ($((SECONDS - t1))s)" | tee -a "$out/result.txt"; fi
    { grep -E 'SIGUSR1|graceful stop' "$out/stdout.log"; find "$out/run" -maxdepth 3 -name 'stop*' -exec du -sh {} \; ;
      find "$out/run" -name 'resume_state.json' -exec cat {} \; ; } 2>&1 | tee -a "$out/result.txt"
    find "$out/run" -maxdepth 3 -name 'stop*' | grep -q .
}

# haptic-play ⑦: kh·ks 각 4 epoch. 완료 = <output_dir>/0_<h>_hangang_smoke/nn/periodic_ep_000004.pth.
# 코드 루트(<code>)의 configs/v11/hangang_smoke_<h>.yaml을 output_dir만 <out>/<h>로 바꾼 사본으로 돌린다(원본은 안 고친다).
smoke_haptic_play() {
    local v=$1 venv=$2 code=$3 out=$4 h rc=0
    : "${HP_RUN_ROOT:?HP_RUN_ROOT(손 config·물체 캐시가 있는 run 루트)}"
    for h in ${HP_HANDS:-kh ks}; do
        mkdir -p "$out/$h"
        rm -rf "$out/$h/run"   # 이미 있으면 이어 학습으로 들어간다(BOARD §4 haptic-play ⑦)
        # 손 config는 한강용(*_hg.yaml: urdf·usd가 run 루트 상대 경로) 사본으로 바꾼다(haptic-play 요청 12-11, 커밋 28ed250부터 있음)
        sed -E -e "s#^output_dir:.*#output_dir: $out/$h/run#" \
            -e 's#^hand_config: configs/hands/(kistar_hand_v6real|kistar_son_v6)\.yaml#hand_config: configs/hands/\1_hg.yaml#' \
            "$code/configs/v11/hangang_smoke_$h.yaml" > "$out/$h/smoke_$h.yaml"
        ( cd "$code" && PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True APPTAINERENV_HP_RUN_ROOT="$HP_RUN_ROOT" \
          APPTAINERENV_PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True \
          watch_run "$out/$h" "${SMOKE_TIMEOUT:-2400}" \
            "ls '$out/$h/run'/0_${h}_hangang_smoke/nn/periodic_ep_000004.pth >/dev/null 2>&1" -- \
            bash "$SMOKES_HERE/cexec.sh" "$v" "$venv" -u scripts/run_anygrasp.py --config "$out/$h/smoke_$h.yaml" --mode train ) || rc=1
    done
    return $rc
}
