#!/bin/bash
# 한강 오프라인 설치용 휠 묶음을 받는다(prime2에서 실행). 아키텍처 하나에 공용 폴더 하나, 프로젝트 목록은 reqs/.
#   bash fetch_wheels.sh aarch64      # → $SHARED/wheels/aarch64/  (+ fetch_aarch64.tsv: 패키지별 결과)
#   bash fetch_wheels.sh x86_64       # prime2 리허설용(오프라인 설치 경로를 x86에서 똑같이 밟아 본다)
# 휠이 없고 sdist만 있는 패키지는 sdist를 받는다(컨테이너 안에서 빌드). 받지 못한 것은 tsv에 FAIL로 남는다.
set -uo pipefail
ARCH=${1:?aarch64 | x86_64}
HERE=$(cd "$(dirname "$0")" && pwd)
SHARED=${SHARED:-/home/user/data0/sangjun_noh/hangang_shared}
OUT=$SHARED/wheels/$ARCH
DL=$SHARED/venvs/_download             # 받기 전용 py3.11 + 최신 pip(호스트 pip 22는 manylinux_2_35 태그 처리가 낡았다)
export PIP_CACHE_DIR=$SHARED/cache/pip
mkdir -p "$OUT"
[ -x "$DL/bin/pip" ] || { uv venv -q --python 3.11 "$DL" && uv pip install -q --python "$DL/bin/python" pip "setuptools<81" wheel; }  # flatdict sdist가 pkg_resources를 부른다
# manylinux_2_17 ~ 2_35 전부(한강 컨테이너 glibc 2.39라 그 아래 태그는 다 깔린다). warp-lang 1.18은 2_34, cublas는 2_27 태그다.
PLAT=(); for m in $(seq 17 35); do PLAT+=(--platform "manylinux_2_${m}_$ARCH"); done
PLAT+=(--platform "manylinux2014_$ARCH" --platform "linux_$ARCH")
COMMON=(--no-deps --python-version 3.11 --implementation cp --abi cp311 --abi abi3 --abi none
        --extra-index-url https://download.pytorch.org/whl/cu128 --extra-index-url https://pypi.nvidia.com -d "$OUT" -q)
fetch_one() {  # $1 = name==ver
    if "$DL/bin/pip" download "${COMMON[@]}" "${PLAT[@]}" --only-binary=:all: "$1" >/dev/null 2>&1; then echo -e "$1\twheel"
    elif "$DL/bin/pip" download --no-deps --no-binary=:all: --no-build-isolation -d "$OUT" -q "$1" >/dev/null 2>&1; then echo -e "$1\tsdist"
    else echo -e "$1\tFAIL"; fi
}
export -f fetch_one; export DL OUT; export COMMON_S="${COMMON[*]}" PLAT_S="${PLAT[*]}"
# xargs 하위 셸에 배열을 넘기려고 문자열로 풀었다가 다시 나눈다
# reqs/tools.txt = venv 부트스트랩용 pip·setuptools(<81, flatdict sdist가 pkg_resources를 부른다)·wheel.
# SIF 안 Isaac python에 ensurepip가 없어 build_venv.sh가 pip 휠로 pip를 띄운다.
cat "$HERE"/reqs/*."$ARCH".txt "$HERE"/reqs/tools.txt | sort -u | xargs -P 8 -I{} bash -c 'COMMON=($COMMON_S); PLAT=($PLAT_S); fetch_one "$@"' _ {} \
    | sort > "$SHARED/logs/fetch_$ARCH.tsv"
# reqs/build.txt = editable 설치의 격리 빌드 환경용 백엔드(hatchling: rsl_rl_flashsac). 의존까지 받는다(순수 파이썬).
"$DL/bin/pip" download -q --only-binary=:all: -d "$OUT" -r "$HERE/reqs/build.txt"
cp "$HERE"/reqs/*."$ARCH".txt "$HERE"/reqs/tools.txt "$HERE"/reqs/build.txt "$OUT/"
( cd "$OUT" && sha256sum ./*.whl ./*.tar.gz ./*.zip 2>/dev/null > SHA256SUMS )
echo "[fetch] $ARCH: $(cut -f2 "$SHARED/logs/fetch_$ARCH.tsv" | sort | uniq -c | tr '\n' ' ') size $(du -sh "$OUT" | cut -f1)"
grep FAIL "$SHARED/logs/fetch_$ARCH.tsv" || true
