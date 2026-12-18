import asyncio
import importlib.util
import threading
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("identity_service_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "identity_service.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class IdentityServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_cancellation_does_not_release_lock(self):
        service = module.IdentityService()
        started, release = threading.Event(), threading.Event()
        order = []
        def first():
            started.set()
            release.wait(5)
            order.append("first")
        task = asyncio.create_task(service.call(first))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        second = asyncio.create_task(service.call(lambda: order.append("second")))
        await asyncio.sleep(0.05)
        try:
            self.assertEqual(order, [])
        finally:
            release.set()
            await asyncio.gather(task, second, return_exceptions=True)
        self.assertEqual(order, ["first", "second"])

    async def test_cancelled_worker_finishes_before_next_operation(self):
        service = module.IdentityService()
        started, release = threading.Event(), threading.Event()
        order = []

        def first():
            started.set()
            release.wait(5)
            order.append("first")

        task = asyncio.create_task(service.call(first))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        second = asyncio.create_task(service.call(lambda: order.append("second")))
        await asyncio.sleep(0.01)
        self.assertEqual(order, [])
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await second
        self.assertEqual(order, ["first", "second"])
