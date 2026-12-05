"""租约规则与接续入口的契约测试：旧队列不变、换班冲突、登记端中断恢复。"""

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import lease_rules, registry
from app.dispatch_feature import (
    Delivery,
    Handoff,
    Lease,
    Receipt,
    acknowledge,
    claim,
    delivery_row,
    enqueue,
    handoff,
    inspect_handoff,
    jobs,
    resume,
)
from app.services import service_for


class LeaseHarness(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.registry_db = Path(temp) / "workbench.db"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "DISPATCH_DB": str(Path(temp) / "deliveries.db"),
                    "WORKBENCH_DB": str(self.registry_db),
                },
            )
        )
        # store 是模块级单例，按新的临时库重新初始化以隔离各用例。
        from app.store import store

        store.__init__()
        self.lease_service = service_for("dispatch_lease")
        self.workerb = "乙"

    # 便利构造：投一条、由甲领取，返回队列行。
    def claim_job(self, reference="RADIO-017", worker="甲"):
        enqueue(Delivery(reference=reference, message="发送排期"))
        lease = claim(Lease(worker=worker))
        return lease

    def store_lease_entry(self, reference, worker, expires, status="待确认"):
        """直接往登记库写一条同号台账，模拟登记端中断前的情况。"""
        from app.store import store

        with store.edit("dispatch_lease"):
            rows = store.rows("dispatch_lease")
            row = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "status": status,
                "pending": status != "已确认",
                "abnormal": False,
                "批次编号": reference,
                "领取方": worker,
                "租约到期": expires,
                "完成标识": "",
                "登记编号": reference,
                "负责人": worker,
                "生效版本": None,
                "备注说明": "登记中断",
            }
            rows.append(row)
            return row


class LegacyQueueContractTests(LeaseHarness):
    def test_old_claim_and_ack_input_output_unchanged(self):
        delivery = Delivery(reference="example", message="检查回执")
        original = enqueue(delivery)
        lease = claim(Lease(worker="one"))
        self.assertEqual(set(lease), {"id", "token", "expires"})
        self.assertEqual(lease["id"], original["id"])
        # 60 秒租期约定。
        self.assertAlmostEqual(lease["expires"] - time.time(), 60, delta=2)
        acknowledge(original["id"], Receipt(token=lease["token"]))
        self.assertEqual(enqueue(delivery)["state"], "已完成")
        self.assertEqual(len(jobs()), 1)

    def test_expired_original_token_rejected_with_409(self):
        lease = self.claim_job()
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 1):
            with self.assertRaises(HTTPException) as ctx:
                acknowledge(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, lease_rules.LEASE_LOST_MESSAGE)

    def test_completed_receipt_replay_returns_same_receipt(self):
        lease = self.claim_job()
        first = acknowledge(lease["id"], Receipt(token=lease["token"]))
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 999):
            replay = acknowledge(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(first, replay)
        self.assertEqual(replay, {"id": lease["id"], "state": "已完成"})

    def test_claim_skips_completed_and_active_leases(self):
        lease = self.claim_job(reference="A")
        enqueue(Delivery(reference="B", message="第二条"))
        # 甲的租约仍在有效期内，乙不应抢到 A，只能拿到 B。
        second = claim(Lease(worker="乙"))
        self.assertNotEqual(second["id"], lease["id"])

    def test_legacy_manual_entry_without_reference_does_not_block_queue(self):
        """没有真实投递号的人工台账已确认，也不能占掉正式队列里另一单。"""
        self.store_lease_entry("DISP-LEGACY", "甲", "2026-09-01", status="已确认")
        lease = self.claim_job(reference="RADIO-017")
        # 队列里另一单仍可由乙领取，不受人工台账影响。
        enqueue(Delivery(reference="RADIO-018", message="第二条"))
        second = claim(Lease(worker="乙"))
        self.assertIn(second["id"], {lease["id"], 2})
        self.assertNotEqual(second["token"], lease["token"])


class HandoffConflictTests(LeaseHarness):
    def test_worker_takeover_invalidates_original_token(self):
        lease = self.claim_job(worker="甲")
        # 甲到期后乙申请领取同一投递。
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 1):
            takeover = claim(Lease(worker="乙"))
        self.assertEqual(takeover["id"], lease["id"])
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 2):
            with self.assertRaises(HTTPException) as ctx:
                acknowledge(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_handoff_before_done_rejects_second_worker(self):
        lease = self.claim_job(worker="甲")
        enqueue(Delivery(reference="RADIO-017", message="发送排期"))
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="RADIO-017", worker="乙", expires=lease["expires"]))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_handoff_requires_matching_worker_and_expiry(self):
        lease = self.claim_job(worker="甲")
        acknowledge(lease["id"], Receipt(token=lease["token"]))
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="RADIO-017", worker="乙", expires=lease["expires"]))
        self.assertEqual(ctx.exception.status_code, 409)
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="RADIO-017", worker="甲", expires=lease["expires"] + 60))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_handoff_unknown_reference_is_not_found(self):
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="missing", worker="甲", expires=time.time()))
        self.assertEqual(ctx.exception.status_code, 404)


