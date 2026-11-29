from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict


class AgentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    role: str
    model: str
    tool_ids: list
    created_at: datetime


class ToolResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: Optional[str] = None
    endpoint: Optional[str] = None
    parameters: dict
    created_at: datetime


class RFPSummary(BaseModel):
    """Light row for the dashboard and history list (no large JSON columns)."""
    model_config = ConfigDict(from_attributes=True)

    id: str
    filename: Optional[str] = None
    status: str
    approval_status: str
    current_progress: Optional[Any] = None
    created_at: datetime


class RFPStatusResponse(BaseModel):
    id: str
    status: str
    approval_status: str
    current_progress: Optional[Any] = None
    error: Optional[str] = None


class ApproveProposalRequest(BaseModel):
    edited_proposal: Optional[dict[str, Any]] = None
