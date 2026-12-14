#!/bin/bash
# venv의 bin/python은 컨테이너 안 /isaac-sim/kit/python을 가리키는 심링크라 호스트에서는 깨져 보인다(정상). 판정은 pyvenv.cfg로.
# Isaac Sim 5.1 컨테이너(SIF) 위에 프로젝트 venv 하나를 오프라인으로 만든다(한강 공용 env, W1).
# 컨테이너는 OS(Ubuntu 22.04, glibc 2.35)·Vulkan 로더·Isaac 자체 python 3.11만 제공한다. isaacsim·isaaclab·torch는
# 프로젝트 venv에 로컬과 같은 고정 버전으로 깐다(재현성: x86 로컬 run과 같은 휠).
#
#   bash build_venv.sh <project> [venv경로]
#     project: anydex | haptic-play
#   환경변수: SIF, WHEELS(휠 폴더), CODE(프로젝트 코드 사본 루트), SHARED
#     anydex      CODE=<AnyDexRetarget 사본>        → -e libs/FlashDexRetarget/third_party/rsl_rl_flashsac, -e libs/FlashDexRetarget
#     haptic-play CODE=<play2perfect 사본>          → -e <CODE>, -e <CODE>/rl_games
#   한강 예: SIF=$HG/shared/sif/isaac-sim_5.1.0_arm64.sif WHEELS=$HG/shared/wheels/aarch64 \
#            CODE=$HG/AnyDexRetarget/code bash build_venv.sh anydex $HG/AnyDexRetarget/venv
set -euo pipefail
PROJ=${1:?anydex | haptic-play}
HERE=$(cd "$(dirname "$0")" && pwd)
SHARED=${SHARED:-/home/user/data0/sangjun_noh/hangang_shared}
ARCH=$(uname -m)
SIF=${SIF:-$SHARED/sif/isaac-sim_5.1.0_$([ "$ARCH" = aarch64 ] && echo arm64 || echo amd64).sif}
WHEELS=${WHEELS:-$SHARED/wheels/$ARCH}
CODE=${CODE:?프로젝트 코드 사본 경로}
VENV=${2:-$SHARED/venvs/$PROJ-$ARCH}
REQ=$HERE/reqs/$PROJ.$ARCH.txt
[ -f "$REQ" ] || { echo "[build_venv] $REQ 없음" >&2; exit 1; }
BINDS=$(printf '%s\n' "$SHARED" "$(dirname "$VENV")" "$CODE" "$WHEELS" "$HERE" | sort -u | paste -sd, -)
# psutil 5.9.8 등 sdist 빌드에 C 컴파일러가 필요하다: fetch_cc.py의 gcc sysroot를 cexec.sh와 같은 자리에 bind.
CC_DIR=${CC_DIR:-$SHARED/cc/$ARCH}
CCB=(); [ -x "$CC_DIR/cc" ] && CCB=(--bind "$CC_DIR:/opt/hgcc" --env CC=/opt/hgcc/cc)
A=(apptainer exec --nv --bind "$BINDS" "${CCB[@]}" "$SIF")
KITPY=/isaac-sim/kit/python/bin/python3
LOG=${LOG:-$SHARED/logs/build_venv_${PROJ}_$ARCH.log}
mkdir -p "$(dirname "$LOG")"
exec > >(tee -a "$LOG") 2>&1
echo "[build_venv] $(date -Is) $PROJ $ARCH SIF=$SIF VENV=$VENV"
export PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR=${TMPDIR:-/tmp}
stage() { echo "[build_venv] $(date -Is) $*"; }

"${A[@]}" bash -c "$KITPY --version"
stage "create venv"
[ -f "$VENV/pyvenv.cfg" ] || "${A[@]}" "$KITPY" -m venv --without-pip "$VENV"
PIP=("${A[@]}" "$VENV/bin/python" -m pip)
OFF=(--no-index --find-links "$WHEELS" --no-deps)
# SIF 안 Isaac python에는 ensurepip가 없다(prime2 12-09 실측). 휠 묶음의 pip 휠을 그대로 실행해 pip를 깐다.
if ! "${PIP[@]}" --version >/dev/null 2>&1; then
    stage "bootstrap pip"
    PIPWHL=$(ls "$WHEELS"/pip-*.whl | head -1)
    "${A[@]}" "$VENV/bin/python" "$PIPWHL/pip" install -q --no-compile "${OFF[@]}" --force-reinstall "$PIPWHL"
fi
stage "install tools"
"${PIP[@]}" install -q --no-compile "${OFF[@]}" -r "$HERE/reqs/tools.txt"
# flatdict 4.0.1은 sdist이고 setup이 pkg_resources를 부른다(FDR setup.sh와 같은 순서).
FLAT=$(grep -m1 '^flatdict==' "$REQ" || true)
[ -n "$FLAT" ] && { stage "install flatdict"; "${PIP[@]}" install -q --no-compile "${OFF[@]}" --no-build-isolation "$FLAT"; }
stage "install requirements"
"${PIP[@]}" install --no-compile "${OFF[@]}" --no-build-isolation -r "$REQ"
# editable은 격리 빌드로 깐다: 백엔드(hatchling·setuptools)와 그 의존을 휠 폴더에서 임시 환경에 받는다(--no-index).
# venv의 packaging 23.0으로는 hatchling 1.33이 돌지 않아 --no-build-isolation을 쓰지 않는다.
EDIT=(install -q --no-compile --no-index --find-links "$WHEELS" --no-deps -e)
stage "install editable packages"
case $PROJ in
  anydex)
    "${PIP[@]}" "${EDIT[@]}" "$CODE/libs/FlashDexRetarget/third_party/rsl_rl_flashsac"
    "${PIP[@]}" "${EDIT[@]}" "$CODE/libs/FlashDexRetarget" ;;
  haptic-play)
    "${PIP[@]}" "${EDIT[@]}" "$CODE"
    "${PIP[@]}" "${EDIT[@]}" "$CODE/rl_games" ;;
esac
stage "verify packages and CUDA"
"${A[@]}" env OMNI_KIT_ACCEPT_EULA=YES "$VENV/bin/python" - <<'PY'
import importlib.metadata as md, platform, torch
print("[build_venv]", platform.machine(), "torch", torch.__version__, "cuda", torch.cuda.is_available(),
      torch.cuda.get_device_name(0) if torch.cuda.is_available() else "-")
for p in ("isaacsim", "isaaclab", "warp-lang", "rsl-rl-lib", "rl_games", "numpy"):
    try: print("[build_venv]", p, md.version(p))
    except md.PackageNotFoundError: print("[build_venv]", p, "-")
PY
echo "[build_venv] done $(du -sh "$VENV" | cut -f1)"
