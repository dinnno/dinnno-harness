"""한강 차선 모의 운영: 가짜 Slurm(sbatch/squeue/sacct/scancel)과 가짜 ssh로 jun → 한강 전 과정을 돈다.

시간은 줄여서 쓴다: walltime 9초, 저장 신호는 끝 3초 전, tick 0.2초. 학습은 fake_train.py.
  python3 -m unittest discover -s hangang/lanes/tests -v
"""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import tempfile
import time
import unittest
import uuid
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
LANES = os.path.dirname(TESTS)
TRAIN = os.path.join(TESTS, "fake_train.py")
sys.path.insert(0, LANES)
import lanelib as L
import lanectl as C


def _alive_with(pid, *needles):
    """그 pid의 environ+cmdline에 needles가 모두 있고 좀비가 아닌가."""
    try:
        with open("/proc/%s/stat" % pid) as f:
            if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                return False
        blob = _read("/proc/%s/environ" % pid) + _read("/proc/%s/cmdline" % pid)
    except OSError:
        return False
    return all(n.encode() in blob for n in needles)


def _read(path):
    with open(path, "rb") as f:
        return f.read()


class TestFlakyIO(unittest.TestCase):
    """한강 /appsdata EIO: 쓰기는 몇 번 실패해도 재시도로 성공하고, 이벤트는 끝내 실패해도 오류를 올리지 않는다."""
    def setUp(self):
        sys.path.insert(0, LANES)
        import lanelib
        self.L = lanelib
        self.saved = (lanelib.IO_RETRY_S, lanelib.json.dump)
        lanelib.IO_RETRY_S = (0, 0, 0, 0)
        self.tmp = tempfile.mkdtemp(prefix="lanes-io-")

    def tearDown(self):
        self.L.IO_RETRY_S, self.L.json.dump = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def flaky_dump(self, fails):
        real, left = self.saved[1], [fails]
        def dump(*a, **k):
            if left[0]:
                left[0] -= 1
                raise OSError(5, "Input/output error")
            return real(*a, **k)
        self.L.json.dump = dump

    def test_write_json_retries(self):
        path = os.path.join(self.tmp, "a", "s.json")
        self.flaky_dump(3)
        self.L.write_json(path, {"x": 1})
        self.assertEqual(self.L.read_json(path), {"x": 1})
        self.assertEqual(os.listdir(os.path.dirname(path)), ["s.json"], "실패한 tmp가 남으면 안 된다")
        self.flaky_dump(5)
        with self.assertRaises(OSError):
            self.L.write_json(path, {"x": 2})
        self.assertEqual(self.L.read_json(path), {"x": 1})

    def test_event_never_raises(self):
        os.makedirs(os.path.join(self.tmp, "logs"))
        os.chmod(os.path.join(self.tmp, "logs"), 0o500)
        try:
            self.L.event(self.tmp, 1, ev="x")
        finally:
            os.chmod(os.path.join(self.tmp, "logs"), 0o700)


class TestStrandedQueued(unittest.TestCase):
    """queued인데 표가 없는 run을 tick의 고아 정리가 한 번만 되돌린다. 표가 있거나 선점 예약 중이거나 CANCEL이면 두지 않는다."""
    def setUp(self):
        sys.path.insert(0, LANES)
        import lanelib
        self.L = lanelib
        self.root = tempfile.mkdtemp(prefix="lanes-strand-")
        self.cfg = {"root": self.root}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_(self, name, age):
        d = self.L.run_dir(self.root, "P", name)
        self.L.write_json(os.path.join(d, "entry.json"), {"name": name})
        self.L.write_json(os.path.join(d, "state.json"), {"status": "queued", "updated": time.time() - age})

    def test_requeue_only_stranded(self):
        old = self.L.STRANDED_S + 60
        self.run_("lost", old)
        self.run_("fresh", 10)
        self.run_("ticketed", old)
        self.L.enqueue(self.root, "P", "ticketed", 1)
        self.run_("reserved", old)
        rd = os.path.join(self.root, "queue", ".reclaim", "j", "1", "0", "P")
        os.makedirs(rd)
        open(os.path.join(rd, "1-%020.6f-reserved" % time.time()), "w").close()
        self.run_("cancelled", old)
        open(os.path.join(self.L.run_dir(self.root, "P", "cancelled"), "CANCEL"), "w").close()
        self.assertEqual(self.L.sweep_orphans(self.cfg, set()), 1)
        self.assertEqual(sorted(n for _, n in self.L.tickets(self.root, "P")), ["lost", "ticketed"])
        self.assertEqual(self.L.sweep_orphans(self.cfg, set()), 0, "되돌린 뒤 updated가 새로워져 두 번 넣지 않는다")


    def test_no_triple_launch(self):
        """12-16 04:55 칸 5개가 한꺼번에 뜨며 같은 run이 3중 기동: 칸 A가 표를 가져가 running을 쓰기 전,
        다른 칸의 고아 정리가 낡은 사본(queued·표 없음)으로 run을 다시 줄에 넣었다."""
        old = self.L.STRANDED_S + 60
        # (1) 가져간 표는 CLAIM_HOLD_S 동안 줄에 있는 것으로 센다
        self.run_("held", old)
        self.L.enqueue(self.root, "P", "held", 0)
        fname = self.L.tickets(self.root, "P")[0][0]
        path = self.L.claim(self.root, "P", fname, "lane17-j-node2", keep=True)
        self.assertTrue(path and os.path.exists(path))
        self.assertEqual(self.L.sweep_orphans(self.cfg, set()), 0, "가져간 표가 있는 run을 되돌리면 안 된다")
        self.L.release_claim(path)
        self.assertFalse(os.path.exists(path))
        # (2) 사본은 queued·표 없음이지만 디스크는 이미 다른 칸이 running으로 바꿨다
        self.run_("raced", old)
        snap = [r for r in self.L.all_runs(self.root) if r[1] == "raced"]
        self.L.write_json(os.path.join(self.L.run_dir(self.root, "P", "raced"), "state.json"),
                          {"status": "running", "job_id": "1380827", "updated": time.time()})
        with mock.patch.object(self.L, "all_runs", return_value=snap):
            self.assertEqual(self.L.sweep_orphans(self.cfg, {"1380827"}), 0, "되돌리기 직전에 다시 읽어야 한다")
        self.assertEqual(self.L.tickets(self.root, "P"), [])
        # (3) 그래도 표가 둘 생겼으면 늦게 가져간 칸은 띄우지 않는다
        import lane_runner as R
        r = R.Runner.__new__(R.Runner)
        r.root, r.lid, r.job = self.root, 18, "j"
        r.ev, r.log, launched = mock.Mock(), mock.Mock(), []
        r.launch = launched.append
        self.assertFalse(r.launch_if_queued("P", "raced", {"name": "raced"}, "0", "0-x-raced"))
        self.assertEqual(r.ev.call_args[1]["ev"], "stale_ticket")
        self.run_("ok", old)
        self.assertTrue(r.launch_if_queued("P", "ok", {"name": "ok"}, "1", "0-x-ok"))
        self.assertEqual([x.name for x in launched], ["ok"])


