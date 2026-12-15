"""Pydantic request models for daily suite runs and schedules."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class DailyStopRequest(BaseModel):
    batch_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)


class DailyRunStartRequest(BaseModel):
    """Payload for manually triggering a daily evaluation suite batch."""

    model_config = ConfigDict(extra="allow")

    routine_plan: str = ""
    targets: list[str] | None = None
    sample: dict[str, object] | None = None
    deadline_at: str | None = None
    sut_mode: str | None = None
    sut_repo: str | None = None
    sut_ref: str | None = None
    sut_mr: str | None = None
    update_kit: bool | None = None
    update_competitors: bool | None = None


class DailyRunDeleteRequest(BaseModel):
    """Optional confirmation body when deleting an official daily batch."""

    model_config = ConfigDict(extra="allow")

    confirm_batch_id: str = ""


class RoutinePlanSaveRequest(BaseModel):
    """Payload for updating one routine plan (daily or weekly)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    trigger_at: str = "00:00"
    deadline_at: str = ""
    targets: list[str] = Field(default_factory=list)
    sample: dict[str, object] | None = None
    kit_repo: str = ""
    kit_ref: str = ""
    sut_repo: str = ""
    sut_ref: str = ""
    competitors: dict[str, dict[str, str]] | None = None


class ResolveRefRequest(BaseModel):
    """Payload for previewing/resolving a git branch, commit, or MR reference."""

    model_config = ConfigDict(extra="allow")

    repo_url: str = ""
    ref: str = ""
    mr: str = ""
    mode: str = ""
