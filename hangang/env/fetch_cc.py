"""SIF에 없는 C 컴파일러를 컨테이너 밖에서 마련한다(한강 공용 env, W1).

왜: Isaac Sim 5.1 컨테이너(Ubuntu 24.04)에 gcc가 없다. torch.compile(inductor)·triton은 실행 중 C 컴파일러로
런처를 빌드한다(AnyDex teacher가 이걸로 죽는다: "Failed to find C compiler"). 한강에서 SIF를 다시 굽기(fakeroot)는
될지 모르고, prime2(x86)에는 aarch64 에뮬레이션이 없어 ARM 이미지를 미리 구울 수도 없다.
그래서 컨테이너와 같은 Ubuntu 24.04(noble) gcc-13 .deb 묶음을 받아 폴더 하나(sysroot)에 풀고,
cexec.sh가 그 폴더를 /opt/hgcc에 bind하고 CC=/opt/hgcc/cc로 가리킨다. 루트·apt 불필요, 두 아키텍처 같은 절차.

  python3 fetch_cc.py --arch aarch64 --out $SHARED/cc/aarch64
  python3 fetch_cc.py --arch x86_64  --out $SHARED/cc/x86_64
의존성은 Packages 색인에서 재귀로 푼다(SKIP의 기반 패키지 제외). dpkg-deb가 있어야 한다(prime2·jun은 Ubuntu).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

MIRROR = {"x86_64": ("http://archive.ubuntu.com/ubuntu", "amd64", "x86_64-linux-gnu"),
          "aarch64": ("http://ports.ubuntu.com/ubuntu-ports", "arm64", "aarch64-linux-gnu")}
ROOTS = ["gcc-13", "binutils", "libc6-dev", "libgcc-13-dev"]
# 컨테이너 기반에 이미 있거나 컴파일에 필요 없는 것
SKIP = {"debconf", "dpkg", "perl-base", "base-files", "debianutils", "libc-bin", "tar", "coreutils", "bash",
        "init-system-helpers", "lsb-base", "sensible-utils", "install-info", "libselinux1", "libpcre2-8-0"}
# libc6·libgcc-s1은 일부러 받는다: --sysroot 링크가 sysroot 안의 libc.so.6·libgcc_s를 찾는다.
UA = {"User-Agent": "hg-env-fetch-cc"}


def get(url: str, tries: int = 5) -> bytes:
    for i in range(tries):  # 미러가 느려 가끔 읽기 시간 초과가 난다(prime2 12-09)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300) as r:
                return r.read()
        except (TimeoutError, OSError) as e:
            if i == tries - 1:
                raise
            print(f"[fetch_cc] 재시도 {i + 1}: {url} ({e})", flush=True)


def index(base: str, arch: str) -> dict[str, dict]:
    pk: dict[str, dict] = {}
    for suite in ("noble", "noble-updates"):  # updates가 뒤에 와서 덮는다(최신 보안판)
        text = gzip.decompress(get(f"{base}/dists/{suite}/main/binary-{arch}/Packages.gz")).decode()
        for block in text.split("\n\n"):
            f = dict(re.findall(r"^([\w-]+): (.*)$", block, re.M))
            if "Package" in f:
                pk[f["Package"]] = f
    return pk


def deps(field: str) -> list[str]:
    out = []
    for alt in field.split(","):
        name = alt.split("|")[0].strip().split(" ")[0].split(":")[0]
        if name:
            out.append(name)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arch", choices=list(MIRROR), required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    base, darch, triplet = MIRROR[a.arch]
    pk = index(base, darch)
    want, todo = set(), list(ROOTS)
    while todo:
        n = todo.pop()
        if n in want or n in SKIP:
            continue
        if n not in pk:
            print(f"[fetch_cc] 색인에 없음(가상 패키지?): {n}")
            continue
        want.add(n)
        todo += deps(pk[n].get("Depends", "")) + deps(pk[n].get("Pre-Depends", ""))
    debs = a.out / "debs"
    debs.mkdir(parents=True, exist_ok=True)
    root = a.out / "root"
    manifest = []
    for n in sorted(want):
        f = pk[n]
        p = debs / Path(f["Filename"]).name
        if not p.exists():
            p.write_bytes(get(f"{base}/{f['Filename']}"))
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        assert sha == f["SHA256"], f"sha256 불일치 {p.name}"
        subprocess.run(["dpkg-deb", "-x", str(p), str(root)], check=True)
        manifest.append(f"{n}\t{f['Version']}\t{sha}")
    # noble은 merged-usr(/lib → usr/lib)인데 그 심링크는 base-files 몫이라 빠져 있다. libc.so 링커 스크립트가
    # /lib/<triplet>/libc.so.6을 가리키므로 sysroot 안에 같은 심링크를 만든다.
    for d in ("lib", "lib64", "bin", "sbin"):
        if (root / "usr" / d).is_dir() and not (root / d).exists():
            (root / d).symlink_to(f"usr/{d}")
    (a.out / "MANIFEST.tsv").write_text("\n".join(manifest) + "\n")
    # gcc·as·ld가 실행 중 읽는 공유 라이브러리(isl·mpc·mpfr·gmp·bfd·ctf·sframe·opcodes·jansson 등)만 따로 모은다.
    # sysroot의 libc를 LD_LIBRARY_PATH에 올리지 않으려는 것(컨테이너 libc와 섞이지 않게).
    runlib = a.out / "runlib"
    runlib.mkdir(exist_ok=True)
    libdir = root / "usr/lib" / triplet
    # libbfd-2.42-system.so처럼 번호 꼬리 없는 것도 있다
    for so in [*libdir.glob("*.so.*"), *libdir.glob("*.so")]:
        if not re.match(r"(ld-linux|lib(c|m|pthread|dl|rt|resolv|util|anl|BrokenLocale|nsl|nss_\w+|crypt|mvec|thread_db|gcc_s|stdc\+\+|c_malloc_debug|memusage|pcprofile)[.-])", so.name):
            dst = runlib / so.name
            if not dst.exists() and so.exists():
                shutil.copy2(so, dst, follow_symlinks=True)
    gcc = f"/opt/hgcc/root/usr/bin/{triplet}-gcc-13"
    (a.out / "cc").write_text(f"""#!/bin/sh
# 컨테이너 안 C 컴파일러(fetch_cc.py가 만든 것). cexec.sh가 이 폴더를 /opt/hgcc에 bind하고 CC=/opt/hgcc/cc로 쓴다.
R=/opt/hgcc
export LD_LIBRARY_PATH="$R/runlib${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}"
export PATH="$R/root/usr/bin:$PATH"
exec {gcc} --sysroot="$R/root" -B"$R/root/usr/lib/gcc/{triplet}/13/" -B"$R/root/usr/bin/" "$@"
""")
    (a.out / "cc").chmod(0o755)
    print(f"[fetch_cc] {a.arch}: {len(want)} 패키지 → {a.out} (cc 래퍼, MANIFEST.tsv)")


if __name__ == "__main__":
    main()
