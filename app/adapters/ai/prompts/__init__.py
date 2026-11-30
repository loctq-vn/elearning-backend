"""Prompt templates for AI services."""

from app.adapters.ai.prompts.qa_rag import (
    DEFAULT_OUT_OF_SCOPE_ANSWER,
    OUT_OF_SCOPE_SENTINEL,
    QA_PROMPT_VERSION,
    ChatHistoryTurn,
    ParsedRAGAnswer,
    RAGPromptBundle,
    SourceContextLike,
    build_no_match_answer,
    build_rag_prompt,
    format_timestamp_label,
    parse_rag_answer,
)

__all__ = [
    "DEFAULT_OUT_OF_SCOPE_ANSWER",
    "OUT_OF_SCOPE_SENTINEL",
    "QA_PROMPT_VERSION",
    "ChatHistoryTurn",
    "ParsedRAGAnswer",
    "RAGPromptBundle",
    "SourceContextLike",
    "build_no_match_answer",
    "build_rag_prompt",
    "format_timestamp_label",
    "parse_rag_answer",
]
