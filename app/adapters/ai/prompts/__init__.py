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
from app.adapters.ai.prompts.summarize import (
    MIN_SUMMARY_TRANSCRIPT_WORDS,
    SUMMARY_PROMPT_VERSION,
    ParsedSummaryKeyTimestamp,
    ParsedSummaryResult,
    SummaryPromptBundle,
    SummarySegmentLike,
    build_summary_prompt,
    count_transcript_words,
    parse_summary_output,
)

__all__ = [
    "DEFAULT_OUT_OF_SCOPE_ANSWER",
    "MIN_SUMMARY_TRANSCRIPT_WORDS",
    "OUT_OF_SCOPE_SENTINEL",
    "QA_PROMPT_VERSION",
    "SUMMARY_PROMPT_VERSION",
    "ChatHistoryTurn",
    "ParsedRAGAnswer",
    "ParsedSummaryKeyTimestamp",
    "ParsedSummaryResult",
    "RAGPromptBundle",
    "SourceContextLike",
    "SummaryPromptBundle",
    "SummarySegmentLike",
    "build_no_match_answer",
    "build_rag_prompt",
    "build_summary_prompt",
    "count_transcript_words",
    "format_timestamp_label",
    "parse_rag_answer",
    "parse_summary_output",
]
