# Protocol notes

Where our parsers diverge or interpret the upstream protocol, this is the
record.

## Upstream sources

The canonical Combustion BLE protocol documentation lives at
[`combustion-inc/combustion-documentation`](https://github.com/combustion-inc/combustion-documentation):

- [`probe_ble_specification.rst`](https://github.com/combustion-inc/combustion-documentation/blob/main/probe_ble_specification.rst)
  — probe-direct BLE protocol (advertisements, GATT, UART framing).
- [`meatnet_node_ble_specification.rst`](https://github.com/combustion-inc/combustion-documentation/blob/main/meatnet_node_ble_specification.rst)
  — repeater (Display / Booster) BLE protocol. Includes the 10-byte node UART
  header for writes-through-node, which v0.1 does NOT implement (see
  `docs/architecture.md` → *What's deliberately out of scope*).

We also crib heavily from the upstream MIT-licensed reference SDKs:

- [`combustion-inc/combustion-ios-ble`](https://github.com/combustion-inc/combustion-ios-ble)
  — Swift SDK. Authoritative for prediction-status bit layouts and enum
  semantics (`PredictionState`, `PredictionMode`, `PredictionType`).
- [`combustion-inc/combustion-android-ble`](https://github.com/combustion-inc/combustion-android-ble)
  — Kotlin SDK. Authoritative for UART encoders (`SetPredictionRequest.kt`,
  `SetProbeHighLowAlarmRequest.kt`, `SilenceProbeAlarmsRequest.kt`,
  `MessageType.kt`) and for `ProbeStatus.kt`'s exact byte counts.
- [`legrego/homeassistant-combustion`](https://github.com/legrego/homeassistant-combustion)
  — Python advertisement-only integration. The 13-byte T1–T8 unpacker
  (`from_raw_data` / `from_reversed`) is the cleanest Python reference and
  the algorithm we ported.

## Deviations from the spec

### iOS SDK enum naming over the `.rst` documentation

The `.rst` documentation calls one of the prediction states "Warming". The
iOS SDK calls the same state `cooking`. We follow the **iOS SDK naming**
(see [`src/meat_mcp/ble/prediction.py`](../src/meat_mcp/ble/prediction.py),
`PredictionState.COOKING = 0x02`).

Rationale: when we audit our parser against upstream Swift / Kotlin code we
want enum names to match exactly. A grep for `PredictionState.COOKING`
should hit the same raw value across our code, the iOS SDK, and the
Android SDK. The `.rst` text is human-readable but is not the
implementation reference.

States `0x05`–`0x0E` are documented as reserved; we map them all to
`PredictionState.UNKNOWN` (`0x0F`) rather than failing parsing, mirroring
iOS SDK behavior. This keeps a forward-compatible firmware bump from
breaking parse-and-store.

### Probe Status notification length: 30–94 bytes (Android SDK)

The plan document refers to the Probe Status GATT notification as
"76-byte". The Android SDK's `ProbeStatus.kt` lays out an authoritative
table whose sections sum to **94 bytes** when all optional trailing fields
are present. Our parser
([`src/meat_mcp/ble/probe_status.py`](../src/meat_mcp/ble/probe_status.py))
follows the Android SDK:

```text
offset  bytes  field
  0       4    minSequenceNumber                  (LE u32)
  4       4    maxSequenceNumber                  (LE u32)  -- 8 bytes log range
  8      13    temperatures (T1..T8 packed)
 21       1    Mode/ID byte (mode + color + probe-id)
 22       1    Battery + Virtual Sensors byte
 23       7    Prediction Status block            -- 30 bytes through here
 30      10    Food Safe Data
 40       8    Food Safe Status                   -- 48 bytes through here
 48       1    Overheating bitfield
 49       1    Thermometer Preferences            -- 50 bytes through here
 50      22    High Alarms (11 sensors x 2 bytes)
 72      22    Low Alarms                         -- 94 bytes total
```

The parser accepts any length in `[30, 94]` — older firmwares omit the
trailing optional sections, and the iOS SDK accepts the 30-byte minimum
core. Synthetic fixtures of either size parse cleanly. Lengths outside
that range raise `ProtocolError` with the offset and observed length.

We deliberately do NOT replicate Android's
`OverheatingSensors.fromTemperatures` repeater-firmware sanity check — it's
a workaround for repeater firmware ≤2.2.0, and v0.1 only talks
probe-direct. Repeating it would couple unrelated fields and make the
parser harder to test in isolation.

### Serial endianness: little-endian u32 → 8-char uppercase hex

Bluetooth Manufacturer Specific Data is little-endian on the wire. The
Combustion vendor ID `0x09C7` arrives as bytes `0xC7 0x09`. The 4-byte
serial (offsets 3–6 in the 25-byte advertisement) is also little-endian:

```python
serial_int = int.from_bytes(data[3:7], "little")
serial = f"{serial_int:08X}"   # canonical 8-char uppercase hex
```

We canonicalise the serial as **8-char uppercase hex of the LE u32**
everywhere it appears — config, SQLite, MCP tool args, log lines. The
encoder roundtrips by writing `serial_int.to_bytes(4, "little")` back into
the right slice.

This matters because the U4 scanner filters on vendor ID `0x09C7` and the
parser must reconstruct the 16-bit value with the same byte order. The
mismatch is documented inline in
[`src/meat_mcp/ble/advertisement.py`](../src/meat_mcp/ble/advertisement.py)
so it can't fail silently.

### Out-of-range writes hard-reject, never clamp

The previous draft of our UART encoders applied silent clamping at `0x3FF`
(the 10-bit set-point ceiling) with a warning log. That was a security
finding from the planning review pass: silent clamps are exactly what an
LLM ignores. The MCP layer rejects out-of-range temperatures at
`[0, 110]` °C for `set_target` and `[-20, 250]` °C for `set_alarms`
**before any socket call**, and the daemon's UART encoder also raises
`OutOfRangeError` rather than producing a clamped frame. Both layers
reject; defense in depth. See `SET_TARGET_MIN_C` / `SET_TARGET_MAX_C` /
`SET_ALARMS_MIN_C` / `SET_ALARMS_MAX_C` in
[`src/meat_mcp/mcp_server/server.py`](../src/meat_mcp/mcp_server/server.py).

### UART CRC: CRC-16-CCITT-FALSE

The probe-direct UART frame is:

```text
0xCA 0xFE | CRC-16-CCITT (LE) | msg_type | payload_len | payload
```

CRC parameters: poly `0x1021`, init `0xFFFF`, no reflection, XOR-out `0`
(CRC-16-CCITT-FALSE). Stored little-endian at offsets 2–3. CRC input is
the message-type byte through the end of the payload.

This is straight from the upstream `.rst` and matches the Android SDK; we
note it here only because "CRC-CCITT" without the variant is ambiguous in
the wider world.

### Manufacturer data byte-order subtlety

Bluetooth Manufacturer Specific Data is little-endian on the wire,
including the Company ID prefix. Combustion's vendor ID is `0x09C7`, so
the wire bytes are `0xC7 0x09`. Several reference Python parsers
disagreed on whether to slice the 25-byte payload before or after that
prefix — we accept the manufacturer-data slice already-trimmed (which is
how `bleak` hands it to us via `AdvertisementData.manufacturer_data[0x09C7]`),
so our 25-byte expected length starts at the product-type byte, not the
vendor ID.

This is a parser-side convention; if you're reading captured raw bytes
straight off `nrfsniffer` or similar, the first two bytes will be the
vendor ID prefix and the total wire payload is 27 bytes.

## Things we're tracking but don't fix in v0.1

- **`session_id` stability across non-battery BLE reconnects** (ADV-2 in
  the planning doc). The Combustion spec doesn't prove `session_id`
  rotates *only* on battery swap. RF-induced disconnects, deep-sleep
  wakeup, OTA, watchdog reset could plausibly bump it. If unstable, the
  cook segmenter fragments cooks and the milestone-duplication path
  (ADV-1) fires under conditions not modeled. We're capturing
  `session_id` behavior empirically as we collect fixtures and will
  document the finding here as it lands.
- **Manufacturer-ID byte order in fixture capture.** Our parser tests
  assume `0x09C7` arrives as `C7 09`. If a captured fixture fails parse
  with "vendor mismatch", first sanity-check the byte order before
  assuming a parser bug.

## Adding a new fixture

Captured BLE fixtures live under `tests/fixtures/` with a magic-header
provenance declaration:

- `MEAT_FIXTURE_SANITIZED_V1\n` — serial bytes replaced with `00 11 22 33`,
  timestamp fields not load-bearing zeroed. **Default.** Safe to commit.
- `MEAT_FIXTURE_RAW_V1\n` — original serial preserved. **Gitignored.**
  Used for personal debugging only; CI guard refuses to land them.

Fixture-capture procedure is documented in `CONTRIBUTING.md`; the capture
tool sanitizes by default and writes `--keep-serial` outputs into
`tests/fixtures/raw/` (also gitignored). The CI guard
`tests/test_fixtures_sanitized.py` opens every committed fixture and
asserts both the magic header and the placeholder serial bytes — a
contributor cannot accidentally commit a raw fixture.
