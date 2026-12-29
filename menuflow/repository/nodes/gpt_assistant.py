from __future__ import annotations

from typing import Any

from attr import dataclass, ib
from mautrix.types import SerializableAttrs

from .switch import Switch


@dataclass
class InactivityOptions(SerializableAttrs):
    active: bool = ib(default=False)
    chat_timeout: int = ib(default=0)
    warning_message: str = ib(default=None)
    time_between_attempts: int = ib(default=0)
    attempts: int = ib(default=0)


@dataclass
class GPTAssistant(Switch):
    """
    ## GptAssistant

    This node allows to interact with the GPT Responses API.

    * If you want to provide the assistant some initial information,
    you can use the initial_info parameter.

    * Optional ``functions`` lists ``type: function`` names (or objects with
      ``on_error`` / ``errors``) the model may call via OpenAI tools.
      Omit the field to keep the previous behaviour (no tools).
      ``functions: []`` exposes only ``type: function`` nodes with ``public: true``.
      A non-empty list exposes only the listed functions.
      ``on_error: exit`` leaves via the reserved ``function_error`` case.

    * ``on_tool_calls_exceeded``: ``continue`` (default) keeps the assistant
      in place with ``tool_choice=none`` after ``max_tool_calls`` so the
      model can still answer with text. ``exit`` also allows that closing
      turn; it leaves via the ``tool_calls_exceeded`` case only if the
      model then requests another tool.

    content:

    ```yaml
        - id: g1
          type: gpt_assistant
          name: "GPT Assistant"
          instructions: "Please select an option"
          model: "gpt-3.5-turbo"
          assistant_id: "123456"
          api_key: "123456"
          initial_info: "{{ route.context }}, {{ conversation.user_name }}"
          variable: opt
          functions:
            - get_customer
            - name: ask_document
              on_error: exit
              errors: [timeout]
          max_tool_calls: 5
          on_tool_calls_exceeded: exit
          validation: '{{ opt.isdigit() }}'
          validation_fail:
            message: "Please enter a valid option"
            attempts: 3
          group_messages_timeout: 10
          max_history_messages: 50
          inactivity_options:
            active: true
            chat_timeout: 20 #seconds
            warning_message: "Message"
            time_between_attempts: 10 #seconds
            attempts: 3
          cases:
            - id: true
              o_connection: m1
            - id: false
              o_connection: m2
            - id: default
              o_connection: m3
            - id: timeout
              o_connection: m4
            - id: attempt_exceeded
              o_connection: m5
            - id: function_error
              o_connection: m_generic_error
              variables:
                route.fn_error: "{{ node.function.error.message }}"
            - id: tool_calls_exceeded
              o_connection: m_too_many_calls
    ```
    """

    name: str = ib(default=None)
    instructions: str = ib(default=None)
    model: str = ib(default=None)
    assistant_id: str = ib(default=None)
    api_key: str = ib(factory=str)
    initial_info: str = ib(default=None)
    variable: str = ib(default=None)
    functions: list[Any] = ib(default=None)
    max_tool_calls: int = ib(default=None)
    on_tool_calls_exceeded: str = ib(default=None)
    validation: str = ib(default=None)
    validation_attempts: int = ib(default=None)
    inactivity_options: InactivityOptions = ib(default=None)
    middlewares: list = ib(default=None)
    group_messages_timeout: int = ib(default=None)
    max_history_messages: int = ib(default=None)
