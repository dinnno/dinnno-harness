---
name: data-atlas
description: >
  데이터셋·공개 체크포인트·바디 모델(MANO·SMPL-X 등)이 어느 머신 어느 경로에 있는지 찾고,
  새로 받은 것을 지도(atlas)에 등록하고, 머신별 workspace·데이터·env 위치를 알려 준다.
  사용자가 "데이터 어디 있어", "MANO 어디 있지", "DexYCB 받아둔 거 있나", "체크포인트 지도",
  "workspace 어디야", "prime2에 레포 어디 둬", "이 머신 디스크 얼마나 남았어"라고 하면 반드시 이
  스킬을 쓴다. 사용자가 말하지 않아도 팀장이 데이터셋·공개 체크포인트를 받기 전(이미 있는지 확인)과
  받은 뒤(등록), 그리고 새 프로젝트를 열거나 처음 쓰는 머신에서 작업을 시작할 때 쓴다.
  GPU 현황·예약은 `gpu-status`, 디스크를 비우는 판정은 `disk-triage`다.
---

# data-atlas — 데이터·체크포인트 지도와 머신 지도

여러 프로젝트가 같은 데이터를 머신마다 따로 받는 일이 흔하다(hoi-sam이 받은 MANO를 새 프로젝트가
또 받는 식). 받는 데 몇 시간, 디스크 수백 G가 들고, 라이선스 동의가 필요한 자산은 사람 손까지 간다.
atlas는 "사본 하나 = 한 줄"로 그 머신 안(`~/.dinnno/data/atlas.jsonl`)에 적혀 있고,
`dinnno data`가 ssh로 모아 보여준다.

## 1. 데이터·체크포인트를 받기 전

1. `dinnno data where <이름 일부>`로 찾는다. 이름은 소문자 kebab 정식 이름이다(`dexycb`, `oakink2`,
   `mano-v1.2`, `smplx-v1.1`, `sam2.1-hiera-large`, `vjepa2.1-vitl16` …). 못 찾으면 짧은 부분 문자열
   (`mano`, `sam2`)로 다시 찾는다. ✓는 경로가 지금 있음, ✗는 장부에만 있음이다.
2. **같은 머신에 있으면** 받지 않는다. 프로젝트 안에서 그 경로를 config로 가리키거나 심링크로 쓴다.
   남의 사본을 옮기거나 고치지 않는다. 그 데이터를 쓰기 시작하면 `dinnno data add`를 같은 경로·이름·kind로 다시
   돌려 `--projects <내 프로젝트>`를 더한다(같은 host+path면 갱신된다. 빈 칸은 기존 값이 남고 projects는 합쳐진다).
3. **다른 머신에만 있으면** 둘 중 고른다: 그 머신에서 run을 돌린다(GPU 메모리 기준은 `gpu-status`),
   또는 그 머신에서 복사해 온다(공식 출처에서 다시 받는 것보다 대개 빠르다. 버전이 같은지 확인).
   큰 복사(수백 G)는 디스크 여유를 `dinnno hosts`로 먼저 본다.
4. **어디에도 없으면** 받는다. 라이선스 동의가 필요한 자산(MANO, SMPL-X 등)은 사용자에게 요청한다.

## 2. 받은 뒤 — 등록

받은 머신에서(또는 `--host`로) 등록한다. 크기와 파일 수는 도구가 그 머신에서 직접 잰다.

```bash
dinnno data add --name dexycb --kind dataset --path /abs/path \
  --source "공식 URL 또는 HF repo id" --version "v1 / commit / 날짜" --projects hoi-sam,mano-flex \
  [--license-gate "로그인·동의 필요"] [--evidence "configs/x.yaml:12"] [--note "..."]
```

- kind: `dataset` · `ckpt`(공개 체크포인트, HF 캐시는 repo 단위 한 줄) · `bodymodel`(MANO·SMPL 계열) · `cache`(여러 프로젝트가 같이 쓸 전처리 캐시).
- 넣지 않는 것: 자체 학습 결과·runs. 1GB 미만은 라이선스 게이트 자산만.
- 심링크 경로를 등록하면 `→ 대상`으로 표시되고 합계에서 빠진다.
- 옮기거나 지웠으면: 새 경로로 `add`, 옛 줄은 `dinnno data rm-entry <host> <path>`(장부에서만 지운다. 파일은 안 건드린다).
- 여러 줄을 한 번에 넣을 때(조사 결과 등): `dinnno data import atlas.jsonl`. 줄마다 `host` 필드대로 그 머신 장부에 들어가고, 형식이 틀린 줄이 하나라도 있으면 아무것도 넣지 않고 고칠 줄을 알려 준다.

## 3. 새 프로젝트·처음 쓰는 머신

- `dinnno hosts [머신]` — 머신마다 GPU, 레포를 두는 workspace 루트, 데이터 루트, env 루트, 주의할 점(notes),
  실측 디스크 여유. "(미조사)"면 그 머신에서 `ls`로 확인하고, 알게 된 값은
  하네스의 `config/gpu_hosts.json`에 채운다(하네스 레포 변경이니 커밋은 사용자 확인 뒤).
- `dinnno data ls --project <프로젝트>` — 이 프로젝트가 쓰는 데이터가 어디에 몇 벌 있는지.
- `dinnno data ls --host <머신>` / `--kind ckpt` — 그 머신에 무엇이 있는지.

## 4. 점검

`dinnno data check [--host H]`가 모든 항목을 다시 재서 사라진 경로와 크기·파일 수가 바뀐 항목을 보여준다
(큰 데이터는 오래 걸린다. 낮은 우선순위로 돈다). 결과를 사용자에게 보고하고, 고칠 것은 위 2절 방법으로 고친다.
atlas는 위치 장부일 뿐이다. 무엇을 지울지는 `disk-triage`가 판정한다.