class RegistryRecoveryTests(LeaseHarness):
    def finished_by_worker_a(self, reference="RADIO-017"):
        lease = self.claim_job(reference=reference, worker="甲")
        acknowledge(lease["id"], Receipt(token=lease["token"]))
        return lease

    def test_real_handoff_found_by_original_reference(self):
        lease = self.finished_by_worker_a()
        record = inspect_handoff("RADIO-017")
        self.assertEqual(record["worker"], "甲")
        self.assertEqual(record["state"], "已完成")
        self.assertTrue(record["done"])
        self.assertFalse(record["claimable"])
        self.assertEqual(record["expires"], lease["expires"])

    def test_registry_gap_recovered_by_reference(self):
        lease = self.finished_by_worker_a()
        response = resume(
            Handoff(reference="RADIO-017", worker="甲", expires=lease["expires"])
        )
        self.assertEqual(response["state"], "已完成")
        self.assertFalse(response["claimable"])
        self.assertFalse(response["requeued"])
        self.assertTrue(response["registry"]["synced"])
        self.assertEqual(response["registry"]["evidence"]["投递号"], "RADIO-017")
        # 登记端只认一次：再次接续走重放，不再新建条目。
        again = resume(
            Handoff(reference="RADIO-017", worker="甲", expires=lease["expires"])
        )
        self.assertTrue(again["replayed"])
        self.assertEqual(len([r for r in registry.entries_for("RADIO-017")]), 1)

    def test_registry_unavailable_still_returns_completed_from_queue(self):
        lease = self.finished_by_worker_a()
        with patch("app.store.store.edit", side_effect=RuntimeError("维护中断")):
            response = resume(
                Handoff(reference="RADIO-017", worker="甲", expires=lease["expires"])
            )
        self.assertEqual(response["state"], "已完成")
        self.assertFalse(response["registry"]["synced"])
        self.assertEqual(response["registry"]["reason"], registry.REGISTRY_UNAVAILABLE)
        # 值班员能确定这一笔没有再次进入领取。
        self.assertFalse(response["claimable"])
        self.assertFalse(response["requeued"])

    def test_registry_restore_then_end(self):
        lease = self.finished_by_worker_a()
        entry = self.store_lease_entry("RADIO-017", "甲", lease["expires"])
        stored = self.lease_service.handoff(
            reference="RADIO-017", worker="甲", expires=lease["expires"],
            entry_id=entry["id"],
        )
        self.assertTrue(stored["registry"]["synced"])
        self.assertEqual(stored["state"], "已完成")
        from app.store import store

        row = store.find("dispatch_lease", entry["id"])
        self.assertEqual(row["status"], "已确认")
        self.assertFalse(row["pending"])

    def test_empty_ledger_does_not_release_second_worker(self):
        """空台账不能让另一个处理人凭接续拿到已完成。"""
        lease = self.claim_job(worker="甲")
        acknowledge(lease["id"], Receipt(token=lease["token"]))
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="RADIO-017", worker="乙", expires=lease["expires"]))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_other_reference_result_not_used_as_evidence(self):
        lease = self.finished_by_worker_a(reference="RADIO-017")
        # 另一个编号的完成结果不能作为 RADIO-017 的证据。
        self.store_lease_entry("RADIO-999", "甲", lease["expires"], status="已确认")
        self.assertEqual(registry.entries_for("RADIO-017"), [])
        self.assertEqual(registry.entries_for("RADIO-999")[0]["批次编号"], "RADIO-999")
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="RADIO-999", worker="甲", expires=lease["expires"]))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_registry_action_handoff_only_once(self):
        lease = self.finished_by_worker_a()
        entry = self.store_lease_entry("RADIO-017", "甲", lease["expires"])
        seen, message = self.lease_service.run_action(entry["id"], "办理接续")
        self.assertIsNotNone(seen)
        self.assertEqual(seen["status"], "已确认")
        # 再执行一次不新增登记条目。
        self.lease_service.run_action(entry["id"], "办理接续")
        self.assertEqual(len(registry.entries_for("RADIO-017")), 1)


