from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from .core import Desk, DeskError, compute_coverage, processed_progress
from .handoff import (
    audit_pairs, dispatch_alert, execute_handoff, plan_handoff,
    revoke_delivery_signoff, sign_delivery, signout_coverage,
)
from .operations import (
    acknowledge, enable_rule, heartbeat, init_desk, load_events,
    register_rule_file, stop_rule, tick,
)
from .reporting import dumps, render_coverage
from . import sealed as sealed_mod


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="watchdesk", description="监测覆盖交班台：用证据而不是绿灯判断守住的区间")
    p.add_argument("--state", default=os.environ.get("WATCHDESK_STATE", ".watchdesk"), help="台账目录")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="初始化本地虚拟时钟和台账")
    s.add_argument("--start", default="2026-11-26T12:00:00+08:00")
    s.add_argument("--beat-seconds", type=int, default=60)
    s.add_argument("--force", action="store_true")

    s = sub.add_parser("tick", help="推进虚拟时钟拍号")
    s.add_argument("--beats", type=int, default=1)

    s = sub.add_parser("register", help="登记规则文件及 SHA256")
    s.add_argument("file")
    s.add_argument("--version")

    sub.add_parser("rules", help="查询已登记/启用的规则版本和启停回执")

    s = sub.add_parser("enable", help="规则启用回执")
    s.add_argument("rule_id")
    s.add_argument("--version", required=True)
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--from-beat", type=int, required=True)
    s.add_argument("--desk")
    s.add_argument("--shift")

    s = sub.add_parser("stop", help="规则停止回执")
    s.add_argument("rule_id")
    s.add_argument("--through-beat", type=int, required=True)
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--version")

    s = sub.add_parser("heartbeat", aliases=["hb"], help="登记心跳；心跳不能替代处理回执")
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--beat", type=int, required=True)
    s.add_argument("--desk")
    s.add_argument("--shift")

    s = sub.add_parser("load", help="装载 JSON/JSONL 事件小段；设备只允许三类事件")
    s.add_argument("file")

    s = sub.add_parser("ack", help="登记逐拍实际处理回执，并驱动规则上下文")
    s.add_argument("--seq", type=int)
    s.add_argument("--beat", type=int)
    s.add_argument("--through-seq", type=int)
    s.add_argument("--rule", action="append", dest="rule_ids")
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--shift")
    s.add_argument("--desk")
    s.add_argument("--note")

    s = sub.add_parser("plan", help="生成交班/携带计划")
    s.add_argument("--at-beat", type=int, required=True)
    s.add_argument("--slots", type=int, default=1)
    s.add_argument("--by", required=True)
    s.add_argument("--from-shift")
    s.add_argument("--from-desk")
    s.add_argument("--to-shift")
    s.add_argument("--to-desk")
    s.add_argument("--to-owner")
    s.add_argument("--emergency", action="store_true")
    s.add_argument("--policy", choices=["risk-first", "coverage-first"], default="risk-first")
    s.add_argument("--select", action="append", default=[])

    s = sub.add_parser("execute", help="执行一次交班携带；未携带上下文自动断链并签出已守前缀")
    s.add_argument("--plan", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--by", required=True)
    s.add_argument("--at-beat", type=int)
    s.add_argument("--carry", action="append", default=[])
    s.add_argument("--to-owner")
    s.add_argument("--to-desk")
    s.add_argument("--to-shift")
    s.add_argument("--no-auto-sign", action="store_true")

    s = sub.add_parser("signout", help="按证据签出合法覆盖区间；缺口拍生成回单")
    s.add_argument("rule_id")
    s.add_argument("--from-beat", type=int, required=True)
    s.add_argument("--to-beat", type=int, required=True)
    s.add_argument("--shift", required=True)
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--desk")
    s.add_argument("--full-only", action="store_true")

    s = sub.add_parser("coverage", help="查询逐拍覆盖证据")
    s.add_argument("rule_id", nargs="?")
    s.add_argument("--from-beat", type=int, default=1)
    s.add_argument("--to-beat", type=int, default=3)

    s = sub.add_parser("progress", help="从 append-only ledger 重放/还原处理进度")
    s = sub.add_parser("rebuild", help="重放 ledger 并输出还原后的处理进度")

    s = sub.add_parser("contexts", help="查询未结上下文和携带责任")

    s = sub.add_parser("audit", help="事后核对原始事件对；不补造现场提醒")
    s.add_argument("--rule", default="pair2")
    s.add_argument("--no-save", action="store_true")

    s = sub.add_parser("dispatch", help="记录提醒消息已派发")
    s.add_argument("alert_id")
    s.add_argument("--channel", default="sms-and-board")
    s.add_argument("--by", required=True)
    s.add_argument("--message-id")
    s.add_argument("--beat", type=int)

    s = sub.add_parser("deliver", help="消息接收组正式签收提醒")
    s.add_argument("alert_id")
    s.add_argument("--group", required=True)
    s.add_argument("--received-by", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--channel", default="duty-board")
    s.add_argument("--beat", type=int)

    s = sub.add_parser("revoke-delivery", help="只撤掉接收组的正式签收；命中记录保留")
    s.add_argument("signoff_id")
    s.add_argument("--by", required=True)
    s.add_argument("--reason", required=True)
    s.add_argument("--receipt", required=True)
    s.add_argument("--beat", type=int)

    sub.add_parser("report", help="输出完整中文交班报告")

    s = sub.add_parser("scenario", help="运行内置教学/验收场景")
    s.add_argument("name", choices=[
        "emergency-matrix", "success", "missing-middle", "revoke-delivery",
        "version-switch", "sealed-ledger", "sealed-missing-tail", "all"])
    s.add_argument("--root", default="/tmp/watchdesk-scenarios")

    # ---- 封存 / 编册 / 借阅柜 ----
    s = sub.add_parser("register-case", help="登记案与交班身份（班次/责任人）")
    s.add_argument("case_id")
    s.add_argument("--shift", required=True)
    s.add_argument("--owner", required=True)
    s.add_argument("--device")
    s.add_argument("--label")
    s.add_argument("--beat", action="append", type=int, default=[], dest="beats",
                   help="该案名下先占的拍号（用于区分邻案）")
    s.add_argument("--by")
    s.add_argument("--receipt")

    s = sub.add_parser("seal", help="封存值勤材料：用 Git 工作树隔出旧版")
    s.add_argument("seal_id")
    s.add_argument("--shift", required=True)
    s.add_argument("--case", required=True, dest="case_id")
    s.add_argument("--by", required=True)
    s.add_argument("--boundary-beat", type=int)
    s.add_argument("--repo")
    s.add_argument("--at")
    s.add_argument("--note")
    s.add_argument("--receipt")

    s = sub.add_parser("correct", help="登记对封存材料的合法更正/改派")
    s.add_argument("correction_id")
    s.add_argument("--seal", required=True, dest="seal_id")
    s.add_argument("--beat", type=int, required=True)
    s.add_argument("--kind", required=True,
                   choices=["revise_content", "reassign_case"])
    s.add_argument("--case", dest="case_id")
    s.add_argument("--rule")
    s.add_argument("--reason")
    s.add_argument("--new-body")
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)

    s = sub.add_parser("compile", help="编册端：按实际区间/证据规则/合法更正生成可校证分册")
    s.add_argument("seal_id")
    s.add_argument("--rule", required=True)
    s.add_argument("--from-beat", type=int, required=True)
    s.add_argument("--to-beat", type=int, required=True)
    s.add_argument("--case", dest="case_id")
    s.add_argument("--bundle")
    s.add_argument("--by")
    s.add_argument("--receipt")

    s = sub.add_parser("bundle", help="查看分册页面、隐去范围与缺口")
    s.add_argument("bundle_id")
    s.add_argument("--json-output", action="store_true")

    sub.add_parser("verify-bundle", help="按内容哈希校验分册与目录未被篡改").add_argument("bundle_id")

    s = sub.add_parser("authorize", help="借阅柜：登记与案相关的授权人及获准范围")
    s.add_argument("person")
    s.add_argument("--case", required=True, dest="case_id")
    s.add_argument("--role", required=True, choices=["sole", "joint"])
    s.add_argument("--from-beat", type=int)
    s.add_argument("--to-beat", type=int)
    s.add_argument("--offline", action="store_true")
    s.add_argument("--valid-through")
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)

    s = sub.add_parser("room", help="借阅柜：配置离线阅览室关门时刻")
    s.add_argument("room_id")
    s.add_argument("--close", required=True, dest="close_time")
    s.add_argument("--by", required=True)
    s.add_argument("--receipt", required=True)

    s = sub.add_parser("apply", help="提交调阅申请（原编号）")
    s.add_argument("application_id")
    s.add_argument("bundle_id")
    s.add_argument("--applicant", required=True)
    s.add_argument("--case", dest="case_id")
    s.add_argument("--from-beat", type=int)
    s.add_argument("--to-beat", type=int)
    s.add_argument("--at")
    s.add_argument("--destination")
    s.add_argument("--verification-desk")
    s.add_argument("--by")
    s.add_argument("--receipt")

    s = sub.add_parser("issue", help="柜台发放：查当前获准范围与更正状态后出册")
    s.add_argument("application_id")
    s.add_argument("--at")
    s.add_argument("--by")
    s.add_argument("--receipt")
    s.add_argument("--verification-desk")

    s = sub.add_parser("give-back", help="柜台实际发还；发还历史可查")
    s.add_argument("loan_id")
    s.add_argument("--at")
    s.add_argument("--by")
    s.add_argument("--receipt")
    s.add_argument("--condition")

    sub.add_parser("loans", help="查看领还历史与当前在借")

    s = sub.add_parser("page-truth", help="核对某页是否真实，及其被谁按旧快照领过")
    s.add_argument("bundle_id")
    s.add_argument("--beat", type=int, required=True)

    s = sub.add_parser("reappointments", help="晚变更后谁还须另约")
    s.add_argument("--seal", dest="seal_id")

    return p


