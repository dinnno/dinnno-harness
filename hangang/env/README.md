# 한강 공용 Isaac 컨테이너 환경 (W1)

세 프로젝트(AnyDexRetarget·haptic-play·WrenchPlay)가 한강 GH200(aarch64)에서 Isaac Sim 5.1을 쓰려고 같이 쓰는 환경이다.
구조: **공용 SIF 하나**(`nvcr.io/nvidia/isaac-sim:5.1.0`, Ubuntu 24.04·glibc 2.39·Vulkan 로더·nvidia_icd.json 포함) 위에
**프로젝트마다 venv 하나**(isaacsim·isaaclab·torch를 로컬과 같은 고정 버전으로, 오프라인 휠에서). venv의 python은 SIF 안 Isaac의 python 3.11.

| 파일 | 하는 일 |
|---|---|
| `make_reqs.py` | 프로젝트 고정 목록 → `reqs/<proj>.<arch>.txt`(aarch64는 torchvision·torchaudio `+cu128` 떼고 cuacd 뺌) |
| `reqs/haptic-play.freeze.txt` | prime2 `.venv_isaacsim` 실측 목록(12-09) |
| `fetch_wheels.sh <arch>` | 오프라인 휠 묶음을 `wheels/<arch>/`에 받고 `SHA256SUMS`, 패키지별 결과 `logs/fetch_<arch>.tsv` |
| `build_venv.sh <proj> [venv]` | SIF 안에서 venv 생성 → 휠 폴더에서 `--no-index --no-deps` 설치 → editable(AnyDex: FDR·rsl_rl_flashsac / haptic-play: play2perfect·rl_games) |
| `cexec.sh <variant> <venv> <args>` | SIF 안에서 venv python 실행. variant `default`·`norender`·`novulkan`(kit_shim)·`icdbind`(호스트 ICD·libGLX_nvidia 직접 bind). `LANE_*` 변수 전달 |
| `smokes.sh` | 프로젝트별 학습 1스텝 smoke(BOARD §4 ⑦)와 AnyDex USR1 저장 시험. 끝 판정은 산출물, 안 끝나면 프로세스 그룹 SIGKILL |
| `first_hour.sh login|node|submit` | 첫날 점검(OS·glibc·apptainer·GPU·드라이버·Vulkan·physx_probe·smoke), 단계마다 PASS/FAIL·다음 수 |
| `fetch_cc.py --arch <a>` | SIF에 없는 C 컴파일러: Ubuntu 24.04 gcc-13 .deb를 sysroot 폴더(`cc/<arch>/`)에 풂. cexec·build_venv가 `/opt/hgcc`에 bind, `CC=/opt/hgcc/cc` |
| `bin/git` | SIF에 git이 없다. `.git` 없는 사본에서 진짜 git과 같은 답("not a git repository", 128)을 내는 대체물(haptic-play train.py가 부름) |
| `reqs/tools.txt`, `reqs/build.txt` | venv 부트스트랩(pip·setuptools<81·wheel; SIF python에 ensurepip 없음), editable 격리 빌드 백엔드(hatchling·editables) |
| `physx_probe.py`, `kit_shim.py` | AnyDex `docs/notes/hangang/` 사본(kit_shim은 스크립트 경로 실행 추가) |

## 한강 첫날 순서

```bash
# 0) jun/prime2에서 올릴 것: sif/isaac-sim_5.1.0_arm64.sif, wheels/aarch64/, 이 폴더(env/), 프로젝트 코드·데이터
#    (prime2 /home/user/data0/sangjun_noh/hangang_shared/ 아래, sha256은 W1 report)
export HG=/appsdata/$USER SHARED=$HG/shared   # 입력물·출력은 /appsdata(15일 자동 삭제 없음), sbatch 제출만 /scratch에서
bash $SHARED/env/first_hour.sh login                        # 로그인 노드
# 1) venv(로그인 노드에서 가능; GPU 불필요). 프로젝트당 한 번
SIF=$SHARED/sif/isaac-sim_5.1.0_arm64.sif WHEELS=$SHARED/wheels/aarch64 \
  CODE=$HG/AnyDexRetarget/code bash $SHARED/env/build_venv.sh anydex $HG/AnyDexRetarget/venv
SIF=... WHEELS=... CODE=$HG/haptic-play/play2perfect bash $SHARED/env/build_venv.sh haptic-play $HG/haptic-play/venv
# 2) GPU 노드 점검(natStr, --comment 필수, -c/--mem 금지는 스크립트가 지킨다). 먼저 AnyDex만:
cd $HG && PROJECTS=anydex CODE_ANYDEX=$HG/AnyDexRetarget/code bash $SHARED/env/first_hour.sh submit
# 3) haptic-play smoke는 haptic-play 런북 4단계(작업 폴더 = 코드 사본 + runs/v3·v4·v9·v10·assets_v2 링크)가 끝난 뒤.
#    smoke config의 손 config는 smokes.sh가 *_hg.yaml(run 루트 상대 경로)로 바꾼다. <C> = haptic-play freeze 커밋
cd $HG && PROJECTS=haptic-play CODE_HAPTIC_PLAY=$HG/haptic-play/code/<C> HP_RUN_ROOT=$HG/haptic-play/w/kh_hg_rehearsal \
  bash $SHARED/env/first_hour.sh submit
```

## prime2 리허설에서 알게 된 것(12-09)

- SIF는 Ubuntu **24.04**(glibc 2.39)다. 이미지 안에 `/etc/vulkan/icd.d/nvidia_icd.json`과 libvulkan이 있고 gcc·git·ensurepip는 없다.
- **Vulkan은 관문이 아니다.** ICD를 가려 `vkCreateInstance`가 실패해도 GPU PhysX와 세 프로젝트 smoke가 같은 속도로 돈다.
- torch.compile(AnyDex)은 실행 중 C 컴파일러가 필요하다 → `cc/` bind 없으면 첫 step 전에 죽는다(그런데 프로세스는 rc=0으로 끝난다: 끝 판정은 산출물로).
- 학습 직후(평가·`final/` 저장 중) SIGTERM을 받으면 Kit이 carb 단정 대화창("Recursion not allowed … Press ABORT")을 띄우고 입력을 기다린다. 끝은 `final/`로 판정하고, 남으면 SIGKILL만 보낸다.
- venv의 `bin/python`은 컨테이너 안 경로를 가리켜 호스트에서는 깨진 심링크로 보인다(정상). venv 안 `isaacsim/kit/{cache,logs}`에 Kit이 쓴다 → venv는 쓰기 가능한 자리에.

prime2 리허설 기록과 결과는 W1 report(`~/.dinnno/fanout/20261209-1055-wrapper-hangang/hg-env/report.md`).
