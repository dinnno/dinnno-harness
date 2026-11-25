#!/usr/bin/env python3
"""close-pane helper: the project's main lead closes finished panes in the project's herdr workspace.

  pane_scan.py lead  [--project NAME]       # pane id of a project's main lead
  pane_scan.py scan  [--project NAME] [--stale-hours 24] [--answered-hours 3] [--json]
  pane_scan.py close PANE_ID [PANE_ID ...] [--reason TEXT]

Main lead = the project's workspace (label = project name), its first tab, the leftmost pane.
Only the main lead scans and closes; any other session gets a one-line refusal.
scan lists every other pane of the main lead's workspace. A fanout pane (fo-<FO> tab of the
project) is matched to its member via <member>/pane_id and judged from the ledger row and liveness.
Any other pane is another lead (kind=lead) and is always `judge` unless working/blocked/running a
non-agent process: the main lead reads it and decides. close re-checks safety right before closing
(main lead, self, working, blocked, a non-agent foreground process are refused), closes a whole tab
when every pane in it is being closed, and records the agent session id for --resume (fanout:
<member>/pane_closed, lead: ~/.dinnno/closed_panes.log).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

FO_ROOT = Path.home() / ".dinnno" / "fanout"
LEAD_LOG = Path.home() / ".dinnno" / "closed_panes.log"
AGENT_PROCS = {"claude", "codex", "grok", "node"}
SHELL_PROCS = {"bash", "zsh", "fish", "sh", "dash"}


def herdr(*args):
    out = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        raise RuntimeError(f"herdr {' '.join(args)}: {out.stderr.strip() or out.stdout.strip()}")
    return json.loads(out.stdout)["result"] if out.stdout.strip().startswith("{") else {}


def project_name():
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    return Path(top or os.getcwd()).name


def self_pane():
    try:
        return herdr("pane", "current")["pane"]["pane_id"]
    except Exception:
        return None


def workspace_of(project, panes, workspaces):
    """workspace id of a project: its label, else the workspace whose panes sit in the project dir."""
    for w in workspaces:
        if w["label"] == project:
            return w["workspace_id"]
    for p in panes:
        if Path(p.get("cwd") or "/").name == project:
            return p["workspace_id"]
    return None


def main_lead(ws_id, panes, tabs):
    """leftmost pane of the workspace's first tab (smallest tab number), or None."""
    ws_tabs = [t for t in tabs.values() if t["workspace_id"] == ws_id]
    if not ws_tabs:
        return None
    first = min(ws_tabs, key=lambda t: t["number"])
    in_first = [p["pane_id"] for p in panes if p["tab_id"] == first["tab_id"]]
    if not in_first:
        return None
    rects = herdr("pane", "layout", "--pane", in_first[0])["layout"]["panes"]
    return min(rects, key=lambda r: (r["rect"]["x"], r["rect"]["y"]))["pane_id"]


def gate():
    """(me, my workspace, panes, tabs) if this session is its workspace's main lead, else exit with a note."""
    panes = herdr("pane", "list")["panes"]
    tabs = {t["tab_id"]: t for t in herdr("tab", "list")["tabs"]}
    me = self_pane()
    ws = next((p["workspace_id"] for p in panes if p["pane_id"] == me), None)
    lead = main_lead(ws, panes, tabs) if ws else None
    if me is None or me != lead:
        print(f"이 세션({me})은 메인 팀장이 아니다(메인: {lead}). close-pane은 메인 팀장만 돌린다.")
        sys.exit(0)
    return me, ws, panes, tabs


def fg_procs(pane_id):
    try:
        info = herdr("pane", "process-info", "--pane", pane_id)["process_info"]
        return [p.get("name", "") for p in info.get("foreground_processes", [])]
    except Exception:
        return []


def ledger_state(fo_dir):
    """member -> (통합 states list, any '유지' note)."""
    res = {}
    led = fo_dir / "ledger.md"
    if not led.exists():
        return res
    for line in led.read_text(errors="replace").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 6 or cells[0] in ("이름", "") or set(cells[0]) <= set("-: "):
            continue
        name = cells[0].split()[0]
        st = cells[-1]
        states, keep = res.get(name, ([], False))
        res[name] = (states + [st], keep or "유지" in st)
    return res


def fo_project_ok(fo_name, project):
    return project is None or re.match(rf"^\d{{8}}-\d{{4}}-{re.escape(project)}(-|$)", fo_name) is not None


