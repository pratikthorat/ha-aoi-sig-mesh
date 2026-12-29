"""Vendor behaviour flags, keyed by (CID, PID). A CID-only entry (PID None) is a wildcard."""

from __future__ import annotations

import enum


class Quirk(enum.Flag):
    NONE = 0
    OFF_VIA_ONOFF = enum.auto()  # turn off with Generic OnOff OFF instead of Lightness 0
    ON_BEFORE_SET = enum.auto()  # a Lightness/CTL Set while off is ignored: send OnOff ON first
    IGNORE_VENDOR_OPCODES = enum.auto()  # drop vendor messages (Tuya time requests) quietly
    POWER_FROM_ONOFF = enum.auto()  # lightness reports retain the set level while off


CID_TUYA = 0x07D0

_TUYA_DEFAULT = Quirk.OFF_VIA_ONOFF | Quirk.ON_BEFORE_SET | Quirk.IGNORE_VENDOR_OPCODES
QUIRKS: dict[tuple[int, int | None], Quirk] = {
    (CID_TUYA, None): _TUYA_DEFAULT,
    (CID_TUYA, 0x0300): _TUYA_DEFAULT | Quirk.POWER_FROM_ONOFF,
}

VENDOR_OPCODE_MIN = 0xC00000


def quirks_for(cid: int | None, pid: int | None) -> Quirk:
    """Flags for a node: an exact (CID, PID) entry wins over the CID wildcard."""
    if cid is None:
        return Quirk.NONE
    if pid is not None and (cid, pid) in QUIRKS:
        return QUIRKS[(cid, pid)]
    return QUIRKS.get((cid, None), Quirk.NONE)


def is_vendor_opcode(opcode: int) -> bool:
    """3-byte opcodes belong to vendor models."""
    return opcode >= VENDOR_OPCODE_MIN
