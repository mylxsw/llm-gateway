"""
Protocol Converters Implementation

Uses llm_api_converter SDK for protocol conversion through
Intermediate Representation (IR).
"""

from __future__ import annotations

import copy
import json
import logging
import time
import uuid
from contextlib import aclosing

from typing import Any, AsyncGenerator, Dict, Iterator, List, Optional, Union

import anyio

from app.common.reasoning import (
    ANTHROPIC_THINKING_STYLE_OPTION,
    normalize_reasoning_for_anthropic,
    normalize_reasoning_for_openai,
)
from app.common.usage_extractor import extract_usage_details
from app.common.stream_heartbeat import with_heartbeat

from .base import (
    ConversionResult,
    DEFAULT_MAX_TOKENS,
    IRequestConverter,
    IResponseConverter,
    IStreamConverter,
    Protocol,
    ProtocolConversionError,
    ValidationError,
)

# Import llm_api_converter SDK
try:
    import os
    import sys

    # Add llm_api_converter to path if needed
    llm_converter_path = os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "..", "llm_api_converter"
    )
    if llm_converter_path not in sys.path:
        sys.path.insert(0, os.path.abspath(llm_converter_path))

    from api_protocol_converter import (
        Protocol as SDKProtocol,
    )
    from api_protocol_converter import (
        convert_request,
        convert_response,
    )
    from api_protocol_converter.converters import (
        AnthropicMessagesDecoder,
        AnthropicMessagesEncoder,
        OpenAIChatDecoder,
        OpenAIChatEncoder,
        OpenAIResponsesDecoder,
        OpenAIResponsesEncoder,
    )
    from api_protocol_converter.ir import (
        IRRequest,
        IRResponse,
        IRStreamEvent,
        StopReason,
        StreamEventType,
    )
    from api_protocol_converter.stream import SSEFormatter, SSEParser
    from api_protocol_converter.converters.openai_chat_stream import OpenAIChatStreamBlocks
    from api_protocol_converter.converters.thinking_extra import (
        strip_anthropic_extra,
        thinking_extra,
    )

    _HAS_SDK = True
except ImportError as e:
    _HAS_SDK = False
    _SDK_IMPORT_ERROR = str(e)

logger = logging.getLogger(__name__)

ANTHROPIC_HEARTBEAT_INTERVAL_SECONDS = 15.0

_OPENAI_CHAT_PATH = "/v1/chat/completions"
_OPENAI_COMPLETIONS_PATH = "/v1/completions"
_OPENAI_EMBEDDINGS_PATH = "/v1/embeddings"
_OPENAI_RESPONSES_PATH = "/v1/responses"
_OPENAI_IMAGE_PATHS = {
    "/v1/images/generations",
    "/v1/images/edits",
    "/v1/images/variations",
}


def _usage_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return default


def _anthropic_usage_total_input(usage: Dict[str, Any]) -> int:
    return (
        _usage_int(usage.get("input_tokens"))
        + _usage_int(usage.get("cache_creation_input_tokens"))
        + _usage_int(usage.get("cache_read_input_tokens"))
    )


def _openai_usage_cache_read(usage: Dict[str, Any]) -> int:
    details = (
        usage.get("input_tokens_details")
        or usage.get("prompt_tokens_details")
        or {}
    )
    if isinstance(details, dict):
        return _usage_int(details.get("cached_tokens"))
    return _usage_int(usage.get("cached_tokens"))


def _openai_usage_uncached_input(usage: Dict[str, Any]) -> int:
    prompt_tokens = _usage_int(
        usage.get("prompt_tokens"),
        _usage_int(usage.get("input_tokens")),
    )
    return max(prompt_tokens - _openai_usage_cache_read(usage), 0)


def _protocol_to_sdk(protocol: Protocol) -> "SDKProtocol":
    """Convert internal Protocol to SDK Protocol."""
    mapping = {
        Protocol.OPENAI: SDKProtocol.OPENAI_CHAT,
        Protocol.OPENAI_RESPONSES: SDKProtocol.OPENAI_RESPONSES,
        Protocol.ANTHROPIC: SDKProtocol.ANTHROPIC_MESSAGES,
    }
    if protocol not in mapping:
        raise ValueError(f"Protocol {protocol.value} is not available in SDK mapping")
    return mapping[protocol]


def _normalize_openai_tooling_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalize legacy OpenAI function-calling fields to modern tool-calling fields.

    - functions -> tools
    - function_call -> tool_choice
    """
    out = copy.deepcopy(body)

    # Legacy: functions + function_call -> tools + tool_choice
    if "tools" not in out and isinstance(out.get("functions"), list):
        tools: List[Dict[str, Any]] = []
        for fn in out["functions"]:
            if not isinstance(fn, dict):
                continue
            name = fn.get("name")
            if not isinstance(name, str) or not name:
                continue
            tool: Dict[str, Any] = {"type": "function", "function": {}}
            tool_fn = tool["function"]
            tool_fn["name"] = name
            if isinstance(fn.get("description"), str):
                tool_fn["description"] = fn.get("description")
            if isinstance(fn.get("parameters"), dict):
                tool_fn["parameters"] = fn.get("parameters")
            tools.append(tool)
        if tools:
            out["tools"] = tools

    if "tool_choice" not in out and "function_call" in out:
        fc = out.get("function_call")
        if isinstance(fc, str):
            out["tool_choice"] = fc
        elif isinstance(fc, dict):
            name = fc.get("name")
            if isinstance(name, str) and name:
                out["tool_choice"] = {"type": "function", "function": {"name": name}}

    return out


def _normalize_openai_responses_tooling_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalize OpenAI Responses tooling fields to the shape expected by SDK decoder.

    The upstream SDK decoder currently expects:
    - tool_choice: {"type": "..."} or {"type":"function","name":"..."}
    - tools.function: {"type":"function","name":"...","parameters":...}
    """
    out = copy.deepcopy(body)

    if "tool_choice" in out:
        raw_tool_choice = out.get("tool_choice")
        normalized_tool_choice: Optional[Dict[str, Any]] = None

        if isinstance(raw_tool_choice, str):
            normalized_tool_choice = {"type": raw_tool_choice}
        elif isinstance(raw_tool_choice, dict):
            choice_type = raw_tool_choice.get("type")
            if (
                choice_type == "function"
                and isinstance(raw_tool_choice.get("function"), dict)
                and isinstance(raw_tool_choice["function"].get("name"), str)
                and raw_tool_choice["function"]["name"]
            ):
                normalized_tool_choice = {
                    "type": "function",
                    "name": raw_tool_choice["function"]["name"],
                }
            else:
                normalized_tool_choice = raw_tool_choice

        if normalized_tool_choice is None:
            del out["tool_choice"]
        else:
            out["tool_choice"] = normalized_tool_choice

    if isinstance(out.get("tools"), list):
        normalized_tools: List[Dict[str, Any]] = []
        for tool in out["tools"]:
            if not isinstance(tool, dict):
                continue

            tool_type = tool.get("type", "function")
            if tool_type != "function":
                normalized_tools.append(tool)
                continue

            # Chat Completions-style function tool.
            if isinstance(tool.get("function"), dict):
                fn = tool["function"]
                name = fn.get("name")
                if not isinstance(name, str) or not name:
                    continue
                normalized_tool: Dict[str, Any] = {"type": "function", "name": name}
                if isinstance(fn.get("description"), str):
                    normalized_tool["description"] = fn.get("description")
                if isinstance(fn.get("parameters"), dict):
                    normalized_tool["parameters"] = fn.get("parameters")
                if isinstance(fn.get("strict"), bool):
                    normalized_tool["strict"] = fn.get("strict")
                normalized_tools.append(normalized_tool)
                continue

            # Responses-style function tool.
            if isinstance(tool.get("name"), str) and tool.get("name"):
                normalized_tools.append(tool)

        out["tools"] = normalized_tools

    return out


def _build_gemini_generate_path(model: str, stream: bool) -> str:
    suffix = "streamGenerateContent?alt=sse" if stream else "generateContent"
    return f"/v1beta/models/{model}:{suffix}"


def _map_openai_finish_reason_to_gemini(reason: Optional[str]) -> Optional[str]:
    mapping = {
        "stop": "STOP",
        "length": "MAX_TOKENS",
        "tool_calls": "STOP",
        "content_filter": "SAFETY",
    }
    if reason is None:
        return None
    return mapping.get(reason, "STOP")


def _map_gemini_finish_reason_to_openai(reason: Optional[str]) -> Optional[str]:
    mapping = {
        "STOP": "stop",
        "MAX_TOKENS": "length",
        "SAFETY": "content_filter",
        "RECITATION": "content_filter",
    }
    if reason is None:
        return None
    return mapping.get(reason, "stop")


def _normalize_prompt_to_text(prompt: Any) -> str:
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        parts: list[str] = []
        for item in prompt:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, (int, float)):
                parts.append(str(item))
        return "\n".join([p for p in parts if p])
    if prompt is None:
        return ""
    return str(prompt)


def _openai_completions_to_chat_request(body: Dict[str, Any]) -> Dict[str, Any]:
    prompt = _normalize_prompt_to_text(body.get("prompt"))
    out: Dict[str, Any] = {
        "model": body.get("model"),
        "messages": [{"role": "user", "content": prompt}],
    }
    passthrough = (
        "temperature",
        "top_p",
        "n",
        "stream",
        "stop",
        "max_tokens",
        "presence_penalty",
        "frequency_penalty",
        "logprobs",
        "user",
        "reasoning",
    )
    for key in passthrough:
        if key in body:
            out[key] = body[key]
    return out


