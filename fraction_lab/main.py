"""FastAPI 路由装配。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import formal_storage, grading_storage, review_storage, storage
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
    FormalAppealCreate,
    FormalAppealRuling,
    FormalEnterRequest,
    FormalErrataCreate,
    FormalGradePublish,
    FormalPauseCreate,
    FormalPauseResolve,
    FormalQuizCreate,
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


# --------------------------------------------------------------------------- #
# 正式小测（限时答卷）
#
# 教师指定题单、名册、入场起止与每人作答时长；学生凭可信上游身份头入场，
# 每人在名册内至多一份正式答卷。停表可全班或单人发起，凭停表标识解除。
# 正式答卷独立于普通练习：不能经 /api/methods/* 改写或送入普通交卷/互评。
# --------------------------------------------------------------------------- #
class FormalSubmitRequest(BaseModel):
    expected_revision: int | None = Field(default=None, ge=1)


# ------------------------------- 教师端 ------------------------------- #
@app.post("/api/formal-quizzes", status_code=201)
def create_formal_quiz(
    payload: FormalQuizCreate,
    response: Response,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    quiz, created = formal_storage.create_quiz(conn, payload.model_dump())
    if not created:
        response.status_code = 200
    return quiz


@app.get("/api/formal-quizzes")
def list_formal_quizzes(conn=Depends(conn_dep), _=Depends(teacher_dep)):
    return {"quizzes": formal_storage.list_quizzes(conn)}


@app.get("/api/formal-quizzes/{quiz_id}")
def get_formal_quiz(
    quiz_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    return formal_storage.get_quiz_detail(conn, quiz_id)


@app.get("/api/formal-quizzes/{quiz_id}/papers")
def list_formal_papers(
    quiz_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    return formal_storage.list_papers(conn, quiz_id)


@app.get("/api/formal-quizzes/{quiz_id}/papers/{student}")
def get_formal_paper_for_student(
    quiz_id: str, student: str, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    # 路径参数已由 Starlette 按 UTF-8 百分号解码，无需再次 unquote。
    return formal_storage.get_paper_for_student(conn, quiz_id, student)


@app.get("/api/formal-quizzes/{quiz_id}/pauses")
def list_formal_pauses(
    quiz_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    return formal_storage.list_pauses(conn, quiz_id)


@app.post("/api/formal-quizzes/{quiz_id}/pauses", status_code=201)
def create_formal_pause(
    quiz_id: str,
    payload: FormalPauseCreate,
    response: Response,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    pause, created = formal_storage.create_pause(
        conn, quiz_id, payload.student, payload.client_token
    )
    if not created:
        response.status_code = 200
    return pause


@app.post("/api/formal-quizzes/{quiz_id}/pauses/{pause_id}/resolve")
def resolve_formal_pause(
    quiz_id: str,
    pause_id: str,
    payload: FormalPauseResolve | None = None,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    return formal_storage.resolve_pause(conn, pause_id, quiz_id)


@app.get("/api/formal-papers/{paper_id}/submission")
def get_formal_submission(
    paper_id: str,
    x_role: str | None = Header(default=None),
    x_student_id: str | None = Header(default=None),
    conn=Depends(conn_dep),
):
    """收卷面：教师可读任意卷，学生只能读本人卷。"""
    is_teacher = x_role is not None and x_role.lower() == "teacher"
    if not is_teacher:
        if x_student_id is None or not unquote(x_student_id).strip():
            raise ApiError(401, "unauthenticated", "缺少调用者身份头")
        student = unquote(x_student_id)
    else:
        student = ""
    return formal_storage.get_paper_submission(
        conn, paper_id, student, is_teacher=is_teacher
    )


# ------------------------------- 学生端 ------------------------------- #
def _ensure_self(student: str, viewer: str) -> None:
    if student != viewer:
        raise ApiError(403, "forbidden", "只能操作本人的正式答卷")


@app.post("/api/formal-quizzes/{quiz_id}/enter", status_code=201)
def enter_formal_quiz(
    quiz_id: str,
    response: Response,
    payload: FormalEnterRequest | None = None,
    student=Depends(student_dep),
    conn=Depends(conn_dep),
):
    # 身份以可信头为准；请求体若带 student，必须与学生头一致。
    if payload is not None and payload.student is not None:
        _ensure_self(payload.student, student)
    paper, created = formal_storage.enter_quiz(conn, quiz_id, student)
    if not created:
        response.status_code = 200
    return paper


@app.get("/api/formal-papers/{paper_id}")
def get_formal_paper(
    paper_id: str, student=Depends(student_dep), conn=Depends(conn_dep)
):
    return formal_storage.get_paper(conn, paper_id, student)


@app.post("/api/formal-papers/{paper_id}/fill")
def fill_formal_paper(
    paper_id: str,
    payload: FillRequest,
    student=Depends(student_dep),
    conn=Depends(conn_dep),
):
    return formal_storage.fill(
        conn, paper_id, payload.blank_id, payload.card,
        payload.expected_revision, viewer=student,
    )


@app.post("/api/formal-papers/{paper_id}/confirm")
def confirm_formal_paper(
    paper_id: str,
    payload: ConfirmRequest,
    student=Depends(student_dep),
    conn=Depends(conn_dep),
):
    return formal_storage.confirm(
        conn, paper_id, payload.blank_ids, payload.updates,
        payload.expected_revision, viewer=student,
    )


@app.post("/api/formal-papers/{paper_id}/submit")
def submit_formal_paper(
    paper_id: str,
    payload: FormalSubmitRequest | None = None,
    student=Depends(student_dep),
    conn=Depends(conn_dep),
):
    revision = None if payload is None else payload.expected_revision
    return formal_storage.submit(conn, paper_id, revision, viewer=student)


# --------------------------------------------------------------------------- #
# 正式小测成绩：发布、勘误、申诉与裁决
#
# 入场窗口结束且全部入场学生收卷后，老师给每空设整数满分与卡片给分规则
# 首次发布成绩；之后满分固定，可基于现行细则提交勘误一次向全班重评。
# 学生对本人当前成绩单的一个空申诉，老师驳回或定分（批准产生新成绩版本）。
# 发布/勘误/申诉/裁决均支持 client_token 幂等重送：同内容返回原结果，异内容拒绝。
# --------------------------------------------------------------------------- #
# ------------------------------- 教师端 ------------------------------- #
@app.post("/api/formal-quizzes/{quiz_id}/grading/publish", status_code=201)
def publish_formal_grades(
    quiz_id: str,
    payload: FormalGradePublish,
    response: Response,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    result, created = grading_storage.publish_grades(conn, quiz_id, payload.model_dump())
    if not created:
        response.status_code = 200
    return result


@app.post("/api/formal-quizzes/{quiz_id}/grading/errata", status_code=201)
def create_formal_errata(
    quiz_id: str,
    payload: FormalErrataCreate,
    response: Response,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    result, created = grading_storage.create_errata(conn, quiz_id, payload.model_dump())
    if not created:
        response.status_code = 200
    return result


@app.get("/api/formal-quizzes/{quiz_id}/grading")
def get_formal_grading(
    quiz_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    return grading_storage.get_grading(conn, quiz_id)


@app.get("/api/formal-quizzes/{quiz_id}/grading/versions")
def list_formal_grade_versions(
    quiz_id: str, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    return grading_storage.list_versions(conn, quiz_id)


@app.get("/api/formal-quizzes/{quiz_id}/grading/versions/{version}")
def get_formal_grade_version(
    quiz_id: str, version: int, conn=Depends(conn_dep), _=Depends(teacher_dep)
):
    return grading_storage.get_version(conn, quiz_id, version)


@app.get("/api/formal-quizzes/{quiz_id}/appeals")
def list_formal_appeals(
    quiz_id: str,
    state: str | None = None,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    return grading_storage.list_appeals(conn, quiz_id, state)


@app.post("/api/formal-quizzes/{quiz_id}/appeals/{appeal_id}/ruling")
def rule_formal_appeal(
    quiz_id: str,
    appeal_id: str,
    payload: FormalAppealRuling,
    response: Response,
    conn=Depends(conn_dep),
    _=Depends(teacher_dep),
):
    result, created = grading_storage.rule_appeal(
        conn, quiz_id, appeal_id, payload.model_dump()
    )
    if not created:
        response.status_code = 200
    return result


# ------------------------------- 学生端 ------------------------------- #
@app.get("/api/formal-quizzes/{quiz_id}/my-grade")
def get_my_formal_grade(
    quiz_id: str, student=Depends(student_dep), conn=Depends(conn_dep)
):
    return grading_storage.get_my_grade(conn, quiz_id, student)


@app.get("/api/formal-quizzes/{quiz_id}/my-grade/versions/{version}")
def get_my_formal_grade_version(
    quiz_id: str, version: int, student=Depends(student_dep), conn=Depends(conn_dep)
):
    return grading_storage.get_my_grade(conn, quiz_id, student, version=version)


@app.post("/api/formal-quizzes/{quiz_id}/appeals", status_code=201)
def submit_formal_appeal(
    quiz_id: str,
    payload: FormalAppealCreate,
    response: Response,
    student=Depends(student_dep),
    conn=Depends(conn_dep),
):
    result, created = grading_storage.submit_appeal(
        conn, quiz_id, student, payload.model_dump()
    )
    if not created:
        response.status_code = 200
    return result


@app.get("/api/formal-quizzes/{quiz_id}/my-appeals")
def list_my_formal_appeals(
    quiz_id: str, student=Depends(student_dep), conn=Depends(conn_dep)
):
    return grading_storage.list_my_appeals(conn, quiz_id, student)
