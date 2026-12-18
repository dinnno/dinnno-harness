"""한강 차선(lane) 공용 부품: 설정, 경로, 줄·run 상태 파일, 프로세스 추적, Slurm 호출.

한강 노드의 시스템 python3(3.6 이상)에서도 돌아야 하므로 표준 라이브러리만 쓰고 3.7+ 문법을 피한다.

한강 쪽 배치(root = {hg}/shared/lanes):
  config.json                 jun의 설정 사본(lanectl deploy가 올린다)
  bin/                        이 디렉토리의 코드 사본
  queue/<project>/<prio>-<t>-<name>   줄 표(ticket). prio 0 = 이어받기·재시도, 1 = 새 run. 이름순으로 꺼낸다
  runs/<project>/<name>/      entry.json(프로젝트가 넣은 항목), state.json(도구가 쓰는 상태), run.log, CANCEL
  lanes/<id>/state.json       칸 상태(job, 구간, 슬롯별 run), HOLD(있으면 재제출 안 함)
  logs/                       lane<id>-<job>.out, events-lane<id>.jsonl
"""
from contextlib import contextmanager
import datetime
from decimal import Decimal
import getpass
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
LIVE = ("PENDING", "RUNNING", "CONFIGURING", "REQUEUED", "RESIZING", "SUSPENDED", "COMPLETING")
FINAL = ("done", "failed", "watch_stop", "cancelled")

DEFAULTS = {
    "partition": "natStr",
    "gres": "--gres=gpu:{gpus}",
    "sbatch_extra": [],
    "max_runs_per_gpu": 1,
    "nodes_per_job": 1,
    "max_jobs": 5,
    "walltime": "24:00:00",
    "stop_margin_s": 1200,
    "save_timeout_s": 600,
    "done_grace_s": 30,
    "tick_s": 30,
    "check_every_s": 60,
    "reclaim": True,
    "check_timeout_s": 120,
    "idle_exit_s": 600,
    "min_segment_s": 3600,
    "end": "2026-12-31T20:00:00",
    "remote_python": "python3",
    "remote_timeout_s": 240,
    "dest_ssh": ["ssh", "-o", "BatchMode=yes"],
    "local_host": "jun",
    "state_dir": "~/.dinnno/hangang/lanes",
    "keeper_every_s": 120,
    "collect_hour": 6,
    "runner_stale_s": 900,
}


# ---------------------------------------------------------------- 설정

def load_config(path):
    with open(path) as f:
        return resolve(json.load(f))


def resolve(cfg):
    for k, v in DEFAULTS.items():
        cfg.setdefault(k, v)
    acct = cfg.get("account") or "ACCOUNT"
    hg = (cfg.get("hg") or "/appsdata/{account}").replace("{account}", acct)

    def ex(s):
        return s.replace("{account}", acct).replace("{hg}", hg)

    cfg["hg"] = hg
    cfg["root"] = ex(cfg.get("root") or "{hg}/shared/lanes")
    for p, pc in cfg["projects"].items():
        pc["dir"] = ex(pc.get("dir") or "{hg}/" + p)
        pc.setdefault("collect", [])
    for lane in cfg["lanes"]:
        lane.setdefault("lend_to", [])
    cfg["state_dir"] = os.path.expanduser(cfg["state_dir"])
    return cfg


def lane_cfg(cfg, lid):
    for lane in cfg["lanes"]:
        if lane["id"] == lid:
            return lane
    raise SystemExit("칸 %s 없음" % lid)


def hms_to_s(s):
    parts = [int(x) for x in s.replace("-", ":").split(":")]
    if "-" in s:  # D-HH:MM:SS
        d, h, m, sec = parts
        return ((d * 24 + h) * 60 + m) * 60 + sec
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts
    return (h * 60 + m) * 60 + sec


def s_to_hms(s):
    s = int(s)
    return "%d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)


