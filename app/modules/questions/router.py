"""Admin Question Bank endpoints (Contract 08 §6.5)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import require_admin
from app.core.schemas import ErrorResponse, PaginatedResponse
from app.db.models.schema import Difficulty, QuestionType, User
from app.db.session import get_db_session
from app.modules.questions.schemas import (
    QuestionCreateIn,
    QuestionDeleteResponse,
    QuestionItemOut,
    QuestionUpdateIn,
)
from app.modules.questions.service import QuestionService

router = APIRouter(tags=["questions"])

_ADMIN_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse, "description": "Dữ liệu đầu vào không hợp lệ (`VALIDATION_ERROR`)"},
    401: {"model": ErrorResponse, "description": "Chưa xác thực (`UNAUTHORIZED` / `TOKEN_EXPIRED`)"},
    403: {"model": ErrorResponse, "description": "Không có quyền quản trị (`FORBIDDEN`)"},
}


@router.get(
    "/admin/questions",
    response_model=PaginatedResponse[QuestionItemOut],
    status_code=status.HTTP_200_OK,
    summary="Admin: danh sách câu hỏi phân trang (§6.5a)",
    responses={
        401: _ADMIN_ERRORS[401],
        403: _ADMIN_ERRORS[403],
    },
)
async def list_questions(
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(20, ge=1, le=100, description="Số câu hỏi mỗi trang"),
    type: QuestionType | None = Query(None, description="Lọc theo loại câu hỏi"),
    difficulty: Difficulty | None = Query(None, description="Lọc theo độ khó"),
    lesson_id: UUID | None = Query(None, description="Lọc theo bài giảng"),
    search: str | None = Query(None, description="Tìm kiếm trong nội dung câu hỏi"),
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[QuestionItemOut]:
    """Lấy danh sách câu hỏi trong ngân hàng câu hỏi kèm lọc và phân trang."""
    return await QuestionService(db).list_questions(
        page=page,
        page_size=page_size,
        question_type=type,
        difficulty=difficulty,
        lesson_id=lesson_id,
        search=search,
    )


@router.post(
    "/admin/questions",
    response_model=QuestionItemOut,
    status_code=status.HTTP_201_CREATED,
    summary="Admin: tạo câu hỏi mới (§6.5b)",
    responses={
        **_ADMIN_ERRORS,
        404: {"model": ErrorResponse, "description": "Bài giảng liên kết không tồn tại (`NOT_FOUND`)"},
    },
)
async def create_question(
    payload: QuestionCreateIn,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> QuestionItemOut:
    """Tạo mới một câu hỏi (trắc nghiệm hoặc tự luận) vào ngân hàng đề."""
    return await QuestionService(db).create_question(payload, current_user)


@router.put(
    "/admin/questions/{question_id}",
    response_model=QuestionItemOut,
    status_code=status.HTTP_200_OK,
    summary="Admin: cập nhật câu hỏi (§6.5c)",
    responses={
        **_ADMIN_ERRORS,
        404: {"model": ErrorResponse, "description": "Câu hỏi hoặc bài giảng không tồn tại (`NOT_FOUND`)"},
    },
)
async def update_question(
    question_id: UUID,
    payload: QuestionUpdateIn,
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> QuestionItemOut:
    """Cập nhật nội dung, phương án hoặc đáp án của câu hỏi."""
    return await QuestionService(db).update_question(question_id, payload)


@router.delete(
    "/admin/questions/{question_id}",
    response_model=QuestionDeleteResponse,
    status_code=status.HTTP_200_OK,
    summary="Admin: xóa câu hỏi (§6.5d)",
    responses={
        401: _ADMIN_ERRORS[401],
        403: _ADMIN_ERRORS[403],
        404: {"model": ErrorResponse, "description": "Câu hỏi không tồn tại (`NOT_FOUND`)"},
        409: {"model": ErrorResponse, "description": "Câu hỏi đang được dùng trong bộ đề (`QUESTION_IN_USE`)"},
    },
)
async def delete_question(
    question_id: UUID,
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> QuestionDeleteResponse:
    """Xóa câu hỏi nếu chưa được gắn vào bộ đề nào."""
    return await QuestionService(db).delete_question(question_id)
