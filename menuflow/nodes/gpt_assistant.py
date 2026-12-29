from __future__ import annotations

import html
import json
import mimetypes
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

import openai
from mautrix.types import MessageEvent, MessageType
from mautrix.util.magic import mimetype

from ..db.route import RouteState
from ..repository import GPTAssistant as GPTAssistantModel
from ..room import Room
from ..utils import Middlewares, Util
from ..utils.function_caller import FunctionCaller
from ..utils.types import Scopes
from .input import Input
from .switch import Switch

if TYPE_CHECKING:
    from ..flow import Flow
    from ..middlewares import ASRMiddleware, TTMMiddleware

_STATE_KEY = "gpt_state"
_DEFAULT_MAX_TOOL_CALLS = 5
_NO_TARGET = (None, "", "finish")
_ON_ERROR_VALUES = frozenset({"continue", "exit"})
ResponseOrigin = Literal["input", "entry"]


class GPTAssistantPrivateCase(Enum):
    FUNCTION_ERROR = "function_error"
    TOOL_CALLS_EXCEEDED = "tool_calls_exceeded"


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: str


@dataclass
class ToolCallsExceeded:
    """Sentinel: leave the assistant via the ``tool_calls_exceeded`` case."""


@dataclass
class ConversationState:
    history: list[dict[str, Any]] = field(default_factory=list)
    tool_calls_in_turn: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConversationState:
        return cls(
            history=list[dict[str, Any]](data.get("history", [])),
            tool_calls_in_turn=int(data.get("tool_calls_in_turn", 0) or 0),
        )


