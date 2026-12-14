"""Fallback RecipeExtractor wrapping an ordered sequence of extractors."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from types import TracebackType
from typing import Self

from instagram_to_mealie.exceptions import LlmRateLimitError, LlmUnavailableError
from instagram_to_mealie.llm.base import RecipeExtractor
from instagram_to_mealie.models import ExtractedRecipe, RawPost

logger = logging.getLogger(__name__)


class FallbackRecipeExtractor:
    """Composite extractor that falls back across ordered RecipeExtractor backends."""

    def __init__(self, extractors: Sequence[RecipeExtractor]) -> None:
        """Initialize the composite extractor; requires at least one child extractor."""
        if not extractors:
            raise ValueError("extractors must not be empty")
        self._extractors: tuple[RecipeExtractor, ...] = tuple(extractors)

    def check_health(self) -> bool:
        """Return True if any configured extractor reports healthy."""
        return any(extractor.check_health() for extractor in self._extractors)

    def extract(self, post: RawPost) -> ExtractedRecipe | None:
        """Extract using the primary extractor, falling back on transient failures."""
        first_rate_limit_error: LlmRateLimitError | None = None
        last_error: LlmRateLimitError | LlmUnavailableError | None = None

        for idx, extractor in enumerate(self._extractors):
            if idx > 0 and not extractor.check_health():
                logger.warning(
                    "Skipping unhealthy fallback extractor %s",
                    type(extractor).__name__,
                )
                continue

            try:
                return extractor.extract(post)
            except (LlmRateLimitError, LlmUnavailableError) as exc:
                if isinstance(exc, LlmRateLimitError) and first_rate_limit_error is None:
                    first_rate_limit_error = exc
                last_error = exc
                if idx + 1 < len(self._extractors):
                    logger.warning(
                        "Extractor %s failed (%s); falling back to next extractor",
                        type(extractor).__name__,
                        exc,
                    )
                else:
                    logger.warning(
                        "Extractor %s failed (%s); no fallback extractors remain",
                        type(extractor).__name__,
                        exc,
                    )

        if first_rate_limit_error is not None:
            raise first_rate_limit_error
        if last_error is not None:
            raise last_error
        raise LlmUnavailableError("All configured extractors failed or were unhealthy")

    def close(self) -> None:
        """Close all child extractors exposing close(), isolating individual failures."""
        for extractor in self._extractors:
            close_fn = getattr(extractor, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    logger.exception(
                        "Error while closing fallback child extractor %s",
                        type(extractor),
                    )

    def __enter__(self) -> Self:
        """Enter runtime context and return this fallback extractor."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit runtime context and close all child extractors."""
        self.close()
