"""Exams, In-Video Quizzes, and Exercises endpoints (Contract 08 §6.1–6.4, §6.6)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.ai.embeddings import (
    EmbeddingConfigurationError,
    EmbeddingProvider,
    create_embedding_adapter,
)
from app.core.permissions import require_admin, require_authenticated
from app.core.schemas import ErrorResponse
from app.db.models.schema import User
from app.db.session import get_db_session
from app.modules.exams.schemas import (
    AdminExamOut,
    ExamCreateIn,
    ExamUpdateIn,
    ExerciseDetailOut,
    ExerciseSubmitIn,
    ExerciseSubmitOut,
    QuizDetailOut,
    QuizResponseIn,
    QuizResponseOut,
)
from app.modules.exams.service import ExamService

router = APIRouter(tags=["exams"])

_AUTH_ERRORS: dict[int | str, dict[str, object]] = {
    401: {"model": ErrorResponse, "description": "Chưa xác thực (`UNAUTHORIZED` / `TOKEN_EXPIRED`)"},
    403: {"model": ErrorResponse, "description": "Chưa ghi danh hoặc không có quyền (`NOT_ENROLLED` / `FORBIDDEN`)"},
    404: {"model": ErrorResponse, "description": "Không tìm thấy tài nguyên (`NOT_FOUND`)"},
}


def get_embedding_provider() -> EmbeddingProvider | None:
    """Provide the embedding adapter for auto-inferring theory_timestamp (overridable in tests)."""
    try:
        return create_embedding_adapter()
    except EmbeddingConfigurationError:
        return None


# ── Admin Endpoints (§6.6) ────────────────────────────────────────────────────


@router.post(
    "/admin/exams",
    response_model=AdminExamOut,
    status_code=status.HTTP_201_CREATED,
    summary="Admin: tạo bộ đề thi / quiz (§6.6a)",
    responses={
        400: {"model": ErrorResponse, "description": "Dữ liệu đầu vào không hợp lệ (`VALIDATION_ERROR`)"},
        401: _AUTH_ERRORS[401],
        403: {"model": ErrorResponse, "description": "Chỉ quản trị viên (`FORBIDDEN`)"},
        404: _AUTH_ERRORS[404],
    },
)
async def create_exam(
    payload: ExamCreateIn,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
    embedding_provider: EmbeddingProvider | None = Depends(get_embedding_provider),
) -> AdminExamOut:
    """Tạo bộ đề in-video quiz hoặc bài tập cuối bài/cuối khóa kèm liên kết câu hỏi."""
    return await ExamService(db, embedding_provider=embedding_provider).create_exam(
        payload, current_user
    )


@router.put(
    "/admin/exams/{exam_id}",
    response_model=AdminExamOut,
    status_code=status.HTTP_200_OK,
    summary="Admin: cập nhật bộ đề thi / quiz (§6.6b)",
    responses={
        400: {"model": ErrorResponse, "description": "Dữ liệu đầu vào không hợp lệ (`VALIDATION_ERROR`)"},
        401: _AUTH_ERRORS[401],
        403: {"model": ErrorResponse, "description": "Chỉ quản trị viên (`FORBIDDEN`)"},
        404: _AUTH_ERRORS[404],
    },
)
async def update_exam(
    exam_id: UUID,
    payload: ExamUpdateIn,
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
    embedding_provider: EmbeddingProvider | None = Depends(get_embedding_provider),
) -> AdminExamOut:
    """Cập nhật thông tin bộ đề và danh sách câu hỏi liên kết."""
    return await ExamService(db, embedding_provider=embedding_provider).update_exam(
        exam_id, payload
    )


# ── Student Quiz Endpoints (§6.1, §6.2) ───────────────────────────────────────


@router.get(
    "/quizzes/{quiz_id}",
    response_model=QuizDetailOut,
    status_code=status.HTTP_200_OK,
    summary="Học viên: lấy câu hỏi quiz giữa video (§6.1)",
    responses=_AUTH_ERRORS,
)
async def get_quiz(
    quiz_id: UUID,
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> QuizDetailOut:
    """Lấy danh sách câu hỏi quiz tại mốc thời gian video (không trả đáp án đúng)."""
    return await ExamService(db).get_quiz(quiz_id, current_user)


@router.post(
    "/quiz-responses",
    response_model=QuizResponseOut,
    status_code=status.HTTP_200_OK,
    summary="Học viên: nộp câu trả lời quiz giữa video (§6.2)",
    responses={
        400: {"model": ErrorResponse, "description": "Đáp án không hợp lệ (`VALIDATION_ERROR`)"},
        **_AUTH_ERRORS,
    },
)
async def submit_quiz_response(
    payload: QuizResponseIn,
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> QuizResponseOut:
    """Chấm đáp án quiz giữa video và trả kết quả kèm giải thích, mốc lý thuyết."""
    return await ExamService(db).submit_quiz_response(payload, current_user)


# ── Student Exercise Endpoints (§6.3, §6.4) ───────────────────────────────────


@router.get(
    "/exercises/{exercise_id}",
    response_model=ExerciseDetailOut,
    status_code=status.HTTP_200_OK,
    summary="Học viên: lấy bài tập cuối bài/cuối khóa (§6.3)",
    responses=_AUTH_ERRORS,
)
async def get_exercise(
    exercise_id: UUID,
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> ExerciseDetailOut:
    """Lấy đề bài tập và số lần đã làm của học viên (không trả đáp án đúng)."""
    return await ExamService(db).get_exercise(exercise_id, current_user)


@router.post(
    "/exercises/{exercise_id}/submit",
    response_model=ExerciseSubmitOut,
    status_code=status.HTTP_200_OK,
    summary="Học viên: nộp bài tập (§6.4)",
    responses={
        400: {
            "model": ErrorResponse,
            "description": "Thiếu câu trả lời (`INCOMPLETE_ANSWERS`) hoặc dữ liệu không hợp lệ (`VALIDATION_ERROR`)",
        },
        401: _AUTH_ERRORS[401],
        403: {
            "model": ErrorResponse,
            "description": "Hết lần làm (`MAX_ATTEMPTS_REACHED`) hoặc chưa ghi danh (`NOT_ENROLLED`)",
        },
        404: _AUTH_ERRORS[404],
        409: {"model": ErrorResponse, "description": "Nộp bài trùng lặp (`ALREADY_SUBMITTED`)"},
    },
)
async def submit_exercise(
    exercise_id: UUID,
    payload: ExerciseSubmitIn,
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> ExerciseSubmitOut:
    """Nộp bài tập, lưu câu trả lời và chấm điểm tự động (hoặc chờ chấm nếu có tự luận)."""
    return await ExamService(db).submit_exercise(exercise_id, payload, current_user)
