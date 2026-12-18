#!/usr/bin/env python3
"""한강 차선 CLI. jun에서 부르면 ssh(ControlMaster 소켓)로 한강 쪽 사본(--here)에 넘긴다.

  lanectl init                       설정 틀을 ~/.dinnno/hangang/lanes/config.json에 만든다
  lanectl check                      설정에 아직 안 채운 값(계정 날 채울 것)을 보여 준다
  lanectl deploy                     코드·설정을 한강 {root}/bin, {root}/config.json으로 올린다
  lanectl add --project P -f run.json | --name … --cmd … --gpu-mem G --ram G [...]
  lanectl rm P NAME                  줄에서 빼거나(대기), 돌고 있으면 끈다
  lanectl retry P NAME               failed·watch_stop·cancelled run을 이어받기로 다시 줄 앞에
  lanectl hold LANE | release LANE   칸 재제출을 막는다/푼다(지금 도는 job은 그대로)
  lanectl status [--json]            칸별 주인/빌린 프로젝트, 슬롯별 run, 줄 길이, GPU-시간
  lanectl tick                       한 번: 고아 run 되돌리기 + job 없는 칸 중 할 일 있는 칸 제출
  lanectl keep [--once]              jun에서 tick을 keeper_every_s마다, 매일 collect_hour에 collect
  lanectl collect [--project P] [--dry-run]   run 출력을 프로젝트가 정한 곳으로 rsync
"""
import argparse
import datetime
import fcntl
import threading
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lanelib as L  # noqa: E402

CODE = ["lanelib.py", "lane_runner.py", "lanectl.py", "lane.sbatch"]
HERE_CMDS = ("add", "rm", "retry", "hold", "release", "status", "tick", "collect-plan")


def jun_config_path():
    return os.environ.get("LANES_CONFIG") or os.path.expanduser("~/.dinnno/hangang/lanes/config.json")


def load(here):
    if here:
        root = os.path.dirname(HERE)
        cfg = L.load_config(os.path.join(root, "config.json"))
        cfg["root"] = root
        return cfg
    p = jun_config_path()
    if not os.path.exists(p):
        raise SystemExit("설정 없음: %s (lanectl init)" % p)
    cfg = L.load_config(p)
    if not cfg.get("account"):
        raise SystemExit("account가 비어 있다: 계정이 나오기 전에는 한강에 접속하지 않는다(lanectl check)")
    return cfg


# ---------------------------------------------------------------- 한강 쪽(--here)에서 도는 일

def h_add(cfg, a):
    e = json.load(sys.stdin if a.file == "-" else open(a.file))
    e = L.add_run(cfg, a.project, e)
    print("줄에 넣음: %s/%s (GPU %sG, RAM %sG, 대기 %d개)" % (a.project, e["name"], e["gpu_mem_gb"], e["ram_gb"],
                                                      len(L.tickets(cfg["root"], a.project))))


def h_rm(cfg, a):
    e, s = L.load_run(cfg["root"], a.project, a.name)
    if s is None:
        raise SystemExit("없는 run %s/%s" % (a.project, a.name))
    if s["status"] == "queued":
        found = L.drop_ticket(cfg["root"], a.project, a.name)
        if not found:
            # 예약 중인 표와 경합한 경우에도 launch 직전/직후 CANCEL 검사가 잡는다.
            open(os.path.join(L.run_dir(cfg["root"], a.project, a.name), "CANCEL"), "w").close()
        s["status"] = "cancelled"
        L.save_state(cfg["root"], a.project, a.name, s)
        print("줄에서 뺌: %s/%s%s" % (a.project, a.name, " (줄 표 없음)" if not found else ""))
    elif s["status"] == "running":
        open(os.path.join(L.run_dir(cfg["root"], a.project, a.name), "CANCEL"), "w").close()
        print("끄기 요청: %s/%s (다음 tick에 칸이 SIGKILL)" % (a.project, a.name))
    else:
        print("이미 %s" % s["status"])


