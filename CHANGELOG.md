# Changelog

## Unreleased

- Keep Tuya PID 0x0300 lights off in Home Assistant when they report their stored brightness.

## 0.1.0

First release.

- Lights (on/off, brightness, colour temperature, transitions) and plugs over Bluetooth SIG Mesh, through one proxy connection per network.
- Create a network, import from nRF Mesh, or move from Tuya BLE Mesh without re-pairing.
- Add factory-reset devices from Bluetooth discovery or Add device. Manage device: change type, run setup again, reset and remove.
- Signal strength, connected-via and last-seen sensors; identify and reconnect buttons; repairs; diagnostics without keys.
- Tested on Home Assistant 2026.5 and 2026.10, with no deprecated calls.
