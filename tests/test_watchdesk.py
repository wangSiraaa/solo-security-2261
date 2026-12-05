from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from watchdesk.cli import main
from watchdesk.core import Desk, compute_coverage
from watchdesk.handoff import audit_pairs

ROOT = Path(__file__).resolve().parents[1]
RULES = str(ROOT / "examples" / "rules-v1.json")
PREFIX = str(ROOT / "examples" / "events-prefix.jsonl")
INSIDE_TAIL = str(ROOT / "examples" / "events-inside-tail.jsonl")
OUTSIDE_TAIL = str(ROOT / "examples" / "events-outside-tail.jsonl")
INSIDE_FULL = str(ROOT / "examples" / "events-inside.jsonl")


class WatchDeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = str(Path(self.tmp.name) / "desk")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--state", self.state, *args])
        return code, out.getvalue() + err.getvalue()

    def desk(self):
        return Desk(self.state)

    def setup_base(self):
        code, _ = self.cli("init")
        self.assertEqual(code, 0)
        self.cli("tick", "--beats", "2")
        self.cli("register", RULES)
        self.cli("enable", "seal3", "--version", "2026.11.26-v1", "--by", "a-heng",
                 "--receipt", "EN-S", "--from-beat", "1", "--shift", "noon", "--desk", "old")
        self.cli("enable", "pair2", "--version", "2026.11.26-v1", "--by", "song",
                 "--receipt", "EN-P", "--from-beat", "1", "--shift", "noon", "--desk", "old")
        self.cli("heartbeat", "--beat", "2", "--by", "song", "--receipt", "HB")
        self.cli("load", PREFIX)
        self.cli("ack", "--seq", "1", "--rule", "seal3", "--by", "a", "--receipt", "A-S1", "--shift", "noon")
        self.cli("ack", "--seq", "2", "--rule", "seal3", "--by", "a", "--receipt", "A-S2", "--shift", "noon")
        self.cli("ack", "--seq", "2", "--rule", "pair2", "--by", "song", "--receipt", "A-P2", "--shift", "noon")

    def test_risk_planner_carries_pair_by_default(self):
        self.setup_base()
        code, output = self.cli("plan", "--at-beat", "2", "--slots", "1", "--emergency",
                                "--by", "lead", "--to-owner", "ji")
        self.assertEqual(code, 0)
        self.assertIn("ctx-pair2-2", output)
        plan = self.desk().state()["handoffs"][-1]
        self.assertEqual(plan["selected_context_ids"], ["ctx-pair2-2"])

    def test_inside_reset_carried_pair_allows_timely_notice_but_splits_seal(self):
        self.setup_base()
        self.cli("plan", "--at-beat", "2", "--slots", "1", "--emergency", "--by", "lead", "--to-owner", "ji")
        self.cli("execute", "--plan", "HO-001", "--receipt", "CARRY", "--by", "lead")
        self.cli("load", INSIDE_TAIL)
        code, out = self.cli("ack", "--seq", "3", "--beat", "3", "--rule", "pair2", "--rule", "seal3",
                             "--by", "ji", "--receipt", "A3", "--shift", "afternoon")
        self.assertEqual(code, 0, out)
        self.assertIn("timely", out)

        code, out = self.cli("deliver", "ALR-pair2-3", "--group", "g", "--received-by", "lead", "--receipt", "DLV")
        self.assertEqual(code, 0, out)

        st = self.desk().state()
        cov = compute_coverage(st, "seal3", 1, 3)
        self.assertTrue(cov["fully_covered"])
        self.assertFalse(cov["continuous_context_intact"])
        self.assertTrue(any(c["id"] == "CERT-PREFIX-ctx-seal3-1" for c in st["certificates"]))
        finding = audit_pairs(self.desk())["findings"][0]
        self.assertTrue(finding["notice_claim_allowed"])

    def test_inside_reset_carried_seal_leaves_pair_retrospective_only(self):
        self.setup_base()
        self.cli("plan", "--at-beat", "2", "--slots", "1", "--emergency", "--by", "lead",
                 "--to-owner", "ji", "--select", "ctx-seal3-1")
        self.cli("execute", "--plan", "HO-001", "--receipt", "CARRY", "--by", "lead")
        self.cli("load", INSIDE_TAIL)
        code, out = self.cli("ack", "--seq", "3", "--beat", "3", "--rule", "pair2", "--rule", "seal3",
                             "--by", "ji", "--receipt", "A3", "--shift", "afternoon")
        self.assertEqual(code, 0, out)
        self.assertIn("no_live_pair_context", out)

        code, _ = self.cli("deliver", "ALR-pair2-3", "--group", "g", "--received-by", "lead", "--receipt", "DLV")
        self.assertEqual(code, 2)  # no timely alert exists

        self.cli("signout", "seal3", "--from-beat", "1", "--to-beat", "3",
                 "--shift", "joint", "--by", "lead", "--receipt", "CHAIN")
        st = self.desk().state()
        self.assertTrue(any(c["id"] == "CHAIN" and c["kind"] == "continuous_context_chain"
                            for c in st["certificates"]))
        finding = audit_pairs(self.desk())["findings"][0]
        self.assertTrue(finding["within_window"])
        self.assertIsNone(finding["live_alert_id"])
        self.assertFalse(finding["notice_claim_allowed"])

    def test_outside_reset_creates_timeliness_gap_and_blocks_delivery(self):
        self.setup_base()
        self.cli("plan", "--at-beat", "2", "--slots", "1", "--emergency", "--by", "lead", "--to-owner", "ji")
        self.cli("execute", "--plan", "HO-001", "--receipt", "CARRY", "--by", "lead")
        self.cli("ack", "--beat", "3", "--through-seq", "2", "--rule", "pair2", "--rule", "seal3",
                 "--by", "ji", "--receipt", "POLL3", "--shift", "afternoon")
        self.cli("load", OUTSIDE_TAIL)
        code, out = self.cli("ack", "--seq", "3", "--beat", "4", "--rule", "pair2",
                             "--by", "ji", "--receipt", "A4", "--shift", "afternoon")
        self.assertEqual(code, 0, out)
        self.assertIn("outside_window", out)
        code, _ = self.cli("deliver", "ALR-pair2-3", "--group", "g", "--received-by", "lead", "--receipt", "DLV")
        self.assertEqual(code, 2)
        st = self.desk().state()
        self.assertTrue(any(g["kind"] == "timeliness_gap" for g in st["gaps"]))
        finding = audit_pairs(self.desk())["findings"][0]
        self.assertFalse(finding["within_window"])
        self.assertIn("临界窗口外", finding["classification"])

    def test_missing_middle_ack_splits_legal_intervals(self):
        self.cli("init")
        self.cli("register", RULES)
        self.cli("enable", "seal3", "--version", "2026.11.26-v1", "--by", "a", "--receipt", "EN", "--from-beat", "1")
        self.cli("heartbeat", "--beat", "2", "--by", "a", "--receipt", "HB2")
        self.cli("load", INSIDE_FULL)
        self.cli("ack", "--seq", "1", "--rule", "seal3", "--by", "a", "--receipt", "A1")
        self.cli("ack", "--seq", "3", "--rule", "seal3", "--by", "a", "--receipt", "A3")

        st = self.desk().state()
        cov = compute_coverage(st, "seal3", 1, 3)
        self.assertEqual(cov["gap_beats"], [2])
        self.assertEqual(cov["intervals"], [[1, 1], [3, 3]])

        code, out = self.cli("signout", "seal3", "--from-beat", "1", "--to-beat", "3",
                             "--shift", "noon", "--by", "lead", "--receipt", "CERT")
        self.assertEqual(code, 0, out)
        st = self.desk().state()
        self.assertEqual(len([c for c in st["certificates"] if c["rule_id"] == "seal3"]), 2)
        self.assertTrue(any(g["kind"] == "coverage_gap" and g["beat"] == 2 for g in st["gaps"]))

        code, out = self.cli("rebuild")
        self.assertEqual(code, 0)
        self.assertIn("连续高水位拍=1", out)

    def test_successful_delivery_then_revoke_keeps_hit_but_removes_notice_claim(self):
        self.setup_base()
        self.cli("plan", "--at-beat", "2", "--slots", "2", "--by", "lead", "--to-owner", "ji")
        self.cli("execute", "--plan", "HO-001", "--receipt", "CARRY2", "--by", "lead")
        self.cli("load", INSIDE_TAIL)
        self.cli("ack", "--seq", "3", "--beat", "3", "--rule", "pair2", "--rule", "seal3",
                 "--by", "ji", "--receipt", "A3", "--shift", "afternoon")
        self.cli("dispatch", "ALR-pair2-3", "--by", "ji")
        code, _ = self.cli("deliver", "ALR-pair2-3", "--group", "seal-duty-group",
                           "--received-by", "oncall", "--receipt", "DLV-S")
        self.assertEqual(code, 0)
        st = self.desk().state()
        self.assertEqual(st["alerts"]["ALR-pair2-3"]["formal_delivery_complete"], True)

        code, _ = self.cli("revoke-delivery", "DLV-S", "--by", "compliance",
                           "--reason", "误盖签收章", "--receipt", "REV1")
        self.assertEqual(code, 0)
        st = self.desk().state()
        self.assertTrue(st["signoffs"]["DLV-S"]["revoked"])
        self.assertEqual(st["alerts"]["ALR-pair2-3"]["formally_notified_groups"], [])
        finding = audit_pairs(self.desk())["findings"][0]
        self.assertFalse(finding["notice_claim_allowed"])

    def test_heartbeat_alone_is_not_coverage(self):
        self.cli("init")
        self.cli("register", RULES)
        self.cli("enable", "seal3", "--version", "2026.11.26-v1", "--by", "a", "--receipt", "EN", "--from-beat", "1")
        self.cli("heartbeat", "--beat", "1", "--by", "a", "--receipt", "HB")
        st = self.desk().state()
        cov = compute_coverage(st, "seal3", 1, 1)
        self.assertFalse(cov["beats"][0]["covered"])
        self.assertIn("missing_processing_receipt", cov["beats"][0]["reasons"])