def _safe_json_loads(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    try:
        return json.loads(text)
    except Exception:
        return text


def _normalize_openai_embedding_inputs(input_value: Any) -> list[str]:
    if isinstance(input_value, str):
        return [input_value]
    if isinstance(input_value, list):
        out: list[str] = []
        for item in input_value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, list) and all(isinstance(x, int) for x in item):
                out.append(" ".join(str(x) for x in item))
            elif isinstance(item, int):
                out.append(str(item))
            else:
                out.append(str(item))
        return out
    if input_value is None:
        return [""]
    return [str(input_value)]


def _openai_embeddings_to_gemini_request(
    body: Dict[str, Any],
    target_model: str,
) -> ConversionResult:
    inputs = _normalize_openai_embedding_inputs(body.get("input"))
    output_dim = body.get("dimensions")

    if len(inputs) <= 1:
        payload: Dict[str, Any] = {
            "content": {"parts": [{"text": inputs[0] if inputs else ""}]},
        }
        if isinstance(output_dim, int) and output_dim > 0:
            payload["outputDimensionality"] = output_dim
        return ConversionResult(
            path=f"/v1beta/models/{target_model}:embedContent",
            body=payload,
        )

    requests: list[Dict[str, Any]] = []
    for text in inputs:
        req: Dict[str, Any] = {
            "model": f"models/{target_model}",
            "content": {"parts": [{"text": text}]},
        }
        if isinstance(output_dim, int) and output_dim > 0:
            req["outputDimensionality"] = output_dim
        requests.append(req)

    return ConversionResult(
        path=f"/v1beta/models/{target_model}:batchEmbedContents",
        body={"requests": requests},
    )


def _size_to_aspect_ratio(size: Any) -> Optional[str]:
    mapping = {
        "1024x1024": "1:1",
        "1024x1536": "2:3",
        "1536x1024": "3:2",
        "1024x1792": "9:16",
        "1792x1024": "16:9",
    }
    if isinstance(size, str):
        return mapping.get(size)
    return None


def _openai_images_to_gemini_request(
    body: Dict[str, Any],
    target_model: str,
    path: str,
) -> ConversionResult:
    prompt = body.get("prompt")
    prompt_text = prompt if isinstance(prompt, str) else ""
    parts: list[Dict[str, Any]] = []
    if prompt_text:
        parts.append({"text": prompt_text})

    files = body.get("_files")
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            data = item.get("data")
            if not isinstance(data, (bytes, bytearray)):
                continue
            import base64

            b64 = base64.b64encode(bytes(data)).decode("utf-8")
            parts.append(
                {
                    "inlineData": {
                        "mimeType": item.get("content_type") or "image/png",
                        "data": b64,
                    }
                }
            )

    if not parts:
        parts.append({"text": "Generate an image"})

    payload: Dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseModalities": ["IMAGE"]},
    }
    aspect_ratio = _size_to_aspect_ratio(body.get("size"))
    if aspect_ratio:
        payload["generationConfig"]["imageConfig"] = {"aspectRatio": aspect_ratio}

    return ConversionResult(
        path=f"/v1beta/models/{target_model}:generateContent",
        body=payload,
    )


def _openai_content_to_gemini_parts(content: Any) -> list[Dict[str, Any]]:
    parts: list[Dict[str, Any]] = []
    if isinstance(content, str):
        if content:
            parts.append({"text": content})
        return parts

    if isinstance(content, dict):
        content = [content]

    if not isinstance(content, list):
        if content is not None:
            parts.append({"text": str(content)})
        return parts

    for block in content:
        if isinstance(block, str):
            if block:
                parts.append({"text": block})
            continue
        if not isinstance(block, dict):
            continue

        block_type = block.get("type")
        if block_type in ("text", "input_text", "output_text"):
            text = block.get("text") or block.get("content")
            if isinstance(text, str) and text:
                parts.append({"text": text})
            continue

        if block_type in ("image_url", "input_image"):
            image_url = block.get("image_url")
            url = None
            if isinstance(image_url, dict):
                url = image_url.get("url")
            elif isinstance(image_url, str):
                url = image_url
            if isinstance(url, str) and url:
                if url.startswith("data:") and ";base64," in url:
                    prefix, encoded = url.split(";base64,", 1)
                    mime = prefix[5:] if prefix.startswith("data:") else "image/png"
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": mime,
                                "data": encoded,
                            }
                        }
                    )
                else:
                    parts.append(
                        {
                            "fileData": {
                                "mimeType": "image/*",
                                "fileUri": url,
                            }
                        }
                    )
            continue

        text = block.get("text")
        if isinstance(text, str) and text:
            parts.append({"text": text})

    return parts