def h_retry(cfg, a):
    e, s = L.load_run(cfg["root"], a.project, a.name)
    if s is None or s["status"] not in ("failed", "watch_stop", "cancelled"):
        raise SystemExit("retry는 failed·watch_stop·cancelled run만: %s" % (s and s["status"]))
    c = os.path.join(L.run_dir(cfg["root"], a.project, a.name), "CANCEL")
    if os.path.exists(c):
        os.remove(c)
    s["attempts"] = 0
    s["last_end"] = "failed"
    L.requeue(cfg["root"], a.project, a.name, s, 0, "lanectl retry")
    print("다시 줄 앞에: %s/%s" % (a.project, a.name))


def h_hold(cfg, a, on):
    d = L.lane_dir(cfg["root"], a.lane)
    if not os.path.isdir(d):
        os.makedirs(d)
    f = os.path.join(d, "HOLD")
    if on:
        open(f, "w").close()
    elif os.path.exists(f):
        os.remove(f)
    print("칸 %d 재제출 %s" % (a.lane, "막음" if on else "풂"))


def h_tick(cfg, _a):
    jobs = L.my_jobs()
    live = set(j["id"] for j in jobs if j["state"] in L.LIVE)
    orphans = L.sweep_orphans(cfg, live)
    out = {"orphans": orphans, "submitted": [], "errors": []}
    for lid, why in L.plan_submissions(cfg, jobs):
        segment = max([s.get("segment", 0) for s in L.lane_states(cfg["root"], lid)] or [0]) + 1
        ok, msg = L.submit_lane(cfg, lid, segment)
        (out["submitted"] if ok else out["errors"]).append({"lane": lid, "for": why, "msg": msg})
        L.event(cfg["root"], lid, ev="keeper_submit", ok=ok, msg=msg, project=why)
    out["status"] = L.status(cfg, L.my_jobs())
    print(json.dumps(out, ensure_ascii=False))


def here(cfg, a):
    if a.cmd == "add":
        h_add(cfg, a)
    elif a.cmd == "rm":
        h_rm(cfg, a)
    elif a.cmd == "retry":
        h_retry(cfg, a)
    elif a.cmd in ("hold", "release"):
        h_hold(cfg, a, a.cmd == "hold")
    elif a.cmd == "status":
        print(json.dumps(L.status(cfg), ensure_ascii=False))
    elif a.cmd == "tick":
        h_tick(cfg, a)
    elif a.cmd == "collect-plan":
        print(json.dumps(L.collect_plan(cfg), ensure_ascii=False))


# ---------------------------------------------------------------- jun 쪽

class SshDown(RuntimeError):
    pass


def sync_config(cfg, force=False):
    """jun 설정이 마지막으로 올린 것과 다르면 한강 사본을 먼저 바꾼다(칸 job은 다음 구간부터 새 값)."""
    import hashlib
    with open(jun_config_path(), "rb") as f:
        h = hashlib.md5(f.read()).hexdigest()
    mark = os.path.join(cfg["state_dir"], "deployed_config.md5")
    if not force and os.path.exists(mark):
        with open(mark) as f:
            if f.read() == h:
                return
    r = subprocess.run(["rsync", "-a", "-e", ssh_e(cfg["ssh"][:-1]), jun_config_path(),
                        "%s:%s/config.json" % (host_of(cfg), cfg["root"])], stderr=subprocess.PIPE, universal_newlines=True)
    if r.returncode:
        raise SshDown("설정 올리기 실패: " + r.stderr.strip()[-200:])
    with L.atomic_writer(mark) as f:
        f.write(h)


