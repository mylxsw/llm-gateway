"""Request-scoped recovery for thinking upstreams that reject replayed history."""

import logging
from typing import Any

from app.providers.base import ProviderResponse
from app.rules.models import CandidateProvider
from app.services.model_turn_repair import (
    CandidateKey,
    ModelTurnRepair,
    _error_messages,
)

logger = logging.getLogger(__name__)

# A single space is the smallest value these upstreams accept; an empty string is rejected.
_PLACEHOLDER = " "


def is_reasoning_passback_error(response: ProviderResponse) -> bool:
    if response.status_code != 400:
        return False
    for source in (response.body, response.error):
        for message in _error_messages(source):
            normalized = " ".join(message.casefold().replace("\\_", "_").split())
            if (
                "reasoning_content" in normalized
                and "must be passed back" in normalized
            ):
                return True
    return False


def with_reasoning_placeholder(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Copy the body with a placeholder on every assistant turn that lost its reasoning."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body, 0

    patched: list[Any] = []
    count = 0
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("role") == "assistant"
            and not message.get("reasoning_content")
        ):
            message = {**message, "reasoning_content": _PLACEHOLDER}
            count += 1
        patched.append(message)
    if not count:
        return body, 0
    return {**body, "messages": patched}, count


class ReasoningPassbackRepair:
    """Placeholders are only sent after an upstream rejected the replayed history."""

    def __init__(self) -> None:
        self._bodies: dict[CandidateKey, dict[str, Any]] = {}
        self._repaired: set[CandidateKey] = set()

    @staticmethod
    def _key(candidate: CandidateProvider) -> CandidateKey:
        return ModelTurnRepair._key(candidate)

    def prepare(
        self, candidate: CandidateProvider, body: dict[str, Any]
    ) -> dict[str, Any]:
        key = self._key(candidate)
        self._bodies[key] = body
        if key not in self._repaired:
            return body
        return with_reasoning_placeholder(body)[0]

    def try_repair(
        self, candidate: CandidateProvider, response: ProviderResponse
    ) -> bool:
        key = self._key(candidate)
        if key in self._repaired or not is_reasoning_passback_error(response):
            return False
        _, count = with_reasoning_placeholder(self._bodies.get(key, {}))
        if not count:
            return False
        self._repaired.add(key)
        logger.warning(
            "Reasoning passback recovery: provider_id=%s model=%s turns=%s; "
            "upstream rejected history without reasoning_content, so a placeholder "
            "is replayed and the model sees a blank reasoning chain for those turns",
            candidate.provider_id,
            candidate.target_model,
            count,
        )
        return True
