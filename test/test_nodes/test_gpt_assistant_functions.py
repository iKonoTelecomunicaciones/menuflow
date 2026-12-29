"""Function calling behaviour for GPTAssistant."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nest_asyncio
import pytest
import pytest_asyncio
from mautrix.types import EventType, MessageEvent, MessageType, TextMessageEventContent
from pytest_mock import MockerFixture

from menuflow.config import Config
from menuflow.db.route import RouteState
from menuflow.flow import Flow
from menuflow.nodes.function_raise import FunctionRaise
from menuflow.nodes.function_return import FunctionReturn
from menuflow.nodes.gpt_assistant import (
    ConversationState,
    GPTAssistant,
    GPTAssistantPrivateCase,
    ToolCallsExceeded,
)
from menuflow.nodes.input import Input
from menuflow.room import Room
from menuflow.utils.types import FrameStatus, Scopes

nest_asyncio.apply()


FLOW_NODES = [
    {
        "id": "g1",
        "type": "gpt_assistant",
        "api_key": "test-key",
        "model": "gpt-4o-mini",
        "instructions": "help",
        "variable": "route.assistant",
        "functions": ["get_customer", "ask_doc", "boom"],
        "max_tool_calls": 2,
        "cases": [{"id": "default", "o_connection": "m_end"}],
        "send_event": False,
    },
    {
        "id": "g_plain",
        "type": "gpt_assistant",
        "api_key": "test-key",
        "model": "gpt-4o-mini",
        "variable": "route.assistant",
        "cases": [{"id": "default", "o_connection": "m_end"}],
        "send_event": False,
    },
    {
        "id": "g_all_fns",
        "type": "gpt_assistant",
        "api_key": "test-key",
        "model": "gpt-4o-mini",
        "variable": "route.assistant",
        "functions": [],
        "cases": [{"id": "default", "o_connection": "m_end"}],
        "send_event": False,
    },
    {
        "id": "fn_get_customer",
        "type": "function",
        "name": "get_customer",
        "description": "Lookup a customer by document",
        "params": {
            "document": {
                "type": "string",
                "description": "Customer document",
                "required": True,
            }
        },
        "returns": {"type": "object", "value": None},
        "public": True,
        "o_connection": "fn_return_customer",
        "send_event": False,
    },
    {
        "id": "fn_return_customer",
        "type": "function_return",
        "value": {"name": "Ana", "document": "{{ route.document }}"},
        "send_event": False,
    },
    {
        "id": "fn_ask_doc",
        "type": "function",
        "name": "ask_doc",
        "description": "Ask the user for a document",
        "params": {},
        "public": True,
        "o_connection": "fn_input_doc",
        "send_event": False,
    },
    {
        "id": "fn_input_doc",
        "type": "input",
        "text": "document?",
        "variable": "route.document",
        "validation": "{{ (route.document | default('') | length) > 0 }}",
        "validation_fail": {"message": "required", "attempts": 2},
        "inactivity_options": {
            "active": True,
            "chat_timeout": 20,
            "warning_message": "still there?",
            "time_between_attempts": 5,
            "attempts": 2,
        },
        "cases": [
            {"id": "true", "o_connection": "fn_return_doc"},
            {"id": "false", "o_connection": "fn_input_doc"},
            {"id": "default", "o_connection": "fn_return_doc"},
        ],
        "send_event": False,
    },
    {
        "id": "fn_return_doc",
        "type": "function_return",
        "value": "{{ route.document }}",
        "send_event": False,
    },
    {
        "id": "fn_raise",
        "type": "function",
        "name": "boom",
        "description": "Always raises",
        "params": {},
        "public": True,
        "o_connection": "fn_raise_node",
        "send_event": False,
    },
    {
        "id": "fn_raise_node",
        "type": "function_raise",
        "code": "not_found",
        "message": "missing",
        "send_event": False,
    },
    {
        "id": "fn_timeout",
        "type": "function",
        "name": "timed_out",
        "description": "Raises timeout",
        "params": {},
        "public": True,
        "o_connection": "fn_raise_timeout",
        "send_event": False,
    },
    {
        "id": "fn_hidden",
        "type": "function",
        "name": "hidden_fn",
        "description": "Private unless listed explicitly",
        "params": {},
        "o_connection": "fn_return_hidden",
        "send_event": False,
    },
    {
        "id": "fn_return_hidden",
        "type": "function_return",
        "value": "hidden",
        "send_event": False,
    },
    {
        "id": "fn_raise_timeout",
        "type": "function_raise",
        "code": "timeout",
        "message": "timed out",
        "send_event": False,
    },
    {"id": "m_end", "type": "message", "text": "done", "send_event": False},
    {"id": "m_boom_failed", "type": "message", "text": "boom failed", "send_event": False},
    {"id": "m_fn_error", "type": "message", "text": "fn error", "send_event": False},
    {"id": "m_too_many", "type": "message", "text": "too many", "send_event": False},
]


def _text_event(body: str = "hola") -> MessageEvent:
    return MessageEvent(
        type=EventType.ROOM_MESSAGE,
        room_id="!foo:foo.com",
        event_id="$evt1",
        sender="@user:foo.com",
        timestamp=1,
        content=TextMessageEventContent(msgtype=MessageType.TEXT, body=body),
    )


def _text_response(text: str = "hola mundo") -> SimpleNamespace:
    return SimpleNamespace(
        output_text=text,
        output=[
            SimpleNamespace(
                type="message",
                role="assistant",
                content=[SimpleNamespace(type="output_text", text=text)],
            )
        ],
    )


def _tool_response(
    *,
    call_id: str = "call_1",
    name: str = "get_customer",
    arguments: str = '{"document": "123"}',
) -> SimpleNamespace:
    item = SimpleNamespace(
        type="function_call",
        id="fc_1",
        call_id=call_id,
        name=name,
        arguments=arguments,
        status="completed",
    )
    return SimpleNamespace(output_text="", output=[item])


@pytest_asyncio.fixture
async def gpt_flow(config: Config, room: Room) -> Flow:
    room.matrix_client.set_typing = AsyncMock()
    room.matrix_client.send_message = AsyncMock()
    room.matrix_client.send_text = AsyncMock()
    flow = Flow()
    await flow.load_flow(
        content={
            "flow_variables": {},
            "nodes": copy.deepcopy(FLOW_NODES),
            "loaded_metadata": {},
        },
        config=config,
    )
    GPTAssistant.config = config
    Input.config = config
    FunctionReturn.config = config
    FunctionRaise.config = config
    return flow


def _assistant(flow: Flow, room: Room, node_id: str = "g1") -> GPTAssistant:
    room.route.node_id = node_id
    node = flow.node(room=room)
    assert isinstance(node, GPTAssistant)
    return node


def _patch_assistant_node(flow: Flow, node_id: str = "g1", **updates) -> None:
    """Mutate the flow's stored gpt_assistant node so later Flow.node() sees it."""
    node = flow.get_node_by_id(node_id)
    assert node is not None
    node.update(updates)


