"""双体力池实时推算与服务器时区日/周重置日程引擎（纯本地离线时间推算，零内存读取）。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from silver_palace.config_loader import DefaultChecklistTask, ServerResetRules, StaminaPoolRule
from silver_palace.models.schema import (
    ChecklistCategory,
    ChecklistItemState,
    StaminaPoolState,
    parse_utc_iso8601,
    validate_iana_timezone,
)

OVERFLOW_WARN_THRESHOLD_SECONDS: int = 2 * 3600  # 距回满不足 2 小时触发即将溢出提醒


@dataclass(frozen=True, slots=True)
class ServerCycleSnapshot:
    """严格基于账号 server_timezone 推算出的服务器时钟、日/周周期键与重置倒计时。"""

    server_timezone: str
    server_now_str: str
    daily_cycle_key: str
    weekly_cycle_key: str
    seconds_to_daily_reset: int
    seconds_to_weekly_reset: int
    next_daily_reset_str: str
    next_weekly_reset_str: str


@dataclass(frozen=True, slots=True)
class StaminaProjection:
    """单个体力池（活力 / 闲暇时间）的实时推算结果。"""

    pool_key: str
    display_name: str
    max_value: int
    regen_minutes: int
    stage_cost: int
    refill_item_name: str
    refill_item_amount: int
    description: str
    has_anchor: bool
    recorded_value: int
    recorded_at_utc: str | None
    current_value: int
    is_capped: bool
    seconds_to_next_point: int
    seconds_to_full: int
    full_at_utc: str | None
    full_at_server_str: str
    remaining_stages: int
    overflow_warning: bool


@dataclass(frozen=True, slots=True)
class EvaluatedChecklistItem:
    """融合默认配置与账号持久化进度的日常/周常清单条目（跨周期自动清零重置）。"""

    task_key: str
    title: str
    category: ChecklistCategory
    description: str
    is_custom: bool
    completed: bool
    completed_at_utc: str | None
    sort_order: int


def format_duration_cn(seconds: int) -> str:
    """将剩余秒数格式化为紧凑易读的中文倒计时。"""
    secs = max(0, int(seconds))
    days, rem = divmod(secs, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, sec = divmod(rem, 60)
    if days > 0:
        return f"{days} 天 {hours:02d} 小时 {minutes:02d} 分"
    if hours > 0:
        return f"{hours} 小时 {minutes:02d} 分 {sec:02d} 秒"
    if minutes > 0:
        return f"{minutes} 分 {sec:02d} 秒"
    return f"{sec} 秒"


def _local_reset_utc(day: date, hour: int, minute: int, tz: ZoneInfo) -> datetime:
    """构造服务器某自然日的重置瞬间并转为 UTC（fold=0，安全免疫 DST 秋季回拨与春季跳变）。"""
    return datetime(day.year, day.month, day.day, hour, minute, 0, tzinfo=tz, fold=0).astimezone(
        UTC
    )


def compute_server_cycles(
    now_utc: datetime,
    server_timezone: str,
    reset_rules: ServerResetRules,
) -> ServerCycleSnapshot:
    """严格按账号 server_timezone（隔离本机 OS 时区）计算当前日/周周期键与下次重置倒计时。

    基于精确 UTC 重置瞬间单调比较，在欧美夏令时（DST）春季跳变与秋季回拨期间永不回退或卡 0 秒。
    """
    tz_name = validate_iana_timezone(server_timezone)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)
    else:
        now_utc = now_utc.astimezone(UTC)

    tz = ZoneInfo(tz_name)
    server_now = now_utc.astimezone(tz)
    h = reset_rules.daily_reset_hour
    m = reset_rules.daily_reset_minute

    # 按 UTC 瞬间精确界定当前所属游戏日周期，确保单调递增且 next_daily_utc > now_utc
    candidate_day = server_now.date()
    today_reset_utc = _local_reset_utc(candidate_day, h, m, tz)
    if now_utc < today_reset_utc:
        daily_date = candidate_day - timedelta(days=1)
        next_daily_utc = today_reset_utc
    else:
        daily_date = candidate_day
        next_daily_utc = _local_reset_utc(candidate_day + timedelta(days=1), h, m, tz)
        if next_daily_utc <= now_utc:
            daily_date = candidate_day + timedelta(days=1)
            next_daily_utc = _local_reset_utc(daily_date + timedelta(days=1), h, m, tz)

    daily_cycle_key = daily_date.isoformat()

    # 周周期按 weekly_reset_weekday（默认周一=0）对齐起点日期，生成稳定的 YYYY-Www 键
    days_since_week_start = (daily_date.weekday() - reset_rules.weekly_reset_weekday) % 7
    week_start_date = daily_date - timedelta(days=days_since_week_start)
    iso_year, iso_week, _ = week_start_date.isocalendar()
    weekly_cycle_key = f"{iso_year:04d}-W{iso_week:02d}"

    next_weekly_utc = _local_reset_utc(week_start_date + timedelta(days=7), h, m, tz)
    next_daily_local = next_daily_utc.astimezone(tz)
    next_weekly_local = next_weekly_utc.astimezone(tz)

    sec_to_daily = max(0, int((next_daily_utc - now_utc).total_seconds()))
    sec_to_weekly = max(0, int((next_weekly_utc - now_utc).total_seconds()))

    return ServerCycleSnapshot(
        server_timezone=tz_name,
        server_now_str=server_now.strftime("%Y-%m-%d %H:%M:%S"),
        daily_cycle_key=daily_cycle_key,
        weekly_cycle_key=weekly_cycle_key,
        seconds_to_daily_reset=sec_to_daily,
        seconds_to_weekly_reset=sec_to_weekly,
        next_daily_reset_str=next_daily_local.strftime("%m-%d %H:%M"),
        next_weekly_reset_str=next_weekly_local.strftime("%m-%d %H:%M"),
    )


def compute_stamina_projection(
    rule: StaminaPoolRule,
    state: StaminaPoolState | None,
    *,
    now_utc: datetime,
    server_timezone: str,
) -> StaminaProjection:
    """根据最近一次校准锚点实时推算当前体力值、下 1 点倒计时、回满时刻与溢出预警。"""
    tz_name = validate_iana_timezone(server_timezone)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)
    else:
        now_utc = now_utc.astimezone(UTC)
    tz = ZoneInfo(tz_name)

    if state is None:
        return StaminaProjection(
            pool_key=rule.pool_key,
            display_name=rule.display_name,
            max_value=rule.max_value,
            regen_minutes=rule.regen_minutes,
            stage_cost=rule.stage_cost,
            refill_item_name=rule.refill_item_name,
            refill_item_amount=rule.refill_item_amount,
            description=rule.description,
            has_anchor=False,
            recorded_value=0,
            recorded_at_utc=None,
            current_value=0,
            is_capped=False,
            seconds_to_next_point=0,
            seconds_to_full=0,
            full_at_utc=None,
            full_at_server_str="尚未校准（请先输入游戏内当前数值）",
            remaining_stages=0,
            overflow_warning=False,
        )

    anchor_dt = parse_utc_iso8601(state.recorded_at)
    elapsed_s = max(0.0, (now_utc - anchor_dt).total_seconds())
    regen_s = max(1, rule.regen_minutes) * 60
    safe_stage_cost = max(1, rule.stage_cost)

    if state.recorded_value >= rule.max_value:
        # 达上限或使用稳定剂溢出后自然回体停涨，保留真实校准值与校准时间戳不漂移
        current_val = state.recorded_value
        is_capped = True
        sec_to_next = 0
        sec_to_full = 0
        full_at_utc: str | None = state.recorded_at
        full_at_str = "已回满（停止自然恢复）"
        overflow_warn = True
    else:
        gained = int(elapsed_s // regen_s)
        current_val = min(rule.max_value, state.recorded_value + gained)
        if current_val >= rule.max_value:
            is_capped = True
            sec_to_next = 0
            sec_to_full = 0
            needed_pts = rule.max_value - state.recorded_value
            full_dt = anchor_dt + timedelta(seconds=needed_pts * regen_s)
            full_at_utc = full_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            full_at_str = f"已回满（{full_dt.astimezone(tz).strftime('%m-%d %H:%M')} 已满）"
            overflow_warn = True
        else:
            is_capped = False
            rem_into_point = elapsed_s - (gained * regen_s)
            sec_to_next = max(1, math.ceil(regen_s - rem_into_point))
            missing_after_next = rule.max_value - current_val - 1
            sec_to_full = sec_to_next + missing_after_next * regen_s
            full_dt = now_utc + timedelta(seconds=sec_to_full)
            full_at_utc = full_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            full_local = full_dt.astimezone(tz)
            now_local = now_utc.astimezone(tz)
            day_diff = (full_local.date() - now_local.date()).days
            if day_diff == 0:
                day_prefix = "今日 "
            elif day_diff == 1:
                day_prefix = "明日 "
            else:
                day_prefix = f"{full_local.strftime('%m-%d')} "
            full_at_str = f"预计 {day_prefix}{full_local.strftime('%H:%M')} 回满"
            overflow_warn = sec_to_full <= OVERFLOW_WARN_THRESHOLD_SECONDS

    return StaminaProjection(
        pool_key=rule.pool_key,
        display_name=rule.display_name,
        max_value=rule.max_value,
        regen_minutes=rule.regen_minutes,
        stage_cost=rule.stage_cost,
        refill_item_name=rule.refill_item_name,
        refill_item_amount=rule.refill_item_amount,
        description=rule.description,
        has_anchor=True,
        recorded_value=state.recorded_value,
        recorded_at_utc=state.recorded_at,
        current_value=current_val,
        is_capped=is_capped,
        seconds_to_next_point=sec_to_next,
        seconds_to_full=sec_to_full,
        full_at_utc=full_at_utc,
        full_at_server_str=full_at_str,
        remaining_stages=current_val // safe_stage_cost,
        overflow_warning=overflow_warn,
    )


def adjust_stamina_value(
    projection: StaminaProjection,
    delta: int,
    *,
    hard_cap: int = 9999,
) -> int:
    """对当前推算体力值执行快捷增减（如刷本 -30 / -60，使用稳定剂 +60）。"""
    return max(0, min(hard_cap, projection.current_value + int(delta)))


def evaluate_checklist(
    default_tasks: Sequence[DefaultChecklistTask],
    stored_items: Sequence[ChecklistItemState],
    *,
    daily_cycle_key: str,
    weekly_cycle_key: str,
) -> list[EvaluatedChecklistItem]:
    """合并默认清账清单与账号进度，依据当前日/周周期键自动判断完成态与跨期重置。"""
    stored_by_key: dict[str, ChecklistItemState] = {item.task_key: item for item in stored_items}
    result: list[EvaluatedChecklistItem] = []

    def _active_cycle(category: ChecklistCategory) -> str:
        return daily_cycle_key if category == "daily" else weekly_cycle_key

    for idx, task in enumerate(default_tasks):
        st = stored_by_key.get(task.task_key)
        cycle_key = _active_cycle(task.category)
        done = st is not None and st.completed_cycle_key == cycle_key
        result.append(
            EvaluatedChecklistItem(
                task_key=task.task_key,
                title=task.title,
                category=task.category,
                description=task.description,
                is_custom=False,
                completed=done,
                completed_at_utc=st.completed_at if (done and st is not None) else None,
                sort_order=idx,
            )
        )

    custom_items = [item for item in stored_items if item.is_custom]
    custom_items.sort(key=lambda item: (item.sort_order, item.id or 0))
    for item in custom_items:
        cycle_key = _active_cycle(item.category)
        done = item.completed_cycle_key == cycle_key
        result.append(
            EvaluatedChecklistItem(
                task_key=item.task_key,
                title=item.title,
                category=item.category,
                description="用户自定义清账备忘项",
                is_custom=True,
                completed=done,
                completed_at_utc=item.completed_at if done else None,
                sort_order=item.sort_order,
            )
        )

    return result
