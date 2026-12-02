"""WebSocket client for the HomeWizard Energy v2 API."""

from __future__ import annotations

import asyncio
import inspect
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from aiohttp import (
    ClientError,
    ClientSession,
    ClientWebSocketResponse,
    TCPConnector,
    WSMsgType,
    WSServerHandshakeError,
)

from ..const import LOGGER
from ..errors import (
    HomeWizardEnergyException,
    RequestError,
    ResponseError,
    UnauthorizedError,
    UnsupportedError,
    WebSocketDisconnectedError,
)
from ..models import Batteries, Device, Measurement, System

if TYPE_CHECKING:
    from . import HomeWizardEnergyV2

# Time in seconds without any message from the device, after which a ping is
# sent. The connection is considered lost when the device does not answer
# within half this time. Devices need up to 10 seconds to answer, and a
# measurement can take 10 seconds to arrive, so do not make this shorter.
HEARTBEAT_INTERVAL = 20

# Longest time in seconds to wait between two attempts to reconnect
MAX_RECONNECT_BACKOFF = 30

# Errors that do not go away by connecting again
PERMANENT_ERRORS = (UnauthorizedError, UnsupportedError)

ERROR_UNAUTHORIZED = "user:unauthorized"


class WebSocketTopic(StrEnum):
    """Topics that can be subscribed to or requested."""

    ALL = "*"
    DEVICE = "device"
    USER = "user"
    MEASUREMENT = "measurement"
    SYSTEM = "system"
    BATTERIES = "batteries"


@dataclass(frozen=True)
class HomeWizardEnergyWebSocketEvent:
    """Message received from the device.

    This class is used as-is for messages that have no model, such as `user`,
    and for messages that could not be decoded. In that case `data` is the same
    as the `data` field of the raw message. Known topics use a subclass, where
    `data` is always the model.
    """

    type: str
    data: Any
    raw: dict[str, Any]


@dataclass(frozen=True)
class DeviceEvent(HomeWizardEnergyWebSocketEvent):
    """Update for the `device` topic."""

    data: Device


@dataclass(frozen=True)
class MeasurementEvent(HomeWizardEnergyWebSocketEvent):
    """Update for the `measurement` topic."""

    data: Measurement


@dataclass(frozen=True)
class SystemEvent(HomeWizardEnergyWebSocketEvent):
    """Update for the `system` topic."""

    data: System


@dataclass(frozen=True)
class BatteriesEvent(HomeWizardEnergyWebSocketEvent):
    """Update for the `batteries` topic."""

    data: Batteries


@dataclass(frozen=True)
class ErrorEvent(HomeWizardEnergyWebSocketEvent):
    """Error sent by the device in response to a command.

    The device does not tell which command caused the error, and the
    connection stays open.
    """

    data: str

    @property
    def message(self) -> str:
        """Return the error, such as `request:unknown-subscription`."""
        return self.data


# Called for each message of a topic. May be a coroutine function.
WebSocketCallback = Callable[[HomeWizardEnergyWebSocketEvent], Awaitable[None] | None]

_EVENTS: dict[str, tuple[type[HomeWizardEnergyWebSocketEvent], type]] = {
    WebSocketTopic.DEVICE: (DeviceEvent, Device),
    WebSocketTopic.MEASUREMENT: (MeasurementEvent, Measurement),
    WebSocketTopic.SYSTEM: (SystemEvent, System),
    WebSocketTopic.BATTERIES: (BatteriesEvent, Batteries),
}


def _error_message(message: dict[str, Any]) -> str:
    """Return the error description of an `error` message."""
    data = message.get("data")
    if isinstance(data, dict):
        return str(data.get("message", "Unknown error"))
    return "Unknown error"


def _to_event(raw: dict[str, Any]) -> HomeWizardEnergyWebSocketEvent:
    """Convert a raw message to an event."""
    event_type = str(raw.get("type", ""))
    data = raw.get("data")

    if event_type == "error":
        return ErrorEvent(type=event_type, data=_error_message(raw), raw=raw)

    if event_type in _EVENTS and isinstance(data, dict):
        event_cls, model_cls = _EVENTS[event_type]
        try:
            return event_cls(type=event_type, data=model_cls.from_dict(data), raw=raw)
        except Exception:  # pylint: disable=broad-exception-caught
            LOGGER.warning(
                "Failed to decode WebSocket message of type '%s'", event_type
            )

    return HomeWizardEnergyWebSocketEvent(type=event_type, data=data, raw=raw)


