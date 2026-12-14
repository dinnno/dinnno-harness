#!/usr/bin/env python3
"""모의 운영용 가짜 Slurm: sbatch / srun / squeue / sacct / scancel (argv[0] 이름으로 갈린다).

상태는 $FAKESLURM_DIR/jobs.json. sbatch는 job마다 감독 프로세스를 띄워
  의존(afterany) 대기 → RUNNING → 배치 스크립트 실행 → (시간−신호초)에 배치 셸에만 USR1(B:) → 시간 끝에 그룹 SIGKILL(TIMEOUT)
을 흉내 낸다. 한강 규칙도 검사한다: --comment 필수, -c/--cpus-per-task/--mem/-n/--ntasks 금지,
사용자당 PENDING+RUNNING job이 $FAKESLURM_MAX_SUBMIT(기본 5) 이상이면 거부(QOSMaxSubmitJobPerUserLimit).
"""
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

D = os.environ.get("FAKESLURM_DIR", "/tmp/fakeslurm")
DB = os.path.join(D, "jobs.json")
LIVE = ("PENDING", "RUNNING")


class Locked(object):
    def __enter__(self):
        os.makedirs(D, exist_ok=True)
        self.f = open(os.path.join(D, "lock"), "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        try:
            self.db = json.load(open(DB))
        except (OSError, ValueError):
            self.db = {"next": 1000, "jobs": {}}
        return self.db

    def __exit__(self, *exc):
        tmp = DB + ".tmp"
        json.dump(self.db, open(tmp, "w"), indent=1)
        os.replace(tmp, DB)
        self.f.close()


def read():
    with Locked() as db:
        return db


def hms(s):
    p = [int(x) for x in s.split(":")]
    while len(p) < 3:
        p.insert(0, 0)
    return p[0] * 3600 + p[1] * 60 + p[2]


def fmt(s):
    s = int(max(0, s))
    return "%02d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)


def sbatch(args):
    o = {"name": "sbatch", "time": 3600, "signal": None, "out": "slurm-%j.out", "export": {}, "dep": None,
         "comment": None, "gpus": 1, "nodes": 1, "exclusive": False}
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        k, _, v = a.partition("=")
        if k in ("-c", "--cpus-per-task", "--mem", "-n", "--ntasks", "--mem-per-cpu"):
            sys.stderr.write("sbatch: error: 한강 규칙 위반 — 단일 노드 GPU 잡에 %s 금지\n" % k)
            return 1
        if not v and k in ("-J", "-p", "-o", "-A", "-N"):
            i += 1
            v = args[i]
        if k == "-J":
            o["name"] = v
        elif k == "-N":
            o["nodes"] = int(v)
        elif k == "--exclusive":
            o["exclusive"] = True
        elif k == "-o":
            o["out"] = v
        elif k == "--time":
            o["time"] = hms(v)
        elif k == "--signal":
            o["signal"] = int(v.split("@")[1])
        elif k == "--comment":
            o["comment"] = v
        elif k == "--gres":
            o["gpus"] = int(v.split(":")[-1])
        elif k == "--dependency":
            o["dep"] = v.split(":")[1]
        elif k == "--export":
            for kv in v.split(",")[1:]:
                kk, _, vv = kv.partition("=")
                o["export"][kk] = vv
        i += 1
    if not o["comment"]:
        sys.stderr.write("sbatch: error: --comment 필수(한강)\n")
        return 1
    if o["nodes"] > 1 and not o["exclusive"]:
        sys.stderr.write("sbatch: error: multi-node jobs require --exclusive\n")
        return 1
    script, sargs = args[i], args[i + 1:]
    limit = int(os.environ.get("FAKESLURM_MAX_SUBMIT", "5"))
    with Locked() as db:
        if sum(1 for j in db["jobs"].values() if j["state"] in LIVE) >= limit:
            sys.stderr.write("sbatch: error: QOSMaxSubmitJobPerUserLimit\n")
            return 1
        jid = str(db["next"])
        db["next"] += 1
        o.update(id=jid, state="PENDING", script=os.path.abspath(script), args=sargs, cwd=os.getcwd(),
                 submit=time.time(), start=None, end=None, rc=None, pid=None)
        db["jobs"][jid] = o
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "_supervise", jid], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("Submitted batch job %s" % jid)
    return 0


def set_job(jid, **kv):
    with Locked() as db:
        db["jobs"][jid].update(kv)


