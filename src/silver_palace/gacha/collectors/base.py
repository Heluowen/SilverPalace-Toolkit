"""BaseCollector 抽象接口与脱敏进度回调模型。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass

from silver_palace.models.schema import GachaRecordInput, PoolType, redact_sensitive_text


@dataclass(frozen=True, slots=True)
class CollectorProgress:
    """采集进度事件（消息文本自动脱敏，严禁透出凭据）。"""

    stage: str
    message: str
    pool_type: PoolType | None = None
    fetched_count: int = 0
    page_index: int = 0

    @classmethod
    def create(
        cls,
        *,
        stage: str,
        message: str,
        pool_type: PoolType | None = None,
        fetched_count: int = 0,
        page_index: int = 0,
    ) -> CollectorProgress:
        return cls(
            stage=stage,
            message=redact_sensitive_text(message),
            pool_type=pool_type,
            fetched_count=fetched_count,
            page_index=page_index,
        )


ProgressCallback = Callable[[CollectorProgress], None]


class BaseCollector(ABC):
    """所有破幕采集通道的统一抽象基类。"""

    @property
    @abstractmethod
    def collector_name(self) -> str:
        """采集器唯一标识名称。"""

    @abstractmethod
    def collect(
        self,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> list[GachaRecordInput]:
        """执行采集并返回标准化破幕记录列表（不直接写入数据库）。"""
