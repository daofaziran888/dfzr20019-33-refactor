"""租约登记端服务：字段、状态和动作来自业务配置，接续判定复用共享租约规则。"""
from __future__ import annotations

from app import lease_rules
from app import registry
from app.services.base import BaseModuleService

REGISTRY_MESSAGE = "已完成"


class DispatchLeaseService(BaseModuleService):
    MODULE = "dispatch_lease"
    ENTITY = "租约"
    OPERATION_TERM = "确认完成"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "领取方", "租约到期", "完成标识", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["批次编号", "领取方", "租约到期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "确认完成": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "办理接续": "已确认",
        "接续": "已确认",
        "恢复确认": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    HANDOFF_ACTIONS = {"办理接续", "接续", "恢复确认"}

    def _run_action(self, entry_id, action):
        if action in self.HANDOFF_ACTIONS:
            return self._handoff_action(entry_id)
        if action == "确认完成":
            return self._confirm_action(entry_id)
        return super()._run_action(entry_id, action)

    def _entry(self, entry_id):
        return store_find(self.MODULE, entry_id)

    def _confirm_action(self, entry_id):
        """登记端确认：有真实投递号时必须先看见投递库事实。

        没有真实投递号的旧人工台账不进入队列核对，仍按原有动作可查可改；
        但它的已确认状态不会参与任何投递的领取或完成判定。
        """
        entry = self._entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        reference = str(entry.get(registry.REFERENCE_FIELD) or "").strip()
        row = delivery_row(reference) if reference else None
        if row is None:
            # 旧人工台账：没有真实投递号，沿用原有确认动作。
            return super()._run_action(entry_id, "确认完成")
        result = self.handoff(
            reference=reference,
            worker=entry.get(registry.WORKER_FIELD),
            expires=entry.get(registry.EXPIRY_FIELD),
            entry_id=entry_id,
        )
        if not result["ok"]:
            # 登记端不把队列中另一编号或未办结的状态当成本号证据。
            return None, result["message"]
        if result["registry"].get("synced"):
            return self._entry(entry_id) or entry, f"{self.ENTITY}已确认完成"
        # 登记库不可用而队列事实已成立：登记条目暂不推进，接续仍可结束。
        return entry, f"{self.ENTITY}已完成（{registry.REGISTRY_UNAVAILABLE}）"

    def _handoff_action(self, entry_id):
        """登记端的“办理接续”：按原投递号找回真实交接并只确认一次。"""
        entry = self._entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        result = self.handoff(
            reference=entry.get(registry.REFERENCE_FIELD),
            worker=entry.get(registry.WORKER_FIELD),
            expires=entry.get(registry.EXPIRY_FIELD),
            entry_id=entry_id,
        )
        if not result["ok"]:
            return None, result["message"]
        current = self._entry(entry_id)
        return current or entry, result["message"]

    def handoff(
        self,
        *,
        reference,
        worker,
        expires,
        token=None,
        entry_id=None,
        remark=None,
    ):
        """按原投递号核验队列事实，并让登记端消费可核对的原租约结果。

        登记库暂时不可用而甲的有效确认已生效时，返回完成结果（registry 标
        记 synced=False），值班员可据此确认这一笔没有再次进入领取。
        """
        text = str(reference or "").strip()
        result = {
            "ok": False,
            "message": lease_rules.NOT_FOUND_MESSAGE,
            "state": None,
            "reference": text,
            "worker": worker,
            "expires": expires,
            "registry": {"synced": False},
            "claimable": None,
            "requeued": False,
        }
        row = delivery_row(text) if text else None
        if row is None:
            # 没有真实投递号，无法接续；旧人工台账只能查询。
            return result
        verdict = lease_rules.verify_handoff(
            row,
            reference=text,
            worker=worker,
            expires=expires,
            token=token,
            require_done=True,
        )
        if not verdict.ok:
            result.update(message=verdict.message, reason=verdict.reason)
            return result
        sync = registry.confirm(
            text,
            str(worker or "").strip(),
            row["expires"],
            queue_row=row,
            entry_id=entry_id,
            remark=remark,
        )
        result.update(
            ok=True,
            message=REGISTRY_MESSAGE,
            state=lease_rules.STATE_COMPLETED,
            id=row["id"],
            replayed=verdict.replayed,
            claimable=lease_rules.is_claimable(row),
            requeued=False,
            registry=sync,
        )
        return result


def delivery_row(reference: str):
    from app.dispatch_feature import delivery_row as lookup

    return lookup(reference)


def store_find(module, entry_id):
    from app.store import store

    return store.find(module, entry_id)
