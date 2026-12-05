"""租约规则：投递队列与租约登记共用的租期、交接和完成判定。

投递队列（``app.dispatch_feature``）负责实际领取和确认；租约登记
（``app.services.dispatch_lease``）负责台账确认。两边原先各自判断 60 秒
租期、领取方换班和完成状态；这里把这些判断收拢成一份纯规则，供实际队列
与登记确认共同调用。

本模块只处理数据，不访问任何数据库，因此可以同时运行在队列事务内和登记
事务内。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import time as clock
from typing import Any, Mapping


def field(row: Any, name: str, default: Any = None) -> Any:
    """读取一行记录的字段；同时兼容映射与 sqlite3.Row（后者没有 get）。"""
    try:
        if hasattr(row, "get"):
            return row.get(name, default)
        return row[name]
    except (KeyError, IndexError, TypeError):
        return default

# 旧队列约定：一次领取的租期为 60 秒，对外状态值保持不变。
LEASE_SECONDS = 60

STATE_CLAIMABLE = "待领取"
STATE_ACTIVE = "执行中"
STATE_COMPLETED = "已完成"

# 租约登记的状态值与基类动作规则保持一致。
REGISTRY_DRAFT = "草稿"
REGISTRY_PENDING = "待确认"
REGISTRY_CONFIRMED = "已确认"
REGISTRY_WITHDRAWN = "已撤回"

HTTP_OK = 200
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_UNAVAILABLE = 503

# 旧队列拒绝失效确认时使用的固定提示，新入口沿用同一约定。
LEASE_LOST_MESSAGE = "租约已失效，重新领取后确认"
TAKEN_OVER_MESSAGE = "投递已由其他领取方接手，原租约已失效"
NOT_COMPLETED_MESSAGE = "投递尚未确认完成，不能办理接续"
NOT_FOUND_MESSAGE = "未找到该投递号的真实交接记录"


def state_of(done: Any, expires: Any, now: float | None = None) -> str:
    """由完成标识和到期时刻得出对外状态，与旧队列的 public() 完全一致。"""
    if bool(done):
        return STATE_COMPLETED
    if not expires:
        return STATE_CLAIMABLE
    current = clock.time() if now is None else now
    return STATE_ACTIVE if float(expires) > current else STATE_CLAIMABLE


def lease_expiry(now: float | None = None) -> float:
    """新的租约到期时刻：旧队列的 60 秒租期。"""
    current = clock.time() if now is None else now
    return current + LEASE_SECONDS


def lease_is_active(expires: Any, now: float | None = None) -> bool:
    if expires is None:
        return False
    current = clock.time() if now is None else now
    return float(expires) > current


def is_claimable(row: Mapping[str, Any], now: float | None = None) -> bool:
    """旧领取接口的待派判定：未办结且租约已到期或尚未领取。"""
    if bool(field(row, "done")):
        return False
    expires = field(row, "expires")
    if expires is None:
        return True
    current = clock.time() if now is None else now
    return float(expires) <= current


def token_matches(stored: Any, presented: Any) -> bool:
    """旧队列按 token 判定确认权；空 token 一律不匹配。"""
    return bool(stored) and stored == presented


def parse_expiry(value: Any) -> float | None:
    """把登记端的到期字段（数字或时间文本）解析成秒级时间戳。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is None:
        for shape in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, shape)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def same_expiry(left: Any, right: Any, tolerance: float = 1.0) -> bool:
    """两个到期字段是否指向同一时刻；任一为空或无法核对时不匹配。

    租期以 60 秒为单位，秒级格式化产生的亚秒差异不应被当成另一轮租约。
    """
    if left is None or right is None:
        return False
    if isinstance(left, str) and not left.strip():
        return False
    if isinstance(right, str) and not right.strip():
        return False
    parsed_left = parse_expiry(left)
    parsed_right = parse_expiry(right)
    if parsed_left is not None and parsed_right is not None:
        return math.isclose(parsed_left, parsed_right, abs_tol=tolerance)
    return str(left).strip() == str(right).strip()


@dataclass(frozen=True)
class Verdict:
    """一次完成/接续判定的结果。ok=False 时 status 为 HTTP 409/404 等。"""

    ok: bool
    status: int
    message: str
    reason: str
    state: str | None = None
    replayed: bool = False

    def receipt(self, job_id: int) -> dict[str, Any]:
        return {"id": job_id, "state": STATE_COMPLETED}