class TestCrossLaneDefer(unittest.TestCase):
    """쌓기 전에 이 run을 받을 수 있는 다른 칸의 살아 있는 runner에 빈 GPU가 있으면 양보한다(12-14 칸20)."""
    def setUp(self):
        sys.path.insert(0, LANES)
        import lanelib, lane_runner
        self.L, self.R = lanelib, lane_runner
        self.root = tempfile.mkdtemp(prefix="lanes-defer-")
        self.cfg = {"root": self.root, "tick_s": 30, "walltime": "1:00:00", "stop_margin_s": 60, "gpus_per_node": 1,
                    "max_runs_per_gpu": 3,
                    "lanes": [{"id": 1, "owner": "P", "lend_to": []}, {"id": 2, "owner": "Q", "lend_to": ["P"]},
                              {"id": 3, "owner": "Q", "lend_to": []}]}
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SLURM", "LANE"))}
        env["CUDA_VISIBLE_DEVICES"] = "0"
        self.saved_env = dict(os.environ)
        os.environ.clear(); os.environ.update(env)
        self.r = lane_runner.Runner(self.cfg, 1)
        self.r.t0 -= 3600
        self.r.runs = [type("Run", (), {"gpu": "0"})()]

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved_env)
        shutil.rmtree(self.root, ignore_errors=True)

    def state(self, lid, slots, age=0, status="running"):
        self.L.write_json(os.path.join(self.L.lane_dir(self.root, lid), "state.json"),
                          {"status": status, "gpus": ["0"], "slots": slots, "job_id": "9", "updated": time.time() - age})

    def defer(self, s=None):
        self.r.loads = None
        self.r.deferred = {}
        return self.r.defer_to_sibling("t", "0", "P", s or {})

    def test_defer_only_to_lane_that_takes_proj(self):
        self.state(3, {})                       # P를 안 받는 칸의 빈 GPU는 무시
        self.assertFalse(self.defer())
        self.state(2, {"0": ["Q/a"]})           # P를 받지만 이미 1개(같은 수)면 양보 안 함
        self.assertFalse(self.defer())
        self.state(2, {})                       # P를 받는 칸에 빈 GPU → 양보
        self.assertTrue(self.defer())
        self.assertFalse(self.defer({"avoid_lanes": [2]}), "선점당해 피하는 칸에는 양보하지 않는다")
        self.state(2, {}, age=600)              # 상태가 오래됐으면 죽은 것으로 보고 양보 안 함
        self.assertFalse(self.defer())
        self.state(2, {}, status="ended:idle")
        self.assertFalse(self.defer())


