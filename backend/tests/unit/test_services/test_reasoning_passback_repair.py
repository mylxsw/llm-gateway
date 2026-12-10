import copy
import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest

from app.common.time import utc_now
from app.domain.model import ModelMapping
from app.providers.base import ProviderResponse
from app.rules.models import CandidateProvider
from app.services.proxy_service import ProxyService
from app.services.reasoning_passback_repair import (
    ReasoningPassbackRepair,
    is_reasoning_passback_error,
    with_reasoning_placeholder,
)
from app.services.retry_handler import RetryHandler
from app.services.strategy import PriorityStrategy


ERROR = "The `reasoning_content` in the thinking mode must be passed back to the API."


def candidate(provider_id=1):
    return CandidateProvider(
        provider_id=provider_id,
        provider_name="test",
        base_url="https://example.com",
        api_key="test",
        protocol="openai",
        target_model="deepseek-flash",
        priority=provider_id,
    )


@pytest.mark.parametrize(
    "body",
    [
        ERROR,
        ERROR.encode(),
        {"error": {"message": ERROR}},
        json.dumps({"error": {"message": ERROR}}).encode(),
        {"error": {"metadata": {"raw": json.dumps({"error": {"message": ERROR}})}}},
        {"message": "REASONING_CONTENT in the thinking mode\nMUST BE PASSED BACK"},
        {"error": {"message": "The `reasoning\\_content` must be passed back to the API."}},
        json.dumps(json.dumps({"error": ERROR})),
    ],
)
def test_error_formats(body):
    assert is_reasoning_passback_error(ProviderResponse(status_code=400, body=body))


@pytest.mark.parametrize(
    "response",
    [
        ProviderResponse(status_code=500, error=ERROR),
        ProviderResponse(status_code=200, body=ERROR),
        ProviderResponse(status_code=400, body={"error": {"message": "Invalid tools"}}),
        ProviderResponse(status_code=400, body={"request": {"message": ERROR}}),
        ProviderResponse(
            status_code=400,
            body={"error": {"metadata": {"previous_errors": [{"message": ERROR}]}}},
        ),
        ProviderResponse(
            status_code=400,
            body={"error": {"message": "reasoning_content", "metadata": {"raw": "rejected"}}},
        ),
        ProviderResponse(status_code=400, body={"error": "reasoning_content"}, error="rejected"),
        ProviderResponse(
            status_code=400,
            body={"error": {"message": "content[].thinking must be passed back to the API."}},
        ),
        ProviderResponse(status_code=400, body=[ERROR]),
        ProviderResponse(status_code=400, body=42),
        ProviderResponse(status_code=400, body=b"\xff"),
    ],
)
def test_nonmatching_errors(response):
    assert not is_reasoning_passback_error(response)


def test_error_field_and_depth_limit():
    assert is_reasoning_passback_error(ProviderResponse(status_code=400, error=ERROR))
    nested = ERROR
    for _ in range(20):
        nested = {"error": nested}
    assert not is_reasoning_passback_error(ProviderResponse(status_code=400, body=nested))


def test_placeholder_fills_only_assistant_turns_without_reasoning():
    body = {
        "model": "deepseek-flash",
        "tools": [{"type": "function"}],
        "messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "content": "done", "reasoning_content": ""},
            {"role": "assistant", "content": "done", "reasoning_content": None},
            {"role": "assistant", "content": "done", "reasoning_content": "real chain"},
            "not a message",
        ],
    }
    original = copy.deepcopy(body)
    repaired, count = with_reasoning_placeholder(body)

    assert count == 3
    assert body == original
    assert repaired["messages"][1]["reasoning_content"] == " "
    assert repaired["messages"][3]["reasoning_content"] == " "
    assert repaired["messages"][4]["reasoning_content"] == " "
    assert repaired["messages"][5] == original["messages"][5]
    assert repaired["messages"][0] == original["messages"][0]
    assert repaired["messages"][2] == original["messages"][2]
    assert repaired["messages"][6] == "not a message"
    assert repaired["tools"] is body["tools"]

    repaired["messages"][1]["content"] = "changed"
    assert body == original


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"messages": []},
        {"messages": "invalid"},
        {"messages": None},
        {"messages": [{"role": "user", "content": "hello"}]},
        {"messages": [{"role": "assistant", "reasoning_content": "real chain"}]},
        {"messages": [{"role": "assistant", "reasoning_content": {"text": "chain"}}]},
        {"input": [{"type": "reasoning"}]},
    ],
)
def test_placeholder_noop(body):
    repaired, count = with_reasoning_placeholder(body)
    assert count == 0
    assert repaired is body


def test_state_isolation_and_single_repair():
    state = ReasoningPassbackRepair()
    first = candidate()
    second = replace(first, target_model="other-model")
    body = {"messages": [{"role": "assistant", "content": "partial"}]}
    error = ProviderResponse(status_code=400, error=ERROR)

    assert state.prepare(first, body) is body
    assert not state.try_repair(first, ProviderResponse(status_code=400, error="bad"))
    assert state.try_repair(first, error)
    assert not state.try_repair(first, error)
    assert state.prepare(first, body)["messages"][0]["reasoning_content"] == " "
    assert state.prepare(second, body) is body
    assert state.prepare(replace(first, provider_mapping_id=99), body) is body
    assert ReasoningPassbackRepair().prepare(first, body) is body


def test_no_repair_without_a_patchable_body():
    state = ReasoningPassbackRepair()
    provider = candidate()
    error = ProviderResponse(status_code=400, error=ERROR)

    assert not state.try_repair(provider, error)
    state.prepare(provider, {"messages": [{"role": "user", "content": "hello"}]})
    assert not state.try_repair(provider, error)
    assert state.prepare(provider, {"messages": [{"role": "user"}]}) == {
        "messages": [{"role": "user"}]
    }


