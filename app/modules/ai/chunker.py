"""Transcript chunking logic with tiktoken token counting (Spec 09 §13 DE-09, Spec 11 §6)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

import tiktoken

DEFAULT_ENCODING_NAME = "cl100k_base"
DEFAULT_CHUNK_SIZE_TOKENS = 500
DEFAULT_CHUNK_OVERLAP_TOKENS = 90
DEFAULT_CHUNK_CONFIG_VERSION = "c1"
DEFAULT_MAX_EMBEDDING_INPUT_TOKENS = 8191

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…。！？\n])\s+")


class SegmentLike(Protocol):
    """Minimal segment protocol accepted by the chunker."""

    start_time: float
    end_time: float
    text: str


@dataclass(frozen=True, slots=True)
class ChunkConfig:
    """Versioned chunking configuration."""

    chunk_size_tokens: int = DEFAULT_CHUNK_SIZE_TOKENS
    chunk_overlap_tokens: int = DEFAULT_CHUNK_OVERLAP_TOKENS
    chunk_config_version: str = DEFAULT_CHUNK_CONFIG_VERSION
    max_embedding_input_tokens: int = DEFAULT_MAX_EMBEDDING_INPUT_TOKENS
    encoding_name: str = DEFAULT_ENCODING_NAME

    def effective_max_tokens(self) -> int:
        """Return strict upper token bound respecting embedding model input limit."""
        return max(1, min(self.chunk_size_tokens, self.max_embedding_input_tokens))


@dataclass(frozen=True, slots=True)
class ChunkCandidate:
    """Computed transcript chunk ready for persistence and embedding."""

    chunk_index: int
    text: str
    start_time: float
    end_time: float
    token_count: int


@dataclass(frozen=True, slots=True)
class _TextUnit:
    start_time: float
    end_time: float
    text: str


@lru_cache(maxsize=4)
def get_tokenizer(encoding_name: str = DEFAULT_ENCODING_NAME) -> tiktoken.Encoding:
    """Cache tiktoken encoding instances."""
    return tiktoken.get_encoding(encoding_name)


def count_tokens(text: str, encoding_name: str = DEFAULT_ENCODING_NAME) -> int:
    """Count tokens using the configured tiktoken encoding."""
    if not text:
        return 0
    return len(get_tokenizer(encoding_name).encode(text))


def _split_long_text_at_boundaries(
    text: str,
    max_tokens: int,
    encoding_name: str,
) -> list[str]:
    """Split text exceeding ``max_tokens`` at sentence boundaries, then word boundaries."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    if count_tokens(cleaned, encoding_name) <= max_tokens:
        return [cleaned]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    if len(sentences) <= 1:
        sentences = [cleaned]

    pieces: list[str] = []
    current_parts: list[str] = []

    for sentence in sentences:
        if count_tokens(sentence, encoding_name) > max_tokens:
            if current_parts:
                pieces.append(" ".join(current_parts))
                current_parts = []
            pieces.extend(_split_by_words(sentence, max_tokens, encoding_name))
            continue

        candidate = " ".join([*current_parts, sentence]) if current_parts else sentence
        if count_tokens(candidate, encoding_name) <= max_tokens:
            current_parts.append(sentence)
        else:
            if current_parts:
                pieces.append(" ".join(current_parts))
            current_parts = [sentence]

    if current_parts:
        pieces.append(" ".join(current_parts))

    return pieces


def _split_by_words(text: str, max_tokens: int, encoding_name: str) -> list[str]:
    """Split text at whitespace boundaries without breaking words."""
    words = text.split()
    if not words:
        return []

    tokenizer = get_tokenizer(encoding_name)
    pieces: list[str] = []
    current_words: list[str] = []

    for word in words:
        if len(tokenizer.encode(word)) > max_tokens:
            # Extremely rare fallback for a single unbroken token exceeding max_tokens
            if current_words:
                pieces.append(" ".join(current_words))
                current_words = []
            tokens = tokenizer.encode(word)
            for i in range(0, len(tokens), max_tokens):
                pieces.append(tokenizer.decode(tokens[i : i + max_tokens]))
            continue

        candidate = " ".join([*current_words, word]) if current_words else word
        if len(tokenizer.encode(candidate)) <= max_tokens:
            current_words.append(word)
        else:
            if current_words:
                pieces.append(" ".join(current_words))
            current_words = [word]

    if current_words:
        pieces.append(" ".join(current_words))

    return pieces