class Sim(unittest.TestCase):
    gpus = 2
    per_gpu = 1
    max_submit = 10

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lanes-sim-")
        self.tid = uuid.uuid4().hex
        self.hg = os.path.join(self.tmp, "hg")
        self.root = os.path.join(self.hg, "shared", "lanes")
        bind = os.path.join(self.tmp, "bin")
        os.makedirs(bind)
        for t in ("sbatch", "srun", "squeue", "sacct", "scancel"):
            os.symlink(os.path.join(TESTS, "fakeslurm.py"), os.path.join(bind, t))
        self.down = os.path.join(self.tmp, "SSH_DOWN")
        self.env = dict(os.environ, PATH=bind + ":" + os.environ["PATH"], FAKESLURM_DIR=os.path.join(self.tmp, "slurm"),
                        FAKESLURM_MAX_SUBMIT=str(self.max_submit), FAKESSH_DOWN=self.down,
                        LANES_CONFIG=os.path.join(self.tmp, "config.json"), LANES_TEST_ID=self.tid)
        fakessh = os.path.join(TESTS, "fakessh")
        self.cfg = {
            "account": "x000a00", "hg": self.hg, "ssh": [fakessh, "hangang"], "remote_python": sys.executable,
            "comment": "field=robotics;appl=isaac", "gpus_per_node": self.gpus, "gpu_mem_gb": 144,
            "node_ram_gb": 160, "max_runs_per_gpu": self.per_gpu, "max_jobs": 5, "walltime": "0:00:09",
            "stop_margin_s": 3, "save_timeout_s": 1.5, "done_grace_s": 0.5, "tick_s": 0.2, "check_every_s": 0.3,
            "check_timeout_s": 10, "idle_exit_s": 2, "min_segment_s": 4, "end": "2099-01-01T00:00:00",
            "sacct_start": "2026-01-01", "dest_ssh": [fakessh], "state_dir": os.path.join(self.tmp, "state"),
            "lanes": [{"id": 1, "owner": "AnyDexRetarget"}, {"id": 2, "owner": "AnyDexRetarget"},
                      {"id": 3, "owner": "AnyDexRetarget"}, {"id": 4, "owner": "haptic-play"},
                      {"id": 5, "owner": "WrenchPlay", "lend_to": ["AnyDexRetarget"]}],
            "projects": {"AnyDexRetarget": {}, "haptic-play": {}, "WrenchPlay": {}},
        }
        self.configure()
        json.dump(self.cfg, open(self.env["LANES_CONFIG"], "w"), indent=1)
        self.ctl("deploy")

    def configure(self):
        pass

    def tearDown(self):
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    if ("LANES_TEST_ID=" + self.tid).encode() in _read("/proc/%s/environ" % pid):
                        os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
        if os.environ.get("LANES_KEEP_TMP"):
            print("tmp:", self.tmp)
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ 도구

    def ctl(self, *args, input=None, ok=True):
        r = subprocess.run([sys.executable, os.path.join(LANES, "lanectl.py")] + list(args), input=input,
                           env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if ok and r.returncode:
            self.fail("lanectl %s 실패: %s %s" % (" ".join(args), r.stdout, r.stderr))
        return r

    def train_cmd(self, proj, name, total, *flags):
        return "%s %s --out runs/%s --total %d %s" % (sys.executable, TRAIN, name, total, " ".join(flags))

    def add(self, proj, name, total, *flags, **kv):
        e = {"name": name, "cmd": self.train_cmd(proj, name, total, *flags), "out": "runs/" + name,
             "gpu_mem_gb": 40, "ram_gb": 10, "hours": 0.01, "done_check": "test -e runs/%s/final/ok" % name}
        e.update(kv)
        self.ctl("add", "--project", proj, "-f", "-", input=json.dumps(e))
        return e

    def tick(self):
        return self.ctl("tick", ok=False).returncode == 0

    def state(self, proj, name):
        return json.load(open(os.path.join(self.root, "runs", proj, name, "state.json")))

    def progress(self, proj, name):
        p = os.path.join(self.hg, proj, "runs", name, "progress.log")
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def events(self):
        out = []
        d = os.path.join(self.root, "logs")
        for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if f.startswith("events-"):
                out += [json.loads(l) for l in open(os.path.join(d, f))]
        return sorted(out, key=lambda e: e["t"])

    def all_final(self):
        st = [json.load(open(os.path.join(dp, "state.json")))["status"]
              for dp, _, fs in os.walk(os.path.join(self.root, "runs")) if "state.json" in fs]
        return st and all(s in ("done", "failed", "watch_stop", "cancelled") for s in st)

    def wait(self, cond, timeout, keeper=True, every=1.0):
        t0, last = time.time(), 0
        while time.time() - t0 < timeout:
            if keeper and time.time() - last >= every and not os.path.exists(self.down):
                self.tick()
                last = time.time()
            if cond():
                return
            time.sleep(0.2)
        tail = "\n".join(json.dumps(e, ensure_ascii=False)[:200] for e in self.events()[-30:])
        self.fail("시간 초과(%ss)\n%s\n--- events 끝 30줄 ---\n%s" % (timeout, self.ctl("status", ok=False).stdout, tail))

    def slurm_jobs(self):
        return json.load(open(os.path.join(self.env["FAKESLURM_DIR"], "jobs.json")))["jobs"]

    def check_packing(self):
        """events의 launch/end로 매 순간 GPU당 run 수·GPU 메모리, 노드(job)당 RAM이 한도 안인지."""
        live = {}
        peak = {"per_gpu": 0, "ram": 0}
        for e in self.events():
            k = (e["lane"], e.get("job"), e.get("node"), e.get("gpu"))
            if e["ev"] == "launch":
                live[e["run"]] = (k, e["gpu_mem_gb"], e["ram_gb"])
            elif e["ev"] == "end":
                live.pop(e["run"], None)
            else:
                continue
            gpu = {}
            node = {}
            for (kk, mem, ram) in live.values():
                gpu.setdefault(kk, []).append(mem)
                node[kk[:3]] = node.get(kk[:3], 0) + ram
            for mems in gpu.values():
                self.assertLessEqual(len(mems), self.per_gpu)
                self.assertLessEqual(sum(mems), 144)
                peak["per_gpu"] = max(peak["per_gpu"], len(mems))
            for ram in node.values():
                self.assertLessEqual(ram, 160)
                peak["ram"] = max(peak["ram"], ram)
        return peak


class TestThreeOneOne(Sim):
    """3:1:1 칸 5개, 노드당 GPU 2개. 구간 3개 이어달리기, 칸 5 빌려 쓰기와 돌려주기, Kit 멈춤, ssh 끊김."""

    def test_main(self):
        cfgfile = os.path.join(self.hg, "haptic-play", "h1.yaml")
        os.makedirs(os.path.dirname(cfgfile))
        open(cfgfile, "w").write("output_dir: runs/h1\nmax_wall_seconds: 1000\n")
        md5 = hashlib.md5(open(cfgfile, "rb").read()).hexdigest()
        save = "find runs/{0} -maxdepth 1 -name 'stop*' -newermt @$LANE_STOP_SENT_AT | grep -q ."
        for i in range(1, 9):   # 칸 1~3(GPU 6개)보다 많다 → 칸 5를 빌린다
            n = "a%d" % i
            flags = ["--hang-at-end", "--setsid-child"] if i == 1 else []
            self.add("AnyDexRetarget", n, 80, *flags, resume_cmd=self.train_cmd("AnyDexRetarget", n, 80, "--tag resume", *flags),
                     save_check=save.format(n))
        # haptic-play: 이어받기 = 같은 명령(config 그대로), USR1 없이 주기 ckpt에서, 체인 종료 시각은 프로젝트가 잰다
        self.add("haptic-play", "h1", 50, "--ckpt-every 5 --config h1.yaml --max-wall-s 1000", on_stop="kill",
                 ram_gb=72.5, collect=[{"dest": os.path.join(self.tmp, "jun", "h1"), "include": ["latest:step*", "metrics.json"]}])
        self.cfg["projects"]["AnyDexRetarget"]["collect"] = [
            {"dest": os.path.join(self.tmp, "jun", "{run}"), "include": ["progress.log", "metrics.json"], "when": "always"},
            {"dest": "prime2:" + os.path.join(self.tmp, "prime2", "{run}"), "include": ["final/**"], "when": "done"}]
        json.dump(self.cfg, open(self.env["LANES_CONFIG"], "w"), indent=1)

        self.assertTrue(self.tick())
        lanes_up = lambda: {j["name"] for j in self.slurm_jobs().values() if j["state"] == "RUNNING"} >= {"lane1", "lane2", "lane3", "lane4", "lane5"}
        self.wait(lanes_up, 15)
        # 칸 5(WrenchPlay)는 줄이 비어 AnyDex가 빌려 쓴다
        borrowed = lambda: any(l["id"] == 5 and l["borrowers"] == ["AnyDexRetarget"]
                               for l in json.loads(self.ctl("status", "--json").stdout)["lanes"])
        self.wait(borrowed, 10, keeper=False)
        print("\n--- 구간 1 현황(칸 5를 AnyDex가 빌림) ---\n" + self.ctl("status").stdout)

        # WrenchPlay 첫 run이 들어온다 → 칸 5는 주인에게 돌아간다
        t_add = time.time()
        self.add("WrenchPlay", "w1", 15)
        # ssh 소켓이 끊긴다: 칸들은 스스로 재제출하며 계속 돈다
        open(self.down, "w").close()
        r = self.ctl("add", "--project", "WrenchPlay", "--name", "w2", "--cmd", "true", "--gpu-mem", "1", "--ram", "1", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("ssh 실패", r.stderr)
        self.assertFalse(self.tick())
        st = self.ctl("status")
        self.assertIn("한강 접속 실패", st.stdout)
        self.wait(self.all_final, 120, keeper=False)
        os.remove(self.down)

        print("--- 끝난 뒤 현황 ---\n" + self.ctl("status").stdout)
        ev = self.events()
        for i in range(1, 9):
            s = self.state("AnyDexRetarget", "a%d" % i)
            self.assertEqual(s["status"], "done", s)
            prog = self.progress("AnyDexRetarget", "a%d" % i)
            starts = [p["start"] for p in prog]
            self.assertEqual(starts, sorted(starts), "이어받기가 뒤로 가면 안 된다")
            self.assertEqual(prog[0]["launch"], "fresh")
            self.assertTrue(all(p["launch"] in ("resume", "retry") and p["tag"] == "resume" for p in prog[1:]), prog)
        segs = max(len(self.progress("AnyDexRetarget", "a%d" % i)) for i in range(1, 9))
        self.assertGreaterEqual(segs, 3, "구간 3개(저장 → 재제출 → 이어받기)")
        # 저장 신호 → save_check → 재제출 → 이어받기
        self.assertTrue(any(e["ev"] == "stop_signal" for e in ev))
        self.assertTrue(any(e["ev"] == "resubmit" and e["ok"] for e in ev))
        # Kit 멈춤: final 뒤 안 죽는 a1(과 setsid 자식)이 SIGKILL로 정리됐다
        a1_end = [e for e in ev if e["ev"] == "end" and e["run"] == "AnyDexRetarget/a1"][-1]
        self.assertEqual(a1_end["status"], "done")
        self.assertIn("SIGKILL", a1_end["why"])
        left = [p for p in os.listdir("/proc") if p.isdigit() and _alive_with(p, "LANE_TOKEN=", "runs/a1", self.tid)]
        self.assertEqual(left, [], "a1 프로세스(setsid 자식 포함)가 남으면 안 된다")
        # 빌려 쓰기: 칸 5가 AnyDex run을 돌렸고, w1은 칸 5에서 돌았다(AnyDex 칸은 WrenchPlay에 안 빌려준다)
        l5 = [e for e in ev if e["ev"] == "launch" and e["lane"] == 5]
        self.assertTrue(any(e["run"].startswith("AnyDexRetarget/") for e in l5))
        w1 = [e for e in ev if e["ev"] == "launch" and e["run"] == "WrenchPlay/w1"]
        self.assertTrue(w1 and all(e["lane"] == 5 for e in w1))
        # 돌려주기: w1이 줄에 있는 동안 칸 5는 AnyDex run을 새로 꺼내지 않았다(주인 먼저). w1이 끝나 줄이 비면 다시 빌려준다
        t_w1 = w1[0]["t"]
        self.assertFalse([e for e in l5 if t_add < e["t"] < t_w1 and e["run"].startswith("AnyDexRetarget/")])
        nxt5 = [e for e in ev if e["ev"] == "segment_start" and e["lane"] == 5 and e["t"] > t_add]
        if nxt5:   # 늦어도 칸 5의 다음 구간 시작에는 돌려준다(그 전에 슬롯이 비면 더 일찍)
            self.assertLessEqual(t_w1, nxt5[0]["t"] + 2)

        # haptic-play: 매번 같은 명령, config 안 바뀜, USR1 없이 바로 SIGKILL, 체인 시작 시각 고정
        hp = self.progress("haptic-play", "h1")
        self.assertGreaterEqual(len(hp), 2)
        self.assertEqual(len({tuple(p["argv"]) for p in hp}), 1)
        self.assertEqual(len({p["first_start"] for p in hp}), 1)
        self.assertEqual(hashlib.md5(open(cfgfile, "rb").read()).hexdigest(), md5)
        self.assertTrue(any(e["ev"] == "stop_kill" and e["run"] == "haptic-play/h1" for e in ev))
        self.check_packing()
        # GPU-시간: run별 누적과 sacct
        st = json.loads(self.ctl("status", "--json").stdout)
        self.assertGreater(st["projects"]["AnyDexRetarget"]["gpu_hours"], 0)
        self.assertGreater(st["sacct_gpu_hours"]["lane1"], 0)

        # 회수: AnyDex 작은 것 → jun, final → prime2(jun 경유), haptic-play는 최신 ckpt 하나만
        print("--- collect ---\n" + self.ctl("collect").stdout)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "jun", "a2", "progress.log")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "prime2", "a2", "final", "ok")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "jun", "a2", "final")))
        hs = sorted(d for d in os.listdir(os.path.join(self.tmp, "jun", "h1")) if d.startswith("step"))
        self.assertEqual(hs, ["step50"])
        self.assertNotIn("#1", self.ctl("collect", "--dry-run").stdout)