def test_prepare_patches_the_fresh_body_of_every_attempt():
    state = ReasoningPassbackRepair()
    provider = candidate()
    state.prepare(provider, {"messages": [{"role": "assistant", "content": "first"}]})
    assert state.try_repair(provider, ProviderResponse(status_code=400, error=ERROR))

    later = {"messages": [{"role": "assistant", "content": "second"}]}
    repaired = state.prepare(provider, later)
    assert repaired["messages"][0]["reasoning_content"] == " "
    assert later["messages"][0] == {"role": "assistant", "content": "second"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("repair_succeeds", [False, True])
async def test_retry_sends_placeholder_once_then_fails_over(stream, repair_succeeds):
    handler = RetryHandler(PriorityStrategy())
    handler.max_retries = 1
    handler.retry_delay_ms = 0
    state = ReasoningPassbackRepair()
    providers = [candidate(), candidate(2)]
    bodies = []

    def response_for(provider):
        prepared = state.prepare(
            provider, {"messages": [{"role": "assistant", "content": "partial"}]}
        )
        bodies.append((provider.provider_id, copy.deepcopy(prepared)))
        if provider.provider_id == 2 or (repair_succeeds and len(bodies) == 2):
            return ProviderResponse(status_code=200, body={"ok": True})
        return ProviderResponse(status_code=400, error=ERROR)

    async def forward(provider):
        return response_for(provider)

    async def forward_stream(provider):
        response = response_for(provider)
        yield b"ok" if response.is_success else b"failure", response

    kwargs = dict(repair_request=state.try_repair)
    if stream:
        output = [
            item
            async for item in handler.execute_with_retry_stream(
                providers, "deepseek-flash", forward_stream, **kwargs
            )
        ]
        assert output[-1][1].status_code == 200
    else:
        result = await handler.execute_with_retry(
            providers, "deepseek-flash", forward, **kwargs
        )
        assert result.success

    assert [provider for provider, _ in bodies] == (
        [1, 1] if repair_succeeds else [1, 1, 2]
    )
    assert [
        body["messages"][0].get("reasoning_content") for _, body in bodies
    ] == ([None, " "] if repair_succeeds else [None, " ", None])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("repair_succeeds", [False, True])
async def test_proxy_repairs_rejected_history_and_logs_each_attempt(stream, repair_succeeds):
    now = utc_now()
    mapping = ModelMapping(
        requested_model="coding/auto",
        strategy="priority",
        matching_rules=None,
        capabilities=None,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    candidates = [
        CandidateProvider(
            provider_id=index,
            provider_name=name,
            base_url="https://example.com",
            protocol="openai",
            api_key="test",
            target_model=name,
            priority=index,
        )
        for index, name in enumerate(("first", "fallback"), 1)
    ]
    service = ProxyService(
        model_repo=AsyncMock(), provider_repo=AsyncMock(), log_repo=AsyncMock()
    )
    service._resolve_candidates = AsyncMock(
        return_value=(mapping, candidates, 0, "openai", {})
    )
    body = {
        "model": "coding/auto",
        "stream": stream,
        "tools": [{"type": "function", "function": {"name": "inspect"}}],
        "messages": [
            {"role": "user", "content": "Create a cover"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_function_1",
                        "type": "function",
                        "function": {"name": "inspect", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_function_1", "content": "Constraints"},
            {"role": "user", "content": "Continue"},
        ],
    }
    original = copy.deepcopy(body)
    calls = []
    error_body = json.dumps({"error": {"message": ERROR}}).encode()
    success_body = b'{"id":"ok","choices":[],"usage":{"completion_tokens":2}}'

    def response(kwargs):
        calls.append(copy.deepcopy(kwargs))
        success = kwargs["target_model"] == "fallback" or (
            repair_succeeds and len(calls) == 2
        )
        return ProviderResponse(
            status_code=200 if success else 400,
            headers={
                "content-type": "text/event-stream"
                if stream and success
                else "application/json"
            },
            body=success_body if success else error_body,
        )

    async def forward(**kwargs):
        return response(kwargs)

    async def forward_stream(**kwargs):
        upstream_response = response(kwargs)
        yield (
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            if upstream_response.is_success
            else error_body,
            upstream_response,
        )

    client = AsyncMock()
    client.forward = AsyncMock(side_effect=forward)
    client.forward_stream = forward_stream
    request = dict(
        api_key_id=1,
        api_key_name="test",
        request_protocol="openai",
        path="/v1/chat/completions",
        request_url="/v1/chat/completions",
        method="POST",
        headers={},
        body=body,
    )
    with patch("app.services.proxy_service.get_provider_client", return_value=client):
        if stream:
            result, output, metadata = await service.process_request_stream(**request)
            chunks = [chunk async for chunk in output]
            assert b"ok" in b"".join(chunks)
        else:
            result, metadata = await service.process_request(**request)
            assert result.body == success_body

    assert result.status_code == 200
    expected_calls = ["first", "first"] if repair_succeeds else ["first", "first", "fallback"]
    assert [call["target_model"] for call in calls] == expected_calls
    assert body == original
    assert metadata["retry_count"] == len(expected_calls) - 1
    for index, call in enumerate(calls):
        repaired = index == 1
        messages = call["body"]["messages"]
        assert [message.get("reasoning_content") for message in messages] == (
            [None, " ", None, None] if repaired else [None] * 4
        )
    final_log = service.log_repo.update.await_args.args[1]
    assert final_log.converted_request_body == calls[-1]["body"]
    assert final_log.request_body == original
