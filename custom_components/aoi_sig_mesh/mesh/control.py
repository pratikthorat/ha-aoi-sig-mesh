"""Node state from status messages, and the commands that drive a light or plug."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from .config import OP_NODE_RESET_STATUS, config_node_reset
from .errors import MalformedPDUError, MeshError, MeshTimeout
from .models import (
    OP_CTL_STATUS,
    OP_CTL_TEMP_STATUS,
    OP_HEALTH_ATTENTION_STATUS,
    OP_HSL_STATUS,
    OP_LIGHTNESS_STATUS,
    OP_ONOFF_STATUS,
    ctl_get,
    ctl_set,
    ctl_temperature_set,
    health_attention_set,
    hsl_get,
    hsl_set,
    lightness_get,
    lightness_set,
    onoff_get,
    onoff_set,
    parse_ctl_status,
    parse_ctl_temperature_status,
    parse_hsl_status,
    parse_lightness_status,
    parse_onoff_status,
)
from .node import (
    ROLE_CTL,
    ROLE_CTL_TEMP,
    ROLE_HEALTH,
    ROLE_HSL,
    ROLE_LIGHTNESS,
    ROLE_ONOFF,
    MeshNode,
)
from .proxy import AccessMessage, ProxyLink
from .quirks import Quirk

ATTENTION_SECONDS = 5
ATTENTION_TIMEOUT = 1.0  # per attempt, two attempts: identify falls back to a blink quickly
BLINKS = 3
BLINK_INTERVAL = 1.0  # read at call time, so tests can shorten it
TID_WINDOW = 6.0  # seconds: a repeated src+dst+TID inside it is a retransmission


@dataclass
class NodeState:
    """What we believe a node is doing. None means not known yet."""

    on: bool | None = None
    lightness: int | None = None  # last non-zero lightness, kept while off
    kelvin: int | None = None
    hue: int | None = None
    saturation: int | None = None
    # Keep each color model's reported intensity separate: CTL and HSL are
    # independently refreshed, and their inactive values must not cross-contaminate.
    hsl_lightness: int | None = None
    ctl_lightness: int | None = None


@dataclass(frozen=True)
class StatusUpdate:
    remaining_ms: int | None


def _level(present: int, target: int | None) -> int:
    return present if target is None else target


def _apply_lightness(state: NodeState, lightness: int, *, update_power: bool = True) -> None:
    if lightness == 0:
        if update_power:
            state.on = False
    else:
        if update_power:
            state.on = True
        state.lightness = lightness


STATUS_ROLES = {
    OP_ONOFF_STATUS: ROLE_ONOFF,
    OP_LIGHTNESS_STATUS: ROLE_LIGHTNESS,
    OP_CTL_STATUS: ROLE_CTL,
    OP_CTL_TEMP_STATUS: ROLE_CTL_TEMP,
    OP_HSL_STATUS: ROLE_HSL,
}


def status_is_for(node: MeshNode, message: AccessMessage) -> bool:
    """True when the status comes from the element that hosts its model on ``node``.

    A status names no model, only its source element: an OnOff Status from a second element
    is about that element's own OnOff server, not the node's light. Commands for a role go
    to the same address (``models.get(role, unicast)``), so its answers always pass.
    """
    role = STATUS_ROLES.get(message.opcode)
    return role is None or node.models.get(role, node.unicast) == message.src


def apply_status(
    state: NodeState, message: AccessMessage, *, onoff_authoritative: bool = False
) -> StatusUpdate | None:
    """Fold one status message into ``state``. Returns None for anything that is not a status.

    During a transition the target value wins, so the UI shows where the node is heading.
    Lightness 0 means off when no authoritative OnOff model is available; the last non-zero
    lightness is kept for the next turn-on.
    """
    try:
        if message.opcode == OP_ONOFF_STATUS:
            onoff = parse_onoff_status(message.params)
            state.on = onoff.present if onoff.target is None else onoff.target
            return StatusUpdate(onoff.remaining_ms)
        if message.opcode == OP_LIGHTNESS_STATUS:
            light = parse_lightness_status(message.params)
            _apply_lightness(
                state, _level(light.present, light.target), update_power=not onoff_authoritative
            )
            return StatusUpdate(light.remaining_ms)
        if message.opcode == OP_CTL_STATUS:
            ctl = parse_ctl_status(message.params)
            _apply_lightness(
                state,
                _level(ctl.present_lightness, ctl.target_lightness),
                update_power=not onoff_authoritative,
            )
            level = _level(ctl.present_lightness, ctl.target_lightness)
            if level:
                state.ctl_lightness = level
            state.kelvin = _level(ctl.present_kelvin, ctl.target_kelvin)
            return StatusUpdate(ctl.remaining_ms)
        if message.opcode == OP_CTL_TEMP_STATUS:
            temp = parse_ctl_temperature_status(message.params)
            state.kelvin = _level(temp.present_kelvin, temp.target_kelvin)
            return StatusUpdate(temp.remaining_ms)
        if message.opcode == OP_HSL_STATUS:
            hsl = parse_hsl_status(message.params)
            _apply_lightness(
                state,
                _level(hsl.present_lightness, hsl.target_lightness),
                update_power=not onoff_authoritative,
            )
            level = _level(hsl.present_lightness, hsl.target_lightness)
            if level:
                state.hsl_lightness = level
            state.hue = _level(hsl.present_hue, hsl.target_hue)
            state.saturation = _level(hsl.present_saturation, hsl.target_saturation)
            return StatusUpdate(hsl.remaining_ms)
    except MalformedPDUError:
        return None
    return None


class TidCounter:
    """Transaction identifiers for Set messages, counting up separately per destination.

    A node treats a repeated src+dst+TID within 6 s as a retransmission and does not apply it
    again, so a TID is never handed out twice to one destination inside that window.

    The counters live in memory and start at a random TID. The integration keeps one counter
    per network across reloads of its entry, so only a Home Assistant restart starts afresh:
    within 6 s of the last command that has a ~1/256 chance of reusing its TID, an accepted
    risk, since a restart takes longer than 6 s.
    """

    def __init__(
        self, start: int | None = None, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._start = start
        self._clock = clock
        self._last: dict[int, int] = {}
        self._used: dict[int, dict[int, float]] = {}

    def next(self, dst: int) -> int:
        now = self._clock()
        last = self._last.get(dst)
        if last is None:
            last = secrets.randbelow(256) if self._start is None else self._start & 0xFF
        tid = (last + 1) & 0xFF
        used = self._used.setdefault(dst, {})
        if tid in used and now - used[tid] < TID_WINDOW:
            raise MeshError(f"more than 256 commands to 0x{dst:04X} within {TID_WINDOW:g} s")
        used[tid] = now
        self._last[dst] = tid
        return tid


class NodeCommands:
    """Acknowledged commands for one node over the current proxy link.

    Statuses come back through the link's ``on_message`` callback, so the caller's state is
    updated there. These methods only send and wait for the acknowledgement.
    """

    def __init__(self, link: ProxyLink, node: MeshNode, quirks: Quirk, tids: TidCounter) -> None:
        self._link = link
        self._node = node
        self._quirks = quirks
        self._tids = tids

    def _address(self, role: str) -> int:
        return self._node.models.get(role, self._node.unicast)

    def _clamp(self, kelvin: int) -> int:
        return max(self._node.kelvin_min, min(self._node.kelvin_max, kelvin))

    async def _onoff(self, on: bool, transition_ms: int | None = None) -> AccessMessage:
        address = self._address(ROLE_ONOFF)
        access = onoff_set(on, self._tids.next(address), transition_ms=transition_ms)
        return await self._link.request(address, access, OP_ONOFF_STATUS)

    async def turn_on(
        self,
        *,
        currently_on: bool,
        lightness: int | None = None,
        kelvin: int | None = None,
        hue: int | None = None,
        saturation: int | None = None,
        transition_ms: int | None = None,
    ) -> None:
        models = self._node.models
        if lightness is not None and ROLE_LIGHTNESS not in models and ROLE_HSL not in models:
            lightness = None
        if kelvin is not None and not self._node.is_tunable:
            kelvin = None
        if hue is not None and ROLE_HSL not in models:
            hue = saturation = None
        if lightness is None and kelvin is None and hue is None:
            await self._onoff(True, transition_ms)
            return
        if kelvin is not None:
            kelvin = self._clamp(kelvin)
        # A Set while off is ignored by Tuya; a temperature-only Set never turns a light on.
        if not currently_on and (Quirk.ON_BEFORE_SET in self._quirks or lightness is None):
            await self._onoff(True)
        if hue is not None and saturation is not None:
            address = models[ROLE_HSL]
            tid = self._tids.next(address)
            access = hsl_set(
                0xFFFF if lightness is None else lightness,
                hue,
                saturation,
                tid,
                transition_ms=transition_ms,
            )
            await self._link.request(address, access, OP_HSL_STATUS)
        elif lightness is not None and kelvin is not None:
            address = models[ROLE_CTL]
            tid = self._tids.next(address)
            access = ctl_set(lightness, kelvin, tid, transition_ms=transition_ms)
            await self._link.request(address, access, OP_CTL_STATUS)
        elif lightness is not None:
            address = models[ROLE_LIGHTNESS]
            tid = self._tids.next(address)
            access = lightness_set(lightness, tid, transition_ms=transition_ms)
            await self._link.request(address, access, OP_LIGHTNESS_STATUS)
        elif kelvin is not None:
            address = models[ROLE_CTL_TEMP]
            tid = self._tids.next(address)
            access = ctl_temperature_set(kelvin, tid, transition_ms=transition_ms)
            await self._link.request(address, access, OP_CTL_TEMP_STATUS)

    async def turn_off(self, *, transition_ms: int | None = None, onoff_only: bool = False) -> None:
        """Lightness 0 where the node has Lightness; ``onoff_only`` (a switch) forces OnOff."""
        if (
            onoff_only
            or Quirk.OFF_VIA_ONOFF in self._quirks
            or ROLE_LIGHTNESS not in self._node.models
        ):
            await self._onoff(False, transition_ms)
            return
        address = self._node.models[ROLE_LIGHTNESS]
        access = lightness_set(0, self._tids.next(address), transition_ms=transition_ms)
        await self._link.request(address, access, OP_LIGHTNESS_STATUS)

    async def refresh(self) -> int:
        """Ask for OnOff, then CTL (or Lightness). Raises MeshTimeout only if nothing answered."""
        models = self._node.models
        gets: list[tuple[int, bytes, int]] = [
            (self._address(ROLE_ONOFF), onoff_get(), OP_ONOFF_STATUS)
        ]
        if ROLE_CTL in models:
            gets.append((models[ROLE_CTL], ctl_get(), OP_CTL_STATUS))
        if ROLE_HSL in models:
            gets.append((models[ROLE_HSL], hsl_get(), OP_HSL_STATUS))
        elif ROLE_CTL not in models and ROLE_LIGHTNESS in models:
            gets.append((models[ROLE_LIGHTNESS], lightness_get(), OP_LIGHTNESS_STATUS))
        answered = 0
        last_error: MeshTimeout | None = None
        for address, access, opcode in gets:
            try:
                await self._link.request(address, access, opcode)
            except MeshTimeout as err:
                last_error = err
                continue
            answered += 1
        if answered == 0 and last_error is not None:
            raise last_error
        return answered

    async def reset_node(self) -> None:
        """Config Node Reset (DevKey): the node leaves the network and forgets our keys.

        Only its Node Reset Status proves it did; without one this raises MeshTimeout.
        """
        await self._link.request(
            self._node.unicast,
            config_node_reset(),
            OP_NODE_RESET_STATUS,
            dev_key=self._node.dev_key,
        )

    async def identify(self, *, currently_on: bool) -> None:
        """Blink lights three times; use Health Attention for plugs.

        A Health Attention acknowledgment does not guarantee a visible indication, so lights
        use Generic OnOff directly. Plugs never blink, since toggling one could switch off
        whatever is plugged in.
        """
        if not self._node.is_light:
            if ROLE_HEALTH not in self._node.models:
                raise ValueError("identify needs Health Attention on a plug")
            await self._link.request(
                self._node.models[ROLE_HEALTH],
                health_attention_set(ATTENTION_SECONDS, ack=True),
                OP_HEALTH_ATTENTION_STATUS,
                timeout=ATTENTION_TIMEOUT,
                attempts=2,
            )
            return
        address = self._address(ROLE_ONOFF)
        on = currently_on
        try:
            for _ in range(BLINKS * 2):
                on = not on
                await self._link.send(address, onoff_set(on, self._tids.next(address), ack=False))
                await asyncio.sleep(BLINK_INTERVAL)
        finally:
            if on != currently_on:  # cut short mid-blink: put the light back as it was
                # Best effort: the cancel or error that got us here is what the caller sees.
                with contextlib.suppress(Exception):
                    tid = self._tids.next(address)
                    await self._link.send(address, onoff_set(currently_on, tid, ack=False))
