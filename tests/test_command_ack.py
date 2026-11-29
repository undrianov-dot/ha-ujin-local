"""Command regressions using synthetic datagrams, never real equipment."""

import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_entities as runtime


SERIAL = 4187268204
hub_module = runtime.hub_module


class CommandAckTests(unittest.IsolatedAsyncioTestCase):
    def make_hub(self):
        return runtime.RuntimeTests.make_hub(self)[0]

    def receive(self, hub, values, unique_id=None, serial=SERIAL):
        packet = {"id": serial, "data": values}
        if unique_id is not None:
            packet["uniq_id"] = unique_id
        hub.handle_datagram(json.dumps(packet).encode(), ("192.168.1.27", 30300))

    async def start_command(self, hub, changes):
        task = asyncio.create_task(hub.async_send_changes(SERIAL, changes))
        await asyncio.sleep(0)
        return task

    async def finish_tasks(self, *tasks):
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_same_device_commands_wait_instead_of_rejecting(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        first = await self.start_command(hub, {"treg": 13})
        second = await self.start_command(hub, {"treg": 14})
        try:
            self.assertEqual(len(sent), 1)
            self.assertFalse(second.done(), "Queued command must not be rejected")
            self.receive(hub, {"treg": 13}, sent[0]["uniq_id"])
            await first
            await asyncio.sleep(0)
            self.assertEqual(len(sent), 2)
            self.receive(hub, {"treg": 14}, sent[1]["uniq_id"])
            await second
            self.assertEqual(hub._pending_commands, {})
        finally:
            await self.finish_tasks(first, second)

    async def test_matching_value_without_ack_id_completes_command(self):
        hub = self.make_hub()
        hub.devices[SERIAL].signals["treg"] = 12
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        task = await self.start_command(hub, {"treg": 13})
        try:
            self.receive(hub, {"treg": "13"})
            await task
            self.assertEqual(hub.devices[SERIAL].signals["treg"], "13")
        finally:
            await self.finish_tasks(task)

    async def test_cached_target_and_heartbeat_cannot_confirm(self):
        hub = self.make_hub()
        hub.devices[SERIAL].signals["treg"] = 13
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        task = await self.start_command(hub, {"treg": 13})
        try:
            self.receive(hub, {"rssi": -55})
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"treg": 13})
            await task
        finally:
            await self.finish_tasks(task)

    async def test_conflicting_exact_target_beats_matching_alias(self):
        hub = self.make_hub()
        hub.devices[SERIAL].signals = {"treg": 12, "reg-term": 14}
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        task = await self.start_command(hub, {"treg": 14})
        try:
            self.receive(hub, {"treg": 12, "reg-term": 14})
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"treg": 14, "reg-term": 30})
            await task
        finally:
            await self.finish_tasks(task)

    async def test_secondary_alias_cannot_confirm_known_native_target(self):
        hub = self.make_hub()
        hub.devices[SERIAL].signals = {"treg": 12, "reg-term": 14}
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        task = await self.start_command(hub, {"treg": 14})
        try:
            self.receive(hub, {"reg-term": 14})
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"treg": 14})
            await task
        finally:
            await self.finish_tasks(task)

    async def test_ack_id_with_explicit_wrong_value_is_not_success(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        task = await self.start_command(hub, {"treg": 14})
        try:
            self.receive(hub, {"treg": 12}, sent[0]["uniq_id"])
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"treg": 14}, sent[0]["uniq_id"])
            await task
        finally:
            await self.finish_tasks(task)

    async def test_same_clock_tick_commands_have_different_ids(self):
        hub = self.make_hub()
        sent = []
        def send(payload, address):
            command = json.loads(payload)
            sent.append(command)
            asyncio.get_running_loop().call_soon(
                self.receive, hub, {"treg": command["treg"]}, command["uniq_id"]
            )
        hub.transport = SimpleNamespace(sendto=send)
        with patch.object(hub_module.time, "time_ns", return_value=123_000_000):
            await hub.async_send_changes(SERIAL, {"treg": 13})
            await hub.async_send_changes(SERIAL, {"treg": 14})
        self.assertNotEqual(sent[0]["uniq_id"], sent[1]["uniq_id"])

    async def test_build_error_leaves_no_pending_command(self):
        hub = self.make_hub()
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        with self.assertRaises(TypeError):
            await hub.async_send_changes(SERIAL, {"treg": object()})
        self.assertEqual(hub._pending_commands, {})

    async def test_binary_relay_echo_accepts_bool_not_unknown(self):
        hub = self.make_hub()
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        task = await self.start_command(hub, {"rele-inv": 1})
        try:
            self.receive(hub, {"rele-inv": "unknown"})
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"rele-inv": True})
            await asyncio.wait_for(task, 0.1)
        finally:
            await self.finish_tasks(task)

    async def test_real_timeout_is_still_an_error(self):
        hub = self.make_hub()
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        with patch.object(hub_module, "COMMAND_ACK_TIMEOUT", timedelta(milliseconds=2)):
            with self.assertRaisesRegex(RuntimeError, "did not confirm"):
                await hub.async_send_changes(SERIAL, {"treg": 14})
        self.assertEqual(hub._pending_commands, {})

    async def test_cancelled_waiter_never_sends_and_next_command_runs(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        first = await self.start_command(hub, {"treg": 13})
        abandoned = await self.start_command(hub, {"treg": 14})
        last = await self.start_command(hub, {"treg": 15})
        try:
            abandoned.cancel()
            await asyncio.gather(abandoned, return_exceptions=True)
            self.receive(hub, {"treg": 13}, sent[0]["uniq_id"])
            await first
            await asyncio.sleep(0)
            self.assertEqual([p["treg"] for p in sent], [13, 15])
            self.receive(hub, {"treg": 15}, sent[1]["uniq_id"])
            await last
        finally:
            await self.finish_tasks(first, abandoned, last)

    async def test_cancelled_inflight_releases_device_queue(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        first = await self.start_command(hub, {"treg": 13})
        second = await self.start_command(hub, {"treg": 14})
        try:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            await asyncio.sleep(0)
            self.assertEqual([p["treg"] for p in sent], [13, 14])
            self.receive(hub, {"treg": 14}, sent[1]["uniq_id"])
            await second
            self.assertEqual(hub._pending_commands, {})
        finally:
            await self.finish_tasks(first, second)

    async def test_other_device_is_not_blocked(self):
        hub = self.make_hub()
        other_serial = SERIAL + 1
        hub.devices[other_serial] = hub_module.UjinDevice(
            other_serial, "ujin-potato-trm-m1", "192.168.1.28", token="dummy"
        )
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        first = await self.start_command(hub, {"treg": 13})
        other = asyncio.create_task(hub.async_send_changes(other_serial, {"treg": 14}))
        try:
            await asyncio.sleep(0)
            self.assertEqual(len(sent), 2)
            self.receive(hub, {"treg": 14}, sent[1]["uniq_id"], other_serial)
            await other
            self.assertFalse(first.done())
            self.receive(hub, {"treg": 13}, sent[0]["uniq_id"])
            await first
        finally:
            await self.finish_tasks(first, other)

    async def test_timeout_releases_queue_without_retrying_failed_command(self):
        hub = self.make_hub()
        sent = []
        def send(payload, address):
            command = json.loads(payload)
            sent.append(command)
            if command["treg"] == 14:
                asyncio.get_running_loop().call_soon(
                    self.receive, hub, {"treg": 14}, command["uniq_id"]
                )
        hub.transport = SimpleNamespace(sendto=send)
        with patch.object(hub_module, "COMMAND_ACK_TIMEOUT", timedelta(milliseconds=5)):
            first = await self.start_command(hub, {"treg": 13})
            second = await self.start_command(hub, {"treg": 14})
            results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertIsInstance(results[0], RuntimeError)
        self.assertIsNone(results[1])
        self.assertEqual([p["treg"] for p in sent], [13, 14])

    async def test_late_previous_ack_cannot_confirm_new_command(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        first = await self.start_command(hub, {"treg": 13})
        self.receive(hub, {"treg": 13}, sent[0]["uniq_id"])
        await first
        task = await self.start_command(hub, {"treg": 13})
        try:
            self.receive(hub, {"treg": 13}, sent[0]["uniq_id"])
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"treg": 13}, sent[1]["uniq_id"])
            await task
        finally:
            await self.finish_tasks(task)

    async def test_queue_freezes_owner_values_at_submission(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(sendto=lambda p, a: sent.append(json.loads(p)))
        first = await self.start_command(hub, {"treg": 13})
        changes = {"treg": 14}
        second = await self.start_command(hub, changes)
        changes["treg"] = 40
        try:
            self.receive(hub, {"treg": 13}, sent[0]["uniq_id"])
            await first
            await asyncio.sleep(0)
            self.assertEqual(sent[1]["treg"], 14)
            self.receive(hub, {"treg": 14}, sent[1]["uniq_id"])
            await second
        finally:
            await self.finish_tasks(first, second)

    async def test_stopping_hub_does_not_send_waiting_commands(self):
        hub = self.make_hub()
        sent = []
        hub.transport = SimpleNamespace(
            sendto=lambda p, a: sent.append(json.loads(p)), close=lambda: None
        )
        first = await self.start_command(hub, {"treg": 13})
        second = await self.start_command(hub, {"treg": 14})
        await hub.async_stop()
        results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertIsInstance(results[1], RuntimeError)
        self.assertEqual(len(sent), 1)
        self.assertEqual(hub._pending_commands, {})

    async def test_boolean_temperature_is_not_numeric_confirmation(self):
        hub = self.make_hub()
        hub.transport = SimpleNamespace(sendto=lambda *a: None)
        task = await self.start_command(hub, {"treg": 1})
        try:
            self.receive(hub, {"treg": True})
            self.assertFalse(hub._pending_commands[SERIAL][1].done())
            self.receive(hub, {"treg": 1})
            await task
        finally:
            await self.finish_tasks(task)


if __name__ == "__main__":
    unittest.main()
