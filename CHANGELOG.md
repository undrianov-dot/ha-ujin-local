# Changelog

## 0.4.3

- Serialize commands per device instead of rejecting rapid follow-up calls.
  Freeze queued values, skip cancelled waiters and keep different devices
  independent. Do not retry physical commands automatically.
- Preserve native setpoint priority when validating command telemetry. Cached
  values and heartbeats cannot confirm commands, and explicit contradictions
  cannot be overridden by a matching ACK identifier.
- Use distinct session command IDs and reject known late command echoes.
- Compare boolean/0/1 encodings only for known binary control fields; reject
  non-finite numeric confirmations. Clean up pending state on payload-build errors.
- Add 18 synthetic command regressions, including cancellation, queue shutdown,
  real timeouts and old/contradictory responses. No equipment actuation tested.

## 0.4.2

- Add the native Potato thermostat relay-inversion configuration switch, only
  when the exact `rele-inv` signal is received. Unknown or stale settings cannot
  be written; discovery never sends commands. Persist reported inversion values
  across restarts without optimistically changing state after a command ACK.
- Add a separate Home Assistant connection entity for every UJIN device.
- Save advertised management-port changes immediately instead of waiting for
  the normal measurement persistence interval.
- Require a pending setpoint command to show a real state transition (or
  unchanged target) after it is sent, preventing stale UDP telemetry from
  falsely confirming firmware that omits `uniq_id`.
- Keep known entity values available during UDP outages; the leak controller's
  separate connection entity still reports whether its heartbeat is recent.
- Throttle persistence of `last_seen` updates to five minutes while saving
  device metadata and critical signal changes immediately.
- Recursively redact nested secret fields in diagnostics.
- Always clear and cancel pending command futures after send errors or cancellation.
- Accept a command response that reports the requested signal value even when
  firmware omits `uniq_id`; unrelated or stale values still time out.

## 0.4.1

- Persist leak, water-valve, relay and input states across restarts. Critical
  state changes bypass the normal 30-second measurement persistence throttle.
- Add a separate controller connection indicator. Receiving a heartbeat no
  longer has to be confused with receiving the valve/leak state.
- Add an absolute temperature-setpoint number control to every thermostat,
  with a 1 degree Celsius step and the existing 5-40 degree safety range.
- Share the acknowledged setpoint command between climate and number controls;
  failed commands do not change the displayed or persisted target.
- Mark cached leak readings unavailable when the device heartbeat expires.

## 0.3.1

- Restore the complete constants module after the 0.3.0 packaging error.

## 0.3.0

- Enable target-temperature controls for Potato thermostats that only publish the current `term` value.
- Send the local `reg-term` management command when firmware does not advertise a writable setpoint signal.
- Keep the last acknowledged setpoint visible in Home Assistant.
