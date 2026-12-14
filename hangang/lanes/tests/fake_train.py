#!/usr/bin/env python3
"""가짜 학습 프로세스. out 안의 마지막 ckpt(step<N>/stop<N>)에서 이어간다.

--hang-at-end     final을 쓰고 SIGTERM을 무시한 채 멈춘다(Isaac Kit 종료 멈춤). --setsid-child면 setsid 자식도 남긴다
--ignore-usr1     USR1을 무시한다(저장 신호가 안 먹는 경우)
--crash-once-at N N 스텝에서 한 번만 죽는다(재시도 시험)
--always-crash    첫 스텝 뒤 매번 죽는다
--max-wall-s W    LANE_FIRST_START + W가 지나면 chain_end를 쓰고 끝낸다(haptic-play식 체인 종료 시각)
--config F        F를 읽기만 한다(도구가 config를 건드리지 않는지 md5로 본다)
"""
import argparse, json, os, re, signal, subprocess, sys, time

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--total", type=int, required=True)
ap.add_argument("--step-s", type=float, default=0.2)
ap.add_argument("--ckpt-every", type=int, default=10)
ap.add_argument("--hang-at-end", action="store_true")
ap.add_argument("--setsid-child", action="store_true")
ap.add_argument("--ignore-usr1", action="store_true")
ap.add_argument("--crash-once-at", type=int)
ap.add_argument("--always-crash", action="store_true")
ap.add_argument("--max-wall-s", type=float)
ap.add_argument("--config")
ap.add_argument("--tag", default="")
ap.add_argument("--coarse-mtime", action="store_true")
a = ap.parse_args()
os.makedirs(a.out, exist_ok=True)

def ck(name):
    os.makedirs(os.path.join(a.out, name), exist_ok=True)
    open(os.path.join(a.out, name, "ok"), "w").close()
    if a.coarse_mtime and name.startswith("stop"):
        sec = int(time.time())
        os.utime(os.path.join(a.out, name), (sec, sec))

steps = [int(m.group(1)) for d in os.listdir(a.out) for m in [re.fullmatch(r"(?:step|stop)(\d+)", d)]
         if m and os.path.exists(os.path.join(a.out, d, "ok"))]
start = max(steps) if steps else 0
cfg_txt = open(a.config).read() if a.config else ""
with open(os.path.join(a.out, "progress.log"), "a") as f:
    f.write(json.dumps({"ev": "launch", "start": start, "gpu": os.environ.get("CUDA_VISIBLE_DEVICES"),
                        "launch": os.environ.get("LANE_LAUNCH"), "tag": a.tag, "argv": sys.argv[1:],
                        "first_start": os.environ.get("LANE_FIRST_START"), "lane": os.environ.get("LANE_ID"),
                        "job": os.environ.get("LANE_JOB_ID"), "pid": os.getpid()}) + "\n")
stop = []
if a.ignore_usr1:
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
else:
    signal.signal(signal.SIGUSR1, lambda *_: stop.append(1))

def hang():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if a.setsid_child:
        subprocess.Popen(["setsid", "sleep", "1000"])
    while True:
        time.sleep(1)

step = start
while step < a.total:
    if a.max_wall_s and time.time() > float(os.environ["LANE_FIRST_START"]) + a.max_wall_s:
        ck("chain_end"); sys.exit(0)
    time.sleep(a.step_s)
    step += 1
    json.dump({"step": step}, open(os.path.join(a.out, "metrics.json"), "w"))
    if a.always_crash:
        sys.exit(3)
    if a.crash_once_at == step and not os.path.exists(os.path.join(a.out, ".crashed")):
        open(os.path.join(a.out, ".crashed"), "w").close(); sys.exit(3)
    if step % a.ckpt_every == 0:
        ck("step%d" % step)
    if stop:
        ck("stop%d" % step)
        sys.exit(0)
ck("final")
if a.hang_at_end:
    hang()
