#!/bin/bash
# 한강 첫날 점검(세 프로젝트 공용, W1). 단계마다 PASS/FAIL과 실패 시 다음 수를 찍고 $OUT/summary.txt에 남긴다.
# AnyDexRetarget docs/notes/hangang/first_hour.sh(12-07 초안)를 넓힌 것: 공용 SIF 하나 + 프로젝트별 venv.
#
#   한강 로그인 노드:  bash first_hour.sh login                 (OS·glibc·apptainer·큐·디스크·외부 망)
#   한강 GPU 노드:     bash first_hour.sh submit                (아래 node 단계를 Slurm 규칙대로 sbatch)
#                      또는 srun -p natStr --gres=gpu:1 -t 60 --comment="$HG_COMMENT" --pty bash first_hour.sh node
#   x86 리허설(prime2): HG_LOCAL=1 bash first_hour.sh node       (Slurm 없이 같은 node 단계)
#
# node 단계: 1 GPU·드라이버 → 2 호스트 Vulkan ICD → 3 컨테이너 안 Vulkan(--nv) → 4 프로젝트별 torch CUDA
#            → 5 프로젝트별 physx_probe(default→norender→novulkan→icdbind) → 6 프로젝트별 학습 1스텝 smoke(smokes.sh)
# 한강 Slurm 규칙(Touch4D 10월 실측 + 12-14 지침서): 큐 natStr(혁신지원, GH200 4장/노드, 카드당 HBM 96G), /scratch/$USER·/appsdata/$USER 아래에서만 제출, --comment 필수,
#   단일 노드 GPU 잡에 -c/--mem/--ntasks 금지(GPU 수에 비례해 자동 할당), 로그인 노드 GPU는 못 쓴다.
set -u
STAGE=${1:?login | node | submit}
HERE=$(cd "$(dirname "$0")" && pwd)
ARCH=$(uname -m)
HG=${HG:-/appsdata/$USER}                                    # 12-13 결정: 입력물·출력은 /appsdata(15일 자동 삭제 없음)
SHARED=${SHARED:-$HG/shared}                                 # BOARD §2: $HG/shared
SIF=${SIF:-$SHARED/sif/isaac-sim_5.1.0_$([ "$ARCH" = aarch64 ] && echo arm64 || echo amd64).sif}
PROJECTS=${PROJECTS:-"anydex haptic-play"}                   # WrenchPlay는 haptic-play 스택(BOARD §4)
HG_PARTITION=${HG_PARTITION:-natStr}
HG_COMMENT=${HG_COMMENT:-field=robotics;appl=pytorch}
OUT=${OUT:-$SHARED/logs/first_hour/$(date +%m%d_%H%M)}
mkdir -p "$OUT"
module load apptainer 2>/dev/null   # 한강: apptainer는 module load 해야 PATH에 보인다(12-14 로그인 노드 실측)
# venv 위치: 프로젝트마다 VENV_<이름>(대문자, - → _)로 덮어쓴다. 기본은 BOARD §2 배치.
venv_of() { local v="VENV_$(echo "$1" | tr a-z- A-Z_)"; [ -n "${!v:-}" ] && echo "${!v}" && return
            case $1 in anydex) echo "$HG/AnyDexRetarget/venv";; haptic-play) echo "$HG/haptic-play/venv";; *) echo "$HG/$1/venv";; esac; }
code_of() { local v="CODE_$(echo "$1" | tr a-z- A-Z_)"; [ -n "${!v:-}" ] && echo "${!v}" || echo "$HG/$1/code"; }

N_PASS=0; N_FAIL=0
say()  { echo "[first_hour] $*" | tee -a "$OUT/summary.txt"; }
pass() { N_PASS=$((N_PASS+1)); say "PASS  $1"; }
fail() { N_FAIL=$((N_FAIL+1)); say "FAIL  $1"; say "      다음 수: $2"; }
warn() { say "WARN  $1"; say "      참고: $2"; }
# Vulkan은 관문이 아니다(prime2 r4·r6 실측): ICD를 가려 vkCreateInstance가 실패해도 GPU PhysX와 세 프로젝트 학습 smoke가
# 같은 속도로 돈다. 그래서 2·3단계는 WARN만 내고, 판정은 5단계 physx_probe와 6단계 smoke로 한다.