class GPTAssistant(FunctionCaller, Switch):
    _CLIENTS: dict[str, openai.AsyncOpenAI] = {}
    OPENAI_TIMEOUT: float = 60.0
    HISTORY_MAX_MESSAGES: int = 50
    JSON_PATTERN: re.Pattern[str] = re.compile(r"```json(.*?)```", re.DOTALL)

    def __init__(
        self,
        gpt_assistant_node_data: GPTAssistantModel,
        room: Room,
        default_variables: dict,
        flow: Flow | None = None,
    ) -> None:
        Switch.__init__(
            self,
            switch_node_data=gpt_assistant_node_data,
            room=room,
            default_variables=default_variables,
        )
        self.log = self.log.getChild(gpt_assistant_node_data.get("id"))
        self.content: dict = gpt_assistant_node_data
        self.flow = flow
        self._state_loaded: bool = False
        self.middlewares: list[ASRMiddleware | TTMMiddleware] = []

        self.state = ConversationState()

        self.client = self._get_client(self.api_key)
        function_names = self.functions
        self.log.info(
            f"[{self.room.room_id}] gpt_assistant [{self.id}] has access to functions: "
            f"{function_names or 'none'}"
        )

    def reserved_cases(self) -> set[str]:
        return super().reserved_cases() | {case.value for case in GPTAssistantPrivateCase}

    @classmethod
    def _get_client(cls, api_key: str) -> openai.AsyncOpenAI:
        """Return a shared AsyncOpenAI client for this API key.

        Clients are cached on the class so rooms reuse the same HTTP
        connection pool and timeout (``OPENAI_TIMEOUT``).

        Parameters
        ----------
        api_key : str
            OpenAI API key used as cache key.

        Returns
        -------
        openai.AsyncOpenAI
            Existing client for this key, or a newly created one.
        """
        client = cls._CLIENTS.get(api_key)
        if client is None:
            client = openai.AsyncOpenAI(api_key=api_key, timeout=cls.OPENAI_TIMEOUT)
            cls._CLIENTS[api_key] = client
        return client

    @property
    def name(self) -> str:
        return self.render_data(data=self.content.get("name", ""))

    @property
    def instructions(self) -> str:
        return self.render_data(data=self.content.get("instructions", ""))

    @property
    def model(self) -> str:
        return (
            self.render_data(data=self.content.get("model", ""))
            or self.assistant_id
            or "gpt-4o-mini"
        )

    @property
    def assistant_id(self) -> str:
        return self.render_data(data=self.content.get("assistant_id", ""))

    @property
    def api_key(self) -> str:
        return self.render_data(data=self.content.get("api_key", ""))

    @property
    def initial_info(self) -> str:
        return self.render_data(self.content.get("initial_info", ""))

    @property
    def variable(self) -> str:
        return self.render_data(self.content.get("variable", ""))

    def _normalize_function_entry(self, entry: Any) -> dict[str, Any] | None:
        """Normalize a ``functions`` list item to a policy dict with ``name``."""
        if isinstance(entry, str):
            if not entry:
                return None
            return {"name": entry, "on_error": "continue"}

        if not isinstance(entry, dict):
            return None

        name = entry.get("name")
        if not name:
            return None

        on_error = entry.get("on_error") or "continue"
        if on_error not in _ON_ERROR_VALUES:
            self.log.warning(
                f"[{self.room.room_id}] gpt_assistant [{self.id}] unknown on_error "
                f"'{on_error}' for function '{name}'; treating as continue"
            )
            on_error = "continue"

        return {
            "name": str(name),
            "on_error": on_error,
            "errors": entry.get("errors"),
        }

    def _function_policies(self) -> dict[str, dict[str, Any]]:
        """Map function refs (name and id) to per-function error policies."""
        policies: dict[str, dict[str, Any]] = {}
        raw = self.content.get("functions") or []
        if not isinstance(raw, list):
            return policies

        for entry in raw:
            policy = self._normalize_function_entry(entry)
            if not policy:
                continue
            ref = policy["name"]
            definition = self._resolve_function(ref)
            canonical = (
                (definition.get("name") or definition.get("id") or ref) if definition else ref
            )
            policies[canonical] = policy
            policies[ref] = policy
            if definition and definition.get("id"):
                policies[definition["id"]] = policy
        return policies

    def _all_flow_function_names(self) -> list[str]:
        """Return every ``type: function`` with ``public: true`` in the current flow."""
        if self.flow is None:
            return []

        names: list[str] = []
        seen: set[str] = set()
        for node in self.flow.nodes or []:
            if node.get("type") != "function":
                continue
            if not node.get("public", False):
                continue
            name = node.get("name") or node.get("id")
            if not name or name in seen:
                continue
            seen.add(name)
            names.append(name)
        return names

    @property
    def functions(self) -> list[str]:
        raw = self.content.get("functions")
        if raw is None:
            return []
        if not isinstance(raw, list):
            return []
        if len(raw) == 0:
            return self._all_flow_function_names()

        names: list[str] = []
        seen: set[str] = set()
        for entry in raw:
            policy = self._normalize_function_entry(entry)
            if not policy:
                continue
            name = policy["name"]
            if name in seen:
                continue
            seen.add(name)
            names.append(name)
        return names

    @property
    def max_tool_calls(self) -> int:
        value = self.render_data(self.content.get("max_tool_calls", _DEFAULT_MAX_TOOL_CALLS))
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return _DEFAULT_MAX_TOOL_CALLS

    @property
    def on_tool_calls_exceeded(self) -> str:
        value = self.render_data(self.content.get("on_tool_calls_exceeded") or "continue")
        if value not in _ON_ERROR_VALUES:
            self.log.warning(
                f"[{self.room.room_id}] gpt_assistant [{self.id}] unknown "
                f"on_tool_calls_exceeded '{value}'; treating as continue"
            )
            return "continue"
        return value

    @property
    def inactivity_options(self) -> dict[str, Any]:
        return Input.inactivity_options.fget(self)

    @property
    def group_messages_timeout(self) -> int:
        return self.render_data(self.content.get("group_messages_timeout", 0))

    @property
    def max_history_messages(self) -> int:
        return self.render_data(
            self.content.get("max_history_messages", self.HISTORY_MAX_MESSAGES)
        )

    def _snapshot_node_scope(self) -> dict[str, Any]:
        """Preserve reentry counters and ``gpt_state`` across a function call."""
        saved = super()._snapshot_node_scope()
        self._load_state()
        saved[_STATE_KEY] = self.state.to_dict()
        return saved

    def _load_state(self) -> None:
        """Hydrate ``self.state`` from the node scope once per instance.

        Reads ``gpt_state`` from ``Scopes.NODE``. Subsequent calls are no-ops
        while ``_state_loaded`` is True, so callers can invoke this freely.
        """
        if self._state_loaded:
            return

        persisted = self.room.scope.get(Scopes.NODE).get(_STATE_KEY)
        if isinstance(persisted, dict) and persisted:
            self.state = ConversationState.from_dict(persisted)
            self.log.debug(
                f"[{self.room.room_id}] Restored GPT state from node scope "
                f"(history={len(self.state.history)})"
            )

        self._state_loaded = True

    async def _save_state(self) -> None:
        """Persist the current conversation into node variables as ``gpt_state``.

        Stages into the node scope and flushes to the database immediately.
        """
        self.room.set_node_var(**{_STATE_KEY: self.state.to_dict()})
        await self.room.scope.update(Scopes.NODE)
        self.log.debug(
            f"[{self.room.room_id}] Persisted GPT state to node scope "
            f"(history={len(self.state.history)})"
        )

    @property
    def _file_expiry_seconds(self) -> int | None:
        secs = self.config.get("menuflow.openai.file_expiry_seconds", 0)
        if not secs:
            return None
        return max(3600, min(int(secs), 604800))

    def _trim_history(self) -> None:
        """Keep the Responses-mode history within ``max_history_messages``.

        System messages are always retained. Tool call/output pairs are kept
        together so OpenAI does not reject orphaned tool items. The remaining
        budget is filled with the most recent non-system messages.
        """
        limit = self.max_history_messages
        if len(self.state.history) <= limit:
            return

        system = [m for m in self.state.history if m.get("role") == "system"]
        rest = [m for m in self.state.history if m.get("role") != "system"]
        keep = max(0, limit - len(system))
        if keep == 0:
            self.state.history = system
            return

        units: list[list[dict[str, Any]]] = []
        index = 0
        while index < len(rest):
            item = rest[index]
            if item.get("type") == "function_call":
                call_id = item.get("call_id")
                pair = [item]
                if (
                    index + 1 < len(rest)
                    and rest[index + 1].get("type") == "function_call_output"
                    and rest[index + 1].get("call_id") == call_id
                ):
                    pair.append(rest[index + 1])
                    index += 2
                else:
                    index += 1
                units.append(pair)
                continue
            if item.get("type") == "function_call_output":
                # Orphaned output without a preceding call: drop on trim.
                index += 1
                continue
            units.append([item])
            index += 1

        kept: list[dict[str, Any]] = []
        for unit in reversed(units):
            if len(kept) + len(unit) > keep:
                break
            kept = unit + kept

        self.state.history = system + kept

    def _text_content_block(self, text: str) -> dict[str, Any]:
        """Build a text part in the format expected by the Responses API.

        Parameters
        ----------
        text : str
            Plain user or transcribed text.

        Returns
        -------
        dict[str, Any]
            ``input_text`` block in Responses mode, ``text`` block in Assistants mode.
        """
        return {"type": "input_text", "text": text}

    def _build_tools(self) -> list[dict[str, Any]]:
        """Map configured function names to OpenAI Responses tool definitions."""
        tools: list[dict[str, Any]] = []
        for ref in self.functions:
            definition = self._resolve_function(ref)
            if not definition:
                self.log.warning(
                    f"[{self.room.room_id}] gpt_assistant function '{ref}' not found; skipping"
                )
                continue

            params = definition.get("params") or {}
            properties: dict[str, Any] = {}
            required: list[str] = []
            for name, param in params.items():
                if not isinstance(param, dict):
                    param = {}
                prop: dict[str, Any] = {}
                if param_type := param.get("type"):
                    prop["type"] = param_type
                if description := param.get("description"):
                    prop["description"] = description
                properties[name] = prop
                if param.get("required"):
                    required.append(name)

            tools.append(
                {
                    "type": "function",
                    "name": definition.get("name") or definition.get("id"),
                    "description": definition.get("description") or "",
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                }
            )
        return tools

    @staticmethod
    def _serialize_tool_output(value: Any) -> str:
        """Serialize a tool result as a JSON string for ``function_call_output``."""
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, default=str)
        except (TypeError, ValueError):
            return str(value)

    def _append_function_call_output(self, call_id: str, output: Any) -> None:
        self.state.history.append(
            {
                "type": "function_call_output",
                "call_id": call_id,
                "output": self._serialize_tool_output(output),
            }
        )

    def _extract_tool_call(self, response: Any) -> ToolCall | None:
        for item in getattr(response, "output", None) or []:
            if getattr(item, "type", None) != "function_call":
                continue
            return ToolCall(
                call_id=getattr(item, "call_id", "") or "",
                name=getattr(item, "name", "") or "",
                arguments=getattr(item, "arguments", "") or "{}",
            )
        return None

    def _history_item_from_function_call(self, item: Any) -> dict[str, Any]:
        return {
            "type": "function_call",
            "id": getattr(item, "id", None),
            "call_id": getattr(item, "call_id", ""),
            "name": getattr(item, "name", ""),
            "arguments": getattr(item, "arguments", "") or "{}",
            "status": getattr(item, "status", None),
        }

    async def _upload_openai_file(
        self, *, file_name: str, data: bytes, mime: str, purpose: str
    ) -> str | None:
        """Upload raw bytes to OpenAI Files and return the resulting file ID.

        Parameters
        ----------
        file_name : str
            Filename sent to OpenAI.
        data : bytes
            File contents downloaded from Matrix.
        mime : str
            MIME type of ``data``.
        purpose : str
            OpenAI upload purpose, e.g. ``user_data`` or ``vision``.

        Returns
        -------
        str | None
            Uploaded file ID, or ``None`` if the API call failed (already logged).
        """
        try:
            kwargs: dict[str, Any] = {"file": (file_name, data, mime), "purpose": purpose}
            if (secs := self._file_expiry_seconds) is not None:
                kwargs["expires_after"] = {"anchor": "created_at", "seconds": secs}
            uploaded = await self.client.files.create(**kwargs)
        except openai.APIError as exc:
            self.log.error(f"[{self.room.room_id}] Failed to upload file: {exc}")
            return None
        return uploaded.id

    async def _download_media(self, evt: MessageEvent) -> tuple[bytes, str]:
        """Download a Matrix media file and return the raw bytes and mimetype."""
        data = await self.room.matrix_client.download_media(evt.content.url)
        mime = getattr(evt.content.info, "mimetype", None) or mimetype(data)
        return data, mime

    async def _build_content_block(self, evt: MessageEvent | str) -> dict[str, Any] | None:
        """Convert a Matrix event (or raw string) into an OpenAI content block.

        Supported types: text, image, PDF file (Responses mode only), and
        audio (via ASR middleware). Other types are logged and skipped.

        Parameters
        ----------
        evt : MessageEvent | str
            Incoming room event, or a plain string treated as text.

        Returns
        -------
        dict[str, Any] | None
            Mode-specific content block, or ``None`` when the type is
            unsupported or conversion failed.
        """
        if isinstance(evt, str) or evt.content.msgtype == MessageType.TEXT:
            message = evt if isinstance(evt, str) else evt.content.body
            return self._text_content_block(message)

        if evt.content.msgtype == MessageType.IMAGE:
            return await self._image_content_block(evt)

        if evt.content.msgtype == MessageType.FILE:
            return await self._file_content_block(evt)

        if evt.content.msgtype == MessageType.AUDIO:
            text = await self._transcribe_audio(evt)
            return self._text_content_block(text) if text else None

        self.log.warning(
            f"[{self.room.room_id}] Unsupported message type: "
            f"{getattr(evt.content, 'msgtype', type(evt))}"
        )
        return None

    async def _image_content_block(self, evt: MessageEvent) -> dict[str, Any] | None:
        """Download a Matrix image, upload it for vision, and return the content block.
        Uses the original filename unless the body looks forwarded, in which
        case a name is derived from the detected MIME type.

        Parameters
        ----------
        evt : MessageEvent
            Image message whose ``content.url`` points to Matrix media.

        Returns
        -------
        dict[str, Any] | None
            ``input_image`` (Responses),
            or ``None`` if the upload failed.
        """
        matrix_file, file_mimetype = await self._download_media(evt)

        if evt.content.body and "forwarded" not in evt.content.body.lower():
            file_name = evt.content.body
        else:
            extension = mimetypes.guess_extension(file_mimetype) or ".bin"
            file_name = f"image{extension}"

        file_id = await self._upload_openai_file(
            file_name=file_name,
            data=matrix_file,
            mime=file_mimetype,
            purpose="vision",
        )
        if not file_id:
            return None

        return {"type": "input_image", "file_id": file_id}

    async def _file_content_block(self, evt: MessageEvent) -> dict[str, Any] | None:
        """Build a Responses-mode PDF block from a Matrix file message.

        Only ``application/pdf`` is accepted. The file is uploaded with
        purpose ``user_data``.

        Parameters
        ----------
        evt : MessageEvent
            File message to convert.

        Returns
        -------
        dict[str, Any] | None
            ``input_file`` block, or ``None`` if the MIME type is not PDF
            or the upload failed.
        """
        if (_mimetype := getattr(evt.content.info, "mimetype", None)) != "application/pdf":
            self.log.warning(f"[{self.room.room_id}] Unsupported file mimetype: {_mimetype}")
            return None

        matrix_file, file_mimetype = await self._download_media(evt)

        file_name = evt.content.body if evt.content.body else "document.pdf"
        file_id = await self._upload_openai_file(
            file_name=file_name,
            data=matrix_file,
            mime=file_mimetype,
            purpose="user_data",
        )
        if not file_id:
            return None

        return {"type": "input_file", "file_id": file_id}

    async def _transcribe_audio(self, evt: MessageEvent) -> str | None:
        """Transcribe a Matrix audio message using the configured ASR middleware.

        Parameters
        ----------
        evt : MessageEvent
            Audio message with a media URL.

        Returns
        -------
        str | None
            Transcript text, or ``None`` if no ASR middleware is configured
            or transcription fails.
        """
        if not self.middlewares:
            self.log.warning(
                f"[{self.room.room_id}] Audio received but no ASR middleware configured"
            )
            return None

        middlewares_sorted = {
            Middlewares(middleware.type): middleware for middleware in self.middlewares
        }
        asr = middlewares_sorted.get(Middlewares.ASR)
        if asr is None:
            self.log.warning(f"[{self.room.room_id}] ASR middleware not found")
            return None

        audio_name = evt.content.file or "audio.ogg"
        _, text = await asr.run(audio_url=evt.content.url, audio_name=audio_name)
        return text

    async def add_message(self, messages: list[MessageEvent | str]) -> bool:
        """Append user content to the conversation (history or Assistants thread).

        Each event is converted with ``_build_content_block``. Empty or
        unsupported batches return ``False`` and leave state unchanged.
        In Responses mode the blocks are stored in ``state.history``.

        Parameters
        ----------
        messages : list[MessageEvent | str]
            Events (or strings) that belong to the current user turn.

        Returns
        -------
        bool
            ``True`` if at least one block was stored or posted.
        """
        self._load_state()

        blocks: list[dict[str, Any]] = []
        for event in messages:
            if block := await self._build_content_block(event):
                blocks.append(block)

        if not blocks:
            return False

        self.state.history.append({"role": "user", "content": blocks})
        self.state.tool_calls_in_turn = 0
        await self._save_state()
        return True

    async def _peek_case_connection(self, *case_ids: str) -> tuple[str | None, dict | None]:
        """Return ``(o_connection, case_dict)`` for the first usable case; do not load vars."""
        cases = await self.load_cases()
        for case_id in case_ids:
            case_result = cases.get(case_id)
            if case_result is None:
                continue
            conn = self.render_data(case_result.get("o_connection"))
            if conn in _NO_TARGET:
                continue
            return conn, case_result
        return None, None

    async def _case_target(self, *case_ids: str) -> str | None:
        """Pick the first listed case with a real ``o_connection``; load only its variables."""
        conn, case_result = await self._peek_case_connection(*case_ids)
        if conn and case_result is not None:
            await self.load_variables(case_result.get("variables", {}))
        return conn

    async def _function_error_target(
        self, fn_name: str, error: dict[str, Any] | None
    ) -> tuple[str | None, dict | None]:
        """Resolve ``(destination, case_to_load)`` for a function failure.

        ``case_to_load`` is the ``function_error`` case when that path is used, so
        callers can publish ``node.function`` before loading case variables.
        """
        if not error:
            return None, None

        policy = self._function_policies().get(fn_name)
        if not policy or policy.get("on_error") != "exit":
            return None, None

        allowed = policy.get("errors")
        if allowed is not None:
            codes = {str(code) for code in allowed} if isinstance(allowed, list) else set()
            if error.get("code") not in codes:
                return None, None

        target, case_result = await self._peek_case_connection(
            GPTAssistantPrivateCase.FUNCTION_ERROR.value
        )
        if target:
            return target, case_result

        self.log.warning(
            f"[{self.room.room_id}] gpt_assistant [{self.id}] function '{fn_name}' "
            f"on_error=exit but no function_error case; continuing"
        )
        return None, None

    async def _exit_to(
        self,
        target: str,
        *,
        fn_name: str | None = None,
        call_id: str | None = None,
        result: Any = None,
        error: dict[str, Any] | None = None,
        case_to_load: dict | None = None,
    ) -> None:
        """Leave the assistant toward ``target``, publishing ``node.function`` when relevant.

        Case variables are loaded after ``node.function`` is set and before
        ``update_menu``, so Jinja can read ``node.function.*``.
        """
        self.state.tool_calls_in_turn = 0
        await self._save_state()
        if fn_name is not None or call_id is not None or error is not None or result is not None:
            self.room.set_node_var(
                function={
                    "name": fn_name,
                    "call_id": call_id,
                    "result": result,
                    "error": error,
                }
            )
        if case_to_load is not None:
            await self.load_variables(case_to_load.get("variables", {}))
        await self.room.update_menu(node_id=target)

    async def run_assistant(
        self,
    ) -> str | dict | list | ToolCall | ToolCallsExceeded | openai.APIError:
        """Call the OpenAI Responses API with the persisted message history.

        If history is empty, a placeholder ``Hello`` user turn is sent.
        When tools are configured, a ``function_call`` item is returned as
        ``ToolCall``. A successful text reply is appended to history, parsed,
        trimmed, and staged back into the node scope.

        Returns
        -------
        str | dict | list | ToolCall | ToolCallsExceeded
            Parsed output, a pending tool call, an exit marker, or ``""`` if
            ``responses.create`` failed.
        """
        self._load_state()

        input_messages = self.state.history.copy()
        if not input_messages:
            input_messages = [
                {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]}
            ]

        kwargs: dict[str, Any] = {"model": self.model, "input": input_messages}
        if instr := self.instructions:
            kwargs["instructions"] = instr

        tools = self._build_tools()
        if tools:
            kwargs["tools"] = tools
            kwargs["parallel_tool_calls"] = False
            if self.state.tool_calls_in_turn >= self.max_tool_calls:
                if self.on_tool_calls_exceeded == "exit":
                    # Allow one closing model turn after the N-th tool. If the
                    # model then asks for tool N+1, intercept after the call.
                    conn, _ = await self._peek_case_connection(
                        GPTAssistantPrivateCase.TOOL_CALLS_EXCEEDED.value
                    )
                    if not conn:
                        self.log.warning(
                            f"[{self.room.room_id}] gpt_assistant [{self.id}] "
                            f"on_tool_calls_exceeded=exit but no tool_calls_exceeded "
                            f"case; forcing tool_choice=none"
                        )
                        kwargs["tool_choice"] = "none"
                else:
                    kwargs["tool_choice"] = "none"

        try:
            ai_response = await self.client.responses.create(**kwargs)
        except openai.APIError as exc:
            return exc

        if tool_call := self._extract_tool_call(ai_response):
            if (
                self.state.tool_calls_in_turn >= self.max_tool_calls
                and self.on_tool_calls_exceeded == "exit"
            ):
                target = await self._case_target(GPTAssistantPrivateCase.TOOL_CALLS_EXCEEDED.value)
                if target:
                    self.log.warning(
                        f"[{self.room.room_id}] gpt_assistant [{self.id}] "
                        f"max_tool_calls={self.max_tool_calls} exceeded; "
                        f"exit -> {target}"
                    )
                    return ToolCallsExceeded()
            for item in ai_response.output or []:
                if getattr(item, "type", None) == "function_call":
                    self.state.history.append(self._history_item_from_function_call(item))
            self.state.tool_calls_in_turn += 1
            await self._save_state()
            return tool_call

        assistant_message = ai_response.output_text or ""
        if assistant_message:
            self.state.history.append(
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": assistant_message}],
                }
            )
            assistant_message = self.parse_openai_output(assistant_message)

        self.state.tool_calls_in_turn = 0
        self._trim_history()
        await self._save_state()
        return assistant_message

    def parse_openai_output(self, text: str) -> str | dict | list:
        """Parse assistant text, unwrapping a JSON object or array when possible.

        If the payload is fenced with `` ```json ``, the inner body is used.
        HTML entities are unescaped before ``json.loads``. Non-JSON text is
        returned unchanged.

        Parameters
        ----------
        text : str
            Raw assistant output.

        Returns
        -------
        str | dict | list
            Parsed JSON object/array, or the original string.
        """
        if match := self.JSON_PATTERN.search(text):
            text = html.unescape(match.group(1).strip())

        try:
            parsed_json = json.loads(text)
            if isinstance(parsed_json, (dict, list)):
                return parsed_json
        except (json.JSONDecodeError, TypeError):
            pass

        return text

    async def _route_to_next_node(self) -> None:
        """Run the switch node and update the menu."""
        output = await Switch.run(self, update_state=False, generate_event=False)
        o_connection = output if output else self.id
        await self.room.update_menu(o_connection)

    async def _start_tool_call(self, tool_call: ToolCall, origin: ResponseOrigin) -> None:
        """Invoke a menuflow function for a model tool call, or feed errors back."""
        try:
            args = json.loads(tool_call.arguments or "{}")
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as exc:
            self._append_function_call_output(
                tool_call.call_id,
                {"error": {"code": "invalid_arg", "message": str(exc)}},
            )
            await self._save_state()
            response = await self.run_assistant()
            await self._handle_response(response, origin=origin)
            return

        arg_names = sorted(args.keys())
        self._load_state()
        self.log.info(
            f"[{self.room.room_id}] gpt_assistant [{self.id}] -> calling function "
            f"'{tool_call.name}' (call_id={tool_call.call_id}, origin={origin}, "
            f"args={arg_names}, tool_call={self.state.tool_calls_in_turn}/"
            f"{self.max_tool_calls})"
        )

        await self._save_state()
        error = await self.invoke(
            ref=tool_call.name,
            args=args,
            context={"call_id": tool_call.call_id, "origin": origin},
            render=False,
        )
        if error:
            # Startup failures always feed back to the model (never on_error exit).
            self.log.warning(
                f"[{self.room.room_id}] gpt_assistant [{self.id}] function "
                f"'{tool_call.name}' failed to start ({error.get('code')}); "
                f"continue (fed back to model)"
            )
            self._append_function_call_output(tool_call.call_id, {"error": error})
            await self._save_state()
            response = await self.run_assistant()
            await self._handle_response(response, origin=origin)

    async def _handle_response(
        self,
        response: str | dict | list | ToolCall | ToolCallsExceeded | openai.APIError,
        *,
        origin: ResponseOrigin,
    ) -> None:
        """Finish a turn: start a tool call, exit on limit, or apply input/entry paths."""
        if isinstance(response, openai.APIError):
            raise response

        if isinstance(response, ToolCallsExceeded):
            target = await self._case_target(GPTAssistantPrivateCase.TOOL_CALLS_EXCEEDED.value)
            if not target:
                self.log.warning(
                    f"[{self.room.room_id}] gpt_assistant [{self.id}] "
                    f"ToolCallsExceeded without a destination; staying on node"
                )
                return
            await self._exit_to(target)
            return

        if isinstance(response, ToolCall):
            await self._start_tool_call(response, origin=origin)
            return

        _variable = self.variable
        if origin == "input":
            await self.room.scope.update(Scopes.NODE)
            await self.room.set_variable(_variable, value=response)

            if self.inactivity_options.get("active"):
                await Util.cancel_task(task_name=self.room.room_id)

            await self._route_to_next_node()
            return

        await self.room.set_variable(_variable, value=response)

        if isinstance(response, (dict, list)):
            await self._route_to_next_node()
            return

        await self.room.matrix_client.send_text(room_id=self.room.room_id, text=response)
        await self.room.update_menu(
            node_id=self.id, state=RouteState.INPUT, update_node_vars=False
        )

    async def _resume_from_function(self) -> None:
        """Consume a returned function frame and continue the assistant turn."""
        returned_frame = self.room.route.find_function_frame(self.id)
        if not returned_frame:
            return

        context = returned_frame.get("context") or {}
        call_id = context.get("call_id") or ""
        origin: ResponseOrigin = context.get("origin") or "input"
        fn_name = returned_frame.get("function") or ""

        result, error, _ = await self.resume(returned_frame)
        self._state_loaded = False
        self._load_state()

        if error:
            self._append_function_call_output(call_id, {"error": error})
        else:
            self._append_function_call_output(call_id, result)
        await self._save_state()

        self.log.info(
            f"[{self.room.room_id}] gpt_assistant [{self.id}] <- function "
            f"'{fn_name}' returned (call_id={call_id})"
        )

        if error:
            target, case_to_load = await self._function_error_target(fn_name, error)
            if target:
                self.log.warning(
                    f"[{self.room.room_id}] gpt_assistant [{self.id}] function "
                    f"'{fn_name}' raised {error.get('code')}; exit -> {target}"
                )
                await self._exit_to(
                    target,
                    fn_name=fn_name,
                    call_id=call_id,
                    result=None,
                    error=error,
                    case_to_load=case_to_load,
                )
                return
            self.log.warning(
                f"[{self.room.room_id}] gpt_assistant [{self.id}] function "
                f"'{fn_name}' raised {error.get('code')}; continue (fed back to model)"
            )

        response = await self.run_assistant()
        await self._handle_response(response, origin=origin)

    async def run(self, messages: list[MessageEvent] | None = None) -> None:
        """If the room is in input mode, then set the variable.
        Otherwise, show the message and enter input mode

        Parameters
        ----------
        evt : Optional[MessageEvent]
            The event that triggered the node.

        """
        if self.room.route.find_function_frame(self.id):
            await self._resume_from_function()
            return

        if messages is not None and not isinstance(messages, list):
            messages = [messages]

        _variable = self.variable
        if self.room.route.state == RouteState.INPUT:
            if not messages:
                self.log.warning(f"[{self.room.room_id}] A problem occurred getting message event")
                return

            has_content = await self.add_message(messages)
            if not has_content:
                return

            response = await self.run_assistant()
            await self._handle_response(response, origin="input")

        elif self.room.route.state == RouteState.TIMEOUT:
            o_connection = await self.get_case_by_id("timeout")
            await self.room.update_menu(node_id=o_connection, state=None)

        else:
            # This is the case where the room is not in the input state
            # and the node is an input node.
            # In this case, the message is shown and the menu is updated to the node's id
            # and the room state is set to input.
            self.log.debug(f"[{self.room.room_id}] Entering gpt_assistant node {self.id}")

            response = await self.room.get_variable(_variable)
            if not response:
                if _initial_info := self.initial_info:
                    await self.add_message([_initial_info])

                response = await self.run_assistant()
                await self._handle_response(response, origin="entry")
                return

            if isinstance(response, (dict, list)):
                await self._route_to_next_node()
                return

            await self.room.matrix_client.send_text(room_id=self.room.room_id, text=response)
            await self.room.update_menu(
                node_id=self.id, state=RouteState.INPUT, update_node_vars=False
            )
