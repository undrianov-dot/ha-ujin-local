# UJIN Local 0.4.3

## Command acknowledgment and rapid controls

- Commands to one device now wait in a FIFO queue instead of immediately failing
  with "Another UJIN command ... is awaiting acknowledgement". Other devices have
  independent queues. Cancelled unsent commands are never transmitted later.
- Accept explicit reported values even when firmware does not echo the request
  identifier. Cached values and unrelated heartbeats cannot confirm a command.
- Prefer the native command field over legacy temperature aliases. Contradictory
  values cannot be overridden by a matching ACK identifier. Known late command
  echoes do not confirm a newer request.
- Generate distinct session command identifiers, handle binary boolean/0/1
  encodings, reject non-finite numeric confirmations and clean up failed commands.
- Includes the previously merged per-device connection indicators and immediate
  persistence of management-port changes.

## Safety and verification

57 isolated tests pass, including 18 new command/queue regression tests.
No physical setpoint, inversion, relay or valve action was tested by the agent.
The confirmation timeout remains 5 seconds after transmission. Commands are not
automatically retried. A missing confirmation is still an error and does not
prove the device rejected the command; inspect reported/physical state before
repeating a failed operation. Telemetry without a matching identifier cannot
prove the age of every UDP datagram.

Restart Home Assistant after updating. Existing entity IDs and configured
thermostat settings are preserved; installing sends no device commands.
For rollback, reinstall v0.4.2 and restart HA. Do not remove the config entry.
