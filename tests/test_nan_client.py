import base64
import importlib.util
import json
import asyncio
import threading
import io
import urllib.error
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

spec = importlib.util.spec_from_file_location("nan_client_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_client.py")
nan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nan)
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")


class NanClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_usage_is_read_only_sanitized_and_rejects_bad_values(self):
        client = nan.NanClient(AsyncMock(return_value="secret"))
        with patch.object(nan, "_usage_request", return_value={"credits": {"allowance": 100, "used": 2.5, "remaining": 97.5, "pack_credits": 0, "secret": "do not retain"}}):
            self.assertEqual(await client.provider_usage(), {"allowance": 100, "used": 2.5, "remaining": 97.5, "pack_credits": 0})
        with patch.object(nan, "_usage_request", return_value={"credits": {"allowance": 100, "used": float("nan"), "remaining": 97, "pack_credits": 0}}):
            with self.assertRaises(nan.NanError):
                await client.provider_usage()

    async def test_policy_blocks_token_access_and_transport(self):
        provider, transport = AsyncMock(), AsyncMock()
        client = nan.NanClient(provider, transport)
        with self.assertRaises(nan.NanError):
            await client.analyze("qwen3.6", PNG)
        provider.assert_not_awaited()
        transport.assert_not_awaited()

    async def test_request_contains_only_image_and_no_secret_in_error(self):
        provider = AsyncMock(return_value="secret-token")
        transport = AsyncMock(side_effect=RuntimeError("secret-token private-image"))
        client = nan.NanClient(provider, transport)
        with self.assertRaises(nan.NanError) as error:
            await client.analyze("gemma4", PNG, authorized=True)
        self.assertNotIn("secret-token", str(error.exception))
        request = transport.await_args.args[0]
        self.assertEqual(request["model"], "gemma4")
        self.assertEqual(request["response_format"]["type"], "json_schema")
        self.assertIn("JSON", request["messages"][0]["content"][0]["text"])
        self.assertTrue(request["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_paid_fallback_uses_json_object_without_tools(self):
        request = nan.build_request("deepseek-v4-flash", PNG)
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["max_completion_tokens"], 3000)
        self.assertNotIn("max_tokens", request)
        self.assertNotIn("tools", request)

    async def test_accepts_json_and_rejects_truncated_or_nonobject_response(self):
        provider = AsyncMock(return_value="synthetic")
        transport = AsyncMock(return_value={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"winner": "blue"})}}]})
        client = nan.NanClient(provider, transport)
        self.assertEqual((await client.analyze("qwen3.6", PNG, authorized=True))["winner"], "blue")
        transport.return_value["choices"][0]["finish_reason"] = "length"
        with self.assertRaises(nan.NanError):
            await client.analyze("qwen3.6", PNG, authorized=True)

    async def test_invalid_images_do_not_request_token(self):
        provider = AsyncMock()
        with self.assertRaises(ValueError):
            await nan.NanClient(provider).analyze("gemma4", b"not an image", authorized=True)
        provider.assert_not_awaited()
        with self.assertRaises(ValueError):
            nan.image_type(b"\x89PNG\r\n\x1a\nnot-a-real-png")
        with self.assertRaises(ValueError):
            nan.image_type(PNG[:16] + b"\x00\x01\x00\x00" + PNG[20:])

    async def test_global_shared_token(self):
        bot = type("Bot", (), {"get_shared_api_tokens": AsyncMock(return_value={"api_key": "synthetic"})})()
        self.assertEqual(await nan.red_token_provider(bot)(), "synthetic")
        bot.get_shared_api_tokens.assert_awaited_once_with("nan")

    async def test_model_capability_probe_fails_closed(self):
        provider = AsyncMock(return_value="synthetic")
        catalog = AsyncMock(return_value={"data": [{"id": "custom", "supports_vision": True, "supports_response_schema": True, "supports_none_reasoning_effort": True}]})
        transport = AsyncMock(return_value={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})
        client = nan.NanClient(provider, transport, catalog)
        with self.assertRaises(nan.NanError):
            await client.analyze("custom", PNG, authorized=True)
        await client.verify_models(["custom"])
        await client.analyze("custom", PNG, authorized=True)
        self.assertEqual(transport.await_args.args[0]["response_format"]["type"], "json_schema")
        catalog.return_value["data"][0]["supports_vision"] = False
        with self.assertRaises(nan.NanError):
            await client.verify_models(["custom"])
        with self.assertRaises(nan.NanError):
            await client.analyze("custom", PNG, authorized=True)

    def test_quota_errors_are_not_retryable(self):
        quota = urllib.error.HTTPError("https://example.test", 429, "limit", {}, io.BytesIO(b'{"error":{"code":"insufficient_quota"}}'))
        rate = urllib.error.HTTPError("https://example.test", 429, "limit", {}, io.BytesIO(b'{"error":{"code":"rate_limit_exceeded"}}'))
        self.assertFalse(nan._http_error(quota).retryable)
        self.assertTrue(nan._http_error(rate).retryable)

    async def test_repeated_cancellation_waits_for_http_thread(self):
        started, release = threading.Event(), threading.Event()
        def fake_request(payload, token):
            started.set()
            release.wait(3)
            return {"choices": []}
        with patch.object(nan, "_request", fake_request):
            task = asyncio.create_task(nan.NanClient._default_transport({}, "synthetic"))
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