class TestFourGpuPacking(Sim):
    """노드당 GPU 4개, GPU당 run 2개(70G), 노드 RAM 160G. Kit 멈춤·저장 신호 무시·감시 훅·실패 재시도·타임아웃."""
    gpus = 4
    per_gpu = 2

    def configure(self):
        # AnyDex 칸 하나(슬롯 8)에 run 9개 → 하나는 줄에서 기다리다 감시 훅이 비운 슬롯으로 들어간다
        self.cfg["lanes"] = [{"id": 1, "owner": "AnyDexRetarget"}, {"id": 4, "owner": "haptic-play"}]

    def test_packing_and_failures(self):
        add = lambda n, total, *f, **kv: self.add("AnyDexRetarget", n, total, *f, **dict({"gpu_mem_gb": 70}, **kv))
        add("b1", 10, "--hang-at-end")
        add("b2", 40, "--ignore-usr1 --ckpt-every 5",
            save_check="find runs/b2 -maxdepth 1 -name 'stop*' -newermt @$LANE_STOP_SENT_AT | grep -q .")
        add("b3", 1000, watch={"cmd": "%s -c \"import json,sys; sys.exit(10 if json.load(open('runs/b3/metrics.json'))['step'] >= 3 else 0)\"" % sys.executable,
                               "every_min": 0.01})
        add("b4", 15, "--crash-once-at 5", retries=1)
        add("b5", 15, "--always-crash", retries=1)
        add("b6", 1000, hours=0.0004, max_hours=0.0005)
        for n in ("b7", "b8", "b9", "b10", "b11", "b12"):
            add(n, 10)
        for n in ("k1", "k2", "k3"):
            self.add("haptic-play", n, 10, gpu_mem_gb=30, ram_gb=72.5, on_stop="kill")
        self.assertTrue(self.tick())
        self.wait(self.all_final, 120)
        ev = self.events()
        st = lambda n, p="AnyDexRetarget": self.state(p, n)
        self.assertEqual(st("b1")["status"], "done")
        self.assertEqual(st("b2")["status"], "done")
        self.assertTrue(any(e["ev"] == "save_timeout" and e["run"].endswith("/b2") for e in ev), "USR1 무시 → 저장 시간 초과 → SIGKILL")
        b2 = self.progress("AnyDexRetarget", "b2")
        self.assertGreater(b2[1]["start"], 0, "마지막 주기 ckpt에서 이어받는다")
        self.assertEqual(st("b3")["status"], "watch_stop")
        b3_end = [e for e in ev if e["ev"] == "end" and e["run"].endswith("/b3")][0]
        nxt = [e for e in ev if e["ev"] == "launch" and e["t"] > b3_end["t"] and e["job"] == b3_end["job"]]
        self.assertTrue(nxt, "감시 훅으로 끈 뒤 같은 job에서 다음 run이 시작돼야 한다")
        self.assertEqual(st("b4")["status"], "done")
        self.assertEqual([p["launch"] for p in self.progress("AnyDexRetarget", "b4")], ["fresh", "retry"])
        self.assertEqual(st("b5")["status"], "failed")
        self.assertEqual(st("b5")["launches"], 2)
        self.assertEqual(st("b6")["status"], "failed")
        self.assertTrue(any(e["ev"] == "end" and e["run"].endswith("/b6") and "max_hours" in e["why"] for e in ev),
                        [e for e in ev if e.get("run", "").endswith("/b6")])
        for n in ("k1", "k2", "k3"):
            self.assertEqual(st(n, "haptic-play")["status"], "done")
        peak = self.check_packing()
        self.assertEqual(peak["per_gpu"], 2, "GPU 하나에 run 두 개가 실제로 올라갔어야 한다")
        self.assertLessEqual(peak["ram"], 160)
        # haptic-play(72.5G)는 노드 RAM 때문에 칸 4에 동시에 두 개까지만
        k_peak, live = 0, set()
        for e in ev:
            if e.get("run", "").startswith("haptic-play/") and e["ev"] in ("launch", "end"):
                (live.add if e["ev"] == "launch" else live.discard)(e["run"])
                k_peak = max(k_peak, len(live))
        self.assertEqual(k_peak, 2)
        print("\n--- 4GPU 끝 현황 ---\n" + self.ctl("status").stdout)


