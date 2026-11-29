"""UDP hub for UJIN Local."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import math
import socket
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    AVAILABILITY_REFRESH_INTERVAL,
    COMMAND_ACK_TIMEOUT,
    CURATED_SENSOR_KEYS,
    DEFAULT_PORT,
    DEVICE_TIMEOUT,
    PERSISTENCE_INTERVAL,
    PERSISTED_DEVICES_KEY,
    SIGNAL_DEVICE_ADDED,
    SIGNAL_DEVICE_UPDATED,
    TARGET_TEMPERATURE_KEYS,
    HEAT_RELAY_KEYS,
    LEAK_KEYS,
    VALVE_KEYS,
    RELAY_KEYS,
    RELAY_INPUT_KEYS,
    THERMOSTAT_RELAY_INVERSION_KEY,
)
from .protocol import ParsedPacket, build_management_command, command_endpoint, is_recent, parse_packet

_LOGGER = logging.getLogger(__name__)


def _normalize_signal_name(key: str) -> str:
    return key.lower().replace("-", "").replace("_", "").replace(" ", "")


_TARGET_TEMPERATURE_SIGNAL_NAMES = frozenset(
    _normalize_signal_name(key) for key in TARGET_TEMPERATURE_KEYS
)
_BINARY_COMMAND_SIGNALS = frozenset(
    _normalize_signal_name(key)
    for key in (*RELAY_KEYS, *VALVE_KEYS, "kid-bl", THERMOSTAT_RELAY_INVERSION_KEY)
)
_CRITICAL_SIGNALS = frozenset(
    (*TARGET_TEMPERATURE_KEYS, *HEAT_RELAY_KEYS, *LEAK_KEYS, *VALVE_KEYS,
     *RELAY_KEYS, *RELAY_INPUT_KEYS, "kid-bl", "br-lcd",
     THERMOSTAT_RELAY_INVERSION_KEY)
)
_PERSISTED_SIGNALS = CURATED_SENSOR_KEYS | _CRITICAL_SIGNALS | frozenset(
    ("ver", "ip", "udpp")
)


def _values_match(expected: Any, actual: Any, *, binary: bool = False) -> bool:
    """Compare protocol values without treating booleans as numeric values."""
    if binary:
        def state(value: Any) -> int | None:
            if isinstance(value, (bool, int, float)) and value in (0, 1):
                return int(value)
            if isinstance(value, str):
                value = value.strip().lower()
                if value in ("0", "false", "off", "closed"):
                    return 0
                if value in ("1", "true", "on", "open"):
                    return 1
            return None
        expected_state = state(expected)
        return expected_state is not None and expected_state == state(actual)
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    try:
        expected_number, actual_number = float(expected), float(actual)
        return (
            math.isfinite(expected_number) and math.isfinite(actual_number)
            and expected_number == actual_number
        )
    except (TypeError, ValueError, OverflowError):
        return expected == actual


@dataclass(slots=True)
class UjinDevice:
    """Runtime state of one local UJIN device."""

    serial: int
    model: str
    ip_address: str
    token: str | None = None
    signals: dict[str, Any] = field(default_factory=dict)
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_available: bool | None = None
    management_port: int = DEFAULT_PORT

    @staticmethod
    def _normalize_signal_name(key: str) -> str:
        return _normalize_signal_name(key)

    def first_signal(self, keys: tuple[str, ...]) -> tuple[str | None, Any]:
        normalized_keys = {
            self._normalize_signal_name(key): key for key in keys if isinstance(key, str)
        }
        for signal_name, value in self.signals.items():
            if signal_name in keys:
                return signal_name, value
            if self._normalize_signal_name(signal_name) in normalized_keys:
                return signal_name, value
        return None, None


def _command_state_confirmed(
    signals: dict[str, Any],
    changes: dict[str, Any],
    previous_signals: dict[str, Any],
) -> bool | None:
    """Check this packet only: True=matches, False=contradicts, None=missing.

    Prefer the actual command field. A legacy target alias is eligible only
    when it was the known field before dispatch and the command field was not.
    Never let a measured/secondary alias override an explicit native setpoint.
    This cannot prove the age of a datagram without device sequence evidence.
    """
    if not changes:
        return None
    normalized_signals: dict[str, list[Any]] = {}
    for key, value in signals.items():
        if isinstance(key, str):
            normalized_signals.setdefault(_normalize_signal_name(key), []).append(value)
    normalized_previous = {
        _normalize_signal_name(key) for key in previous_signals if isinstance(key, str)
    }
    missing = False
    for key, expected in changes.items():
        normalized_key = _normalize_signal_name(key)
        actual_values = normalized_signals.get(normalized_key)
        if (
            actual_values is None
            and normalized_key in _TARGET_TEMPERATURE_SIGNAL_NAMES
            and normalized_key not in normalized_previous
        ):
            legacy_key = next(
                (_normalize_signal_name(alias) for alias in TARGET_TEMPERATURE_KEYS
                 if _normalize_signal_name(alias) in normalized_previous),
                None,
            )
            actual_values = normalized_signals.get(legacy_key)
        if actual_values is None:
            missing = True
            continue
        if not all(
            _values_match(expected, actual, binary=normalized_key in _BINARY_COMMAND_SIGNALS)
            for actual in actual_values
        ):
            return False
    return None if missing else True


class _UjinDatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, hub: "UjinHub") -> None:
        self.hub = hub

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.hub.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.hub.handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("UJIN UDP error: %s", exc)


class UjinHub:
    """Listen for UJIN broadcasts and send local management commands."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, port: int) -> None:
        self.hass = hass
        self.entry = entry
        self.port = port
        self.transport: asyncio.DatagramTransport | None = None
        self.devices: dict[int, UjinDevice] = {}
        self._availability_unsub: Any = None
        self._pending_commands: dict[
            int, tuple[
                int,
                asyncio.Future[bool],
                dict[str, Any],
                dict[str, Any],
            ]
        ] = {}
        self._command_locks: dict[int, asyncio.Lock] = {}
        # Session-local IDs avoid reusing the same millisecond for queued calls.
        self._last_command_id = int(time.time_ns() // 1_000_000 % 99_999_999)
        self._issued_command_ids: dict[int, deque[int]] = {}
        self._persisted_devices: dict[
            int, tuple[str, str, str, int, datetime]
        ] = {}
        self._persisted_critical_signals: dict[int, dict[str, Any]] = {}
        self._restore_devices()

    def _restore_devices(self) -> None:
        persisted = self.entry.data.get(PERSISTED_DEVICES_KEY, {})
        if not isinstance(persisted, dict):
            return
        for serial_raw, stored in persisted.items():
            if not isinstance(stored, dict):
                continue
            try:
                serial = int(serial_raw)
            except (TypeError, ValueError):
                continue
            last_seen_raw = stored.get("last_seen")
            try:
                last_seen = datetime.fromisoformat(last_seen_raw)
            except (TypeError, ValueError):
                last_seen = datetime.now(timezone.utc)
            if last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            device = UjinDevice(
                serial=serial,
                model=str(stored.get("model") or "UJIN device"),
                ip_address=str(stored.get("ip_address") or ""),
                token=str(stored["token"]) if stored.get("token") else None,
                last_seen=last_seen,
            )
            cached = stored.get("signals", {})
            if isinstance(cached, dict):
                device.signals = {key: value for key, value in cached.items() if key in _PERSISTED_SIGNALS}
            _, device.management_port = command_endpoint(
                {"udpp": stored.get("management_port")}, device.ip_address, DEFAULT_PORT
            )
            self.devices[serial] = device
            self._persisted_devices[serial] = (
                device.model,
                device.ip_address,
                device.token or "",
                device.management_port,
                device.last_seen,
            )
            self._persisted_critical_signals[serial] = {
                key: value for key, value in device.signals.items()
                if key in _CRITICAL_SIGNALS
            }

    def _persist_device(self, device: UjinDevice) -> None:
        metadata = (
            device.model,
            device.ip_address,
            device.token or "",
            device.management_port,
        )
        previous = self._persisted_devices.get(device.serial)
        critical_signals = {
            key: value for key, value in device.signals.items()
            if key in _CRITICAL_SIGNALS
        }
        if (
            previous is not None
            and previous[:4] == metadata
            and self._persisted_critical_signals.get(device.serial) == critical_signals
            and device.last_seen - previous[4] < PERSISTENCE_INTERVAL
        ):
            return
        persisted = {
            str(serial): {
                "model": item.model,
                "ip_address": item.ip_address,
                "token": item.token,
                "last_seen": item.last_seen.isoformat(),
                "management_port": item.management_port,
                "signals": {key: value for key, value in item.signals.items() if key in _PERSISTED_SIGNALS},
            }
            for serial, item in self.devices.items()
        }
        data = dict(self.entry.data)
        data[PERSISTED_DEVICES_KEY] = persisted
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        self._persisted_devices[device.serial] = (*metadata, device.last_seen)
        self._persisted_critical_signals[device.serial] = critical_signals

    async def async_start(self) -> None:
        loop = asyncio.get_running_loop()

        def make_socket() -> socket.socket:
            udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            udp_socket.setblocking(False)
            udp_socket.bind(("0.0.0.0", self.port))
            return udp_socket

        udp_socket = make_socket()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _UjinDatagramProtocol(self),
            sock=udp_socket,
        )
        # connection_made normally assigns this; keep the returned transport
        # as a fallback for event-loop implementations that call it later.
        if self.transport is None:
            self.transport = transport
        self._availability_unsub = async_track_time_interval(
            self.hass,
            self._async_refresh_availability,
            AVAILABILITY_REFRESH_INTERVAL,
        )
        _LOGGER.info("Listening for UJIN devices on UDP port %s", self.port)

    async def async_stop(self) -> None:
        if self._availability_unsub is not None:
            self._availability_unsub()
            self._availability_unsub = None
        if self.transport is not None:
            self.transport.close()
            self.transport = None
        for _, future, _, _ in self._pending_commands.values():
            if not future.done():
                future.cancel()
        self._pending_commands.clear()

    def handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            packet = parse_packet(data)
        except (UnicodeDecodeError, ValueError, TypeError):
            _LOGGER.debug("Ignored malformed UJIN packet from %s", addr[0])
            return
        if packet is None:
            return
        self._update_device(packet, addr[0])

    def _update_device(self, packet: ParsedPacket, ip_address: str) -> None:
        is_new = packet.serial not in self.devices
        if is_new:
            device = UjinDevice(packet.serial, packet.model, ip_address)
            self.devices[packet.serial] = device
        else:
            device = self.devices[packet.serial]

        if packet.model != "UJIN device":
            device.model = packet.model
        device.token = packet.token or device.token
        device.signals.update(packet.signals)
        device.ip_address, device.management_port = command_endpoint(
            device.signals, ip_address, device.management_port
        )
        device.last_seen = datetime.now(timezone.utc)
        device.last_available = True
        self._persist_device(device)

        pending = self._pending_commands.get(packet.serial)
        if pending is not None:
            acknowledged = str(packet.unique_id) == str(pending[0])
            state_confirmed = _command_state_confirmed(
                packet.signals, pending[2], pending[3]
            )
            old_command_echo = (
                not acknowledged and packet.unique_id is not None
                and str(packet.unique_id) in {
                    str(command_id)
                    for command_id in self._issued_command_ids.get(packet.serial, ())
                }
            )
            if not old_command_echo and (
                (acknowledged and state_confirmed is not False)
                or state_confirmed is True
            ):
                if not pending[1].done():
                    pending[1].set_result(True)
                self._pending_commands.pop(packet.serial, None)
            else:
                _LOGGER.debug(
                    "UJIN response for %s did not confirm pending command "
                    "(uniq_id=%s, signal_keys=%s)",
                    packet.serial,
                    packet.unique_id,
                    sorted(packet.signals),
                )

        signal = SIGNAL_DEVICE_ADDED if is_new else SIGNAL_DEVICE_UPDATED
        async_dispatcher_send(self.hass, signal, packet.serial)

    @callback
    def _async_refresh_availability(self, _now: datetime) -> None:
        """Refresh entities when a device crosses the availability timeout."""
        for serial, device in self.devices.items():
            available = is_recent(device.last_seen, timeout=DEVICE_TIMEOUT)
            if device.last_available != available:
                device.last_available = available
                async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED, serial)

    def send_changes(self, serial: int, changes: dict[str, Any]) -> None:
        device = self.devices[serial]
        if self.transport is None:
            raise RuntimeError("UJIN UDP listener is not running")
        if not device.token:
            raise RuntimeError(f"Token for UJIN device {serial} has not been received")
        unique_id = self._next_command_id()
        payload = build_management_command(serial, device.token, unique_id, changes)
        self.transport.sendto(payload, (device.ip_address, device.management_port))
        _LOGGER.debug("Sent UJIN command to %s: keys=%s", serial, list(changes))

    async def async_send_changes(
        self, serial: int, changes: dict[str, Any]
    ) -> None:
        # Freeze values before awaiting the queue. Each device has an independent
        # FIFO lock; a cancelled waiter never transmits its abandoned command.
        changes = dict(changes)
        lock = self._command_locks.setdefault(serial, asyncio.Lock())
        async with lock:
            await self._async_send_changes_locked(serial, changes)

    def _next_command_id(self) -> int:
        self._last_command_id = self._last_command_id % 99_999_999 + 1
        return self._last_command_id

    async def _async_send_changes_locked(
        self, serial: int, changes: dict[str, Any]
    ) -> None:
        """Send once; only the lock owner may register an in-flight command."""
        device = self.devices[serial]
        if self.transport is None:
            raise HomeAssistantError("UJIN UDP listener is not running")
        if not device.token:
            raise HomeAssistantError(f"Token for UJIN device {serial} is unavailable")
        unique_id = self._next_command_id()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        previous_signals = dict(device.signals)
        self._pending_commands[serial] = (
            unique_id,
            future,
            changes.copy(),
            previous_signals,
        )
        try:
            payload = build_management_command(serial, device.token, unique_id, changes)
            self._issued_command_ids.setdefault(serial, deque(maxlen=32)).append(unique_id)
            self.transport.sendto(payload, (device.ip_address, device.management_port))
            await asyncio.wait_for(future, COMMAND_ACK_TIMEOUT.total_seconds())
        except asyncio.TimeoutError as err:
            _LOGGER.warning("No UJIN acknowledgement for %s at %s:%s", serial, device.ip_address, device.management_port)
            raise HomeAssistantError(
                f"UJIN device {serial} at {device.ip_address}:{device.management_port} "
                "did not confirm the requested value within "
                f"{COMMAND_ACK_TIMEOUT.total_seconds():g} seconds; check the device "
                "response, supported command fields, and network connectivity"
            ) from err
        except OSError as err:
            raise HomeAssistantError(f"Cannot send command to UJIN device {serial}: {err}") from err
        finally:
            # A cancelled task or failed UDP send must not permanently block this device.
            pending = self._pending_commands.get(serial)
            if pending is not None and pending[1] is future:
                self._pending_commands.pop(serial, None)
            if not future.done():
                future.cancel()