def end_epoch(cfg):
    return time.mktime(datetime.datetime.strptime(cfg["end"], "%Y-%m-%dT%H:%M:%S").timetuple())


def runs_per_gpu(cfg, lane=None):
    """칸 설정의 max_runs_per_gpu가 있으면 그것, 없으면 전역 값(12-14: 작은 run을 여럿 싣는 칸만 올린다)."""
    return (lane or {}).get("max_runs_per_gpu") or cfg["max_runs_per_gpu"]


def slots_per_node(cfg, lane=None):
    return cfg["gpus_per_node"] * runs_per_gpu(cfg, lane)


def nodes_per_job(cfg, lane=None):
    n = (lane or {}).get("nodes_per_job", cfg["nodes_per_job"])
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise SystemExit("nodes_per_job은 1 이상의 정수")
    return n


# ---------------------------------------------------------------- 파일

def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


IO_RETRY_S = (1, 2, 4, 8)   # 한강 /appsdata(Lustre)가 흔들릴 때 EIO가 잠깐 난다(12-14 lane19 runner가 이걸로 죽음)


def retry_io(fn):
    """OSError면 IO_RETRY_S 간격으로 다시 시도하고, 끝까지 실패하면 마지막 오류를 올린다."""
    for wait in IO_RETRY_S + (None,):
        try:
            return fn()
        except OSError:
            if wait is None:
                raise
            time.sleep(wait)


@contextmanager
def atomic_writer(path):
    """같은 디렉토리에 쓰고 close까지 성공해야 교체한다. keeper의 두 스레드도 임시 파일을 따로 쓴다."""
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    tmp = "%s.tmp%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w") as f:
            yield f
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def write_json(path, obj):
    def once():
        with atomic_writer(path) as f:
            json.dump(obj, f, indent=1, ensure_ascii=False)
    retry_io(once)


def run_dir(root, proj, name):
    return os.path.join(root, "runs", proj, name)


def lane_dir(root, lid):
    return os.path.join(root, "lanes", str(lid))


def lane_states(root, lid):
    d = lane_dir(root, lid)
    paths = [os.path.join(d, "state.json")] + sorted(glob.glob(os.path.join(d, "state-node*.json")))
    return [s for s in (read_json(p) for p in paths) if s]


def event(root, lid, **kv):
    kv["t"] = round(time.time(), 2)
    kv["lane"] = lid
    d = os.path.join(root, "logs")
    line = json.dumps(kv, ensure_ascii=False) + "\n"

    def once():
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "events-lane%s.jsonl" % lid), "a") as f:
            f.write(line)
    try:
        retry_io(once)
    except OSError as ex:   # 이벤트는 기록일 뿐이라 잃어도 runner를 세우지 않는다
        sys.stderr.write("event 기록 실패(%s): %s" % (ex, line))


def load_run(root, proj, name):
    d = run_dir(root, proj, name)
    return read_json(os.path.join(d, "entry.json")), read_json(os.path.join(d, "state.json"))


def save_state(root, proj, name, state):
    state["updated"] = round(time.time(), 2)
    write_json(os.path.join(run_dir(root, proj, name), "state.json"), state)


def all_runs(root):
    out = []
    base = os.path.join(root, "runs")
    for proj in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        for name in sorted(os.listdir(os.path.join(base, proj))):
            e, s = load_run(root, proj, name)
            if e and s:
                out.append((proj, name, e, s))
    return out


# ---------------------------------------------------------------- 줄

def enqueue(root, proj, name, prio):
    """prio 0 = 이어받기·재시도(줄 앞), 1 = 새 run."""
    d = os.path.join(root, "queue", proj)
    if not os.path.isdir(d):
        os.makedirs(d)
    tmp = os.path.join(d, ".tmp-%s-%d" % (name, os.getpid()))

    def once():
        open(tmp, "w").close()
        os.replace(tmp, os.path.join(d, "%d-%020.6f-%s" % (prio, time.time(), name)))
    retry_io(once)