class TestMultiNode(Sim):
    """칸 하나가 두 노드를 쓰고 각 노드가 저장한 뒤 job이 한 번만 재제출된다."""
    def configure(self):
        self.cfg["lanes"] = [{"id": 1, "owner": "AnyDexRetarget", "nodes_per_job": 2},
                             {"id": 2, "owner": "AnyDexRetarget"}]

    def test_two_nodes_resume_once(self):
        for i in range(4):
            self.add("AnyDexRetarget", "m%d" % i, 35, "--step-s 0.3")
        self.assertTrue(self.tick())
        self.wait(lambda: len([e for e in self.events() if e["ev"] == "launch"]) == 4, 10, keeper=False)
        jobs = self.slurm_jobs()
        self.assertEqual(len(jobs), 1, "두 노드 용량이면 칸 job 하나만 낸다")
        first = next(iter(jobs))
        self.assertEqual(jobs[first]["nodes"], 2)
        self.wait(lambda: len(json.loads(self.ctl("status", "--json").stdout)["lanes"][0].get("nodes", [])) == 2,
                  5, keeper=False)
        st = json.loads(self.ctl("status", "--json").stdout)
        self.assertEqual(len(st["lanes"][0]["nodes"]), 2)
        self.assertEqual(len(st["lanes"][0]["slots"]), 4)
        self.wait(self.all_final, 60)
        ev = self.events()
        first_launch = [e for e in ev if e["ev"] == "launch" and e["job"] == first]
        self.assertEqual({e["node"] for e in first_launch}, {"simnode0", "simnode1"})
        stopped = [e for e in ev if e["ev"] == "end" and e["job"] == first and e["status"] == "stopped"]
        self.assertEqual({e["node"] for e in stopped}, {"simnode0", "simnode1"})
        self.assertEqual(len(stopped), 4)
        self.assertEqual({e["node"] for e in ev if e["ev"] == "stop_signal" and e["job"] == first},
                         {"simnode0", "simnode1"})
        self.assertEqual(len([e for e in ev if e["ev"] == "resubmit" and e["job"] == first]), 1)
        self.assertTrue(all(len(self.progress("AnyDexRetarget", "m%d" % i)) >= 2 for i in range(4)))
        self.check_packing()

    def test_keeper_keeps_segment_number(self):
        self.env["FAKESLURM_MAX_SUBMIT"] = "1"
        for i in range(4):
            self.add("AnyDexRetarget", "q%d" % i, 35, "--step-s 0.3")
        self.assertTrue(self.tick())
        self.wait(lambda: any(e["ev"] == "resubmit" and not e["ok"] for e in self.events()), 15,
                  keeper=False)
        self.wait(self.all_final, 40)
        starts = [e for e in self.events() if e["ev"] == "segment_start" and e["lane"] == 1 and e.get("rank") == 0]
        self.assertEqual(starts[0]["segment"], 1)
        self.assertEqual(starts[1]["segment"], 2, "keeper가 노드 상태에서 다음 구간 번호를 읽어야 한다")


