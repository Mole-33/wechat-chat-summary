import io
import json
import socket
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from config import PROVIDER_DEFAULTS
from core.ai_client import APIClientError, CompatibleAIClient, _endpoint
from core.secure_settings import SettingsStore


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class TestCompatibleAIClient(unittest.TestCase):
    def test_endpoint_accepts_base_or_full_endpoint(self):
        self.assertEqual(_endpoint("https://api.siliconflow.cn/v1", "models"), "https://api.siliconflow.cn/v1/models")
        self.assertEqual(_endpoint("https://api.example/v1/chat/completions", "models"), "https://api.example/v1/models")
        self.assertEqual(_endpoint("https://api.example/v1/models", "chat/completions"), "https://api.example/v1/chat/completions")

    def test_endpoint_rejects_api_key(self):
        with self.assertRaisesRegex(APIClientError, "不能填写 API Key"):
            _endpoint("sk-secret", "models")

    def test_siliconflow_model_payload(self):
        client = CompatibleAIClient({"base_url": "https://api.siliconflow.cn/v1", "api_key": "test"})
        with patch.object(client.opener, "open", return_value=_Response({"data": [{"id": "Qwen/Test"}]})):
            self.assertEqual(client.list_models(), ["Qwen/Test"])

    def test_minimax_model_payload_uses_official_domestic_endpoint(self):
        client = CompatibleAIClient({
            "kind": "minimax", "base_url": PROVIDER_DEFAULTS["minimax"]["base_url"],
            "api_key": "test",
        })
        with patch.object(client.opener, "open", return_value=_Response({"data": [{"id": "MiniMax-M3"}]})):
            self.assertEqual(client.list_models(), ["MiniMax-M3"])
        self.assertEqual(PROVIDER_DEFAULTS["minimax"]["base_url"], "https://api.minimax.cn/v1")

    def test_minimax_m3_disables_thinking_for_direct_json_output(self):
        client = CompatibleAIClient({
            "kind": "minimax", "base_url": "https://api.minimax.cn/v1",
            "api_key": "test", "model": "MiniMax-M3",
        })
        captured = {}

        def respond(request, **_kwargs):
            captured.update(json.loads(request.data.decode("utf-8")))
            return _Response({"choices": [{"message": {"content": "{}"}}]})

        with patch.object(client.opener, "open", side_effect=respond):
            client.chat("system", "user")
        self.assertEqual(captured["thinking"], {"type": "disabled"})

    def test_siliconflow_web_console_url_is_replaced_with_official_api(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            profile = store.upsert_provider({
                "kind": "siliconflow",
                "base_url": "https://cloud.siliconflow.cn/chat/completions",
                "api_key": "secret",
            })
            self.assertEqual(profile["base_url"], PROVIDER_DEFAULTS["siliconflow"]["base_url"])

    def test_builtin_provider_ignores_submitted_api_address(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            profile = store.upsert_provider({
                "kind": "openai", "base_url": "http://127.0.0.1:9", "api_key": "secret",
            })
            self.assertEqual(profile["base_url"], PROVIDER_DEFAULTS["openai"]["base_url"])

    def test_minimax_builtin_ignores_submitted_api_address(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            profile = store.upsert_provider({
                "kind": "minimax", "base_url": "http://127.0.0.1:9", "api_key": "secret",
            })
            self.assertEqual(profile["base_url"], PROVIDER_DEFAULTS["minimax"]["base_url"])

    def test_structured_provider_error_is_reported(self):
        client = CompatibleAIClient({
            "kind": "minimax", "base_url": "https://api.minimax.cn/v1",
            "api_key": "test", "model": "MiniMax-M3",
        })
        with patch.object(client.opener, "open", return_value=_Response({
            "base_resp": {"status_code": 1004, "status_msg": "API key 无效"},
        })):
            with self.assertRaisesRegex(APIClientError, "API key 无效"):
                client.chat("system", "user")

    def test_structured_model_list_error_is_reported(self):
        client = CompatibleAIClient({
            "kind": "minimax", "base_url": "https://api.minimax.cn/v1",
            "api_key": "test",
        })
        with patch.object(client.opener, "open", return_value=_Response({
            "base_resp": {"status_code": 1004, "status_msg": "API key 无效"},
        })):
            with self.assertRaisesRegex(APIClientError, "API key 无效"):
                client.list_models()

    def test_model_list_retries_transient_http_error(self):
        client = CompatibleAIClient({"base_url": "https://api.example/v1", "api_key": "test"})
        error = urllib.error.HTTPError(
            "https://api.example/v1/models", 503, "busy", Message(), io.BytesIO(b"busy"),
        )
        with patch.object(client.opener, "open", side_effect=[error, _Response({"data": [{"id": "model-a"}]})]) as opened, patch("core.ai_client.time.sleep"):
            self.assertEqual(client.list_models(), ["model-a"])
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(opened.call_args.kwargs["timeout"], 30)

    def test_timeout_error_is_actionable(self):
        client = CompatibleAIClient({"base_url": "https://api.example/v1", "api_key": "test"})
        with patch.object(client.opener, "open", side_effect=socket.timeout("timed out")), patch("core.ai_client.time.sleep"):
            with self.assertRaisesRegex(APIClientError, "30 秒内没有响应"):
                client.list_models()

    def test_proxy_address_adds_http_scheme(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            store.set_proxy("127.0.0.1:7890")
            self.assertEqual(store.get("proxy_url"), "http://127.0.0.1:7890")

    def test_siliconflow_login_redirect_has_actionable_error(self):
        client = CompatibleAIClient({
            "kind": "siliconflow", "base_url": "https://cloud.siliconflow.cn",
            "api_key": "test", "model": "test-model",
        })
        headers = Message()
        headers["Location"] = "https://accounts.siliconflow.cn/login"
        error = urllib.error.HTTPError(
            "https://cloud.siliconflow.cn/chat/completions", 307, "redirect", headers, io.BytesIO(b""),
        )
        with patch.object(client.opener, "open", side_effect=error):
            with self.assertRaisesRegex(APIClientError, "网页登录页"):
                client.chat("system", "user")

    def test_refused_proxy_has_actionable_error(self):
        client = CompatibleAIClient(
            {"base_url": "https://api.example/v1", "api_key": "test"},
            proxy_url="http://127.0.0.1:7890",
        )
        error = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        with patch.object(client.opener, "open", side_effect=error):
            with self.assertRaisesRegex(APIClientError, "无法连接代理 127.0.0.1:7890"):
                client.list_models()

    def test_misplaced_key_is_encrypted_and_url_repaired(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            profile = store.upsert_provider({"kind": "siliconflow", "base_url": "sk-accidentally-pasted-here"})
            restored = store.provider_with_secret(profile["id"])
            self.assertEqual(restored["base_url"], PROVIDER_DEFAULTS["siliconflow"]["base_url"])
            self.assertEqual(restored["api_key"], "sk-accidentally-pasted-here")
            self.assertNotIn("sk-accidentally-pasted-here", (root / "settings.json").read_text("utf-8"))

    def test_chat_supports_content_block_list(self):
        client = CompatibleAIClient({
            "base_url": "https://api.example/v1", "api_key": "test", "model": "model-a",
        })
        payload = {"choices": [{"message": {"content": [{"type": "text", "text": '{"core_summary":"ok"}'}]}}]}
        with patch.object(client.opener, "open", return_value=_Response(payload)):
            result = client.chat("system", "user")
        self.assertEqual(result["content"], '{"core_summary":"ok"}')

    def test_chat_cancellation_aborts_immediately(self):
        import threading
        from core.ai_client import APIClientCancelledError

        client = CompatibleAIClient({
            "base_url": "https://api.example/v1", "api_key": "test", "model": "model-a",
        })
        cancel_event = threading.Event()
        cancel_event.set()
        with patch.object(client.opener, "open") as opened:
            with self.assertRaises(APIClientCancelledError):
                client.chat("system", "user", cancel_event=cancel_event)
        opened.assert_not_called()

    def test_updater_redirect_handler_rejects_untrusted_host(self):
        import urllib.request
        from core.updater import _AllowedHostRedirectHandler

        handler = _AllowedHostRedirectHandler()
        req = urllib.request.Request("https://github.com/Mole-33/wechat-chat-summary/releases/download/v1.1/a.zip")
        with self.assertRaisesRegex(ValueError, "白名单"):
            handler.redirect_request(req, None, 302, "Found", Message(), "https://evil.example/a.zip")

    def test_transient_ssl_eof_is_retried(self):
        import ssl

        client = CompatibleAIClient({
            "base_url": "https://api.example/v1", "api_key": "test", "model": "model-a",
        })
        with patch.object(
            client.opener,
            "open",
            side_effect=[ssl.SSLEOFError("eof"), _Response({"choices": [{"message": {"content": "ok"}}]})],
        ) as opened, patch("core.ai_client.time.sleep"):
            res = client.chat("system", "user")
        self.assertEqual(res["content"], "ok")
        self.assertEqual(opened.call_count, 2)

    def test_oversized_response_is_rejected(self):
        from core.ai_client import MAX_RESPONSE_BYTES

        class _HugeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size=-1):
                return b"x" * (MAX_RESPONSE_BYTES + 1 if size < 0 else size)

        client = CompatibleAIClient({
            "base_url": "https://api.example/v1", "api_key": "test", "model": "model-a",
        })
        with patch.object(client.opener, "open", return_value=_HugeResponse()):
            with self.assertRaisesRegex(APIClientError, "响应内容过大"):
                client.chat("system", "user")

    def test_settings_store_proxy_strips_embedded_credentials_and_backs_up_corrupt_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            store.set_proxy("http://alice:s3cr3t@127.0.0.1:7890")
            raw_settings = (root / "settings.json").read_text("utf-8")
            self.assertNotIn("s3cr3t", raw_settings)
            self.assertEqual(store.proxy_config(), {
                "proxy_url": "http://127.0.0.1:7890",
                "proxy_username": "alice",
                "proxy_password": "s3cr3t",
            })

            # Corrupt secrets.bin should trigger backup and refuse silent overwrite.
            (root / "secrets.bin").write_bytes(b"corrupted-dpapi-blob")
            corrupt_store = SettingsStore(root / "settings.json", root / "secrets.bin")
            self.assertTrue(bool(corrupt_store.secrets_warning))
            self.assertTrue((root / "secrets.bin.bak").exists())

    def test_updater_verify_manifest_checks_ed25519_signature_and_repository(self):
        import base64
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from core import updater

        priv = Ed25519PrivateKey.generate()
        pub_b64 = base64.b64encode(
            priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        ).decode("ascii")
        manifest = {
            "repository": "Mole-33/wechat-chat-summary",
            "version": "1.2",
            "asset": {"url": "https://github.com/Mole-33/wechat-chat-summary/releases/download/v1.2/a.zip", "sha256": "0" * 64, "name": "a.zip"},
        }
        sig = base64.b64encode(priv.sign(updater._canonical(manifest))).decode("ascii")
        signed = {**manifest, "signature": sig}

        mgr = updater.UpdateManager()
        with patch.object(updater, "PUBLIC_KEY_B64", pub_b64):
            verified = mgr.verify_manifest(signed)
            self.assertEqual(verified["version"], "1.2")

            tampered = {**signed, "version": "9.9"}
            with self.assertRaisesRegex(RuntimeError, "签名无效"):
                mgr.verify_manifest(tampered)

            wrong_repo = {**manifest, "repository": "Other/repo"}
            wrong_sig = base64.b64encode(priv.sign(updater._canonical(wrong_repo))).decode("ascii")
            with self.assertRaisesRegex(RuntimeError, "所属仓库不匹配"):
                mgr.verify_manifest({**wrong_repo, "signature": wrong_sig})

    def test_provider_optional_advanced_parameters_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            saved = store.upsert_provider({
                "kind": "custom",
                "name": "Local Ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5:14b",
                "timeout_seconds": 90,
                "chunk_token_limit": 24000,
                "max_concurrency": 4,
                "temperature": 0.3,
                "json_mode": True,
                "allow_empty_api_key": True,
                "bypass_system_proxy": True,
            })
            self.assertEqual(saved["timeout_seconds"], 90)
            self.assertEqual(saved["chunk_token_limit"], 24000)
            self.assertEqual(saved["max_concurrency"], 4)
            self.assertEqual(saved["temperature"], 0.3)
            self.assertTrue(saved["json_mode"])
            self.assertTrue(saved["allow_empty_api_key"])
            self.assertTrue(saved["bypass_system_proxy"])

            with self.assertRaisesRegex(ValueError, "温度参数"):
                store.upsert_provider({
                    "id": saved["id"],
                    "kind": "custom",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "temperature": 5.0,
                })

    def test_updater_version_normalization_and_cached_stage_reuse(self):
        import hashlib
        from core import updater

        self.assertEqual(updater._version_tuple("v1.1.0"), updater._version_tuple("1.1"))
        self.assertFalse(updater._version_tuple("1.1.0") > updater._version_tuple("1.1"))
        self.assertTrue(updater._version_tuple("1.2.0") > updater._version_tuple("1.1"))

        with tempfile.TemporaryDirectory() as folder:
            updates_dir = Path(folder) / "updates"
            updates_dir.mkdir(parents=True, exist_ok=True)
            payload = b"PK\x05\x06" + b"\x00" * 18
            target = updates_dir / "WeChatAISummary-v1.2.zip"
            target.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()

            mgr = updater.UpdateManager()
            with patch.object(updater, "DATA_DIR", Path(folder)), patch.object(
                mgr, "_open_url", side_effect=AssertionError("命中已校验本地包时不应重复下载")
            ):
                staged = mgr.stage({
                    "name": target.name,
                    "url": "https://github.com/Mole-33/wechat-chat-summary/releases/download/v1.2/WeChatAISummary-v1.2.zip",
                    "sha256": digest,
                })
            self.assertEqual(staged, target)

    def test_json_mode_falls_back_when_model_rejects_response_format(self):
        client = CompatibleAIClient({
            "base_url": "https://api.example/v1",
            "api_key": "test",
            "model": "legacy-model",
            "json_mode": True,
        })
        seen_bodies = []

        def respond(request, **_kwargs):
            body = json.loads(request.data.decode("utf-8"))
            seen_bodies.append(body)
            if "response_format" in body:
                raise urllib.error.HTTPError(
                    request.full_url,
                    400,
                    "Bad Request",
                    Message(),
                    io.BytesIO(b'{"error":{"message":"response_format json_object is not supported"}}'),
                )
            return _Response({"choices": [{"message": {"content": '{"core_summary":"降级成功"}'}}]})

        with patch.object(client.opener, "open", side_effect=respond):
            res = client.chat("system", "user")
        self.assertEqual(res["content"], '{"core_summary":"降级成功"}')
        self.assertEqual(len(seen_bodies), 2)
        self.assertIn("response_format", seen_bodies[0])
        self.assertNotIn("response_format", seen_bodies[1])

    def test_json_mode_chinese_400_fallback_and_truncated_length_error(self):
        client = CompatibleAIClient({
            "base_url": "https://api.example/v1",
            "api_key": "test",
            "model": "cn-model",
            "json_mode": True,
        })

        def respond(request, **_kwargs):
            body = json.loads(request.data.decode("utf-8"))
            if "response_format" in body:
                raise urllib.error.HTTPError(
                    request.full_url,
                    400,
                    "Bad Request",
                    Message(),
                    io.BytesIO('{"error":{"message":"该模型不支持 JSON 格式参数"}}'.encode("utf-8")),
                )
            return _Response({"choices": [{"message": {"content": '{"core_summary":"中文降级成功"}'}}]})

        with patch.object(client.opener, "open", side_effect=respond):
            res = client.chat("system", "user")
        self.assertEqual(res["content"], '{"core_summary":"中文降级成功"}')

        truncated_client = CompatibleAIClient({
            "base_url": "https://api.example/v1",
            "api_key": "test",
            "model": "reasoner",
        })
        with patch.object(
            truncated_client.opener,
            "open",
            return_value=_Response({"choices": [{"finish_reason": "length", "message": {"content": ""}}]}),
        ):
            with self.assertRaisesRegex(APIClientError, "长度上限截断"):
                truncated_client.chat("system", "user")

    def test_updater_respects_cleared_proxy_and_rejects_empty_zip_stem(self):
        import urllib.request
        from core.updater import UpdateManager

        active_mgr = UpdateManager(
            proxy_provider=lambda: {"proxy_url": "http://127.0.0.1:7890", "proxy_username": "", "proxy_password": ""},
        )
        active_handlers = [h for h in active_mgr._build_opener().handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertTrue(any("127.0.0.1:7890" in str(getattr(h, "proxies", {})) for h in active_handlers))

        cleared_mgr = UpdateManager(
            proxy_url="http://127.0.0.1:7890",
            proxy_provider=lambda: {"proxy_url": "", "proxy_username": "", "proxy_password": ""},
        )
        cleared_handlers = [h for h in cleared_mgr._build_opener().handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertFalse(any("127.0.0.1:7890" in str(getattr(h, "proxies", {})) for h in cleared_handlers))

        with self.assertRaisesRegex(ValueError, "必须是 .zip"):
            cleared_mgr.stage({
                "name": ".zip",
                "url": "https://github.com/Mole-33/wechat-chat-summary/releases/download/v1.2/.zip",
                "sha256": "0" * 64,
            })

    def test_provider_boolean_strings_parsed_safely(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            saved = store.upsert_provider({
                "kind": "openai",
                "api_key": "sk-test",
                "json_mode": "false",
                "allow_empty_api_key": "0",
                "bypass_system_proxy": "true",
            })
            self.assertNotIn("json_mode", saved)
            self.assertNotIn("allow_empty_api_key", saved)
            self.assertTrue(saved.get("bypass_system_proxy"))

    def test_bypass_system_proxy_overrides_configured_global_proxy(self):
        import urllib.request

        proxied = CompatibleAIClient(
            {"kind": "custom", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5"},
            proxy_url="http://127.0.0.1:7890",
        )
        proxied_handlers = [h for h in proxied.opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertTrue(any("127.0.0.1:7890" in str(getattr(h, "proxies", {})) for h in proxied_handlers))

        client = CompatibleAIClient(
            {
                "kind": "custom",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5",
                "bypass_system_proxy": True,
            },
            proxy_url="http://127.0.0.1:7890",
        )
        # OpenerDirector omits ProxyHandler({}) because it adds no scheme proxy methods,
        # ensuring neither global nor system proxies are registered.
        proxy_handlers = [h for h in client.opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(proxy_handlers, [])

        error = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        with patch.object(client.opener, "open", side_effect=error):
            with self.assertRaisesRegex(APIClientError, "目标服务器拒绝连接"):
                client.chat("system", "user", timeout=15, max_attempts=1)

    def test_non_dict_json_response_raises_api_client_error(self):
        client = CompatibleAIClient({
            "base_url": "https://api.example/v1",
            "api_key": "test",
            "model": "model-a",
        })
        with patch.object(client.opener, "open", return_value=_Response(["unexpected", "list"])):
            with self.assertRaisesRegex(APIClientError, "格式异常"):
                client.chat("system", "user")

    def test_settings_store_tolerates_corrupted_collection_types(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "settings.json").write_text(
                json.dumps({
                    "providers": "invalid",
                    "selected_groups": 123,
                    "first_backfill": ["not-a-dict"],
                }),
                encoding="utf-8",
            )
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            self.assertEqual(store.list_providers(), [])
            self.assertEqual(store.get("selected_groups"), [])
            self.assertEqual(store.get("first_backfill"), {})

    def test_chat_multi_param_http_400_fallback_strips_response_format_and_temperature(self):
        client = CompatibleAIClient({
            "kind": "openai",
            "base_url": "https://api.example/v1",
            "api_key": "sk-test",
            "model": "custom-reasoning-x",
            "json_mode": True,
        })
        seen_bodies = []

        def fake_request(_method, _url, payload=None, **_kwargs):
            seen_bodies.append(dict(payload or {}))
            if "response_format" in (payload or {}):
                raise APIClientError("平台返回 HTTP 400：response_format json_object is not supported")
            if "temperature" in (payload or {}):
                raise APIClientError("平台返回 HTTP 400：temperature is not supported for this model")
            return {"choices": [{"message": {"content": '{"core_summary": "ok"}'}}], "usage": {"total_tokens": 12}}

        with patch.object(client, "_request", side_effect=fake_request):
            res = client.chat("sys", "usr", json_mode=True)
        self.assertEqual(res["content"], '{"core_summary": "ok"}')
        self.assertEqual(len(seen_bodies), 3)
        self.assertIn("response_format", seen_bodies[0])
        self.assertNotIn("response_format", seen_bodies[1])
        self.assertIn("temperature", seen_bodies[1])
        self.assertNotIn("temperature", seen_bodies[2])

    def test_adaptive_concurrency_gate_aimd_backoff_recovery_and_cancel(self):
        import threading
        from core.ai_client import APIClientCancelledError, _AdaptiveConcurrencyGate

        gate = _AdaptiveConcurrencyGate(max_limit=6)
        self.assertEqual(gate.snapshot()["current_limit"], 6)

        # HTTP 429 halves concurrency (6 -> 3 -> 1) and enforces cooldown.
        self.assertEqual(gate.on_rate_limited(0.5), 3)
        self.assertEqual(gate.on_rate_limited(0.5), 1)
        self.assertEqual(gate.snapshot()["rate_limit_hits"], 2)

        # Waiting worker wakes immediately on cancel_event instead of blocking through cooldown.
        ev = threading.Event()
        ev.set()
        with self.assertRaises(APIClientCancelledError):
            gate.acquire(cancel_event=ev)

        # 3 consecutive successes additively restore concurrency (1 -> 2).
        gate.on_success()
        gate.on_success()
        self.assertEqual(gate.snapshot()["current_limit"], 1)
        gate.on_success()
        self.assertEqual(gate.snapshot()["current_limit"], 2)

        # CompatibleAIClient retries HTTP 429 with Retry-After and throttles its gate.
        client = CompatibleAIClient({
            "kind": "openai", "base_url": "https://api.example/v1", "api_key": "sk-test", "model": "gpt-4o",
        })
        hdrs = Message()
        hdrs["Retry-After"] = "0.2"
        err_429 = urllib.error.HTTPError("https://api.example/v1/chat/completions", 429, "Too Many Requests", hdrs, None)
        with patch.object(
            client.opener,
            "open",
            side_effect=[err_429, _Response({"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 5}})],
        ), patch("core.ai_client.time.sleep"):
            client._concurrency_gate._cooldown_until = 0.0
            res = client.chat("sys", "usr")
        self.assertEqual(res["content"], "ok")
        self.assertEqual(client._concurrency_gate.snapshot()["rate_limit_hits"], 1)
        self.assertLess(client._concurrency_gate.snapshot()["current_limit"], client._concurrency_gate.max_limit)

    def test_v110_updater_prerelease_version_comparison_and_dpapi_reload_no_overwrite(self):
        from core import updater

        # 1. Pre-release suffixes like v1.9-rc1 must parse as (1, 9), NOT (1, 91) > (1, 10).
        self.assertEqual(updater._version_tuple("v1.9-rc1"), (1, 9))
        self.assertEqual(updater._version_tuple("v1.10"), (1, 10))
        self.assertGreater(updater._version_tuple("v1.10"), updater._version_tuple("v1.9-rc1"))

        # 2. If secrets.bin fails to decrypt during reload(), legacy settings repair must NOT overwrite secrets.bin.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            settings_p = root / "settings.json"
            secrets_p = root / "secrets.bin"
            original_cipher = b"UNDECRYPTABLE_DPAPI_BLOB_FROM_OTHER_ACCOUNT"
            secrets_p.write_bytes(original_cipher)
            settings_p.write_text(
                json.dumps({
                    "providers": [{"id": "p1", "kind": "openai", "name": "OpenAI", "base_url": "sk-legacy-plain-key-1234567890", "model": "gpt-4o"}],
                }),
                encoding="utf-8",
            )
            with patch("core.secure_settings.unprotect_bytes", side_effect=RuntimeError("DPAPI decrypt failed")):
                store = SettingsStore(settings_p, secrets_p)
            self.assertTrue(store._secrets_load_failed)
            self.assertEqual(secrets_p.read_bytes(), original_cipher)

    def test_v112_shared_ssl_context_keepalive_pool_and_parallel_shard_prewarm(self):
        import threading
        from core.ai_client import _HTTPSConnectionPool, _PooledHTTPSHandler, _get_shared_ssl_context
        from listeners.wechat4_reader import EphemeralWeChatDB

        # 1. Shared SSLContext is cached per-process (zero repeated Windows cert-store reloads).
        ctx1 = _get_shared_ssl_context()
        ctx2 = _get_shared_ssl_context()
        self.assertIs(ctx1, ctx2)

        # 2. Direct (non-proxied) clients share one process-wide Keep-Alive pool and reuse live idle sockets.
        client = CompatibleAIClient({"base_url": "https://api.deepseek.com/v1", "api_key": "sk-test"})
        client2 = CompatibleAIClient({"base_url": "https://api.deepseek.com/v1", "api_key": "sk-test"})
        self.assertIs(client._https_pool, client2._https_pool)
        self.assertTrue(any(isinstance(h, _PooledHTTPSHandler) for h in client.opener.handlers))

        class FakeSock:
            def __init__(self):
                self.timeout = None

            def settimeout(self, t):
                self.timeout = t

        class FakeConn:
            def __init__(self):
                self.sock = FakeSock()
                self.timeout = None
                self.closed = False

            def close(self):
                self.closed = True
                self.sock = None

        pool = _HTTPSConnectionPool(max_per_host=2, idle_ttl=30.0)
        c1 = FakeConn()
        pool.checkin("api.deepseek.com", c1)
        got = pool.checkout("api.deepseek.com", 15.0)
        self.assertIs(got, c1)
        self.assertEqual(pool.reused_count, 1)
        self.assertEqual(c1.sock.timeout, 15.0)
        pool.checkin("api.deepseek.com", c1)
        pool.close_all()
        self.assertTrue(c1.closed)

        from core.ai_client import close_shared_https_pool

        close_shared_https_pool()

        # 3. EphemeralWeChatDB._prewarm_shards_parallel decrypts uncached shards concurrently.
        with tempfile.TemporaryDirectory() as tmp:
            db = EphemeralWeChatDB.__new__(EphemeralWeChatDB)
            db.workdir = tmp
            db._keys = {"msg/message_0.db": b"k0", "msg/message_1.db": b"k1", "msg/message_2.db": b"k2"}
            opened_threads = []
            opened_rels = []
            lock = threading.Lock()

            class DummyConn:
                def close(self):
                    pass

            def fake_open(rel):
                with lock:
                    opened_rels.append(rel)
                    opened_threads.append(threading.get_ident())
                return DummyConn()

            db._open = fake_open
            db._prewarm_shards_parallel(["msg/message_0.db", "msg/message_1.db", "msg/message_2.db"])
            self.assertEqual(set(opened_rels), {"msg/message_0.db", "msg/message_1.db", "msg/message_2.db"})

    def test_v112_wave13_gzip_error_body_restores_http400_fallback_and_feishu_headings(self):
        import gzip
        import io
        import urllib.error
        import zlib
        from email.message import Message
        from core.ai_client import _decompress_http_body
        from core.webhook import build_webhook_request

        # 1. _decompress_http_body handles both gzip and deflate cleanly.
        payload_bytes = json.dumps({"error": {"message": "response_format json_object unsupported"}}).encode("utf-8")
        gz_bytes = gzip.compress(payload_bytes)
        df_bytes = zlib.compress(payload_bytes)
        self.assertEqual(_decompress_http_body(gz_bytes, {"Content-Encoding": "gzip"}, 65536), payload_bytes)
        self.assertEqual(_decompress_http_body(df_bytes, {"Content-Encoding": "deflate"}, 65536), payload_bytes)

        # 2. Gzipped HTTP 400 error body is decoded so chat() strips response_format and succeeds!
        client = CompatibleAIClient({
            "kind": "custom", "base_url": "https://api.example.com/v1",
            "api_key": "sk-test", "model": "demo-model",
        })
        seen_bodies = []

        class FakeOK:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self, *_a):
                return json.dumps({
                    "choices": [{"message": {"content": '{"core_summary":"ok"}'}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 10},
                }).encode("utf-8")

        def fake_open(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                hdrs = Message()
                hdrs["Content-Encoding"] = "gzip"
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", hdrs, io.BytesIO(gz_bytes),
                )
            return FakeOK()

        with patch.object(client.opener, "open", side_effect=fake_open):
            out = client.chat("sys", "user", json_mode=True)
        self.assertEqual(len(seen_bodies), 2)
        self.assertIn("response_format", seen_bodies[0])
        self.assertNotIn("response_format", seen_bodies[1])
        self.assertIn("ok", out["content"])

        # 3. Feishu card converts ATX headings & blockquotes so raw '## ' isn't shown literally.
        _url, feishu_payload = build_webhook_request(
            "feishu",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc1234567890",
            "日报",
            "## 核心摘要\n> 重点提示\n- 完成发布",
        )
        card_md = feishu_payload["card"]["elements"][0]["content"]
        self.assertNotIn("## 核心摘要", card_md)
        self.assertIn("**核心摘要**", card_md)
        self.assertIn("｜ 重点提示", card_md)

    def test_v114_wave26_reasoning_namespaces_http422_url_key_validation_and_gui_app_safety(self):
        import io
        import logging
        import sys
        from email.message import Message
        from core.ai_client import _is_reasoning_model
        from core.autostart import _extract_exe_path
        from core.secure_settings import _valid_api_url
        import gui_app

        # 1. Namespaced reasoning models (OpenRouter/SiliconFlow) detected accurately.
        for m in ("openai/o3-mini", "openai/gpt-5", "Pro/deepseek-ai/DeepSeek-R1", "deepseek/deepseek-r1-distill"):
            self.assertTrue(_is_reasoning_model(m), m)
        self.assertFalse(_is_reasoning_model("deepseek/deepseek-chat"))

        # 2. HTTP 422 parameter-stripping fallback works just like HTTP 400.
        client = CompatibleAIClient({
            "kind": "custom", "base_url": "https://api.example.com/v1",
            "api_key": "sk-test", "model": "demo-422",
        })
        seen_bodies = []

        class FakeOK:
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *_a): return False
            def read(self, *_a):
                return json.dumps({
                    "choices": [{"message": {"content": '{"core_summary":"ok422"}'}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 8},
                }).encode("utf-8")

        def fake_open_422(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                err_body = b'{"error":{"message":"Unprocessable Entity: response_format json_object not supported"}}'
                raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable Entity", Message(), io.BytesIO(err_body))
            return FakeOK()

        with patch.object(client.opener, "open", side_effect=fake_open_422):
            out = client.chat("sys", "user", json_mode=True)
        self.assertEqual(len(seen_bodies), 2)
        self.assertIn("ok422", out["content"])

        # 3. _valid_api_url rejects hostless/spaced URLs; upsert_provider rejects empty custom URL & newline API key.
        self.assertFalse(_valid_api_url("https://"))
        self.assertFalse(_valid_api_url("https://api.example.com /v1"))
        self.assertTrue(_valid_api_url("http://127.0.0.1:11434/v1"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            with self.assertRaises(ValueError):
                store.upsert_provider({"kind": "custom", "base_url": ""})
            with self.assertRaises(ValueError):
                store.upsert_provider({"kind": "openai", "api_key": "sk-line1\nline2"})

        # 4. _RedactingFormatter scrubs exception tracebacks & sk_ / AIza keys; cleanup_stale_temp_artifacts protects own home.
        fmt = gui_app._RedactingFormatter("%(levelname)s %(message)s")
        secret_path = "C:" + "\\Users\\" + "Alice\\secret"
        try:
            raise RuntimeError(f"Leak sk_test_1234567890abcd and AIzaSyA1234567890abcdefghijk in {secret_path}")
        except RuntimeError:
            rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
        rendered = fmt.format(rec)
        self.assertNotIn("sk_test_1234567890abcd", rendered)
        self.assertNotIn("AIzaSyA1234567890abcdefghijk", rendered)
        self.assertNotIn("\\Alice\\", rendered)
        self.assertIn("%USERPROFILE%\\secret", rendered)

        with tempfile.TemporaryDirectory() as tmp_root:
            own_home = Path(tmp_root) / "wechat-ai-summary-own-home"
            own_data = own_home / "data"
            own_logs = own_home / "logs"
            own_data.mkdir(parents=True)
            own_logs.mkdir(parents=True)
            (own_data / "settings.json").write_text("{}", encoding="utf-8")
            stale_dir = Path(tmp_root) / "wechat-ai-summary-orphan"
            stale_dir.mkdir()
            res = gui_app.cleanup_stale_temp_artifacts(
                data_dir=own_data, logs_dir=own_logs, runtime_dir=None,
                temp_root=Path(tmp_root), max_age_seconds=0.0,
            )
            self.assertTrue((own_data / "settings.json").exists())
            self.assertFalse(stale_dir.exists())
            self.assertEqual(res["removed_dirs"], 1)

        # 5. autostart._extract_exe_path parses quoted & unquoted HKCU Run commands.
        self.assertEqual(_extract_exe_path('"C:\\App\\WeChatAISummary.exe" --flag'), "C:\\App\\WeChatAISummary.exe")

    def test_v115_wave30_rejected_params_cache_qwen3_concurrency_and_gemini_errors(self):
        from core.ai_client import (
            CompatibleAIClient,
            _REJECTED_PARAMS_CACHE,
            _REJECTED_PARAMS_LOCK,
            _error_message,
            _is_reasoning_model,
        )

        # 1. _is_reasoning_model covers qwq, glm-z1, gemini-2.5, -thinking/-reasoner/-r1.
        for name in ("qwq-32b", "glm-z1-air", "gemini-2.5-pro", "claude-3-7-sonnet-thinking", "deepseek-r1"):
            self.assertTrue(_is_reasoning_model(name), msg=name)
        self.assertFalse(_is_reasoning_model("deepseek-chat"))
        self.assertFalse(_is_reasoning_model("qwen3-32b"))

        # 2. Explicit max_concurrency=1 is honored instead of being bumped to 6.
        c_low = CompatibleAIClient({
            "kind": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen3:8b",
            "max_concurrency": 1,
        })
        self.assertEqual(c_low._concurrency_gate.max_limit, 1)

        # 3. _error_message unwraps Gemini list-wrapped error envelopes.
        gem_err = [{"error": {"message": "API key expired", "status": "UNAUTHENTICATED"}}]
        self.assertIn("API key expired", _error_message(gem_err))

        # 4. Per-(base_url, model) rejected-param cache avoids repeating 400 on 2nd call + Qwen3 enable_thinking=False.
        base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        model = "qwen3-32b-wave30-test"
        cache_key = (_endpoint(base_url, "chat/completions").lower(), model.lower())
        with _REJECTED_PARAMS_LOCK:
            _REJECTED_PARAMS_CACHE.pop(cache_key, None)

        client = CompatibleAIClient({
            "kind": "qwen",
            "base_url": base_url,
            "api_key": "sk-test-wave30",
            "model": model,
        })
        seen_payloads = []

        def fake_request(method, url, payload=None, timeout=None, max_attempts=1, cancel_event=None):
            seen_payloads.append(dict(payload or {}))
            if "response_format" in (payload or {}):
                raise APIClientError("HTTP 400: unsupported parameter response_format")
            return {
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

        client._request = fake_request
        r1 = client.chat("sys", "hi", json_mode=True)
        self.assertEqual(r1["finish_reason"], "stop")
        self.assertEqual(len(seen_payloads), 2)
        self.assertIs(seen_payloads[0].get("enable_thinking"), False)
        self.assertNotIn("response_format", seen_payloads[1])

        # Second call skips response_format immediately (only 1 HTTP request).
        r2 = client.chat("sys", "hi2", json_mode=True)
        self.assertEqual(r2["content"], '{"ok": true}')
        self.assertEqual(len(seen_payloads), 3)
        self.assertNotIn("response_format", seen_payloads[2])

        with _REJECTED_PARAMS_LOCK:
            _REJECTED_PARAMS_CACHE.pop(cache_key, None)

    def test_v116_wave35_thinking_disable_required_param_cache_content_filter_and_loopback_proxy(self):
        from core.ai_client import (
            CompatibleAIClient,
            _REJECTED_PARAMS_CACHE,
            _REJECTED_PARAMS_LOCK,
            _REQUIRED_PARAMS_CACHE,
        )

        # 1. Zhipu glm-4.5 / Doubao doubao-seed-1-6 / Kimi kimi-k2.5 auto-inject thinking=disabled.
        for kind, model in (("zhipu", "glm-4.5"), ("doubao", "doubao-seed-1-6-250615"), ("kimi", "kimi-k2.5")):
            cli = CompatibleAIClient({"kind": kind, "base_url": "https://api.example/v1", "api_key": "sk-test", "model": model})
            sent = []
            cli._request = lambda m, u, p=None, **_kw: (
                sent.append(dict(p or {})),
                {"choices": [{"message": {"content": '{"ok":1}'}, "finish_reason": "stop"}]},
            )[1]
            cli.chat("sys", "hi")
            self.assertEqual(sent[0].get("thinking"), {"type": "disabled"}, msg=f"{kind}/{model}")

        # 2. Required enable_thinking=False is cached across calls after first 400.
        base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        model = "qwen-plus-latest-w35"
        ck = (_endpoint(base_url, "chat/completions").lower(), model.lower())
        with _REJECTED_PARAMS_LOCK:
            _REJECTED_PARAMS_CACHE.pop(ck, None)
            _REQUIRED_PARAMS_CACHE.pop(ck, None)
        q_cli = CompatibleAIClient({"kind": "qwen", "base_url": base_url, "api_key": "sk-test", "model": model})
        q_seen = []

        def fake_q(method, url, payload=None, **_kw):
            q_seen.append(dict(payload or {}))
            if payload.get("enable_thinking") is not False:
                raise APIClientError("HTTP 400: parameter enable_thinking must be set to false for non-streaming calls")
            return {"choices": [{"message": {"content": '{"ok":1}'}, "finish_reason": "stop"}]}

        q_cli._request = fake_q
        q_cli.chat("sys", "hi1")
        q_cli.chat("sys", "hi2")
        self.assertEqual(len(q_seen), 3)  # 2 on first call + 1 cached on second call
        self.assertIs(q_seen[2].get("enable_thinking"), False)
        with _REJECTED_PARAMS_LOCK:
            _REJECTED_PARAMS_CACHE.pop(ck, None)
            _REQUIRED_PARAMS_CACHE.pop(ck, None)

        # 3. Empty content with finish_reason="content_filter" raises distinct APIClientError instead of silent blank.
        cf_cli = CompatibleAIClient({"kind": "openai", "base_url": "https://api.example/v1", "api_key": "sk-test", "model": "gpt-4o"})
        cf_cli._request = lambda *a, **k: {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}
        with self.assertRaisesRegex(APIClientError, "content_filter"):
            cf_cli.chat("sys", "hi")

    def test_v116_vpn_cn_direct_ssl_eof_fallback_and_openssl_eof_option(self):
        import ssl
        import urllib.error
        import urllib.request
        from core.ai_client import (
            CompatibleAIClient,
            _AUTO_DIRECT_HOSTS,
            _AUTO_SYSPROXY_HOSTS,
            _PROXY_FALLBACK_LOCK,
            _get_shared_ssl_context,
        )

        # 1. Shared SSLContext enables OpenSSL 3.x OP_IGNORE_UNEXPECTED_EOF when available.
        ctx = _get_shared_ssl_context()
        if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
            self.assertTrue(bool(ctx.options & ssl.OP_IGNORE_UNEXPECTED_EOF))

        with _PROXY_FALLBACK_LOCK:
            _AUTO_DIRECT_HOSTS.clear()
            _AUTO_SYSPROXY_HOSTS.clear()
        try:
            # 2. DeepSeek (domestic CN host) defaults to direct (no ProxyHandler) so VPN/system proxy never breaks it.
            ds_cli = CompatibleAIClient({"kind": "deepseek", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-test", "model": "deepseek-chat"})
            ds_proxies = [h for h in ds_cli.opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(ds_proxies, [])
            self.assertEqual(ds_cli._fallback_mode, "sysproxy_from_direct")

            # 3. Even when user configured an explicit global proxy (e.g. for OpenAI/GitHub), SSL EOF on DeepSeek
            #    automatically falls back to direct connection and succeeds seamlessly!
            ds_proxied = CompatibleAIClient(
                {"kind": "deepseek", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-test", "model": "deepseek-chat"},
                proxy_url="http://127.0.0.1:7892",
            )
            eof_err = urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:1006)"))
            with patch.object(ds_proxied.opener, "open", side_effect=eof_err), patch.object(
                ds_proxied._fallback_opener, "open", return_value=_Response({"data": [{"id": "deepseek-chat"}]}),
            ):
                models = ds_proxied.list_models()
            self.assertEqual(models, ["deepseek-chat"])
            self.assertIn("api.deepseek.com", _AUTO_DIRECT_HOSTS)

            # 4. Overseas/custom host failing with SSL EOF through active system proxy falls back to direct.
            ov_cli = CompatibleAIClient({"kind": "custom", "base_url": "https://api.overseas.test/v1", "api_key": "sk-test", "model": "m1"})
            with patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7892"}), patch.object(
                ov_cli.opener, "open", side_effect=eof_err,
            ), patch.object(
                ov_cli._fallback_opener, "open", return_value=_Response({"data": [{"id": "m1"}]}),
            ):
                ov_models = ov_cli.list_models()
            self.assertEqual(ov_models, ["m1"])
            self.assertIn("api.overseas.test", _AUTO_DIRECT_HOSTS)

            # 5. If both primary and fallback fail with SSL EOF, actionable Chinese VPN/direct hint is raised.
            ds_fail = CompatibleAIClient({"kind": "deepseek", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-test", "model": "deepseek-chat"})
            with patch("urllib.request.getproxies", return_value={}), patch.object(
                ds_fail.opener, "open", side_effect=eof_err,
            ):
                with self.assertRaisesRegex(APIClientError, "直连"):
                    ds_fail.list_models()
        finally:
            with _PROXY_FALLBACK_LOCK:
                _AUTO_DIRECT_HOSTS.clear()
                _AUTO_SYSPROXY_HOSTS.clear()

    def test_v29_wave47_fallback_surfaces_http_error_and_updater_gzip_and_name_validation(self):
        import gzip
        import io
        import ssl
        import urllib.error
        import urllib.request
        from unittest.mock import patch
        import core.ai_client as ai_mod
        from core.ai_client import (
            _AUTO_DIRECT_HOSTS,
            _AUTO_SYSPROXY_HOSTS,
            _PROXY_FALLBACK_LOCK,
            APIClientError,
            CompatibleAIClient,
        )
        from core.updater import UpdateManager

        # 1. typing.Any is imported cleanly in core.ai_client.
        self.assertTrue(hasattr(ai_mod, "Any"))

        # 2. When proxy fallback reaches the server and gets HTTP 401, surface real HTTP 401 (never swallow it).
        with _PROXY_FALLBACK_LOCK:
            _AUTO_DIRECT_HOSTS.clear()
            _AUTO_SYSPROXY_HOSTS.clear()
        try:
            ds_proxied = CompatibleAIClient(
                {"kind": "deepseek", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-bad", "model": "deepseek-chat"},
                proxy_url="http://127.0.0.1:7892",
            )
            eof_err = urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:1006)"))
            http_401 = urllib.error.HTTPError(
                "https://api.deepseek.com/v1/models",
                401,
                "Unauthorized",
                {},
                io.BytesIO(b'{"error":{"message":"Invalid API key"}}'),
            )
            with patch.object(ds_proxied.opener, "open", side_effect=eof_err), patch.object(
                ds_proxied._fallback_opener, "open", side_effect=http_401
            ):
                with self.assertRaisesRegex(APIClientError, "HTTP 401.*Invalid API key"):
                    ds_proxied.list_models()
            self.assertIn("api.deepseek.com", _AUTO_DIRECT_HOSTS)
        finally:
            with _PROXY_FALLBACK_LOCK:
                _AUTO_DIRECT_HOSTS.clear()
                _AUTO_SYSPROXY_HOSTS.clear()

        # 3. UpdateManager._get_json transparently decompresses gzip & falls back direct on broken system proxy.
        gz_payload = gzip.compress(b'{"tag_name":"v2.9","assets":[]}')

        class _GzResp:
            headers = {"Content-Encoding": "gzip"}
            def read(self, _n=-1):
                return gz_payload
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False

        class _FailOpener:
            def open(self, *_a, **_k):
                raise urllib.error.URLError(ConnectionRefusedError(10061, "stale proxy"))

        class _DirectOpener:
            def open(self, *_a, **_k):
                return _GzResp()

        um = UpdateManager()
        with patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7890"}), patch.object(
            um, "_build_opener", side_effect=lambda force_direct=False: _DirectOpener() if force_direct else _FailOpener()
        ):
            data = um._get_json("https://api.github.com/repos/Mole-33/wechat-chat-summary/releases/latest")
        self.assertEqual(data["tag_name"], "v2.9")

        # 4. UpdateManager.stage rejects unsafe .zip asset names like "..zip" or "bad:name.zip".
        good_sha = "a" * 64
        for bad_name in ("..zip", ".zip", "bad:name.zip", "weird name.zip"):
            with self.assertRaises(ValueError):
                um.stage({
                    "url": "https://github.com/Mole-33/wechat-chat-summary/releases/download/v2.9/a.zip",
                    "sha256": good_sha,
                    "name": bad_name,
                })


if __name__ == "__main__":
    unittest.main()
