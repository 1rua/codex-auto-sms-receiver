from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from src.artifact_store import _redact_log_text
from src.getatext_sms import GetatextSmsAdapter, install_getatext_sms_patch
from src.mailbox_store import MailboxStore


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeHttp:
    def __init__(self):
        self.calls = []
        self.proxies = {}

    def post(self, url: str, headers=None, data=None):
        body = json.loads(data or "{}")
        self.calls.append(("POST", url, headers, body))
        if url.endswith("/rent-a-number"):
            return _FakeResp(
                201,
                {
                    "id": 98765,
                    "status": "success",
                    "number": "2125550199",
                    "price": "0.09",
                },
            )
        if url.endswith("/rental-status"):
            return _FakeResp(
                200,
                {"id": 98765, "status": "active", "code": "654321", "codes": ["654321"]},
            )
        if url.endswith("/cancel-rental"):
            return _FakeResp(200, {"status": "success"})
        return _FakeResp(404, {"status": "error", "message": "not found"})

    def close(self):
        pass


def test_password_totp_supports_four_dash_separator(tmp_path: Path):
    store = MailboxStore(tmp_path)
    result = store.import_text(
        "password_totp",
        "demo@example.com----MyPass@@123----UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK",
    )
    assert result["parsed"] == 1
    assert result["invalid"] == 0
    secret = store.get_secret(email="demo@example.com")
    assert secret is not None
    assert secret["email"] == "demo@example.com"
    assert secret["password"] == "MyPass@@123"
    assert secret["totp_secret"] == "UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK"


def test_import_supports_four_or_more_dashes_and_equals(tmp_path: Path):
    store = MailboxStore(tmp_path)
    # 覆盖 auto 与各显式模式：5 个横杠、6 个等号、混合横杠数、密码中含横杠
    result = store.import_text(
        "auto",
        "\n".join(
            [
                "five-dash@icloud.com-----Pass@1234567890-----UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK",
                "six-eq@icloud.com======EqPass#9988======UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK",
                "mixed@icloud.com----My-Pass--123-----UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK",
                "outlook5@example.com-----mail-pass-----client-123-----refresh-xyz",
                "url5@example.com-----https://mail.test/code?id=5",
                "api5@example.com=====secret-api-key-5",
            ]
        ),
    )
    assert result["parsed"] == 6
    assert result["invalid"] == 0

    s1 = store.get_secret(email="five-dash@icloud.com")
    assert s1 is not None and s1["source"] == "password_totp"
    assert s1["password"] == "Pass@1234567890"
    assert s1["totp_secret"] == "UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK"

    s2 = store.get_secret(email="six-eq@icloud.com")
    assert s2 is not None and s2["source"] == "password_totp"
    assert s2["password"] == "EqPass#9988"

    s3 = store.get_secret(email="mixed@icloud.com")
    assert s3 is not None and s3["source"] == "password_totp"
    assert s3["password"] == "My-Pass--123"

    s4 = store.get_secret(email="outlook5@example.com")
    assert s4 is not None and s4["source"] == "outlook"
    assert s4["password"] == "mail-pass"
    assert s4["client_id"] == "client-123"
    assert s4["refresh_token"] == "refresh-xyz"

    s5 = store.get_secret(email="url5@example.com")
    assert s5 is not None and s5["source"] == "code_url"
    assert s5["code_url"] == "https://mail.test/code?id=5"

    s6 = store.get_secret(email="api5@example.com")
    assert s6 is not None and s6["source"] == "generic_api"
    assert "secret-api-key-5" in s6["code_url"]

    # 显式指定 password_totp 模式也兼容 5 个横杠
    explicit = store.import_text(
        "password_totp",
        "explicit5@icloud.com-----Exact15CharPass-----UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK",
    )
    assert explicit["parsed"] == 1
    s7 = store.get_secret(email="explicit5@icloud.com")
    assert s7 is not None and s7["password"] == "Exact15CharPass"

    # 日志脱敏也能正确遮蔽 5 个横杠 / 等号分隔的素材
    redacted = _redact_log_text(
        "five-dash@icloud.com-----Pass@1234567890-----UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK"
    )
    assert "Pass@1234567890" not in redacted
    assert "UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK" not in redacted


def test_getatext_adapter_rent_poll_cancel():
    http = _FakeHttp()
    adapter = GetatextSmsAdapter("test-key", service="chatgpt", max_price=0.2, proxy_url="")
    activation_id, phone, price = adapter.rent_number(http)
    assert activation_id == "98765"
    assert phone == "12125550199"
    assert price == "0.09"
    assert adapter.rental_status(http, activation_id) == "STATUS_OK:654321"
    cancel_res = adapter.cancel_rental(http, activation_id)
    assert cancel_res["status"] == "success"
    assert http.calls[0][2]["Auth"] == "test-key"
    assert http.calls[0][3] == {"service": "chatgpt", "max_price": 0.2}


def test_install_getatext_sms_patch_and_restore(monkeypatch):
    monkeypatch.setenv("GETATEXT_API_KEY", "test-key")
    http = _FakeHttp()
    fake_mod = SimpleNamespace(
        SmsProviderError=RuntimeError,
        SmsNoNumbersError=RuntimeError,
        SmsNoBalanceError=RuntimeError,
        _ACQUIRED_AT={},
        _http=lambda: http,
        _request_grizzly=lambda *a, **kw: "ORIGINAL",
        acquire_number=lambda *a, **kw: ("orig", "0"),
        set_status=lambda *a, **kw: "ORIG",
        complete=lambda *a, **kw: None,
        cancel=lambda *a, **kw: None,
        logger=None,
    )
    patch = install_getatext_sms_patch(fake_mod)
    try:
        aid, phone = fake_mod.acquire_number()
        assert aid == "98765"
        assert phone == "12125550199"
        assert fake_mod._request_grizzly(http, {"action": "getStatus", "id": aid}) == "STATUS_OK:654321"
        fake_mod.cancel(aid, http=http, background=False)
    finally:
        patch.restore()
    assert fake_mod._request_grizzly(http, {}) == "ORIGINAL"