def _print(obj: Any, as_json: bool, text: str | None = None) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))
    elif text is not None:
        print(text)
    else:
        print(dumps(obj, False))


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "scenario":
            from .scenarios import run_scenario
            result = run_scenario(args.name, Path(args.root))
            print(result)
            return 0

        desk = Desk(args.state)
        if args.cmd == "init":
            rec = init_desk(args.state, args.start, args.beat_seconds, args.force)
            _print(rec, args.json, f"已初始化值班台：{args.state}；虚拟起点 {args.start}")
            return 0

        if not desk.ledger.exists():
            raise DeskError("值班台尚未初始化，请先运行 init")

        if args.cmd == "tick":
            rec = tick(desk, args.beats)
            _print(rec, args.json, f"虚拟时钟推进到第 {rec['beat']} 拍：{rec['ts']}")
        elif args.cmd == "rules":
            st = desk.state()
            if args.json:
                print(json.dumps({"files": st["rule_files"], "versions": list(st["rule_versions"].values()),
                                  "enablements": st["enablements"]}, ensure_ascii=False, indent=2))
            else:
                for f in st["rule_files"]:
                    print(f"文件 {f['file_id']} 版本 {f['version']} SHA256={f['sha256'][:16]}…")
                for en in st["enablements"]:
                    state = f"至第{en['through_beat']}拍停止({en.get('stop_receipt_id')})" if en.get("through_beat") else "未收停止回执"
                    print(f"启用 {en['rule_id']}@{en['version']} 第{en['from_beat']}拍起，启用回执={en['start_receipt_id']}，{state}")
        elif args.cmd == "register":
            rec = register_rule_file(desk, args.file, args.version)
            _print(rec, args.json, f"已登记规则文件 {rec['data']['file_id']} 版本 {rec['data']['version']}，SHA256={rec['data']['sha256'][:12]}…")
        elif args.cmd == "enable":
            rec = enable_rule(desk, args.rule_id, args.version, args.by, args.receipt,
                              args.from_beat, args.desk, args.shift)
            _print(rec, args.json, f"启用回执 {args.receipt}：{args.rule_id}@{args.version} 从第 {args.from_beat} 拍生效")
        elif args.cmd == "stop":
            rec = stop_rule(desk, args.rule_id, args.through_beat, args.by, args.receipt, args.version)
            _print(rec, args.json, f"停止回执 {args.receipt}：{args.rule_id} 值守至第 {args.through_beat} 拍")
        elif args.cmd in {"heartbeat", "hb"}:
            rec = heartbeat(desk, args.by, args.receipt, args.beat, args.desk, args.shift)
            _print(rec, args.json, f"心跳 {args.receipt} 已登记（第 {args.beat} 拍）；它只是存活证据，不证明处理进度")
        elif args.cmd == "load":
            events = load_events(desk, args.file)
            _print(events, args.json, "装载事件：" + "；".join(f"seq{e['seq']}/拍{e['beat']}/{e['label']}" for e in events))
        elif args.cmd == "ack":
            result = acknowledge(desk, by=args.by, receipt_id=args.receipt, beat=args.beat,
                                 seq=args.seq, through_seq=args.through_seq, rule_ids=args.rule_ids,
                                 shift=args.shift, desk_name=args.desk, note=args.note)
            bits = [f"{x['rule_id']}->{x['status']}" + (f"/{x['alert_id']}" if x.get('alert_id') else "") for x in result["results"]]
            _print(result, args.json, f"处理回执 {args.receipt} 已登记：" + "，".join(bits))
        elif args.cmd == "plan":
            plan = plan_handoff(desk, at_beat=args.at_beat, slots=args.slots, by=args.by,
                                from_shift=args.from_shift, from_desk=args.from_desk,
                                to_shift=args.to_shift, to_desk=args.to_desk, to_owner=args.to_owner,
                                emergency=args.emergency, policy=args.policy, select=args.select)
            _print(plan, args.json, f"{plan['id']}: {plan['headline']}")
        elif args.cmd == "execute":
            exe = execute_handoff(desk, plan_id=args.plan, receipt_id=args.receipt, by=args.by,
                                  at_beat=args.at_beat, carry=args.carry or None, to_owner=args.to_owner,
                                  to_desk=args.to_desk, to_shift=args.to_shift,
                                  auto_sign_prefix=not args.no_auto_sign)
            _print(exe, args.json, f"{exe['id']}: 携带 {exe['carried_context_ids']}；未携带 {exe['uncarried_context_ids']}")
        elif args.cmd == "signout":
            result = signout_coverage(desk, rule_id=args.rule_id, start_beat=args.from_beat,
                                       end_beat=args.to_beat, shift=args.shift, by=args.by,
                                       receipt_id=args.receipt, desk_name=args.desk,
                                       allow_partial=not args.full_only)
            text = f"签出 {result['certificate_ids']}；合法区间 {result['intervals']}；缺口回单 {result['gap_ids']}"
            _print(result, args.json, text)
            if result["gap_beats"] and args.full_only:
                return 2
        elif args.cmd == "coverage":
            st = desk.state()
            if args.rule_id:
                cov = compute_coverage(st, args.rule_id, args.from_beat, args.to_beat)
                _print(cov, args.json, render_coverage(cov))
            else:
                result = {rid: compute_coverage(st, rid, args.from_beat, args.to_beat)
                          for rid in sorted(st["rule_versions"] and {e["rule_id"] for e in st["enablements"]})}
                if args.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    print("\n\n".join(render_coverage(c) for c in result.values()))
        elif args.cmd in {"progress", "rebuild"}:
            records = desk.read_records()
            st = desk.state()
            progress = processed_progress(st)
            result = {"ledger_records": len(records), "rebuilt": True, "progress": progress}
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(f"已从 {len(records)} 条不可变台账记录还原处理进度：")
                for p in progress:
                    print(f"  {p['rule_id']}: 拍{p['acked_beats']}，through_seq={p['last_claimed_through_seq']}，连续高水位拍={p['contiguous_beat_hwm']}")
        elif args.cmd == "contexts":
            st = desk.state()
            ctxs = list(st["contexts"].values())
            _print(ctxs, args.json, "\n".join(
                f"{c['id']} {c['rule_id']} {c['status']} {c.get('custody')} owner={c.get('current_owner')}" for c in ctxs
            ) or "无上下文")
        elif args.cmd == "audit":
            result = audit_pairs(desk, args.rule, save=not args.no_save)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                for f in result["findings"]:
                    print(f"{f['id']}: {f['classification']}；{f}")
                if not result["findings"]:
                    print("未发现原始事件对")
        elif args.cmd == "dispatch":
            rec = dispatch_alert(desk, alert_id=args.alert_id, channel=args.channel, by=args.by,
                                 notification_id=args.message_id, beat=args.beat)
            _print(rec, args.json, f"已派发 {rec['data']['notification_id']}（{args.channel}）")
        elif args.cmd == "deliver":
            so = sign_delivery(desk, alert_id=args.alert_id, group=args.group,
                               received_by=args.received_by, receipt_id=args.receipt,
                               beat=args.beat, channel=args.channel)
            _print(so, args.json, f"正式签收 {so['id']}：接收组 {args.group} / {args.received_by}")
        elif args.cmd == "revoke-delivery":
            result = revoke_delivery_signoff(desk, signoff_id=args.signoff_id, by=args.by,
                                             reason=args.reason, receipt_id=args.receipt, beat=args.beat)
            _print(result, args.json, f"已撤销售收 {args.signoff_id}；命中仍可查，但不得写成已正式通知该组")
        elif args.cmd == "report":
            st = desk.state()
            if args.json:
                print(json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                from .reporting import render_desk
                print(render_desk(st))
        elif args.cmd == "register-case":
            rec = sealed_mod.register_case(desk, args.case_id, args.shift, args.owner,
                                           device=args.device, label=args.label,
                                           beats=args.beats, by=args.by, receipt=args.receipt)
            _print(rec, args.json, f"已登记案 {args.case_id}：班次 {args.shift}，责任人 {args.owner}")
        elif args.cmd == "seal":
            rec = sealed_mod.create_seal(desk, args.seal_id, shift=args.shift, by=args.by,
                                         case_id=args.case_id, boundary_beat=args.boundary_beat,
                                         repo_root=args.repo, at=args.at, note=args.note,
                                         receipt=args.receipt)
            d = rec["data"]
            _print(rec, args.json,
                   f"已封存 {args.seal_id}：旧版提交 {d['old_version_commit'][:10]}…，"
                   f"工作树 {d['worktree_path']}，边界序号 {d['boundary_seq']}")
        elif args.cmd == "correct":
            rec = sealed_mod.file_correction(desk, args.correction_id, seal_id=args.seal_id,
                                             beat=args.beat, kind=args.kind, by=args.by,
                                             receipt=args.receipt, case_id=args.case_id,
                                             rule_id=args.rule, reason=args.reason,
                                             new_body=args.new_body)
            d = rec["data"]
            _print(rec, args.json,
                   f"已登记更正 {args.correction_id}（第{d['beat']}拍，{'妨碍继续发放' if d['blocks_issuance'] else '同案合法更正'}）")
        elif args.cmd == "compile":
            bundle = sealed_mod.compile_bundle(desk, seal_id=args.seal_id, rule_id=args.rule,
                                               from_beat=args.from_beat, to_beat=args.to_beat,
                                               case_id=args.case_id, bundle_id=args.bundle,
                                               compiled_by=args.by, receipt=args.receipt)
            _print(bundle, args.json,
                   f"已编册 {bundle['bundle_id']}：{bundle['page_count']} 页；"
                   f"支持拍 {bundle['supported_beats']}；缺口 {bundle['missing_beats']}；"
                   f"隐去 {bundle['redacted_beats']}；目录哈希 {bundle['catalog_hash'][:12]}…")
        elif args.cmd == "bundle":
            st = desk.state()
            bundle = next((b for b in st["bundles"] if b["bundle_id"] == args.bundle_id), None)
            if not bundle:
                raise DeskError(f"找不到分册 {args.bundle_id}")
            if args.json:
                print(json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(f"分册 {bundle['bundle_id']}：案 {bundle['case_id']}，规则 {bundle['rule_id']} "
                      f"第{bundle['from_beat']}–{bundle['to_beat']}拍，{bundle['page_count']} 页，"
                      f"目录哈希 {bundle['catalog_hash'][:16]}…")
                for p in bundle["pages"]:
                    beat = "" if p.get("beat") is None else f"第{p['beat']}拍 "
                    vis = "" if p["visibility"] == "visible" else f" [隐去:{p['visibility']}]"
                    print(f"  p{p['page_no']:02d} {beat}[{p['class']}]{vis} {p['title']}: {p['body']}")
        elif args.cmd == "verify-bundle":
            result = sealed_mod.verify_bundle(desk, args.bundle_id)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(("校验通过：分册内容与目录哈希一致" if result["ok"] else "校验失败")
                      + f"（{result['page_count']} 页）")
                for p in result["problems"]:
                    print("  问题:", p)
        elif args.cmd == "authorize":
            rec = sealed_mod.grant_authorization(
                desk, args.person, args.case_id, scope_from=args.from_beat,
                scope_to=args.to_beat, role=args.role, by=args.by, receipt=args.receipt,
                offline_required=args.offline, valid_through=args.valid_through)
            _print(rec, args.json, f"授权 {args.person} 核阅案 {args.case_id}（{args.role}）")
        elif args.cmd == "room":
            rec = sealed_mod.configure_room(desk, args.room_id, args.close_time, by=args.by,
                                            receipt=args.receipt)
            _print(rec, args.json, f"阅览室 {args.room_id} 关门时刻 {args.close_time}")
        elif args.cmd == "apply":
            app = sealed_mod.apply_loan(
                desk, args.application_id, args.bundle_id, args.applicant, case_id=args.case_id,
                from_beat=args.from_beat, to_beat=args.to_beat, at=args.at,
                destination=args.destination, verification_desk=args.verification_desk,
                by=args.by, receipt=args.receipt)
            _print(app, args.json,
                   f"申请 {args.application_id}：{args.applicant} 借 {args.bundle_id} 第{app['from_beat']}–{app['to_beat']}拍")
        elif args.cmd == "issue":
            result = sealed_mod.issue_loan(desk, args.application_id, at=args.at, by=args.by,
                                           receipt=args.receipt, verification_desk=args.verification_desk)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            elif result.get("issued"):
                print(f"已发放 {result['loan_id']}：{result['applicant']} 领到分册 "
                      f"{result['bundle_id']} 第{result['from_beat']}–{result['to_beat']}拍，"
                      f"页面 {[p['page_no'] for p in result['pages']]}")
            else:
                print(f"停止在柜台：{result['code']}；{result['detail']['reason']}")
                if result["code"] == "incomplete_bundle":
                    mp = result["detail"]["missing_pages"]
                    print("  缺页: " + "; ".join(f"第{m['beat']}拍(页{m['page_no']}) {m['reason']}" for m in mp))
                if result["code"] == "foreign_case_correction":
                    print("  改派拍: " + "; ".join(f"第{b['beat']}拍→案{b['assigned_case']}" for b in result["detail"]["blocking"]))
        elif args.cmd == "give-back":
            result = sealed_mod.return_loan(desk, args.loan_id, at=args.at, by=args.by,
                                            receipt=args.receipt, condition=args.condition)
            _print(result, args.json,
                   f"已发还 {args.loan_id}（{result['returned_at']}），发还历史可查")
        elif args.cmd == "loans":
            loans = sealed_mod.list_loans(desk)
            if args.json:
                print(json.dumps(loans, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                if not loans:
                    print("无借阅记录")
                for ln in loans:
                    state = "已还" if ln.get("returned") else "在借"
                    rets = ",".join(r["returned_at"] for r in ln.get("returns") or [])
                    print(f"  {ln['loan_id']} {ln['applicant']} {ln['bundle_id']} "
                          f"第{ln['from_beat']}–{ln['to_beat']}拍 [{state}]"
                          + (f" 发还={rets}" if rets else ""))
        elif args.cmd == "page-truth":
            result = sealed_mod.page_truth(desk, args.bundle_id, args.beat)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                truth = "仍代表本册责任" if result["still_true"] else f"已改由案 {result['reassigned_to']} 负责，不再代表本册"
                print(f"分册 {result['bundle_id']} 第{result['beat']}拍 页{result['page_no']} "
                      f"[{result['page_class']}] {truth}")
                for h in result["holders"]:
                    note = "仍是当前页" if h["matches_current"] else (
                        "仍持旧快照，须另约" if h["must_reappoint"] else "仍持旧快照")
                    print(f"  {h['loan_id']} {h['applicant']} {note} "
                          f"{'（已还）' if h['returned'] else '（在借）'}")
        elif args.cmd == "reappointments":
            result = sealed_mod.reappointments(desk, args.seal_id)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                for a in result["affected"]:
                    print(f"  {a['correction_id']} 第{a['beat']}拍→案{a['assigned_case']}："
                          f"{a['loan_id']} {a['applicant']} "
                          + ("须另约" if a["must_reappoint"] else "已还，不追溯改页"))
                if not result["affected"]:
                    print("暂无受晚变更影响的借阅")
        return 0
    except DeskError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