def _clean_gemini_schema(schema: Any) -> Any:
    """Recursively remove unsupported keys from JSON schema for Gemini API."""
    if isinstance(schema, list):
        cleaned_list = [_clean_gemini_schema(item) for item in schema]
        return [item for item in cleaned_list if item not in (None, {}, [], ())]
    if not isinstance(schema, dict):
        return schema

    unsupported_keys = {
        "additionalProperties",
        "allOf",
        "const",
        "contains",
        "contentEncoding",
        "contentMediaType",
        "contentSchema",
        "dependencies",
        "dependentRequired",
        "dependentSchemas",
        "else",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "if",
        "maxContains",
        "multipleOf",
        "not",
        "patternProperties",
        "prefixItems",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
    cleaned = {}
    for k, v in schema.items():
        if k in unsupported_keys or k.startswith("$"):
            continue
        if k in ("default", "example"):
            cleaned_value = copy.deepcopy(v)
        else:
            cleaned_value = _clean_gemini_schema(v)
        if k == "required" and cleaned_value == []:
            continue
        if cleaned_value in (None, {}, [], ()):
            continue
        cleaned[k] = cleaned_value
    return cleaned


def sanitize_gemini_request_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """Strip unsupported schema keywords from Gemini request payloads."""
    out = copy.deepcopy(body)

    tools = out.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            declarations = tool.get("functionDeclarations")
            if not isinstance(declarations, list):
                continue
            for decl in declarations:
                if not isinstance(decl, dict):
                    continue
                params = decl.get("parameters")
                if isinstance(params, dict):
                    cleaned_params = _clean_gemini_schema(params)
                    if cleaned_params:
                        decl["parameters"] = cleaned_params
                    else:
                        decl.pop("parameters", None)

    generation_config = out.get("generationConfig")
    if isinstance(generation_config, dict):
        response_schema = generation_config.get("responseSchema")
        if isinstance(response_schema, dict):
            cleaned_schema = _clean_gemini_schema(response_schema)
            if cleaned_schema:
                generation_config["responseSchema"] = cleaned_schema
            else:
                generation_config.pop("responseSchema", None)

    return out


def _sanitize_gemini_request_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """Backward-compatible private alias for Gemini request sanitization."""
    return sanitize_gemini_request_body(body)


_ANTHROPIC_TOP_LEVEL_COMBINATORS = ("anyOf", "oneOf", "allOf")


def sanitize_anthropic_tool_schema(schema: Any) -> Any:
    """Strip top-level anyOf/oneOf/allOf from a tool input schema for Anthropic.

    The Anthropic API rejects ``tool.input_schema`` that has ``anyOf``,
    ``oneOf``, or ``allOf`` at the top level. This collapses those combinators
    into a plain object schema:

    - each branch's ``properties`` is merged into the top-level ``properties``
      (union; existing keys win),
    - top-level ``required`` is cleared (mutually-exclusive branches cannot be
      expressed as a single required list),
    - the combinator keys are removed and ``type``/``properties`` are ensured.

    Only the top level is touched; nested combinators are valid for Anthropic
    and are left intact. Returns a deep copy and never mutates the input.
    """
    if not isinstance(schema, dict):
        return schema

    if not any(key in schema for key in _ANTHROPIC_TOP_LEVEL_COMBINATORS):
        return copy.deepcopy(schema)

    cleaned = copy.deepcopy(schema)
    merged_properties: Dict[str, Any] = dict(cleaned.get("properties") or {})

    for key in _ANTHROPIC_TOP_LEVEL_COMBINATORS:
        branches = cleaned.pop(key, None)
        if not isinstance(branches, list):
            continue
        for branch in branches:
            if not isinstance(branch, dict):
                continue
            branch_properties = branch.get("properties")
            if isinstance(branch_properties, dict):
                for prop_name, prop_schema in branch_properties.items():
                    merged_properties.setdefault(prop_name, prop_schema)

    cleaned["type"] = "object"
    cleaned["properties"] = merged_properties
    cleaned["required"] = []
    return cleaned


def sanitize_anthropic_tools(tools: Any) -> Any:
    """Strip top-level combinators from OpenAI-format tool parameters.

    Mirrors :func:`sanitize_gemini_request_body`'s defensive traversal: walks
    ``tools[].function.parameters`` and rewrites each via
    :func:`sanitize_anthropic_tool_schema`. Non-dict / malformed entries are
    skipped. Returns a new list and never mutates the input.
    """
    if not isinstance(tools, list):
        return tools

    out: List[Any] = []
    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue
        new_tool = copy.deepcopy(tool)
        function = new_tool.get("function")
        if isinstance(function, dict):
            params = function.get("parameters")
            if isinstance(params, dict):
                function["parameters"] = sanitize_anthropic_tool_schema(params)
        out.append(new_tool)
    return out


def _openai_tools_to_gemini_tools(tools: Any) -> Optional[list[Dict[str, Any]]]:
    if not isinstance(tools, list):
        return None
    declarations: list[Dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") != "function":
            continue
        fn = tool.get("function")
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        decl: Dict[str, Any] = {"name": name}
        if isinstance(fn.get("description"), str):
            decl["description"] = fn["description"]
        params = fn.get("parameters")
        if isinstance(params, dict):
            cleaned_params = _clean_gemini_schema(params)
            if cleaned_params.get("properties"):
                decl["parameters"] = cleaned_params
            elif cleaned_params.get("type") and len(cleaned_params) > 1:
                decl["parameters"] = cleaned_params
        declarations.append(decl)

    if not declarations:
        return None
    return [{"functionDeclarations": declarations}]


def _openai_tool_choice_to_gemini_tool_config(choice: Any) -> Optional[Dict[str, Any]]:
    if choice is None:
        return None

    if isinstance(choice, str):
        mode = "AUTO"
        if choice == "none":
            mode = "NONE"
        elif choice in ("required", "any"):
            mode = "ANY"
        return {"functionCallingConfig": {"mode": mode}}

    if isinstance(choice, dict):
        if choice.get("type") == "function":
            fn = choice.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                return {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": [fn["name"]],
                    }
                }
        choice_type = choice.get("type")
        if isinstance(choice_type, str):
            mode = "AUTO"
            if choice_type == "none":
                mode = "NONE"
            elif choice_type in ("required", "any"):
                mode = "ANY"
            return {"functionCallingConfig": {"mode": mode}}
    return None


def _openai_chat_to_gemini_request(
    body: Dict[str, Any],
    target_model: str,
) -> ConversionResult:
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise ValidationError("messages", "OpenAI request missing messages array")

    contents: list[Dict[str, Any]] = []
    system_parts: list[Dict[str, Any]] = []
    tool_call_names: dict[str, str] = {}

    for msg in messages:
        if not isinstance(msg, dict):
            continue

        role = msg.get("role") if isinstance(msg.get("role"), str) else "user"
        if role == "system":
            system_parts.extend(_openai_content_to_gemini_parts(msg.get("content")))
            continue

        if role == "tool":
            parts = []
        else:
            parts = _openai_content_to_gemini_parts(msg.get("content"))

        if role == "assistant":
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function")
                    if not isinstance(fn, dict):
                        continue
                    name = fn.get("name")
                    if not isinstance(name, str) or not name:
                        continue
                    args = _safe_json_loads(fn.get("arguments"))
                    if not isinstance(args, dict):
                        args = {"value": args}
                    
                    fc_payload: Dict[str, Any] = {"name": name, "args": args}
                    call_id = tc.get("id")
                    if call_id:
                        fc_payload["id"] = call_id
                        tool_call_names[str(call_id)] = name

                    part: Dict[str, Any] = {"functionCall": fc_payload}
                    extra_content = tc.get("extra_content")
                    if isinstance(extra_content, dict):
                        google_extra = extra_content.get("google")
                        if isinstance(google_extra, dict):
                            ts = google_extra.get("thought_signature")
                            if ts:
                                part["thoughtSignature"] = ts
                    parts.append(part)

        if role == "tool":
            tool_call_id = msg.get("tool_call_id")
            response_name = (
                msg.get("name")
                or (tool_call_names.get(str(tool_call_id)) if tool_call_id else None)
                or "tool"
            )
            tool_payload: Any = msg.get("content")
            if isinstance(tool_payload, str):
                tool_payload = _safe_json_loads(tool_payload)
            tool_response: Dict[str, Any] = {
                "name": response_name,
                "response": {"content": tool_payload},
            }
            if tool_call_id:
                tool_response["id"] = tool_call_id
            parts.append(
                {
                    "functionResponse": tool_response
                }
            )
            role = "user"

        target_role = "model" if role == "assistant" else "user"
        if not parts:
            parts = [{"text": ""}]
            
        if contents and contents[-1]["role"] == target_role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append(
                {
                    "role": target_role,
                    "parts": parts,
                }
            )

    out: Dict[str, Any] = {"contents": contents or [{"role": "user", "parts": [{"text": ""}]}]}

    if system_parts:
        out["systemInstruction"] = {"parts": system_parts}

    tools = _openai_tools_to_gemini_tools(body.get("tools"))
    if tools:
        out["tools"] = tools

    tool_config = _openai_tool_choice_to_gemini_tool_config(body.get("tool_choice"))
    if tool_config:
        out["toolConfig"] = tool_config

    generation_config: Dict[str, Any] = {}
    for src, dst in (
        ("temperature", "temperature"),
        ("top_p", "topP"),
        ("top_k", "topK"),
    ):
        if body.get(src) is not None:
            generation_config[dst] = body.get(src)

    max_tokens = body.get("max_completion_tokens")
    if max_tokens is None:
        max_tokens = body.get("max_tokens")
    if isinstance(max_tokens, int):
        generation_config["maxOutputTokens"] = max_tokens

    stop = body.get("stop")
    if isinstance(stop, str):
        generation_config["stopSequences"] = [stop]
    elif isinstance(stop, list):
        seqs = [x for x in stop if isinstance(x, str)]
        if seqs:
            generation_config["stopSequences"] = seqs

    response_format = body.get("response_format")
    if isinstance(response_format, dict):
        r_type = response_format.get("type")
        if r_type in ("json_object", "json_schema"):
            generation_config["responseMimeType"] = "application/json"
            schema_payload = response_format.get("json_schema")
            if isinstance(schema_payload, dict):
                schema = schema_payload.get("schema")
                if isinstance(schema, dict):
                    generation_config["responseSchema"] = schema

    if generation_config:
        out["generationConfig"] = generation_config

    stream = bool(body.get("stream"))
    return ConversionResult(
        path=_build_gemini_generate_path(target_model, stream),
        body=sanitize_gemini_request_body(out),
    )


def _gemini_request_to_openai_chat(
    path: str,
    body: Dict[str, Any],
    target_model: str,
) -> ConversionResult:
    if path.endswith(":embedContent") or path.endswith(":batchEmbedContents"):
        requests = body.get("requests")
        if isinstance(requests, list):
            inputs: list[str] = []
            for item in requests:
                if not isinstance(item, dict):
                    continue
                content = item.get("content", {})
                text = ""
                if isinstance(content, dict):
                    parts = content.get("parts")
                    if isinstance(parts, list):
                        for part in parts:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                text += part["text"]
                inputs.append(text)
            return ConversionResult(
                path=_OPENAI_EMBEDDINGS_PATH,
                body={"model": target_model, "input": inputs},
            )

        content = body.get("content", {})
        text = ""
        if isinstance(content, dict):
            parts = content.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        text += part["text"]
        return ConversionResult(
            path=_OPENAI_EMBEDDINGS_PATH,
            body={"model": target_model, "input": text},
        )

    contents = body.get("contents")
    if not isinstance(contents, list):
        raise ValidationError("contents", "Gemini request missing contents array")

    messages: list[Dict[str, Any]] = []
    for content in contents:
        if not isinstance(content, dict):
            continue
        role = content.get("role")
        openai_role = "assistant" if role == "model" else "user"
        parts = content.get("parts")
        text_blocks: list[Dict[str, Any]] = []
        tool_calls: list[Dict[str, Any]] = []
        if isinstance(parts, list):
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    text_blocks.append({"type": "text", "text": part["text"]})
                fc = part.get("functionCall")
                if isinstance(fc, dict) and isinstance(fc.get("name"), str):
                    args = fc.get("args")
                    tool_call: Dict[str, Any] = {
                        "id": fc.get("id") or f"call_{uuid.uuid4().hex}",
                        "type": "function",
                        "function": {
                            "name": fc["name"],
                            "arguments": json.dumps(args or {}, ensure_ascii=False),
                        },
                    }
                    ts = part.get("thoughtSignature") or part.get("thought_signature")
                    if ts:
                        tool_call["extra_content"] = {"google": {"thought_signature": ts}}
                    tool_calls.append(tool_call)
                fr = part.get("functionResponse")
                if isinstance(fr, dict):
                    tool_name = fr.get("name") if isinstance(fr.get("name"), str) else "tool"
                    tool_content = fr.get("response", {}).get("content")
                    tool_msg: Dict[str, Any] = {
                        "role": "tool",
                        "name": tool_name,
                        "content": json.dumps(tool_content, ensure_ascii=False),
                    }
                    if "id" in fr:
                        tool_msg["tool_call_id"] = fr["id"]
                    messages.append(tool_msg)

        msg: Dict[str, Any] = {"role": openai_role}
        if tool_calls:
            msg["tool_calls"] = tool_calls
            msg["content"] = ""
        else:
            if len(text_blocks) == 1 and text_blocks[0].get("type") == "text":
                msg["content"] = text_blocks[0].get("text", "")
            else:
                msg["content"] = text_blocks
        messages.append(msg)

    system_instruction = body.get("systemInstruction")
    if isinstance(system_instruction, dict):
        parts = system_instruction.get("parts")
        system_text = ""
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    system_text += part["text"]
        if system_text:
            messages.insert(0, {"role": "system", "content": system_text})

    out: Dict[str, Any] = {"model": target_model, "messages": messages}

    generation = body.get("generationConfig")
    if isinstance(generation, dict):
        for src, dst in (
            ("temperature", "temperature"),
            ("topP", "top_p"),
            ("topK", "top_k"),
        ):
            if generation.get(src) is not None:
                out[dst] = generation.get(src)
        if isinstance(generation.get("maxOutputTokens"), int):
            out["max_tokens"] = generation.get("maxOutputTokens")
        stop_sequences = generation.get("stopSequences")
        if isinstance(stop_sequences, list):
            out["stop"] = [s for s in stop_sequences if isinstance(s, str)]

    tools = body.get("tools")
    if isinstance(tools, list):
        openai_tools: list[Dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            for decl in tool.get("functionDeclarations", []):
                if not isinstance(decl, dict):
                    continue
                name = decl.get("name")
                if not isinstance(name, str) or not name:
                    continue
                fn: Dict[str, Any] = {"name": name}
                if isinstance(decl.get("description"), str):
                    fn["description"] = decl["description"]
                if isinstance(decl.get("parameters"), dict):
                    fn["parameters"] = decl["parameters"]
                openai_tools.append({"type": "function", "function": fn})
        if openai_tools:
            out["tools"] = openai_tools

    tool_config = body.get("toolConfig")
    if isinstance(tool_config, dict):
        fc = tool_config.get("functionCallingConfig")
        if isinstance(fc, dict):
            mode = fc.get("mode")
            if mode == "NONE":
                out["tool_choice"] = "none"
            elif mode == "ANY":
                allowed = fc.get("allowedFunctionNames")
                if isinstance(allowed, list) and allowed and isinstance(allowed[0], str):
                    out["tool_choice"] = {
                        "type": "function",
                        "function": {"name": allowed[0]},
                    }
                else:
                    out["tool_choice"] = "required"
            elif mode == "AUTO":
                out["tool_choice"] = "auto"

    stream = "streamGenerateContent" in path
    if stream:
        out["stream"] = True

    return ConversionResult(path=_OPENAI_CHAT_PATH, body=out)


def _gemini_usage_to_openai(usage: Any) -> Dict[str, Any]:
    if not isinstance(usage, dict):
        return {}
    prompt = usage.get("promptTokenCount", 0)
    completion = usage.get("candidatesTokenCount", 0)
    total = usage.get("totalTokenCount", prompt + completion)
    out = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    cached = usage.get("cachedContentTokenCount")
    if isinstance(cached, int):
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    return out


def _gemini_usage_to_openai_image(usage: Any) -> Dict[str, Any]:
    """Convert Gemini usageMetadata to OpenAI Images API usage format."""
    if not isinstance(usage, dict):
        return {}
    prompt = usage.get("promptTokenCount", 0)
    completion = usage.get("candidatesTokenCount", 0)
    total = usage.get("totalTokenCount", prompt + completion)

    input_details: Dict[str, int] = {}
    output_details: Dict[str, int] = {}
    prompt_details = usage.get("promptTokensDetails")
    if isinstance(prompt_details, list):
        for d in prompt_details:
            if isinstance(d, dict):
                modality = d.get("modality", "")
                count = d.get("tokenCount", 0)
                if modality == "TEXT":
                    input_details["text_tokens"] = count
                elif modality == "IMAGE":
                    input_details["image_tokens"] = count
    candidates_details = usage.get("candidatesTokensDetails")
    if isinstance(candidates_details, list):
        for d in candidates_details:
            if isinstance(d, dict):
                modality = d.get("modality", "")
                count = d.get("tokenCount", 0)
                if modality == "TEXT":
                    output_details["text_tokens"] = count
                elif modality == "IMAGE":
                    output_details["image_tokens"] = count

    result: Dict[str, Any] = {
        "input_tokens": prompt,
        "output_tokens": completion,
        "total_tokens": total,
    }
    if input_details:
        result["input_tokens_details"] = input_details
    if output_details:
        result["output_tokens_details"] = output_details
    return result


def _build_openai_image_response(
    image_parts: list[Dict[str, Any]],
    gemini_body: Dict[str, Any],
) -> Dict[str, Any]:
    """Build OpenAI Images API compatible response from Gemini image parts."""
    result: Dict[str, Any] = {
        "created": int(time.time()),
        "data": [{"b64_json": img["data"]} for img in image_parts],
    }

    # Derive output_format from first image's mimeType
    first_mime = image_parts[0].get("mimeType", "") if image_parts else ""
    if first_mime:
        # "image/png" -> "png", "image/jpeg" -> "jpeg"
        fmt = first_mime.split("/", 1)[-1] if "/" in first_mime else first_mime
        result["output_format"] = fmt

    # Convert usage metadata
    usage_meta = gemini_body.get("usageMetadata")
    if isinstance(usage_meta, dict):
        result["usage"] = _gemini_usage_to_openai_image(usage_meta)

    return result


def _gemini_response_to_openai(
    body: Dict[str, Any],
    target_model: str,
) -> Dict[str, Any]:
    if "embedding" in body or "embeddings" in body:
        if isinstance(body.get("embedding"), dict):
            values = body["embedding"].get("values")
            if not isinstance(values, list):
                values = []
            return {
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": values}],
                "model": target_model,
                "usage": _gemini_usage_to_openai(body.get("usageMetadata")),
            }
        embeddings = body.get("embeddings")
        data: list[Dict[str, Any]] = []
        if isinstance(embeddings, list):
            for i, item in enumerate(embeddings):
                values = []
                if isinstance(item, dict) and isinstance(item.get("values"), list):
                    values = item["values"]
                data.append({"object": "embedding", "index": i, "embedding": values})
        return {
            "object": "list",
            "data": data,
            "model": target_model,
            "usage": _gemini_usage_to_openai(body.get("usageMetadata")),
        }

    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": target_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "stop",
                }
            ],
            "usage": _gemini_usage_to_openai(body.get("usageMetadata")),
        }

    cand = candidates[0] if isinstance(candidates[0], dict) else {}
    content = cand.get("content", {})
    parts = content.get("parts", []) if isinstance(content, dict) else []
    text_parts: list[str] = []
    image_parts: list[Dict[str, Any]] = []
    tool_calls: list[Dict[str, Any]] = []

    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict) and isinstance(fc.get("name"), str):
                tool_call = {
                    "id": fc.get("id") or f"call_{uuid.uuid4().hex}",
                    "type": "function",
                    "function": {
                        "name": fc["name"],
                        "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                    },
                }
                ts = part.get("thoughtSignature") or part.get("thought_signature")
                if ts:
                    tool_call["extra_content"] = {"google": {"thought_signature": ts}}
                tool_calls.append(tool_call)
            inline = part.get("inlineData")
            if (
                isinstance(inline, dict)
                and isinstance(inline.get("data"), str)
                and inline.get("data")
            ):
                image_parts.append(
                    {"data": inline["data"], "mimeType": inline.get("mimeType", "")}
                )

    if image_parts and not text_parts and not tool_calls:
        return _build_openai_image_response(image_parts, body)

    message: Dict[str, Any] = {"role": "assistant"}
    if tool_calls:
        message["tool_calls"] = tool_calls
        message["content"] = "".join(text_parts)
    else:
        message["content"] = "".join(text_parts)

    return {
        "id": body.get("responseId") or f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": target_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _map_gemini_finish_reason_to_openai(
                    cand.get("finishReason")
                ),
            }
        ],
        "usage": _gemini_usage_to_openai(body.get("usageMetadata")),
    }