class TestReclaim(Sim):
    def configure(self):
        self.cfg["lanes"] = [{"id": 1, "owner": "AnyDexRetarget", "lend_to": ["WrenchPlay"]}]

    def borrowed(self, n):
        for i in range(n):
            name = "borrow%d" % i
            self.add("WrenchPlay", name, 100, "--step-s 0.3 --coarse-mtime",
                     save_check="find runs/%s -maxdepth 1 -name 'stop*' -newermt @$LANE_STOP_SENT_AT | grep -q ." % name)
        self.assertTrue(self.tick())
        self.wait(lambda: len([e for e in self.events() if e["ev"] == "launch" and
                               e["run"].startswith("WrenchPlay/")]) == n, 10, keeper=False)

    def test_one_owner_preempts_one_and_resumes_queue(self):
        self.borrowed(2)
        self.add("AnyDexRetarget", "owner", 100, "--step-s 0.3")
        self.wait(lambda: any(e["ev"] == "launch" and e["run"] == "AnyDexRetarget/owner"
                              for e in self.events()), 8, keeper=False)
        ev = self.events()
        pre = [e for e in ev if e["ev"] == "preempt"]
        self.assertEqual(len(pre), 1, pre)
        self.assertFalse(any(e["ev"] == "save_timeout" and e["run"] == pre[0]["run"] for e in ev))
        self.assertTrue(any(e["ev"] == "end" and e["run"] == pre[0]["run"] and "save_check" in e["why"] for e in ev))
        self.assertEqual(pre[0]["run"], "WrenchPlay/borrow1", "최근 시작한 빌린 run 우선")
        s = self.state("WrenchPlay", "borrow1")
        self.assertEqual(s["status"], "queued")
        self.assertEqual(s["preempted_by"], "AnyDexRetarget/owner")
        self.assertIn(1, s["avoid_lanes"])
        self.assertTrue(any(f.startswith("0-") and f.endswith("-borrow1")
                            for f, _ in L.tickets(self.root, "WrenchPlay")))
        self.assertTrue(any(f.startswith("stop") for f in
                            os.listdir(os.path.join(self.hg, "WrenchPlay", "runs", "borrow1"))))
        status = json.loads(self.ctl("status", "--json").stdout)
        row = next(r for r in status["runs"] if r["name"] == "borrow1")
        self.assertEqual(row["preempted_by"], "AnyDexRetarget/owner")
        self.assertIn("최근 선점", self.ctl("status").stdout)

    def test_no_owner_queue_no_preemption(self):
        self.borrowed(2)
        time.sleep(1)
        self.assertFalse(any(e["ev"] == "preempt" for e in self.events()))

    def test_rm_queued_without_ticket(self):
        self.add("AnyDexRetarget", "lostticket", 10)
        fname = L.tickets(self.root, "AnyDexRetarget")[0][0]
        self.assertTrue(L.claim(self.root, "AnyDexRetarget", fname, "simulate-lost-claim"))
        self.assertIn("줄 표 없음", self.ctl("rm", "AnyDexRetarget", "lostticket").stdout)
        self.assertEqual(self.state("AnyDexRetarget", "lostticket")["status"], "cancelled")
        self.assertTrue(os.path.exists(os.path.join(self.root, "runs", "AnyDexRetarget", "lostticket", "CANCEL")))


class TestMultiNodeSpread(Sim):
    """노드당 GPU 1장·GPU당 3개인 2노드 칸에 표가 한꺼번에 들어오면, tick이 먼저 돈 노드가 몰아 가져가지 않는다
    (12-14 칸18 편중). tick을 늘려 표 3개가 한 tick 안에 들어오게 한다."""
    gpus = 1
    per_gpu = 3

    def configure(self):
        self.cfg["lanes"] = [{"id": 1, "owner": "AnyDexRetarget", "nodes_per_job": 2}]
        self.cfg.update(tick_s=2, walltime="0:01:30", idle_exit_s=60)

    def test_spread_across_nodes(self):
        self.add("AnyDexRetarget", "s0", 300, "--step-s 0.3", ram_gb=5)
        self.assertTrue(self.tick())
        self.wait(lambda: any(e["ev"] == "launch" for e in self.events()), 15, keeper=False)
        time.sleep(1)
        for i in range(1, 4):
            self.add("AnyDexRetarget", "s%d" % i, 300, "--step-s 0.3", ram_gb=5)
        self.wait(lambda: len([e for e in self.events() if e["ev"] == "launch"]) == 4, 20, keeper=False)
        per_node = {}
        for e in [e for e in self.events() if e["ev"] == "launch"][:4]:
            per_node[e["node"]] = per_node.get(e["node"], 0) + 1
        self.assertEqual(sorted(per_node.values()), [2, 2], per_node)
        self.check_packing()


class TestMultiNodeIdle(Sim):
    """멀티노드 job에서 한 노드가 바쁜 동안 다른 노드가 idle로 먼저 끝나지 않고, 다 비면 같이 끝난다(12-14 칸20)."""
    gpus = 1

    def configure(self):
        self.cfg["lanes"] = [{"id": 1, "owner": "AnyDexRetarget", "nodes_per_job": 2}]
        self.cfg.update(walltime="0:01:00", idle_exit_s=1)

    def test_idle_node_waits_for_sibling(self):
        self.add("AnyDexRetarget", "long", 25, "--step-s 0.3", ram_gb=5)
        self.assertTrue(self.tick())
        self.wait(lambda: any(e["ev"] == "end" and e["run"] == "AnyDexRetarget/long" for e in self.events()), 40, keeper=False)
        busy_until = next(e["t"] for e in self.events() if e["ev"] == "end" and e["run"] == "AnyDexRetarget/long")
        self.wait(lambda: len([e for e in self.events() if e["ev"] == "segment_end"]) == 2, 20, keeper=False)
        ends = [e for e in self.events() if e["ev"] == "segment_end"]
        self.assertTrue(all(e["t"] >= busy_until for e in ends), "바쁜 노드가 있는 동안 끝난 노드가 있다: %s" % ends)
        self.assertEqual({e["why"] for e in ends}, {"idle"})


