"""Quick actions response schemas."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class QuickActionItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    label: str
    href: str
    icon: str
    description: str | None = None


class QuickActionsResponse(BaseModel):
    actions: list[QuickActionItem]
