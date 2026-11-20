#!/usr/bin/env python3
"""dinnno data / dinnno hosts — where datasets and public checkpoints live across machines, and each machine's layout.

  dinnno hosts [HOST...]                     GPUs, workspace / data / env roots, notes and measured free disk per machine
  dinnno data ls [--host H] [--project P] [--kind K]
                                             atlas grouped by name: which machine, where, how big
  dinnno data where QUERY                    every copy whose name contains QUERY, and whether its path still exists
  dinnno data add --name N --kind K --path P [--host H] [--source S] [--version V] [--projects a,b]
                  [--license-gate TEXT] [--evidence TEXT] [--note TEXT]
                                             measure bytes/files of P on H (default: this machine) and record it;
                                             the same host+path is updated in place (blank options keep the old
                                             value, --projects is added to the old list)
  dinnno data rm-entry HOST PATH             drop one entry from the atlas (files are never touched)
  dinnno data check [--host H]               re-measure every entry: paths gone, sizes changed
  dinnno data import ATLAS.jsonl             add/update many entries at once; each line goes to its own `host`

One copy = one line in ~/.dinnno/data/atlas.jsonl on the machine that holds it (fields: name kind host path bytes files
symlink_to source version projects evidence license_gate note updated). Like dinnno gpu, this file is piped to
each host over ssh and run there as `_host <op>`; nothing is installed. Host side stays python 3.6-compatible
(hangang). Hosts come from config/gpu_hosts.json ($DINNNO_GPU_HOSTS overrides).
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import fcntl
import json
import os
import shlex
import socket
import subprocess
import sys
from contextlib import contextmanager

SELF = os.path.realpath(__file__)
STATE = os.path.expanduser("~/.dinnno/data")
ATLAS, LOCK = os.path.join(STATE, "atlas.jsonl"), os.path.join(STATE, "lock")
KINDS = ("dataset", "ckpt", "bodymodel", "cache")
FIELDS = ("name", "kind", "host", "path", "bytes", "files", "symlink_to", "source", "version", "projects",
          "evidence", "license_gate", "note", "updated")


# ---------------------------------------------------------------- host side (python 3.6+, runs on the machine)

@contextmanager
def atlas(write):
    if not os.path.isdir(STATE):
        if not write:
            yield []
            return
        os.makedirs(STATE)
    with open(LOCK, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        rows = []
        if os.path.exists(ATLAS):
            with open(ATLAS) as f:
                rows = [json.loads(l) for l in f if l.strip()]
        yield rows
        if write:
            tmp = ATLAS + ".tmp"
            with open(tmp, "w") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            os.replace(tmp, ATLAS)


def measure(path):
    """bytes and files under path (a symlinked path is measured at its target). None when it does not exist."""
    if not os.path.lexists(path):
        return None
    link = os.path.realpath(path) if os.path.islink(path) else None
    root = link or path
    if not os.path.exists(root):
        return {"exists": False, "symlink_to": link, "bytes": 0, "files": 0}
    if os.path.isfile(root):
        return {"exists": True, "symlink_to": link, "bytes": os.stat(root).st_size, "files": 1}
    total, files, stack = 0, 0, [root]
    while stack:
        d = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError:
            continue
        for x in it:
            try:
                if x.is_dir(follow_symlinks=False):
                    stack.append(x.path)
                elif x.is_file(follow_symlinks=False):
                    total += x.stat(follow_symlinks=False).st_size
                    files += 1
            except OSError:
                pass
    return {"exists": True, "symlink_to": link, "bytes": total, "files": files}


def nice():
    try:
        os.nice(19)
        subprocess.call(["ionice", "-c3", "-p", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def upsert(rows, e):
    for i, r in enumerate(rows):
        if r["path"] == e["path"]:
            rows[i] = e
            return "갱신"
    rows.append(e)
    return "추가"


def op_list(p):
    with atlas(False) as rows:
        rows = list(rows)
    if p.get("probe") == "exists":
        for r in rows:
            r["exists_now"] = os.path.exists(r["path"])
    elif p.get("probe") == "size":
        nice()
        for r in rows:
            m = measure(r["path"])
            r["now"] = m
    return {"rows": rows}


def op_add(p):
    e = p["entry"]
    path = os.path.abspath(os.path.expanduser(e["path"]))
    nice()
    m = measure(path)
    if m is None or not m["exists"]:
        raise SystemExit("경로가 없다: " + path)
    e.update(path=path, bytes=m["bytes"], files=m["files"], symlink_to=m["symlink_to"])
    with atlas(True) as rows:
        old = next((r for r in rows if r["path"] == path), None)
        if old:  # re-adding the same path: blank fields keep the old value, projects accumulate
            for k, v in old.items():
                if e.get(k) in (None, "", []): e[k] = v
            e["projects"] = sorted(set(old.get("projects") or []) | set(e.get("projects") or []))
            e["symlink_to"] = m["symlink_to"]
        how = upsert(rows, e)
    return {"how": how, "entry": e}


def op_import(p):
    out = {"추가": 0, "갱신": 0}
    with atlas(True) as rows:
        for e in p["entries"]:
            out[upsert(rows, e)] += 1
    return out


def op_rm(p):
    with atlas(True) as rows:
        hit = [r for r in rows if r["path"] == p["path"]]
        if not hit:
            raise SystemExit("장부에 없음: " + p["path"])
        rows[:] = [r for r in rows if r["path"] != p["path"]]
    return {"removed": hit}


def op_disk(p):
    seen, out = set(), []
    for d in p["paths"]:
        d = os.path.expanduser(d)
        if not os.path.exists(d):
            out.append({"path": d, "missing": True})
            continue
        st = os.statvfs(d)
        dev = os.stat(d).st_dev
        if dev in seen:
            continue
        seen.add(dev)
        out.append({"path": d, "total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize})
    return {"disks": out, "home": os.path.expanduser("~")}


HOST_OPS = {"list": op_list, "add": op_add, "import": op_import, "rm": op_rm, "disk": op_disk}


# ---------------------------------------------------------------- client side

def hosts():
    path = os.environ.get("DINNNO_GPU_HOSTS") or os.path.join(os.path.dirname(os.path.dirname(SELF)), "config/gpu_hosts.json")
    with open(path) as f:
        return {h["name"]: h for h in json.load(f)["hosts"]}


def is_local(h):
    return socket.gethostname() == h["hostname"]


def local_host():
    return next((n for n, h in hosts().items() if is_local(h)), None)


def call(h, op, payload, timeout=60):
    if is_local(h):
        cmd, inp = [sys.executable, SELF, "_host", op, json.dumps(payload)], None
    else:
        d = "~/.dinnno/data"
        remote = ("mkdir -p {d} && cat > {d}/.new.$$ && mv {d}/.new.$$ {d}/dinnno_data.py && "
                  "exec python3 {d}/dinnno_data.py _host {op} {arg}").format(d=d, op=op, arg=shlex.quote(json.dumps(payload)))
        with open(SELF, "rb") as f:
            cmd, inp = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", h["ssh"], remote], f.read()
    try:
        r = subprocess.run(cmd, input=inp, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("{}: {}s 안에 응답 없음".format(h["name"], timeout))
    if r.returncode:
        err = r.stderr.decode(errors="replace").strip().splitlines() or ["exit " + str(r.returncode)]
        raise RuntimeError("{}: {}".format(h["name"], err[-1]))
    return json.loads(r.stdout)


def gather(names, op, payload, timeout=60):
    hs = hosts()
    def one(n):
        try: return n, call(hs[n], op, payload, timeout), None
        except RuntimeError as ex: return n, None, str(ex)
    with cf.ThreadPoolExecutor(max(1, len(names))) as ex:
        return list(ex.map(one, names))


def size(b):
    for unit in ("B", "K", "M", "G", "T"):
        if b < 1024 or unit == "T":
            return "{:.0f}{}".format(b, unit) if unit in ("B", "K") else "{:.1f}{}".format(b, unit)
        b /= 1024.0


def pick(names):
    hs = hosts()
    bad = [n for n in names if n not in hs]
    if bad: raise SystemExit("모르는 머신: {} (config/gpu_hosts.json: {})".format(", ".join(bad), ", ".join(hs)))
    return names or list(hs)


def collect(names, probe=None, timeout=60):
    rows, fails = [], []
    for n, res, err in gather(pick(names), "list", {"probe": probe}, timeout):
        if err: fails.append(err); continue
        rows += res["rows"]
    return rows, fails


def warn_fails(fails):
    for f in fails: print("접속 실패 — " + f + " (이 머신의 사본은 목록에서 빠졌다)")


def copy_line(r, mark=""):
    link = " → " + r["symlink_to"] if r.get("symlink_to") else ""
    return "  {}{:<8} {:<60} {:>8} {:>8} files{}".format(mark, r["host"], r["path"] + link, size(r.get("bytes") or 0),
                                                          r.get("files") or 0, "  [" + ",".join(r.get("projects") or []) + "]")


def cmd_ls(a):
    rows, fails = collect([a.host] if a.host else [])
    rows = [r for r in rows if (not a.project or a.project in (r.get("projects") or []))
            and (not a.kind or r.get("kind") == a.kind)]
    warn_fails(fails)
    if not rows: print("atlas에 해당 항목이 없다."); return
    by = {}
    for r in rows: by.setdefault(r["name"], []).append(r)
    for name in sorted(by):
        cs = by[name]
        real = [r for r in cs if not r.get("symlink_to")]
        gate = next((r["license_gate"] for r in cs if r.get("license_gate")), "")
        print("■ {} [{}] 사본 {}개{}, 합 {}{}".format(name, cs[0].get("kind", "?"), len(real),
              " + 심링크 {}개".format(len(cs) - len(real)) if len(cs) > len(real) else "",
              size(sum(r.get("bytes") or 0 for r in real)), " — 라이선스: " + gate if gate else ""))
        for r in sorted(cs, key=lambda r: (r["host"], r["path"])): print(copy_line(r))


def cmd_where(a):
    rows, fails = collect([], probe="exists")
    q = a.query.lower()
    hit = [r for r in rows if q in r["name"].lower()]
    warn_fails(fails)
    if not hit:
        print("'{}'에 해당하는 사본이 atlas에 없다. 새로 받으면 받은 머신에서 dinnno data add로 등록한다.".format(a.query)); return
    for name in sorted({r["name"] for r in hit}):
        cs = [r for r in hit if r["name"] == name]
        r0 = cs[0]
        meta = ", ".join(x for x in ("source " + r0["source"] if r0.get("source") else "",
                                     "version " + r0["version"] if r0.get("version") else "",
                                     "라이선스 " + r0["license_gate"] if r0.get("license_gate") else "") if x)
        print("■ {} [{}]{}".format(name, r0.get("kind", "?"), " — " + meta if meta else ""))
        for r in sorted(cs, key=lambda r: (r["host"], r["path"])):
            print(copy_line(r, "✓ " if r["exists_now"] else "✗ ") + ("" if r["exists_now"] else "  경로 없음"))
    print("\n✓ 경로 있음 · ✗ 장부에만 있음(dinnno data check로 확인, 정리는 rm-entry)")


def entry_from(a, host):
    if a.kind not in KINDS: raise SystemExit("--kind는 {} 중 하나".format("|".join(KINDS)))
    return {"name": a.name, "kind": a.kind, "host": host, "path": a.path, "source": a.source or "", "version": a.version or "",
            "projects": [x.strip() for x in (a.projects or "").split(",") if x.strip()], "evidence": a.evidence or "",
            "license_gate": a.license_gate or "", "note": a.note or "", "updated": dt.date.today().isoformat()}


def cmd_add(a):
    host = a.host or local_host()
    if not host: raise SystemExit("이 머신이 config/gpu_hosts.json에 없다 — --host로 고른다")
    remote = not is_local(hosts()[pick([host])[0]])
    if remote and not a.path.startswith("/"): raise SystemExit("원격 머신이면 --path는 그 머신의 절대 경로로 준다")
    e = entry_from(a, host)
    e["path"] = a.path if remote else os.path.abspath(os.path.expanduser(a.path))
    r = call(hosts()[pick([host])[0]], "add", {"entry": e}, timeout=3600)
    x = r["entry"]
    print("{} {}: {} {}:{} {} {} files{}".format(r["how"], x["name"], x["kind"], host, x["path"], size(x["bytes"]), x["files"],
                                               " (→ " + x["symlink_to"] + ")" if x.get("symlink_to") else ""))


def cmd_rm(a):
    r = call(hosts()[pick([a.host])[0]], "rm", {"path": a.path})
    for x in r["removed"]: print("atlas에서 뺌(파일은 그대로): {} {}:{}".format(x["name"], a.host, x["path"]))


def cmd_check(a):
    rows, fails = collect([a.host] if a.host else [], probe="size", timeout=3600)
    warn_fails(fails)
    gone, moved, ok = [], [], 0
    for r in rows:
        m = r["now"]
        if m is None or not m["exists"]: gone.append(r); continue
        old = r.get("bytes") or 0
        if old != m["bytes"] or (r.get("files") or 0) != m["files"]: moved.append((r, m))
        else: ok += 1
    print("항목 {}개 — 그대로 {}, 경로 사라짐 {}, 크기·파일 수 변동 {}".format(len(rows), ok, len(gone), len(moved)))
    for r in gone: print("  사라짐 {} {}:{}  → 옮겼으면 새 경로로 add, 지웠으면 rm-entry".format(r["name"], r["host"], r["path"]))
    for r, m in moved:
        d = m["bytes"] - (r.get("bytes") or 0)
        print("  변동   {} {}:{}  {} {} files → {} {} files ({}{} B)  → 맞으면 같은 경로로 add해 갱신".format(
            r["name"], r["host"], r["path"], size(r.get("bytes") or 0), r.get("files") or 0, size(m["bytes"]), m["files"],
            "+" if d >= 0 else "", d))


def cmd_import(a):
    hs, by, bad = hosts(), {}, []
    with open(a.file) as f:
        for k, l in enumerate(f, 1):
            if not l.strip(): continue
            e = json.loads(l)
            miss = [x for x in ("name", "kind", "host", "path") if not e.get(x)]
            if miss or e["host"] not in hs or e["kind"] not in KINDS or not e["path"].startswith("/"):
                bad.append("{}행: {}".format(k, "필드 없음 " + ",".join(miss) if miss else
                                             "모르는 host " + e["host"] if e["host"] not in hs else
                                             "kind " + e["kind"] if e["kind"] not in KINDS else "상대 경로 " + e["path"]))
                continue
            e = {x: e.get(x) for x in FIELDS if x in e}
            e.setdefault("updated", dt.date.today().isoformat())
            by.setdefault(e["host"], []).append(e)
    if bad: raise SystemExit("가져오지 않았다 — 고칠 줄:\n  " + "\n  ".join(bad))
    for n in by:
        try:
            r = call(hs[n], "import", {"entries": by[n]})
            print("{}: 추가 {} · 갱신 {}".format(n, r["추가"], r["갱신"]))
        except RuntimeError as ex:
            print("실패 — {}".format(ex))


def cmd_hosts(a):
    hs = hosts()
    names = pick(a.hosts)
    paths = {n: ["~"] + hs[n].get("workspace", []) + hs[n].get("data_root", []) + hs[n].get("env_root", []) for n in names}
    def one(n):
        h = hs[n]
        try: return n, call(h, "disk", {"paths": paths[n]}, 40), None
        except RuntimeError as ex: return n, None, str(ex)
    with cf.ThreadPoolExecutor(len(names)) as ex:
        res = list(ex.map(one, names))
    head = {"queue": "장부·대기열 (dinnno gpu run)", "manual": "웹 예약 (dinnno gpu request)", "slurm": "Slurm (sbatch)"}
    for n, r, err in res:
        h = hs[n]
        gpus = " + ".join("{} {}G ×{}".format(g["model"], g["mem"], g["count"]) for g in h.get("gpus", [])) or "gpus 미기입"
        print("\n■ {} — {} — {}{}".format(n, gpus, head[h["kind"]], ", 사용 종료 " + h["until"] if h.get("until") else ""))
        for k, label in (("workspace", "workspace"), ("data_root", "data     "), ("env_root", "env      ")):
            print("  {}: {}".format(label, ", ".join(h.get(k) or []) or "(미조사)"))
        if h.get("notes"): print("  notes    : " + h["notes"])
        if err: print("  디스크   : 접속 실패 — " + err); continue
        print("  home     : " + r["home"])
        for d in r["disks"]:
            if d.get("missing"): print("  디스크   : {} 경로 없음(config 확인)".format(d["path"])); continue
            used = 1 - d["free"] / d["total"] if d["total"] else 0
            print("  디스크   : {:<40} 여유 {} / {} ({:.0f}% 사용)".format(d["path"], size(d["free"]), size(d["total"]), used * 100))


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "_host":
        print(json.dumps(HOST_OPS[sys.argv[2]](json.loads(sys.argv[3])), ensure_ascii=False))
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "hosts":
        ap = argparse.ArgumentParser(prog="dinnno hosts", description="machine layout: GPUs, roots, notes, free disk")
        ap.add_argument("hosts", nargs="*")
        return cmd_hosts(ap.parse_args(sys.argv[2:]))
    ap = argparse.ArgumentParser(prog="dinnno data", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="op")
    sub.required = True
    s = sub.add_parser("ls"); s.add_argument("--host"); s.add_argument("--project"); s.add_argument("--kind"); s.set_defaults(fn=cmd_ls)
    s = sub.add_parser("where"); s.add_argument("query"); s.set_defaults(fn=cmd_where)
    s = sub.add_parser("add")
    for k in ("--name", "--kind", "--path"): s.add_argument(k, required=True)
    for k in ("--host", "--source", "--version", "--projects", "--license-gate", "--evidence", "--note"): s.add_argument(k)
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("rm-entry"); s.add_argument("host"); s.add_argument("path"); s.set_defaults(fn=cmd_rm)
    s = sub.add_parser("check"); s.add_argument("--host"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("import"); s.add_argument("file"); s.set_defaults(fn=cmd_import)
    a = ap.parse_args()
    try: a.fn(a)
    except RuntimeError as ex: raise SystemExit(str(ex))


if __name__ == "__main__":
    main()