def tickets(root, proj):
    d = os.path.join(root, "queue", proj)
    if not os.path.isdir(d):
        return []
    return [(f, f.split("-", 2)[2]) for f in sorted(os.listdir(d)) if not f.startswith(".")]


CLAIM_HOLD_S = 600   # 가져간 표를 이만큼은 "줄에 있는 것"으로 센다(가져간 뒤 running을 쓰기 전의 틈)


def claim(root, proj, fname, who, keep=False):
    """줄 표를 원자적으로 가져온다(rename). 다른 칸이 먼저 가져갔으면 False.
    keep이면 가져간 표를 .claimed에 남겨 두고 그 경로를 준다. run을 띄운 뒤 release_claim으로 지운다.
    그동안 sweep_orphans는 이 run을 "표 없는 queued"로 보지 않는다(12-16 같은 run 3중 기동)."""
    d = os.path.join(root, "queue", ".claimed", proj)
    if not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "%s--%s" % (fname, who))
    try:
        os.rename(os.path.join(root, "queue", proj, fname), dst)
    except OSError:
        return False
    if keep:
        os.utime(dst, None)
        return dst
    os.remove(dst)
    return True


def release_claim(path):
    try:
        os.remove(path)
    except OSError:
        pass


def reserve_reclaim(root, proj, fname, lid, job, rank):
    """주인 줄 표 하나를 runner에 예약한다. rename으로 노드 간 중복 예약을 막는다."""
    d = os.path.join(root, "queue", ".reclaim", str(job), str(lid), str(rank), proj)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, fname)
    try:
        os.rename(os.path.join(root, "queue", proj, fname), dst)
    except OSError:
        return None
    return dst


def release_reclaim(root, proj, path):
    """구간 종료나 runner 장애 때 예약한 줄 표를 원래 줄로 돌린다."""
    name = os.path.basename(path).split("-", 2)[2]
    state = load_run(root, proj, name)[1]
    if state and state.get("status") == "cancelled":
        os.remove(path)
        return
    os.makedirs(os.path.join(root, "queue", proj), exist_ok=True)
    try:
        os.rename(path, os.path.join(root, "queue", proj, os.path.basename(path)))
    except OSError:
        pass


def recover_reclaims(root, live_ids):
    base = os.path.join(root, "queue", ".reclaim")
    count = 0
    for job in os.listdir(base) if os.path.isdir(base) else []:
        if job in live_ids:
            continue
        for lid in os.listdir(os.path.join(base, job)):
            for rank in os.listdir(os.path.join(base, job, lid)):
                rd = os.path.join(base, job, lid, rank)
                for proj in os.listdir(rd):
                    pd = os.path.join(rd, proj)
                    for fname in os.listdir(pd):
                        release_reclaim(root, proj, os.path.join(pd, fname))
                        count += 1
    return count


def drop_ticket(root, proj, name):
    for f, n in tickets(root, proj):
        if n == name and claim(root, proj, f, "rm"):
            return True
    return False


def requeue(root, proj, name, state, prio, why, lid=None):
    state.update(status="queued", lane=None, job_id=None, gpu=None, pgid=None, token=None)
    state.pop("node", None)
    state.setdefault("history", []).append([round(time.time()), "requeue", why])
    save_state(root, proj, name, state)
    enqueue(root, proj, name, prio)
    if lid is not None:
        event(root, lid, ev="requeue", run="%s/%s" % (proj, name), why=why)


# ---------------------------------------------------------------- 항목

ENTRY_FIELDS = {
    "name": str, "cmd": str, "resume_cmd": str, "cwd": str, "out": str,
    "gpu_mem_gb": (int, float), "ram_gb": (int, float), "hours": (int, float), "max_hours": (int, float),
    "done_check": str, "fail_check": str, "save_check": str, "on_stop": str, "stop_signal": str,
    "watch": dict, "retries": int, "collect": list, "env": dict, "note": str,
}


