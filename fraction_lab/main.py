"""FastAPI 路由装配。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse

from . import review_storage, storage
from .db import get_conn, init_db
from .engine import EngineError
from .schemas import (
    ApiError,
    AttemptCreate,
    AvoidanceUpdate,
    BranchRequest,
    CommentCreate,
    ConfirmRequest,
    FillRequest,
    ReviewRoundCreate,
    SubmitRequest,
    WorksheetCreate,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    conn = get_conn()
    try:
        init_db(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="课堂分数演算服务",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "有限卡片 + 可替代证明模板驱动的课堂演算。"
        "不识别自然语言：所有输入必须来自题单定义的标识与卡片集合。"
    ),
)


@app.exception_handler(ApiError)
def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(EngineError)
def _engine_error_handler(_: Request, exc: EngineError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": {"code": "engine", "message": str(exc)}},
    )


def conn_dep():
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 教师端
# --------------------------------------------------------------------------- #
@app.post("/api/worksheets", status_code=201)
def create_worksheet(payload: WorksheetCreate, conn=Depends(conn_dep)):
    return storage.create_worksheet(conn, payload.model_dump())


@app.get("/api/worksheets")
def list_worksheets(conn=Depends(conn_dep)):
    return {"worksheets": storage.list_worksheets(conn)}


@app.get("/api/worksheets/{worksheet_id}")
def get_worksheet(worksheet_id: str, conn=Depends(conn_dep)):
    return storage.get_worksheet(conn, worksheet_id)


@app.get("/api/worksheets/{worksheet_id}/attempts")
def list_attempts(worksheet_id: str, conn=Depends(conn_dep)):
    return {"attempts": storage.list_attempts(conn, worksheet_id)}


# --------------------------------------------------------------------------- #
# 学生端
# --------------------------------------------------------------------------- #
@app.post("/api/worksheets/{worksheet_id}/attempts", status_code=201)
def create_attempt(worksheet_id: str, payload: AttemptCreate, conn=Depends(conn_dep)):
    # 确保题单存在且定义合法。
    storage.get_worksheet(conn, worksheet_id)
    return storage.create_attempt(conn, worksheet_id, payload.student)


@app.get("/api/attempts/{attempt_id}")
def get_attempt(attempt_id: str, conn=Depends(conn_dep)):
    return storage.get_attempt(conn, attempt_id)


@app.get("/api/methods/{method_id}")
def get_method(method_id: str, conn=Depends(conn_dep)):
    return storage.get_method(conn, method_id)


@app.get("/api/methods/{method_id}/events")
def get_events(method_id: str, conn=Depends(conn_dep)):
    return storage.get_events(conn, method_id)


@app.post("/api/methods/{method_id}/fill")
def fill_entry(method_id: str, payload: FillRequest, conn=Depends(conn_dep)):
    return storage.fill_entry(
        conn, method_id, payload.blank_id, payload.card, payload.expected_revision
    )


@app.post("/api/methods/{method_id}/confirm")
def confirm_entries(method_id: str, payload: ConfirmRequest, conn=Depends(conn_dep)):
    return storage.confirm_entries(
        conn, method_id, payload.blank_ids, payload.updates, payload.expected_revision
    )


@app.post("/api/methods/{method_id}/branch", status_code=201)
def branch_method(method_id: str, payload: BranchRequest, conn=Depends(conn_dep)):
    return storage.branch_method(
        conn,
        method_id,
        payload.name,
        payload.source_blank_id,
        payload.expected_revision,
        payload.as_draft,
    )


@app.post("/api/methods/{method_id}/submit")
def submit_method(method_id: str, payload: SubmitRequest, conn=Depends(conn_dep)):
    return storage.submit_method(conn, method_id, payload.expected_revision)


@app.get("/api/methods/{method_id}/submission")
def get_submission(method_id: str, conn=Depends(conn_dep)):
    return storage.get_submission(conn, method_id)


# --------------------------------------------------------------------------- #
# 同伴互评
#
# 调用者身份由可信上游以请求头提供（无需接入学校登录）：
#   教师端：X-Role: teacher
#   学生端：X-Student-Id: <学生标识>
# 学生标识为中文等非 ASCII 字符时按百分号编码（UTF-8）携带，
# 纯 ASCII 标识原样即可。互评接口只允许评阅人操作本人的任务、
# 作者读取本人的发布结果。
# --------------------------------------------------------------------------- #
def teacher_dep(x_role: str | None = Header(default=None)) -> str:
    if x_role is None:
        raise ApiError(401, "unauthenticated", "缺少调用者身份头 X-Role")
    if x_role.lower() != "teacher":
        raise ApiError(403, "forbidden", "该操作需要教师身份")
    return x_role


def student_dep(x_student_id: str | None = Header(default=None)) -> str:
    if x_student_id is None:
        raise ApiError(401, "unauthenticated", "缺少学生身份头 X-Student-Id")
    student = unquote(x_student_id)  # 上游按百分号编码携带 UTF-8 标识
    if not student.strip():
        raise ApiError(401, "unauthenticated", "缺少学生身份头 X-Student-Id")
    return student


# ------------------------------- 教师端 ------------------------------- #
@app.post("/api/worksheets/{worksheet_id}/review-rounds", status_code=201)
def create_review_round(
    worksheet_id: str,
    payload: ReviewRoundCreate,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    return review_storage.create_round(
        conn, worksheet_id, payload.method_ids, dict(payload.quotas)
    )


@app.get("/api/worksheets/{worksheet_id}/review-rounds")
def list_review_rounds(worksheet_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)):
    return {"rounds": review_storage.list_rounds(conn, worksheet_id)}


@app.get("/api/review-rounds/{round_id}")
def get_review_round(round_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)):
    return review_storage.get_round_detail(conn, round_id)


@app.put("/api/review-rounds/{round_id}/avoidances")
def put_avoidances(
    round_id: str,
    payload: AvoidanceUpdate,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    pairs = [p.model_dump() for p in payload.avoidances]
    return review_storage.replace_avoidances(conn, round_id, pairs)


@app.post("/api/review-rounds/{round_id}/publish")
def publish_review_round(round_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)):
    return review_storage.publish_round(conn, round_id)


# ------------------------------- 学生端 ------------------------------- #
@app.get("/api/review-rounds/{round_id}/my-tasks")
def list_my_tasks(round_id: str, student=Depends(student_dep), conn=Depends(conn_dep)):
    return review_storage.list_my_tasks(conn, round_id, student)


@app.get("/api/review-rounds/{round_id}/my-results")
def get_my_results(round_id: str, student=Depends(student_dep), conn=Depends(conn_dep)):
    return review_storage.get_my_results(conn, round_id, student)


@app.get("/api/review-tasks/{task_id}")
def get_review_task(task_id: str, student=Depends(student_dep), conn=Depends(conn_dep)):
    return review_storage.get_task(conn, task_id, student)


@app.post("/api/review-tasks/{task_id}/claim")
def claim_review_task(task_id: str, student=Depends(student_dep), conn=Depends(conn_dep)):
    return review_storage.claim_task(conn, task_id, student)


@app.post("/api/review-tasks/{task_id}/comment")
def comment_review_task(
    task_id: str,
    payload: CommentCreate,
    response: Response,
    student=Depends(student_dep),
    conn=Depends(conn_dep),
):
    task, created = review_storage.submit_comment(
        conn, task_id, student, payload.content, payload.client_token
    )
    if created:
        response.status_code = 201
    return task
