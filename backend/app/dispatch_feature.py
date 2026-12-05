"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction.

租期、换班交接和完成判定统一由 :mod:`app.lease_rules` 提供，实际队列与租约
登记端共用同一份规则。旧的领取/完成接口输入输出保持不变。
"""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import lease_rules, registry

router = APIRouter(prefix="/api/dispatch", tags=["投递"])


class Delivery(BaseModel):
    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)


class HandoffRequest(BaseModel):
    """接续请求：按原投递号、领取方和到期时刻找回真实交接。"""

    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")
    expires: float | str | None = None
    token: str | None = Field(default=None, max_length=100)
    entry_id: int | None = None
    remark: str | None = Field(default=None, max_length=2000)


# 兼容旧名称。
Handoff = HandoffRequest


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, reference TEXT UNIQUE NOT NULL, message TEXT NOT NULL, worker TEXT, token TEXT, expires REAL, done INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def public(row):
    return lease_rules.public_job(row)


def delivery_row(reference: str) -> dict[str, Any] | None:
    """只读地按投递号取队列事实，供登记端核验；没有投递号时不产生台账。"""
    text = str(reference or "").strip()
    if not text:
        return None
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    if not path.exists():
        return None
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (text,)
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else None


@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        conn.execute(
            "INSERT INTO deliveries(reference,message) VALUES (?,?) ON CONFLICT(reference) DO NOTHING",
            (item.reference, item.message),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if row["message"] != item.message:
            raise HTTPException(409, "该业务编号已用于另一条消息")
        return public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        return [
            public(row)
            for row in conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT 100"
            )
        ]


@router.post("/claim")
def claim(item: Lease):
    with database() as conn:
        now = time.time()
        row = None
        for candidate in conn.execute("SELECT * FROM deliveries WHERE done=0 ORDER BY id"):
            if lease_rules.is_claimable(candidate, now):
                row = candidate
                break
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        expires = lease_rules.lease_expiry(now)
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=? WHERE id=?",
            (item.worker, token, expires, row["id"]),
        )
        return dict(id=row["id"], token=token, expires=expires)


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        verdict = lease_rules.evaluate_ack(row, receipt.token)
        if not verdict.ok:
            raise HTTPException(verdict.status, verdict.message)
        if not row["done"]:
            conn.execute("UPDATE deliveries SET done=1 WHERE id=?", (job_id,))
        return verdict.receipt(job_id)


@router.get("/jobs/{reference}/handoff")
def handoff(reference: str):
    """按原投递号找回真实交接记录（登记端中断后的核对入口）。"""
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (reference,)
        ).fetchone()
    if row is None:
        raise HTTPException(404, lease_rules.NOT_FOUND_MESSAGE)
    record = lease_rules.handoff_record(row)
    record["registry"] = registry.reconcile(reference)
    return record


@router.post("/handoff")
def resume(item: Handoff):
    """办理接续：核验队列事实，消费已办结结果并恢复登记端的同号确认。

    登记库暂时不可用时，只要甲的有效确认已经生效，直接依据投递库事实返回
    已完成；否则可能先恢复登记的同号确认再结束。无论哪种路径，接续都不会
    重新进入领取（不改写 worker/token/expires，也不清除完成标识）。
    """
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, lease_rules.NOT_FOUND_MESSAGE)
        verdict = lease_rules.verify_handoff(
            row,
            reference=item.reference,
            worker=item.worker,
            expires=item.expires,
            token=item.token,
            require_done=True,
        )
        if not verdict.ok:
            raise HTTPException(verdict.status, verdict.message)
        claimable = lease_rules.is_claimable(row)
        snapshot = dict(row)
    # 队列事务已经结束，登记库写入不再延长队列锁；接续本身不改写队列。
    sync = registry.confirm(
        item.reference,
        item.worker,
        snapshot["expires"],
        queue_row=snapshot,
        entry_id=item.entry_id,
        remark=item.remark,
    )
    result: dict[str, Any] = {
        "id": snapshot["id"],
        "reference": snapshot["reference"],
        "state": lease_rules.STATE_COMPLETED,
        "worker": snapshot["worker"],
        "expires": snapshot["expires"],
        "replayed": verdict.replayed,
        "claimable": claimable,
        "requeued": False,
        "registry": sync,
    }
    return result


@router.get("/handoff/{reference}")
def inspect_handoff(reference: str):
    """接续前必须看见的真实状态：队列事实 + 登记端同号确认。"""
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (reference,)
        ).fetchone()
    if row is None:
        raise HTTPException(404, lease_rules.NOT_FOUND_MESSAGE)
    record = lease_rules.handoff_record(row)
    record["registry"] = registry.reconcile(reference)
    return record


@router.post("/jobs/{job_id}/complete")
def complete(job_id: int, receipt: Receipt):
    """新完成入口：与旧完成接口沿用同一 409 约定和 60 秒租期。

    甲的原 token 到期或被乙接手后再用它交回，这里同样拒绝实际完成；已办结
    的确认重发仍找回同一回执。规则来自共享的 lease_rules，不另立一套判定。
    """
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        verdict = lease_rules.evaluate_ack(row, receipt.token)
        if not verdict.ok:
            raise HTTPException(verdict.status, verdict.message)
        if not row["done"]:
            conn.execute("UPDATE deliveries SET done=1 WHERE id=?", (job_id,))
        return verdict.receipt(job_id)