class TestReclaimMulti(Sim):
    borrowed = TestReclaim.borrowed
    def configure(self):
        self.cfg["lanes"] = [{"id": 1, "owner": "AnyDexRetarget", "lend_to": ["WrenchPlay"],
                              "nodes_per_job": 2}]

    def test_one_owner_only_one_node_preempts(self):
        self.borrowed(4)
        self.add("AnyDexRetarget", "owner", 100, "--step-s 0.3")
        self.wait(lambda: any(e["ev"] == "launch" and e["run"] == "AnyDexRetarget/owner"
                              for e in self.events()), 8, keeper=False)
        self.assertEqual(len([e for e in self.events() if e["ev"] == "preempt"]), 1)


class TestKeeperDisk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = dict(state_dir=tmp.name, keeper_every_s=1, collect_hour=24)
        self.full = OSError(28, "No space left on device")

    def test_tick_and_cache_recover(self):
        path = C.cache_path(self.cfg)
        L.write_json(path, {"old": True})
        reply = dict(status={"new": True}, submitted=[], errors=[], orphans=[])

        def pause(delay):
            if tick.call_count == 3:
                raise StopIteration
            self.assertEqual(L.read_json(path), {"old": True})
            self.assertFalse(any(".tmp" in f for f in os.listdir(self.cfg["state_dir"])))

        replace = os.replace
        def publish(tmp, dest):
            if tick.call_count == 2:
                raise self.full
            replace(tmp, dest)

        with mock.patch.object(C, "cmd_deploy"), mock.patch.object(L, "IO_RETRY_S", ()), \
                mock.patch.object(C, "remote_json", side_effect=[self.full, reply, reply]) as tick, \
                mock.patch.object(os, "replace", publish), mock.patch.object(C.time, "sleep", pause):
            with self.assertRaises(StopIteration):
                C.cmd_keep(self.cfg, mock.Mock(once=False))
        self.assertTrue(L.read_json(path)["new"])
        self.assertEqual(_read(os.path.join(self.cfg["state_dir"], "keeper.log")).count(b"Errno 28"), 2)

    def test_collect_and_log_both_full(self):
        def full_log(path, mode):
            if path.endswith("keeper.log"):
                raise self.full
            return open(path, mode)

        with mock.patch.object(C, "do_collect", side_effect=self.full) as collect, \
                mock.patch.object(C, "open", side_effect=full_log):
            self.assertFalse(C.daily_collect(self.cfg, "2026-12-18"))
        collect.assert_called_once()
        self.assertFalse(os.path.exists(os.path.join(self.cfg["state_dir"], "last_collect.json")))
        with mock.patch.object(C, "do_collect", return_value=1):
            self.assertTrue(C.daily_collect(self.cfg, "2026-12-18"))


class TestHours(unittest.TestCase):
    def test_add_requires_headroom(self):
        cfg = L.resolve(dict(projects={"P": {}}, lanes=[], state_dir=".", node_ram_gb=None, gpu_mem_gb=96))
        entry = dict(name="teacher", cmd="train", gpu_mem_gb=12, ram_gb=14, hours=8)
        for limit in (7, 8, 8.01):
            with self.subTest(limit=limit), self.assertRaisesRegex(SystemExit, "max_hours.*8.8"):
                L.check_entry(cfg, "P", dict(entry, max_hours=limit))
        self.assertEqual(L.check_entry(cfg, "P", dict(entry, max_hours=8.8))["max_hours"], 8.8)
        self.assertNotIn("max_hours", L.check_entry(cfg, "P", entry))
        entry.pop("hours")
        self.assertEqual(L.check_entry(cfg, "P", dict(entry, max_hours=8))["max_hours"], 8)


class TestKeeperRecovery(Sim):
    def test_collect_does_not_block_ticks(self):
        cfg = dict(self.cfg, collect_hour=0, keeper_every_s=1)
        marker = os.path.join(cfg["state_dir"], "last_collect.json")
        started, release = threading.Event(), threading.Event()

        def collect(*args):
            started.set()
            release.wait(2)
            return 3

        def pause(_):
            self.assertTrue(started.wait(1))
            self.assertFalse(os.path.exists(marker))
            if tick.call_count == 2:
                release.set()
                raise StopIteration

        with mock.patch.object(C, "cmd_deploy"), mock.patch.object(C, "keeper_round", return_value=True) as tick, \
                mock.patch.object(C, "do_collect", side_effect=collect) as worker, mock.patch.object(C.time, "sleep", pause):
            with self.assertRaises(StopIteration):
                C.cmd_keep(cfg, mock.Mock(once=False))
            worker.assert_called_once()
        self.wait(lambda: L.read_json(marker, {}).get("items") == 3, 3, keeper=False, every=0.05)

    def test_cancelled_orphan(self):
        proj, name = "AnyDexRetarget", "removed"
        self.add(proj, name, 40)
        L.drop_ticket(self.root, proj, name)
        state = self.state(proj, name)
        state.update(status="running", lane=1, job_id="42", gpu=0, started=time.time() - 90)
        L.save_state(self.root, proj, name, state)
        open(os.path.join(L.run_dir(self.root, proj, name), "CANCEL"), "w").close()
        count = L.sweep_orphans(dict(self.cfg, root=self.root), set())
        state = self.state(proj, name)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(count, 0)
        self.assertFalse(L.ticket_names(self.root, proj))
        self.assertIsNone(state["lane"])
        self.assertIsNone(state["job_id"])
        self.assertEqual(state["history"][-1], [state["ended"], "cancelled", "lanectl rm"])
        ends = [e for e in self.events() if e["ev"] == "end"]
        self.assertEqual([(e["run"], e["status"], e["why"]) for e in ends],
                         [(proj + "/" + name, "cancelled", "lanectl rm")])

    def test_dead_runner_live_job(self):
        proj = "AnyDexRetarget"
        now = time.time()
        for rank, age in enumerate([61, 0, 61]):
            name = "node%d" % rank
            self.add(proj, name, 40)
            L.drop_ticket(self.root, proj, name)
            state = self.state(proj, name)
            state.update(status="running", lane=1, job_id="42", node=name, started=now - 90,
                         updated=now if rank == 2 else now - 90)
            L.write_json(os.path.join(L.run_dir(self.root, proj, name), "state.json"), state)
            L.write_json(os.path.join(L.lane_dir(self.root, 1), "state-node%d.json" % rank),
                         dict(job_id="42", node=name, rank=rank, updated=now-age))
        cfg = dict(self.cfg, root=self.root, runner_stale_s=60)
        self.assertEqual(L.sweep_orphans(cfg, {"42"}), 1)
        self.assertEqual(self.state(proj, "node0")["status"], "queued")
        self.assertEqual(self.state(proj, "node1")["status"], "running")
        self.assertEqual(L.ticket_names(self.root, proj), {"node0"})


