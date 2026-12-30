"""Tests for multi-platform Webhook push, HMAC signing, URL validation, and DPAPI encryption."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from core.secure_settings import SettingsStore
from core.webhook import (
    WebhookError,
    build_webhook_request,
    mask_webhook_url,
    send_webhook,
    validate_webhook_url,
)


class _DummyHTTPResp:
    def __init__(self, body: dict, status: int = 200):
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self._raw


class TestWebhookClient(unittest.TestCase):
    def test_validate_and_mask_webhook_url(self):
        self.assertEqual(
            validate_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc-123"),
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc-123",
        )
        self.assertEqual(
            validate_webhook_url("http://127.0.0.1:8787/hook"),
            "http://127.0.0.1:8787/hook",
        )
        with self.assertRaisesRegex(WebhookError, "https://"):
            validate_webhook_url("http://remote.example.com/webhook")
        with self.assertRaisesRegex(WebhookError, "有效网址"):
            validate_webhook_url("ftp://example.com/hook")

        preview = mask_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=super-secret-token")
        self.assertNotIn("super-secret-token", preview)
        self.assertTrue(preview.startswith("https://qyapi.weixin.qq.com/"))

    def test_platform_payloads_and_hmac_signatures(self):
        # WeCom markdown payload & byte truncation
        url, body = build_webhook_request(
            "wecom",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1",
            "研发群总结",
            "核心内容" * 1500,
        )
        self.assertEqual(body["msgtype"], "markdown")
        self.assertLessEqual(len(body["markdown"]["content"].encode("utf-8")), 3950)
        self.assertIn("已截断", body["markdown"]["content"])

        # DingTalk HMAC-SHA256 timestamp + sign query params
        dt_url, dt_body = build_webhook_request(
            "dingtalk",
            "https://oapi.dingtalk.com/robot/send?access_token=tok123",
            "项目群日报",
            "## 结论\n- 按时发布",
            secret="SEC_demo_secret",
            now_ts=1700000000.0,
        )
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(dt_url).query)
        self.assertEqual(qs["timestamp"], ["1700000000000"])
        expected_dt_sig = base64.b64encode(
            hmac.new(b"SEC_demo_secret", b"1700000000000\nSEC_demo_secret", hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(qs["sign"], [expected_dt_sig])
        self.assertEqual(dt_body["msgtype"], "markdown")
        self.assertEqual(dt_body["markdown"]["title"], "项目群日报")

        # Feishu interactive card + HMAC-SHA256 sign
        fs_url, fs_body = build_webhook_request(
            "feishu",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc-xyz",
            "告警提醒",
            "命中关键词",
            secret="feishu_secret",
            event="alert",
            now_ts=1700000000.0,
        )
        self.assertEqual(fs_url, "https://open.feishu.cn/open-apis/bot/v2/hook/abc-xyz")
        self.assertEqual(fs_body["msg_type"], "interactive")
        self.assertEqual(fs_body["card"]["header"]["template"], "orange")
        expected_fs_sig = base64.b64encode(
            hmac.new(b"1700000000\nfeishu_secret", b"", hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(fs_body["sign"], expected_fs_sig)

        # Generic JSON payload
        g_url, g_body = build_webhook_request(
            "generic",
            "http://127.0.0.1:9000/hook",
            "通用测试",
            "# MD",
            plain_text="PLAIN",
            group_name="测试群",
            event="summary",
        )
        self.assertEqual(g_url, "http://127.0.0.1:9000/hook")
        self.assertEqual(g_body["group_name"], "测试群")
        self.assertEqual(g_body["text"], "PLAIN")

    def test_send_webhook_checks_platform_error_codes(self):
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = _DummyHTTPResp({"errcode": 93000, "errmsg": "invalid webhook url"})
        with mock.patch("core.webhook._build_opener", return_value=fake_opener):
            with self.assertRaisesRegex(WebhookError, "93000"):
                send_webhook(
                    "wecom",
                    "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1",
                    "测试",
                    "内容",
                )

        fake_opener.open.return_value = _DummyHTTPResp({"code": 0, "msg": "success"})
        with mock.patch("core.webhook._build_opener", return_value=fake_opener):
            res = send_webhook(
                "feishu",
                "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                "测试",
                "内容",
            )
            self.assertTrue(res["success"])

    def test_send_webhook_retries_transient_503_and_rejects_redirect(self):
        import urllib.error

        transient = urllib.error.HTTPError(
            "https://open.feishu.cn/hook", 503, "Service Unavailable", {}, None
        )
        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = [transient, _DummyHTTPResp({"code": 0, "msg": "ok"})]
        with mock.patch("core.webhook._build_opener", return_value=fake_opener), mock.patch("core.webhook.time.sleep"):
            res = send_webhook("feishu", "https://open.feishu.cn/hook", "重试测试", "正文")
        self.assertTrue(res["success"])
        self.assertEqual(fake_opener.open.call_count, 2)

        redir = urllib.error.HTTPError("https://open.feishu.cn/hook", 302, "Found", {}, None)
        fake_opener.open.side_effect = [redir]
        with mock.patch("core.webhook._build_opener", return_value=fake_opener):
            with self.assertRaisesRegex(WebhookError, "重定向"):
                send_webhook("feishu", "https://open.feishu.cn/hook", "重定向测试", "正文")

    def test_webhook_url_and_secret_are_dpapi_encrypted_not_in_settings_json(self):
        dpapi_ctx = contextlib.nullcontext() if sys.platform == "win32" else contextlib.ExitStack()
        with dpapi_ctx as stack, tempfile.TemporaryDirectory() as tmp:
            if sys.platform != "win32":
                stack.enter_context(mock.patch("core.secure_settings.protect_bytes", side_effect=lambda b: b"ENC:" + b))
                stack.enter_context(mock.patch("core.secure_settings.unprotect_bytes", side_effect=lambda b: b[4:]))
            root = Path(tmp)
            store = SettingsStore(root / "settings.json", root / "secrets.bin")
            saved = store.set_webhook(
                kind="dingtalk",
                url="https://oapi.dingtalk.com/robot/send?access_token=top-secret-token-999",
                secret="SEC-ultra-secret-888",
                auto_schedule=True,
                notify_watch=True,
            )
            self.assertTrue(saved["webhook_url_saved"])
            self.assertTrue(saved["webhook_secret_saved"])

            settings_raw = (root / "settings.json").read_text(encoding="utf-8")
            self.assertNotIn("top-secret-token-999", settings_raw)
            self.assertNotIn("SEC-ultra-secret-888", settings_raw)

            pub = store.public_settings()
            self.assertNotIn("top-secret-token-999", json.dumps(pub, ensure_ascii=False))
            self.assertNotIn("SEC-ultra-secret-888", json.dumps(pub, ensure_ascii=False))
            self.assertTrue(pub["webhook_url_saved"])
            self.assertTrue(pub["webhook_auto_schedule"])

            reloaded = SettingsStore(root / "settings.json", root / "secrets.bin")
            cfg = reloaded.webhook_config()
            self.assertEqual(cfg["kind"], "dingtalk")
            self.assertEqual(cfg["url"], "https://oapi.dingtalk.com/robot/send?access_token=top-secret-token-999")
            self.assertEqual(cfg["secret"], "SEC-ultra-secret-888")

            reloaded.set_webhook(clear_url=True, clear_secret=True)
            self.assertEqual(reloaded.webhook_config()["url"], "")
            self.assertEqual(reloaded.webhook_config()["secret"], "")

    def test_v115_wave30_webhook_no_timeout_retry_feishu_statuscode_and_dingtalk_urlsplit(self):
        from core.webhook import _dingtalk_signed_url

        # 1. Feishu {"code": null, "StatusCode": 9499} raises WebhookError instead of silent success.
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = _DummyHTTPResp({"code": None, "StatusCode": 9499, "StatusMessage": "bad sign"})
        with mock.patch("core.webhook._build_opener", return_value=fake_opener):
            with self.assertRaisesRegex(WebhookError, "9499"):
                send_webhook("feishu", "https://open.feishu.cn/hook", "签名测试", "正文")

        # 2. TimeoutError does NOT retry (avoids duplicate group card delivery).
        fake_opener2 = mock.MagicMock()
        fake_opener2.open.side_effect = TimeoutError("timed out")
        with mock.patch("core.webhook._build_opener", return_value=fake_opener2), mock.patch("core.webhook.time.sleep") as m_sleep:
            with self.assertRaises(WebhookError):
                send_webhook("feishu", "https://open.feishu.cn/hook", "超时测试", "正文")
        self.assertEqual(fake_opener2.open.call_count, 1)
        m_sleep.assert_not_called()

        # 3. _dingtalk_signed_url strips fragment & replaces duplicate timestamp/sign; DingTalk uses "  \n"; Feishu strips ** inside ##.
        signed = _dingtalk_signed_url(
            "https://oapi.dingtalk.com/robot/send?access_token=abc&timestamp=1&sign=old#frag",
            "SEC_test",
        )
        self.assertNotIn("#frag", signed)
        self.assertEqual(signed.count("timestamp="), 1)
        self.assertEqual(signed.count("sign="), 1)

        _, dt_payload = build_webhook_request("dingtalk", "https://oapi.dingtalk.com/robot/send?access_token=abc", "日报", "第一行\n第二行")
        self.assertIn("第一行  \n第二行", dt_payload["markdown"]["text"])

        _, fs_payload = build_webhook_request("feishu", "https://open.feishu.cn/hook", "日报", "## **核心结论**\n正文")
        fs_content = fs_payload["card"]["elements"][0]["content"]
        self.assertNotIn("****", fs_content)
        self.assertIn("**核心结论**", fs_content)

    def test_v116_wave35_webhook_rejects_html_200_decompresses_gzip_200_and_no_refused_retry(self):
        import gzip

        # 1. HTML proxy/WAF page returning HTTP 200 raises WebhookError for Feishu/WeCom/DingTalk.
        class _RawResp:
            def __init__(self, raw: bytes, headers=None, status: int = 200):
                self._raw = raw
                self.headers = headers or {}
                self.status = status
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return self._raw

        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = _RawResp(b"<html><body>Login Required</body></html>")
        with mock.patch("core.webhook._build_opener", return_value=fake_opener):
            with self.assertRaisesRegex(WebhookError, "非 JSON"):
                send_webhook("feishu", "https://open.feishu.cn/hook", "标题", "正文")

        # 2. Gzip-compressed HTTP 200 JSON response is decompressed and checked properly.
        gz_body = gzip.compress(json.dumps({"errcode": 0, "errmsg": "ok"}).encode("utf-8"))
        fake_opener.open.return_value = _RawResp(gz_body, headers={"Content-Encoding": "gzip"})
        with mock.patch("core.webhook._build_opener", return_value=fake_opener):
            res = send_webhook("wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc", "标题", "正文")
        self.assertTrue(res["success"])

        # 3. ConnectionRefusedError fails fast without retrying.
        fake_opener2 = mock.MagicMock()
        fake_opener2.open.side_effect = ConnectionRefusedError(10061, "refused")
        with mock.patch("core.webhook._build_opener", return_value=fake_opener2), mock.patch("core.webhook.time.sleep") as m_sleep:
            with self.assertRaises(WebhookError):
                send_webhook("feishu", "https://open.feishu.cn/hook", "标题", "正文")
        self.assertEqual(fake_opener2.open.call_count, 1)
        m_sleep.assert_not_called()

    def test_v117_wave40_cn_webhook_direct_bypass_and_explicit_proxy_ssl_eof_fallback(self):
        import ssl
        from core.webhook import _build_opener

        # 1. Domestic CN webhook bypasses Windows system proxy by default when no app proxy configured.
        opener_cn = _build_opener(None, "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc")
        cn_proxies = [h for h in opener_cn.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(cn_proxies, [])

        # 2. Explicit app proxy failing with SSL EOF on Feishu/WeCom/DingTalk falls back to direct & succeeds!
        eof_err = urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:1006)"))
        proxied_opener = mock.MagicMock()
        proxied_opener.open.side_effect = eof_err
        direct_opener = mock.MagicMock()
        direct_opener.open.return_value = _DummyHTTPResp({"code": 0, "msg": "ok"})
        with mock.patch("core.webhook._build_opener", return_value=proxied_opener), mock.patch(
            "core.webhook._build_direct_opener", return_value=direct_opener
        ):
            res = send_webhook(
                "feishu",
                "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
                "VPN 回退测试",
                "正文",
                proxy_provider=lambda: {"proxy_url": "http://127.0.0.1:7892", "proxy_username": "", "proxy_password": ""},
            )
        self.assertTrue(res["success"])
        self.assertEqual(direct_opener.open.call_count, 1)

    def test_v29_wave47_cn_webhook_corporate_sysproxy_fallback(self):
        # Domestic CN webhook blocked on direct corporate network automatically falls back to system proxy.
        direct_fail = mock.MagicMock()
        direct_fail.open.side_effect = urllib.error.URLError(ConnectionRefusedError(10061, "direct blocked"))
        sysproxy_ok = mock.MagicMock()
        sysproxy_ok.open.return_value = _DummyHTTPResp({"errcode": 0, "errmsg": "ok"})
        with mock.patch("urllib.request.getproxies", return_value={"https": "http://corp-proxy:8080"}), mock.patch(
            "core.webhook._build_opener", return_value=direct_fail
        ), mock.patch("core.webhook._build_sysproxy_opener", return_value=sysproxy_ok):
            res = send_webhook(
                "wecom",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=corp",
                "企业内网回退测试",
                "正文",
            )
        self.assertTrue(res["success"])
        self.assertEqual(sysproxy_ok.open.call_count, 1)


if __name__ == "__main__":
    unittest.main()
