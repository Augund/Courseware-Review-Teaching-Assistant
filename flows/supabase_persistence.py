"""把 CrewAI Flow 的状态落到 Supabase（替代默认的本地 SQLite）。

为什么不能让 CrewAI 用默认持久化：
  * Streamlit Community Cloud 的容器随时会被回收，本地 SQLite 会丢；
  * 默认实现写文件，Cloud 文件系统不可靠；
  * 我们需要按 owner 隔离，SQLite 做不到。

实现 FlowPersistence 的两个必需方法：save_state / load_state。
"""

from __future__ import annotations

import logging
from typing import Any

from crewai.flow.persistence import FlowPersistence
from pydantic import ConfigDict

from auth.models import PermissionDeniedError
from database.supabase_client import fetch_one, get_table

logger = logging.getLogger(__name__)

FLOW_STATE_TABLE = "flow_states"


class SupabaseFlowPersistence(FlowPersistence):
    """以 Supabase 为后端的 Flow 状态存储。"""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="ignore")

    persistence_type: str = "supabase"
    owner_id: str
    review_id: str | None = None

    # -- FlowPersistence 接口 -------------------------------------------
    def init_db(self) -> None:
        """表由 database/migrations/0003_review_flow.sql 创建，这里无需建表。"""

    def save_state(
        self,
        flow_uuid: str,
        method_name: str,
        state_data: dict[str, Any] | Any,
    ) -> None:
        state = (
            state_data.model_dump(mode="json")
            if hasattr(state_data, "model_dump")
            else dict(state_data)
        )
        payload: dict[str, Any] = {
            "owner_id": self.owner_id,
            "flow_uuid": flow_uuid,
            "method_name": method_name,
            "state": state,
        }
        if self.review_id:
            payload["review_id"] = self.review_id

        try:
            get_table(FLOW_STATE_TABLE).upsert(
                payload, on_conflict="flow_uuid"
            ).execute()
        except Exception as exc:  # noqa: BLE001 - 不让持久化异常中断业务流程
            logger.error("保存 Flow 状态失败（flow_uuid=%s）：%s", flow_uuid, exc)

    def load_state(self, flow_uuid: str) -> dict[str, Any] | None:
        row = fetch_one(
            FLOW_STATE_TABLE,
            {"flow_uuid": flow_uuid},
            "读取 Flow 状态",
        )
        if row is None:
            return None
        if row.get("owner_id") != self.owner_id:
            # 绝不把别人的状态交给当前请求
            raise PermissionDeniedError("Flow 状态不属于当前 Owner")
        return row.get("state") or None


__all__ = ["FLOW_STATE_TABLE", "SupabaseFlowPersistence"]