async def _run_until_caller(flow: Flow, room: Room, caller_id: str, limit: int = 20) -> None:
    for _ in range(limit):
        if room.route.find_function_frame(caller_id):
            return
        node = flow.node(room=room)
        if node is None or isinstance(node, GPTAssistant):
            return
        if isinstance(node, Input):
            await node.run(None)
            if room.route.state == RouteState.INPUT:
                await node.run(_text_event("ABC123"))
            continue
        await node.run()


@pytest.mark.asyncio
async def test_assistant_logs_accessible_functions_on_load(gpt_flow: Flow, room: Room, caplog):
    with caplog.at_level("INFO"):
        assistant = _assistant(gpt_flow, room, "g1")
    assert assistant.functions == ["get_customer", "ask_doc", "boom"]
    assert "gpt_assistant [g1] has access to functions:" in caplog.text
    assert "get_customer" in caplog.text
    assert "ask_doc" in caplog.text
    assert "boom" in caplog.text

    caplog.clear()
    with caplog.at_level("INFO"):
        _assistant(gpt_flow, room, "g_plain")
    assert "gpt_assistant [g_plain] has access to functions: none" in caplog.text


@pytest.mark.asyncio
async def test_without_functions_does_not_send_tools(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g_plain")
    create = AsyncMock(return_value=_text_response())
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])

    kwargs = create.await_args.kwargs
    assert "tools" not in kwargs
    assert room.route.node_id == "m_end"