def _openai_response_to_gemini(
    body: Dict[str, Any],
    target_model: str,
) -> Dict[str, Any]:
    data = body.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        if "embedding" in data[0]:
            if len(data) == 1:
                return {"embedding": {"values": data[0].get("embedding", [])}}
            return {
                "embeddings": [
                    {"values": item.get("embedding", [])}
                    for item in data
                    if isinstance(item, dict)
                ]
            }
        if "b64_json" in data[0]:
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "image/png",
                                        "data": item.get("b64_json", ""),
                                    }
                                }
                                for item in data
                                if isinstance(item, dict)
                            ],
                        },
                        "finishReason": "STOP",
                        "index": 0,
                    }
                ]
            }

    choices = body.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message", {})
        parts: list[Dict[str, Any]] = []
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                parts.append({"text": content})
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        parts.append({"text": block["text"]})
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function")
                    if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                        continue
                    fc_payload: Dict[str, Any] = {
                        "name": fn["name"],
                        "args": _safe_json_loads(fn.get("arguments")),
                    }
                    if "id" in tc:
                        fc_payload["id"] = tc["id"]
                        
                    part: Dict[str, Any] = {"functionCall": fc_payload}
                    extra_content = tc.get("extra_content")
                    if isinstance(extra_content, dict):
                        google_extra = extra_content.get("google")
                        if isinstance(google_extra, dict):
                            ts = google_extra.get("thought_signature")
                            if ts:
                                part["thoughtSignature"] = ts
                    parts.append(part)
        usage = body.get("usage", {})
        usage_meta = {
            "promptTokenCount": usage.get("prompt_tokens", 0),
            "candidatesTokenCount": usage.get("completion_tokens", 0),
            "totalTokenCount": usage.get(
                "total_tokens",
                (usage.get("prompt_tokens", 0) or 0)
                + (usage.get("completion_tokens", 0) or 0),
            ),
        }
        return {
            "candidates": [
                {
                    "content": {"role": "model", "parts": parts or [{"text": ""}]},
                    "finishReason": _map_openai_finish_reason_to_gemini(
                        first.get("finish_reason")
                    ),
                    "index": 0,
                }
            ],
            "usageMetadata": usage_meta,
            "modelVersion": target_model,
            "responseId": body.get("id") or f"resp_{uuid.uuid4().hex}",
        }

    return body


