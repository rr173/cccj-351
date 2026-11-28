"""FastAPI 路由装配。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import storage
from .db import get_conn, init_db
from .engine import EngineError
from .schemas import (
    ApiError,
    AttemptCreate,
    BranchRequest,
    ConfirmRequest,
    FillRequest,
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
