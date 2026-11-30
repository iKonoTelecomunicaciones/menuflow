from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from mautrix.client import Client as MatrixClient
from mautrix.errors.request import MLimitExceeded
from mautrix.types import (
    EventType,
    Membership,
    MemberStateEventContent,
    MessageEvent,
    MessageType,
    RelationType,
    RoomID,
    StateEvent,
    StateUnsigned,
    StrippedStateEvent,
    UserID,
)

from .config import Config
from .db.room import Room as DBRoom
from .db.route import RouteState
from .flow_sync import FlowSync
from .function_recovery import FunctionRecovery
from .nodes import Base, FormInput, GPTAssistant, Input, InteractiveInput, Webhook
from .nodes.invite_user import InviteCase
from .repository.room_events import RoomEvents
from .room import Room
from .room_monitor import RoomMonitor
from .room_sync_primitives import PrimitiveType, RoomSyncPrimitives
from .user import User
from .utils import Util
from .utils.function_errors import FunctionFault
from .utils.types import ProtectedVars, QueueSignal, Scopes

if TYPE_CHECKING:
    from .flow import Flow, Node
    from .repository import FlowUtils


class MatrixHandler(MatrixClient):
    def __init__(
        self, config: Config, flow: Flow, flow_utils: FlowUtils | None = None, *args, **kwargs
    ) -> None:
        super().__init__(*args, **kwargs)
        self.config = config
        self.flow_utils = flow_utils
        self.util = Util(self.config)
        self.flow = flow
        self.LOCKED_ROOMS = set()
        self.LAST_JOIN_EVENT: dict[RoomID, StrippedStateEvent] = {}
        self.QUEUE_MESSAGE: dict[RoomID, asyncio.Queue] = {}
        self.flow_sync = FlowSync(config=self.config)
        self.MAX_NODE_ATTEMPTS = self.config.get("menuflow.max_node_attempts", 255)
        Base.init_cls(config=self.config, session=self.api.session)
        RoomMonitor.init_cls(api=self.api, domain=self.domain, config=self.config)

    def handle_sync(self, data: dict) -> list[asyncio.Task]:
        # This is a way to remove duplicate events from the sync
        try:
            rooms = data.get("rooms", {}).get("join", {})
            for room_id, room_data in rooms.items():
                last_join_evt = self.LAST_JOIN_EVENT.get(room_id, {})
                events = room_data.get("timeline", {}).get("events", [])
                for evt in events:
                    if (
                        evt.get("type", "") == "m.room.member"
                        and evt.get("state_key", "") == self.mxid
                        and evt.get("content", {}).get("membership") == "join"
                        and evt.get("origin_server_ts") > last_join_evt.get("origin_server_ts", 0)
                    ):
                        last_join_evt = self.LAST_JOIN_EVENT[room_id] = evt

                # Only the events that occur after the last join event are kept in the event list.
                if _last_join_ts := last_join_evt.get("origin_server_ts", 0):
                    filtered_events = [
                        evt for evt in events if evt.get("origin_server_ts") >= _last_join_ts
                    ]
                    room_data["timeline"]["events"] = filtered_events
        except Exception as e:
            self.log.critical(f"Error handling sync: {e}")

        return super().handle_sync(data)

    def unlock_room(self, room_id: RoomID, evt: StrippedStateEvent = None):
        self.log.debug(
            f"[{room_id}] Unlocking room for event ({evt.event_id if isinstance(evt, StrippedStateEvent) else 'unknown'})"
        )
        self.LOCKED_ROOMS.discard(room_id)

    def lock_room(self, room_id: RoomID, evt: StrippedStateEvent = None):
        self.log.debug(
            f"[{room_id}] Locking room for event ({evt.event_id if evt else 'unknown'})"
        )
        self.LOCKED_ROOMS.add(room_id)

    async def handle_member(self, evt: StrippedStateEvent) -> None:
        self.log.info(
            f"[{evt.room_id}] New membership ({evt.content.get('membership')}) "
            f"event ({evt.event_id}) received. Timestamp: {getattr(evt, 'timestamp', 0)}"
        )

        unsigned = evt.unsigned or StateUnsigned()
        prev_content = unsigned.prev_content or MemberStateEventContent()
        prev_membership = prev_content.membership if prev_content else None

        if evt.state_key == self.mxid and evt.content.membership == Membership.INVITE:
            await self.handle_invite(evt)
        elif evt.content.membership == Membership.JOIN and prev_membership != Membership.JOIN:
            await self.handle_join(evt)
        elif evt.content.membership == Membership.LEAVE:
            if evt.state_key == self.mxid:
                await self.handle_leave(evt)
            if prev_membership == Membership.INVITE:
                await self.handle_reject_invite(evt)

    def _check_leave_preconditions(self, evt: StateEvent, room_events: RoomEvents) -> str | None:
        ts = getattr(evt, "timestamp", 0)
        if room_events.is_join_stale(ts):
            join_id = getattr(room_events.last_join_event, "event_id", None)
            return f"older than last join event ({join_id})."
        if room_events.is_leave_stale(ts):
            leave_id = getattr(room_events.last_leave_event, "event_id", None)
            return f"older than last leave event ({leave_id})."
        return None

    async def handle_leave(self, evt: StrippedStateEvent) -> None:
        _event_id, _room_id = evt.event_id, evt.room_id
        room: Room = await Room.get_by_room_id(room_id=evt.room_id)

        if not room:
            self.log.warning(f"[{_room_id}] Room not found. Ignoring leave event")
            return

        room_events = RoomEvents.deserialize(room._events)
        room.room_events = room_events

        if reason := self._check_leave_preconditions(evt, room_events):
            self.log.warning(
                f"[{_room_id}] Ignoring {evt.content.get('membership')} event ({_event_id}) is {reason}"
            )
            return

        self.log.info(f"[{_room_id}] Leave event ({_event_id}) for bot ({evt.state_key}) accepted")

        await Util.cancel_task(task_name=room.room_id)

        room_events.leave = True
        room_events.join = False
        room_events.last_leave_event = evt

        if self.config.get("menuflow.clean_up_route_on_leave", True):
            await room.route.clean_up()

        room.events = room_events.serialize()
        await room.update_events()

        await self.enqueue_message(message=QueueSignal.LEAVE, room=room)

        room.scope.clear(Scopes.NODE)

        self.log.debug(f"[{evt.room_id}] Clearing {Scopes.MENU.value} scope")
        room.scope.clear(Scopes.MENU)
        await room.scope.update(Scopes.MENU)
        await room.route.update()

        self.QUEUE_MESSAGE.pop(_room_id, None)
        self.unlock_room(room_id=_room_id, evt=evt)

        await RoomMonitor.drop(_room_id)

        # If an invite user is in progress, notify that leave cleanup is complete
        key = (_room_id, PrimitiveType.LEAVE_DONE)
        leave_done = RoomSyncPrimitives.room_sync_primitives.get(key)
        if leave_done and not leave_done.is_set():
            self.log.info(
                f"[{_room_id}] Leave event ({_event_id}) complete and detected invite_user node running, "
                "sending LEAVE_DONE signal"
            )
            leave_done.set()

    async def handle_invite(self, evt: StrippedStateEvent):
        self.log.info(f"[{evt.room_id}] Handling invite event ({evt.event_id})")
        if self.util.ignore_user(mxid=evt.sender, origin="invite") or evt.sender == self.mxid:
            self.log.debug(f"[{evt.room_id}] This incoming invite event will be ignored")
            await self.leave_room(evt.room_id)
            return

        self.unlock_room(room_id=evt.room_id, evt=evt)
        await self.join_room(evt.room_id)

    async def handle_reject_invite(self, evt: StrippedStateEvent):
        self.log.info(f"[{evt.room_id}] Handling reject invite event {evt.event_id}")
        # state_key is the invitee who rejected; matches INVITE_ACK key (room_id, invitee)
        invite_ack = RoomSyncPrimitives.room_sync_primitives.get((evt.room_id, evt.state_key))
        if invite_ack and not invite_ack.done():
            self.log.info(
                f"[{evt.room_id}] Reject invite event ({evt.event_id}) detected invite_user node running, "
                "sending REJECT signal"
            )
            invite_ack.set_result(InviteCase.REJECT)

    def _has_pending_invite(self, room_id: RoomID) -> bool:
        """True if an invite handoff Future is waiting for result in this room."""
        return any(
            k[0] == room_id and isinstance(v, asyncio.Future) and not v.done()
            for k, v in RoomSyncPrimitives.room_sync_primitives.items()
        )

    async def load_all_room_constants(self):
        """This function loads room constants for joined rooms in a Matrix chat using Python.

        Returns
        -------
            If there are no joined rooms, the function will return nothing.
            If there are joined rooms, the function will execute the code block and return nothing.

        """

        joined_room = await self.get_joined_rooms()

        if not joined_room:
            return

        self.log.debug("Loading rooms constants ...")

        for joined_room in joined_room:
            await self.load_room_constants(room_id=joined_room)

    async def load_room_constants(self, room_id: RoomID, room: Room | None = None):
        """This function loads constants for a given room and sets variables if they do not exist.

        Parameters
        ----------
        room_id : RoomID
            The ID of the Matrix room that the constants are being loaded for.

        """
        _menu_str = Scopes.MENU.value
        _route_str = Scopes.ROUTE.value

        if not room:
            room: Room = await Room.get_by_room_id(room_id=room_id)
            if not room or not room.route:
                self.log.warning(
                    f"[{room_id}] Skipping room constants: room or route missing, "
                    f"or route owned by another bot"
                )
                return
            room.config = self.config
            room.matrix_client = self

            # TODO: Remove when the old variables have been fully migrated to the new scopes.
            route_vars = room.scope.get(_route_str)
            if conv_vars := route_vars.get("external"):
                self.log.error(
                    f"[{room.room_id}] Detected conversation variables in route.external. Migrating to Scope external."
                )
                await room.set_conversation_variables(conv_vars)

            for _var in self.config.get("menuflow.route_keep_vars", []):
                if (_val := route_vars.get(_var)) is not None and _var not in room.scope.get(
                    _menu_str
                ):
                    self.log.critical(
                        f"[{room.room_id}] migrating {_var} from {_route_str} to {_menu_str}"
                    )
                    await room.set_variable(
                        variable_id=f"{_menu_str}.{_var}", value=_val, bypass_protection=True
                    )
            # TODO: End of TODO

        await room.set_variable(
            ProtectedVars.CURRENT_BOT_MXID.value, value=self.mxid, bypass_protection=True
        )

        if not await room.get_variable(variable_id=ProtectedVars.CUSTOMER_ROOM_ID.value):
            await room.set_variable(
                ProtectedVars.CUSTOMER_ROOM_ID.value, room_id, bypass_protection=True
            )

        if not await room.get_variable(variable_id=ProtectedVars.BOT_MXID.value):
            await room.set_variable(
                variable_id=ProtectedVars.BOT_MXID.value, value=self.mxid, bypass_protection=True
            )

        if not await room.get_variable(variable_id=ProtectedVars.CUSTOMER_MXID.value):
            user_mxid: UserID | None = await room.customer_mxid
            await User.get_by_mxid(mxid=user_mxid)
            await room.set_variable(
                variable_id=ProtectedVars.CUSTOMER_MXID.value,
                value=user_mxid,
                bypass_protection=True,
            )

        if not await room.get_variable(variable_id=ProtectedVars.PUPPET_MXID.value):
            puppet_mxid: str = await room.get_puppet_mxid
            await room.set_variable(
                variable_id=ProtectedVars.PUPPET_MXID.value,
                value=puppet_mxid,
                bypass_protection=True,
            )

    async def update_room_events(self, room: Room, evt: StateEvent | MessageEvent | None = None):
        """This function updates the room events in the database.

        Parameters
        ----------
        room : Room
            The room object.
        evt : StateEvent | MessageEvent
            The event that triggered the update.
        """
        if evt is None:
            msg = "Updating room events in db from cache"
        elif evt.type == EventType.ROOM_MEMBER:
            room.room_events.last_join_event = evt
            msg = f"Updating join event ({evt.event_id}) in db from cache"
        elif evt.type == EventType.ROOM_MESSAGE:
            room.room_events.last_processed_message = evt
            msg = f"Updating message event ({evt.event_id}) in db from cache"
        else:
            self.log.warning(f"[{room.room_id}] Invalid event type: {evt.type.t}. Ignoring...")
            return

        room.events = room.room_events.serialize()
        await room.update_events()
        self.log.info(f"[{room.room_id}] {msg}")

    async def handle_join(self, evt: StateEvent):
        _event_id, _room_id, _user_id = evt.event_id, evt.room_id, evt.state_key
        membership_evt = evt.content.get("membership")
        base_msg = f"[{_room_id}] Join event ({_event_id}) from {_user_id}"
        ignore_msg = f"[{_room_id}] Ignoring {membership_evt} event ({_event_id})."
        invite_ack = RoomSyncPrimitives.room_sync_primitives.get((_room_id, _user_id))

        if evt.room_id in self.LOCKED_ROOMS and not invite_ack:
            self.log.warning(f"{ignore_msg} Menu is locked.")
            return

        if _user_id != self.mxid:
            if invite_ack and not invite_ack.done():
                invite_ts_tolerance = self.config.get("menuflow.invite_ts_tolerance", 5.0)
                invite_ts = getattr(invite_ack, "invite_created_at", None)
                evt_ts_s = getattr(evt, "timestamp", 0) / 1000
                if invite_ts and evt_ts_s < (invite_ts - invite_ts_tolerance):
                    self.log.warning(
                        f"{ignore_msg} Old event from invitee "
                        f"(evt={evt_ts_s:.1f}s < invite={invite_ts:.1f}s). Ignoring."
                    )
                    return
                self.log.info(f"{base_msg} detected invite_user node running, sending JOIN signal")
                invite_ack.set_result(InviteCase.JOIN)
                return

            self.log.warning(f"{ignore_msg} Not from the bot.")
            return

        room_events_db: dict = await DBRoom.get_events_by_room_id(room_id=evt.room_id)
        room_events = RoomEvents.deserialize(room_events_db)
        last_join_evt = room_events.last_join_event
        last_join_ts = room_events.last_join_ts

        if getattr(evt, "timestamp", 0) < last_join_ts:
            self.log.warning(
                f"{ignore_msg} Is older than last join event ({last_join_evt.event_id}) ({last_join_ts})"
            )
            return

        if not last_join_evt:
            self.log.warning(f"[{_room_id}] No last join event found in the database")
        elif last_join_evt and _event_id == last_join_evt.get("event_id"):
            self.log.warning(f"{ignore_msg} Already processed.")
            return

        key = (_room_id, PrimitiveType.INVITE_DONE)
        invite_done = RoomSyncPrimitives.room_sync_primitives.get(key)
        if invite_done and not invite_done.is_set():
            self.log.info(
                f"{base_msg} detected invite_user node running, waiting for leave event to complete for continuing"
            )
            _invite_timeout = self.config.get("menuflow.invite_done_timeout", 30.0)
            try:
                await asyncio.wait_for(invite_done.wait(), timeout=_invite_timeout)
            except asyncio.TimeoutError:
                self.log.warning(
                    f"{ignore_msg} because leave event did not complete within timeout ({_invite_timeout}s)"
                )
                return
            self.log.debug(f"{base_msg} invite finished successfully, JOIN continuing")
            # Leave may have updated shared room events; reload before continuing
            room_events = RoomEvents.deserialize(
                await DBRoom.get_events_by_room_id(room_id=evt.room_id)
            )

        async with RoomSyncPrimitives(
            room_id=_room_id, primitive=PrimitiveType.JOIN_READY
        ) as room_sync:
            self.log.info(f"[{_room_id}] Join event ({_event_id}) from {_user_id} accepted")

            room: Room = await Room.get_by_room_id(
                room_id=_room_id, bot_mxid=self.mxid, create=True
            )
            room.room_events = room_events
            room.config = self.config
            room.matrix_client = self

            # Clean up the actions
            await room.clean_up()

            # TODO: Remove this condition when detecting failure on scope menu.
            if _menu_content := room.scope.get(Scopes.MENU.value):
                self.log.critical(
                    f"[{_room_id}] Content has been detected in the menu scope. Cleaning... Old menu: {_menu_content}"
                )
                room.scope.clear(Scopes.MENU)
                await room.scope.update(Scopes.MENU)

            room.room_events.join = True
            await self.load_room_constants(room_id=evt.room_id, room=room)
            await self.update_room_events(room=room, evt=evt)

            # Signal the join event to the message handler
            room_sync.set()

        await self.algorithm(room=room, state_event=evt)

    async def handle_message(self, message: MessageEvent) -> None:
        _event_id, _room_id = message.event_id, message.room_id
        base = f"[{_room_id}] Incoming message ({_event_id}) from {message.sender}"

        if self.log.getEffectiveLevel() <= logging.DEBUG:
            self.log.debug(f"{base}. Content: {repr(message.content.body)}")
        else:
            self.log.info(base)

        if self.config["menuflow.bot_war.is_enabled"]:
            if await RoomMonitor.is_a_bot(room_id=_room_id):
                self.log.debug(
                    f"[{_room_id}] The incoming message ({_event_id}) is a bot, ignoring messages..."
                )
                return

            room_monitor = RoomMonitor(room_id=_room_id)
            if await room_monitor.ignore_room():
                self.log.debug(
                    f"[{_room_id}] The incoming message ({_event_id}) is ignored due to bot war"
                )
                return

        # Message edits are ignored
        if (
            message.content._relates_to
            and message.content._relates_to.rel_type
            and message.content._relates_to.rel_type == RelationType.REPLACE
        ):
            return

        # Ignore bot messages
        if (
            self.util.ignore_user(mxid=message.sender, origin="message")
            or message.sender == self.mxid
            or message.content.msgtype == MessageType.NOTICE
        ):
            self.log.warning(
                f"[{_room_id}] The incoming message ({_event_id}) "
                f"from {message.sender} will be ignored by the bot"
            )
            return

        room: Room = await Room.get_by_room_id(room_id=_room_id)
        if not room or not room.route:
            self.log.warning(f"[{_room_id}] Room or route missing. Ignoring message ({_event_id})")
            return

        room.room_events = RoomEvents.deserialize(room._events)
        last_message_evt = room.room_events.last_processed_message

        last_message_time = datetime.fromtimestamp(room.room_events.last_message_ts / 1000)
        current_message_time = datetime.fromtimestamp(message.timestamp / 1000)

        if not last_message_evt:
            self.log.warning(f"[{_room_id}] No last processed message found in the database")

        if self.config["menuflow.bot_war.is_enabled"]:
            # Increment the message counter to detect bot war
            room_monitor.register_message()

        if last_message_time > current_message_time:
            self.log.warning(
                f"[{_room_id}] Ignoring message ({_event_id}) "
                f"because it's older than the last processed message ({last_message_evt.event_id}) "
                f"({last_message_time})"
            )
            return

        if (
            last_message_time
            and (current_message_time - last_message_time).seconds
            < self.config["menuflow.message_rate_limit"]
            and not self.flow.get_node_by_id(node_id=room.route.node_id).get("type")
            == "gpt_assistant"
        ):
            self.log.warning(f"[{_room_id}] Message ({_event_id}) ignored due to rate limit")
            return

        # Ignore messages while an invite handoff is waiting for result
        if self._has_pending_invite(_room_id):
            self.log.warning(f"{base} because detected invite_user node running, ignoring message")
            return

        if not room.room_events.join:
            timeout = self.config["menuflow.join_wait_timeout"]

            async with RoomSyncPrimitives(
                room_id=_room_id, primitive=PrimitiveType.JOIN_READY
            ) as room_sync:
                try:
                    self.log.info(
                        f"[{_room_id}] The message ({_event_id}) is waiting for JOIN event ({timeout}s)"
                    )
                    await asyncio.wait_for(room_sync.wait(), timeout=timeout)
                    self.log.info(
                        f"[{_room_id}] The message ({_event_id}) JOIN event detected, proceeding"
                    )
                except asyncio.TimeoutError:
                    self.log.warning(
                        f"[{_room_id}] The message ({_event_id}) Timeout waiting for JOIN event, "
                        "proceeding anyway"
                    )

                    room.room_events.join = True
                    await self.update_room_events(room=room)
        room.config = self.config = self.config
        room.matrix_client = self
        queue = None

        if self.config["menuflow.enqueue_messages"] or room.route.state == RouteState.INPUT:
            queue = await self.enqueue_message(message=message, room=room)

        # TODO: Review this logic
        if not queue:
            await self.algorithm(room=room, evt=message)

    async def enqueue_message(
        self, message: MessageEvent | QueueSignal, room: Room
    ) -> asyncio.Queue | None:
        """Enqueues a message associated with a room and updates the room events.

        Parameters
        ----------
        message : MessageEvent
            The message event object.
        room : Room
            The room object.

        Returns
        -------
        queue : asyncio.Queue | None
            The queue object if it exists, otherwise None.
        """
        queue = self.QUEUE_MESSAGE.get(room.room_id)

        if queue is None:
            self.log.warning(f"[{room.room_id}] Doesn't have a message queue")
            return None

        queue.put_nowait(message)
        if isinstance(message, MessageEvent):
            self.log.info(f"[{room.room_id}] Message ({message.event_id}) enqueued")
            await self.update_room_events(room=room, evt=message)

        return queue

    def deliver_webhook_event(self, room_id: RoomID, event: dict) -> bool:
        """Enqueue a webhook payload for a room whose algorithm is already waiting.

        Returns
        -------
        bool
            True when the payload was handed to the room queue.
        """
        if room_id not in self.LOCKED_ROOMS:
            return False

        try:
            self.QUEUE_MESSAGE.setdefault(room_id, asyncio.Queue()).put_nowait(event)
        except Exception as e:
            self.log.error(f"[{room_id}] Error enqueuing webhook event: {e}")
            return False

        self.log.debug(f"[{room_id}] Webhook event enqueued")
        return True

    async def get_input_response(self, room: Room, node: Node) -> list[MessageEvent] | None:
        """Waits for the next message(s) from the room, applying inactivity and grouping settings.

        Parameters
        ----------
        room : Room
            The room object.
        node : Node
            The node object.

        Returns
        -------
        message_list : list[MessageEvent] | None
            The list of message events or None if the timeout is reached.
        """
        room_id = room.room_id
        msg: MessageEvent | QueueSignal | None = None
        queue = self.QUEUE_MESSAGE.setdefault(room_id, asyncio.Queue())

        inactivity = getattr(node, "inactivity_options", {})
        is_active = inactivity.get("active", False)
        chat_timeout = inactivity.get("chat_timeout", 0)

        if not chat_timeout and not inactivity.get("attempts", 0):
            self.log.warning(
                f"[{room.room_id}] chat_timeout and attempts are not set. Inactivity options skipping..."
            )
            return

        use_inactivity = is_active and not (isinstance(node, Webhook) and chat_timeout <= 0)

        if use_inactivity:
            self.log.info(f"[{room_id}] Waiting for messages...")
            msg = await self.process_inactivity_options(
                room=room, inactivity=inactivity, queue=queue
            )

            if not isinstance(node, Webhook):
                room.set_node_var(inactivity={})
            await room.route.update()
        else:
            self.log.info(f"[{room_id}] Inactivity options not detected")

        return msg

    async def algorithm(
        self,
        room: Room,
        evt: MessageEvent | None = None,
        run_input_node: bool = True,
        state_event: StateEvent | None = None,
    ) -> None:
        """The algorithm function is the main function that runs the flow.
        It takes a room and an event as parameters

        Parameters
        ----------
        room : Room
            The room object.
        evt : MessageEvent | None
            The event that triggered the algorithm.
        run_input_node : bool, optional
            If True (default), the current input-like node is executed.
            If False, the execution of the input node is skipped only on the
            first iteration of this call (used when resuming from
            `create_inactivity_tasks` so the same message is not processed
            again); from the next iteration onward the flag is treated as True.

        """
        if room.room_id in self.LOCKED_ROOMS:
            _event_id = getattr(evt, "event_id", "unknown")
            self.log.warning(
                f"[{room.room_id}] Algorithm already running skipping event ({_event_id})."
            )
            return

        self.lock_room(room_id=room.room_id, evt=evt)

        if evt and run_input_node:
            await self.update_room_events(room=room, evt=evt)

        await self.flow_sync.check_active_tag(
            room_id=room.room_id, mxid=self.mxid, loaded_metadata=self.flow.data.loaded_metadata
        )

        node_run_result = None

        while (
            (node := self.flow.node(room=room))
            and room.route.state != RouteState.END
            and not room.room_events.leave
            and room.reentry_node_attempts <= self.MAX_NODE_ATTEMPTS
        ):
            if self.log.isEnabledFor(logging.DEBUG):
                trigger_evt = evt if evt is not None else state_event
                event_id, sender, timestamp, event_type = self._get_event_info(evt=trigger_evt)

                self.log.debug(
                    f"[{room.room_id}] Executing node: [{node.id}]. State: ({room.route.state}). "
                    f"Triggered by: ({event_id}). Sender: ({sender}). Timestamp: ({timestamp}). "
                    f"Type evt: ({event_type}). "
                )

            try:
                if type(node) in (Input, InteractiveInput, FormInput, GPTAssistant, Webhook):
                    if run_input_node:
                        await node.run(evt)
                        node.reentry_counter(room=room, executed_node_id=node.id)
                    run_input_node = True  # one-time reset to True
                    if room.route.state == RouteState.INPUT:
                        evt = await self.get_input_response(room=room, node=node)
                        _msg = "Message received in algorithm"

                        if not evt or evt is QueueSignal.CANCELLED:
                            self.log.info(
                                f"[{room.room_id}] Stopping the flow until a new message arrives"
                            )
                            break

                        if evt is QueueSignal.LEAVE:
                            _msg = "Leave detected in algorithm."
                        elif evt is QueueSignal.TIMEOUT:
                            _msg = "Timeout detected in algorithm."
                        elif isinstance(node, GPTAssistant):
                            if timeout := getattr(node, "group_messages_timeout", 0):
                                # TODO: Review this logic when all input nodes can receive a list of messages.
                                grouped_messages = await self.group_message(
                                    room=room, timeout=timeout
                                )
                                _msg = f"{len(grouped_messages)} message(s) received in algorithm"
                                evt = [evt, *grouped_messages]
                            else:
                                evt = [evt]

                        self.log.info(f"[{room.room_id}] {_msg}")
                else:
                    node_run_result = await node.run()
                    if node_run_result is RouteState.INVITE:
                        break
                    node.reentry_counter(room=room, executed_node_id=node.id)
            except MLimitExceeded as e:
                self.log.error(
                    f"[{room.room_id}] MLimitExceeded exception has occurred in the pipeline [{node.id}]: {e}\n"
                    f"please check your flow configuration to prevent this."
                )
                break
            except Exception as e:
                if isinstance(e, FunctionFault):
                    self.log.warning(
                        f"[{room.room_id}] Function fault in algorithm: {e.code}: {e.message}"
                    )
                else:
                    self.log.exception(
                        f"[{room.room_id}] Exception has occurred in the algorithm: \n{e}"
                    )
                try:
                    recovered = await FunctionRecovery.recover(room=room, node=node, error=e)
                    if recovered:
                        self.log.info(
                            f"[{room.room_id}] Function recovery successful, continuing..."
                        )
                        continue
                except Exception:
                    self.log.exception(f"[{room.room_id}] Function recovery failed")

                room.route.state = RouteState.ERROR
                break

        if node_run_result != RouteState.INVITE:
            await self.handle_algorithm_completion(room=room, node=node, evt=evt)

    async def handle_algorithm_completion(
        self, room: Room, node: Node = None, evt: MessageEvent | None = None
    ) -> None:
        attempts_exceeded = room.reentry_node_attempts > self.MAX_NODE_ATTEMPTS
        if (
            room.route.state in (RouteState.ERROR, RouteState.END)
            or node is None
            or room.room_events.leave
            or attempts_exceeded
        ):
            if node is None:
                msg = "Does not have a valid node"
            elif room.route.state == RouteState.ERROR:
                msg = f"Has encountered an error in node {node.id}"
            elif room.route.state == RouteState.END:
                msg = "Has terminated the flow"
            elif room.room_events.leave:
                msg = "Interrupted by leave event"
            elif attempts_exceeded:
                msg = "Maximum recursion depth exceeded in comparison"

            self.log.info(f"[{room.room_id}] {msg}. Updating to start")
            room.route.fn_stack.clear()
            await room.update_menu(node_id="start")

        self.QUEUE_MESSAGE.pop(room.room_id, None)
        self.unlock_room(room_id=room.room_id, evt=evt)

    async def create_inactivity_tasks(self) -> None:
        """This function creates tasks for rooms that are in the input state
        and in an inactive state after the last system reboot or flow save."""

        inactivity_rooms: list[DBRoom] = await DBRoom.get_node_var_by_state(
            state=RouteState.INPUT.value, variable_name="inactivity", menuflow_bot_mxid=self.mxid
        )

        recreate_rooms = []
        for inactivity_room in inactivity_rooms:
            room: Room = await Room.get_by_room_id(room_id=inactivity_room.get("room_id"))
            if not room or not room.route:
                self.log.warning(
                    f"[{inactivity_room.get('room_id')}] Skipping inactivity task: room or route missing"
                )
                continue

            room.room_events = RoomEvents.deserialize(room._events)

            task_name = room.room_id
            if room and not Util.get_tasks_by_name(task_name):
                self.log.warning(f"[{room.room_id}] Reloading inactivity options")

                if room.matrix_client is None:
                    room.matrix_client = self

                task = asyncio.create_task(
                    self.algorithm(
                        room=room,
                        evt=room.room_events.last_processed_message,
                        run_input_node=False,
                    ),
                    name=task_name,
                )
                task.bot_mxid = self.mxid
                task.created_at = datetime.now(timezone.utc).timestamp()
                recreate_rooms.append(room.room_id)

                task.add_done_callback(
                    lambda _task, _room=room: self._on_inactivity_done(_task, _room)
                )  # _task is required because add_done_callback always passes the completed task as the first argument.

        if recreate_rooms:
            self.log.info(
                f"[{len(recreate_rooms)} rooms] inactivity_option tasks that were in progress "
                f"have been recreated in {self.mxid} {recreate_rooms=}"
            )

    async def process_inactivity_options(
        self, room: Room, inactivity: dict, queue: asyncio.Queue
    ) -> MessageEvent | QueueSignal:
        """Execute the node's idle policy until the timeout is reached,
        the maximum number of attempts is reached, or a new event enters the queue.

        Parameters
        ----------
        room : Room
            The room object.
        inactivity : dict
            The inactivity options.
        queue : asyncio.Queue
            The queue object.

        Returns
        -------
        MessageEvent | QueueSignal
            The message event object or QueueSignal object.
        """
        self.log.info(f"[{room.room_id}] Processing inactivity options...")

        chat_timeout = inactivity.get("chat_timeout", 0)
        attempts = inactivity.get("attempts", 0)
        warning_message = inactivity.get("warning_message", "")
        time_between_attempts = inactivity.get("time_between_attempts", 0)

        inactivity_db: dict = room.scope.get(Scopes.NODE).setdefault("inactivity", {})
        for key in ("attempt", "start_ttl", "attempt_ttl"):
            inactivity_db.setdefault(key, 0)

        if inactivity_db["attempt"] == 0:
            now = datetime.now().timestamp()
            if inactivity_db.get("start_ttl") == 0:
                inactivity_db["start_ttl"] = now + chat_timeout
                room.set_node_var(inactivity=inactivity_db)
                await room.scope.update(Scopes.NODE)

            start_sleep = inactivity_db["start_ttl"] - now
            if start_sleep > 0:
                self.log.info(
                    f"[{room.room_id}] Start chat timeout, sleeping {start_sleep} seconds"
                )

                msg = await self.wait_for_queue_item(queue=queue, timeout=start_sleep)
                if msg is not QueueSignal.TIMEOUT:
                    return msg

        while True:
            if (
                _inactivity := getattr(self.flow.node(room=room), "inactivity_options", {})
            ) != inactivity:
                self.log.warning(
                    f"[{room.room_id}] Inactivity options changed, updating new options {_inactivity}..."
                )
                inactivity = _inactivity
                attempts = inactivity.get("attempts", 0)
                time_between_attempts = inactivity.get("time_between_attempts", 0)
                warning_message = inactivity.get("warning_message", "")

                if not inactivity.get("active", False):
                    self.log.info(
                        f"[{room.room_id}] Inactivity options changed and are not active. "
                        f"Breaking out of the loop"
                    )
                    return QueueSignal.CANCELLED

            attempt = inactivity_db["attempt"]
            attempt_ttl = inactivity_db.get("attempt_ttl")
            now = datetime.now().timestamp()

            if (attempt == attempts and attempt_ttl - now < 0) or attempt > attempts:
                break

            if attempt_ttl - now < 0:
                inactivity_db["attempt_ttl"] = now + time_between_attempts
                inactivity_db["attempt"] += 1
                room.set_node_var(inactivity=inactivity_db)
                await room.scope.update(Scopes.NODE)

                if warning_message:
                    await room.matrix_client.send_text(room_id=room.room_id, text=warning_message)

            attempt_sleep = inactivity_db["attempt_ttl"] - now
            if attempt_sleep > 0:
                self.log.info(
                    f"[{room.room_id}] Inactivity Attempts {inactivity_db['attempt']} of "
                    f"{attempts} sleeping ({attempt_sleep} seconds)"
                )

                msg = await self.wait_for_queue_item(queue=queue, timeout=attempt_sleep)
                if msg is not QueueSignal.TIMEOUT:
                    return msg

        self.log.warning(f"[{room.room_id}] INACTIVITY TRIES COMPLETED...")
        room.route.state = RouteState.TIMEOUT

        return QueueSignal.TIMEOUT

    async def wait_for_queue_item(self, queue: asyncio.Queue, timeout: int):
        """Wait for the next item in the queue until the time limit expires.

        Parameters
        ----------
        queue : asyncio.Queue
            The asynchronous queue from which the message is retrieved (consumed with `queue.get()`).
        timeout : int
            The maximum waiting time in seconds.

        Returns:
            The message retrieved from the queue if it arrives before the `timeout`; otherwise, `None`.
        """
        try:
            return await asyncio.wait_for(queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return QueueSignal.TIMEOUT

    def _on_inactivity_done(self, task: asyncio.Task, room: Room) -> None:
        """Callback function for the inactivity task.
        It is used to handle the cancellation of the inactivity task.

        Parameters
        ----------
        task : asyncio.Task
            The task object.
        room : Room
            The room object.
        """
        if task.cancelled():
            self.log.warning(f"[{room.room_id}] Inactivity task was cancelled")
            return

    async def group_message(self, room: Room, timeout: int) -> list[MessageEvent]:
        """Group messages until the timeout is reached or the queue is empty.

        Parameters
        ----------
        room : Room
            The room object.
        timeout : int
            The timeout in seconds.
        """
        message_list: list[MessageEvent] = []
        queue = self.QUEUE_MESSAGE.get(room.room_id)
        self.log.info(f"[{room.room_id}] Grouping messages enabled. Waiting ({timeout} seconds)")

        while (
            msg := await self.wait_for_queue_item(queue=queue, timeout=timeout)
        ) is not QueueSignal.TIMEOUT:
            self.log.info(
                f"[{room.room_id}] Message received, waiting ({timeout} seconds) for next message..."
            )
            message_list.append(msg)

        self.log.info(f"[{room.room_id}] Grouping messages completed.")
        return message_list

    def _get_event_info(self, evt: MessageEvent | StateEvent | None) -> tuple[str, str, str, type]:
        if isinstance(evt, MessageEvent) or isinstance(evt, StateEvent):
            return (
                getattr(evt, "event_id", "unknown"),
                getattr(
                    evt, "sender" if isinstance(evt, MessageEvent) else "state_key", "unknown"
                ),
                getattr(evt, "timestamp", "unknown"),
                type(evt),
            )
        else:
            return "unknown", "unknown", "unknown", "unknown"