@pytest.mark.asyncio
async def test_empty_functions_list_exposes_all_flow_functions(gpt_flow: Flow, room: Room):
    assistant = _assistant(gpt_flow, room, "g_all_fns")
    expected = [
        node.get("name") or node.get("id")
        for node in gpt_flow.nodes
        if node.get("type") == "function"
        and node.get("public")
        and (node.get("name") or node.get("id"))
    ]
    tools = assistant._build_tools()
    assert assistant.functions == expected
    assert [tool["name"] for tool in tools] == expected
    assert expected  # fixture flow declares at least one public function
    assert "hidden_fn" not in assistant.functions


@pytest.mark.asyncio
async def test_functions_empty_list_only_exposes_public(gpt_flow: Flow, room: Room):
    assistant = _assistant(gpt_flow, room, "g_all_fns")
    public_names = {
        node.get("name") or node.get("id")
        for node in gpt_flow.nodes
        if node.get("type") == "function" and node.get("public")
    }
    private_names = {
        node.get("name") or node.get("id")
        for node in gpt_flow.nodes
        if node.get("type") == "function" and not node.get("public")
    }
    tools = assistant._build_tools()
    tool_names = {tool["name"] for tool in tools}

    assert public_names
    assert private_names
    assert set(assistant.functions) == public_names
    assert tool_names == public_names
    assert private_names.isdisjoint(set(assistant.functions))
    assert "hidden_fn" in private_names


@pytest.mark.asyncio
async def test_private_function_can_still_be_listed_explicitly(gpt_flow: Flow, room: Room):
    _patch_assistant_node(gpt_flow, functions=["hidden_fn"])
    assistant = _assistant(gpt_flow, room, "g1")
    tools = assistant._build_tools()
    assert assistant.functions == ["hidden_fn"]
    assert [tool["name"] for tool in tools] == ["hidden_fn"]


@pytest.mark.asyncio
async def test_tool_call_from_input_pushes_frame_with_gpt_state(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response())
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    room.set_node_var(attempt=1, reentry_node_attempts=2)
    await assistant.run([_text_event("consulta")])

    assert room.route.node_id == "fn_get_customer"
    frame = room.route.current_frame
    assert frame is not None
    assert frame["status"] == FrameStatus.RUNNING.value
    assert frame["context"]["call_id"] == "call_1"
    assert frame["context"]["origin"] == "input"
    assert frame["locals"]["document"] == "123"
    saved = frame["saved_node"]
    assert "gpt_state" in saved
    history = saved["gpt_state"]["history"]
    assert any(item.get("type") == "function_call" for item in history)
    assert saved.get("attempt") == 1
    assert saved.get("reentry_node_attempts") == 2
    assert "gpt_state" not in room.scope.get(Scopes.NODE)


@pytest.mark.asyncio
async def test_resume_restores_history_and_routes_input_origin(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(side_effect=[_tool_response(), _text_response("listo")])
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    room.set_node_var(attempt=3)
    await assistant.run([_text_event()])
    await _run_until_caller(gpt_flow, room, "g1")

    assert room.route.find_function_frame("g1")
    assistant = _assistant(gpt_flow, room, "g1")
    # algorithm would pass the old evt; resume must ignore it
    await assistant.run([_text_event("ignored")])

    assert room.route.node_id == "m_end"
    assert room.route.variables["route"]["assistant"] == "listo"
    # Node scope is cleared when leaving g1; attempt was restored into the
    # frame snapshot and used while the assistant finished the turn.
    second_input = create.await_args_list[1].kwargs["input"]
    assert any(
        item.get("type") == "function_call_output" and item.get("call_id") == "call_1"
        for item in second_input
    )
    assert any(item.get("type") == "function_call" for item in second_input)


@pytest.mark.asyncio
async def test_input_inside_function_keeps_own_attempts_and_inactivity(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response(name="ask_doc", arguments="{}"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    room.set_node_var(attempt=7, inactivity={"attempt": 9})
    await assistant.run([_text_event()])

    fn = gpt_flow.node(room=room)
    await fn.run()
    assert room.route.node_id == "fn_input_doc"

    inp = gpt_flow.node(room=room)
    assert isinstance(inp, Input)
    await inp.run(None)
    assert room.route.state == RouteState.INPUT
    node_scope = room.scope.get(Scopes.NODE)
    assert "gpt_state" not in node_scope
    assert node_scope.get("attempt", 0) == 0
    assert "inactivity" not in node_scope or node_scope.get("inactivity") in ({}, None)


@pytest.mark.asyncio
async def test_invalid_args_feed_error_back_without_frame(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(
        side_effect=[
            _tool_response(arguments='{"document": 123}'),
            _text_response("corrigiendo"),
        ]
    )
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])

    assert room.route.fn_stack == []
    assert room.route.node_id == "m_end"
    second_input = create.await_args_list[1].kwargs["input"]
    outputs = [i for i in second_input if i.get("type") == "function_call_output"]
    assert outputs
    payload = json.loads(outputs[-1]["output"])
    assert "error" in payload


@pytest.mark.asyncio
async def test_missing_function_feeds_error_back(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(
        side_effect=[
            _tool_response(name="does_not_exist", arguments="{}"),
            _text_response("ok"),
        ]
    )
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])

    assert room.route.fn_stack == []
    assert room.route.node_id == "m_end"


@pytest.mark.asyncio
async def test_function_raise_becomes_tool_output(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(
        side_effect=[
            _tool_response(name="boom", arguments="{}"),
            _text_response("handled"),
        ]
    )
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])
    await _run_until_caller(gpt_flow, room, "g1")

    assistant = _assistant(gpt_flow, room, "g1")
    await assistant.run()

    assert room.route.node_id == "m_end"
    second_input = create.await_args_list[1].kwargs["input"]
    outputs = [i for i in second_input if i.get("type") == "function_call_output"]
    payload = json.loads(outputs[-1]["output"])
    assert payload["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_jinja_in_model_args_is_not_rendered(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response(arguments='{"document": "{{ route.secret }}"}'))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))
    await room.set_variable("route.secret", "leak")

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])

    frame = room.route.current_frame
    assert frame["locals"]["document"] == "{{ route.secret }}"


