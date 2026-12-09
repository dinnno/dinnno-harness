"""프로젝트별 고정 패키지 목록을 아키텍처별 설치 목록으로 바꾼다(한강 공용 env, W1).

출력: reqs/<project>.<arch>.txt  (전부 `pip install --no-deps`로 설치하는 목록)
  anydex      : AnyDexRetarget libs/FlashDexRetarget/requirements/isaac_cu128.txt + setup.sh가 따로 까는 것.
                editable(FlashDexRetarget, rsl_rl_flashsac)은 목록에 넣지 않는다 → build_venv.sh가 코드에서 깐다.
  haptic-play : prime2 `.venv_isaacsim`의 실측 목록(reqs/haptic-play.freeze.txt, 2026-12-09 importlib.metadata).
                editable(play2perfect, rl_games)은 빼고 build_venv.sh가 코드에서 깐다.
aarch64 대응: torchvision·torchaudio의 +cu128 꼬리표를 뗀다(PyTorch 색인에 aarch64판은 꼬리표가 없다).
              x86 전용 cuacd는 aarch64 목록에서 뺀다(학습 경로 밖, AnyDex README 1절).

  python3 make_reqs.py --anydex-freeze <FDR>/requirements/isaac_cu128.txt
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
# FDR scripts/setup.sh 3단계와 같은 값(그 파일이 원천). setup.sh가 먼저 까는 flatdict 4.0.1은 freeze에도 같은 버전으로
# 있으므로 따로 넣지 않는다(같은 이름 두 줄이면 pip가 거부). build_venv.sh가 freeze의 flatdict를 먼저 깐다.
ANYDEX_DROP = {"rsl-rl-lib", "tensordict"}
ANYDEX_EXTRA = ["rsl-rl-lib==5.5.1", "tensordict==0.13.0", "pyvers==0.2.2",
                "coacd==1.0.10", "cuacd==0.1.0", "smplx==0.1.28"]
HAPTIC_EDITABLE = {"play2perfect", "rl-games"}
X86_ONLY = {"cuacd", "embreex"}  # embreex: aarch64 휠 없음, haptic-play 학습 경로가 import하지 않음(팀장 확인 12-09)


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read(path: Path) -> list[str]:
    out = []
    for line in path.read_text().splitlines():
        line = line.split("#")[0].strip()
        if line and "==" in line:
            out.append(line)
    return out


def for_arch(specs: list[str], arch: str) -> list[str]:
    out = []
    for s in specs:
        name, ver = s.split("==", 1)
        if arch == "aarch64":
            if norm(name) in X86_ONLY:
                continue
            if norm(name) in {"torchvision", "torchaudio"}:
                ver = ver.split("+")[0]
        out.append(f"{name}=={ver}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--anydex-freeze", type=Path, required=True)
    ap.add_argument("--haptic-freeze", type=Path, default=HERE / "reqs" / "haptic-play.freeze.txt")
    a = ap.parse_args()
    anydex = [s for s in read(a.anydex_freeze) if norm(s.split("==")[0]) not in ANYDEX_DROP] + ANYDEX_EXTRA
    haptic = [s for s in read(a.haptic_freeze) if norm(s.split("==")[0]) not in HAPTIC_EDITABLE]
    for proj, specs in (("anydex", anydex), ("haptic-play", haptic)):
        for arch in ("x86_64", "aarch64"):
            p = HERE / "reqs" / f"{proj}.{arch}.txt"
            lines = for_arch(specs, arch)
            p.write_text("\n".join(lines) + "\n")
            print(f"{p.name}: {len(lines)}")


if __name__ == "__main__":
    main()
