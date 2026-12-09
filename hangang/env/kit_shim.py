"""(AnyDexRetarget docs/notes/hangang/kit_shim.py 사본 + 스크립트 경로 실행 추가, 한강 공용 env W1)
hangang 실패 분기용 실행 shim(초안): src·libs를 고치지 않고 Isaac Lab AppLauncher에 Kit 설정을 끼워 넣는다.

FDR train.py는 AppLauncher({"headless": True})만 부르고, 우리 src/fdr_ext/hand_port/train.py의 argparse는
`--/renderer/...` 같은 Kit 인자를 받지 않는다. 이 shim은 AppLauncher.__init__을 감싸 launcher_args에
`kit_args`(Isaac Lab이 지원하는 키)와 선택적으로 `experience`(kit 파일)를 넣은 뒤 대상 모듈을 그대로 실행한다.

  python docs/notes/hangang/kit_shim.py --variant novulkan -- -m src.fdr_ext.hand_port.train configs/X.yaml

variant(위에서부터 차례로 시도, 모두 hangang에서 검증 전 후보):
  default   : 아무것도 안 바꿈(대조용)
  norender  : isaaclab.python.headless.kit 복사본에서 renderer.enabled 줄을 빈 값으로(렌더러 초기화 생략 시도)
  novulkan  : norender + app.vulkan = false
              (로컬 5090 실측 12-07: 세 variant 모두 physx_probe PASS. default도 RTX 렌더러 확장은 시작하지 않고
               gpu_foundation이 Vulkan 장치만 만든다. novulkan은 "default graphics plugin cannot be set" 오류를 내지만
               결국 Vulkan 장치를 만든다 — Vulkan 자체를 빼 주지는 못한다.)
  kitargs   : --kit-args 문자열만 그대로 전달(예: "--/renderer/enabled= --/app/vulkan=false")
복사한 kit 파일은 원본 옆이 아니라 $TMPDIR 아래 새 폴더에 쓴다(env를 고치지 않는다). 렌더러 줄과 ${app} 경로만 바꾼다.
"""
from __future__ import annotations

import argparse
import os
import re
import runpy
import sys
import tempfile
from pathlib import Path


def patched_kit(variant: str) -> str:
    import inspect

    from isaaclab.app import AppLauncher  # importing the launcher does not boot Kit (train.py does the same)

    apps = None
    for base in Path(inspect.getfile(AppLauncher)).resolve().parents:
        cand = base / "apps" / "isaaclab.python.headless.kit"
        if cand.is_file():
            apps = cand
            break
    if apps is None:
        raise FileNotFoundError("isaaclab.python.headless.kit not found near the isaaclab package")
    text = apps.read_text()
    text, n = re.subn(r'(?m)^renderer\.enabled\s*=.*$', 'renderer.enabled = ""', text)
    if variant == "novulkan":
        text, m = re.subn(r'(?m)^app\.vulkan\s*=.*$', 'app.vulkan = false', text)
        n += m
    # "${app}" is the kit file's own folder (the kit adds it and ../source as extension folders); pin it to the
    # original apps/ dir so the copy still finds isaaclab. The copy gets a folder of its own for the same reason.
    text = text.replace("${app}", str(apps.parent))
    out = Path(tempfile.mkdtemp(prefix="adr_kit_")) / f"adr_headless_{variant}.kit"
    out.write_text(text)
    print(f"[kit_shim] {apps} -> {out} ({n} line(s) changed)", flush=True)
    return str(out)


def install(variant: str, kit_args: str) -> None:
    from isaaclab.app import AppLauncher

    original = AppLauncher.__init__

    def init(self, launcher_args=None, **kwargs):
        args = dict(launcher_args or {}) if not isinstance(launcher_args, argparse.Namespace) else vars(launcher_args).copy()
        if variant in ("norender", "novulkan"):
            args["experience"] = patched_kit(variant)
        if kit_args:
            args["kit_args"] = kit_args
        print(f"[kit_shim] AppLauncher args: {args}", flush=True)
        original(self, args, **kwargs)

    AppLauncher.__init__ = init


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=["default", "norender", "novulkan", "kitargs"], default="default")
    ap.add_argument("--kit-args", default="")
    ap.add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    rest = a.rest[1:] if a.rest[:1] == ["--"] else a.rest
    if not rest:
        raise SystemExit("usage: kit_shim.py [--variant V] [--kit-args S] -- (-m <module> | <script.py>) [args...]")
    os.environ.setdefault("OMNI_KIT_ACCEPT_EULA", "1")
    install(a.variant, a.kit_args)
    if rest[0] == "-m":
        sys.argv = [rest[1]] + rest[2:]
        runpy.run_module(rest[1], run_name="__main__", alter_sys=True)
    else:  # script path (haptic-play scripts/run_anygrasp.py): same as `python script.py`
        sys.argv = rest
        sys.path.insert(0, str(Path(rest[0]).resolve().parent))
        runpy.run_path(rest[0], run_name="__main__")


if __name__ == "__main__":
    main()
