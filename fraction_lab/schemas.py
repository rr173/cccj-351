"""HTTP 层的 Pydantic 模型与错误类型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# 教师端输入
# --------------------------------------------------------------------------- #
class RequireSpec(BaseModel):
    blank_id: str
    allowed_values: list[str] = Field(min_length=1)


class TemplateSpec(BaseModel):
    id: str
    allowed_value: str
    requires: list[RequireSpec] = Field(default_factory=list)


class BlankSpec(BaseModel):
    id: str
    label: str | None = None
    cards: list[str] = Field(min_length=1)
    required: bool = False
    templates: list[TemplateSpec] = Field(min_length=1)


class WorksheetCreate(BaseModel):
    title: str
    blanks: list[BlankSpec] = Field(min_length=1)


# --------------------------------------------------------------------------- #
# 学生端输入
# --------------------------------------------------------------------------- #
class AttemptCreate(BaseModel):
    student: str = Field(min_length=1, max_length=100)


class FillRequest(BaseModel):
    blank_id: str
    card: str
    expected_revision: int = Field(ge=1)


class ConfirmRequest(BaseModel):
    blank_ids: list[str] = Field(min_length=1)
    # 允许在同一次确认请求里同时更正组内空的取值（原子提交）。
    updates: dict[str, str] = Field(default_factory=dict)
    expected_revision: int = Field(ge=1)


class BranchRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    source_blank_id: str
    expected_revision: int = Field(ge=1)
    as_draft: bool = False


class SubmitRequest(BaseModel):
    expected_revision: int = Field(ge=1)


class RevisionRequest(BaseModel):
    expected_revision: int = Field(ge=1)
