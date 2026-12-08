"""AI Q&A, chat history, suggested questions, feedback, and summarization endpoints (Contract 08 §4.1–4.4, §5.1)."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Query, Response, status

from app.core.rate_limit import enforce_ai_rate_limit_db
from app.core.schemas import ApiResponse, ErrorResponse
from app.core.security import get_current_active_user
from app.db.models.schema import User
from app.modules.ai.schemas import (
    AIFeedbackRequest,
    AIFeedbackResponse,
    AskAIRequest,
    AskAIResponse,
    ChatHistoryResponse,
    SuggestedQuestionsResponse,
    SummarizeRequest,
    SummarizeResponse,
)
from app.modules.ai.service import AIQAService, AISummaryService

router = APIRouter(tags=["ai"])

_COMMON_AI_ACCESS_ERRORS: dict[int | str, dict[str, object]] = {
    401: {"model": ErrorResponse, "description": "Thiếu hoặc token hết hạn (`UNAUTHORIZED` / `TOKEN_EXPIRED`)"},
    403: {"model": ErrorResponse, "description": "Chưa ghi danh khóa học hoặc tài khoản bị khóa (`NOT_ENROLLED` / `FORBIDDEN`)"},
    404: {"model": ErrorResponse, "description": "Không tìm thấy bài giảng hoặc khóa học chưa xuất bản (`NOT_FOUND`)"},
}

_QA_QUOTA_HEADERS = {
    "X-AI-Questions-Remaining": {"description": "Số lượt hỏi AI còn lại trong ngày", "schema": {"type": "integer"}},
    "X-AI-Daily-Limit": {"description": "Hạn mức hỏi AI mỗi ngày", "schema": {"type": "integer"}},
}

_SUMMARY_QUOTA_HEADERS = {
    "X-AI-Summary-Remaining": {"description": "Số lượt tóm tắt AI còn lại trong ngày", "schema": {"type": "integer"}},
    "X-AI-Summary-Daily-Limit": {"description": "Hạn mức tóm tắt AI mỗi ngày", "schema": {"type": "integer"}},
}

_RATE_LIMIT_AND_PROVIDER_ERRORS: dict[int | str, dict[str, object]] = {
    422: {"model": ErrorResponse, "description": "Video bài giảng chưa xử lý xong (`VIDEO_NOT_READY`)"},
    429: {
        "model": ErrorResponse,
        "description": "Hết hạn mức ngày (`AI_QUOTA_EXCEEDED`) hoặc vượt tần suất 10 req/phút (`RATE_LIMITED` kèm `Retry-After`)",
        "headers": {
            "Retry-After": {"description": "Số giây cần chờ trước khi thử lại (khi gặp RATE_LIMITED)", "schema": {"type": "integer"}},
        },
    },
    502: {"model": ErrorResponse, "description": "Mô hình AI hoặc Embedding lỗi (`AI_PROVIDER_ERROR`)"},
    504: {"model": ErrorResponse, "description": "AI xử lý quá thời gian 60s (`AI_TIMEOUT`)"},
}


def get_ai_qa_service() -> AIQAService:
    """Provide the AI Q&A orchestration service (overridable in tests)."""
    return AIQAService()


def get_ai_summary_service() -> AISummaryService:
    """Provide the AI summarization orchestration service (overridable in tests)."""
    return AISummaryService()


async def _enforce_ai_ask_rate_limit(
    current_user: User = Depends(get_current_active_user),
) -> User:
    await enforce_ai_rate_limit_db(user_id=current_user.id, action="ai_ask")
    return current_user


async def _enforce_ai_summary_rate_limit(
    current_user: User = Depends(get_current_active_user),
) -> User:
    await enforce_ai_rate_limit_db(user_id=current_user.id, action="ai_summarize")
    return current_user


@router.post(
    "/lessons/{lesson_id}/ask",
    response_model=ApiResponse[AskAIResponse],
    status_code=status.HTTP_200_OK,
    summary="Học viên gửi câu hỏi cho AI Trợ giảng theo bài giảng (Contract 08 §4.1)",
    responses={
        200: {"description": "Câu trả lời AI kèm nguồn trích dẫn (hoặc is_out_of_scope=true)", "headers": _QA_QUOTA_HEADERS},
        400: {"model": ErrorResponse, "description": "Câu hỏi < 5 ký tự (`QUESTION_TOO_SHORT`) hoặc > 500 ký tự (`VALIDATION_ERROR`)"},
        **_COMMON_AI_ACCESS_ERRORS,
        **_RATE_LIMIT_AND_PROVIDER_ERRORS,
    },
)
async def ask_ai(
    lesson_id: UUID,
    payload: AskAIRequest,
    response: Response,
    debug_ai_timeout: str | None = Header(
        default=None,
        alias="X-Debug-AI-Timeout",
        include_in_schema=False,
    ),
    current_user: User = Depends(_enforce_ai_ask_rate_limit),
    service: AIQAService = Depends(get_ai_qa_service),
) -> ApiResponse[AskAIResponse]:
    """Trả lời câu hỏi theo ngữ cảnh bài giảng kèm nguồn trích dẫn và hạn mức ngày."""
    result = await service.ask_question(
        user_id=current_user.id,
        user_role=current_user.role,
        lesson_id=lesson_id,
        payload=payload,
        debug_timeout=debug_ai_timeout,
    )
    response.headers["X-AI-Questions-Remaining"] = str(result.questions_remaining)
    response.headers["X-AI-Daily-Limit"] = str(result.daily_limit)
    return ApiResponse(data=result)


@router.get(
    "/lessons/{lesson_id}/chat-history",
    response_model=ChatHistoryResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    summary="Lấy lịch sử chat AI theo bài giảng (Contract 08 §4.2)",
    responses={
        200: {"description": "Lịch sử tin nhắn AI/User và hạn mức Q&A còn lại", "headers": _QA_QUOTA_HEADERS},
        400: {"model": ErrorResponse, "description": "Tham số phân trang hoặc sắp xếp không hợp lệ (`VALIDATION_ERROR`)"},
        **_COMMON_AI_ACCESS_ERRORS,
    },
)
async def get_chat_history(
    lesson_id: UUID,
    response: Response,
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(50, ge=1, le=100, description="Số tin nhắn mỗi trang"),
    order: Literal["asc", "desc"] = Query(
        "desc",
        description="Thứ tự sắp xếp tin nhắn ('desc' mới nhất trước, 'asc' cũ nhất trước)",
    ),
    current_user: User = Depends(get_current_active_user),
    service: AIQAService = Depends(get_ai_qa_service),
) -> ChatHistoryResponse:
    """Tải lịch sử hỏi đáp AI của học viên hiện tại cho một bài giảng kèm hạn mức ngày."""
    result = await service.get_chat_history(
        user_id=current_user.id,
        user_role=current_user.role,
        lesson_id=lesson_id,
        page=page,
        page_size=page_size,
        order=order,
    )
    response.headers["X-AI-Questions-Remaining"] = str(result.questions_remaining)
    response.headers["X-AI-Daily-Limit"] = str(result.daily_limit)
    return result


@router.get(
    "/lessons/{lesson_id}/suggested-questions",
    response_model=SuggestedQuestionsResponse,
    status_code=status.HTTP_200_OK,
    summary="Lấy danh sách câu hỏi gợi ý cho bài giảng (Contract 08 §4.3)",
    responses={
        200: {"description": "3–4 câu hỏi gợi ý bám sát nội dung bài giảng"},
        **_COMMON_AI_ACCESS_ERRORS,
    },
)
async def get_suggested_questions(
    lesson_id: UUID,
    current_user: User = Depends(get_current_active_user),
    service: AIQAService = Depends(get_ai_qa_service),
) -> SuggestedQuestionsResponse:
    """Trả về 3–4 câu hỏi gợi ý bám sát nội dung bài giảng hiện tại."""
    return await service.get_suggested_questions(
        user_id=current_user.id,
        user_role=current_user.role,
        lesson_id=lesson_id,
    )


@router.post(
    "/ai-messages/{message_id}/feedback",
    response_model=AIFeedbackResponse,
    status_code=status.HTTP_200_OK,
    summary="Gửi phản hồi 👍/👎 cho câu trả lời AI (Contract 08 §4.4)",
    responses={
        200: {"description": "Xác nhận đã ghi nhận phản hồi chất lượng câu trả lời AI"},
        400: {"model": ErrorResponse, "description": "Giá trị feedback không hợp lệ (`VALIDATION_ERROR`)"},
        401: {"model": ErrorResponse, "description": "Thiếu hoặc token hết hạn (`UNAUTHORIZED` / `TOKEN_EXPIRED`)"},
        404: {"model": ErrorResponse, "description": "Tin nhắn AI không tồn tại hoặc không thuộc học viên hiện tại (`NOT_FOUND`)"},
    },
)
async def submit_ai_feedback(
    message_id: UUID,
    payload: AIFeedbackRequest,
    current_user: User = Depends(get_current_active_user),
    service: AIQAService = Depends(get_ai_qa_service),
) -> AIFeedbackResponse:
    """Ghi nhận đánh giá 'up' hoặc 'down' của học viên cho một câu trả lời AI."""
    return await service.submit_feedback(
        user_id=current_user.id,
        message_id=message_id,
        payload=payload,
    )


@router.post(
    "/lessons/{lesson_id}/summarize",
    response_model=ApiResponse[SummarizeResponse],
    status_code=status.HTTP_200_OK,
    summary="Yêu cầu AI tóm tắt bài giảng hoặc chương học (Contract 08 §5.1)",
    responses={
        200: {"description": "Bản tóm tắt Markdown kèm key_timestamps, trạng thái cache và hạn mức ngày", "headers": _SUMMARY_QUOTA_HEADERS},
        400: {"model": ErrorResponse, "description": "Transcript < 100 từ (`TRANSCRIPT_TOO_SHORT`) hoặc thiếu chapter_id khi scope='chapter' (`VALIDATION_ERROR`)"},
        **_COMMON_AI_ACCESS_ERRORS,
        **_RATE_LIMIT_AND_PROVIDER_ERRORS,
    },
)
async def summarize_lesson(
    lesson_id: UUID,
    response: Response,
    payload: SummarizeRequest = Body(default_factory=SummarizeRequest),
    current_user: User = Depends(_enforce_ai_summary_rate_limit),
    service: AISummaryService = Depends(get_ai_summary_service),
) -> ApiResponse[SummarizeResponse]:
    """Tóm tắt bài giảng hoặc chương học kèm mốc thời gian chính và bộ nhớ đệm theo transcript."""
    result = await service.summarize_lesson(
        user_id=current_user.id,
        user_role=current_user.role,
        lesson_id=lesson_id,
        payload=payload,
    )
    response.headers["X-AI-Summary-Remaining"] = str(result.summaries_remaining)
    response.headers["X-AI-Summary-Daily-Limit"] = str(result.daily_limit)
    return ApiResponse(data=result)