def check_entry(cfg, proj, e):
    """항목을 검사하고 기본값을 채운다. 틀리면 SystemExit(메시지)."""
    if proj not in cfg["projects"]:
        raise SystemExit("모르는 프로젝트 %s (설정의 projects: %s)" % (proj, ", ".join(cfg["projects"])))
    bad = [k for k in e if k not in ENTRY_FIELDS]
    if bad:
        raise SystemExit("모르는 항목 키: %s" % ", ".join(bad))
    for k in ("name", "cmd", "gpu_mem_gb", "ram_gb"):
        if k not in e:
            raise SystemExit("필수 키 없음: %s" % k)
    for k, t in ENTRY_FIELDS.items():
        if k in e and not isinstance(e[k], t):
            raise SystemExit("%s 형식이 틀림" % k)
    if "hours" in e and "max_hours" in e:
        hours, limit = e["hours"], e["max_hours"]
        if any(isinstance(x, bool) or not Decimal(str(x)).is_finite() for x in (hours, limit)):
            raise SystemExit("hours와 max_hours는 유한한 숫자여야 한다")
        minimum = Decimal(str(hours)) * Decimal("1.1")
        if Decimal(str(limit)) < minimum:
            raise SystemExit("max_hours는 시작·재개 시간을 포함해 최소 %s시간 필요 (hours의 110%%)" % minimum)
    if not NAME_RE.match(e["name"]):
        raise SystemExit("이름은 영숫자·._- 만: %r" % e["name"])
    if e["gpu_mem_gb"] > cfg["gpu_mem_gb"]:
        raise SystemExit("GPU 메모리 %sG > 카드 %sG" % (e["gpu_mem_gb"], cfg["gpu_mem_gb"]))
    # node_ram_gb는 계정이 나온 날 채운다. 그 전(null)에는 이 비교만 건너뛴다(제출은 lanectl check가 null로 막는다).
    if cfg["node_ram_gb"] is not None and e["ram_gb"] > cfg["node_ram_gb"]:
        raise SystemExit("호스트 RAM %sG > 노드 %sG" % (e["ram_gb"], cfg["node_ram_gb"]))
    e.setdefault("cwd", cfg["projects"][proj]["dir"])
    e.setdefault("out", ".")
    e.setdefault("retries", 1)
    e.setdefault("on_stop", "signal")
    e.setdefault("stop_signal", "USR1")
    if e["on_stop"] not in ("signal", "kill"):
        raise SystemExit("on_stop은 signal 또는 kill")
    if not hasattr(signal, "SIG" + e["stop_signal"]):
        raise SystemExit("모르는 신호 %s" % e["stop_signal"])
    w = e.get("watch")
    if w is not None:
        if "cmd" not in w or "every_min" not in w:
            raise SystemExit("watch에는 cmd와 every_min이 필요")
        w.setdefault("stop_exit", 10)
    return e


def out_path(e):
    return os.path.normpath(os.path.join(e["cwd"], e["out"]))


def add_run(cfg, proj, e):
    e = check_entry(cfg, proj, e)
    root = cfg["root"]
    d = run_dir(root, proj, e["name"])
    old = read_json(os.path.join(d, "state.json"))
    if old and old["status"] not in FINAL:
        raise SystemExit("%s/%s 는 이미 %s 상태다" % (proj, e["name"], old["status"]))
    if old:
        raise SystemExit("%s/%s 는 이미 끝난 이름(%s)이다. 다른 이름을 쓰거나 lanectl retry" % (proj, e["name"], old["status"]))
    write_json(os.path.join(d, "entry.json"), e)
    save_state(root, proj, e["name"], {"status": "queued", "attempts": 0, "launches": 0, "segments": 0,
                                       "first_start": None, "gpu_hours": 0.0, "lane": None, "job_id": None,
                                       "added": round(time.time()), "history": []})
    enqueue(root, proj, e["name"], 1)
    return e