def resolve(pane, tabs, project):
    """(fo_dir, member_dir|None) for a pane, or (None, None) if it is not this project's fanout pane.

    The tab label decides: herdr reuses pane and tab ids after a server restart, so a bare id match
    can point at an unrelated old fanout. A pane counts only if it sits in a tab labelled fo-<FO>
    (fanout §3, since 2026-10-30). Its member is the latest FO of the project, not older than the
    tab's FO, whose <member>/pane_id names this pane (a pane re-briefed by a later fanout).
    """
    label = tabs.get(pane["tab_id"], {}).get("label") or ""
    if not label.startswith("fo-") or not (FO_ROOT / label[3:]).is_dir() or not fo_project_ok(label[3:], project):
        return None, None
    tab_fo = FO_ROOT / label[3:]
    for fo_dir in sorted(FO_ROOT.glob("*/"), reverse=True):
        if fo_dir.name < tab_fo.name or not fo_project_ok(fo_dir.name, project):
            continue
        for pid_file in fo_dir.glob("*/pane_id"):
            if pid_file.read_text().strip() == pane["pane_id"]:
                return fo_dir, pid_file.parent
    return tab_fo, None


def dir_mtime(d):
    return max((f.stat().st_mtime for f in d.rglob("*") if f.is_file()), default=0) if d else 0


def scan(project, stale_hours, answered_hours=3):
    me, ws, panes, tabs = gate()
    now = time.time()
    rows = []
    for p in panes:
        pid, tid = p["pane_id"], p["tab_id"]
        if p["workspace_id"] != ws or pid == me:
            continue  # other projects are their main lead's business
        label = tabs.get(tid, {}).get("label") or ""
        status = p.get("agent_status") or "unknown"
        sess = (p.get("agent_session") or {}).get("value")
        procs = fg_procs(pid)
        foreign = [n for n in procs if n not in AGENT_PROCS | SHELL_PROCS]
        fo_dir, mdir = resolve(p, tabs, project)
        if fo_dir is None:
            # another lead (or a bare shell, or a fo- tab whose fanout record is gone or pre-naming):
            # the main lead reads it and decides
            kind = "orphan" if label.startswith("fo-") else "lead"
            if status in ("working", "blocked"):
                verdict, why = "keep", f"agent {status}"
            elif foreign:
                verdict, why = "keep", f"프로세스 실행 중: {', '.join(foreign)}"
            elif kind == "orphan":
                verdict, why = "judge", "fo- tab인데 fanout 기록과 안 맞음(옛 형식·디렉토리 없음)"
            else:
                verdict, why = "judge", f"팀장 pane, agent {status}" if p.get("agent") else "agent 없는 shell"
            rows.append(dict(kind=kind, pane=pid, tab=tid, tab_label=label, fo=None, member=None, status=status,
                             fg=procs, idle_h=None, ledger=[], session=sess, verdict=verdict, why=why))
            continue
        member = mdir.name if mdir else None
        # brief/report files, not the agent transcript: herdr restarts resume every agent and touch it
        last = dir_mtime(mdir or fo_dir)
        idle_h = (now - last) / 3600 if last else None
        states, keep_note = ledger_state(fo_dir).get(member, ([], False)) if member else ([], False)
        waiting = (not states) or any(s.startswith("대기") or s == "" for s in states)
        closed_note = bool(mdir and (mdir / "pane_closed").exists())
        # the answer to the latest brief is in: what is left is the lead's check, which reads files
        newest = lambda pat: max((f.stat().st_mtime for f in mdir.glob(pat)), default=0) if mdir else 0
        answered = newest("report*.md") >= newest("brief*.md") > 0

        if status in ("working", "blocked"):
            verdict, why = "keep", f"agent {status}"
        elif foreign:
            verdict, why = "keep", f"프로세스 실행 중: {', '.join(foreign)}"
        elif closed_note:
            verdict, why = "close", "pane_closed 표시가 이미 있음"
        elif keep_note:
            verdict, why = "judge", "ledger 통합 칸에 '유지' 메모"
        elif member and not waiting:
            verdict, why = "close", f"통합 끝({states[-1][:20]})"
        elif idle_h is not None and idle_h >= stale_hours:
            verdict, why = "close", f"대기/미기록인데 {idle_h:.0f}h 손 안 댐"
        elif answered and idle_h is not None and idle_h >= answered_hours:
            verdict, why = "close", f"마지막 brief의 report 들어옴, {idle_h:.0f}h 손 안 댐(대조는 파일로)"
        else:
            verdict, why = "judge", f"대기/미기록, 마지막 활동 {idle_h:.1f}h 전" if idle_h is not None else "대기/미기록, 활동 시각 모름"
        rows.append(dict(kind="fanout", pane=pid, tab=tid, tab_label=label, fo=fo_dir.name, member=member, status=status,
                         fg=procs, idle_h=None if idle_h is None else round(idle_h, 1), ledger=states,
                         session=sess, verdict=verdict, why=why))
    return rows