class TestStrictLimitAndSocket(Sim):
    """사용자당 job 5개가 PENDING 포함이라 자기 재제출이 막히는 경우 + ssh 끊김 + job이 죽은 고아 run."""
    max_submit = 5

    def test_keeper_fallback(self):
        for i in range(1, 7):
            self.add("AnyDexRetarget", "c%d" % i, 40)
        self.add("haptic-play", "k1", 40, on_stop="kill")
        self.add("WrenchPlay", "w1", 40)
        self.add("WrenchPlay", "w2", 40)
        self.assertTrue(self.tick())
        running = lambda: sum(1 for j in self.slurm_jobs().values() if j["state"] == "RUNNING") == 5
        self.wait(running, 10, keeper=False)
        open(self.down, "w").close()
        self.assertFalse(self.tick())
        # 구간 끝 재제출은 자기 job이 아직 RUNNING일 때 내므로 6번째가 되어 한도(PENDING 포함 5개)에 막힌다
        blocked = lambda: any(e["ev"] == "resubmit" and not e["ok"] and "MaxSubmit" in e["msg"] for e in self.events())
        self.wait(blocked, 20, keeper=False)
        time.sleep(3)
        os.remove(self.down)   # 사람이 다시 로그인했다
        self.wait(self.all_final, 150, every=1.0)
        log = open(os.path.join(self.tmp, "state", "keeper.log")).read()
        self.assertIn("ssh 실패", log)
        self.assertGreater(log.count("SUBMIT"), 5, "ssh가 돌아온 뒤 keeper가 막혔던 칸을 다시 내야 한다")
        ev = self.events()
        for p, n in [("AnyDexRetarget", "c%d" % i) for i in range(1, 7)] + [("haptic-play", "k1"), ("WrenchPlay", "w1"), ("WrenchPlay", "w2")]:
            self.assertEqual(self.state(p, n)["status"], "done", (p, n))
        print("\n--- keeper.log ---\n" + log)

    def test_orphan_after_job_death(self):
        for i in range(1, 5):
            self.add("AnyDexRetarget", "o%d" % i, 40)
        self.assertTrue(self.tick())
        running = lambda: sum(1 for j in self.slurm_jobs().values() if j["state"] == "RUNNING") == 2
        self.wait(running, 10, keeper=False)
        time.sleep(1)
        # 칸 2의 job을 강제로 죽인다(노드 장애 흉내: 배치와 run 프로세스 모두 SIGKILL) → 그 run들은 고아가 된다
        j2 = [j for j in self.slurm_jobs().values() if j["name"] == "lane2" and j["state"] == "RUNNING"][0]
        subprocess.run(["scancel", j2["id"]], env=self.env)
        time.sleep(0.3)
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    if _alive_with(pid, "LANE_TOKEN=2-%s-" % j2["id"], self.tid):
                        os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
        self.wait(self.all_final, 60)
        ev = self.events()
        self.assertTrue(any(e["ev"] == "requeue" and "orphan" in e["why"] for e in ev), "죽은 job의 run을 되돌려야 한다")
        for i in range(1, 5):
            self.assertEqual(self.state("AnyDexRetarget", "o%d" % i)["status"], "done")


class TestWatchAcrossResumes(unittest.TestCase):
    """12-15 haptic-play: 재개마다 watch 타이머가 6시간으로 초기화돼, 6시간보다 자주 끊기는 run은 감시가 18시간 못 돌았다."""

    def test_first_watch(self):
        import lane_runner as R
        w, h, now = {"every_min": 360}, 3600, 100 * 3600
        self.assertEqual(R.first_watch({"launches": 1, "first_start": now}, w, now), now + 6 * h, "첫 실행은 그대로")
        # 기록 없는 재개(배포 전부터 돌던 run): run 첫 시작에서 6시간이 지났으면 warmup 20분 뒤
        self.assertEqual(R.first_watch({"launches": 4, "first_start": now - 18 * h}, w, now), now + 20 * 60)
        # 마지막 watch 2시간 전 → 남은 4시간 뒤
        self.assertEqual(R.first_watch({"launches": 3, "first_start": now - 30 * h, "last_watch_t": now - 2 * h}, w, now), now + 4 * h)
        # warmup은 every_min을 넘지 않는다(짧은 주기 run)
        self.assertEqual(R.first_watch({"launches": 2, "first_start": now - h}, {"every_min": 5}, now), now + 5 * 60)
        self.assertEqual(R.first_watch({"launches": 2, "first_start": now - h}, w, now), now + 5 * h, "주기가 아직 안 찼으면 그 시각까지")
        self.assertEqual(R.first_watch({"launches": 2, "first_start": now - 10 * h}, dict(w, warmup_min=45), now), now + 45 * 60)


class TestRemoteTimeout(unittest.TestCase):
    def test_remote_limit_and_keeper_backoff(self):
        cfg = {"ssh": ["ssh", "-o", "BatchMode=yes", "hangang"], "root": "/appsdata/dev/lanes",
               "remote_python": "python3", "remote_timeout_s": 240, "keeper_every_s": 120}
        self.assertEqual(L.remote_cmd(cfg, ["tick"])[-1],
                         "timeout -k 10 240 python3 /appsdata/dev/lanes/bin/lanectl.py --here tick")
        with mock.patch.object(C, "sync_config"), mock.patch.object(C.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            self.assertEqual(C.remote(cfg, ["tick"]), "ok")
            self.assertEqual(run.call_args[1]["timeout"], 300)
            run.return_value.returncode = 124
            with self.assertRaises(C.SshDown):
                C.remote(cfg, ["tick"])
        self.assertEqual([C.keeper_delay(cfg, n) for n in range(4)], [120, 240, 480, 600])


if __name__ == "__main__":
    unittest.main()
