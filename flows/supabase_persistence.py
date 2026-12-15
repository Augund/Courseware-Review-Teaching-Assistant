"""Persist CrewAI Flow state to Supabase (replacing the default local SQLite).

Why CrewAI's default persistence is not usable:
  * Streamlit Community Cloud containers can be recycled at any time; local SQLite would be lost;
  * The default implementation writes files, and the Cloud filesystem is unreliable;
  * We need per-owner isolation, which SQLite cannot provide.

Implements the two required FlowPersistence methods: save_state / load_state.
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
    """Flow state storage backed by Supabase."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="ignore")

    persistence_type: str = "supabase"
    owner_id: str
    review_id: str | None = None

    # -- FlowPersistence interface --------------------------------------
    def init_db(self) -> None:
        """The table is created by database/migrations/0003_review_flow.sql; nothing to create here."""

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
        except Exception as exc:  # noqa: BLE001 - do not let persistence errors interrupt the flow
            logger.error("Failed to save Flow state (flow_uuid=%s): %s", flow_uuid, exc)

    def load_state(self, flow_uuid: str) -> dict[str, Any] | None:
        row = fetch_one(
            FLOW_STATE_TABLE,
            {"flow_uuid": flow_uuid},
            "read Flow state",
        )
        if row is None:
            return None
        if row.get("owner_id") != self.owner_id:
            # Never hand another owner's state to the current request
            raise PermissionDeniedError("Flow state does not belong to the current Owner")
        return row.get("state") or None


__all__ = ["FLOW_STATE_TABLE", "SupabaseFlowPersistence"]
