"""封存值勤材料、编册、借阅柜与可校证分册。

设计要点（对应用户叙述）：

* 封存时用 Git 工作树隔出旧版：把封存边界前的 ``ledger.jsonl`` 提交进
  ``.seal-repo`` 并检出到独立 worktree；之后主台账继续增长，旧版仍可从
  worktree 原样复看。
* 编册端只接受有实际证据的区间、逐拍启用规则与处理回执，并把**后来合法
  更正**并入页面；每条页面带引用序号与内容哈希，可复核（可校证）。
* 隐去无权见到的邻案、以及责任人在其他班次的记录，但保留一张不隐去的
  “交班身份页”，仍能证实该册对应哪次交班。
* 借阅柜独立管授权人、离线阅览室关门时刻与实际领还；领还历史 append-only，
  发还后仍可查。
* 采用“领取时再查当前获准范围与更正状态后出册”的方案：旧快照不追溯改写，
  但新发放会看到新证据边界；某拍被合法更正或改由邻案负责时，妨碍继续
  发放，但不抹掉已领历史，只让受影响的人另约。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from .core import (
    Desk, DeskError, acks_for, active_enablement, build_state, virtual_time,
)

PAGE_KIND = {
    "identity": "交班身份页",
    "beat": "逐拍证据页",
    "redacted": "隐去说明页",
    "missing": "缺口页",
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _now(d: Desk) -> str:
    st = d.state()
    if st.get("clock"):
        return virtual_time(st["clock"], int(st["clock"]["beat"]))
    return datetime.now().isoformat()


def _at_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _find(items: list[dict[str, Any]], key: str, value: Any) -> dict[str, Any] | None:
    return next((x for x in items if x.get(key) == value), None)


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise DeskError(msg)


# --------------------------------------------------------------------------- #
# Git worktree isolation of the old ledger version
# --------------------------------------------------------------------------- #
def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise DeskError(f"git {' '.join(args)} 失败: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def _ensure_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "watchdesk@local")
        _git(repo, "config", "user.name", "watchdesk")


def _seal_snapshot(d: Desk, seal_id: str, boundary_seq: int,
                   repo_root: str | Path | None) -> dict[str, Any]:
    """Commit current ledger and expose the pinned old version as a worktree."""
    repo = Path(repo_root) if repo_root else d.root / ".seal-repo"
    _ensure_repo(repo)
    (repo / "ledger.jsonl").write_bytes(d.ledger.read_bytes())
    (repo / "SEAL.txt").write_text(
        f"seal_id={seal_id}\nboundary_seq={boundary_seq}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"seal {seal_id} boundary_seq={boundary_seq}")
    commit = _git(repo, "rev-parse", "HEAD")
    tag = f"seal-{seal_id}"
    try:
        _git(repo, "tag", "-f", tag, commit)
    except DeskError:
        pass

    wt = d.root / "seal-worktrees" / seal_id
    if wt.exists():
        # A re-seal of the same id is not allowed, but keep this safe.
        shutil.rmtree(wt, ignore_errors=True)
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "prune")
    _git(repo, "worktree", "add", "-f", str(wt), commit)
    return {"commit": commit, "tag": tag, "worktree_path": str(wt), "repo_path": str(repo)}


def _records_at(worktree_path: str) -> list[dict[str, Any]]:
    path = Path(worktree_path) / "ledger.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


# --------------------------------------------------------------------------- #
# cases
# --------------------------------------------------------------------------- #
def register_case(d: Desk, case_id: str, shift: str, owner: str, *,
                  device: str | None = None, label: str | None = None,
                  beats: list[int] | None = None, by: str | None = None,
                  receipt: str | None = None) -> dict[str, Any]:
    st = d.state()
    if _find(st["cases"], "case_id", case_id):
        raise DeskError(f"案 {case_id} 已登记")
    rec_data = {
        "case_id": case_id, "label": label or case_id, "shift": shift,
        "owner": owner, "device": device, "beats": sorted(int(b) for b in (beats or [])),
        "registered_by": by, "receipt_id": receipt,
    }
    return d.append("case.registered", rec_data)


# --------------------------------------------------------------------------- #
# sealing
# --------------------------------------------------------------------------- #
def create_seal(d: Desk, seal_id: str, *, shift: str, by: str, case_id: str,
                boundary_beat: int | None = None, repo_root: str | Path | None = None,
                at: str | None = None, note: str | None = None,
                receipt: str | None = None) -> dict[str, Any]:
    st = d.state()
    _require(_find(st["cases"], "case_id", case_id) is not None,
             f"案 {case_id} 尚未登记，无法封存")
    _require(_find(st["seals"], "seal_id", seal_id) is None,
             f"封存编号 {seal_id} 已存在")
    records = d.read_records()
    boundary_seq = max([int(r.get("ledger_seq", 0)) for r in records] or [0])
    clock_beat = int(st["clock"]["beat"]) if st.get("clock") else 0
    boundary_beat = int(boundary_beat if boundary_beat is not None else clock_beat)
    snap = _seal_snapshot(d, seal_id, boundary_seq, repo_root)
    seal = {
        "seal_id": seal_id,
        "case_id": case_id,
        "shift": shift,
        "sealed_by": by,
        "sealed_at": at or _now(d),
        "boundary_seq": boundary_seq,
        "boundary_beat": boundary_beat,
        "old_version_commit": snap["commit"],
        "old_version_tag": snap["tag"],
        "worktree_path": snap["worktree_path"],
        "repo_path": snap["repo_path"],
        "note": note,
        "receipt_id": receipt,
    }
    return d.append("seal.created", seal)


# --------------------------------------------------------------------------- #
# corrections
# --------------------------------------------------------------------------- #
CORRECTION_KINDS = {"revise_content", "legitimate", "reassign_case"}


def file_correction(d: Desk, correction_id: str, *, seal_id: str, beat: int,
                    kind: str, by: str, receipt: str,
                    case_id: str | None = None, rule_id: str | None = None,
                    reason: str | None = None, new_body: str | None = None) -> dict[str, Any]:
    st = d.state()
    seal = _find(st["seals"], "seal_id", seal_id)
    _require(seal is not None, f"找不到封存 {seal_id}")
    _require(kind in CORRECTION_KINDS, f"未知更正类型 {kind}")
    _require(_find(st["corrections"], "correction_id", correction_id) is None,
             f"更正编号 {correction_id} 已存在")
    target_case = case_id or seal["case_id"]
    # 归档更正须由持有该案授权的核阅人签署；同一案的责任人亦可签署本册更正。
    case_rec = _find(st["cases"], "case_id", target_case) or {}
    _require(authorized_for_case(st, by, target_case) is not None
             or by == case_rec.get("owner"),
             f"{by} 未获准处理案 {target_case} 的更正")
    foreign = kind == "reassign_case" and target_case != seal["case_id"]
    corr = {
        "correction_id": correction_id,
        "seal_id": seal_id,
        "beat": int(beat),
        "rule_id": rule_id,
        "kind": kind,
        "case_id": target_case,
        "filed_by": by,
        "receipt_id": receipt,
        "reason": reason,
        "new_body": new_body,
        # 外案改派会妨碍继续发放；同案的合法更正只更新页面，不阻碍发放。
        "blocks_issuance": foreign,
        "foreign_case": foreign,
        "filed_at": _now(d),
    }
    return d.append("correction.filed", corr)


def authorized_for_case(st: dict[str, Any], person: str, case_id: str,
                        at: str | None = None) -> dict[str, Any] | None:
    for auth in st["authorizations"]:
        if auth.get("person") != person or auth.get("case_id") != case_id:
            continue
        if at and auth.get("valid_through"):
            if _at_dt(at) > _at_dt(auth["valid_through"]):
                continue
        return auth
    return None


# --------------------------------------------------------------------------- #
# bundle compilation (编册端)
# --------------------------------------------------------------------------- #
def _corrections_for(st: dict[str, Any], seal_id: str, beat: int,
                     rule_id: str | None) -> list[dict[str, Any]]:
    out = []
    for c in st["corrections"]:
        if c.get("seal_id") != seal_id or int(c.get("beat", -1)) != int(beat):
            continue
        if c.get("rule_id") and rule_id and c["rule_id"] != rule_id:
            continue
        out.append(c)
    return out


def _case_for_beat(st: dict[str, Any], seal: dict[str, Any], beat: int) -> str:
    """哪一拍归哪个案：外案改派优先，其后是登记案自带的拍号归属。"""
    for c in _corrections_for(st, seal["seal_id"], beat, None):
        if c.get("kind") == "reassign_case" and c.get("case_id") != seal["case_id"]:
            return c["case_id"]
    for case in st["cases"]:
        if case["case_id"] == seal["case_id"]:
            continue
        if int(beat) in [int(b) for b in case.get("beats") or []]:
            return case["case_id"]
    return seal["case_id"]


def compile_bundle(d: Desk, *, seal_id: str, rule_id: str, from_beat: int,
                   to_beat: int, case_id: str, bundle_id: str | None = None,
                   compiled_by: str | None = None, redact: bool = True,
                   receipt: str | None = None) -> dict[str, Any]:
    st = d.state()
    seal = _find(st["seals"], "seal_id", seal_id)
    _require(seal is not None, f"找不到封存 {seal_id}")
    _require(int(to_beat) >= int(from_beat), "结束拍不能早于开始拍")

    # 当时（封存边界前）与后来（边界后）两套证据。
    at_records = _records_at(seal["worktree_path"])
    at_st = build_state(at_records)
    recs = d.read_records()
    live_st = build_state(recs)

    owner_case = _find(st["cases"], "case_id", seal["case_id"]) or {}
    owner = owner_case.get("owner")

    bundle_id = bundle_id or f"B-{seal_id}-{rule_id}-{from_beat}-{to_beat}"
    _require(_find(st["bundles"], "bundle_id", bundle_id) is None,
             f"分册编号 {bundle_id} 已存在")

    pages: list[dict[str, Any]] = []
    redactions: list[dict[str, Any]] = []
    missing_beats: list[int] = []
    blocked_beats: list[int] = []
    redacted_beats: list[int] = []
    corrected_beats: list[int] = []
    supported: list[int] = []
    foreign_beats: list[int] = []

    def add_page(page: dict[str, Any]) -> None:
        page["page_no"] = len(pages) + 1
        page["content_hash"] = _sha({k: v for k, v in page.items() if k != "content_hash"})
        pages.append(page)

    # 1) 交班身份页：不隐去，证明该册对应哪次交班。
    ident_body = (
        f"案 {seal['case_id']}；班次 {seal['shift']}；封存编号 {seal['seal_id']}；"
        f"封存边界=第{seal['boundary_beat']}拍/台账序号{seal['boundary_seq']}；"
        f"责任人 {owner or '未登记'}；规则 {rule_id} 区间 {from_beat}–{to_beat}。"
    )
    add_page({
        "kind": "identity",
        "page_id": f"P{len(pages)+1:02d}-identity",
        "rule_id": rule_id,
        "beat": None,
        "title": PAGE_KIND["identity"],
        "body": ident_body,
        "class": "at_time_signed",
        "visibility": "visible",
        "citations": {"seal_id": seal_id, "old_version_commit": seal["old_version_commit"],
                      "boundary_seq": seal["boundary_seq"]},
    })

    # 2) 逐拍证据页。
    for beat in range(int(from_beat), int(to_beat) + 1):
        at_have = acks_for(at_st, rule_id, beat)
        later_have = [a for a in acks_for(live_st, rule_id, beat)
                      if int(a.get("ledger_seq") or 0) > int(seal["boundary_seq"])]
        hb_at = [h for h in at_st["heartbeats"] if int(h.get("beat", -1)) == beat]
        en = active_enablement(live_st, rule_id, beat) or active_enablement(at_st, rule_id, beat)
        corrs = _corrections_for(st, seal_id, beat, rule_id)
        foreign = [c for c in corrs if c.get("blocks_issuance")]
        legit = [c for c in corrs if not c.get("blocks_issuance")]
        beat_case = _case_for_beat(st, seal, beat)
        if foreign:
            beat_case = foreign[0].get("case_id") or seal["case_id"]

        neighbor = beat_case != seal["case_id"]
        other_shift = bool(owner) and any(
            a.get("by") == owner and a.get("shift") and a.get("shift") != seal["shift"]
            for a in at_have + later_have)

        version = en.get("version") if en else None
        enablement_receipt = en.get("start_receipt_id") if en else None
        ack_ids = [a.get("receipt_id") for a in at_have] + [a.get("receipt_id") for a in later_have]
        missing = not at_have and not later_have

        citations = {
            "ledger_seqs": [a.get("ledger_seq") for a in at_have + later_have],
            "heartbeat_seqs": [h.get("ledger_seq") for h in hb_at],
            "enablement_receipt": enablement_receipt,
            "processing_receipts": ack_ids,
            "corrections": [c["correction_id"] for c in corrs],
        }

        if missing:
            missing_beats.append(beat)
            cls = "missing"
        elif at_have:
            cls = "later_corrected" if legit else "at_time_signed"
            supported.append(beat)
        else:
            cls = "later_known"
            supported.append(beat)

        if neighbor:
            redacted_beats.append(beat)
            redactions.append({
                "beat": beat, "reason": "邻案拍次，无权就此调阅",
                "subject_case": beat_case,
            })
        elif other_shift:
            redacted_beats.append(beat)
            redactions.append({
                "beat": beat, "reason": "责任人在其他班次的记录，本册无权展开",
                "subject_owner": owner,
            })
        if foreign:
            blocked_beats.append(beat)
            foreign_beats.append(beat)
        if legit:
            corrected_beats.append(beat)

        # 即便缺拍/隐去，也保留一个可编号的页面，才能指出“少交哪一页”。
        visibility = "redacted" if (redact and (neighbor or other_shift)) else "visible"
        title = PAGE_KIND["missing"] if missing else PAGE_KIND["beat"]
        if missing:
            title = PAGE_KIND["missing"]
        if foreign:
            blocked_beats.append(beat)
        if legit:
            corrected_beats.append(beat)

        body = (
            f"第{beat}拍；规则 {rule_id}；版本 {version or '无'}；"
            f"启用回执 {enablement_receipt or '无'}；"
            f"当时处理回执 {', '.join(a.get('receipt_id') or '' for a in at_have) or '无'}；"
            f"后来才到处理回执 {', '.join(a.get('receipt_id') or '' for a in later_have) or '无'}；"
            f"心跳 {len(hb_at)} 条（不替代处理回执）。"
        )
        if missing:
            body += " 本拍无逐拍处理回执，页面缺口。"
        if neighbor:
            body = f"第{beat}拍原属邻案 {beat_case}，本册无权展开。"
        elif other_shift:
            body = f"第{beat}拍含责任人 {owner} 在其他班次的记录，本册无权展开。"
        if foreign:
            body += f" 另有更正 {foreign[0]['correction_id']} 将该拍改由案 {foreign[0]['case_id']} 负责，妨碍继续发放。"
        if legit:
            latest = legit[-1]
            body += f" 已并入合法更正 {latest['correction_id']}"
            if latest.get("new_body"):
                body += f"（{latest['new_body']}）"
            body += "。"

        add_page({
            "kind": "missing" if missing else ("redacted" if visibility == "redacted" else "beat"),
            "page_id": f"P{len(pages)+1:02d}-{rule_id}-{beat}",
            "rule_id": rule_id,
            "beat": beat,
            "title": title,
            "body": body,
            "class": cls,
            "visibility": visibility,
            "missing": missing,
            "blocked": bool(foreign),
            "citations": citations,
        })

    # 隐去说明页（汇总，便于核对隐去范围但不泄露内容）。
    if redactions:
        add_page({
            "kind": "redacted",
            "page_id": f"P{len(pages)+1:02d}-redactions",
            "rule_id": rule_id,
            "beat": None,
            "title": PAGE_KIND["redacted"],
            "body": "隐去范围：" + "；".join(
                f"第{r['beat']}拍（{r['reason']}）" for r in redactions),
            "class": "redaction_notice",
            "visibility": "visible",
            "citations": {"redaction_count": len(redactions)},
        })

    tail_missing = int(to_beat) in missing_beats
    bundle = {
        "bundle_id": bundle_id,
        "seal_id": seal_id,
        "case_id": case_id,
        "rule_id": rule_id,
        "from_beat": int(from_beat),
        "to_beat": int(to_beat),
        "pages": pages,
        "page_count": len(pages),
        "supported_beats": supported,
        "missing_beats": missing_beats,
        "blocked_beats": blocked_beats,
        "redacted_beats": redacted_beats,
        "corrected_beats": corrected_beats,
        "redactions": redactions,
        "tail_missing": tail_missing,
        "compiled_by": compiled_by,
        "compiled_at": _now(d),
        "receipt_id": receipt,
        "catalog_hash": _sha({"pages": [p["content_hash"] for p in pages],
                              "rule_id": rule_id, "seal_id": seal_id,
                              "from_beat": from_beat, "to_beat": to_beat}),
    }
    d.append("bundle.compiled", {"bundle": bundle})
    return bundle


def verify_bundle(d: Desk, bundle_id: str) -> dict[str, Any]:
    st = d.state()
    bundle = _find(st["bundles"], "bundle_id", bundle_id)
    _require(bundle is not None, f"找不到分册 {bundle_id}")
    problems = []
    for page in bundle["pages"]:
        expected = _sha({k: v for k, v in page.items() if k != "content_hash"})
        if expected != page["content_hash"]:
            problems.append({"page_no": page["page_no"], "expected": expected,
                             "stored": page["content_hash"]})
    cat = _sha({"pages": [p["content_hash"] for p in bundle["pages"]],
                "rule_id": bundle["rule_id"], "seal_id": bundle["seal_id"],
                "from_beat": bundle["from_beat"], "to_beat": bundle["to_beat"]})
    if cat != bundle["catalog_hash"]:
        problems.append({"catalog": True, "expected": cat, "stored": bundle["catalog_hash"]})
    return {"bundle_id": bundle_id, "ok": not problems, "problems": problems,
            "page_count": bundle["page_count"]}


# --------------------------------------------------------------------------- #
# 借阅柜：授权人 / 阅览室 / 领还
# --------------------------------------------------------------------------- #
def grant_authorization(d: Desk, person: str, case_id: str, *, scope_from: int | None,
                        scope_to: int | None, role: str, by: str, receipt: str,
                        offline_required: bool = False, valid_through: str | None = None) -> dict[str, Any]:
    st = d.state()
    _require(role in {"sole", "joint"}, "role 只能是 sole（单人核阅）或 joint（会同核阅）")
    _require(_find(st["authorizations"], "receipt_id", receipt) is None,
             f"授权回执 {receipt} 已存在")
    auth = {
        "person": person, "case_id": case_id, "role": role,
        "scope_from": scope_from, "scope_to": scope_to,
        "offline_required": offline_required,
        "valid_through": valid_through,
        "granted_by": by, "receipt_id": receipt,
    }
    return d.append("authorization.granted", auth)


def configure_room(d: Desk, room_id: str, close_time: str, *, by: str,
                   receipt: str) -> dict[str, Any]:
    st = d.state()
    _require(_find(st["rooms"], "room_id", room_id) is None, f"阅览室 {room_id} 已配置")
    _at_dt(close_time)
    room = {"room_id": room_id, "close_time": close_time,
            "configured_by": by, "receipt_id": receipt}
    return d.append("reading_room.configured", room)


def apply_loan(d: Desk, application_id: str, bundle_id: str, applicant: str, *,
               case_id: str | None = None, from_beat: int | None = None,
               to_beat: int | None = None, at: str | None = None,
               destination: str | None = None, verification_desk: str | None = None,
               by: str | None = None, receipt: str | None = None) -> dict[str, Any]:
    st = d.state()
    bundle = _find(st["bundles"], "bundle_id", bundle_id)
    _require(bundle is not None, f"找不到分册 {bundle_id}")
    _require(_find(st["applications"], "application_id", application_id) is None,
             f"申请原编号 {application_id} 已存在")
    lo = int(from_beat if from_beat is not None else bundle["from_beat"])
    hi = int(to_beat if to_beat is not None else bundle["to_beat"])
    _require(lo <= hi, "申请区间不合法")
    _require(lo <= bundle["to_beat"] and hi >= bundle["from_beat"],
             f"申请区间 {lo}–{hi} 超出分册覆盖 {bundle['from_beat']}–{bundle['to_beat']}")
    app = {
        "application_id": application_id,
        "bundle_id": bundle_id,
        "case_id": case_id or bundle["case_id"],
        "applicant": applicant,
        "from_beat": lo, "to_beat": hi,
        "requested_at": at or _now(d),
        "destination": destination,
        "verification_desk": verification_desk,
        "taken_by": by,
        "receipt_id": receipt,
        "status": "applied",
    }
    d.append("loan.applied", {"application": app})
    return app


def _refuse(d: Desk, app: dict[str, Any], code: str, detail: dict[str, Any],
            at: str | None) -> dict[str, Any]:
    refusal = {
        "application_id": app["application_id"],
        "applicant": app["applicant"],
        "code": code,
        "detail": detail,
        "at": at or _now(d),
        "stopped_at": "counter",
    }
    d.append("loan.refused", {"refusal": refusal})
    return {**refusal, "issued": False}


def issue_loan(d: Desk, application_id: str, *, at: str | None = None,
               by: str | None = None, receipt: str | None = None,
               verification_desk: str | None = None) -> dict[str, Any]:
    st = d.state()
    app = _find(st["applications"], "application_id", application_id)
    _require(app is not None, f"找不到申请 {application_id}")
    if app.get("status") != "applied":
        raise DeskError(f"申请 {application_id} 状态为 {app.get('status')}，不能重复发放")
    bundle = _find(st["bundles"], "bundle_id", app["bundle_id"])
    _require(bundle is not None, "分册已不存在")
    at = at or _now(d)
    lo, hi = int(app["from_beat"]), int(app["to_beat"])

    # 1) 授权人核验（“未获准的替班人”在此停在柜台）。
    auth = authorized_for_case(st, app["applicant"], app["case_id"], at)
    if auth is None:
        return _refuse(d, app, "applicant_not_authorized",
                       {"applicant": app["applicant"], "case_id": app["case_id"],
                        "reason": "申请人未获准调阅该案"}, at)

    # 2) 当前获准范围（会同核阅只覆盖后来的更正区间）。
    sf, sxt = auth.get("scope_from"), auth.get("scope_to")
    if sf is not None and lo < int(sf) or sxt is not None and hi > int(sxt):
        return _refuse(d, app, "outside_authorized_scope",
                       {"requested": [lo, hi], "scope": [sf, sxt],
                        "role": auth.get("role"),
                        "reason": "申请区间超出当前获准范围"}, at)

    # 3) 离线阅览室关门与当天要求。
    if auth.get("offline_required"):
        room = None
        for r in st["rooms"]:
            if app.get("destination") == r["room_id"] or r["room_id"] in str(app.get("destination") or ""):
                room = r
                break
        room = room or (_find(st["rooms"], "room_id", app.get("destination")) if app.get("destination") else None)
        room = room or (st["rooms"][0] if st["rooms"] else None)
        if room is None:
            return _refuse(d, app, "offline_room_required",
                           {"reason": "该授权须在离线阅览室核阅，但未配置阅览室"}, at)
        rg = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})")
        m = rg.search(at)
        if not m:
            raise DeskError(f"无法从 {at!r} 解析日期")
        at_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        close = _at_dt(room["close_time"])
        close_date = close.strftime("%Y-%m-%d")
        if at_date != close_date or _at_dt(at) > close:
            return _refuse(d, app, "reading_room_closed",
                           {"at": at, "close_time": room["close_time"],
                            "room": room["room_id"], "reason": "离线阅览室已关门或非当日"}, at)
        app["destination"] = room["room_id"]

    # 4) 核书席不能同时陪两位调阅。
    desk = verification_desk or app.get("verification_desk")
    if desk:
        open_loans = [ln for ln in st["loans"] if ln.get("verification_desk") == desk
                      and not ln.get("returned")]
        if open_loans:
            return _refuse(d, app, "verification_desk_occupied",
                           {"verification_desk": desk,
                            "occupied_by": open_loans[0]["loan_id"],
                            "reason": "核书席不能同时陪两位调阅"}, at)

    # 5) 领取时查当前更正状态：外案改派妨碍继续发放（但不影响已领历史）。
    blocking = []
    for beat in range(lo, hi + 1):
        for c in _corrections_for(st, bundle["seal_id"], beat, bundle["rule_id"]):
            if c.get("blocks_issuance") and c.get("case_id") != app["case_id"]:
                blocking.append({"beat": beat, "correction_id": c["correction_id"],
                                 "assigned_case": c.get("case_id")})
    if blocking:
        return _refuse(d, app, "foreign_case_correction",
                       {"blocking": blocking,
                        "reason": "某拍已合法改由邻案负责；须另约并另行编册"}, at)

    # 6) 完整性：指出“少交哪一页”，尤其区间末拍。
    page_by_beat = {int(p["beat"]): p for p in bundle["pages"] if p.get("beat") is not None}
    missing_pages = []
    for beat in range(lo, hi + 1):
        page = page_by_beat.get(beat)
        if page is None:
            missing_pages.append({"beat": beat, "page_no": None, "reason": "无对应页"})
        elif page.get("missing"):
            missing_pages.append({"beat": beat, "page_no": page["page_no"],
                                  "reason": "缺口页（无逐拍处理回执）"})
        elif page.get("visibility") == "redacted":
            missing_pages.append({"beat": beat, "page_no": page["page_no"],
                                  "reason": "该页已隐去"})
    if missing_pages:
        return _refuse(d, app, "incomplete_bundle",
                       {"missing_pages": missing_pages,
                        "tail_missing": hi in [m["beat"] for m in missing_pages],
                        "reason": "分册缺页，不能交出；请核对少交页"}, at)

    # 7) 发放：记下本次实际交出的页面快照（含内容哈希），供发还后核对。
    pid = f"LO-{app['application_id']}"
    pages_snapshot = [
        {"page_no": page_by_beat[b]["page_no"], "beat": b,
         "content_hash": page_by_beat[b]["content_hash"],
         "class": page_by_beat[b]["class"]}
        for b in range(lo, hi + 1)
    ]
    loan = {
        "loan_id": pid,
        "application_id": app["application_id"],
        "bundle_id": bundle["bundle_id"],
        "case_id": app["case_id"],
        "applicant": app["applicant"],
        "from_beat": lo, "to_beat": hi,
        "route": auth.get("role"),
        "destination": app.get("destination") or "counter",
        "verification_desk": desk,
        "issued_at": at,
        "issued_by": by,
        "receipt_id": receipt,
        "pages": pages_snapshot,
        "returned": False,
    }
    d.append("loan.issued", {"loan": loan})
    app_status = {k: v for k, v in app.items()}
    app_status["status"] = "issued"
    d.append("loan.applied", {"application": app_status})
    return {**loan, "issued": True}


def return_loan(d: Desk, loan_id: str, *, at: str | None = None, by: str | None = None,
                receipt: str | None = None, condition: str | None = None) -> dict[str, Any]:
    st = d.state()
    loan = _find(st["loans"], "loan_id", loan_id)
    _require(loan is not None, f"找不到借阅 {loan_id}")
    _require(not loan.get("returned"), f"借阅 {loan_id} 已发还")
    record = {
        "loan_id": loan_id, "returned_at": at or _now(d), "received_by": by,
        "receipt_id": receipt, "condition": condition or "完好",
    }
    d.append("loan.returned", {"return": record})
    return record


def list_loans(d: Desk) -> list[dict[str, Any]]:
    st = d.state()
    out = []
    for ln in st["loans"]:
        out.append({**ln, "returns": [r for r in st["loan_returns"] if r["loan_id"] == ln["loan_id"]]})
    return out


# --------------------------------------------------------------------------- #
# 晚变更后：哪页真实、谁还须另约
# --------------------------------------------------------------------------- #
def reappointments(d: Desk, seal_id: str | None = None) -> dict[str, Any]:
    """晚变更（改派）后：哪些已领借阅受影响、谁仍须另约。

    已发还的不追溯改写，但保留“当时领的是哪一页”的历史；未还的须另约。
    """
    st = d.state()
    result: list[dict[str, Any]] = []
    for corr in st["corrections"]:
        if seal_id and corr["seal_id"] != seal_id:
            continue
        if not corr.get("blocks_issuance"):
            continue
        for loan in st["loans"]:
            if not (int(loan["from_beat"]) <= int(corr["beat"]) <= int(loan["to_beat"])):
                continue
            result.append({
                "correction_id": corr["correction_id"],
                "beat": corr["beat"],
                "assigned_case": corr.get("case_id"),
                "loan_id": loan["loan_id"],
                "applicant": loan["applicant"],
                "returned": loan.get("returned"),
                "must_reappoint": not loan.get("returned"),
                "page_no": next((p["page_no"] for p in loan["pages"] if p["beat"] == corr["beat"]), None),
                "reason": "该拍已改由邻案负责，须另约重新编册",
            })
    return {"seal_id": seal_id, "affected": result}


def page_truth(d: Desk, bundle_id: str, beat: int) -> dict[str, Any]:
    """核对某页现在“是否真实”，以及晚变更后谁仍持旧快照、谁还须另约。

    真实性以现行更正为准：若该拍已被合法改派给邻案，则本页不再代表本册责任；
    已发还的历史仍可查（不追溯抹除），但在借的须另约。
    """
    st = d.state()
    bundle = _find(st["bundles"], "bundle_id", bundle_id)
    _require(bundle is not None, f"找不到分册 {bundle_id}")
    page = next((p for p in bundle["pages"] if p.get("beat") == int(beat)), None)
    _require(page is not None, f"分册无第 {beat} 拍页面")
    corrs = _corrections_for(st, bundle["seal_id"], int(beat), bundle["rule_id"])
    blocking = [c for c in corrs if c.get("blocks_issuance")]
    legit = [c for c in corrs if c.get("kind") == "revise_content" and not c.get("blocks_issuance")]
    still_true = not blocking
    reassigned_to = blocking[0]["case_id"] if blocking else None

    holders = []
    for loan in st["loans"]:
        if loan["bundle_id"] != bundle_id:
            continue
        snap = next((p for p in loan["pages"] if p["beat"] == int(beat)), None)
        if not snap:
            continue
        # 借出后落地的更正、或改派，都会让旧快照不再等于现行真相。
        stale = bool(blocking) or any(
            c.get("filed_at") and c["filed_at"] > loan.get("issued_at", "") for c in legit)
        holders.append({
            "loan_id": loan["loan_id"], "applicant": loan["applicant"],
            "returned": loan.get("returned"),
            "held_hash": snap["content_hash"],
            "matches_current": snap["content_hash"] == page["content_hash"] and not stale,
            "stale": stale,
            "must_reappoint": stale and not loan.get("returned"),
        })
    return {
        "bundle_id": bundle_id, "beat": int(beat), "page_no": page["page_no"],
        "page_class": page["class"], "still_true": still_true,
        "reassigned_to": reassigned_to,
        "blocking_corrections": [c["correction_id"] for c in blocking],
        "legit_corrections": [c["correction_id"] for c in legit],
        "holders": holders,
    }
