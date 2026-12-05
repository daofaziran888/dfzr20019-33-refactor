"""租约登记端：把投递库中已办结的真实结果登记成可核对的原租约结果。

登记端只消费投递库给出的真实交接记录，不把登记库自身的旧状态当成完成
证据。登记库暂时不可用时，调用方仍可以用投递库事实结束接续，本模块只
报告未同步（``synced=False``）。
"""
from __future__ import annotations

from typing import Any, Mapping

from app import lease_rules
from app.store import store

MODULE = "dispatch_lease"
REFERENCE_FIELD = "批次编号"
WORKER_FIELD = "领取方"
EXPIRY_FIELD = "租约到期"
DONE_FIELD = "完成标识"

REGISTRY_UNAVAILABLE = "登记库暂不可用"
REGISTRY_CREATED = "已恢复同号确认"
REGISTRY_REPLAYED = "登记端已确认该租约，不重复登记"
REGISTRY_UPDATED = "已恢复同号确认"
REGISTRY_CONFIRMED_MESSAGE = "已完成"


def _matches(row: Mapping[str, Any], reference: str, worker: str, expires: Any) -> bool:
    """只有投递号、领取方和到期时刻同时相符，才算同一份租约。

    没填领取方或到期时刻时只按投递号核对，用于查询旧人工台账；但接续路径
    总会带上完整的三个字段。
    """
    if str(row.get(REFERENCE_FIELD) or "").strip() != str(reference).strip():
        return False
    if not worker or not str(worker).strip():
        return True
    if str(row.get(WORKER_FIELD) or "").strip() != str(worker).strip():
        return False
    if lease_rules.same_expiry(row.get(EXPIRY_FIELD), expires):
        return True
    return False


def find(reference: str, worker: str, expires: Any) -> dict[str, Any] | None:
    """在登记库中找同一投递号、领取方和到期时刻的确认记录。"""
    for row in store.rows(MODULE):
        if _matches(row, reference, worker, expires):
            return dict(row)
    return None


def entries_for(reference: str) -> list[dict[str, Any]]:
    """按原投递号找回登记端记录，旧人工台账也照常返回。"""
    text = str(reference or "").strip()
    return [
        dict(row)
        for row in store.rows(MODULE)
        if str(row.get(REFERENCE_FIELD) or "").strip() == text
    ]


def _apply(
    rows: list[dict[str, Any]], reference: str, worker: str, expires: Any,
    queue_row: Mapping[str, Any], entry_id: int | None, remark: str | None,
) -> dict[str, Any]:
    entry = None
    if entry_id is not None:
        entry = next((row for row in rows if row.get("id") == entry_id), None)
        if entry is None:
            return {"synced": False, "reason": f"租约 {entry_id} 不存在或已归档"}
        if not _matches(entry, reference, worker, expires):
            # 指定条目并不承载这份交接，不能把别的编号的结果写进这个号。
            return {"synced": False, "reason": "登记条目与交接信息不符", "mismatch": True}
    else:
        entry = next(
            (row for row in rows if _matches(row, reference, worker, expires)), None
        )

    replayed = bool(
        entry and entry.get("status") == lease_rules.REGISTRY_CONFIRMED
        and entry.get(DONE_FIELD) == lease_rules.STATE_COMPLETED
    )
    if entry is None:
        entry = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            REFERENCE_FIELD: reference,
            WORKER_FIELD: worker,
            EXPIRY_FIELD: expires,
            DONE_FIELD: lease_rules.STATE_COMPLETED,
            "登记编号": lease_rules.field(queue_row, "reference"),
            "负责人": worker,
            "生效版本": None,
            "备注说明": remark or REGISTRY_CREATED,
            "status": lease_rules.REGISTRY_CONFIRMED,
            "pending": False,
            "abnormal": False,
        }
        rows.append(entry)
        action = "created"
    elif replayed:
        # 登记端只认一次：重复接续不再改动同一份确认。
        action = "replayed"
    else:
        entry["status"] = lease_rules.REGISTRY_CONFIRMED
        entry["pending"] = False
        entry["abnormal"] = False
        entry[DONE_FIELD] = lease_rules.STATE_COMPLETED
        if remark:
            entry["备注说明"] = remark
        action = "updated"

    return {
        "synced": True,
        "action": action,
        "entry": dict(entry),
        "evidence": lease_rules.registry_evidence(queue_row),
        "message": REGISTRY_REPLAYED if action == "replayed" else REGISTRY_UPDATED,
    }


def confirm(
    reference: str,
    worker: str,
    expires: Any,
    *,
    queue_row: Mapping[str, Any],
    entry_id: int | None = None,
    remark: str | None = None,
) -> dict[str, Any]:
    """消费投递库中已办结的结果，登记或恢复同一份租约的确认。

    返回 ``{"synced": bool, ...}``。登记库不可用时返回 synced=False，调用方
    仍可依据投递库事实结束接续。
    """
    reference = str(reference or "").strip()
    worker = str(worker or "").strip()
    # 登记证据以投递库为准：领取方和到期时刻不能由调用方留空。
    queue_worker = str(lease_rules.field(queue_row, "worker") or "").strip()
    queue_expiry = lease_rules.field(queue_row, "expires")
    if not worker:
        worker = queue_worker
    if expires is None or (isinstance(expires, str) and not expires.strip()):
        expires = queue_expiry
    if not reference:
        reference = str(lease_rules.field(queue_row, "reference") or "").strip()
    try:
        active = store.active.get()
        if active and active[1] == MODULE:
            # 已经在同一登记事务内，直接写入当前快照，避免嵌套写锁。
            return _apply(
                store.rows(MODULE), reference, worker, expires,
                queue_row, entry_id, remark,
            )
        with store.edit(MODULE):
            return _apply(
                store.rows(MODULE), reference, worker, expires,
                queue_row, entry_id, remark,
            )
    except Exception as error:  # 登记库不可用不应挡住基于投递库事实的接续
        return {
            "synced": False,
            "reason": REGISTRY_UNAVAILABLE,
            "error": type(error).__name__,
        }


def available() -> bool:
    """登记库当前是否可读写；接续前的核对入口据此决定能否看到登记状态。"""
    try:
        store.rows(MODULE)
    except Exception:
        return False
    return True


def reconcile(reference: str, *, available: bool = True) -> dict[str, Any]:
    """登记端中断后的核对视图：真实队列状态 + 登记端同号记录。"""
    result: dict[str, Any] = {"available": available, "entries": []}
    if available:
        try:
            result["entries"] = entries_for(reference)
        except Exception as error:
            result.update(
                available=False, reason=REGISTRY_UNAVAILABLE, error=type(error).__name__
            )
    return result