def supervise(jid):
    while True:
        db = read()
        j = db["jobs"][jid]
        if j["state"] != "PENDING":
            return
        dep = j["dep"]
        if not dep or db["jobs"].get(dep, {}).get("state") not in LIVE:
            break
        time.sleep(0.2)
    env = dict(os.environ)
    env.update(j["export"])
    env.update(SLURM_JOB_ID=jid, SLURM_JOB_NAME=j["name"], SLURM_JOB_NUM_NODES=str(j["nodes"]),
               CUDA_VISIBLE_DEVICES=",".join(str(g) for g in range(j["gpus"])))
    out = j["out"].replace("%j", jid).replace("%x", j["name"])
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    p = subprocess.Popen(["bash", j["script"]] + j["args"], cwd=j["cwd"], env=env, stdout=open(out, "a"),
                         stderr=subprocess.STDOUT, start_new_session=True)
    t0 = time.time()
    set_job(jid, state="RUNNING", start=t0, pid=p.pid)
    sent = False
    state = None
    while p.poll() is None:
        now = time.time()
        if read()["jobs"][jid]["state"] == "CANCELLED":
            state = "CANCELLED"
            break
        if j["signal"] is not None and not sent and now >= t0 + j["time"] - j["signal"]:
            os.kill(p.pid, signal.SIGUSR1)   # B: = 배치 셸에만
            sent = True
        if now >= t0 + j["time"]:
            state = "TIMEOUT"
            break
        time.sleep(0.1)
    if state:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
    else:
        state = "COMPLETED" if p.returncode == 0 else "FAILED"
    set_job(jid, state=state, end=time.time(), rc=p.returncode)


def squeue(args):
    o = {"-o": "%i %j %T", "-u": None, "-n": None, "-t": None, "-j": None}
    i = 0
    while i < len(args):
        if args[i] in o:
            o[args[i]] = args[i + 1]
            i += 2
        else:
            i += 1
    now = time.time()
    for j in sorted(read()["jobs"].values(), key=lambda j: int(j["id"])):
        if j["state"] not in LIVE:
            continue
        if o["-n"] and j["name"] not in o["-n"].split(","):
            continue
        if o["-t"] and {"R": "RUNNING", "PD": "PENDING"}.get(o["-t"], o["-t"]) != j["state"]:
            continue
        if o["-j"] and j["id"] != o["-j"]:
            continue
        used = now - j["start"] if j["start"] else 0
        line = o["-o"]
        for k, v in (("%i", j["id"]), ("%j", j["name"]), ("%T", j["state"]), ("%M", fmt(used)),
                     ("%l", fmt(j["time"])), ("%b", "gres/gpu:%d" % (j["nodes"] * j["gpus"]))):
            line = line.replace(k, v)
        print(line)
    return 0


def sacct(_args):
    now = time.time()
    for j in sorted(read()["jobs"].values(), key=lambda j: int(j["id"])):
        if not j["start"]:
            continue
        el = (j["end"] or now) - j["start"]
        print("|".join([j["id"], j["name"], fmt(el), "billing=1,gres/gpu=%d" % (j["nodes"] * j["gpus"]), j["state"]]))
    return 0


def srun(args):
    opts = {}
    i = 0
    while i < len(args) and args[i].startswith("-"):
        k, _, v = args[i].partition("=")
        opts[k] = v
        i += 1
    nodes = int(opts.get("--nodes", "1"))
    tasks = int(opts.get("--ntasks", "1"))
    if tasks != nodes or int(opts.get("--ntasks-per-node", "1")) != 1:
        sys.stderr.write("fake srun: 노드당 runner 1개 필요\n")
        return 1
    children = []
    for rank in range(nodes):
        env = dict(os.environ, SLURM_PROCID=str(rank), SLURMD_NODENAME="simnode%d" % rank)
        children.append(subprocess.Popen(args[i:], env=env))
    return max(p.wait() for p in children)


def scancel(args):
    for jid in args:
        set_job(jid, state="CANCELLED")
    return 0


def main():
    tool = os.path.basename(sys.argv[0])
    if len(sys.argv) > 1 and sys.argv[1] == "_supervise":
        return supervise(sys.argv[2]) or 0
    return {"sbatch": sbatch, "srun": srun, "squeue": squeue, "sacct": sacct, "scancel": scancel}[tool](sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
