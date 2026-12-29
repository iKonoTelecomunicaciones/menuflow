"""Compatibility contracts for the OpenAI SDK surface used by GPTAssistant."""

from __future__ import annotations

import importlib.util
import inspect
import json
from typing import Any

import httpx2
import openai
import pytest
from pytest_mock import MockerFixture

from menuflow.config import Config
from menuflow.nodes.gpt_assistant import GPTAssistant
from menuflow.room import Room

FILE_OBJECT = {
    "id": "file-abc123",
    "object": "file",
    "bytes": 4,
    "created_at": 1_700_000_000,
    "filename": "a.pdf",
    "purpose": "user_data",
    "status": "processed",
}

RESPONSE_OBJECT = {
    "id": "resp_1",
    "object": "response",
    "created_at": 1_700_000_000,
    "status": "completed",
    "model": "gpt-4o-mini",
    "output": [
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "hola mundo", "annotations": []}],
        }
    ],
    "error": None,
    "incomplete_details": None,
    "instructions": None,
    "metadata": {},
    "parallel_tool_calls": True,
    "temperature": 1.0,
    "tool_choice": "auto",
    "tools": [],
    "top_p": 1.0,
    "usage": {
        "input_tokens": 1,
        "output_tokens": 1,
        "total_tokens": 2,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    },
}

FUNCTION_CALL_RESPONSE = {
    **RESPONSE_OBJECT,
    "output": [
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_abc",
            "name": "get_customer",
            "arguments": '{"document": "123"}',
            "status": "completed",
        }
    ],
}


def _mock_client(
    handler,
    *,
    max_retries: int = 0,
) -> openai.AsyncOpenAI:
    transport = httpx2.MockTransport(handler)
    return openai.AsyncOpenAI(
        api_key="test-key",
        timeout=GPTAssistant.OPENAI_TIMEOUT,
        http_client=httpx2.AsyncClient(transport=transport),
        max_retries=max_retries,
    )


def test_async_openai_accepts_api_key_and_timeout():
    sig = inspect.signature(openai.AsyncOpenAI.__init__)
    assert "api_key" in sig.parameters
    assert "timeout" in sig.parameters
    assert "http_client" in sig.parameters


def test_openai_sdk_on_v3_httpx2_surface():
    """openai 3.x uses HTTPX2 as the default HTTP stack (no transitive httpx)."""
    major = int(openai.__version__.split(".", 1)[0])
    assert major == 3, f"expected openai major 3, got {openai.__version__}"
    assert httpx2.AsyncClient is not None
    assert httpx2.MockTransport is not None
    assert openai.DefaultAsyncHttpx2Client is not None


def test_default_client_builds_without_requiring_certifi():
    """HTTPX2 trusts the OS store; constructing AsyncOpenAI does not need certifi."""
    # certifi may still be present as an unrelated transitive dep; do not require it.
    _ = importlib.util.find_spec("certifi")
    client = openai.AsyncOpenAI(api_key="test-key", timeout=GPTAssistant.OPENAI_TIMEOUT)
    assert client is not None
    assert client.api_key == "test-key"


@pytest.mark.asyncio
async def test_files_create_sends_expires_after_and_returns_id():
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content
        assert request.method == "POST"
        assert request.url.path.endswith("/files")
        return httpx2.Response(200, request=request, json=FILE_OBJECT)

    client = _mock_client(handler)
    uploaded = await client.files.create(
        file=("a.pdf", b"%PDF", "application/pdf"),
        purpose="user_data",
        expires_after={"anchor": "created_at", "seconds": 3600},
    )

    assert uploaded.id == "file-abc123"
    body = seen["body"]
    assert isinstance(body, (bytes, bytearray))
    assert b'name="purpose"' in body
    assert b"user_data" in body
    assert b"expires_after" in body
    assert b"created_at" in body
    assert b"3600" in body


@pytest.mark.asyncio
async def test_responses_create_payload_and_output_text():
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content.decode())
        assert request.url.path.endswith("/responses")
        return httpx2.Response(200, request=request, json=RESPONSE_OBJECT)

    client = _mock_client(handler)
    input_messages = [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]
    response = await client.responses.create(
        model="gpt-4o-mini",
        input=input_messages,
        instructions="be brief",
    )

    assert response.output_text == "hola mundo"
    assert seen["body"]["model"] == "gpt-4o-mini"
    assert seen["body"]["input"] == input_messages
    assert seen["body"]["instructions"] == "be brief"