class HomeWizardEnergyWebSocket:
    """Receive real-time updates from a HomeWizard Energy device.

    Get this object with `HomeWizardEnergyV2.websocket`.

    Messages can be received in two ways. Either pass a callback to
    `subscribe()`, or iterate over `events()` or `events_typed()`. Use one of
    the two. Using both at the same time raises a `RuntimeError`.
    """

    def __init__(self, api: HomeWizardEnergyV2) -> None:
        """Create the WebSocket client.

        Args:
            api: API client of the device. Host, token, identifier and timeout
                are taken from this client. A client session that was passed to
                the API client is used for the WebSocket as well.
        """
        self._api = api

        self._session: ClientSession | None = None
        self._ws: ClientWebSocketResponse | None = None
        self._subscriptions: set[str] = set()
        self._callbacks: list[tuple[str, WebSocketCallback]] = []
        self._connection_callbacks: list[Callable[[bool], None]] = []
        self._listener: asyncio.Task[None] | None = None
        self._error_callbacks: list[Callable[[Exception], None]] = []
        self._receiving = False
        self._reported_connected = False

        self._lock = asyncio.Lock()
        self._closed = asyncio.Event()

    @property
    def connected(self) -> bool:
        """Return True when the WebSocket is connected and authorized."""
        return self._ws is not None and not self._ws.closed

    def on_error(self, callback: Callable[[Exception], None]) -> Callable[[], None]:
        """Get informed when receiving for the callbacks stops because of an error.

        Only used when a callback was passed to `subscribe()`. A lost
        connection is restored and is not reported here, so this is an error
        that does not go away by connecting again, such as an
        `UnauthorizedError` for a rejected token. No callbacks are called
        anymore until `connect()` or `subscribe()` is called again.

        Args:
            callback: Called with the error.

        Returns:
            Function that removes the callback.
        """
        self._error_callbacks.append(callback)

        def remove() -> None:
            with suppress(ValueError):
                self._error_callbacks.remove(callback)

        return remove

    def on_connection_change(
        self, callback: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Follow the connection state.

        Args:
            callback: Called with `True` when the WebSocket is connected and
                authorized, and with `False` when the connection is lost or
                closed.

        Returns:
            Function that removes the callback.
        """
        self._connection_callbacks.append(callback)

        def remove() -> None:
            with suppress(ValueError):
                self._connection_callbacks.remove(callback)

        return remove

    async def connect(self) -> None:
        """Connect, authorize and subscribe to the topics subscribed to earlier.

        Does nothing when already connected. Starts calling the callbacks that
        were passed to `subscribe()`.

        Raises:
            UnauthorizedError: No token is set, or the device rejected it.
            UnsupportedError: The device has no WebSocket, see
                `Device.supports_websocket()`.
            WebSocketDisconnectedError: The device could not be reached.
            RequestError: The device did not follow the expected flow.
        """
        async with self._lock:
            self._closed.clear()
            await self._connect()
        self._start_listener()

    async def close(self) -> None:
        """Close the WebSocket.

        This also ends `events()` and `events_typed()`, and no callbacks are
        called anymore. A callback that is still running is cancelled.
        Subscriptions and callbacks are kept, and are used again after
        `connect()`.
        """
        # Ends waiting for a reconnect right away
        self._closed.set()
        async with self._lock:
            # Again, as `connect()` may have run while waiting for the lock
            self._closed.set()
            await self._disconnect(self._ws)
            await self._close_session()

            # A callback may close the WebSocket, and can't wait for itself.
            # It ends by itself, as nothing is received anymore.
            listener = self._listener
            if listener is not None and listener is not asyncio.current_task():
                # Cancel, so that this can't wait forever. This is done while
                # holding the lock, so that `connect()` can't start receiving
                # again before the previous task is gone.
                self._listener = None
                listener.cancel()
                await asyncio.wait([listener])

    async def send(self, message_type: str, data: Any = None) -> None:
        """Send a message to the device. Connects first when needed."""
        await self.connect()
        await self._send(self._ws, message_type, data)

    async def subscribe(
        self, topic: str | WebSocketTopic, callback: WebSocketCallback | None = None
    ) -> Callable[[], None]:
        """Subscribe to a topic. Connects first when needed.

        The subscription is restored after a reconnect.

        Args:
            topic: Topic to subscribe to.
            callback: Called with the event for each message of this topic, or
                for all messages when the topic is `WebSocketTopic.ALL`. May be
                a coroutine function. With a callback, messages are received in
                the background and the connection is restored when it is lost,
                so there is no need to iterate over `events()`.

        Returns:
            Function that removes the callback. The device stays subscribed
            until `unsubscribe()` is called.

        Raises:
            RuntimeError: A callback is passed while `events()`,
                `events_typed()` or `receive()` is waiting for a message.
        """
        topic = str(topic)
        if callback is not None and self._receiving and not self._listening:
            raise RuntimeError(
                "Can't use a callback while iterating over the messages of the "
                "WebSocket, use one of the two"
            )
        entry = (topic, callback) if callback is not None else None
        if entry is not None:
            self._callbacks.append(entry)

        def remove() -> None:
            with suppress(ValueError):
                self._callbacks.remove(entry)

        try:
            self._subscriptions.add(topic)
            # While holding the lock, so that a connection that is being made
            # in the background is not missed. That connection may not know
            # this topic yet.
            async with self._lock:
                self._closed.clear()
                if self.connected:
                    await self._send(self._ws, "subscribe", topic)
                else:
                    # Connecting subscribes to all topics
                    await self._connect()
        except BaseException:
            remove()
            raise

        self._start_listener()
        return remove

    async def unsubscribe(self, topic: str | WebSocketTopic) -> None:
        """Unsubscribe from a topic, and remove its callbacks."""
        topic = str(topic)
        self._subscriptions.discard(topic)
        self._callbacks = [entry for entry in self._callbacks if entry[0] != topic]
        # While holding the lock, see `subscribe()`
        async with self._lock:
            if self.connected:
                await self._send(self._ws, "unsubscribe", topic)

    async def request(self, topic: str | WebSocketTopic) -> None:
        """Ask the device to send the latest data of a topic once."""
        await self.send(str(topic))

    async def identify(self) -> None:
        """Let the status light of the device blink for a few seconds."""
        await self.send("identify")

    async def receive(self) -> dict[str, Any]:
        """Wait for the next message and return it as received.

        Raises:
            WebSocketDisconnectedError: Not connected, or the connection was lost.
            ResponseError: The message is not a JSON object.
        """
        ws = self._ws
        try:
            return await self._next(ws)
        except WebSocketDisconnectedError:
            await self._disconnect(ws)
            raise

    async def receive_typed(self) -> HomeWizardEnergyWebSocketEvent:
        """Wait for the next message and return it as an event."""
        return _to_event(await self.receive())

    async def events(self, reconnect: bool = False) -> AsyncIterator[dict[str, Any]]:
        """Yield messages as received, until `close()` is called.

        Connects first when needed. Errors sent by the device are yielded as a
        message with type `error`.

        Args:
            reconnect: Connect and subscribe again when the connection is lost
                or connecting fails, instead of raising the error. Errors that
                do not go away by trying again are always raised:
                `UnauthorizedError` for a rejected token, and
                `UnsupportedError` for a device without WebSocket.
        """
        retry = 0
        while not self._closed.is_set():
            ws = self._ws
            try:
                if ws is None or ws.closed:
                    ws = await self._connect_unless_closed()
                    if ws is None:
                        return
                try:
                    message = await self._next(ws)
                except ResponseError as ex:
                    LOGGER.warning("Ignoring WebSocket message: %s", ex)
                    continue
            except HomeWizardEnergyException as ex:
                await self._disconnect(ws)
                if self._closed.is_set():
                    return
                if not reconnect or isinstance(ex, PERMANENT_ERRORS):
                    raise

                retry += 1
                delay = min(2**retry, MAX_RECONNECT_BACKOFF)
                delay *= random.uniform(0.8, 1.0)  # nosec B311
                LOGGER.debug(
                    "WebSocket of %s disconnected (%s), reconnecting in %.1f seconds",
                    self._api.host,
                    ex,
                    delay,
                )
                # Stop waiting as soon as the WebSocket gets closed
                with suppress(TimeoutError):
                    async with asyncio.timeout(delay):
                        await self._closed.wait()
                continue

            retry = 0
            yield message

    async def events_typed(
        self, reconnect: bool = False
    ) -> AsyncIterator[HomeWizardEnergyWebSocketEvent]:
        """Yield messages as events, until `close()` is called.

        Known topics are yielded as `DeviceEvent`, `MeasurementEvent`,
        `SystemEvent` or `BatteriesEvent`, and errors as `ErrorEvent`. See
        `events()` for the other behavior.
        """
        async for message in self.events(reconnect=reconnect):
            yield _to_event(message)

    @property
    def _listening(self) -> bool:
        """Return True when messages are received in the background."""
        return self._listener is not None and not self._listener.done()

    def _start_listener(self) -> None:
        """Receive messages in the background, when there are callbacks."""
        if self._callbacks and not self._listening and not self._receiving:
            self._listener = asyncio.create_task(self._listen())

    async def _listen(self) -> None:
        """Receive messages and pass them to the callbacks."""
        try:
            async for event in self.events_typed(reconnect=True):
                if isinstance(event, ErrorEvent):
                    LOGGER.warning(
                        "WebSocket of %s reported an error: %s",
                        self._api.host,
                        event.message,
                    )
                await self._dispatch(event)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # Not an error that goes away by connecting again
            LOGGER.error("WebSocket of %s stopped: %s", self._api.host, ex)
            for callback in list(self._error_callbacks):
                try:
                    callback(ex)
                except Exception:  # pylint: disable=broad-exception-caught
                    LOGGER.exception("Error in WebSocket error callback")

    async def _next(self, ws: ClientWebSocketResponse | None) -> dict[str, Any]:
        """Receive a message, as the only one that is receiving."""
        if self._listening and asyncio.current_task() is not self._listener:
            raise RuntimeError(
                "Messages of the WebSocket are passed to the callbacks, so they "
                "can't be received in another way at the same time"
            )
        if self._receiving:
            raise RuntimeError("Already waiting for a message of the WebSocket")

        self._receiving = True
        try:
            return await self._receive(ws)
        finally:
            self._receiving = False

    async def _dispatch(self, event: HomeWizardEnergyWebSocketEvent) -> None:
        """Pass an event to the callbacks of its topic."""
        for topic, callback in list(self._callbacks):
            if topic not in (event.type, WebSocketTopic.ALL):
                continue
            try:
                result = callback(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # pylint: disable=broad-exception-caught
                LOGGER.exception("Error in WebSocket callback for '%s'", topic)

    async def _connect_unless_closed(self) -> ClientWebSocketResponse | None:
        """Connect, unless `close()` was called in the meantime."""
        async with self._lock:
            if self._closed.is_set():
                return None
            await self._connect()
            return self._ws

    async def _connect(self) -> None:
        """Connect, authorize and subscribe. Must be called while holding the lock."""
        if self.connected:
            return

        try:
            self._ws = await self._open()
        except BaseException:
            await self._close_session()
            raise

        self._report_connected(True)

    async def _open(self) -> ClientWebSocketResponse:
        """Open a connection, authorize and subscribe."""
        # pylint: disable=protected-access
        api = self._api
        token = api.token
        if token is None:
            raise UnauthorizedError("Token missing")

        try:
            device = await api.device()
        except RequestError as ex:
            raise WebSocketDisconnectedError(
                f"Unable to get the device information of {api.host}"
            ) from ex
        if not device.supports_websocket():
            raise UnsupportedError("Device has no WebSocket")

        session = self._get_session()
        ssl_context = await api._get_ssl()
        url = f"wss://{api._url_host}/api/ws"
        LOGGER.debug("Connecting to WebSocket: %s", url)

        try:
            async with asyncio.timeout(api.request_timeout):
                ws = await session.ws_connect(
                    url,
                    ssl=ssl_context,
                    heartbeat=HEARTBEAT_INTERVAL,
                    server_hostname=api._identifier,
                )
        except WSServerHandshakeError as ex:
            if ex.status == HTTPStatus.UNAUTHORIZED:
                raise UnauthorizedError("Token rejected") from ex
            if 400 <= ex.status < 500:
                # Firmware without WebSocket answers with 400 or 404
                raise UnsupportedError("Device has no WebSocket") from ex
            raise WebSocketDisconnectedError(
                f"WebSocket of {api.host} refused the connection: {ex.status}"
            ) from ex
        except (ClientError, OSError, TimeoutError) as ex:
            raise WebSocketDisconnectedError(
                f"Unable to connect to the WebSocket of {api.host}"
            ) from ex

        try:
            await self._authorize(ws, token)
            for topic in sorted(self._subscriptions):
                await self._send(ws, "subscribe", topic)
        except BaseException:
            await ws.close()
            raise

        return ws

    async def _authorize(self, ws: ClientWebSocketResponse, token: str) -> None:
        """Wait for the authorization request of the device and answer it."""
        timeout = self._api.request_timeout

        message = await self._receive(ws, timeout)
        if message.get("type") != "authorization_requested":
            raise RequestError(
                f"Expected an authorization request, got: {message.get('type')}"
            )

        await self._send(ws, "authorization", token)

        try:
            message = await self._receive(ws, timeout)
        except WebSocketDisconnectedError:
            # Device drops the connection when it does not accept the token.
            # That looks the same as a connection that is lost for another
            # reason, so ask the device via HTTP if the token is the problem.
            await self._raise_if_token_rejected()
            raise
        if message.get("type") == "error":
            error = _error_message(message)
            if error == ERROR_UNAUTHORIZED:
                raise UnauthorizedError("Token rejected")
            raise RequestError(f"WebSocket authorization failed: {error}")
        if message.get("type") != "authorized":
            raise RequestError(f"Expected to be authorized, got: {message.get('type')}")

    async def _raise_if_token_rejected(self) -> None:
        """Raise UnauthorizedError when the device rejects the token via HTTP."""
        try:
            await self._api._request("/api")  # pylint: disable=protected-access
        except UnauthorizedError:
            raise
        except HomeWizardEnergyException:
            # Device can't be reached, so nothing is known about the token
            pass

    def _get_session(self) -> ClientSession:
        """Return the session to use for the WebSocket."""
        # pylint: disable=protected-access
        api = self._api
        if api._session is not None and not api._close_session:
            # Session was provided by the user of the API client
            if api._session.closed:
                raise RequestError("Client session is closed")
            return api._session

        # The session that the API client creates for itself is limited to one
        # connection, and that connection would be taken by the WebSocket. HTTP
        # requests would then wait forever, so use a separate session.
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                connector=TCPConnector(enable_cleanup_closed=True, limit=1)
            )
        return self._session

    async def _close_session(self) -> None:
        """Close the session, when the WebSocket has its own."""
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _disconnect(self, ws: ClientWebSocketResponse | None) -> None:
        """Close a connection, and forget it when it is the current one."""
        if ws is not None:
            await ws.close()
        if ws is self._ws:
            self._ws = None
        self._report_connected(self.connected)

    def _report_connected(self, connected: bool) -> None:
        """Report a change of the connection state."""
        if connected == self._reported_connected:
            return
        self._reported_connected = connected

        for callback in list(self._connection_callbacks):
            try:
                callback(connected)
            except Exception:  # pylint: disable=broad-exception-caught
                LOGGER.exception("Error in WebSocket connection change callback")

    @staticmethod
    async def _send(
        ws: ClientWebSocketResponse | None, message_type: str, data: Any = None
    ) -> None:
        """Send a message over a connection."""
        if ws is None or ws.closed:
            raise WebSocketDisconnectedError("WebSocket is not connected")

        message: dict[str, Any] = {"type": message_type}
        if data is not None:
            message["data"] = data

        try:
            await ws.send_json(message)
        except (ClientError, OSError, TimeoutError) as ex:
            raise WebSocketDisconnectedError("Failed to send to WebSocket") from ex

    @staticmethod
    async def _receive(
        ws: ClientWebSocketResponse | None, timeout: float | None = None
    ) -> dict[str, Any]:
        """Receive a message from a connection."""
        if ws is None or ws.closed:
            raise WebSocketDisconnectedError("WebSocket is not connected")

        try:
            msg = await ws.receive(timeout)
        except (ClientError, OSError, TimeoutError) as ex:
            raise WebSocketDisconnectedError("Failed to receive from WebSocket") from ex

        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
            raise WebSocketDisconnectedError("WebSocket connection closed")

        if msg.type is WSMsgType.ERROR:
            raise WebSocketDisconnectedError(
                f"WebSocket connection failed: {msg.data!r}"
            )

        if msg.type is not WSMsgType.TEXT:
            raise ResponseError(f"Unexpected WebSocket message type: {msg.type!r}")

        try:
            message = json.loads(msg.data)
        except json.JSONDecodeError as ex:
            raise ResponseError("WebSocket message is not valid JSON") from ex

        if not isinstance(message, dict):
            raise ResponseError("WebSocket message is not a JSON object")

        return message

    async def __aenter__(self) -> HomeWizardEnergyWebSocket:
        """Connect on enter."""
        try:
            await self.connect()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_exc_info: Any) -> None:
        """Close on exit."""
        await self.close()
