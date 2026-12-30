import asyncio
import threading
import unittest
from unittest.mock import patch

from relay.herdr_relay import herdr, state


class OfflineDiscoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hosts = [{"id": name, "display_name": name, "power": {}, "ssh": {"target": name},
                       "readiness_timeout_seconds": 30} for name in ("awake", "asleep")]
        self.enterContext(patch.object(herdr, "configured_host_records", return_value=self.hosts))
        self.enterContext(patch.object(state, "known_pane_keys", set()))
        self.enterContext(patch.object(state, "offline_checks", {}, create=True))
        self.wake = self.enterContext(patch.object(state, "poll_wakeup", asyncio.Event()))
        self.ready = False
        self.calls = []

        def discover(*, remote, host_id, host):
            self.calls.append(host_id)
            if host_id == "asleep" and not self.ready:
                return [], False
            return [{"host_id": host_id, "pane_id": "p"}], True

        self.enterContext(patch.object(herdr, "get_agents_from_host", side_effect=discover))

    async def test_offline_ssh_check_cannot_block_ready_hosts_or_multiply_on_refresh(self):
        agents, hosts = await herdr.get_all_agents()
        self.assertEqual([h["status"] for h in hosts], ["ready", "offline"])
        self.assertEqual(len(agents), 1)
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def slow(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            return release.wait(3)

        with patch.object(herdr, "run_ssh_checked", side_effect=slow) as ssh:
            try:
                for _ in range(3):
                    self.assertEqual(await asyncio.wait_for(herdr.get_all_agents(), 1), (agents, hosts))
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual(self.calls.count("awake"), 4)
                self.assertEqual(self.calls.count("asleep"), 1)
                self.assertEqual(ssh.call_count, 1)
                self.assertFalse(self.wake.is_set())
            finally:
                release.set()
            await asyncio.wait_for(self.wake.wait(), 1)
        self.ready = True
        agents, hosts = await herdr.get_all_agents()
        self.assertEqual([h["status"] for h in hosts], ["ready", "ready"])
        self.assertEqual(len(agents), 2)
        self.assertFalse(state.offline_checks)

    async def test_new_pane_forces_full_discovery_even_during_an_offline_check(self):
        await herdr.get_all_agents()
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def slow(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            return release.wait(3)

        with patch.object(herdr, "run_ssh_checked", side_effect=slow):
            try:
                await herdr.get_all_agents()
                await asyncio.wait_for(entered.wait(), 1)
                task = state.offline_checks["asleep", "asleep"]
                self.ready = True
                state.known_pane_keys.add(("asleep", "p"))
                agents, _ = await herdr.get_all_agents()
                self.assertEqual(len(agents), 2)
            finally:
                release.set()
            await task
        self.assertFalse(state.offline_checks)
        self.assertFalse(self.wake.is_set())

    async def test_offline_checks_leave_capacity_for_healthy_hosts(self):
        slots = asyncio.Semaphore(2)
        with patch.object(state, "offline_slots", slots), patch.object(herdr, "run_ssh_checked", return_value=False) as ssh:
            async with slots, slots:
                await herdr.get_all_agents()
                agents, _ = await asyncio.wait_for(herdr.get_all_agents(), 1)
                self.assertEqual(len(agents), 1)
                ssh.assert_not_called()
            await state.offline_checks["asleep", "asleep"]
            ssh.assert_called_once()

    async def test_slow_login_keeps_its_budget_and_background_checks_rearm(self):
        await herdr.get_all_agents()
        key = ("asleep", "asleep")
        with patch.object(herdr, "run_ssh_checked", side_effect=[False, OSError(), True]) as ssh:
            for _ in range(3):
                await herdr.get_all_agents()
                await asyncio.sleep(0)
                task = state.offline_checks.get(key)
                if task:
                    await task
                self.assertEqual(ssh.call_args.kwargs["timeout"], 30)
            self.assertEqual(ssh.call_count, 3)
        self.assertTrue(self.wake.is_set())
        self.assertNotIn(key, state.offline_checks)

    async def test_reachable_host_without_herdr_is_never_skipped(self):
        with patch.object(herdr, "get_agents_from_host", return_value=([], {"ssh_reachable": True})) as poll:
            for _ in range(2):
                _, hosts = await herdr.get_all_agents()
                self.assertTrue(all(h["status"] == "herdr_unavailable" for h in hosts))
            self.assertEqual(poll.call_count, 4)
