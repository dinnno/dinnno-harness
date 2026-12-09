"""hangang 첫 한 시간 3단계: Isaac Sim이 headless로 뜨고 PhysX가 GPU에서 도는지 FDR 없이 본다(1~2분).

큐브 64개(env 64개 흉내)를 GPU PhysX로 떨어뜨려 2초 뒤 높이와 step 속도, GPU 메모리를 출력한다.
kit_shim과 함께 렌더러 끔 분기를 시험할 수 있다:
  python docs/notes/hangang/physx_probe.py                       # 기본 headless kit
  python docs/notes/hangang/kit_shim.py --variant novulkan -- -m physx_probe   (PYTHONPATH=docs/notes/hangang)
판정: PASS = 큐브가 바닥(z≈0.05)에 닿고 sim device가 cuda이고 NaN 없음.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("OMNI_KIT_ACCEPT_EULA", "1")
from isaaclab.app import AppLauncher  # noqa: E402

t0 = time.time()
app = AppLauncher({"headless": True}).app
boot_s = time.time() - t0

import torch  # noqa: E402

import isaaclab.sim as sim_utils  # noqa: E402
import isaacsim.core.utils.prims as prim_utils  # noqa: E402
from isaaclab.assets import RigidObject, RigidObjectCfg  # noqa: E402

sim = sim_utils.SimulationContext(sim_utils.SimulationCfg(dt=1 / 120, device="cuda:0"))
sim_utils.GroundPlaneCfg().func("/World/ground", sim_utils.GroundPlaneCfg())
n = 64
for i in range(n):
    prim_utils.create_prim(f"/World/env_{i}", "Xform", translation=(2.0 * (i % 8), 2.0 * (i // 8), 0.0))
cube = RigidObject(RigidObjectCfg(
    prim_path="/World/env_.*/cube",
    spawn=sim_utils.CuboidCfg(size=(0.1, 0.1, 0.1), rigid_props=sim_utils.RigidBodyPropertiesCfg(),
                              mass_props=sim_utils.MassPropertiesCfg(mass=0.2),
                              collision_props=sim_utils.CollisionPropertiesCfg()),
    init_state=RigidObjectCfg.InitialStateCfg(pos=(0.0, 0.0, 1.0)),
))
sim.reset()
steps = 240
t1 = time.time()
for _ in range(steps):
    sim.step(render=False)
    cube.update(sim.get_physics_dt())
torch.cuda.synchronize()
step_s = (time.time() - t1) / steps
z = cube.data.root_pos_w[:, 2]
ok = bool(torch.isfinite(z).all()) and float(z.max()) < 0.08 and float(z.min()) > 0.02 and str(z.device).startswith("cuda")
print(f"[physx_probe] boot {boot_s:.1f}s, {1e3 * step_s:.2f} ms/step, device {z.device}, "
      f"z min/max {float(z.min()):.3f}/{float(z.max()):.3f}, gpu peak {torch.cuda.max_memory_allocated() / 2**30:.2f} GiB "
      f"(torch only), {'PASS' if ok else 'FAIL'}", flush=True)
os._exit(0 if ok else 1)  # simulation_app.close() segfaults on isaacsim 5.1 (FDR README)
