"""租约登记时间的时区迁移与兼容办理。

旧版租约表只保存“YYYY-MM-DD HH:MM”这样的墙上时间，到期判断实际上依赖服务器
所在时区。本模块把可核实的旧记录转换成 epoch 秒（带时区时刻），同时保留原来的
墙上时间字段，供旧客户端继续按任务号查询和续办。

关键约束：

* 有“派发秒数”（派发时刻的 epoch 秒）的记录，用派发秒数 + 租约时长得到到期秒数，
  墙上时间只作为显示；时区由“墙上时间 - 派发秒数”的偏移确定并单独记录。
* 只有墙上时间、但登记时区可核实的记录，按登记时区换算；当地时间若在夏令时
  回拨处对应两个实际时点，则标记“待补证”，绝不按服务器当前时区猜一个截止。
* 既没有派发秒数也没有时区的存量单保持原样，返回尚缺的依据；补证后才允许续办。
* 续约以“续约基准 + 目标到期时刻”为幂等键：同一次续约被重放（例如写成功但回包
  丢失、切换后恢复）只返回原轮次，不会再次叠加时长。
* 回执按该租约自己的有效轮次和到期秒数核验；墙上时间相同的另一条租约若实际
  到期秒数或时区不同，不会继承别人的延长授权。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import re
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.store import store

router = APIRouter(prefix="/api/lease", tags=["租约时间"])

# 租约记录上的迁移字段（与旧字段并存，旧字段原样保留）。
TZ_FIELD = "时区"
DISPATCH_SECONDS_FIELD = "派发秒数"
CLAIM_SECONDS_FIELD = "领取秒数"
EXPIRY_SECONDS_FIELD = "到期秒数"
ORIGINAL_EXPIRY_SECONDS_FIELD = "原始到期秒数"
ORIGINAL_EXPIRY_WALL_FIELD = "原始到期时间"
STATUS_FIELD = "时间迁移状态"
MISSING_FIELD = "尚缺依据"
CANDIDATES_FIELD = "候选到期秒数"
BASIS_FIELD = "到期依据"
ROUND_FIELD = "有效轮次"
RENEWALS_FIELD = "续约轮次"
TOKEN_FIELD = "令牌"

STATUS_MIGRATED = "已迁移"
STATUS_EVIDENCE = "待补证"

_WALL_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")
_OFFSET_RE = re.compile(r"^UTC([+-])(\d{2}):?(\d{2})$")
_DURATION_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(min|mins|m|分钟|h|hr|小时|s|秒)?$")


class EvidencePending(Exception):
    """记录缺少可核实的时区依据，调用方应原样展示尚缺的依据。"""

    def __init__(self, missing: list[str], candidates: list[int] | None = None):
        super().__init__("尚缺时区依据")
        self.missing = missing
        self.candidates = candidates or []


# ---------------------------------------------------------------------------
# 时间解析
# ---------------------------------------------------------------------------

def parse_wall(value: Any) -> datetime | None:
    """解析墙上时间；带偏移的 ISO 文本返回 aware datetime。"""
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed
        # fromisoformat 也接受纯日期；这里只接受含时刻的登记格式。
        if "T" in text or " " in text:
            return parsed
    except ValueError:
        pass
    for fmt in _WALL_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_zone(name: str | None) -> tzinfo | None:
    """解析 IANA 时区名或 UTC+08:00 形式的固定偏移。"""
    if not name:
        return None
    text = str(name).strip()
    match = _OFFSET_RE.match(text)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        return timezone(
            sign * timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))
        )
    if text.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        return ZoneInfo(text)
    except ZoneInfoNotFoundError:
        raise EvidencePending([f"无法识别的时区：{text}"])


def offset_label(seconds: int) -> str:
    hours, remainder = divmod(abs(int(seconds)), 3600)
    minutes = remainder // 60
    sign = "+" if seconds >= 0 else "-"
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def naive_seconds(value: datetime) -> int:
    """把墙上时间当作 UTC 读取，仅用于求偏移差，不代表真实时刻。"""
    return int(value.replace(tzinfo=timezone.utc).timestamp())


def resolve_wall(
    value: Any,
    zone_name: str | None,
    *,
    fold: int | None = None,
    accept_aware: bool = True,
) -> tuple[int, tzinfo | None, int]:
    """把墙上时间在指定时区解析为唯一的实际时刻。

    返回 (epoch秒, 使用的时区, UTC偏移秒)。若当地时间在夏令时回拨处对应两个
    实际时点且没有给出 fold，抛出 EvidencePending，不会擅自选择其中一个。
    """
    parsed = parse_wall(value)
    if parsed is None:
        raise EvidencePending(["无法解析的墙上时间：" + str(value)])
    if parsed.tzinfo is not None:
        if not accept_aware:
            raise EvidencePending(["该字段不接受带偏移的时间"])
        offset = int(parsed.utcoffset().total_seconds())
        return int(parsed.timestamp()), parsed.tzinfo, offset

    zone = parse_zone(zone_name)
    if zone is None:
        raise EvidencePending(["时区"])

    folded = {0: parsed.replace(tzinfo=zone, fold=0),
              1: parsed.replace(tzinfo=zone, fold=1)}
    candidates = sorted({int(moment.timestamp()) for moment in folded.values()})
    if fold is not None:
        moment = folded[int(fold)]
    elif len(candidates) > 1:
        raise EvidencePending(
            ["当地时间对应两个实际时点，需补夏令时折叠（fold）或 UTC 偏移"],
            candidates,
        )
    else:
        moment = folded[0]
    offset = int(moment.utcoffset().total_seconds())
    return int(moment.timestamp()), zone, offset


def wall_text(seconds: int, zone: tzinfo | None, like: Any = None) -> str:
    """按记录原有的显示精度把 epoch 秒还原成墙上时间。"""
    moment = datetime.fromtimestamp(int(seconds), zone or timezone.utc)
    fmt = "%Y-%m-%d %H:%M"
    original = str(like or "")
    if len(original) >= 19 and original[10] == " ":
        fmt = "%Y-%m-%d %H:%M:%S"
    return moment.strftime(fmt)


def parse_duration_seconds(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value * 60) if value < 1000 else int(value)
    match = _DURATION_RE.match(str(value).strip().casefold())
    if not match:
        return None
    amount = float(match.group(1))
    unit = match.group(2) or "min"
    if unit in ("h", "hr", "小时"):
        amount *= 3600
    elif unit in ("s", "秒"):
        pass
    else:
        amount *= 60
    return int(amount)


def _usable_seconds(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 迁移推导
# ---------------------------------------------------------------------------

@dataclass
class Derivation:
    status: str
    values: dict[str, Any]
    missing: list[str]
    candidates: list[int]

    @property
    def expiry_seconds(self) -> int | None:
        return _usable_seconds(self.values.get(EXPIRY_SECONDS_FIELD))


def _zone_hint(zone_name: str | None, zone: tzinfo | None) -> str | None:
    if zone_name:
        return str(zone_name)
    if zone is not None:
        offset = int(zone.utcoffset(datetime.now(timezone.utc)).total_seconds())
        return offset_label(offset)
    return None


def _registered_offset(at: datetime, zone_name: str | None) -> int | None:
    """在某一具体时刻上取登记时区的 UTC 偏移；固定偏移与 IANA 时区都适用。"""
    if zone_name is None:
        return None
    zone = parse_zone(zone_name)
    if zone is None:
        return None
    try:
        return int(zone.utcoffset(at.replace(tzinfo=None)).total_seconds())
    except (ValueError, OverflowError):
        return None


def derive(row: dict[str, Any]) -> Derivation:
    """从旧字段推导到期秒数；不写库、不读取服务器本地时区。"""
    expiry_wall = row.get("到期时间")
    claim_wall = row.get("领取时间")
    zone_name = row.get(TZ_FIELD)
    dispatch_seconds = _usable_seconds(row.get(DISPATCH_SECONDS_FIELD))
    duration_seconds = parse_duration_seconds(row.get("租约时长"))

    claim = parse_wall(claim_wall)
    expiry = parse_wall(expiry_wall)
    if duration_seconds is None and claim is not None and expiry is not None \
            and claim.tzinfo is None and expiry.tzinfo is None:
        duration_seconds = int((expiry - claim).total_seconds())

    # 1) 派发秒数是可核实的锚点，到期时刻与时区无关。
    if dispatch_seconds is not None:
        if duration_seconds is None:
            return Derivation(
                STATUS_EVIDENCE, {}, ["租约时长或可核对的领取/到期墙上时间"], [],
            )
        target = dispatch_seconds + duration_seconds
        values: dict[str, Any] = {
            CLAIM_SECONDS_FIELD: dispatch_seconds,
            EXPIRY_SECONDS_FIELD: target,
            ORIGINAL_EXPIRY_SECONDS_FIELD: target,
            ORIGINAL_EXPIRY_WALL_FIELD: expiry_wall,
            ROUND_FIELD: int(row.get(ROUND_FIELD) or 1),
        }
        if claim is not None and claim.tzinfo is None:
            # 偏移只由“墙上时间 - 派发秒数”求得，不引入服务器时区：
            # epoch = 墙上时间按 UTC 读取 - 偏移，故 偏移 = 墙上时间 - epoch。
            derived_offset = naive_seconds(claim) - dispatch_seconds
            if expiry is not None and expiry.tzinfo is None and duration_seconds is not None:
                wall_span = int((expiry - claim).total_seconds())
                if wall_span != duration_seconds:
                    return Derivation(
                        STATUS_EVIDENCE, {},
                        [f"墙上时间跨度 {wall_span} 秒与租约时长 {duration_seconds} 秒不一致"],
                        [],
                    )
            derived_zone = offset_label(derived_offset)
            if zone_name:
                # 校验登记时区：偏移要匹配，并且按登记时区换算出的时刻必须与派发秒数
                # 锚定的时刻一致；否则即使偏移数字相同也不能把它当作可核实。
                try:
                    resolved_claim, _, registered_offset = resolve_wall(claim_wall, zone_name)
                except EvidencePending as pending:
                    return Derivation(STATUS_EVIDENCE, {}, pending.missing, pending.candidates)
                if registered_offset != derived_offset \
                        or resolved_claim != dispatch_seconds:
                    return Derivation(
                        STATUS_EVIDENCE, {},
                        [f"登记时区 {zone_name} 与派发秒数不一致"],
                        [],
                    )
                values[TZ_FIELD] = str(zone_name)
                values[BASIS_FIELD] = {
                    "类型": "派发秒数",
                    "派发秒数": dispatch_seconds,
                    "租约时长秒": duration_seconds,
                    "时区": str(zone_name),
                }
            else:
                values[TZ_FIELD] = derived_zone
                values[BASIS_FIELD] = {
                    "类型": "派发秒数",
                    "派发秒数": dispatch_seconds,
                    "租约时长秒": duration_seconds,
                    "偏移": derived_zone,
                    "说明": "时区由派发秒数与领取墙上时间的偏移推得",
                }
        else:
            # 领取墙上时间缺失或本身带偏移：只记录秒数依据。
            values[TZ_FIELD] = str(zone_name) if zone_name else None
            values[BASIS_FIELD] = {
                "类型": "派发秒数",
                "派发秒数": dispatch_seconds,
                "租约时长秒": duration_seconds,
            }
        return Derivation(STATUS_MIGRATED, values, [], [])

    # 2) 没有派发秒数时，只有登记时区可核实才允许换算墙上时间。
    if not zone_name:
        return Derivation(
            STATUS_EVIDENCE, {},
            ["派发秒数或登记时区（缺少可核实的当地时区，不能按服务器当前时区推断截止）"],
            [],
        )
    if expiry is None:
        return Derivation(STATUS_EVIDENCE, {}, ["到期时间"], [])

    try:
        expiry_seconds, zone, offset = resolve_wall(expiry_wall, zone_name)
        claim_seconds, claim_zone, claim_offset = (None, zone, None)
        if claim_wall:
            claim_seconds, claim_zone, claim_offset = resolve_wall(claim_wall, zone_name)
    except EvidencePending as pending:
        return Derivation(
            STATUS_EVIDENCE, {}, pending.missing, pending.candidates,
        )

    if claim_seconds is not None and duration_seconds is not None \
            and expiry_seconds - claim_seconds != duration_seconds:
        return Derivation(
            STATUS_EVIDENCE, {},
            [f"时区 {zone_name} 下到期秒数与租约时长不一致"],
            [],
        )
    values = {
        EXPIRY_SECONDS_FIELD: expiry_seconds,
        ORIGINAL_EXPIRY_SECONDS_FIELD: expiry_seconds,
        ORIGINAL_EXPIRY_WALL_FIELD: expiry_wall,
        TZ_FIELD: str(zone_name),
        ROUND_FIELD: int(row.get(ROUND_FIELD) or 1),
        BASIS_FIELD: {
            "类型": "登记时区",
            "时区": str(zone_name),
            "偏移": offset_label(offset),
        },
    }
    if claim_seconds is not None:
        values[CLAIM_SECONDS_FIELD] = claim_seconds
    return Derivation(STATUS_MIGRATED, values, [], [])


def _apply_derivation(row: dict[str, Any], derivation: Derivation) -> bool:
    changed = False
    if derivation.status == STATUS_MIGRATED:
        for field, value in derivation.values.items():
            if row.get(field) != value:
                row[field] = value
                changed = True
        for field in (MISSING_FIELD, CANDIDATES_FIELD):
            if field in row:
                row.pop(field)
                changed = True
        if row.get(STATUS_FIELD) != STATUS_MIGRATED:
            row[STATUS_FIELD] = STATUS_MIGRATED
            changed = True
    else:
        missing = derivation.missing
        candidates = derivation.candidates
        if row.get(STATUS_FIELD) != STATUS_EVIDENCE:
            row[STATUS_FIELD] = STATUS_EVIDENCE
            changed = True
        if row.get(MISSING_FIELD) != missing:
            row[MISSING_FIELD] = missing
            changed = True
        if candidates and row.get(CANDIDATES_FIELD) != candidates:
            row[CANDIDATES_FIELD] = candidates
            changed = True
        elif not candidates and CANDIDATES_FIELD in row:
            row.pop(CANDIDATES_FIELD)
            changed = True
        # 待补证的记录绝不能被填入到期秒数：保持旧显示原样。
        for field in (EXPIRY_SECONDS_FIELD,):
            row.pop(field, None)
    return changed


def migrate_rows() -> dict[str, Any]:
    """逐条迁移租约登记；幂等，可重复运行。"""
    with store.edit("lease") as _:
        rows = store.rows("lease")
        migrated, pending = [], []
        changed = False
        for row in rows:
            if _usable_seconds(row.get(EXPIRY_SECONDS_FIELD)) is not None \
                    and row.get(STATUS_FIELD) == STATUS_MIGRATED:
                report = _report(row)
                migrated.append(report)
                continue
            derivation = derive(row)
            changed = _apply_derivation(row, derivation) or changed
            (migrated if derivation.status == STATUS_MIGRATED else pending).append(
                _report(row)
            )
        return {
            "ok": True,
            "total": len(rows),
            "migrated_count": len(migrated),
            "pending_count": len(pending),
            "changed": changed,
            "migrated": migrated,
            "pending": pending,
        }


def _report(row: dict[str, Any]) -> dict[str, Any]:
    expiry = _usable_seconds(row.get(EXPIRY_SECONDS_FIELD))
    zone_name = row.get(TZ_FIELD)
    result = {
        "id": row.get("id"),
        "task_id": row.get("任务编号"),
        "time_status": row.get(STATUS_FIELD),
        "legacy_wall_time": {
            "领取时间": row.get("领取时间"),
            "到期时间": row.get("到期时间"),
        },
        "timezone": zone_name,
        "dispatch_seconds": _usable_seconds(row.get(DISPATCH_SECONDS_FIELD)),
        "effective_expiry_seconds": expiry,
        "effective_expiry_readable": (
            wall_text(expiry, parse_zone(zone_name), like=row.get("到期时间"))
            if expiry is not None else None
        ),
        "round": int(row.get(ROUND_FIELD) or 1),
        "evidence": row.get(BASIS_FIELD),
        "missing_evidence": row.get(MISSING_FIELD, []),
        "candidate_expiry_seconds": row.get(CANDIDATES_FIELD, []),
    }
    return result


def migrate_record(row: dict[str, Any]) -> dict[str, Any]:
    """对单条记录做内存迁移（不写库），供查询兼容入口使用。"""
    if _usable_seconds(row.get(EXPIRY_SECONDS_FIELD)) is None:
        _apply_derivation(row, derive(row))
    return row


# ---------------------------------------------------------------------------
# 兼容查询：按原任务号
# ---------------------------------------------------------------------------

def _find_lease(task_id: str | None, lease_id: int | None) -> dict[str, Any]:
    rows = store.rows("lease")
    if lease_id is not None:
        row = next((item for item in rows if int(item.get("id", 0)) == int(lease_id)), None)
    elif task_id:
        row = next((item for item in rows if str(item.get("任务编号")) == str(task_id)), None)
    else:
        row = None
    if row is None:
        raise HTTPException(404, detail="租约记录不存在")
    return row


def _compat_view(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    expiry = _usable_seconds(row.get(EXPIRY_SECONDS_FIELD))
    result["effective_expiry_seconds"] = expiry
    result["round"] = int(row.get(ROUND_FIELD) or 1)
    if expiry is not None:
        zone_name = row.get(TZ_FIELD)
        result["effective_expiry_readable"] = wall_text(
            expiry, parse_zone(zone_name), like=row.get(ORIGINAL_EXPIRY_WALL_FIELD)
            or row.get("到期时间"))
        result["到期秒数"] = expiry
        result["有效轮次"] = result["round"]
    result["missing_evidence"] = row.get(MISSING_FIELD, [])
    return result


@router.post("/migrate")
def migrate() -> dict[str, Any]:
    """把存量租约登记的墙上时间迁移为带时区时刻。"""
    return migrate_rows()


@router.get("/by-task/{task_id}")
def get_by_task(task_id: str) -> dict[str, Any]:
    """兼容入口：旧客户端按原任务号查询，同时能看到新秒数与有效轮次。"""
    row = store_lease_view(task_id)
    return _compat_view(row)


@router.get("/task/{task_id}")
def get_by_task_alias(task_id: str) -> dict[str, Any]:
    """兼容入口的别名，供仍使用 task 路径的旧页面回退使用。"""
    return _compat_view(store_lease_view(task_id))


def store_lease_view(task_id: str) -> dict[str, Any]:
    row = _find_lease(task_id, None)
    migrate_record(row)
    return row


# ---------------------------------------------------------------------------
# 补证
# ---------------------------------------------------------------------------

class EvidenceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    task_id: str | None = Field(default=None, alias="任务编号")
    lease_id: int | None = None
    dispatch_seconds: int | None = Field(default=None, alias="派发秒数")
    timezone: str | None = Field(default=None, alias="时区")
    fold: int | None = Field(default=None, ge=0, le=1)
    basis: str | None = Field(default=None, alias="依据")


@router.post("/evidence")
def add_evidence(req: EvidenceRequest) -> dict[str, Any]:
    """为未知时区或夏令时歧义的存量单补证；补证成功后才可续办。"""
    with store.edit("lease") as _:
        row = _find_lease(req.task_id, req.lease_id)
        if req.dispatch_seconds is not None:
            row[DISPATCH_SECONDS_FIELD] = int(req.dispatch_seconds)
        if req.timezone:
            row[TZ_FIELD] = req.timezone
        if req.fold is not None:
            row["fold"] = int(req.fold)
        if req.basis:
            row["补证依据"] = req.basis
        derivation = derive(row)
        if derivation.status != STATUS_MIGRATED:
            _apply_derivation(row, derivation)
            raise HTTPException(
                409,
                detail={
                    "error": "补证后仍有缺口，未写入到期时刻",
                    "missing": derivation.missing,
                    "candidates": derivation.candidates,
                },
            )
        _apply_derivation(row, derivation)
        return {"ok": True, "lease": _compat_view(row)}


# ---------------------------------------------------------------------------
# 续约（幂等）
# ---------------------------------------------------------------------------

class RenewRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    task_id: str | None = Field(default=None, alias="任务编号")
    lease_id: int | None = None
    token: str | None = Field(default=None, alias="令牌")
    from_time: str | None = Field(default=None, alias="from")
    to_time: str | None = Field(default=None, alias="to")
    duration_minutes: int | None = Field(default=None, ge=1)
    timezone: str | None = Field(default=None, alias="时区")
    submitted_at: str | None = Field(default=None, alias="提交时间")
    request_id: str | None = Field(default=None, alias="续约请求号")


def _zone_for(row: dict[str, Any], requested: str | None) -> str | None:
    registered = row.get(TZ_FIELD)
    if requested:
        if registered and str(registered) != str(requested):
            raise HTTPException(
                409,
                detail={
                    "error": "请求时区与登记时区不一致，不能重解释旧记录",
                    "registered_timezone": registered,
                    "requested_timezone": requested,
                },
            )
        return requested
    return registered


def _require_migrated(row: dict[str, Any]) -> int:
    expiry = _usable_seconds(row.get(EXPIRY_SECONDS_FIELD))
    if expiry is None or row.get(STATUS_FIELD) != STATUS_MIGRATED:
        migrate_record(row)
        expiry = _usable_seconds(row.get(EXPIRY_SECONDS_FIELD))
    if expiry is None:
        raise HTTPException(
            409,
            detail={
                "error": "尚缺时区依据，不能推断截止时刻，也不能按服务器当前时区猜一个截止",
                "missing": row.get(MISSING_FIELD, []),
                "candidates": row.get(CANDIDATES_FIELD, []),
            },
        )
    return expiry


@router.post("/renew")
def renew(req: RenewRequest) -> dict[str, Any]:
    """按原任务号续办；以（续约基准, 目标到期秒数）幂等，重放不叠加时长。"""
    task_id = req.task_id
    with store.edit("lease") as _:
        row = _find_lease(task_id, req.lease_id)
        task_id = row.get("任务编号")
        if req.token:
            registered = row.get(TOKEN_FIELD)
            if registered and str(registered) != str(req.token):
                raise HTTPException(409, detail="租约令牌与该任务不匹配")

        current = _require_migrated(row)
        original = _usable_seconds(row.get(ORIGINAL_EXPIRY_SECONDS_FIELD)) or current
        original_wall = row.get(ORIGINAL_EXPIRY_WALL_FIELD) or row.get("到期时间")
        zone_name = _zone_for(row, req.timezone)
        zone = parse_zone(zone_name)
        fold = row.get("fold")
        if not zone_name:
            raise HTTPException(
                409,
                detail={"error": "缺少登记时区，无法解析续约目标时刻",
                        "missing": row.get(MISSING_FIELD, ["时区"])},
            )

        # 续约基准：显式 from 必须落在已登记的有效轮次边界上，避免张冠李戴。
        boundaries = {original, current}
        for entry in row.get(RENEWALS_FIELD, []) or []:
            for field in ("from_seconds", "to_seconds"):
                value = _usable_seconds(entry.get(field))
                if value is not None:
                    boundaries.add(value)
        if req.from_time:
            try:
                base, _, _ = resolve_wall(req.from_time, zone_name, fold=fold)
            except EvidencePending as pending:
                raise HTTPException(
                    409, detail={"error": "续约基准无法解析", "missing": pending.missing,
                                 "candidates": pending.candidates})
            if base not in boundaries:
                raise HTTPException(
                    409,
                    detail={"error": "续约基准不属于该租约已登记的有效轮次",
                            "from_seconds": base, "registered_boundaries": sorted(boundaries)},
                )
        else:
            base = original

        # 目标到期时刻：显式 to 优先，其次时长；时长从基准起算，不从“现在”起算。
        if req.to_time:
            try:
                target, _, _ = resolve_wall(req.to_time, zone_name, fold=fold)
            except EvidencePending as pending:
                raise HTTPException(
                    409, detail={"error": "目标到期时刻无法解析", "missing": pending.missing,
                                 "candidates": pending.candidates})
        elif req.duration_minutes:
            target = base + int(req.duration_minutes) * 60
        else:
            raise HTTPException(422, detail="需要 to 目标到期时刻或 duration_minutes")

        try:
            submitted_seconds, _, _ = resolve_wall(
                req.submitted_at, zone_name, fold=fold) if req.submitted_at else (None, None, 0)
        except EvidencePending as pending:
            raise HTTPException(
                409, detail={"error": "提交时间无法解析", "missing": pending.missing,
                             "candidates": pending.candidates})

        renewals = list(row.get(RENEWALS_FIELD, []) or [])
        for entry in renewals:
            if _usable_seconds(entry.get("from_seconds")) == base \
                    and _usable_seconds(entry.get("to_seconds")) == target:
                # 同一次续约被重放（回包丢失后的恢复）：返回原轮次及其目标秒数，
                # 不再加时长，也不把后续轮次的到期秒数算到这次授权上。
                return _renew_response(row, req, entry["round"], applied=False,
                                       replayed=True, effective=target)

        if target == current:
            return _renew_response(row, req, int(row.get(ROUND_FIELD) or 1), applied=False,
                                   replayed=True, effective=current,
                                   reason="目标到期时刻已是当前有效轮次，未重复延长")
        if target < current:
            raise HTTPException(
                409,
                detail={"error": "目标到期时刻早于当前有效截止", "target_seconds": target,
                        "effective_expiry_seconds": current},
            )
        if target <= base:
            raise HTTPException(422, detail="目标到期时刻必须晚于续约基准")

        new_round = max([int(row.get(ROUND_FIELD) or 1)]
                        + [int(entry.get("round") or 0) for entry in renewals]) + 1
        entry = {
            "round": new_round,
            "from_seconds": base,
            "to_seconds": target,
            "duration_seconds": target - base,
            "request_id": req.request_id,
            "submitted_at_seconds": submitted_seconds,
            "submitted_wall": (wall_text(submitted_seconds, zone, like=row.get("领取时间"))
                               if submitted_seconds is not None else None),
            "applied": True,
        }
        renewals.append(entry)
        row[RENEWALS_FIELD] = renewals
        row[ROUND_FIELD] = new_round
        row[EXPIRY_SECONDS_FIELD] = target
        row[ORIGINAL_EXPIRY_SECONDS_FIELD] = original
        row[ORIGINAL_EXPIRY_WALL_FIELD] = original_wall
        row["到期时间"] = wall_text(target, zone, like=row.get("到期时间"))
        row["是否续约"] = "是"
        row[STATUS_FIELD] = STATUS_MIGRATED
        return _renew_response(row, req, new_round, applied=True, replayed=False,
                               effective=target)


def _renew_response(row: dict[str, Any], req: RenewRequest, round_number: int,
                    *, applied: bool, replayed: bool, effective: int,
                    reason: str | None = None) -> dict[str, Any]:
    zone_name = row.get(TZ_FIELD)
    zone = parse_zone(zone_name)
    return {
        "ok": True,
        "task_id": row.get("任务编号"),
        "applied": applied,
        "replayed": replayed,
        "round": round_number,
        "effective_expiry_seconds": effective,
        "effective_expiry_readable": wall_text(effective, zone, like=row.get("到期时间")),
        "timezone": zone_name,
        "legacy_display": {
            "到期时间": row.get("到期时间"),
            "租约时长": row.get("租约时长"),
            "是否续约": row.get("是否续约"),
        },
        "renewals": row.get(RENEWALS_FIELD, []) or [],
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# 回执
# ---------------------------------------------------------------------------

class AckRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    task_id: str | None = Field(default=None, alias="任务编号")
    lease_id: int | None = None
    token: str | None = Field(default=None, alias="令牌")
    at: str | None = Field(default=None, alias="回执时间")
    at_seconds: int | None = Field(default=None, alias="回执秒数")
    round: int | None = Field(default=None, alias="轮次")
    result: str = Field(default="完成", alias="结果")
    summary: str = Field(default="", alias="摘要")


@router.post("/ack")
def acknowledge(req: AckRequest) -> dict[str, Any]:
    """以原租约提交业务回执：按该租约已生效的轮次核验到期秒数。"""
    with store.edit("lease") as _:
        row = _find_lease(req.task_id, req.lease_id)
        if req.token:
            registered = row.get(TOKEN_FIELD)
            if registered and str(registered) != str(req.token):
                raise HTTPException(409, detail="租约令牌与该任务不匹配")

        effective = _require_migrated(row)
        zone_name = row.get(TZ_FIELD)
        if not zone_name:
            raise HTTPException(
                409,
                detail={"error": "缺少登记时区，无法解析回执时刻",
                        "missing": row.get(MISSING_FIELD, ["时区"])},
            )
        zone = parse_zone(zone_name)
        fold = row.get("fold")
        if req.at_seconds is not None:
            receipt_seconds = int(req.at_seconds)
        else:
            try:
                receipt_seconds, _, _ = resolve_wall(req.at, zone_name, fold=fold)
            except EvidencePending as pending:
                raise HTTPException(
                    409, detail={"error": "回执时间无法解析", "missing": pending.missing,
                                 "candidates": pending.candidates})

        current_round = int(row.get(ROUND_FIELD) or 1)
        lineage = {1, current_round}
        lineage.update(int(entry.get("round") or 0)
                       for entry in row.get(RENEWALS_FIELD, []) or [])
        if req.round is not None and int(req.round) not in lineage:
            raise HTTPException(
                409,
                detail={"error": "回执轮次不属于该租约的有效轮次",
                        "requested_round": int(req.round),
                        "effective_round": current_round},
            )

        # 授权绑定在本租约记录上：即使墙上时间相同，别的租约有自己的到期秒数。
        if receipt_seconds > effective:
            raise HTTPException(
                409,
                detail={
                    "error": "租约已过期",
                    "receipt_seconds": receipt_seconds,
                    "effective_expiry_seconds": effective,
                    "effective_expiry_readable": wall_text(
                        effective, zone, like=row.get("到期时间")),
                    "effective_round": current_round,
                    "timezone": zone_name,
                },
            )

        row["状态"] = "已完成"
        row["pending"] = False
        row["回执秒数"] = receipt_seconds
        row["回执时间"] = wall_text(receipt_seconds, zone, like=row.get("领取时间"))
        row["回执结果"] = req.result
        row["回执摘要"] = req.summary
        return {
            "ok": True,
            "task_id": row.get("任务编号"),
            "status": "已完成",
            "receipt_seconds": receipt_seconds,
            "receipt_round": req.round,
            "effective_round": current_round,
            "effective_expiry_seconds": effective,
            "effective_expiry_readable": wall_text(effective, zone, like=row.get("到期时间")),
            "basis": "按已生效的延长办理" if current_round > (req.round or 1) else "按当前有效轮次办理",
            "timezone": zone_name,
        }