def _normalize_segments(
    segments: Sequence[SegmentLike],
    max_tokens: int,
    encoding_name: str,
) -> list[_TextUnit]:
    """Normalize segments and split any individual segment exceeding ``max_tokens``."""
    units: list[_TextUnit] = []
    for seg in segments:
        cleaned = " ".join(seg.text.split())
        if not cleaned:
            continue

        start = max(0.0, float(seg.start_time))
        end = max(start, float(seg.end_time))

        parts = _split_long_text_at_boundaries(cleaned, max_tokens, encoding_name)
        if len(parts) == 1:
            units.append(_TextUnit(start_time=round(start, 2), end_time=round(end, 2), text=parts[0]))
            continue

        total_chars = sum(len(p) for p in parts) or 1
        duration = end - start
        cursor_chars = 0
        for part in parts:
            frac_start = cursor_chars / total_chars
            cursor_chars += len(part)
            frac_end = cursor_chars / total_chars
            sub_start = round(start + duration * frac_start, 2)
            sub_end = round(max(sub_start, start + duration * frac_end), 2)
            units.append(_TextUnit(start_time=sub_start, end_time=sub_end, text=part))

    return units


def _build_overlap_units(
    buffer: list[_TextUnit],
    overlap_tokens: int,
    max_tokens: int,
    encoding_name: str,
) -> list[_TextUnit]:
    """Select trailing units (or trailing words from the last unit) for chunk overlap."""
    if overlap_tokens <= 0 or not buffer:
        return []

    target_overlap = min(overlap_tokens, max(0, max_tokens - 1))
    if target_overlap <= 0:
        return []

    selected: list[_TextUnit] = []
    for unit in reversed(buffer):
        candidate = [unit, *selected]
        candidate_text = " ".join(u.text for u in candidate)
        if count_tokens(candidate_text, encoding_name) <= target_overlap:
            selected = candidate
        else:
            break

    # Do not carry the entire buffer forward if that prevents advancing
    if len(selected) == len(buffer):
        if len(buffer) > 1:
            selected = selected[1:]
        else:
            selected = []

    if selected:
        return selected

    # Fallback when the last unit alone exceeds target_overlap: take trailing words up to target_overlap
    last = buffer[-1]
    words = last.text.split()
    if len(words) <= 1:
        return []

    trailing_words: list[str] = []
    for word in reversed(words):
        candidate_words = [word, *trailing_words]
        if count_tokens(" ".join(candidate_words), encoding_name) <= target_overlap:
            trailing_words = candidate_words
        else:
            break

    if not trailing_words or len(trailing_words) == len(words):
        return []

    overlap_text = " ".join(trailing_words)
    ratio = len(overlap_text) / max(1, len(last.text))
    overlap_start = round(max(last.start_time, last.end_time - (last.end_time - last.start_time) * ratio), 2)
    return [_TextUnit(start_time=overlap_start, end_time=last.end_time, text=overlap_text)]


def chunk_transcript_segments(
    segments: Sequence[SegmentLike],
    config: ChunkConfig | None = None,
) -> list[ChunkCandidate]:
    """Group transcript segments into overlapping token-bounded chunks (Spec 11 §6)."""
    cfg = config or ChunkConfig()
    max_tokens = cfg.effective_max_tokens()
    overlap_tokens = max(0, min(cfg.chunk_overlap_tokens, max(0, max_tokens - 1)))

    units = _normalize_segments(segments, max_tokens, cfg.encoding_name)
    if not units:
        return []

    chunks: list[ChunkCandidate] = []
    buffer: list[_TextUnit] = []
    has_new_content = False

    def flush_buffer() -> None:
        nonlocal buffer, has_new_content
        if not buffer or not has_new_content:
            return
        text = " ".join(u.text for u in buffer)
        chunks.append(
            ChunkCandidate(
                chunk_index=len(chunks),
                text=text,
                start_time=buffer[0].start_time,
                end_time=max(buffer[0].start_time, buffer[-1].end_time),
                token_count=count_tokens(text, cfg.encoding_name),
            )
        )
        overlap_units = _build_overlap_units(buffer, overlap_tokens, max_tokens, cfg.encoding_name)
        buffer = overlap_units
        has_new_content = False

    for unit in units:
        if not buffer:
            buffer = [unit]
            has_new_content = True
            continue

        candidate_text = " ".join([*(u.text for u in buffer), unit.text])
        if count_tokens(candidate_text, cfg.encoding_name) <= max_tokens:
            buffer.append(unit)
            has_new_content = True
            continue

        if has_new_content:
            flush_buffer()

        # After flushing, try appending unit to the overlap buffer
        if buffer:
            after_overlap_text = " ".join([*(u.text for u in buffer), unit.text])
            if count_tokens(after_overlap_text, cfg.encoding_name) <= max_tokens:
                buffer.append(unit)
                has_new_content = True
            else:
                buffer = [unit]
                has_new_content = True
        else:
            buffer = [unit]
            has_new_content = True

    if has_new_content and buffer:
        flush_buffer()

    return chunks