class SDKRequestConverter(IRequestConverter):
    """
    Request converter using llm_api_converter SDK.

    Uses the SDK's IR-based conversion pipeline.
    """

    def __init__(self, source: Protocol, target: Protocol):
        self._source = source
        self._target = target
        self._path_mapping = {
            Protocol.OPENAI: "/v1/chat/completions",
            Protocol.OPENAI_RESPONSES: "/v1/responses",
            Protocol.ANTHROPIC: "/v1/messages",
            Protocol.GEMINI: "/v1beta/models/{model}:generateContent",
        }

    @property
    def source_protocol(self) -> Protocol:
        return self._source

    @property
    def target_protocol(self) -> Protocol:
        return self._target

    def get_target_path(self, source_path: str) -> str:
        return self._path_mapping.get(self._target, source_path)

    def convert(
        self,
        path: str,
        body: Dict[str, Any],
        target_model: str,
        *,
        options: Optional[Dict[str, Any]] = None,
    ) -> ConversionResult:
        """Convert request using SDK."""
        if not _HAS_SDK:
            raise ProtocolConversionError(
                message=f"llm_api_converter SDK not available: {_SDK_IMPORT_ERROR}",
                code="sdk_unavailable",
            )

        options = options or {}

        try:
            original_body = copy.deepcopy(body)

            if self._source == Protocol.GEMINI:
                openai_result = _gemini_request_to_openai_chat(path, body, target_model)
                if self._target == Protocol.OPENAI:
                    return openai_result

                sdk_target = _protocol_to_sdk(self._target)
                converted = convert_request(
                    SDKProtocol.OPENAI_CHAT,
                    sdk_target,
                    openai_result.body,
                    stream=bool(openai_result.body.get("stream")),
                    options=options,
                )
                converted["model"] = target_model
                target_path = self.get_target_path(path)
                return ConversionResult(path=target_path, body=converted)

            if self._target == Protocol.GEMINI:
                if self._source == Protocol.OPENAI and path == _OPENAI_EMBEDDINGS_PATH:
                    return _openai_embeddings_to_gemini_request(body, target_model)
                if self._source == Protocol.OPENAI and path in _OPENAI_IMAGE_PATHS:
                    return _openai_images_to_gemini_request(body, target_model, path)

                if self._source == Protocol.OPENAI:
                    if path == _OPENAI_COMPLETIONS_PATH:
                        openai_body = _openai_completions_to_chat_request(body)
                    elif path in (_OPENAI_CHAT_PATH,):
                        openai_body = _normalize_openai_tooling_fields(body)
                    elif path == _OPENAI_RESPONSES_PATH:
                        from app.common.openai_responses import (
                            responses_request_to_chat_completions,
                        )

                        openai_body = responses_request_to_chat_completions(body)
                    else:
                        raise ValidationError(
                            "path",
                            f"Unsupported OpenAI endpoint for Gemini conversion: {path}",
                        )
                elif self._source == Protocol.OPENAI_RESPONSES:
                    from app.common.openai_responses import (
                        responses_request_to_chat_completions,
                    )

                    openai_body = responses_request_to_chat_completions(body)
                elif self._source == Protocol.ANTHROPIC:
                    openai_body = convert_request(
                        SDKProtocol.ANTHROPIC_MESSAGES,
                        SDKProtocol.OPENAI_CHAT,
                        body,
                        stream=bool(body.get("stream")),
                        options=options,
                    )
                else:
                    raise ValidationError(
                        "source_protocol",
                        f"Unsupported source protocol for Gemini conversion: {self._source.value}",
                    )

                openai_body["model"] = target_model
                return _openai_chat_to_gemini_request(openai_body, target_model)

            # Normalize OpenAI request
            if self._source == Protocol.OPENAI:
                if path == _OPENAI_COMPLETIONS_PATH:
                    body = _openai_completions_to_chat_request(body)
                else:
                    body = _normalize_openai_tooling_fields(body)
            elif self._source == Protocol.OPENAI_RESPONSES:
                body = _normalize_openai_responses_tooling_fields(body)

            # Determine if streaming
            stream = body.get("stream", False)

            # Handle max_tokens for Anthropic target
            if self._target == Protocol.ANTHROPIC:
                body = self._ensure_max_tokens_for_anthropic(body, options=options)

            # Remove stream_options and include_usage when streaming to OpenAI or OpenAI Responses
            # These parameters are not supported by all providers and can cause errors
            if stream and self._target in (Protocol.OPENAI, Protocol.OPENAI_RESPONSES):
                body = self._remove_unsupported_stream_params(body)

            # Use SDK conversion
            sdk_source = _protocol_to_sdk(self._source)
            sdk_target = _protocol_to_sdk(self._target)

            converted = convert_request(
                sdk_source,
                sdk_target,
                body,
                stream=stream,
                options=options,
            )

            # Set target model
            converted["model"] = target_model

            if self._target in (Protocol.OPENAI, Protocol.OPENAI_RESPONSES):
                converted = normalize_reasoning_for_openai(
                    converted,
                    source_body=original_body,
                )
            elif self._target == Protocol.ANTHROPIC:
                converted = normalize_reasoning_for_anthropic(
                    converted,
                    source_body=original_body,
                    thinking_style=options.get(ANTHROPIC_THINKING_STYLE_OPTION),
                )

            # Get target path
            target_path = self.get_target_path(path)

            return ConversionResult(path=target_path, body=converted)

        except Exception as e:
            logger.error(
                "Request conversion failed: %s -> %s, error: %s",
                self._source.value,
                self._target.value,
                str(e),
            )
            raise ProtocolConversionError(
                message=f"Request conversion failed: {str(e)}",
                code="conversion_error",
                source_protocol=self._source.value,
                target_protocol=self._target.value,
            ) from e

    def _ensure_max_tokens_for_anthropic(
        self,
        body: Dict[str, Any],
        *,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Ensure max_tokens is set when converting to Anthropic protocol.

        Different source protocols use different field names:
        - OpenAI Chat: max_tokens or max_completion_tokens
        - OpenAI Responses: max_output_tokens
        - Anthropic: max_tokens

        We need to ensure the appropriate field exists for the source protocol
        so the SDK decoder can read it properly.
        """
        body = copy.deepcopy(body)
        default_parameters = (options or {}).get("default_parameters")
        configured_max_tokens = None
        if isinstance(default_parameters, dict):
            configured_max_tokens = default_parameters.get("max_tokens")

        # The SDK conversion happens after this method. Put the provider default
        # on the source field that the SDK decoder understands; otherwise the
        # hard-coded fallback below makes the request look explicit and prevents
        # the configured default from taking effect.
        fallback_max_tokens = (
            configured_max_tokens
            if configured_max_tokens is not None
            else DEFAULT_MAX_TOKENS
        )

        if self._source == Protocol.OPENAI_RESPONSES:
            # For OpenAI Responses, ensure max_output_tokens is set
            if body.get("max_output_tokens") is None:
                body["max_output_tokens"] = fallback_max_tokens
        elif self._source == Protocol.OPENAI:
            # For OpenAI Chat, ensure max_tokens or max_completion_tokens is set
            if (
                body.get("max_tokens") is None
                and body.get("max_completion_tokens") is None
            ):
                body["max_tokens"] = fallback_max_tokens
        elif self._source == Protocol.ANTHROPIC:
            # For Anthropic source, ensure max_tokens is set
            if body.get("max_tokens") is None:
                if body.get("max_completion_tokens") is not None:
                    body["max_tokens"] = body["max_completion_tokens"]
                else:
                    body["max_tokens"] = fallback_max_tokens

        return body

    def _remove_unsupported_stream_params(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """
        Remove stream_options and include_usage from request body.

        Some OpenAI-compatible providers do not support these parameters
        and will return an error like "Unknown parameter: 'include_usage'".
        """
        body = copy.deepcopy(body)

        # Remove stream_options (contains include_usage)
        if "stream_options" in body:
            del body["stream_options"]

        # Remove top-level include_usage (some clients send it at top level)
        if "include_usage" in body:
            del body["include_usage"]

        return body


class SDKResponseConverter(IResponseConverter):
    """
    Response converter using llm_api_converter SDK.

    Uses the SDK's IR-based conversion pipeline.
    """

    def __init__(self, source: Protocol, target: Protocol):
        self._source = source
        self._target = target

    @property
    def source_protocol(self) -> Protocol:
        return self._source

    @property
    def target_protocol(self) -> Protocol:
        return self._target

    def convert(
        self,
        body: Dict[str, Any],
        target_model: str,
        *,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Convert response using SDK."""
        if not _HAS_SDK:
            raise ProtocolConversionError(
                message=f"llm_api_converter SDK not available: {_SDK_IMPORT_ERROR}",
                code="sdk_unavailable",
            )

        options = options or {}

        try:
            if self._source == Protocol.GEMINI:
                openai_body = _gemini_response_to_openai(body, target_model)
                if self._target == Protocol.OPENAI:
                    return openai_body

                sdk_target = _protocol_to_sdk(self._target)
                return convert_response(
                    SDKProtocol.OPENAI_CHAT,
                    sdk_target,
                    openai_body,
                    options=options,
                )

            if self._target == Protocol.GEMINI:
                if self._source == Protocol.OPENAI:
                    return _openai_response_to_gemini(body, target_model)

                sdk_source = _protocol_to_sdk(self._source)
                openai_body = convert_response(
                    sdk_source,
                    SDKProtocol.OPENAI_CHAT,
                    body,
                    options=options,
                )
                return _openai_response_to_gemini(openai_body, target_model)

            sdk_source = _protocol_to_sdk(self._source)
            sdk_target = _protocol_to_sdk(self._target)

            converted = convert_response(
                sdk_source,
                sdk_target,
                body,
                options=options,
            )

            usage = body.get("usage") if isinstance(body, dict) else None
            if isinstance(usage, dict):
                if self._source == Protocol.ANTHROPIC and self._target in (
                    Protocol.OPENAI,
                    Protocol.OPENAI_RESPONSES,
                ):
                    prompt_tokens = _anthropic_usage_total_input(usage)
                    output_tokens = _usage_int(usage.get("output_tokens"))
                    converted["usage"] = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": output_tokens,
                        "total_tokens": prompt_tokens + output_tokens,
                    }
                    cache_read = _usage_int(usage.get("cache_read_input_tokens"))
                    if cache_read:
                        converted["usage"]["prompt_tokens_details"] = {
                            "cached_tokens": cache_read,
                        }
                elif self._source in (
                    Protocol.OPENAI,
                    Protocol.OPENAI_RESPONSES,
                ) and self._target == Protocol.ANTHROPIC:
                    output_tokens = _usage_int(
                        usage.get("completion_tokens"),
                        _usage_int(usage.get("output_tokens")),
                    )
                    converted["usage"] = {
                        "input_tokens": _openai_usage_uncached_input(usage),
                        "output_tokens": output_tokens,
                    }
                    cache_read = _openai_usage_cache_read(usage)
                    if cache_read:
                        converted["usage"]["cache_read_input_tokens"] = cache_read

            return converted

        except Exception as e:
            logger.error(
                "Response conversion failed: %s -> %s, error: %s",
                self._source.value,
                self._target.value,
                str(e),
            )
            raise ProtocolConversionError(
                message=f"Response conversion failed: {str(e)}",
                code="conversion_error",
                source_protocol=self._source.value,
                target_protocol=self._target.value,
            ) from e