@pytest.mark.asyncio
async def test_max_tool_calls_forces_tool_choice_none(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_text_response("done"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))
    assistant._state_loaded = True
    assistant.state.tool_calls_in_turn = 2

    result = await assistant.run_assistant()
    assert result == "done"
    assert create.await_args.kwargs.get("tool_choice") == "none"


def test_trim_history_keeps_function_call_pairs(room: Room, config: Config):
    GPTAssistant.config = config
    node = GPTAssistant(
        {
            "id": "g1",
            "type": "gpt_assistant",
            "api_key": "k",
            "max_history_messages": 4,
        },
        room=room,
        default_variables={},
    )
    node.state = ConversationState(
        history=[
            {"role": "system", "content": [{"type": "input_text", "text": "sys"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "u1"}]},
            {
                "type": "function_call",
                "call_id": "c1",
                "name": "get_customer",
                "arguments": "{}",
            },
            {"type": "function_call_output", "call_id": "c1", "output": "{}"},
            {"role": "assistant", "content": [{"type": "output_text", "text": "a1"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "u2"}]},
        ]
    )
    node._trim_history()
    roles_or_types = [m.get("type") or m.get("role") for m in node.state.history]
    assert "system" in roles_or_types
    call_items = [
        m for m in node.state.history if m.get("type") in ("function_call", "function_call_output")
    ]
    if call_items:
        assert len(call_items) == 2
        assert {m["call_id"] for m in call_items} == {"c1"}


def test_validate_functions_warns_missing_description():
    nodes = [
        {
            "id": "g1",
            "type": "gpt_assistant",
            "functions": ["missing_fn", "no_desc"],
        },
        {
            "id": "fn1",
            "type": "function",
            "name": "no_desc",
            "params": {},
            "o_connection": "x",
        },
    ]
    errors, warnings = Flow.validate_functions(nodes)
    assert errors == []
    assert any("unknown function 'missing_fn'" in w for w in warnings)
    assert any("without a description" in w for w in warnings)


def test_validate_functions_object_entries_and_exit_warnings():
    nodes = [
        {
            "id": "g1",
            "type": "gpt_assistant",
            "on_tool_calls_exceeded": "exit",
            "functions": [
                {"on_error": "exit"},
                {"name": "ok_fn", "on_error": "exit"},
                {"name": "weird", "on_error": "explode"},
            ],
            "cases": [{"id": "default", "o_connection": "m_end"}],
        },
        {
            "id": "fn_ok",
            "type": "function",
            "name": "ok_fn",
            "description": "ok",
            "params": {},
            "o_connection": "x",
        },
        {
            "id": "fn_weird",
            "type": "function",
            "name": "weird",
            "description": "weird",
            "params": {},
            "o_connection": "x",
        },
    ]
    errors, warnings = Flow.validate_functions(nodes)
    assert any("without required field 'name'" in e for e in errors)
    assert any("on_error=exit but no function_error case" in w for w in warnings)
    assert any("unknown on_error 'explode'" in w for w in warnings)
    assert any(
        "on_tool_calls_exceeded=exit but no tool_calls_exceeded case" in w for w in warnings
    )


