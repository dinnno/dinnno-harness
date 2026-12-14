"""칸(lane) job 한 구간을 돈다. lane.sbatch가 exec한다: python3 lane_runner.py <칸 id>

GPU마다 슬롯을 두고, GPU 메모리·GPU당 run 수·노드 RAM이 허락하는 만큼 줄에서 run을 꺼내 띄운다(주인 줄 먼저,
그다음 lend_to 순서). run은 자기 세션(프로세스 그룹)과 LANE_TOKEN 환경변수로 추적한다.

run 끝 판정은 프로세스 종료가 아니라 산출물이다(Isaac Kit이 끝나고도 안 죽고 SIGTERM도 무시한다):
  done_check 통과        → done_grace_s 뒤 프로세스 그룹 SIGKILL, done
  fail_check 통과·max_hours 초과·done 없이 프로세스 종료 → SIGKILL, 실패. retries 남으면 이어받기로 줄 앞에
  watch.cmd 종료 코드 == stop_exit → SIGKILL, watch_stop(끝), 슬롯은 다음 run으로
주인 줄에 run이 생겨 자리가 부족하면 가장 최근 빌린 run부터 필요한 만큼 같은 저장 경로로 멈추고,
자기 프로젝트 줄 앞으로 되돌린 뒤 주인 run을 시작한다(주인 표 예약으로 멀티노드 중복 선점 방지).
구간 끝(Slurm USR1 또는 시작+시간−stop_margin_s 중 먼저):
  on_stop=signal: stop_signal(기본 USR1) 보냄 → save_check 통과(없으면 프로세스 종료)까지 save_timeout_s 기다림
                  → SIGKILL. 시간 안에 안 되면 그냥 SIGKILL(이어받기 명령이 마지막 ckpt로 잇는다)
  on_stop=kill:   바로 SIGKILL(주기 ckpt로 잇는 프로젝트)
  → 끝나지 않은 run은 이어받기로 줄 앞에 되돌리고, 할 일이 남았으면 자기 칸을 다시 낸다(afterany 의존).
"""
import os
import itertools
import signal
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lanelib as L  # noqa: E402


class Run(object):
    def __init__(self, proj, name, entry, state, gpu):
        self.proj, self.name, self.e, self.s, self.gpu = proj, name, entry, state, gpu
        self.key = "%s/%s" % (proj, name)
        self.popen = None
        self.next_check = 0.0
        self.next_watch = 0.0
        self.done_at = None      # done_check가 처음 통과한 시각
        self.stop_sent = None    # 구간 끝 신호를 보낸 시각
        self.result = None       # 끝났으면 (상태, 이유)
        self.preempt_for = None


