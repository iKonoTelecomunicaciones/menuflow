from __future__ import annotations

from typing import Any

from attr import dataclass, ib
from mautrix.types import SerializableAttrs

from ..flow_object import FlowObject


@dataclass
class FunctionParam(SerializableAttrs):
    type: str = ib(default=None)
    description: str = ib(default=None)
    required: bool = ib(default=False)
    default: Any = ib(default=None)


@dataclass
class FunctionReturns(SerializableAttrs):
    type: str = ib(default=None)
    description: str = ib(default=None)
    value: Any = ib(default=None)


@dataclass
class Function(FlowObject):
    """
    ## Function

    Definition entry for a reusable function. At runtime the node checks that
    the active frame belongs to this function and jumps to ``o_connection``
    (the body). Argument validation happens in ``function_call`` before the
    frame is pushed. ``returns.value`` is used on implicit return (empty
    ``o_connection`` / ``finish`` inside the body).

    ``public`` (default ``false``) controls auto-discovery: a caller that
    requests every function (for example ``gpt_assistant`` with
    ``functions: []``) only receives functions marked ``public: true``.
    A function listed by name is still callable even when ``public`` is
    ``false``.

    content:

    ```
    - id: fn_get_customer
      type: function
      name: get_customer
      description: "Ask for customer data"
      public: true

      params:
        document:
          type: string
          description: "Customer identity document"
          required: true
        include_invoices:
          type: boolean
          description: "Include invoices"
          default: false

      returns:
        type: object
        description: "Customer data"
        value: null

      isolate: false
      o_connection: fn_http_customer
    ```

    A function without ``public: true`` is not auto-discovered:

    ```
    - id: fn_delete_account
      type: function
      name: delete_account
      description: "Must be listed explicitly by the caller"
      o_connection: fn_http_delete
    ```
    """

    name: str = ib(default=None)
    description: str = ib(default=None)
    params: dict[str, FunctionParam] = ib(factory=dict)
    returns: FunctionReturns = ib(default=None)
    isolate: bool = ib(default=False)
    public: bool = ib(default=False)
    o_connection: str = ib(default=None)
