#!/bin/bash
# 공용 SIF 안에서 프로젝트 venv의 python을 실행한다(한강 공용 env, W1). first_hour.sh·smoke·차선 도구가 같이 쓴다.
#   bash cexec.sh <variant> <venv> <python 인자...>
#   variant: default | icdbind  (icdbind = 호스트 NVIDIA Vulkan ICD json·libGLX_nvidia·libnvidia-glvkspirv를 직접 bind)
#            norender | novulkan  (kit_shim.py로 감싸 렌더러·Vulkan 설정을 끈 kit으로 띄운다)
#   환경변수: SIF(필수), BINDS(추가 bind, 쉼표), ICD_JSON(icdbind용 json; 없으면 호스트 것 또는 최소 json을 만든다)
set -euo pipefail
VARIANT=${1:?default | icdbind}; VENV=${2:?venv}; shift 2
HERE=$(cd "$(dirname "$0")" && pwd)
ARCH=$(uname -m)
# sbatch·차선 job 셸은 module load 전이라 PATH에 apptainer가 없을 수 있다(12-14 칸5 job 1357071에서 run 5개가
# 메시지 없이 rc 1). module을 먼저 시도하고, 안 되면 한강 설치 경로를 본다. 끝내 없으면 이유를 찍고 끝낸다.
command -v apptainer >/dev/null 2>&1 || { type module >/dev/null 2>&1 || source /etc/profile.d/modules.sh 2>/dev/null || true
    module load apptainer >/dev/null 2>&1 || true; }
APT=$(command -v apptainer || command -v singularity || ls /apps/common/apptainer/*/"$(uname -m)"/bin/apptainer 2>/dev/null | sort -V | tail -1 || true)
[ -n "$APT" ] || { echo "[cexec] apptainer를 찾지 못함(PATH·module·/apps/common/apptainer)" >&2; exit 127; }
binds="$HERE,$(dirname "$VENV")${BINDS:+,$BINDS}"
envs=(--env OMNI_KIT_ACCEPT_EULA=YES --env PYTHONDONTWRITEBYTECODE=1 --env "PYTHONPATH=$HERE${PYTHONPATH:+:$PYTHONPATH}")
if [ "$VARIANT" = icdbind ]; then
    lib() { ldconfig -p | grep -m1 -oE "/[^ ]*$1" || true; }
    GLX=$(lib 'libGLX_nvidia\.so\.0'); GLVK=$(lib 'libnvidia-glvkspirv\.so[^ ]*')
    if [ -z "${ICD_JSON:-}" ]; then
        ICD_JSON=$(mktemp --suffix=_nvidia_icd.json)
        host=$(ls /usr/share/vulkan/icd.d/nvidia_icd*.json /etc/vulkan/icd.d/nvidia_icd*.json 2>/dev/null | head -1 || true)
        if [ -n "$host" ]; then cp "$host" "$ICD_JSON"; else
            printf '{"file_format_version":"1.0.0","ICD":{"library_path":"libGLX_nvidia.so.0","api_version":"1.3"}}\n' > "$ICD_JSON"; fi
    fi
    # 이미지 자체의 /etc/vulkan/icd.d와 겹치지 않게 별도 자리에 두고 로더 변수 둘 다(새 VK_DRIVER_FILES, 옛 VK_ICD_FILENAMES)로 가리킨다
    binds="$binds,$ICD_JSON:/opt/hgicd/nvidia_icd.json"
    [ -n "$GLX" ] && binds="$binds,$GLX:/usr/lib/$ARCH-linux-gnu/libGLX_nvidia.so.0"
    [ -n "$GLVK" ] && binds="$binds,$GLVK:/usr/lib/$ARCH-linux-gnu/$(basename "$GLVK")"
    envs+=(--env NVIDIA_DRIVER_CAPABILITIES=all --env VK_ICD_FILENAMES=/opt/hgicd/nvidia_icd.json --env VK_DRIVER_FILES=/opt/hgicd/nvidia_icd.json)
fi
# 컨테이너에 없는 것 두 가지를 밖에서 넣는다(W1 리허설에서 찾음):
#  - C 컴파일러: torch.compile/triton이 실행 중 런처를 빌드한다. fetch_cc.py가 만든 gcc-13 sysroot를 /opt/hgcc에 bind, CC로 가리킴
#  - git: 코드 사본에 .git이 없을 때의 진짜 git과 같은 답을 내는 bin/git(haptic-play train.py가 부름)
CC_DIR=${CC_DIR:-$(dirname "$HERE")/cc/$ARCH}
if [ -x "$CC_DIR/cc" ]; then binds="$binds,$CC_DIR:/opt/hgcc"; envs+=(--env CC=/opt/hgcc/cc); fi
export APPTAINERENV_PREPEND_PATH="$HERE/bin"
# 차선 도구(hangang/lanes)는 run을 프로세스 그룹 + LANE_TOKEN으로 추적한다. --cleanenv를 쓰지 않아 호스트 환경이
# 넘어가지만, 나중에 --cleanenv를 붙여도 끊기지 않게 LANE_* 변수는 명시적으로 넘긴다.
while IFS= read -r v; do envs+=(--env "$v=${!v}"); done < <(compgen -v | grep '^LANE_' || true)
# Isaac Lab aarch64 설치 문서: libgomp를 먼저 올린다(torch·omni 확장의 TLS 충돌 회피).
[ "$ARCH" = aarch64 ] && envs+=(--env LD_PRELOAD=/lib/aarch64-linux-gnu/libgomp.so.1)
# CX_HOME: 컨테이너 안 $HOME(Kit 셰이더·확장 캐시, triton 캐시가 여기 쌓인다). 비우면 호스트 $HOME 그대로.
HOMEOPT=(); [ -n "${CX_HOME:-}" ] && { mkdir -p "$CX_HOME"; HOMEOPT=(--home "$CX_HOME"); }
KIT=(); case $VARIANT in norender|novulkan) KIT=("$HERE/kit_shim.py" --variant "$VARIANT" --);; esac
exec "$APT" exec --nv "${HOMEOPT[@]}" --bind "$binds" "${envs[@]}" "$SIF" "$VENV/bin/python" "${KIT[@]}" "$@"