class LegacyLookupTests(LeaseHarness):
    def test_manual_entry_without_real_reference_still_queryable(self):
        entry = self.store_lease_entry("DISP-LEGACY", "甲", "2026-09-01", status="已确认")
        from app.store import store

        visible = store.find("dispatch_lease", entry["id"])
        self.assertEqual(visible["批次编号"], "DISP-LEGACY")
        self.assertEqual(visible["status"], "已确认")


class SharedRuleTests(unittest.TestCase):
    def test_state_matches_legacy_public(self):
        self.assertEqual(lease_rules.state_of(1, None, now=0), "已完成")
        self.assertEqual(lease_rules.state_of(0, None, now=0), "待领取")
        self.assertEqual(lease_rules.state_of(0, 10, now=5), "执行中")
        self.assertEqual(lease_rules.state_of(0, 5, now=10), "待领取")

    def test_expiry_parsing_accepts_seconds_and_text(self):
        self.assertTrue(lease_rules.same_expiry(1000.0, 1000.0))
        self.assertTrue(lease_rules.same_expiry("2026-12-05T12:00:00Z", "2026-12-05T12:00:00+00:00"))
        self.assertFalse(lease_rules.same_expiry(None, 1000.0))
        self.assertFalse(lease_rules.same_expiry("", 1000.0))
        self.assertFalse(lease_rules.same_expiry(1000.0, 1060.0))


class CompletionEntryTests(LeaseHarness):
    """新完成入口与旧 ack 共用同一 409 约定和 60 秒租期。"""

    def test_new_entry_completes_valid_lease(self):
        from app.dispatch_feature import complete

        lease = self.claim_job(worker="甲")
        receipt = complete(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(receipt, {"id": lease["id"], "state": "已完成"})
        self.assertEqual(complete(lease["id"], Receipt(token=lease["token"]))["state"], "已完成")

    def test_new_entry_rejects_expired_original_token(self):
        from app.dispatch_feature import complete

        lease = self.claim_job(worker="甲")
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 1):
            with self.assertRaises(HTTPException) as ctx:
                complete(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_new_entry_rejects_after_worker_b_took_over(self):
        from app.dispatch_feature import complete

        lease = self.claim_job(worker="甲")
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 1):
            claim(Lease(worker="乙"))
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 2):
            with self.assertRaises(HTTPException) as ctx:
                complete(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_completed_receipt_replay_after_takeover(self):
        """已办结的确认重发，晚于换班也仍找回同一回执。"""
        from app.dispatch_feature import complete

        lease = self.claim_job(worker="甲")
        acknowledge(lease["id"], Receipt(token=lease["token"]))
        with patch("app.lease_rules.clock.time", return_value=lease["expires"] + 100):
            replay = complete(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(replay, {"id": lease["id"], "state": "已完成"})


class HandoffEvidenceTests(LeaseHarness):
    def finished(self, reference="RADIO-017", worker="甲"):
        lease = self.claim_job(reference=reference, worker=worker)
        acknowledge(lease["id"], Receipt(token=lease["token"]))
        return lease

    def test_empty_registry_still_needs_queue_truth(self):
        """台账为空但队列未办结：接续不能凭空白台账放行。"""
        lease = self.claim_job(worker="甲")
        with self.assertRaises(HTTPException) as ctx:
            resume(Handoff(reference="RADIO-017", worker="甲", expires=lease["expires"]))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_evidence_consumption_requires_done_marker(self):
        """登记端确认时，同号队列行必须带完成标识才被消费。"""
        lease = self.finished()
        probe = self.store_lease_entry("RADIO-017", "甲", lease["expires"])
        # 人为去掉队列完成标识。
        from app.dispatch_feature import database

        with database() as conn:
            conn.execute("UPDATE deliveries SET done=0 WHERE reference='RADIO-017'")
        verdict = lease_rules.verify_handoff(
            delivery_row("RADIO-017"),
            reference="RADIO-017", worker="甲", expires=lease["expires"],
            require_done=True,
        )
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.status, 409)

    def test_registry_availability_scan_is_visible_before_handoff(self):
        lease = self.finished()
        view = inspect_handoff("RADIO-017")
        self.assertEqual(view["state"], "已完成")
        self.assertFalse(view["claimable"])
        self.assertTrue(view["registry"]["available"])
        self.assertEqual(view["registry"]["entries"], [])