def test_validate_functions_empty_list_warns_public_only():
    errors, warnings = Flow.validate_functions(
        [
            {
                "id": "g1",
                "type": "gpt_assistant",
                "functions": [],
                "cases": [{"id": "default", "o_connection": "m_end"}],
            },
            {
                "id": "fn_ok",
                "type": "function",
                "name": "ok_fn",
                "description": "ok",
                "params": {},
                "o_connection": "x",
            },
        ]
    )
    assert errors == []
    assert any(
        "functions: []" in w and "only functions with public: true will be exposed" in w
        for w in warnings
    )


@pytest.mark.asyncio
async def test_function_raise_exits_via_function_error_case_with_logs(
    gpt_flow: Flow, room: Room, mocker: MockerFixture, caplog
):
    _patch_assistant_node(
        gpt_flow,
        functions=[{"name": "boom", "on_error": "exit"}],
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {"id": "function_error", "o_connection": "m_fn_error"},
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response(name="boom", arguments="{}"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    with caplog.at_level("INFO"):
        await assistant.run([_text_event()])
    assert "calling function 'boom'" in caplog.text

    await _run_until_caller(gpt_flow, room, "g1")
    assistant = _assistant(gpt_flow, room, "g1")
    with caplog.at_level("INFO"):
        await assistant.run()

    assert room.route.node_id == "m_fn_error"
    assert "exit -> m_fn_error" in caplog.text
    assert "<- function 'boom' returned" in caplog.text
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_function_raise_exits_via_function_error_case(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    _patch_assistant_node(
        gpt_flow,
        functions=[{"name": "boom", "on_error": "exit"}],
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {
                "id": "function_error",
                "o_connection": "m_fn_error",
                "variables": {"route.fn_error": "{{ node.function.error.message }}"},
            },
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response(name="boom", arguments="{}"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])
    await _run_until_caller(gpt_flow, room, "g1")

    assistant = _assistant(gpt_flow, room, "g1")
    await assistant.run()

    assert room.route.node_id == "m_fn_error"
    assert room.route.variables["route"]["fn_error"] == "missing"


@pytest.mark.asyncio
async def test_function_raise_exit_without_destination_continues(
    gpt_flow: Flow, room: Room, mocker: MockerFixture, caplog
):
    _patch_assistant_node(gpt_flow, functions=[{"name": "boom", "on_error": "exit"}])
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(
        side_effect=[
            _tool_response(name="boom", arguments="{}"),
            _text_response("recovered"),
        ]
    )
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])
    await _run_until_caller(gpt_flow, room, "g1")

    assistant = _assistant(gpt_flow, room, "g1")
    with caplog.at_level("WARNING"):
        await assistant.run()

    assert room.route.node_id == "m_end"
    assert "no function_error case; continuing" in caplog.text
    assert create.await_count == 2


@pytest.mark.asyncio
async def test_errors_filter_only_matching_codes_exit(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    # not_found should continue when filter is [timeout]
    _patch_assistant_node(
        gpt_flow,
        functions=[
            {
                "name": "boom",
                "on_error": "exit",
                "errors": ["timeout"],
            }
        ],
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {"id": "function_error", "o_connection": "m_boom_failed"},
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(
        side_effect=[
            _tool_response(name="boom", arguments="{}"),
            _text_response("kept going"),
        ]
    )
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])
    await _run_until_caller(gpt_flow, room, "g1")
    assistant = _assistant(gpt_flow, room, "g1")
    await assistant.run()
    assert room.route.node_id == "m_end"

    # timeout should exit
    room.route.node_id = "g1"
    room.route.state = RouteState.INPUT
    room.route.fn_stack = []
    _patch_assistant_node(
        gpt_flow,
        functions=[
            {
                "name": "timed_out",
                "on_error": "exit",
                "errors": ["timeout"],
            }
        ],
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {"id": "function_error", "o_connection": "m_boom_failed"},
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create2 = AsyncMock(return_value=_tool_response(name="timed_out", arguments="{}"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create2))
    await assistant.run([_text_event("otra")])
    await _run_until_caller(gpt_flow, room, "g1")
    assistant = _assistant(gpt_flow, room, "g1")
    await assistant.run()
    assert room.route.node_id == "m_boom_failed"


@pytest.mark.asyncio
async def test_startup_errors_ignore_on_error_exit(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    _patch_assistant_node(
        gpt_flow,
        functions=[{"name": "boom", "on_error": "exit"}],
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {"id": "function_error", "o_connection": "m_boom_failed"},
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(
        side_effect=[
            _tool_response(name="does_not_exist", arguments="{}"),
            _text_response("ok"),
        ]
    )
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    await assistant.run([_text_event()])

    assert room.route.node_id == "m_end"
    assert room.route.fn_stack == []


@pytest.mark.asyncio
async def test_max_tool_calls_exit_leaves_assistant(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    _patch_assistant_node(
        gpt_flow,
        on_tool_calls_exceeded="exit",
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {"id": "tool_calls_exceeded", "o_connection": "m_too_many"},
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response())
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))
    assistant._state_loaded = True
    assistant.state.tool_calls_in_turn = 2

    result = await assistant.run_assistant()
    assert isinstance(result, ToolCallsExceeded)
    assert create.await_count == 1
    assert create.await_args.kwargs.get("tool_choice") is None

    await assistant._handle_response(result, origin="input")
    assert room.route.node_id == "m_too_many"
    assert assistant.state.tool_calls_in_turn == 0


@pytest.mark.asyncio
async def test_max_tool_calls_exit_responds_when_exact_match(
    gpt_flow: Flow, room: Room, mocker: MockerFixture
):
    _patch_assistant_node(
        gpt_flow,
        on_tool_calls_exceeded="exit",
        cases=[
            {"id": "default", "o_connection": "m_end"},
            {"id": "tool_calls_exceeded", "o_connection": "m_too_many"},
        ],
    )
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_text_response("datos de 101 y 102"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))
    assistant._state_loaded = True
    assistant.state.tool_calls_in_turn = 2

    result = await assistant.run_assistant()
    assert result == "datos de 101 y 102"
    assert not isinstance(result, ToolCallsExceeded)
    assert create.await_count == 1
    assert create.await_args.kwargs.get("tool_choice") is None
    assert assistant.state.tool_calls_in_turn == 0


@pytest.mark.asyncio
async def test_max_tool_calls_exit_without_case_forces_none(
    gpt_flow: Flow, room: Room, mocker: MockerFixture, caplog
):
    _patch_assistant_node(gpt_flow, on_tool_calls_exceeded="exit")
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_text_response("done"))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))
    assistant._state_loaded = True
    assistant.state.tool_calls_in_turn = 2

    with caplog.at_level("WARNING"):
        result = await assistant.run_assistant()

    assert result == "done"
    assert create.await_args.kwargs.get("tool_choice") == "none"
    assert "no tool_calls_exceeded case" in caplog.text


@pytest.mark.asyncio
async def test_calling_function_log_omits_argument_values(
    gpt_flow: Flow, room: Room, mocker: MockerFixture, caplog
):
    assistant = _assistant(gpt_flow, room, "g1")
    create = AsyncMock(return_value=_tool_response(arguments='{"document": "SECRET123"}'))
    mocker.patch.object(assistant.client, "responses", SimpleNamespace(create=create))

    room.route.state = RouteState.INPUT
    with caplog.at_level("INFO"):
        await assistant.run([_text_event()])

    assert "calling function 'get_customer'" in caplog.text
    assert "args=['document']" in caplog.text
    assert "tool_call=1/2" in caplog.text
    assert "SECRET123" not in caplog.text


@pytest.mark.asyncio
async def test_reserved_cases_includes_private_cases(gpt_flow: Flow, room: Room):
    assistant = _assistant(gpt_flow, room, "g1")
    reserved = assistant.reserved_cases()
    assert GPTAssistantPrivateCase.FUNCTION_ERROR.value in reserved
    assert GPTAssistantPrivateCase.TOOL_CALLS_EXCEEDED.value in reserved
    assert "default" in reserved
    assert "timeout" in reserved
    assert "attempt_exceeded" in reserved