class SealedLendingTest(unittest.TestCase):
    """封存值勤材料：Git 工作树隔旧版、可校证分册、借阅柜领还。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = str(Path(self.tmp.name) / "desk")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--state", self.state, *args])
        return code, out.getvalue() + err.getvalue()

    def desk(self):
        return Desk(self.state)

    def build_sealed(self, beats_acked=(1, 2, 3), day="2026-11-26T12:00:00+08:00"):
        self.cli("init", "--start", day)
        self.cli("tick", "--beats", "3")
        self.cli("register", RULES)
        self.cli("enable", "seal3", "--version", "2026.11.26-v1", "--by", "a-heng",
                 "--receipt", "EN-SEAL", "--from-beat", "1", "--shift", "noon")
        self.cli("load", INSIDE_FULL)
        for b in beats_acked:
            self.cli("ack", "--seq", str(b), "--rule", "seal3", "--by", "a-heng",
                     "--receipt", f"A{b}", "--shift", "noon")
        self.cli("register-case", "CASE-A", "--shift", "noon", "--owner", "a-heng",
                 "--beat", "1", "--beat", "2", "--beat", "3")
        self.cli("seal", "SEAL-A", "--shift", "noon", "--case", "CASE-A",
                 "--by", "archivist", "--boundary-beat", "3")

    def test_seal_creates_git_worktree_with_old_version(self):
        self.build_sealed()
        seal = self.desk().state()["seals"][0]
        worktree = Path(seal["worktree_path"])
        self.assertTrue((worktree / "ledger.jsonl").exists())
        # 旧版 worktree 冻结在封存边界，之后主台账继续增长也不影响它。
        self.cli("tick", "--beats", "1")
        before = (worktree / "ledger.jsonl").read_text(encoding="utf-8")
        self.assertLessEqual(before.count("\n"), len(self.desk().read_records()))

    def test_compile_and_verify_are_tamper_evident(self):
        self.build_sealed()
        code, out = self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                             "--to-beat", "3", "--case", "CASE-A")
        self.assertEqual(code, 0, out)
        code, out = self.cli("verify-bundle", "B-SEAL-A-seal3-1-3")
        self.assertEqual(code, 0, out)
        self.assertIn("校验通过", out)

    def test_missing_tail_page_blocks_issuance_and_points_to_page(self):
        self.build_sealed(beats_acked=(1, 2))
        self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A")
        self.cli("authorize", "alice", "--case", "CASE-A", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTH-A")
        self.cli("apply", "APP1", "B-SEAL-A-seal3-1-3", "--applicant", "alice")
        code, out = self.cli("issue", "APP1")
        self.assertEqual(code, 0)
        self.assertIn("incomplete_bundle", out)
        self.assertIn("第3拍", out)  # 明确指出少了区间末拍对应页

    def test_unauthorized_substitute_stops_at_counter(self):
        self.build_sealed()
        self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A")
        self.cli("authorize", "alice", "--case", "CASE-A", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTH-A")
        self.cli("apply", "APP2", "B-SEAL-A-seal3-1-3", "--applicant", "bob")
        code, out = self.cli("issue", "APP2")
        self.assertEqual(code, 0)
        self.assertIn("applicant_not_authorized", out)
        self.assertEqual(self.desk().state()["loans"], [])

    def test_joint_auditor_only_covers_later_correction_interval(self):
        self.build_sealed()
        self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A")
        self.cli("authorize", "carol", "--case", "CASE-A", "--role", "joint",
                 "--from-beat", "3", "--to-beat", "3", "--by", "cabinet", "--receipt", "AUTH-C")
        self.cli("apply", "APP3", "B-SEAL-A-seal3-1-3", "--applicant", "carol",
                 "--from-beat", "1", "--to-beat", "3")
        code, out = self.cli("issue", "APP3")
        self.assertIn("outside_authorized_scope", out)
        self.cli("apply", "APP4", "B-SEAL-A-seal3-1-3", "--applicant", "carol",
                 "--from-beat", "3", "--to-beat", "3")
        code, out = self.cli("issue", "APP4", "--receipt", "I4")
        self.assertIn("已发放", out)

    def test_offline_room_closed_and_desk_occupancy(self):
        self.build_sealed()
        self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A")
        self.cli("authorize", "alice", "--case", "CASE-A", "--role", "sole", "--offline",
                 "--by", "cabinet", "--receipt", "AUTH-A")
        self.cli("room", "READ", "--close", "2026-11-26T17:00:00+08:00",
                 "--by", "cabinet", "--receipt", "ROOM")
        self.cli("apply", "APP5", "B-SEAL-A-seal3-1-3", "--applicant", "alice",
                 "--at", "2026-11-26T18:00:00+08:00", "--destination", "READ")
        code, out = self.cli("issue", "APP5", "--at", "2026-11-26T18:00:00+08:00")
        self.assertIn("reading_room_closed", out)

        self.cli("authorize", "frank", "--case", "CASE-A", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTH-F")
        self.cli("apply", "APP6", "B-SEAL-A-seal3-1-3", "--applicant", "alice",
                 "--from-beat", "1", "--to-beat", "1", "--at", "2026-11-26T13:00:00+08:00",
                 "--destination", "READ", "--verification-desk", "D1")
        self.cli("issue", "APP6", "--at", "2026-11-26T13:00:00+08:00", "--verification-desk", "D1")
        self.cli("apply", "APP7", "B-SEAL-A-seal3-1-3", "--applicant", "frank",
                 "--from-beat", "2", "--to-beat", "2", "--at", "2026-11-26T13:00:00+08:00",
                 "--destination", "READ", "--verification-desk", "D1")
        code, out = self.cli("issue", "APP7", "--at", "2026-11-26T13:00:00+08:00",
                             "--verification-desk", "D1")
        self.assertIn("verification_desk_occupied", out)

    def test_late_reassignment_blocks_new_issuance_but_keeps_history(self):
        self.cli("init", "--start", "2026-11-27T08:00:00+08:00")
        self.cli("tick", "--beats", "4")
        self.cli("register", RULES)
        self.cli("enable", "pair2", "--version", "2026.11.26-v1", "--by", "xiao-song",
                 "--receipt", "EN-PAIR", "--from-beat", "1", "--shift", "morning")
        self.cli("load", INSIDE_FULL)
        for b in (1, 2, 3):
            self.cli("ack", "--seq", str(b), "--rule", "pair2", "--by", "xiao-song",
                     "--receipt", f"P{b}", "--shift", "morning")
        self.cli("register-case", "CASE-A", "--shift", "morning", "--owner", "xiao-song",
                 "--beat", "1", "--beat", "3")
        self.cli("register-case", "CASE-N", "--shift", "morning", "--owner", "xiao-song")
        self.cli("seal", "SEAL-A", "--shift", "morning", "--case", "CASE-A",
                 "--by", "archivist", "--boundary-beat", "3")
        self.cli("compile", "SEAL-A", "--rule", "pair2", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A", "--bundle", "B-A")
        self.cli("authorize", "alice", "--case", "CASE-A", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTHA")
        self.cli("authorize", "nora", "--case", "CASE-N", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTHN")
        self.cli("apply", "L1", "B-A", "--applicant", "alice", "--case", "CASE-A",
                 "--at", "2026-11-27T09:00:00+08:00")
        code, out = self.cli("issue", "L1", "--at", "2026-11-27T09:00:00+08:00")
        self.assertIn("已发放", out)

        self.cli("correct", "CORR-1", "--seal", "SEAL-A", "--beat", "2",
                 "--kind", "reassign_case", "--case", "CASE-N", "--by", "nora",
                 "--receipt", "C1")
        self.cli("apply", "L2", "B-A", "--applicant", "alice", "--case", "CASE-A",
                 "--at", "2026-11-27T09:30:00+08:00")
        code, out = self.cli("issue", "L2", "--at", "2026-11-27T09:30:00+08:00")
        self.assertIn("foreign_case_correction", out)

        # 已领历史不被抹掉：仍可查，已发还也留痕。
        self.cli("give-back", "LO-L1", "--at", "2026-11-27T10:00:00+08:00", "--receipt", "RET1")
        st = self.desk().state()
        self.assertEqual([ln["loan_id"] for ln in st["loans"]], ["LO-L1"])
        self.assertTrue(st["loans"][0]["returned"])
        code, out = self.cli("page-truth", "B-A", "--beat", "2")
        self.assertIn("不再代表本册", out)

    def test_other_shift_and_neighbor_records_are_redacted_but_identity_kept(self):
        self.build_sealed()
        # 第2拍的记录挂在责任人的“另一班次”名下：本册应隐去，但身份页仍在。
        self.cli("register-case", "CASE-N", "--shift", "noon", "--owner", "a-heng", "--beat", "2")
        self.cli("load", INSIDE_FULL)
        self.cli("ack", "--seq", "2", "--rule", "seal3", "--by", "a-heng",
                 "--receipt", "A2-NIGHT", "--shift", "night")
        self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A", "--bundle", "BR")
        bundle = self.desk().state()["bundles"][0]
        self.assertIn(2, bundle["redacted_beats"])
        identities = [p for p in bundle["pages"] if p["kind"] == "identity"]
        self.assertEqual(len(identities), 1)
        self.assertEqual(identities[0]["visibility"], "visible")

    def test_legitimate_correction_merges_without_blocking(self):
        self.build_sealed()
        self.cli("correct", "FIX-1", "--seal", "SEAL-A", "--beat", "2",
                 "--kind", "revise_content", "--rule", "seal3",
                 "--new-body", "据原始回执更正摘要", "--by", "a-heng", "--receipt", "F1")
        self.cli("compile", "SEAL-A", "--rule", "seal3", "--from-beat", "1",
                 "--to-beat", "3", "--case", "CASE-A", "--bundle", "BC")
        bundle = self.desk().state()["bundles"][0]
        self.assertIn(2, bundle["corrected_beats"])
        self.assertNotIn(2, bundle["blocked_beats"])
        beat2 = next(p for p in bundle["pages"] if p.get("beat") == 2)
        self.assertEqual(beat2["class"], "later_corrected")
        self.assertIn("FIX-1", beat2["body"])
        # 同案合法更正不阻碍发放。
        self.cli("authorize", "alice", "--case", "CASE-A", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTHA")
        self.cli("apply", "A1", "BC", "--applicant", "alice")
        code, out = self.cli("issue", "A1")
        self.assertIn("已发放", out)

    def test_full_borrow_return_with_other_rule(self):
        self.build_sealed()
        # 换一笔不同规则（pair2）的完整申请，走完借还。pair2 的证据在封存后
        # 才到，编册时归为“后来才知”，但仍构成完整覆盖。
        self.cli("enable", "pair2", "--version", "2026.11.26-v1", "--by", "xiao-song",
                 "--receipt", "EN-PAIR", "--from-beat", "1", "--shift", "noon")
        self.cli("ack", "--seq", "1", "--rule", "pair2", "--by", "xiao-song",
                 "--receipt", "P1", "--shift", "noon")
        self.cli("ack", "--seq", "2", "--rule", "pair2", "--by", "xiao-song",
                 "--receipt", "P2", "--shift", "noon")
        self.cli("compile", "SEAL-A", "--rule", "pair2", "--from-beat", "1",
                 "--to-beat", "2", "--case", "CASE-A", "--bundle", "B-PAIR")
        self.cli("authorize", "alice", "--case", "CASE-A", "--role", "sole",
                 "--by", "cabinet", "--receipt", "AUTHA")
        self.cli("apply", "APP9", "B-PAIR", "--applicant", "alice")
        code, out = self.cli("issue", "APP9", "--receipt", "I9")
        self.assertIn("已发放", out)
        code, out = self.cli("give-back", "LO-APP9", "--receipt", "RET9")
        self.assertIn("已发还", out)
        loans = self.desk().state()["loans"]
        self.assertTrue(loans[0]["returned"])
        self.assertEqual(len(self.desk().state()["loan_returns"]), 1)


if __name__ == "__main__":
    unittest.main()