class SDKStreamConverter(IStreamConverter):
    """
    Stream converter using llm_api_converter SDK.

    Handles SSE stream conversion with stateful tracking.
    """

    def __init__(self, source: Protocol, target: Protocol):
        self._source = source
        self._target = target

    @property
    def source_protocol(self) -> Protocol:
        return self._source

    @property
    def target_protocol(self) -> Protocol:
        return self._target

    async def convert(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
        *,
        options: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[bytes, None]:
        try:
            # Close the owned input even when the consumer stops at a yielded event.
            async with aclosing(
                self._convert(upstream, model, options=options)
            ) as converted:
                if (
                    self._target == Protocol.ANTHROPIC
                    and self._source != Protocol.ANTHROPIC
                ):
                    async with aclosing(
                        with_heartbeat(
                            converted,
                            interval=ANTHROPIC_HEARTBEAT_INTERVAL_SECONDS,
                            heartbeat=_encode_sse_json({"type": "ping"}, event="ping"),
                        )
                    ) as alive:
                        async for chunk in alive:
                            yield chunk
                else:
                    async for chunk in converted:
                        yield chunk

        finally:
            with anyio.CancelScope(shield=True):
                await upstream.aclose()

    async def _convert(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
        *,
        options: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[bytes, None]:
        """Convert stream using SDK."""
        if not _HAS_SDK:
            raise ProtocolConversionError(
                message=f"llm_api_converter SDK not available: {_SDK_IMPORT_ERROR}",
                code="sdk_unavailable",
            )

        # Use specialized converters for each direction
        if self._source == Protocol.ANTHROPIC and self._target == Protocol.OPENAI:
            async for chunk in self._convert_anthropic_to_openai(upstream, model):
                yield chunk
        elif self._source == Protocol.OPENAI and self._target == Protocol.ANTHROPIC:
            async for chunk in self._convert_openai_to_anthropic(upstream, model):
                yield chunk
        elif (
            self._source == Protocol.OPENAI_RESPONSES
            and self._target == Protocol.OPENAI
        ):
            async for chunk in self._convert_openai_responses_to_openai(
                upstream, model
            ):
                yield chunk
        elif (
            self._source == Protocol.OPENAI
            and self._target == Protocol.OPENAI_RESPONSES
        ):
            input_tokens = options.get("input_tokens") if options else None
            async for chunk in self._convert_openai_to_openai_responses(
                upstream, model, input_tokens=input_tokens
            ):
                yield chunk
        elif (
            self._source == Protocol.ANTHROPIC
            and self._target == Protocol.OPENAI_RESPONSES
        ):
            # Chain: Anthropic -> OpenAI Chat -> OpenAI Responses
            openai_stream = self._convert_anthropic_to_openai(upstream, model)
            input_tokens = options.get("input_tokens") if options else None
            async for chunk in self._convert_openai_to_openai_responses(
                openai_stream, model, input_tokens=input_tokens
            ):
                yield chunk
        elif (
            self._source == Protocol.OPENAI_RESPONSES
            and self._target == Protocol.ANTHROPIC
        ):
            # Chain: OpenAI Responses -> OpenAI Chat -> Anthropic
            openai_stream = self._convert_openai_responses_to_openai(upstream, model)
            async for chunk in self._convert_openai_to_anthropic(openai_stream, model):
                yield chunk
        elif self._source == Protocol.GEMINI and self._target == Protocol.OPENAI:
            async for chunk in self._convert_gemini_to_openai(upstream, model):
                yield chunk
        elif self._source == Protocol.OPENAI and self._target == Protocol.GEMINI:
            async for chunk in self._convert_openai_to_gemini(upstream, model):
                yield chunk
        elif (
            self._source == Protocol.GEMINI
            and self._target == Protocol.OPENAI_RESPONSES
        ):
            openai_stream = self._convert_gemini_to_openai(upstream, model)
            input_tokens = options.get("input_tokens") if options else None
            async for chunk in self._convert_openai_to_openai_responses(
                openai_stream, model, input_tokens=input_tokens
            ):
                yield chunk
        elif (
            self._source == Protocol.OPENAI_RESPONSES
            and self._target == Protocol.GEMINI
        ):
            openai_stream = self._convert_openai_responses_to_openai(upstream, model)
            async for chunk in self._convert_openai_to_gemini(openai_stream, model):
                yield chunk
        elif self._source == Protocol.GEMINI and self._target == Protocol.ANTHROPIC:
            openai_stream = self._convert_gemini_to_openai(upstream, model)
            async for chunk in self._convert_openai_to_anthropic(openai_stream, model):
                yield chunk
        elif self._source == Protocol.ANTHROPIC and self._target == Protocol.GEMINI:
            openai_stream = self._convert_anthropic_to_openai(upstream, model)
            async for chunk in self._convert_openai_to_gemini(openai_stream, model):
                yield chunk
        else:
            # Generic fallback using SDK
            async for chunk in self._generic_stream_conversion(upstream, model):
                yield chunk

    async def _convert_anthropic_to_openai(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
    ) -> AsyncGenerator[bytes, None]:
        """Convert Anthropic stream to OpenAI format."""
        decoder = _SSEDecoder()
        response_id: Optional[str] = None
        sent_role = False
        # Anthropic block index -> (OpenAI tool index, arguments emitted).
        active_tools: dict[int, tuple[int, bool]] = {}
        next_tool_index = 0
        done = False
        final_usage: Optional[Dict[str, Any]] = None
        # Signed thinking blocks waiting to ride on the next tool call, so the
        # client can replay them (see thinking_extra).
        pending_thinking: List[Dict[str, Any]] = []
        current_thinking: Optional[Dict[str, Any]] = None

        def argument_chunk(tool_index: int, arguments: str) -> bytes:
            delta = {
                "tool_calls": [
                    {"index": tool_index, "function": {"arguments": arguments}}
                ]
            }
            return _encode_sse_json(
                self._create_openai_chunk(response_id, model, delta, None)
            )

        def flush_open_tools() -> Iterator[bytes]:
            for tool_index, arguments_emitted in sorted(active_tools.values()):
                if not arguments_emitted:
                    yield argument_chunk(tool_index, "{}")
            active_tools.clear()

        async for chunk in upstream:
            for payload in decoder.feed(chunk):
                if not payload:
                    continue
                if payload.strip() == "[DONE]":
                    continue

                try:
                    data = json.loads(payload)
                except Exception:
                    continue

                event_type = data.get("type")
                raw_index = data.get("index")
                has_index = type(raw_index) is int
                block_index = raw_index if has_index else 0
                if (
                    not has_index
                    and event_type in ("content_block_delta", "content_block_stop")
                    and len(active_tools) == 1
                ):
                    block_index = next(iter(active_tools))

                if event_type == "content_block_stop":
                    if current_thinking is not None and current_thinking["signature"]:
                        pending_thinking.append(current_thinking)
                    current_thinking = None
                    tool_state = active_tools.pop(block_index, None)
                    if tool_state is not None:
                        tool_index, arguments_emitted = tool_state
                        if not arguments_emitted:
                            yield argument_chunk(tool_index, "{}")
                    continue

                if event_type == "message_start":
                    message = data.get("message", {})
                    if isinstance(message, dict):
                        response_id = message.get("id") or response_id
                        # Extract initial usage from message_start
                        initial_usage = message.get("usage")
                        if isinstance(initial_usage, dict):
                            input_tokens = _anthropic_usage_total_input(initial_usage)
                            # Initialize final_usage with input_tokens from message_start
                            final_usage = {
                                "prompt_tokens": input_tokens,
                                "completion_tokens": 0,
                                "total_tokens": input_tokens,
                            }
                    continue

                if event_type == "content_block_start":
                    content_block = data.get("content_block", {})
                    if isinstance(content_block, dict):
                        block_type = content_block.get("type")
                        if block_type == "text":
                            text = content_block.get("text") or ""
                            if text:
                                delta: Dict[str, Any] = {"content": text}
                                if not sent_role:
                                    delta["role"] = "assistant"
                                    sent_role = True
                                yield _encode_sse_json(
                                    self._create_openai_chunk(
                                        response_id, model, delta, None
                                    )
                                )
                        elif block_type == "redacted_thinking":
                            redacted = content_block.get("data")
                            if isinstance(redacted, str) and redacted:
                                pending_thinking.append(
                                    {"type": "redacted_thinking", "data": redacted}
                                )
                        elif block_type == "thinking":
                            thinking = content_block.get("thinking")
                            if not isinstance(thinking, str):
                                thinking = ""
                            signature = content_block.get("signature")
                            current_thinking = {
                                "type": "thinking",
                                "thinking": thinking,
                                "signature": signature if isinstance(signature, str) else "",
                            }
                            if thinking:
                                delta = {"reasoning_content": thinking}
                                if not sent_role:
                                    delta["role"] = "assistant"
                                    sent_role = True
                                yield _encode_sse_json(
                                    self._create_openai_chunk(
                                        response_id, model, delta, None
                                    )
                                )
                        elif block_type == "tool_use":
                            tool_index = next_tool_index
                            next_tool_index += 1
                            tool_args = content_block.get("input")
                            # Anthropic normally starts with an empty input placeholder.
                            arguments = ""
                            if isinstance(tool_args, dict) and tool_args:
                                arguments = json.dumps(tool_args, ensure_ascii=False)
                            elif (
                                isinstance(tool_args, str)
                                and tool_args.strip()
                                and tool_args.strip() != "{}"
                            ):
                                arguments = tool_args
                            active_tools[block_index] = (tool_index, bool(arguments))
                            tool_call: Dict[str, Any] = {
                                "index": tool_index,
                                "id": content_block.get("id"),
                                "type": "function",
                                "function": {
                                    "name": content_block.get("name"),
                                    "arguments": arguments,
                                },
                            }
                            if pending_thinking:
                                tool_call["extra_content"] = thinking_extra(
                                    pending_thinking
                                )
                                pending_thinking = []
                            delta = {"tool_calls": [tool_call]}
                            if not sent_role:
                                delta["role"] = "assistant"
                                sent_role = True
                            yield _encode_sse_json(
                                self._create_openai_chunk(
                                    response_id, model, delta, None
                                )
                            )
                    continue

                if event_type == "content_block_delta":
                    delta_obj = data.get("delta")
                    if isinstance(delta_obj, dict):
                        delta_type = delta_obj.get("type")
                        if delta_type == "text_delta":
                            text = delta_obj.get("text") or ""
                            if text:
                                delta = {"content": text}
                                if not sent_role:
                                    delta["role"] = "assistant"
                                    sent_role = True
                                yield _encode_sse_json(
                                    self._create_openai_chunk(
                                        response_id, model, delta, None
                                    )
                                )
                        elif delta_type == "thinking_delta":
                            # Surface Anthropic thinking as the de-facto
                            # OpenAI-compatible `reasoning_content` field.
                            thinking = delta_obj.get("thinking")
                            if not isinstance(thinking, str):
                                thinking = ""
                            if current_thinking is not None:
                                current_thinking["thinking"] += thinking
                            if thinking:
                                delta = {"reasoning_content": thinking}
                                if not sent_role:
                                    delta["role"] = "assistant"
                                    sent_role = True
                                yield _encode_sse_json(
                                    self._create_openai_chunk(
                                        response_id, model, delta, None
                                    )
                                )
                        elif delta_type == "signature_delta":
                            signature = delta_obj.get("signature")
                            if current_thinking is not None and isinstance(signature, str):
                                current_thinking["signature"] += signature
                        elif delta_type == "input_json_delta":
                            partial_json = delta_obj.get("partial_json")
                            tool_state = active_tools.get(block_index)
                            if (
                                isinstance(partial_json, str)
                                and partial_json
                                and tool_state is not None
                            ):
                                tool_index, _ = tool_state
                                active_tools[block_index] = (tool_index, True)
                                yield argument_chunk(tool_index, partial_json)
                    continue

                if event_type == "message_delta":
                    delta_dict = data.get("delta")
                    stop_reason = None
                    if isinstance(delta_dict, dict):
                        stop_reason = delta_dict.get("stop_reason")
                    finish_reason = _map_anthropic_to_openai_finish_reason(stop_reason)

                    # Extract usage from message_delta
                    usage_data = data.get("usage")
                    if isinstance(usage_data, dict):
                        # Convert Anthropic usage format to OpenAI format
                        input_tokens = _anthropic_usage_total_input(usage_data)
                        output_tokens = _usage_int(usage_data.get("output_tokens"))
                        final_usage = {
                            "prompt_tokens": input_tokens,
                            "completion_tokens": output_tokens,
                            "total_tokens": input_tokens + output_tokens,
                        }
                        # Include cache tokens if available
                        cache_read = _usage_int(usage_data.get("cache_read_input_tokens"))
                        if cache_read:
                            final_usage["prompt_tokens_details"] = {
                                "cached_tokens": cache_read,
                            }

                    for open_tool_chunk in flush_open_tools():
                        yield open_tool_chunk
                    yield _encode_sse_json(
                        self._create_openai_chunk(response_id, model, {}, finish_reason)
                    )

                    # Emit usage chunk before [DONE] (OpenAI format with empty choices)
                    if final_usage:
                        usage_chunk = {
                            "id": response_id or f"chatcmpl-{uuid.uuid4().hex}",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model,
                            "choices": [],
                            "usage": final_usage,
                        }
                        yield _encode_sse_json(usage_chunk)

                    yield _encode_sse_data("[DONE]")
                    done = True
                    continue

                if event_type == "message_stop":
                    if not done:
                        for open_tool_chunk in flush_open_tools():
                            yield open_tool_chunk
                        yield _encode_sse_data("[DONE]")
                        done = True
                    continue

        if not done:
            for open_tool_chunk in flush_open_tools():
                yield open_tool_chunk
            yield _encode_sse_data("[DONE]")

    async def _convert_openai_to_anthropic(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
    ) -> AsyncGenerator[bytes, None]:
        """Convert OpenAI stream to Anthropic format."""
        decoder = _SSEDecoder()
        sent_message_start = False
        sent_message_stop = False

        blocks = OpenAIChatStreamBlocks()
        encoder = AnthropicMessagesEncoder()

        def encode_blocks(events: List[IRStreamEvent]) -> Iterator[bytes]:
            for event in events:
                for encoded in encoder.encode_stream_event(event):
                    yield _encode_sse_json(encoded, event=encoded["type"])

        # Usage + stop_reason are emitted in the trailing flush, because OpenAI
        # streams deliver the real usage in a final chunk with empty `choices`
        # (often AFTER the finish_reason chunk). Capture them as we go.
        last_usage = None
        pending_stop_reason: Optional[str] = None

        async for chunk in upstream:
            for payload in decoder.feed(chunk):
                if not payload:
                    continue
                if payload.strip() == "[DONE]":
                    continue

                if not sent_message_start:
                    sent_message_start = True
                    yield _encode_sse_json(
                        {
                            "type": "message_start",
                            "message": {
                                "id": f"msg_{uuid.uuid4().hex}",
                                "type": "message",
                                "role": "assistant",
                                "content": [],
                                "model": model,
                                "stop_reason": None,
                                "stop_sequence": None,
                                "usage": {"input_tokens": 0, "output_tokens": 0},
                            },
                        },
                        event="message_start",
                    )

                try:
                    data = json.loads(payload)
                except Exception:
                    continue

                # Capture usage from every chunk BEFORE the empty-choices guard:
                # the final usage chunk has `choices: []`, so reading it after the
                # guard would drop it entirely.
                chunk_usage = extract_usage_details(data)
                if chunk_usage is not None:
                    last_usage = chunk_usage

                choices = data.get("choices", [])
                if not choices:
                    continue

                choice = choices[0]
                delta = choice.get("delta", {})
                finish_reason = choice.get("finish_reason")

                for encoded in encode_blocks(blocks.feed(delta)):
                    yield encoded

                if finish_reason:
                    for encoded in encode_blocks(blocks.finish()):
                        yield encoded

                    pending_stop_reason = _map_openai_to_anthropic_finish_reason(
                        finish_reason
                    )

        # Trailing flush: emit the terminal message_delta (carrying real usage)
        # and message_stop once the upstream stream is fully drained.
        if not sent_message_stop:
            for encoded in encode_blocks(blocks.finish()):
                yield encoded

            # Emit the terminal message_delta only when we have something real to
            # report — a finish_reason or upstream usage — and a message was started.
            # This avoids a spurious zero-usage message_delta for malformed/empty
            # upstreams (matching the prior behavior) while still carrying usage when
            # the supplier reports it without a finish_reason.
            if sent_message_start and (
                pending_stop_reason is not None or last_usage is not None
            ):
                usage_payload: Dict[str, Any] = {"output_tokens": 0}
                if last_usage is not None:
                    cache_read_tokens = (
                        last_usage.cache_read_input_tokens
                        if last_usage.cache_read_input_tokens is not None
                        else last_usage.cached_tokens
                    )
                    input_tokens = max(
                        (last_usage.input_tokens or 0)
                        - (cache_read_tokens or 0)
                        - (last_usage.cache_creation_input_tokens or 0),
                        0,
                    )
                    usage_payload = {
                        "input_tokens": input_tokens,
                        "output_tokens": last_usage.output_tokens or 0,
                    }
                    if cache_read_tokens:
                        usage_payload["cache_read_input_tokens"] = cache_read_tokens
                    if last_usage.cache_creation_input_tokens:
                        usage_payload["cache_creation_input_tokens"] = (
                            last_usage.cache_creation_input_tokens
                        )

                yield _encode_sse_json(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": pending_stop_reason},
                        "usage": usage_payload,
                    },
                    event="message_delta",
                )

            sent_message_stop = True
            yield _encode_sse_json({"type": "message_stop"}, event="message_stop")

    async def _convert_openai_responses_to_openai(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
    ) -> AsyncGenerator[bytes, None]:
        """Convert OpenAI Responses stream to OpenAI Chat format."""
        # Import from openai_responses module
        from app.common.openai_responses import responses_sse_to_chat_completions_sse

        async for chunk in responses_sse_to_chat_completions_sse(
            upstream=upstream, model=model
        ):
            yield chunk

    async def _convert_openai_to_openai_responses(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
        input_tokens: Optional[int] = None,
    ) -> AsyncGenerator[bytes, None]:
        """Convert OpenAI Chat stream to OpenAI Responses format."""
        from app.common.openai_responses import chat_completions_sse_to_responses_sse

        async for chunk in chat_completions_sse_to_responses_sse(
            upstream=upstream, model=model, input_tokens=input_tokens
        ):
            yield chunk

    async def _convert_gemini_to_openai(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
    ) -> AsyncGenerator[bytes, None]:
        decoder = _SSEDecoder()
        sent_role = False
        response_id = f"chatcmpl-{uuid.uuid4().hex}"
        done = False
        tool_call_index = 0

        async for chunk in upstream:
            for payload in decoder.feed(chunk):
                if not payload or payload.strip() == "[DONE]":
                    continue
                try:
                    data = json.loads(payload)
                except Exception:
                    continue

                candidates = data.get("candidates")
                if isinstance(candidates, list) and candidates:
                    cand = candidates[0] if isinstance(candidates[0], dict) else {}
                    content = cand.get("content", {})
                    parts = content.get("parts", []) if isinstance(content, dict) else []
                    if isinstance(parts, list):
                        for part in parts:
                            if not isinstance(part, dict):
                                continue
                            if isinstance(part.get("text"), str) and part.get("text"):
                                delta: Dict[str, Any] = {"content": part["text"]}
                                if not sent_role:
                                    delta["role"] = "assistant"
                                    sent_role = True
                                yield _encode_sse_json(
                                    self._create_openai_chunk(response_id, model, delta, None)
                                )
                            fc = part.get("functionCall")
                            if isinstance(fc, dict) and isinstance(fc.get("name"), str):
                                args = fc.get("args")
                                if not isinstance(args, str):
                                    args = json.dumps(args or {}, ensure_ascii=False)

                                tool_call: Dict[str, Any] = {
                                    "index": tool_call_index,
                                    "id": fc.get("id") or f"call_{uuid.uuid4().hex}",
                                    "type": "function",
                                    "function": {
                                        "name": fc["name"],
                                        "arguments": args,
                                    },
                                }
                                tool_call_index += 1
                                ts = part.get("thoughtSignature") or part.get("thought_signature")
                                if ts:
                                    tool_call["extra_content"] = {"google": {"thought_signature": ts}}

                                delta = {
                                    "tool_calls": [tool_call]
                                }
                                if not sent_role:
                                    delta["role"] = "assistant"
                                    sent_role = True
                                yield _encode_sse_json(
                                    self._create_openai_chunk(response_id, model, delta, None)
                                )

                    finish_reason = _map_gemini_finish_reason_to_openai(
                        cand.get("finishReason")
                    )
                    if finish_reason:
                        yield _encode_sse_json(
                            self._create_openai_chunk(
                                response_id, model, {}, finish_reason
                            )
                        )

                usage = data.get("usageMetadata")
                if isinstance(usage, dict):
                    usage_chunk = {
                        "id": response_id,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [],
                        "usage": _gemini_usage_to_openai(usage),
                    }
                    yield _encode_sse_json(usage_chunk)

        if not done:
            done = True
            yield _encode_sse_data("[DONE]")

    async def _convert_openai_to_gemini(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
    ) -> AsyncGenerator[bytes, None]:
        decoder = _SSEDecoder()
        pending_tools: dict[int, dict[str, str]] = {}
        last_tool_index: int | None = None

        def resolve_tool_index(
            raw_index: Any, position: int, tool_id: str, name: str
        ) -> int:
            if type(raw_index) is int:
                return raw_index
            if tool_id:
                for index, tool in pending_tools.items():
                    if tool["id"] == tool_id:
                        return index

            existing = pending_tools.get(position)
            if existing is None:
                return position
            if (
                (tool_id and existing["id"] and tool_id != existing["id"])
                or (existing["name"] and name)
            ):
                return max(pending_tools) + 1
            return last_tool_index if last_tool_index is not None else position

        def flush_tool_parts() -> list[Dict[str, Any]]:
            parts = []
            for _, tool in sorted(pending_tools.items()):
                if not tool["name"]:
                    continue
                args = _safe_json_loads(tool["arguments"] or "{}")
                if not isinstance(args, dict):
                    args = {"value": args}
                parts.append({"functionCall": {"name": tool["name"], "args": args}})
            pending_tools.clear()
            return parts

        async for chunk in upstream:
            for payload in decoder.feed(chunk):
                if not payload:
                    continue
                if payload.strip() == "[DONE]":
                    continue
                try:
                    data = json.loads(payload)
                except Exception:
                    continue

                choices = data.get("choices")
                choice = (
                    choices[0]
                    if isinstance(choices, list)
                    and choices
                    and isinstance(choices[0], dict)
                    else {}
                )
                delta = choice.get("delta", {})
                finish_reason = choice.get("finish_reason")
                usage = data.get("usage")

                parts: list[Dict[str, Any]] = []
                if isinstance(delta, dict):
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        parts.append({"text": text})
                    tool_calls = delta.get("tool_calls")
                    if isinstance(tool_calls, list):
                        for position, tool_call in enumerate(tool_calls):
                            if not isinstance(tool_call, dict):
                                continue
                            fn = tool_call.get("function")
                            if not isinstance(fn, dict):
                                continue
                            raw_index = tool_call.get("index")
                            tool_id = tool_call.get("id")
                            if not isinstance(tool_id, str):
                                tool_id = ""
                            name = fn.get("name")
                            if not isinstance(name, str):
                                name = ""

                            tool_index = resolve_tool_index(
                                raw_index, position, tool_id, name
                            )
                            tool = pending_tools.setdefault(
                                tool_index, {"id": "", "name": "", "arguments": ""}
                            )
                            if tool_id:
                                tool["id"] = tool_id
                            if name:
                                tool["name"] = name
                            arguments = fn.get("arguments")
                            if isinstance(arguments, str):
                                tool["arguments"] += arguments
                            last_tool_index = tool_index

                # Gemini expects a complete argument object on a function call.
                if finish_reason:
                    parts.extend(flush_tool_parts())
                    last_tool_index = None

                if not parts and not finish_reason and not isinstance(usage, dict):
                    continue

                gemini_chunk: Dict[str, Any] = {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": parts or [{"text": ""}],
                            },
                            "index": 0,
                        }
                    ]
                }
                mapped_finish_reason = _map_openai_finish_reason_to_gemini(finish_reason)
                if mapped_finish_reason:
                    gemini_chunk["candidates"][0]["finishReason"] = mapped_finish_reason

                if isinstance(usage, dict):
                    gemini_chunk["usageMetadata"] = {
                        "promptTokenCount": usage.get("prompt_tokens", 0),
                        "candidatesTokenCount": usage.get("completion_tokens", 0),
                        "totalTokenCount": usage.get(
                            "total_tokens",
                            (usage.get("prompt_tokens", 0) or 0)
                            + (usage.get("completion_tokens", 0) or 0),
                        ),
                    }

                yield _encode_sse_json(gemini_chunk)

        if parts := flush_tool_parts():
            yield _encode_sse_json(
                {
                    "candidates": [
                        {"content": {"role": "model", "parts": parts}, "index": 0}
                    ]
                }
            )

    async def _generic_stream_conversion(
        self,
        upstream: AsyncGenerator[bytes, None],
        model: str,
    ) -> AsyncGenerator[bytes, None]:
        """Generic stream conversion using SDK (fallback)."""
        # For unsupported combinations, pass through
        async for chunk in upstream:
            yield chunk

    def _create_openai_chunk(
        self,
        response_id: Optional[str],
        model: str,
        delta: Dict[str, Any],
        finish_reason: Optional[str],
    ) -> Dict[str, Any]:
        """Create an OpenAI chat completion chunk."""
        return {
            "id": response_id or f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }


class _SSEDecoder:
    """SSE decoder for streaming responses."""

    def __init__(self):
        self._buffer = ""

    def feed(self, chunk: bytes) -> List[str]:
        """Feed bytes and return complete SSE data payloads."""
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError:
            return []

        self._buffer += text
        payloads = []

        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.strip()

            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    payloads.append(data)

        return payloads


def _encode_sse_data(payload: str) -> bytes:
    """Encode string as SSE data line."""
    return f"data: {payload}\n\n".encode("utf-8")


def _encode_sse_json(obj: Dict[str, Any], event: Optional[str] = None) -> bytes:
    """Encode dict as SSE JSON data line."""
    if event:
        return f"event: {event}\n".encode("utf-8") + _encode_sse_data(
            json.dumps(obj, ensure_ascii=False)
        )
    return _encode_sse_data(json.dumps(obj, ensure_ascii=False))


def _map_anthropic_to_openai_finish_reason(stop_reason: Optional[str]) -> str:
    """Map Anthropic stop reason to OpenAI finish reason."""
    if not stop_reason:
        return "stop"
    mapping = {
        "end_turn": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
        "stop_sequence": "stop",
    }
    return mapping.get(stop_reason, "stop")


def _map_openai_to_anthropic_finish_reason(finish_reason: Optional[str]) -> str:
    """Map OpenAI finish reason to Anthropic stop reason."""
    if not finish_reason:
        return "end_turn"
    mapping = {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "end_turn",
    }
    return mapping.get(finish_reason, "end_turn")