class Runner(object):
    def __init__(self, cfg, lid):
        self.cfg, self.lid, self.root = cfg, lid, cfg["root"]
        self.lane = L.lane_cfg(cfg, lid)
        self.job = os.environ.get("SLURM_JOB_ID", "local")
        # 기존 job에는 LANE_NODES가 없다. 배포 중 설정이 바뀌어도 단일 노드로 끝낸다.
        self.nodes = int(os.environ.get("LANE_NODES", "1"))
        self.rank = int(os.environ.get("SLURM_PROCID", "0")) if self.nodes > 1 else 0
        self.node = os.environ.get("SLURMD_NODENAME") or socket.gethostname()
        self.segment = int(os.environ.get("LANE_SEGMENT", "1"))
        self.t0 = time.time()
        span = int(os.environ.get("LANE_TIME_S") or L.hms_to_s(cfg["walltime"]))
        self.deadline = float(os.environ.get("LANE_DEADLINE_EPOCH") or
                              self.t0 + span - cfg["stop_margin_s"])
        cvd = os.environ.get("CUDA_VISIBLE_DEVICES")
        self.gpus = cvd.split(",") if cvd else [str(i) for i in range(cfg["gpus_per_node"])]
        self.runs = []
        self.stop_reason = None
        self.idle_since = None
        self.requeued = 0
        self.reclaiming = None
        self.deferred = {}   # 표 파일 → 옆 노드에 처음 양보한 시각

    def log(self, msg):
        print("[lane%d %s] %s" % (self.lid, time.strftime("%F %T"), msg), flush=True)

    def ev(self, **kv):
        if self.nodes > 1:
            kv["node"] = self.node
            kv["rank"] = self.rank
        L.event(self.root, self.lid, job=self.job, segment=self.segment, **kv)

    # ------------------------------------------------------------ 시작

    def startup(self):
        try:
            jobs = L.my_jobs()
        except RuntimeError as ex:
            self.log("squeue 실패, 중복·고아 확인 건너뜀: %s" % ex)
            return True
        dup = [j for j in jobs if j["name"] == "lane%d" % self.lid and j["state"] == "RUNNING" and j["id"] != self.job]
        if dup:
            self.log("같은 칸 job %s 이 이미 돈다 → 이 job은 바로 끝낸다" % dup[0]["id"])
            self.ev(ev="duplicate_exit", other=dup[0]["id"])
            return False
        live = set(j["id"] for j in jobs if j["state"] in L.LIVE)
        n = L.sweep_orphans(self.cfg, live) if self.rank == 0 else 0
        recovered = L.recover_reclaims(self.root, live) if self.rank == 0 else 0
        if n:
            self.log("고아 run %d개를 이어받기로 되돌림" % n)
        if recovered:
            self.log("고아 선점 예약 %d개를 줄로 되돌림" % recovered)
        return True

    # ------------------------------------------------------------ 배치

    def load_on(self, gpu):
        rs = [r for r in self.runs if r.gpu == gpu]
        return len(rs), sum(r.e["gpu_mem_gb"] for r in rs)

    def place(self, e, excluding=()):
        """들어갈 GPU(빈 것 먼저, 그다음 여유 메모리 큰 것). 없으면 None."""
        active = [r for r in self.runs if r not in excluding]
        if sum(r.e["ram_gb"] for r in active) + e["ram_gb"] > self.cfg["node_ram_gb"]:
            return None
        best = None
        for g in self.gpus:
            rs = [r for r in active if r.gpu == g]
            n, mem = len(rs), sum(r.e["gpu_mem_gb"] for r in rs)
            if n >= L.runs_per_gpu(self.cfg, self.lane) or mem + e["gpu_mem_gb"] > self.cfg["gpu_mem_gb"]:
                continue
            key = (n, mem)
            if best is None or key < best[0]:
                best = (key, g)
        return best and best[1]

    def fill(self, projects=None):
        started = False
        for proj in (projects if projects is not None else [self.lane["owner"]] + self.lane["lend_to"]):
            for fname, name in L.tickets(self.root, proj):
                e, s = L.load_run(self.root, proj, name)
                if e is None or s is None:
                    continue
                if proj != self.lane["owner"] and self.lid in s.get("avoid_lanes", []):
                    continue
                g = self.place(e)
                if g is not None and self.defer_to_sibling(fname, g):
                    continue
                who = "lane%d-%s" % (self.lid, self.job)
                if self.nodes > 1:
                    who += "-node%d" % self.rank
                if g is None or not L.claim(self.root, proj, fname, who):
                    continue
                self.deferred.pop(fname, None)
                self.launch(Run(proj, name, e, s, g))
                started = True
        return started

    def sibling_min_load(self):
        """같은 job 다른 노드의 GPU 중 가장 적게 실린 GPU의 run 수. 구간 시작 직후 상태를 아직 안 쓴 노드는 0으로 본다."""
        ld = L.lane_dir(self.root, self.lid)
        fresh = max(30, 3 * self.cfg["tick_s"])
        low = None
        for rank in range(self.nodes):
            if rank == self.rank:
                continue
            st = L.read_json(os.path.join(ld, "state-node%d.json" % rank), {}) or {}
            if str(st.get("job_id")) == self.job and st.get("status") == "running" and time.time() - st.get("updated", 0) < fresh:
                n = min(len(st.get("slots", {}).get(g, [])) for g in st.get("gpus") or ["0"])
            elif time.time() - self.t0 < fresh:
                n = 0
            else:
                continue
            low = n if low is None else min(low, n)
        return low

    def defer_to_sibling(self, fname, gpu):
        """멀티노드에서 이미 run이 있는 GPU에 쌓으려는데 옆 노드에 덜 실린 GPU가 있으면 그 노드에 양보한다
        (12-14 칸18: 먼저 깬 노드가 표 13개를 GPU당 3개씩 가져가고 옆 노드는 비었다). 옆 노드가 메모리·RAM
        때문에 못 집을 수 있어 3 tick 지나도 표가 남아 있으면 그냥 집는다."""
        if self.nodes == 1 or not any(r.gpu == gpu for r in self.runs):
            return False
        n = len([r for r in self.runs if r.gpu == gpu])
        low = self.sibling_min_load()
        if low is None or low >= n:
            return False
        first = self.deferred.setdefault(fname, time.time())
        return time.time() - first < 3 * self.cfg["tick_s"]

    def start_reclaim(self, now):
        if not self.cfg.get("reclaim", True) or self.reclaiming:
            return
        owner = self.lane["owner"]
        borrowed = sorted((r for r in self.runs if r.proj != owner and r.stop_sent is None and
                           r.done_at is None and r.result is None),
                          key=lambda r: r.s["started"], reverse=True)
        if not borrowed:
            return
        for fname, name in L.tickets(self.root, owner):
            e, s = L.load_run(self.root, owner, name)
            if e is None or s is None or self.place(e) is not None:
                continue
            chosen = None
            for count in range(1, len(borrowed) + 1):
                for subset in itertools.combinations(borrowed, count):
                    if self.place(e, subset) is not None:
                        chosen = subset
                        break
                if chosen is not None:
                    break
            if chosen is None:
                continue
            path = L.reserve_reclaim(self.root, owner, fname, self.lid, self.job, self.rank)
            if path is None:
                continue
            self.reclaiming = (path, owner, name, e, s, chosen)
            for r in chosen:
                r.preempt_for = owner + "/" + name
                self.begin_stop(r, now)
            return

    def service_reclaim(self):
        if self.reclaiming is None:
            return
        path, owner, name, e, s, chosen = self.reclaiming
        if self.stop_reason:
            L.release_reclaim(self.root, owner, path)
            self.reclaiming = None
            return
        if any(r in self.runs for r in chosen):
            return
        current = L.load_run(self.root, owner, name)[1]
        if current is None or current["status"] == "cancelled" or os.path.exists(os.path.join(L.run_dir(self.root, owner, name), "CANCEL")):
            os.remove(path)
            self.reclaiming = None
            return
        gpu = self.place(e)
        if gpu is None:
            L.release_reclaim(self.root, owner, path)
        else:
            self.launch(Run(owner, name, e, s, gpu))
            os.remove(path)
        self.reclaiming = None

    def env_for(self, r, launch):
        env = dict(os.environ)
        for k in list(env):
            if k.startswith("SLURM_STEP") or k == "LANE_TOKEN":
                env.pop(k)
        env.update({k: str(v) for k, v in r.e.get("env", {}).items()})
        env.update({
            "CUDA_VISIBLE_DEVICES": r.gpu, "LANE_TOKEN": r.s["token"], "LANE_PROJECT": r.proj, "LANE_RUN": r.name,
            "LANE_OUT": L.out_path(r.e), "LANE_LAUNCH": launch, "LANE_ATTEMPT": str(r.s["attempts"]),
            "LANE_RUN_SEGMENT": str(r.s["segments"]), "LANE_FIRST_START": str(int(r.s["first_start"])),
            "LANE_SEGMENT_END": str(int(self.deadline)), "LANE_ID": str(self.lid), "LANE_JOB_ID": self.job,
        })
        if r.stop_sent:
            # 한강 Lustre는 mtime을 초 단위로 기록한다. 같은 초의 새 저장물도 -newermt가 잡도록 한다.
            env["LANE_STOP_SENT_AT"] = str(int(r.stop_sent) - 1)
        return env

    def launch(self, r):
        s = r.s
        launch = "fresh" if s["launches"] == 0 else ("retry" if s.get("last_end") == "failed" else "resume")
        cmd = r.e["cmd"] if launch == "fresh" else (r.e.get("resume_cmd") or r.e["cmd"])
        if s.get("first_start") is None:
            s["first_start"] = time.time()
        s.update(status="running", lane=self.lid, job_id=self.job, gpu=r.gpu, segments=s["segments"] + 1,
                 launches=s["launches"] + 1, started=time.time(),
                 token="%d-%s-%s-%d-%s" % (self.lid, self.job, r.name, s["launches"] + 1, os.urandom(4).hex()))
        if self.nodes > 1:
            s["node"] = self.node
        rd = L.run_dir(self.root, r.proj, r.name)
        logf = open(os.path.join(rd, "run.log"), "a")
        if self.nodes > 1:
            logf.write("\n===== %s lane%d job %s node %s gpu %s launch=%s =====\n" %
                       (time.strftime("%F %T"), self.lid, self.job, self.node, r.gpu, launch))
        else:
            logf.write("\n===== %s lane%d job %s gpu %s launch=%s =====\n" %
                       (time.strftime("%F %T"), self.lid, self.job, r.gpu, launch))
        logf.flush()
        if not os.path.isdir(r.e["cwd"]):
            os.makedirs(r.e["cwd"], exist_ok=True)
        r.popen = subprocess.Popen(["bash", "-c", cmd], cwd=r.e["cwd"], env=self.env_for(r, launch),
                                   stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        logf.close()
        s["pgid"] = r.popen.pid
        where = "%s lane%d job %s gpu %s" % (launch, self.lid, self.job, r.gpu)
        if self.nodes > 1:
            where += " node %s" % self.node
        s.setdefault("history", []).append([round(time.time()), "launch", where])
        L.save_state(self.root, r.proj, r.name, s)
        now = time.time()
        r.next_check = now + self.cfg["check_every_s"]
        if r.e.get("watch"):
            r.next_watch = now + r.e["watch"]["every_min"] * 60
        self.runs.append(r)
        self.ev(ev="launch", run=r.key, gpu=r.gpu, launch=launch, cmd=cmd, gpu_mem_gb=r.e["gpu_mem_gb"],
                ram_gb=r.e["ram_gb"], owner=self.lane["owner"])
        self.log("시작 %s gpu %s (%s)" % (r.key, r.gpu, launch))

    # ------------------------------------------------------------ 감시

    def check(self, r, what):
        cmd = r.e.get(what)
        if not cmd:
            return False
        return L.sh(cmd, cwd=r.e["cwd"], env=self.check_env(r, "check"), timeout=self.cfg["check_timeout_s"]) == 0

    def check_env(self, r, launch):
        env = self.env_for(r, launch)
        env.pop("LANE_TOKEN")   # 검사 명령은 run의 일부로 세지 않는다
        return env

    def finish(self, r, status, why):
        L.kill_run(r.s["pgid"], r.s["token"])
        if status == "stopped" and r.preempt_for:
            why = "주인 %s 선점: %s" % (r.preempt_for, why)
        r.result = (status, why)

    def step_run(self, r, now, alive):
        e = r.e
        if os.path.exists(os.path.join(L.run_dir(self.root, r.proj, r.name), "CANCEL")):
            return self.finish(r, "cancelled", "lanectl rm")
        if r.done_at is not None:   # 산출물로 끝남, 잠깐 스스로 끝날 기회를 준 뒤 정리
            if not alive or now - r.done_at >= self.cfg["done_grace_s"]:
                self.finish(r, "done", "done_check" + ("" if not alive else ", 그룹 SIGKILL"))
            return
        if r.stop_sent is not None:
            return self.step_stopping(r, now, alive)
        due = now >= r.next_check
        if not alive:
            # 프로세스가 스스로 끝났다. done_check가 없으면 종료 코드 0이 끝.
            rc = r.popen.poll()
            ok = self.check(r, "done_check") if e.get("done_check") else rc == 0
            return self.finish(r, "done", "프로세스 종료 + 완료") if ok else self.finish(r, "failed", "done 없이 종료(rc %s)" % rc)
        if due:
            r.next_check = now + self.cfg["check_every_s"]
            if self.check(r, "done_check"):
                r.done_at = now
                self.ev(ev="done_seen", run=r.key)
                return
            if self.check(r, "fail_check"):
                return self.finish(r, "failed", "fail_check")
            mh = e.get("max_hours")
            if mh and r.s["run_seconds"] + now - r.s["started"] > mh * 3600:
                return self.finish(r, "timeout", "max_hours %s 초과" % mh)
        w = e.get("watch")
        if w and now >= r.next_watch:
            r.next_watch = now + w["every_min"] * 60
            rc = L.sh(w["cmd"], cwd=e["cwd"], env=self.check_env(r, "watch"), timeout=self.cfg["check_timeout_s"])
            self.ev(ev="watch", run=r.key, rc=rc)
            if rc == w["stop_exit"]:
                return self.finish(r, "watch_stop", "watch 종료 코드 %d" % rc)

    def begin_stop(self, r, now):
        r.stop_sent = now
        if r.preempt_for:
            r.s["preempted_by"] = r.preempt_for
            r.s["preempted_at"] = round(now, 2)
            r.s.setdefault("avoid_lanes", []).append(self.lid)
            L.save_state(self.root, r.proj, r.name, r.s)
            self.ev(ev="preempt", run=r.key, preempted_by=r.preempt_for, gpu=r.gpu)
        if r.e["on_stop"] == "kill" or self.stop_reason == "SIGTERM":
            self.ev(ev="stop_kill", run=r.key)
            return self.finish(r, "stopped", "구간 끝, 바로 SIGKILL(주기 ckpt로 이어받기)")
        L.signal_run(r.s["pgid"], r.s["token"], getattr(signal, "SIG" + r.e["stop_signal"]))
        self.ev(ev="stop_signal", run=r.key, sig=r.e["stop_signal"])
        r.next_check = now + min(self.cfg["check_every_s"], 10)

    def step_stopping(self, r, now, alive):
        e = r.e
        if now >= r.next_check:
            r.next_check = now + min(self.cfg["check_every_s"], 10)
            if self.check(r, "done_check"):
                return self.finish(r, "done", "구간 끝 직전 완료")
            if e.get("save_check") and self.check(r, "save_check"):
                return self.finish(r, "stopped", "저장 확인(save_check) 후 SIGKILL")
        if not alive and not e.get("save_check"):
            return self.finish(r, "stopped", "신호 받고 스스로 끝남")
        if now - r.stop_sent >= self.cfg["save_timeout_s"]:
            self.ev(ev="save_timeout", run=r.key)
            return self.finish(r, "stopped", "저장 확인 %ds 안 됨 → SIGKILL, 마지막 ckpt로 이어받기" % self.cfg["save_timeout_s"])

    def settle(self, r):
        """끝난 run의 상태를 쓰고 줄로 되돌릴지 정한다."""
        status, why = r.result
        s = r.s
        s["run_seconds"] = s["run_seconds"] + time.time() - s["started"]
        s.setdefault("history", []).append([round(time.time()), status, why])
        self.ev(ev="end", run=r.key, status=status, why=why, gpu=r.gpu)
        self.log("끝 %s: %s (%s)" % (r.key, status, why))
        if status == "stopped":
            s["last_end"] = "stopped"
            L.requeue(self.root, r.proj, r.name, s, 0, why)
            self.requeued += 1
        elif status in ("failed", "timeout"):
            s["attempts"] = s["attempts"] + 1
            s["last_end"] = "failed"
            if status == "failed" and s["attempts"] <= r.e["retries"]:
                L.requeue(self.root, r.proj, r.name, s, 0, "재시도 %d/%d: %s" % (s["attempts"], r.e["retries"], why))
                self.requeued += 1
            else:
                s.update(status="failed", job_id=None, lane=None)
                L.save_state(self.root, r.proj, r.name, s)
        else:
            s.update(status=status, job_id=None, lane=None, ended=round(time.time()))
            L.save_state(self.root, r.proj, r.name, s)
        self.runs.remove(r)

    # ------------------------------------------------------------ 본 루프

    def on_signal(self, signum, _frame):
        if self.stop_reason is None:
            self.stop_reason = "USR1" if signum == signal.SIGUSR1 else "SIGTERM"

    def write_lane(self, status):
        slots = {}
        for r in self.runs:
            slots.setdefault(r.gpu, []).append(r.key)
        state = {"lane": self.lid, "owner": self.lane["owner"], "job_id": self.job, "segment": self.segment,
                 "started": round(self.t0), "deadline": round(self.deadline), "status": status,
                 "slots": slots, "gpus": self.gpus, "updated": round(time.time())}
        path = "state.json"
        if self.nodes > 1:
            state.update(node=self.node, rank=self.rank)
            path = "state-node%d.json" % self.rank
        try:   # 칸 상태는 관찰용이라 끝내 못 써도 runner를 세우지 않는다(다음 tick에 다시 쓴다)
            L.write_json(os.path.join(L.lane_dir(self.root, self.lid), path), state)
        except OSError as ex:
            self.log("칸 상태 쓰기 실패, 다음 tick에 다시: %s" % ex)

    def has_work(self):
        for p in [self.lane["owner"]] + self.lane["lend_to"]:
            for _, name in L.tickets(self.root, p):
                if p == self.lane["owner"] or self.lid not in (L.load_run(self.root, p, name)[1] or {}).get("avoid_lanes", []):
                    return True
        return False

    def other_busy(self):
        if self.nodes == 1:
            return False
        ld = L.lane_dir(self.root, self.lid)
        for rank in range(self.nodes):
            if rank == self.rank:
                continue
            st = L.read_json(os.path.join(ld, "state-node%d.json" % rank), {}) or {}
            if (str(st.get("job_id")) == self.job and st.get("slots") and
                    time.time() - st.get("updated", 0) < max(30, 3 * self.cfg["tick_s"])):
                return True
        return False

    def run(self):
        signal.signal(signal.SIGUSR1, self.on_signal)
        signal.signal(signal.SIGTERM, self.on_signal)
        if self.nodes > 1:
            self.log("runner node %s rank %d startup" % (self.node, self.rank))
        if not self.startup():
            return 0
        self.ev(ev="segment_start", gpus=self.gpus, deadline=round(self.deadline))
        self.write_lane("running")   # 옆 노드가 첫 fill에서 이 노드를 보게 먼저 쓴다
        self.log("구간 %d 시작, GPU %s, 저장 시작 %s" % (self.segment, ",".join(self.gpus), time.strftime("%F %T", time.localtime(self.deadline))))
        last = time.time()
        while True:
            now = time.time()
            dt, last = now - last, now
            if self.stop_reason is None and now >= self.deadline:
                self.stop_reason = "deadline"
            procs = L.scan_procs()
            for g in self.gpus:   # GPU 시간: 한 GPU를 나눠 쓰면 run 수로 나눈다
                rs = [r for r in self.runs if r.gpu == g]
                for r in rs:
                    r.s["gpu_hours"] = r.s.get("gpu_hours", 0.0) + dt / len(rs) / 3600.0
            for r in list(self.runs):
                r.popen.poll()
                r.s.setdefault("run_seconds", 0.0)
                alive = bool(L.members(procs, r.s["pgid"], r.s["token"]))
                if self.stop_reason and r.stop_sent is None and r.done_at is None:
                    self.begin_stop(r, now)
                if r.result is None:
                    self.step_run(r, now, alive)
                if r.result is not None:
                    self.settle(r)
                else:
                    try:   # 진행 중 run의 주기 저장(GPU 시간 등)은 다음 tick에 다시 쓴다
                        L.save_state(self.root, r.proj, r.name, r.s)
                    except OSError as ex:
                        self.log("상태 쓰기 실패 %s, 다음 tick에 다시: %s" % (r.key, ex))
            if self.stop_reason is None:
                self.service_reclaim()
                self.fill([self.lane["owner"]])
                self.start_reclaim(now)
                if self.reclaiming is None:
                    self.fill(self.lane["lend_to"])
                if self.runs:
                    self.idle_since = None
                elif self.idle_since is None:
                    self.idle_since = now
                elif now - self.idle_since >= self.cfg["idle_exit_s"] and not self.other_busy():
                    self.stop_reason = "idle"
            self.write_lane("stopping" if self.stop_reason else "running")
            if self.stop_reason:
                self.service_reclaim()
            if self.stop_reason and not self.runs:
                break
            time.sleep(self.cfg["tick_s"])
        return self.end()

    def end(self):
        if self.nodes > 1:
            self.write_lane("ended:%s" % self.stop_reason)
            self.ev(ev="segment_end", why=self.stop_reason, resubmit="batch finalizer")
            return 0
        again = self.stop_reason != "SIGTERM" and (self.requeued > 0 or self.has_work())
        msg = "할 일 없음"
        if again:
            ok, msg = L.submit_lane(self.cfg, self.lid, self.segment + 1, dependency=self.job)
            self.ev(ev="resubmit", ok=ok, msg=msg)
            self.log("재제출 %s: %s%s" % ("성공" if ok else "실패", msg, "" if ok else " → jun keeper가 다음 확인 때 낸다"))
        self.write_lane("ended:%s" % self.stop_reason)
        self.ev(ev="segment_end", why=self.stop_reason, resubmit=msg)
        return 0


def main():
    lid = int(sys.argv[1])
    root = os.environ.get("LANES_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = L.load_config(os.path.join(root, "config.json"))
    cfg["root"] = root
    if len(sys.argv) > 2 and sys.argv[2] == "--finalize":
        # srun의 모든 노드 runner가 끝난 뒤 배치 셸에서 단 한 번 실행한다.
        if any(L.tickets(root, p) for p in [L.lane_cfg(cfg, lid)["owner"]] + L.lane_cfg(cfg, lid)["lend_to"]):
            ok, msg = L.submit_lane(cfg, lid, int(os.environ.get("LANE_SEGMENT", "1")) + 1,
                                    dependency=os.environ.get("SLURM_JOB_ID"))
            L.event(root, lid, ev="resubmit", job=os.environ.get("SLURM_JOB_ID"), ok=ok, msg=msg)
            print("[lane%d] 재제출 %s: %s" % (lid, "성공" if ok else "실패", msg), flush=True)
        return
    sys.exit(Runner(cfg, lid).run())


if __name__ == "__main__":
    main()