def close(pane_ids, reason, project):
    me, ws, plist, tabs = gate()
    panes = {p["pane_id"]: p for p in plist}
    ok, refused = [], []
    for pid in pane_ids:
        p = panes.get(pid)
        if p is None:
            refused.append((pid, "이미 없음"))
            continue
        foreign = [n for n in fg_procs(pid) if n not in AGENT_PROCS | SHELL_PROCS]
        if pid == me:
            refused.append((pid, "이 세션의 pane"))
        elif p["workspace_id"] != ws:
            refused.append((pid, "다른 프로젝트 workspace의 pane(그 프로젝트 메인 팀장 몫)"))
        elif p.get("agent_status") in ("working", "blocked"):
            refused.append((pid, f"agent {p['agent_status']}"))
        elif foreign:
            refused.append((pid, f"프로세스 실행 중: {', '.join(foreign)}"))
        else:
            ok.append(p)
    # mark fanout members before closing so the note survives even if a close call fails midway
    stamp = time.strftime("%Y-%m-%d %H:%M")
    for p in ok:
        fo_dir, d = resolve(p, tabs, project)
        sess = (p.get("agent_session") or {}).get("value") or ""
        line = f"{stamp} close-pane: {reason} | pane {p['pane_id']} session {sess}\n"
        if d:
            with open(d / "pane_closed", "a") as f:
                f.write(line)
        elif fo_dir is None:  # another lead: its session id goes to a shared log for claude --resume
            with open(LEAD_LOG, "a") as f:
                f.write(f"{project} {line}")
    by_tab = {}
    for p in ok:
        by_tab.setdefault(p["tab_id"], []).append(p["pane_id"])
    done = []
    for tid, ids in by_tab.items():
        whole = tabs.get(tid, {}).get("pane_count") == len(ids)
        try:
            if whole:
                herdr("tab", "close", tid)
                done += [(i, f"tab {tid} 통째로") for i in ids]
            else:
                for i in ids:
                    herdr("pane", "close", i)
                    done.append((i, "pane"))
        except RuntimeError as e:
            refused += [(i, str(e)) for i in ids if i not in {d[0] for d in done}]
    for i, how in done:
        print(f"closed  {i}  ({how})")
    for i, why in refused:
        print(f"kept    {i}  ({why})")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--project", default=None)
    s.add_argument("--stale-hours", type=float, default=24)
    s.add_argument("--answered-hours", type=float, default=3)
    s.add_argument("--json", action="store_true")
    c = sub.add_parser("close")
    c.add_argument("panes", nargs="+")
    c.add_argument("--reason", default="통합 끝")
    c.add_argument("--project", default=None)
    l = sub.add_parser("lead")
    l.add_argument("--project", default=None)
    a = ap.parse_args()
    if not os.environ.get("HERDR_ENV"):
        print("herdr 밖이다(HERDR_ENV 없음). 닫을 pane이 없다.")
        return 0
    project = a.project or project_name()
    if a.cmd == "lead":
        panes = herdr("pane", "list")["panes"]
        tabs = {t["tab_id"]: t for t in herdr("tab", "list")["tabs"]}
        ws = workspace_of(project, panes, herdr("workspace", "list")["workspaces"])
        lead = main_lead(ws, panes, tabs) if ws else None
        if lead is None:
            print(f"{project}: herdr workspace 없음", file=sys.stderr)
            return 1
        print(lead)
        return 0
    if a.cmd == "close":
        return close(a.panes, a.reason, project)
    rows = scan(project, a.stale_hours, a.answered_hours)
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        print(f"{project}: 메인 팀장 말고 열린 pane 없음")
        return 0
    print(f"{project}: 메인 팀장 말고 열린 pane {len(rows)}개")
    for r in rows:
        who = f"{r['fo']}/{r['member'] or '?'}" if r["kind"] == "fanout" else (f"[팀장] tab {r['tab_label']}" if r["kind"] == "lead" else f"[fo?] tab {r['tab_label']}")
        print(f"{r['verdict']:<6} {r['pane']:<7} {r['status']:<8} {who:<55} {r['why']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
