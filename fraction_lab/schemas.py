"""HTTP 层的 Pydantic 模型与错误类型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, NonNegativeInt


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


# --------------------------------------------------------------------------- #
# 同伴互评输入
# --------------------------------------------------------------------------- #
class ReviewRoundCreate(BaseModel):
    # 同一题单内已交卷的方法；每位学生至多入选一份（取原作答人为作者）。
    method_ids: list[str] = Field(min_length=1)
    # 每位入选学生的评阅上限（非负整数），键集合须与作者集合一致。
    quotas: dict[str, NonNegativeInt]


class AvoidancePair(BaseModel):
    # 有向回避：student 不能评 author 的卷。
    student: str = Field(min_length=1, max_length=100)
    author: str = Field(min_length=1, max_length=100)


class AvoidanceUpdate(BaseModel):
    # 整体替换当前回避关系集合。
    avoidances: list[AvoidancePair] = Field(default_factory=list)


class CommentCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    # 可选幂等键：网络重试时凭它找回既有评语，不重复落库。
    client_token: str | None = Field(default=None, max_length=200)


# --------------------------------------------------------------------------- #
# 正式小测输入
# --------------------------------------------------------------------------- #
class FormalQuizCreate(BaseModel):
    # 指定题单与名册；名册外的学生不能入场。
    worksheet_id: str
    students: list[str] = Field(min_length=1)
    # 入场起止时刻（ISO-8601，可带时区；无时区按 UTC）。
    entry_start: str
    entry_end: str
    # 每位学生首次入场后可用的作答时长（秒）。
    duration_seconds: float = Field(gt=0)
    title: str = Field(default="正式小测", min_length=1, max_length=200)
    # 可选幂等键：重送创建请求返回同一次小测。
    client_token: str | None = Field(default=None, max_length=200)


class FormalEnterRequest(BaseModel):
    # 身份以可信头 X-Student-Id 为准；可选的 student 若提供必须与头一致。
    student: str | None = Field(default=None, max_length=100)


class FormalPauseCreate(BaseModel):
    # 传 student 则只停该学生；缺省为全班停表。
    student: str | None = Field(default=None, max_length=100)
    # 可选幂等键：重送同一次停表返回既有结果。
    client_token: str | None = Field(default=None, max_length=200)


class FormalPauseResolve(BaseModel):
    # 可选的解除幂等键；重送返回既有结果。
    client_token: str | None = Field(default=None, max_length=200)

