"""Local only. Run python -m unittest discover -s tests -p test_portal_capacity.py."""
import asyncio
import unittest

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.exc import TimeoutError as PoolTimeout

from portal_capacity import install_capacity


class CapacityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = FastAPI()
        install_capacity(app)
        app.add_middleware(CORSMiddleware, allow_origins=["*"])
        self.release = asyncio.Event()
        self.started = asyncio.Queue()
        self.calls = []

        @app.get("/api/work")
        @app.get("/api/student/notifications/head")
        async def slow():
            self.started.put_nowait(True)
            await self.release.wait()

        @app.post("/api/student/exam/7/save")
        @app.post("/api/auth/login")
        @app.get("/health")
        async def fast():
            self.calls.append(1)
            return {"ok": True}

        @app.get("/api/db")
        async def no_connection():
            raise PoolTimeout("private diagnostics")

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://test", headers={"Origin": "http://local"})
        self.addAsyncCleanup(self.client.aclose)
        self.work = []

    async def asyncTearDown(self):
        self.release.set()
        await asyncio.gather(*self.work, return_exceptions=True)

    async def fill(self, url, count):
        for _ in range(count):
            self.work.append(asyncio.create_task(self.client.get(url)))
            await asyncio.wait_for(self.started.get(), 2)

    async def test_reserved_capacity_and_recovery(self):
        poll = "/api/student/notifications/head"
        await self.fill(poll, 6)
        await self.fill("/api/work", 12)
        extra = await self.client.get(poll)
        self.assertEqual(extra.status_code, 429)
        self.assertIn("retry-after", extra.headers)
        self.assertEqual((await self.client.get("/health")).status_code, 200)
        for path in ("/api/auth/login", "/api/student/exam/7/save"):
            self.assertEqual((await self.client.post(path)).status_code, 200)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual((await self.client.get("/api/work")).status_code, 503)
        self.assertTrue(self.started.empty())  # neither rejection entered the handler
        self.release.set()
        for reply in await asyncio.gather(*self.work):
            self.assertEqual(reply.status_code, 200)
        self.assertEqual((await self.client.get(poll)).status_code, 200)

    async def test_cancelled_requests_release_permits(self):
        await self.fill("/api/work", 18)
        waiting = asyncio.create_task(self.client.get("/api/student/notifications/head"))
        await asyncio.sleep(0)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        for task in self.work:
            task.cancel()
        await asyncio.gather(*self.work, return_exceptions=True)
        await self.fill("/api/student/notifications/head", 6)

    async def test_pool_timeout_keeps_cors_and_does_not_leak_details(self):
        reply = await self.client.get("/api/db")
        self.assertEqual(reply.status_code, 503)
        self.assertEqual(reply.headers["cache-control"], "no-store")
        self.assertEqual(reply.headers["access-control-allow-origin"], "*")
        self.assertIn("retry-after", reply.headers)
        self.assertNotIn("private", reply.text)
        self.assertEqual((await self.client.get("/health")).status_code, 200)