# ---------------------------------------------------------------- 프로세스

def scan_procs():
    """이 사용자 프로세스의 pid -> (pgid, LANE_TOKEN). 좀비는 뺀다."""
    out = {}
    uid = os.getuid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat("/proc/" + pid).st_uid != uid:
                continue
            with open("/proc/%s/stat" % pid) as f:
                fields = f.read().rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                continue
            with open("/proc/%s/environ" % pid, "rb") as f:
                m = re.search(rb"(?:^|\0)LANE_TOKEN=([^\0]*)", f.read())
            out[int(pid)] = (int(fields[2]), m.group(1).decode() if m else None)
        except (OSError, IndexError, ValueError):
            continue
    return out


def members(procs, pgid, token):
    return [p for p, (g, t) in procs.items() if g == pgid or (token and t == token)]


def kill_run(pgid, token):
    """프로세스 그룹과, 그룹을 빠져나간(setsid) 같은 토큰 프로세스에 SIGKILL."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    for p in members(scan_procs(), pgid, token):
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass


def signal_run(pgid, token, sig):
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass
    for p, (g, t) in scan_procs().items():
        if g != pgid and token and t == token:
            try:
                os.kill(p, sig)
            except OSError:
                pass


def sh(cmd, cwd=None, env=None, timeout=120):
    """셸 명령의 종료 코드. 시간 초과는 -1."""
    try:
        return subprocess.run(["bash", "-c", cmd], cwd=cwd, env=env, timeout=timeout,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    except subprocess.TimeoutExpired:
        return -1


# ---------------------------------------------------------------- Slurm

def user():
    return os.environ.get("USER") or getpass.getuser()


def my_jobs():
    r = subprocess.run(["squeue", "-h", "-u", user(), "-o", "%i|%j|%T"], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    if r.returncode:
        raise RuntimeError("squeue 실패: " + r.stderr.strip())
    jobs = []
    for line in r.stdout.splitlines():
        if line.strip():
            i, n, s = line.split("|")[:3]
            jobs.append({"id": i, "name": n, "state": s})
    return jobs


def sbatch_argv(cfg, lid, segment, dependency=None):
    """칸 job의 sbatch 인자. 시간은 끝 날짜에 맞춰 자른다. 너무 짧으면 None."""
    left = end_epoch(cfg) - time.time() - 600
    t = min(hms_to_s(cfg["walltime"]), left)
    if t < cfg["min_segment_s"] or t <= cfg["stop_margin_s"]:
        return None
    root = cfg["root"]
    nodes = nodes_per_job(cfg, lane_cfg(cfg, lid))
    argv = ["sbatch", "-J", "lane%d" % lid, "-p", cfg["partition"], "--comment=" + cfg["comment"],
            "--time=" + s_to_hms(t), "--signal=B:USR1@%d" % cfg["stop_margin_s"],
            cfg["gres"].format(gpus=cfg["gpus_per_node"]),
            "-o", os.path.join(root, "logs", "lane%d-%%j.out" % lid),
            "--export=ALL,LANES_ROOT=%s,LANE_SEGMENT=%d,LANE_TIME_S=%d" % (root, segment, t)]
    if nodes > 1:
        argv[-1] += ",LANE_NODES=%d,LANE_STOP_MARGIN_S=%d" % (nodes, cfg["stop_margin_s"])
        argv += ["-N", str(nodes), "--exclusive"]
    argv += cfg["sbatch_extra"]
    if dependency:
        argv.append("--dependency=afterany:%s" % dependency)
    return argv + [os.path.join(root, "bin", "lane.sbatch"), str(lid)]


def submit_lane(cfg, lid, segment, dependency=None):
    """(성공, 메시지). 한강 규칙대로 /scratch·/appsdata 아래(root)에서 낸다."""
    if os.path.exists(os.path.join(lane_dir(cfg["root"], lid), "HOLD")):
        return False, "HOLD"
    argv = sbatch_argv(cfg, lid, segment, dependency)
    if argv is None:
        return False, "끝 날짜(%s)까지 남은 시간이 구간 최소보다 짧다" % cfg["end"]
    if not os.path.isdir(os.path.join(cfg["root"], "logs")):
        os.makedirs(os.path.join(cfg["root"], "logs"))
    r = subprocess.run(argv, cwd=cfg["root"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    m = re.search(r"(\d+)", r.stdout)
    if r.returncode or not m:
        return False, (r.stderr.strip() or r.stdout.strip() or "rc %d" % r.returncode)[-300:]
    return True, m.group(1)


def sacct_usage(cfg):
    """칸 이름별 sacct 할당 GPU-시간(경과 × 받은 GPU 수)."""
    start = cfg.get("sacct_start", "2026-12-01")
    r = subprocess.run(["sacct", "-u", user(), "-X", "-n", "-P", "-S", start,
                        "-o", "JobID,JobName,Elapsed,AllocTRES,State"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    use = {}
    if r.returncode:
        return None
    for line in r.stdout.splitlines():
        f = line.split("|")
        if len(f) < 5 or not f[1].startswith("lane"):
            continue
        m = re.search(r"gres/gpu=(\d+)", f[3])
        gpus = int(m.group(1)) if m else 0
        use[f[1]] = use.get(f[1], 0.0) + hms_to_s(f[2]) * gpus / 3600.0
    return use


STRANDED_S = 1800   # queued인데 표가 이만큼 오래 없으면 표 쓰기가 끊긴 것으로 본다


def ticket_names(root, proj):
    """줄에 있거나 선점 예약(.reclaim)으로 잠시 옮겨진 표의 run 이름."""
    names = set(n for _, n in tickets(root, proj))
    for p in glob.glob(os.path.join(root, "queue", ".reclaim", "*", "*", "*", proj, "*")):
        names.add(os.path.basename(p).split("-", 2)[-1])
    for p in glob.glob(os.path.join(root, "queue", ".claimed", proj, "*")):
        try:
            if time.time() - os.path.getmtime(p) < CLAIM_HOLD_S:
                names.add(os.path.basename(p).rsplit("--", 1)[0].split("-", 2)[-1])
        except OSError:
            pass
    return names


def sweep_orphans(cfg, live_ids):
    """job이 사라졌거나 runner와 run의 갱신이 함께 멈춘 running을 이어받기로 줄 앞에 되돌린다.
    queued인데 표가 없는 run(12-14 /appsdata 정지로 add·retry의 표 rename이 끊김)도 STRANDED_S 뒤 되돌린다."""
    root, n, names = cfg["root"], 0, {}

    beats = {}

    def orphan(s, fresh=False):
        if s["status"] != "running":
            return None
        job = str(s.get("job_id"))
        if job not in live_ids:
            return "orphan(job %s 사라짐)" % job
        # 기존 runner도 매 tick에 노드별 칸 상태를 쓴다. 읽기 실패나 다른 구간은 근거로 쓰지 않는다.
        lid = s.get("lane")
        cutoff = time.time() - cfg["runner_stale_s"]
        if lid is None or max(s.get("updated", 0), s.get("started", 0)) > cutoff:
            return None
        if fresh or lid not in beats:
            beats[lid] = lane_states(root, lid)
        for st in beats[lid]:
            if str(st.get("job_id")) != job or st.get("node") != s.get("node"):
                continue
            if st.get("updated") and st["updated"] <= cutoff:
                return "orphan(job %s node %s heartbeat 중단)" % (job, s.get("node", "single"))
        return None

    def stranded(proj, name, s, fresh):
        if not (s["status"] == "queued" and time.time() - s.get("updated", 0) > STRANDED_S and
                not os.path.exists(os.path.join(run_dir(root, proj, name), "CANCEL"))):
            return False
        if fresh or proj not in names:
            names[proj] = ticket_names(root, proj)
        return name not in names[proj]

    # all_runs는 run 수백 개를 읽는 동안의 낡은 사본이다. 그사이 다른 칸이 표를 가져가 running을 썼을 수 있으니,
    # 되돌리기 직전에 상태와 표를 다시 읽어 같은 판정이 나올 때만 되돌린다(12-16 같은 run 3중 기동).
    for proj, name, e, s in all_runs(root):
        if orphan(s):
            s = load_run(root, proj, name)[1]
            why = s and orphan(s, True)
            if why:
                if os.path.exists(os.path.join(run_dir(root, proj, name), "CANCEL")):
                    now = time.time()
                    lid, job = s.get("lane"), s.get("job_id")
                    s["run_seconds"] = s.get("run_seconds", 0) + now - s.get("started", now)
                    s.setdefault("history", []).append([round(now), "cancelled", "lanectl rm"])
                    s.update(status="cancelled", job_id=None, lane=None, ended=round(now))
                    save_state(root, proj, name, s)
                    if lid is not None:
                        event(root, lid, ev="end", run="%s/%s" % (proj, name), job=job,
                              status="cancelled", why="lanectl rm", gpu=s.get("gpu"), node=s.get("node"))
                    continue
                requeue(root, proj, name, s, 0, why, s.get("lane"))
                n += 1
        elif stranded(proj, name, s, False):
            s = load_run(root, proj, name)[1]
            if s and stranded(proj, name, s, True):
                requeue(root, proj, name, s, 0, "표 없는 queued 복구")
                n += 1
    return n


def plan_submissions(cfg, jobs):
    """job이 없는 칸 중 낼 칸과 그 이유. 줄 길이를, 이미 떠 있는(대기 중) 칸 용량만큼 빼고 나눈다."""
    root = cfg["root"]
    demand = {p: len(tickets(root, p)) for p in cfg["projects"]}
    by_name = {}
    for j in jobs:
        if j["state"] in LIVE:
            by_name.setdefault(j["name"], []).append(j)
    idle = []
    for lane in cfg["lanes"]:
        cap = slots_per_node(cfg, lane) * nodes_per_job(cfg, lane)
        js = by_name.get("lane%d" % lane["id"], [])
        if any(j["state"] == "PENDING" for j in js):
            for p in [lane["owner"]] + lane["lend_to"]:
                if demand.get(p, 0) > 0:
                    demand[p] = max(0, demand[p] - cap)
                    break
        if not js:
            idle.append(lane)
    room = cfg["max_jobs"] - sum(len(v) for v in by_name.values())
    out = []
    for lane in idle:
        if len(out) >= room or os.path.exists(os.path.join(lane_dir(root, lane["id"]), "HOLD")):
            continue
        for p in [lane["owner"]] + lane["lend_to"]:
            if demand.get(p, 0) > 0:
                demand[p] = max(0, demand[p] - slots_per_node(cfg, lane) * nodes_per_job(cfg, lane))
                out.append((lane["id"], p))
                break
    return out


def status(cfg, jobs=None, with_sacct=True):
    root = cfg["root"]
    if jobs is None:
        try:
            jobs = my_jobs()
        except RuntimeError:
            jobs = []
    runs = all_runs(root)
    lanes = []
    for lane in cfg["lanes"]:
        states = lane_states(root, lane["id"])
        st = max(states, key=lambda s: s.get("updated", 0)) if states else {}
        js = [j for j in jobs if j["name"] == "lane%d" % lane["id"]]
        live = [j for j in js if j["state"] in LIVE]
        running_ids = set(j["id"] for j in live if j["state"] == "RUNNING")
        node_states = []
        for ns in states:
            if "rank" in ns and str(ns.get("job_id")) in running_ids:
                node_states.append(ns)
        if node_states:
            slots = {"%s/GPU%s" % (ns["node"], g): ns.get("slots", {}).get(g, [])
                     for ns in node_states for g in ns.get("gpus", [])}
            st = node_states[0]
        else:
            slots = st.get("slots", {}) if str(st.get("job_id")) in running_ids else {}
        tenants = sorted({r.split("/")[0] for rs in slots.values() for r in rs})
        lane_status = {"id": lane["id"], "owner": lane["owner"], "lend_to": lane["lend_to"],
                      "jobs": live, "segment": st.get("segment"), "slots": slots,
                      "borrowers": [t for t in tenants if t != lane["owner"]],
                      "hold": os.path.exists(os.path.join(lane_dir(root, lane["id"]), "HOLD")),
                      "last": st.get("status")}
        if node_states:
            lane_status["nodes"] = [{"node": ns["node"], "rank": ns["rank"], "status": ns["status"],
                                    "gpus": ns["gpus"], "slots": ns["slots"]} for ns in node_states]
        lanes.append(lane_status)
    projects = {}
    for p in cfg["projects"]:
        mine = [s for q, _, _, s in runs if q == p]
        cnt = {}
        for s in mine:
            cnt[s["status"]] = cnt.get(s["status"], 0) + 1
        projects[p] = {"queue": len(tickets(root, p)), "counts": cnt,
                       "gpu_hours": round(sum(s.get("gpu_hours", 0.0) for s in mine), 3)}
    return {"now": round(time.time()), "lanes": lanes, "projects": projects,
            "sacct_gpu_hours": sacct_usage(cfg) if with_sacct else None,
            "runs": [{"project": p, "name": n, "status": s["status"], "lane": s.get("lane"), "gpu": s.get("gpu"),
                      "node": s.get("node"),
                      "preempted_by": s.get("preempted_by"), "preempted_at": s.get("preempted_at"),
                      "attempts": s.get("attempts", 0), "segments": s.get("segments", 0),
                      "gpu_hours": round(s.get("gpu_hours", 0.0), 3), "gpu_mem_gb": e["gpu_mem_gb"],
                      "ram_gb": e["ram_gb"], "hours": e.get("hours"), "out": out_path(e)}
                     for p, n, e, s in runs]}


# ---------------------------------------------------------------- 회수

def rules_for(cfg, proj, e):
    """run 항목의 collect가 있으면 그것, 없으면 프로젝트 설정의 collect."""
    return e.get("collect") or cfg["projects"][proj]["collect"]


def collect_files(out, include):
    """include 패턴을 out 기준 상대 경로 목록으로. 'latest:<glob>'은 가장 최근(mtime) 하나만."""
    files = set()
    for pat in include:
        latest = pat.startswith("latest:")
        hits = glob.glob(os.path.join(out, pat[7:] if latest else pat), recursive=True)
        if latest and hits:
            hits = [max(hits, key=os.path.getmtime)]
        files.update(os.path.relpath(h, out) for h in hits)
    return sorted(files)


def collect_plan(cfg):
    plan = []
    for proj, name, e, s in all_runs(cfg["root"]):
        for i, rule in enumerate(rules_for(cfg, proj, e)):
            if rule.get("when", "always") == "done" and s["status"] != "done":
                continue
            files = collect_files(out_path(e), rule["include"])
            if files:
                plan.append({"project": proj, "run": name, "rule": i, "when": rule.get("when", "always"),
                             "dest": rule["dest"].format(run=name, project=proj), "src": out_path(e),
                             "files": files})
    return plan


def remote_cmd(cfg, args):
    """jun에서 한강 쪽 lanectl을 부르는 ssh argv."""
    return cfg["ssh"] + [" ".join(shlex.quote(a) for a in
                                  ["timeout", "-k", "10", str(cfg["remote_timeout_s"]), cfg["remote_python"],
                                   os.path.join(cfg["root"], "bin", "lanectl.py"), "--here"] + args)]