@pytest.mark.asyncio
async def test_responses_create_serializes_tools_and_tool_choice():
    seen: dict[str, Any] = {}
    tools = [
        {
            "type": "function",
            "name": "get_customer",
            "description": "Lookup a customer",
            "parameters": {
                "type": "object",
                "properties": {"document": {"type": "string", "description": "ID"}},
                "required": ["document"],
            },
        }
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["body"] = json.loads(request.content.decode())
        return httpx2.Response(200, request=request, json=RESPONSE_OBJECT)

    client = _mock_client(handler)
    await client.responses.create(
        model="gpt-4o-mini",
        input=[{"role": "user", "content": [{"type": "input_text", "text": "x"}]}],
        tools=tools,
        parallel_tool_calls=False,
        tool_choice="auto",
    )

    assert seen["body"]["tools"] == tools
    assert seen["body"]["parallel_tool_calls"] is False
    assert seen["body"]["tool_choice"] == "auto"


@pytest.mark.asyncio
async def test_responses_function_call_item_exposes_call_id_name_arguments():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, request=request, json=FUNCTION_CALL_RESPONSE)

    client = _mock_client(handler)
    response = await client.responses.create(
        model="gpt-4o-mini",
        input=[{"role": "user", "content": [{"type": "input_text", "text": "x"}]}],
    )

    assert response.output_text == ""
    assert len(response.output) == 1
    item = response.output[0]
    assert item.type == "function_call"
    assert item.call_id == "call_abc"
    assert item.name == "get_customer"
    assert item.arguments == '{"document": "123"}'


@pytest.mark.asyncio
async def test_responses_accepts_function_call_output_input():
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["body"] = json.loads(request.content.decode())
        return httpx2.Response(200, request=request, json=RESPONSE_OBJECT)

    client = _mock_client(handler)
    input_items = [
        {
            "type": "function_call_output",
            "call_id": "call_abc",
            "output": json.dumps({"ok": True}),
        }
    ]
    response = await client.responses.create(model="gpt-4o-mini", input=input_items)

    assert response.output_text == "hola mundo"
    assert seen["body"]["input"] == input_items


@pytest.mark.asyncio
async def test_http_error_raises_api_error_subclass():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            400,
            request=request,
            json={
                "error": {
                    "message": "bad request",
                    "type": "invalid_request_error",
                    "code": "invalid",
                }
            },
        )

    client = _mock_client(handler)
    with pytest.raises(openai.APIError) as exc_info:
        await client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": [{"type": "input_text", "text": "x"}]}],
        )
    assert isinstance(exc_info.value, openai.APIError)


@pytest.mark.asyncio
async def test_connection_error_is_api_error_subclass():
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("unreachable", request=request)

    client = _mock_client(handler)
    with pytest.raises(openai.APIConnectionError) as exc_info:
        await client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": [{"type": "input_text", "text": "x"}]}],
        )
    assert isinstance(exc_info.value, openai.APIError)
    cause = exc_info.value.__cause__
    assert (
        cause is None
        or isinstance(cause, httpx2.ConnectError)
        or "unreachable" in str(exc_info.value)
    )


@pytest.fixture
def gpt_assistant(room: Room, config: Config, mocker: MockerFixture) -> GPTAssistant:
    GPTAssistant.config = config
    node_data = {
        "id": "gpt-1",
        "type": "gpt_assistant",
        "api_key": "test-key",
        "model": "gpt-4o-mini",
        "instructions": "reply briefly",
        "cases": [{"id": "default", "o_connection": "end"}],
    }
    assistant = GPTAssistant(node_data, room=room, default_variables={})
    yield assistant
    GPTAssistant._CLIENTS.clear()


@pytest.mark.asyncio
async def test_gpt_assistant_upload_openai_file_uses_sdk(gpt_assistant: GPTAssistant):
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["body"] = request.content
        return httpx2.Response(200, request=request, json=FILE_OBJECT)

    client = _mock_client(handler)
    GPTAssistant._CLIENTS[gpt_assistant.api_key] = client
    gpt_assistant.client = client

    file_id = await gpt_assistant._upload_openai_file(
        file_name="doc.pdf",
        data=b"%PDF-1.4",
        mime="application/pdf",
        purpose="user_data",
    )

    assert file_id == "file-abc123"
    assert b"expires_after" in seen["body"]
    assert b"user_data" in seen["body"]


@pytest.mark.asyncio
async def test_gpt_assistant_run_assistant_uses_responses_and_output_text(
    gpt_assistant: GPTAssistant,
):
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.endswith("/responses")
        return httpx2.Response(200, request=request, json=RESPONSE_OBJECT)

    client = _mock_client(handler)
    GPTAssistant._CLIENTS[gpt_assistant.api_key] = client
    gpt_assistant.client = client
    gpt_assistant.state.history = [
        {"role": "user", "content": [{"type": "input_text", "text": "hola"}]},
    ]
    gpt_assistant._state_loaded = True

    result = await gpt_assistant.run_assistant()

    assert result == "hola mundo"
    assert gpt_assistant.state.history[-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_gpt_assistant_run_assistant_returns_api_error(gpt_assistant: GPTAssistant):
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            500,
            request=request,
            json={"error": {"message": "boom", "type": "server_error", "code": None}},
        )

    client = _mock_client(handler)
    GPTAssistant._CLIENTS[gpt_assistant.api_key] = client
    gpt_assistant.client = client
    gpt_assistant._state_loaded = True

    result = await gpt_assistant.run_assistant()

    assert isinstance(result, openai.APIError)