def evaluate_ack(row: Mapping[str, Any], token: Any, now: float | None = None) -> Verdict:
    """旧完成接口的判定：token 一致或用已办结回执重放，否则 409。

    已办结的确认重发不受后来时间影响，仍能找回同一回执；尚未办结但租约
    已到期或 token 不一致时拒绝完成。
    """
    if not token_matches(field(row, "token"), token):
        return Verdict(False, HTTP_CONFLICT, LEASE_LOST_MESSAGE, "token")
    if bool(field(row, "done")):
        return Verdict(
            True, HTTP_OK, "", "already_completed", STATE_COMPLETED, replayed=True
        )
    if not lease_is_active(field(row, "expires"), now):
        return Verdict(False, HTTP_CONFLICT, LEASE_LOST_MESSAGE, "expired")
    return Verdict(True, HTTP_OK, "", "completed", STATE_COMPLETED)


def verify_handoff(
    row: Mapping[str, Any],
    *,
    reference: Any = None,
    worker: Any = None,
    expires: Any = None,
    token: Any = None,
    now: float | None = None,
    require_done: bool = True,
) -> Verdict:
    """按同一投递号、领取方和到期时刻核验一次交接。

    ``require_done=True`` 时只消费队列里已经生效的真实结果（办理接续）；
    ``require_done=False`` 时允许在仍然有效的租约上实际完成（新确认入口）。

    成功只可能来自与投递号精确匹配的记录，因此不会根据空台账放行第二
    个处理人，也不会把另一个编号的完成结果当作本号的证据。
    """
    if reference is not None and str(reference).strip():
        stored_reference = str(field(row, "reference") or "").strip()
        if stored_reference != str(reference).strip():
            return Verdict(False, HTTP_CONFLICT, NOT_FOUND_MESSAGE, "reference_mismatch")

    queue_worker = str(field(row, "worker") or "").strip()
    if not worker or not str(worker).strip() or not queue_worker:
        # 领取方为空时无法核验；空台账不能放行任何处理人。
        return Verdict(False, HTTP_CONFLICT, TAKEN_OVER_MESSAGE, "missing_worker")
    if queue_worker != str(worker).strip():
        return Verdict(False, HTTP_CONFLICT, TAKEN_OVER_MESSAGE, "worker_mismatch")

    expires_given = expires is not None and not (
        isinstance(expires, str) and not expires.strip()
    )
    if expires_given and not same_expiry(expires, field(row, "expires")):
        # 到期时刻不同说明这张租约已换过一轮，不能再按旧到期号交接。
        return Verdict(False, HTTP_CONFLICT, TAKEN_OVER_MESSAGE, "expiry_mismatch")

    if token is not None and str(token).strip():
        if not token_matches(field(row, "token"), str(token).strip()):
            return Verdict(False, HTTP_CONFLICT, LEASE_LOST_MESSAGE, "token")

    if bool(field(row, "done")):
        return Verdict(
            True, HTTP_OK, "", "already_completed", STATE_COMPLETED, replayed=True
        )
    if not lease_is_active(field(row, "expires"), now):
        return Verdict(False, HTTP_CONFLICT, LEASE_LOST_MESSAGE, "expired")
    if require_done:
        # 租约仍有效但队列没有办结记录：接续没有可消费的真实结果。
        return Verdict(False, HTTP_CONFLICT, NOT_COMPLETED_MESSAGE, "not_completed")
    return Verdict(True, HTTP_OK, "", "completed", STATE_COMPLETED)


def public_job(row: Mapping[str, Any], now: float | None = None) -> dict[str, Any]:
    """队列对外的投递卡片，字段与旧队列保持一致。"""
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state_of(field(row, "done"), field(row, "expires"), now),
        worker=field(row, "worker"),
    )


def handoff_record(row: Mapping[str, Any], now: float | None = None) -> dict[str, Any]:
    """按原投递号找回的真实交接记录，来源只认投递库。"""
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state_of(field(row, "done"), field(row, "expires"), now),
        worker=field(row, "worker"),
        token=field(row, "token"),
        expires=field(row, "expires"),
        done=bool(field(row, "done")),
        claimable=is_claimable(row, now),
    )


def registry_evidence(row: Mapping[str, Any]) -> dict[str, Any]:
    """登记端消费的可核对原租约结果。"""
    return {
        "来源": "投递库",
        "投递序号": field(row, "id"),
        "投递号": field(row, "reference"),
        "领取方": field(row, "worker"),
        "租约到期": field(row, "expires"),
        "完成标识": STATE_COMPLETED,
    }
