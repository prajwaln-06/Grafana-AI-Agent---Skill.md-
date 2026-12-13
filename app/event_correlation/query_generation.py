"""Generate one source query at a time from validated correlation inputs."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.event_correlation.errors import EventCorrelationError
from app.validator import validate_correlation_query


@dataclass(frozen=True)
class QueryGenerator:
    call: Callable[[str, dict, str | None], Any]

    def generate(self, stage: str, facts: dict, check_query: Callable[[object], str | None]) -> Any:
        """Validate independently from the prompt; one repair may correct a bad draft."""
        problem = None
        for _ in range(2):
            draft = self.call(stage, facts, problem)
            problem = validate_correlation_query(draft, check_query)
            if problem is None:
                return draft["query"]
        raise EventCorrelationError(f"The generated {stage} failed validation: {problem}",
                                    code="query_validation_failed")
