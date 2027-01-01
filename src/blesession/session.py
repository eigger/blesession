"""One BLE session: connect for the duration of a block, then disconnect."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from time import perf_counter
from typing import Any
from weakref import WeakKeyDictionary

import bleak
from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak_retry_connector import close_stale_connections_by_address, establish_connection

from . import stages
from .errors import ConnectFailed, GattMissing, error_text
from .gatt import _reported_mtu
from .link import probe_link
from .trace import SessionTrace

_LOGGER = logging.getLogger(__name__)

DISCONNECT_TIMEOUT_S = 10.0
"""Default bound on the disconnect. It has its own bound because a proxy that
hung the session can hang the disconnect too, and the link is dropped anyway
when the proxy comes back. It runs in the session's `finally`, so inside
whatever attempt bound `run_attempts` set. The bound is cancelled once, so
one that already fired in the block leaves the close only its own bound; one
that fires during the close is reported as `disconnect.timed_out` (the work
was done, its result discarded), not as a dead stack."""

_SETTLE_POLL_STEP_S = 0.25

_DROPPED: WeakKeyDictionary[Any, asyncio.Event] = WeakKeyDictionary()


class _LinkClock:
    """When one link came up and when it went away on its own.

    Kept per client beside `_DROPPED`, not in one `ble_session()` call: a
    `keep=True` link outlives the call that opened it, and the disconnect
    callback (which stamps the drop) belongs to that first call while a later
    session on the link is the one that reports it.

    `closing` is set before the session's own close, so neither the close nor
    a drop that only follows from it is taken for the link failing by itself.
    Before the link is up (`up_at` is None) nothing counts: a connect attempt
    that failed inside `establish_connection` can fire the callback for a
    link that never was.
    """

    __slots__ = ("closing", "dropped_at", "up_at")

    def __init__(self) -> None:
        self.up_at: float | None = None
        self.dropped_at: float | None = None
        self.closing = False

    def came_up(self) -> None:
        self.up_at = perf_counter()
        self.dropped_at = None

    def dropped(self) -> None:
        if self.up_at is not None and self.dropped_at is None and not self.closing:
            self.dropped_at = perf_counter()

    def facts(self) -> dict[str, Any]:
        """`link_dropped` and `dropped_after_s` when the link dropped on its own."""
        if self.closing or self.up_at is None or self.dropped_at is None:
            return {}
        return {"link_dropped": True, "dropped_after_s": round(self.dropped_at - self.up_at, 3)}


_LINKS: WeakKeyDictionary[Any, _LinkClock] = WeakKeyDictionary()


def current_client_class() -> type[BleakClient]:
    """The BleakClient to connect with, looked up at connect time.

    Inside Home Assistant, habluetooth replaces `bleak.BleakClient` with its
    own wrapper once the bluetooth manager starts (habluetooth/usage.py);
    that wrapper is what routes a connection over the local adapter or an
    ESPHome Bluetooth proxy. Reading the attribute at call time rather than
    at import time means this package works no matter which was imported
    first.
    """
    return bleak.BleakClient


def dropped_event(client: Any) -> asyncio.Event | None:
    """The event set when this client's link drops, or None if nobody watches it.

    `ble_session()` registers one per client from the disconnect callback it
    passes to establish_connection. `Notifications` looks it up so a wait
    fails as `SessionDropped` the moment the link goes, instead of running
    its step timeout out against a device that is no longer there.
    """
    try:
        return _DROPPED.get(client)
    except TypeError:  # a client that cannot be weak-referenced
        return None


def _watch_drops(client: Any, dropped: asyncio.Event) -> None:
    with contextlib.suppress(TypeError):
        _DROPPED[client] = dropped


def _link_clock(client: Any) -> _LinkClock | None:
    try:
        return _LINKS.get(client)
    except TypeError:  # a client that cannot be weak-referenced
        return None


def still_up(client: BleakClient | None) -> bool:
    """True when a client handed back by a `keep=True` session can carry another.

    `is_connected` alone is not the whole answer: the drop event this
    module registered is the same callback the link has been reporting to
    since it came up, so a link that went away between sessions is known
    here even where `is_connected` has not caught up.
    """
    if client is None or not client.is_connected:
        return False
    dropped = dropped_event(client)
    return dropped is None or not dropped.is_set()


@contextlib.asynccontextmanager
async def ble_session(
    ble_device: BLEDevice,
    *,
    trace: SessionTrace | None = None,
    name: str | None = None,
    client: BleakClient | None = None,
    settle_s: float = 0.0,
    disconnect_timeout_s: float = DISCONNECT_TIMEOUT_S,
    keep: bool = False,
    close_stale: bool = False,
    **connect_kwargs: Any,
) -> AsyncIterator[BleakClient]:
    """Connect to the device for the duration of the block, then disconnect.

    Connecting happens inside the context so a connection failure raises
    out of the block like any other session error and counts as an attempt.
    The disconnect runs in `finally` with its own bound, and a disconnect
    failure never masks the original error.

    `trace`        times "connect" and "session" (the block) and records the
                   link; the block's own stages nest inside "session". A
                   disconnect that fails is noted as `disconnect_error`
                   rather than failing the session.
    `client`       a link a previous `keep=True` session left up, to run this
                   session on. It is used only if it is still up (see
                   `still_up`); a stale one is ignored and a fresh link
                   opened, so the caller never has to check. A reused link
                   times no `connect` stage — there was nothing to connect —
                   and the trace notes `reused=True` so a missing `connect_s`
                   reads as "there was none" rather than as a measurement
                   that went missing. `settle_s`, `close_stale` and the
                   connect kwargs describe opening a link and are not applied
                   to one already up, nor is a `disconnected_callback` (the
                   link keeps the one it was opened with).
    `settle_s`     pause after connecting before the first GATT operation, for
                   devices whose encryption settles after the L2CAP link is up;
                   a drop during the settle raises ConnectFailed(detail="settle")
    `keep`         leave the link up on exit (printers' keep_connection); the
                   caller owns it from then on. Not when the block is left by
                   cancellation, which is how the attempt bound arrives: the
                   library has declared that link dead, so it is closed (same
                   bound) and a later `client=` with that handle opens a fresh
                   one — a close that failed or timed out marks the link
                   dropped so `still_up()` says no.
    `close_stale`  bleak_retry_connector.close_stale_connections_by_address
                   before connecting
    `connect_kwargs`  passed to establish_connection (use_services_cache,
                   pair, max_attempts, ...); `client_class` overrides the
                   BleakClient looked up at connect time (see
                   current_client_class). A `disconnected_callback` of your
                   own still runs — the session chains its own in front.

    The link is watched for the whole session: `dropped_event(client)` is set
    the moment it goes, and `Notifications` waits on it (see SessionDropped).
    A reused link keeps the watch it already had.

    Keeping a link across sessions is two lines in the caller, and the stale
    handle is this function's problem rather than theirs:

        async with ble_session(device, client=self._client, keep=self._keep) as client:
            self._client = client if self._keep else None
            ...

    No Home Assistant import is needed for the link to go through a
    Bluetooth proxy: HA patches bleak's client class, and `ble_device` (from
    async_ble_device_from_address) carries the route.
    """
    trace = trace if trace is not None else SessionTrace()
    address = ble_device.address
    reused = client if still_up(client) else None
    handed_off = False
    cancelled = False
    # A handle `still_up` turned down is this function's to close, not the
    # caller's, whatever its `is_connected` says: they are about to overwrite
    # their reference with the client we hand back, and a link a proxy still
    # holds keeps its connection slot until something releases it.
    turned_down = client if reused is None and client is not None else None
    client = reused
    dropped = asyncio.Event()
    # A reused link has its clock already (and a callback bound to it); one
    # opened elsewhere has none, and then reports no drop facts.
    clock = (_link_clock(reused) if reused is not None else None) or _LinkClock()
    caller_callback: Callable[[Any], None] | None = connect_kwargs.pop(
        "disconnected_callback", None
    )

    def on_disconnect(disconnected: Any) -> None:
        dropped.set()
        clock.dropped()
        if caller_callback is not None:
            caller_callback(disconnected)

    try:
        if reused is not None:
            trace.note(reused=True)
            trace.link = probe_link(reused, ble_device)
        else:
            with trace.timed(stages.CONNECT):
                if turned_down is not None:
                    await _close(turned_down, disconnect_timeout_s, address, trace, "stale_close")
                if close_stale:
                    await close_stale_connections_by_address(address)
                client_class = connect_kwargs.pop("client_class", None) or current_client_class()
                try:
                    client = await establish_connection(
                        client_class,
                        ble_device,
                        name or address,
                        disconnected_callback=on_disconnect,
                        **connect_kwargs,
                    )
                except ConnectFailed:
                    raise
                except Exception as exc:
                    raise ConnectFailed(_tidy(str(exc), address) or type(exc).__name__) from exc
                # establish_connection builds the client once and retries
                # connect() on it, so a failed attempt can already have fired
                # the callback. The link in hand is up; anything before it was
                # about a link that never was. Nothing awaits in between, so no
                # real drop can be cleared here.
                dropped.clear()
                _watch_drops(client, dropped)
                clock.came_up()
                with contextlib.suppress(TypeError):
                    _LINKS[client] = clock
                trace.link = probe_link(client, ble_device)
                if settle_s:
                    await _settle(client, settle_s, dropped)
        assert client is not None  # both branches above set it or raised
        with trace.timed(stages.SESSION):
            handed_off = True
            try:
                yield client
            except asyncio.CancelledError:
                # How the attempt bound arrives. A link the library itself
                # gave up on is not one to hand back (see `keep` below).
                cancelled = True
                raise
    finally:
        # `keep` transfers ownership only after the context yields the client.
        # A connect/settle failure before that point must not strand a link the
        # caller never received.
        #
        # The close is sent whatever `is_connected` says. A backend marks the
        # client disconnected as soon as an operation fails with "Not
        # connected", but a Bluetooth proxy may still hold the link, and only a
        # disconnect request releases its connection slot. Closing a client that
        # is already down is a no-op on the other backends, and `_close` is
        # bounded and never raises.
        if client is not None and handed_off and (mtu := _reported_mtu(client)) is not None:
            # Read now, after the work and before the close: right after
            # connecting BlueZ still answers a placeholder. A drop leaves the
            # last value the backend kept, or none.
            trace.note(mtu=mtu)
        # Before the close, which stamps nothing from here on: a link that went
        # away by itself says how long it lived (a steady ~30 s is a device
        # idle timeout, a few seconds a bond or connection-parameter problem).
        trace.note(**clock.facts())
        if client is not None and (not keep or not handed_off or cancelled):
            clock.closing = True
            with trace.timed(stages.DISCONNECT):
                closed = await _close(client, disconnect_timeout_s, address, trace, "disconnect")
            if keep and not closed:
                # The caller may still hold the handle, and a close that failed
                # or timed out leaves `is_connected` as it was: mark the link
                # dead where `still_up()` looks (a reused link keeps its own
                # event, not this call's).
                (dropped_event(client) or dropped).set()


@contextlib.asynccontextmanager
async def validated_session(
    ble_device: BLEDevice,
    validate: Callable[[BleakClient], None],
    *,
    trace: SessionTrace | None = None,
    **kwargs: Any,
) -> AsyncIterator[BleakClient]:
    """Check required GATT entries before handing a fresh connection to the caller.

    The synchronous, read-only check may raise GattMissing to request one
    reconnect without the Bleak services cache. Never replay the caller's
    block. Options are forwarded to ble_session except for retained links.
    """
    if kwargs.get("keep") or kwargs.get("client") is not None:
        raise ValueError("validated_session requires a fresh, unretained connection")
    trace = trace if trace is not None else SessionTrace()
    refresh = False
    while True:
        async with ble_session(ble_device, trace=trace, **kwargs) as client:
            try:
                validate(client)
            except GattMissing:
                if refresh or not kwargs.get("use_services_cache", True):
                    raise
                trace.note(gatt_cache_retry=True, gatt_cache_recovered=False)
                kwargs.pop("cached_services", None)
                kwargs["use_services_cache"] = False
                refresh = True
                continue
            if refresh:
                trace.note(gatt_cache_recovered=True)
            yield client
            return


def _tidy(message: str, address: str) -> str:
    """Drop the doubled address bleak_retry_connector puts in its errors.

    It words them `<name> - <address>: ...`, and the name defaults to the
    address, so an unnamed device reads `AA:BB - AA:BB: Failed to connect`.
    """
    return message.replace(f"{address} - {address}:", f"{address}:", 1)


async def _close(
    client: BleakClient, timeout_s: float, address: str, trace: SessionTrace, fact: str
) -> bool:
    """Disconnect under a bound, never raising.

    A close that fails must not mask what the session was doing — the work
    was done; only the close failed — but it is worth a `<fact>_error` on
    the report rather than disappearing (see docs/design.md §3). Returns
    whether the close completed.
    """
    try:
        async with asyncio.timeout(timeout_s):
            await client.disconnect()
    except Exception as exc:  # noqa: BLE001 - never mask the session's error
        _LOGGER.debug("Disconnect from %s failed (ignored): %s", address, exc)
        trace.note(**{f"{fact}_error": error_text(exc)})
        return False
    return True


async def _settle(client: BleakClient, settle_s: float, dropped: asyncio.Event) -> None:
    """Wait for bonding / encryption to settle, catching a drop early."""
    started = perf_counter()
    while (left := settle_s - (perf_counter() - started)) > 0:
        # The disconnect callback is the fast path; is_connected is the
        # fallback for a backend that never fires one.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(min(_SETTLE_POLL_STEP_S, left)):
                await dropped.wait()
        if dropped.is_set() or not client.is_connected:
            raise ConnectFailed(
                f"Link dropped {perf_counter() - started:.2f}s into the post-connect settle",
                detail="settle",
            )