def remote(cfg, args, stdin=None):
    sync_config(cfg)
    timeout = cfg["remote_timeout_s"] + 60
    try:
        r = subprocess.run(L.remote_cmd(cfg, args), input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SshDown("ssh %ds 응답 없음" % timeout)
    if r.returncode in (124, 137):
        raise SshDown("한강 명령 %ds 시간 제한: %s" % (cfg["remote_timeout_s"], " ".join(args)))
    if r.returncode == 255:
        raise SshDown("ssh 실패(소켓이 끊겼으면 jun에서 사람이 다시 로그인: ssh hangang): " + r.stderr.strip()[-200:])
    if r.returncode:
        raise SystemExit(r.stderr.strip() or r.stdout.strip() or "원격 rc %d" % r.returncode)
    return r.stdout


def remote_json(cfg, args):
    return json.loads(remote(cfg, args).strip().splitlines()[-1])


def ssh_e(argv):
    return " ".join(shlex.quote(x) for x in argv)


def host_of(cfg):
    return cfg["ssh"][-1]


def cmd_init(_a):
    p = jun_config_path()
    if os.path.exists(p):
        raise SystemExit("이미 있음: %s" % p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    shutil.copy(os.path.join(HERE, "config.example.json"), p)
    print("만듦: %s — lanectl check로 채울 값을 본다" % p)


def todo_values(cfg_raw):
    out = []

    def walk(x, path):
        if isinstance(x, dict):
            for k, v in x.items():
                if not k.startswith("_"):
                    walk(v, path + [k])
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, path + [str(i)])
        elif x is None or (isinstance(x, str) and "TODO" in x):
            out.append(".".join(path))
    walk(cfg_raw, [])
    return out


def cmd_check(_a):
    raw = json.load(open(jun_config_path()))
    todo = todo_values(raw)
    cfg = L.resolve(raw)
    for t in todo:
        print("채울 값: %s" % t)
    owners = {}
    for lane in cfg["lanes"]:
        owners[lane["owner"]] = owners.get(lane["owner"], 0) + 1
    print("칸 %d개: %s / 동시 job 한도 %s" % (len(cfg["lanes"]), ", ".join("%s %d" % kv for kv in owners.items()), cfg["max_jobs"]))
    if len(cfg["lanes"]) > cfg["max_jobs"]:
        print("경고: 칸 수가 동시 job 한도보다 많다")
    if cfg["save_timeout_s"] + 120 > cfg["stop_margin_s"]:
        print("경고: save_timeout_s + 120 > stop_margin_s — 저장 기다리다 walltime SIGKILL을 맞는다")
    print("root(한강): %s" % cfg["root"])
    sys.exit(1 if todo else 0)


def cmd_deploy(cfg, _a):
    r = cfg["root"]
    remote_mk = cfg["ssh"] + ["mkdir -p %s" % " ".join(shlex.quote(os.path.join(r, d)) for d in ("bin", "logs", "queue", "runs", "lanes"))]
    if subprocess.run(remote_mk).returncode:
        raise SshDown("deploy: mkdir 실패")
    e = ssh_e(cfg["ssh"][:-1])
    files = [os.path.join(HERE, f) for f in CODE]
    for argv in (["rsync", "-a", "-e", e] + files + ["%s:%s/bin/" % (host_of(cfg), r)],
                 ["rsync", "-a", "-e", e, jun_config_path(), "%s:%s/config.json" % (host_of(cfg), r)]):
        if subprocess.run(argv).returncode:
            raise SshDown("deploy: rsync 실패")
    sync_config(cfg, force=True)
    print("올림: %s/bin, %s/config.json" % (r, r))


def entry_from_flags(a):
    if a.file:
        return json.load(sys.stdin if a.file == "-" else open(a.file))
    e = {"name": a.name, "cmd": a.cmd_, "gpu_mem_gb": a.gpu_mem, "ram_gb": a.ram}
    for k, v in (("resume_cmd", a.resume_cmd), ("cwd", a.cwd), ("out", a.out), ("hours", a.hours),
                 ("max_hours", a.max_hours), ("done_check", a.done), ("fail_check", a.fail),
                 ("save_check", a.save), ("on_stop", a.on_stop), ("retries", a.retries)):
        if v is not None:
            e[k] = v
    if a.watch:
        e["watch"] = {"cmd": a.watch, "every_min": a.watch_every, "stop_exit": a.watch_stop_exit}
    if a.include:
        e["collect"] = [{"dest": a.dest, "include": a.include, "when": "always"}]
    missing = [k for k in ("name", "cmd", "gpu_mem_gb", "ram_gb") if e[k] is None]
    if missing:
        raise SystemExit("필수: %s (또는 -f run.json)" % ", ".join(missing))
    return e


def cache_path(cfg):
    return os.path.join(cfg["state_dir"], "status.json")


def save_cache(cfg, st):
    st["fetched"] = round(time.time())
    L.write_json(cache_path(cfg), st)


def render(st, stale=None):
    lines = []
    if stale:
        lines.append("⚠ 한강 접속 실패 — %s 기준 캐시: %s" % (time.strftime("%m-%d %H:%M", time.localtime(st.get("fetched", 0))), stale))
    sa = st.get("sacct_gpu_hours") or {}
    for ln in st["lanes"]:
        job = ", ".join("%s %s" % (j["id"], j["state"]) for j in ln["jobs"]) or "job 없음"
        who = ln["owner"] + (" (빌림: %s)" % ", ".join(ln["borrowers"]) if ln["borrowers"] else "")
        lines.append("칸%d %s — %s, 구간 %s%s, sacct %.1f GPU-h" % (ln["id"], who, job, ln["segment"] or "-",
                                                                " HOLD" if ln["hold"] else "", sa.get("lane%d" % ln["id"], 0.0)))
        for g in sorted(ln["slots"]):
            label = g if "/GPU" in g else "GPU%s" % g
            lines.append("    %s: %s" % (label, ", ".join(ln["slots"][g]) or "비어 있음"))
    lines.append("")
    for p, v in st["projects"].items():
        c = ", ".join("%s %d" % kv for kv in sorted(v["counts"].items())) or "run 없음"
        lines.append("%-15s 줄 %d개 | %s | run GPU-h %.1f" % (p, v["queue"], c, v["gpu_hours"]))
    recent = sorted((r for r in st.get("runs", []) if r.get("preempted_at")),
                    key=lambda r: r["preempted_at"], reverse=True)[:10]
    if recent:
        lines.append("최근 선점:")
        for r in recent:
            when = time.strftime("%m-%d %H:%M", time.localtime(r["preempted_at"]))
            lines.append("    %s %s/%s → %s" % (when, r["project"], r["name"], r["preempted_by"]))
    return "\n".join(lines)


def cmd_status(cfg, a):
    try:
        st = remote_json(cfg, ["status"])
        save_cache(cfg, st)
        stale = None
    except SshDown as ex:
        st = L.read_json(cache_path(cfg))
        if st is None:
            raise SystemExit(str(ex))
        stale = str(ex)
    print(json.dumps(st, ensure_ascii=False, indent=1) if a.json else render(st, stale))


def keeper_log(cfg, msg):
    try:
        os.makedirs(cfg["state_dir"], exist_ok=True)
        with open(os.path.join(cfg["state_dir"], "keeper.log"), "a") as f:
            f.write("%s %s\n" % (time.strftime("%F %T"), msg))
    except OSError:
        pass  # 상태 캐시와 로그가 같은 디스크에 있다.


def keeper_round(cfg):
    try:
        out = remote_json(cfg, ["tick"])
    except (SshDown, SystemExit) as ex:
        keeper_log(cfg, "ssh 실패: %s" % ex)
        return False
    save_cache(cfg, out["status"])
    for s in out["submitted"]:
        keeper_log(cfg, "SUBMIT 칸%d (%s 줄) -> job %s" % (s["lane"], s["for"], s["msg"]))
    for s in out["errors"]:
        keeper_log(cfg, "FAIL 칸%d: %s" % (s["lane"], s["msg"]))
    if out["orphans"]:
        keeper_log(cfg, "고아 run %d개 되돌림" % out["orphans"])
    return True


def keeper_delay(cfg, failures):
    return min(600, cfg["keeper_every_s"] * 2 ** min(failures, 10))


def collect_locked(cfg, project, dry, day=None):
    os.makedirs(cfg["state_dir"], exist_ok=True)
    marker = os.path.join(cfg["state_dir"], "last_collect.json")
    with open(os.path.join(cfg["state_dir"], "collect.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("collect 진행 중")
        if day and L.read_json(marker, {}).get("date") == day:
            return
        n = do_collect(cfg, project, dry)
        if day:
            L.write_json(marker, {"date": day, "items": n})
            keeper_log(cfg, "collect %d건" % n)


def daily_collect(cfg, day):
    try:
        collect_locked(cfg, None, False, day)
        return True
    except (Exception, SystemExit) as ex:
        keeper_log(cfg, "collect 실패: %s" % ex)
        return False


def cmd_keep(cfg, a):
    deployed = False
    failures = 0
    worker = None
    marker = os.path.join(cfg["state_dir"], "last_collect.json")
    keeper_log(cfg, "keeper 시작 pid %d" % os.getpid())
    while True:
        if not deployed:
            try:
                cmd_deploy(cfg, a)
                deployed = True
            except (SshDown, OSError) as ex:
                keeper_log(cfg, "deploy 실패: %s" % ex)
        try:
            ok = deployed and keeper_round(cfg)
            round_ok = ok
            today = datetime.date.today().isoformat()
            if (ok and datetime.datetime.now().hour >= cfg["collect_hour"]
                    and (worker is None or not worker.is_alive())
                    and L.read_json(marker, {}).get("date") != today):
                if a.once:
                    round_ok = daily_collect(cfg, today)
                else:
                    worker = threading.Thread(target=daily_collect, args=(cfg, today), daemon=True)
                    worker.start()
        except OSError as ex:
            keeper_log(cfg, "tick 실패: %s" % ex)
            round_ok = False
        if a.once:
            return 0 if round_ok else 1
        failures = 0 if round_ok else failures + 1
        time.sleep(keeper_delay(cfg, failures))


def do_collect(cfg, project, dry):
    plan = remote_json(cfg, ["collect-plan"])
    done_path = os.path.join(cfg["state_dir"], "collected.json")
    done = L.read_json(done_path, {}) or {}
    n = 0
    e = ssh_e(cfg["ssh"][:-1])
    for it in plan:
        key = "%s/%s#%d" % (it["project"], it["run"], it["rule"])
        if (project and it["project"] != project) or (it["when"] == "done" and key in done):
            continue
        host, _, path = it["dest"].rpartition(":")
        local = not host or host == cfg["local_host"]
        target = path if local else os.path.join(cfg["state_dir"], "stage", it["project"], it["run"], str(it["rule"]))
        print("%s %s: %d개 → %s" % ("(dry) " if dry else "", key, len(it["files"]), it["dest"]))
        if dry:
            continue
        os.makedirs(target, exist_ok=True)
        with tempfile.NamedTemporaryFile("w") as lst:
            lst.write("\n".join(it["files"]) + "\n")
            lst.flush()
            r = subprocess.run(["rsync", "-a", "-r", "--files-from=" + lst.name, "-e", e,
                                "%s:%s/" % (host_of(cfg), it["src"]), target.rstrip("/") + "/"])
            if r.returncode == 255:
                raise SshDown("collect rsync ssh 실패")
            if r.returncode:
                print("  rsync 실패 rc %d" % r.returncode)
                continue
            if not local:   # 한강에서 바로 다른 머신으로 못 보낸다(OTP 소켓은 jun에만): jun을 거쳐 보낸다
                subprocess.run(cfg["dest_ssh"] + [host, "mkdir -p " + shlex.quote(path)])
                r = subprocess.run(["rsync", "-a", "-e", ssh_e(cfg["dest_ssh"]), target.rstrip("/") + "/", it["dest"].rstrip("/") + "/"])
                if r.returncode:
                    print("  %s로 보내기 실패 rc %d (stage 남김: %s)" % (host, r.returncode, target))
                    continue
                shutil.rmtree(target)
        if it["when"] == "done":
            done[key] = round(time.time())
            L.write_json(done_path, done)
        n += 1
    return n


def cmd_collect(cfg, a):
    try:
        collect_locked(cfg, a.project, a.dry_run)
    except SshDown as ex:
        raise SystemExit(str(ex))


def parser():
    ap = argparse.ArgumentParser(prog="lanectl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--here", action="store_true", help=argparse.SUPPRESS)
    sp = ap.add_subparsers(dest="cmd")
    sp.add_parser("init")
    sp.add_parser("check")
    sp.add_parser("deploy")
    p = sp.add_parser("add")
    p.add_argument("--project", required=True)
    p.add_argument("-f", "--file", help="run 항목 JSON(- 는 stdin)")
    p.add_argument("--name")
    p.add_argument("--cmd", dest="cmd_")
    p.add_argument("--resume-cmd")
    p.add_argument("--cwd")
    p.add_argument("--out")
    p.add_argument("--gpu-mem", type=float)
    p.add_argument("--ram", type=float)
    p.add_argument("--hours", type=float)
    p.add_argument("--max-hours", type=float)
    p.add_argument("--done")
    p.add_argument("--fail")
    p.add_argument("--save")
    p.add_argument("--on-stop", choices=("signal", "kill"))
    p.add_argument("--retries", type=int)
    p.add_argument("--watch")
    p.add_argument("--watch-every", type=float, default=30)
    p.add_argument("--watch-stop-exit", type=int, default=10)
    p.add_argument("--include", action="append", help="이 run만의 회수 패턴(--dest와 함께)")
    p.add_argument("--dest")
    for c in ("rm", "retry"):
        p = sp.add_parser(c)
        p.add_argument("project")
        p.add_argument("name")
    for c in ("hold", "release"):
        sp.add_parser(c).add_argument("lane", type=int)
    sp.add_parser("status").add_argument("--json", action="store_true")
    sp.add_parser("tick")
    sp.add_parser("keep").add_argument("--once", action="store_true")
    p = sp.add_parser("collect")
    p.add_argument("--project")
    p.add_argument("--dry-run", action="store_true")
    sp.add_parser("collect-plan")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    if a.cmd is None:
        parser().print_help()
        return 1
    if a.here:
        here(load(True), a)
        return 0
    if a.cmd == "init":
        return cmd_init(a)
    if a.cmd == "check":
        return cmd_check(a)
    cfg = load(False)
    try:
        if a.cmd == "deploy":
            cmd_deploy(cfg, a)
        elif a.cmd == "add":
            e = entry_from_flags(a)
            sys.stdout.write(remote(cfg, ["add", "--project", a.project, "-f", "-"], stdin=json.dumps(e)))
        elif a.cmd in ("rm", "retry"):
            sys.stdout.write(remote(cfg, [a.cmd, a.project, a.name]))
        elif a.cmd in ("hold", "release"):
            sys.stdout.write(remote(cfg, [a.cmd, str(a.lane)]))
        elif a.cmd == "status":
            cmd_status(cfg, a)
        elif a.cmd == "tick":
            return 0 if keeper_round(cfg) else 1
        elif a.cmd == "keep":
            return cmd_keep(cfg, a)
        elif a.cmd == "collect":
            cmd_collect(cfg, a)
        elif a.cmd == "collect-plan":
            print(json.dumps(remote_json(cfg, ["collect-plan"]), ensure_ascii=False))
    except SshDown as ex:
        raise SystemExit(str(ex))
    return 0


if __name__ == "__main__":
    sys.exit(main())