if [ "$STAGE" = submit ]; then
    case "$PWD" in /scratch/*|/appsdata/*) ;; *) echo "한강은 /scratch/\$USER·/appsdata/\$USER 아래에서만 제출된다: cd $HG" >&2; exit 2;; esac
    # -c/--mem 넣지 않는다(단일 노드 GPU 잡 거부 사유). GPU 1장, 1시간.
    sbatch -p "$HG_PARTITION" --gres=gpu:1 -t 01:00:00 -J first_hour --comment="$HG_COMMENT" \
        -o "$OUT/slurm-%j.out" --export=ALL,SHARED="$SHARED",SIF="$SIF",OUT="$OUT",PROJECTS="$PROJECTS" \
        --wrap "bash $HERE/first_hour.sh node"
    echo "결과: $OUT/summary.txt (squeue -u $USER 로 진행 확인)"; exit 0
fi

if [ "$STAGE" = login ]; then
    say "0. 로그인 노드 $(hostname) $ARCH"
    { head -2 /etc/os-release; ldd --version | head -1; } 2>&1 | tee -a "$OUT/summary.txt"
    APT=$(command -v apptainer || command -v singularity || true)
    if [ -n "$APT" ]; then pass "컨테이너 실행기 $($APT --version)"; else
        fail "apptainer/singularity 없음" "module avail apptainer singularity 확인 → 없으면 KISTI에 apptainer 요청(그 전에는 Isaac 못 띄움)"; fi
    say "module: $(module avail 2>&1 | grep -ioE 'cuda[^ ]*|apptainer[^ ]*|singularity[^ ]*' | sort -u | tr '\n' ' ')"
    sinfo -s 2>&1 | tee "$OUT/sinfo.txt" | head -12
    sacctmgr -nP show assoc user="$USER" format=account,partition,qos,maxwall,maxjobs,maxsubmit 2>&1 | tee "$OUT/assoc.txt"
    df -h "/scratch/$USER" "$HG" "$HOME" 2>&1 | tee -a "$OUT/summary.txt"
    command -v lfs >/dev/null && lfs quota -h -g "$(id -gn)" /scratch 2>&1 | tail -3 | tee -a "$OUT/summary.txt"
    command -v lfs >/dev/null && lfs quota -gh "$(id -gn)" /appsdata 2>&1 | tail -3 | tee -a "$OUT/summary.txt"
    if mkdir -p "$HG" 2>/dev/null && touch "$HG/.w" 2>/dev/null; then rm -f "$HG/.w"; pass "/appsdata 쓰기 가능: $HG"
    else fail "/appsdata 쓰기 불가: $HG" "ls -ld /appsdata /appsdata/*로 그룹 경로를 찾아 HG=... 로 다시 돌리고 차선 config.json의 hg를 고친다"; fi
    for u in https://pypi.org/simple/ https://pypi.nvidia.com/ https://nvcr.io/v2/; do
        say "외부 망 $u: $(curl -s -o /dev/null -w '%{http_code}' -m 10 "$u")"; done
    [ -f "$SIF" ] && pass "SIF 있음 $SIF" || fail "SIF 없음 $SIF" "jun/prime2에서 받은 arm64 SIF를 올린다(sha256 대조) 또는 외부 망이 되면 apptainer pull --arch arm64"
    say "다음: cd $HG && bash $HERE/first_hour.sh submit"
    exit 0
fi

# ---------- node ----------
say "node $(hostname) $ARCH $(date -Is) SIF=$SIF"
say "1. GPU·드라이버"
if nvidia-smi --query-gpu=name,driver_version,memory.total,compute_cap --format=csv,noheader > "$OUT/gpu.txt" 2>&1; then
    cat "$OUT/gpu.txt" | tee -a "$OUT/summary.txt"
    DRV=$(head -1 "$OUT/gpu.txt" | cut -d, -f2 | tr -d ' ')
    if [ "$(printf '%s\n570\n' "${DRV%%.*}" | sort -n | head -1)" = 570 ]; then pass "드라이버 $DRV ≥ 570(cu128)"; else
        fail "드라이버 $DRV < 570" "torch cu128이 GPU를 못 쓴다: KISTI 문의 또는 torch cu126 휠로 venv 재구성"; fi
else fail "nvidia-smi 실패" "GPU 노드인지 확인(로그인 노드 GPU는 못 쓴다). srun/sbatch로 다시"; fi

say "2. 호스트 Vulkan ICD"
HOST_ICD=$(ls /usr/share/vulkan/icd.d/nvidia_icd*.json /etc/vulkan/icd.d/nvidia_icd*.json 2>/dev/null | head -1)
HOST_GLX=$(ldconfig -p 2>/dev/null | grep -m1 -oE '/[^ ]*libGLX_nvidia\.so\.0' || true)
say "host icd=${HOST_ICD:-없음} libGLX_nvidia=${HOST_GLX:-없음}"
[ -n "$HOST_GLX" ] && pass "호스트에 libGLX_nvidia(Vulkan 구현) 있음" || \
    warn "호스트에 libGLX_nvidia 없음(compute-only 드라이버)" "학습은 Vulkan 없이도 돈다(prime2 실측). 5·6단계가 통과하면 그대로 진행, 실패할 때만 KISTI에 NVIDIA Vulkan ICD 요청"

say "3. 컨테이너 안 Vulkan(--nv)"
[ -f "$SIF" ] || { fail "SIF 없음 $SIF" "login 단계 다음 수"; exit 3; }
APT=$(command -v apptainer || command -v singularity)
ICD_JSON=$OUT/nvidia_icd.json
# 우회용 ICD json: 호스트 것이 있으면 복사, 없으면 libGLX_nvidia를 가리키는 최소 json을 쓴다(icdbind variant에서 bind).
if [ -n "$HOST_ICD" ]; then cp "$HOST_ICD" "$ICD_JSON"; else
    printf '{"file_format_version":"1.0.0","ICD":{"library_path":"libGLX_nvidia.so.0","api_version":"1.3"}}\n' > "$ICD_JSON"; fi
"$APT" exec --nv "$SIF" bash -c 'ls /usr/share/vulkan/icd.d /etc/vulkan/icd.d 2>/dev/null; ldconfig -p | grep -E "libGLX_nvidia|libnvidia-glvkspirv|libvulkan\.so" | head -5; ls /.singularity.d/libs 2>/dev/null | grep -E "GLX|glvk|vulkan" ' \
    > "$OUT/container_vulkan.txt" 2>&1
cat "$OUT/container_vulkan.txt" | tee -a "$OUT/summary.txt"
grep -q libGLX_nvidia "$OUT/container_vulkan.txt" && pass "--nv가 libGLX_nvidia를 컨테이너에 넣음" || \
    warn "컨테이너에 libGLX_nvidia 없음" "nvliblist.conf에 빠졌을 수 있다. Vulkan 없이도 학습은 돈다; 5단계 icdbind variant가 직접 bind도 시도한다"
grep -q nvidia_icd "$OUT/container_vulkan.txt" && pass "컨테이너에 nvidia_icd.json 보임" || \
    say "      (컨테이너에 nvidia_icd.json 없음 → 5단계 icdbind가 $ICD_JSON 을 bind)"

# Kit은 \$HOME(.cache/ov, .nvidia-omniverse, .local/share/ov)과 venv 안 isaacsim/kit/{cache,data,logs}에 쓴다.
# 한강 /home01은 그룹 64G라 CX_HOME을 scratch로 돌린다(기본 $SHARED/home/$USER). venv는 쓰기 가능한 자리에 둔다.
export CX_HOME=${CX_HOME:-$SHARED/home/$USER}; mkdir -p "$CX_HOME"
# 컨테이너 실행은 cexec.sh 하나로(variant default | icdbind). BINDS에 공용·출력 폴더를 더한다.
export SIF ICD_JSON BINDS="$SHARED,$OUT${BINDS:+,$BINDS}"
CX="$HERE/cexec.sh"

[ -f "$HERE/smokes.sh" ] && source "$HERE/smokes.sh"
for P in $PROJECTS; do
    V=$(venv_of "$P"); C=$(code_of "$P")
    say "=== $P (venv $V)"
    [ -f "$V/pyvenv.cfg" ] || { fail "$P venv 없음 $V" "bash $HERE/build_venv.sh $P $V (SIF·WHEELS·CODE 지정)"; continue; }
    say "4. $P torch CUDA"
    if bash "$CX" default "$V" -c "import torch;x=torch.randn(4096,4096,device='cuda');torch.cuda.synchronize();print('torch',torch.__version__,torch.cuda.get_device_name(0),torch.cuda.get_device_capability(0),float((x@x).abs().mean())>0)" > "$OUT/$P.torch.txt" 2>&1; then
        pass "$P $(tail -1 "$OUT/$P.torch.txt")"; else
        fail "$P torch CUDA: $(tail -1 "$OUT/$P.torch.txt")" "드라이버 버전(1단계)·--nv 확인. 'no kernel image'면 torch 휠 아키텍처 문제"; continue; fi
    say "5. $P physx_probe"
    PV=""
    for v in default norender novulkan icdbind; do
        timeout 900 bash "$CX" "$v" "$V" -m physx_probe > "$OUT/$P.physx_$v.log" 2>&1; rc=$?
        line=$(grep -E '^\[physx_probe\]' "$OUT/$P.physx_$v.log" | tail -1)
        if [ $rc -eq 0 ]; then pass "$P physx_probe[$v] $line"; PV=$v; break; fi
        say "      physx_probe[$v] exit $rc ${line:-}; 첫 오류: $(grep -m1 -iE 'vulkan|no device|GLIBC|segmentation|error' "$OUT/$P.physx_$v.log" | cut -c1-200)"
    done
    [ -z "$PV" ] && { fail "$P physx_probe 네 variant 모두 실패" "Kit 로그(\$HOME/.nvidia-omniverse/logs 또는 venv isaacsim/kit/logs)의 첫 Error. Vulkan이면 KISTI ICD 요청, PhysX GPU면 CPU PhysX로 eval만(AnyDex README 6.2)"; continue; }
    echo "$PV" > "$OUT/$P.variant"
    say "6. $P 학습 1스텝 smoke (variant $PV)"
    fn="smoke_$(echo "$P" | tr - _)"
    if ! declare -F "$fn" >/dev/null; then say "      smoke 미정의(smokes.sh $fn) — BOARD §4 ⑦ 대기"; continue; fi
    ( cd "$C" && "$fn" "$PV" "$V" "$C" "$OUT/$P.smoke" ) > "$OUT/$P.smoke.log" 2>&1; rc=$?   # 시간 제한은 watch_run이 건다
    if [ $rc -eq 0 ]; then pass "$P smoke $(cat "$OUT/$P.smoke"/result.txt "$OUT/$P.smoke"/*/result.txt 2>/dev/null | tr '\n' ' ')"; else
        fail "$P smoke exit $rc: $(grep -m1 -E 'Error|Traceback' "$OUT/$P.smoke.log" | cut -c1-200)" \
             "로그 $OUT/$P.smoke.log 첫 Traceback: 경로·자산이면 동기화 목록, ImportError면 venv, Vulkan/렌더러면 variant"; fi
    # AnyDex 요청: 24h 경계 이어받기가 기대는 USR1 → stop<N>/ 저장 → 스스로 종료가 이 노드·컨테이너에서도 되는가
    if [ "$P" = anydex ] && [ "${CHECK_USR1:-1}" = 1 ]; then
        say "7. anydex USR1 저장"
        ( cd "$C" && usr1_anydex "$PV" "$V" "$C" "$OUT/$P.usr1" ) > "$OUT/$P.usr1.log" 2>&1 \
            && pass "anydex USR1 → $(grep -E 'exit:|stop' "$OUT/$P.usr1/result.txt" | head -2 | tr '\n' ' ')" \
            || fail "anydex USR1 저장 실패: $(tail -2 "$OUT/$P.usr1/result.txt" 2>/dev/null | tr '\n' ' ')" \
                    "chain.sbatch가 기대는 stop<N>/ 저장이 안 된다: $OUT/$P.usr1/stdout.log 확인 후 AnyDex 팀장에게"
    fi
done
say "요약: PASS $N_PASS, FAIL $N_FAIL → $OUT/summary.txt"
[ $N_FAIL -eq 0 ]
