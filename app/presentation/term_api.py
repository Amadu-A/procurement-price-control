# app/presentation/term_api.py
"""Изменение справочника только из действующей сессии оператора."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.infrastructure.database.term_edits import browse, decide
from app.presentation.security import actor

router = APIRouter(prefix="/api/v1/characteristics", include_in_schema=False)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_max_length=250)
    revision: int = Field(gt=0)
    action: Literal["bind", "create", "merge", "disable", "reject", "defer", "batch", "undo"]
    table: Literal["definitions", "aliases", "observations"] = "aliases"
    id: UUID | None = None
    ids: list[UUID] = Field(default_factory=list, max_length=50)
    target: UUID | None = None
    area: str | None = None
    role: str = ""
    scope: str = ""
    name: str = ""
    relation: Literal["alias", "general"] = "alias"
    value_type: Literal[
        "literal", "string", "integer", "number", "measurement", "range", "designation"
    ] = "literal"
    units: list[str] = Field(default_factory=list, max_length=30)
    unit: str = ""
    undo_of: int | None = None
    preview: bool = False

    @model_validator(mode="after")
    def required(self):
        if self.action in {"bind", "merge"} and not self.target:
            raise ValueError("Нужна цель")
        if self.action in {"disable", "reject", "defer", "merge"} and not self.id:
            raise ValueError("Нужна запись")
        if self.action == "undo" and not self.undo_of:
            raise ValueError("Нужна ревизия")
        if self.action == "batch" and (not self.ids or len(set(self.ids)) != len(self.ids)):
            raise ValueError("Проверьте группу")
        if self.action == "disable" and self.table != "aliases":
            raise ValueError("Выберите алиас")
        return self


@router.get("")
async def listing(
    request: Request,
    tab: Literal["definitions", "review", "history"] = "definitions",
    q: str = Query("", max_length=250),
    kind: Literal["alias", "definition", "ambiguous", ""] = "",
    page: int = Query(0, ge=0, le=50000),
):
    actor(request)
    return await browse(request.app.state.container.engine, tab, q, kind, page)


@router.post("")
async def change(request: Request, data: Change):
    user = actor(request)
    return await decide(request.app.state.container.engine, data, user)
