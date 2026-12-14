from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from manager.sms_retry_policy import SmsFailure, classify_provider_failure
from src.artifact_store import _parse_sms_log
from src.fivesim_sms import (
    FiveSimNoBalanceError,
    FiveSimNoNumbersError,
    FiveSimSmsAdapter,
    FiveSimSmsError,
    flatten_5sim_prices,
    install_5sim_sms_patch,
)
from src.settings import Settings
from src.sms_config import SmsConfigStore
from src.webapp import create_app


class _FakeResp:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        if isinstance(payload, (dict, list)):
            self.text = json.dumps(payload)
        else:
            self.text = str(payload)

    def json(self):
        if isinstance(self._payload, (dict, list)):
            return self._payload
        raise ValueError("not json")


class _Fake5simHttp:
    def __init__(self, *, buy_responses=None, price_payload=None, check_payload=None):
        self.calls = []
        self.proxies = {}
        self._buy_responses = list(buy_responses or [])
        self._price_payload = price_payload
        self._check_payload = check_payload

    def get(self, url: str, headers=None, params=None):
        self.calls.append((url, dict(headers or {}), dict(params or {})))
        if url.endswith("/user/profile"):
            return _FakeResp(
                200,
                {
                    "id": 42,
                    "email": "user@5sim.net",
                    "balance": 12.5,
                    "frozen_balance": 0.0,
                    "rating": 96,
                },
            )
        if url.endswith("/guest/prices"):
            payload = self._price_payload or {
                "england": {
                    "openai": {
                        "virtual34": {"cost": 0.25, "count": 500, "rate": 20.0},
                        "virtual51": {"cost": 0.08, "count": 120, "rate": 15.5},
                        "virtual59": {"cost": 0.06, "count": 0, "rate": 10.0},
                    }
                }
            }
            return _FakeResp(200, payload)
        if "/user/buy/activation/" in url:
            if self._buy_responses:
                return self._buy_responses.pop(0)
            return _FakeResp(
                200,
                {
                    "id": 778899,
                    "phone": "+447700900728",
                    "operator": "virtual51",
                    "product": "openai",
                    "price": 0.08,
                    "status": "RECEIVED",
                    "country": "england",
                },
            )
        if "/user/check/" in url:
            payload = self._check_payload or {
                "id": 778899,
                "status": "RECEIVED",
                "sms": [
                    {
                        "sender": "OpenAI",
                        "text": "Your OpenAI verification code is: 654321",
                        "code": "654321",
                    }
                ],
            }
            return _FakeResp(200, payload)
        if "/user/finish/" in url:
            return _FakeResp(200, {"id": 778899, "status": "FINISHED"})
        if "/user/cancel/" in url:
            return _FakeResp(200, {"id": 778899, "status": "CANCELED"})
        if "/user/ban/" in url:
            return _FakeResp(200, {"id": 778899, "status": "BANNED"})
        return _FakeResp(404, "not found")

    def close(self):
        pass


def test_flatten_5sim_prices_supports_both_shapes():
    # Shape A: {product: {country: {operator: ...}}}
    shape_a = {
        "openai": {
            "england": {
                "virtual51": {"cost": 0.06, "count": 100, "rate": 5.5},
            }
        }
    }
    rows_a = flatten_5sim_prices(shape_a, product="openai")
    assert len(rows_a) == 1
    assert rows_a[0]["country"] == "england"
    assert rows_a[0]["operator"] == "virtual51"
    assert rows_a[0]["cost"] == 0.06

    # Shape B: {country: {product: {operator: ...}}}
    shape_b = {
        "england": {
            "openai": {
                "virtual58": {"cost": 0.12, "count": 20, "rate": 12.0},
            }
        }
    }
    rows_b = flatten_5sim_prices(shape_b, product="openai", country="england")
    assert len(rows_b) == 1
    assert rows_b[0]["operator"] == "virtual58"


def test_5sim_adapter_buy_within_max_price_poll_finish_cancel_ban():
    http = _Fake5simHttp()
    adapter = FiveSimSmsAdapter(
        "test-5sim-jwt",
        country="england",
        operator="any",
        product="openai",
        max_price="0.15",
        proxy_url="",
    )
    aid, phone, price, country, operator = adapter.buy_activation(http)
    assert aid == "778899"
    assert phone == "447700900728"
    assert price == "0.08"
    assert country == "england"
    assert operator == "virtual51"
    # 限价筛选应跳过高价 virtual34 (0.25) 与无库存 virtual59 (count=0)，精准购买 virtual51
    buy_call = [call for call in http.calls if "/user/buy/activation/" in call[0]][0]
    assert buy_call[0].endswith("/user/buy/activation/england/virtual51/openai")
    assert buy_call[1]["Authorization"] == "Bearer test-5sim-jwt"

    assert adapter.check_order(http, aid) == "STATUS_OK:654321"
    assert adapter.finish_order(http, aid)["status"] == "FINISHED"
    assert adapter.cancel_order(http, aid)["status"] == "CANCELED"
    assert adapter.ban_order(http, aid)["status"] == "BANNED"


def test_5sim_adapter_plain_text_errors_and_country_fallback():
    http = _Fake5simHttp(
        buy_responses=[
            _FakeResp(200, "no free phones"),
            _FakeResp(
                200,
                {
                    "id": 9001,
                    "phone": "+6281234567890",
                    "operator": "any",
                    "product": "openai",
                    "price": 0.09,
                    "status": "RECEIVED",
                    "country": "indonesia",
                },
            ),
        ]
    )
    adapter = FiveSimSmsAdapter(
        "test-5sim-jwt",
        country="england,indonesia",
        operator="any",
        product="openai",
        proxy_url="",
    )
    aid, phone, _price, country, _op = adapter.buy_activation(http)
    assert aid == "9001"
    assert phone == "6281234567890"
    assert country == "indonesia"

    # 纯文本错误分类
    http_no_bal = _Fake5simHttp(buy_responses=[_FakeResp(200, "not enough user balance")])
    with pytest.raises(FiveSimNoBalanceError):
        adapter.buy_activation(http_no_bal, country="england")

    http_unauth = _Fake5simHttp(buy_responses=[_FakeResp(401, "")])
    with pytest.raises(FiveSimSmsError, match="API Key 无效"):
        adapter.buy_activation(http_unauth, country="england")

    http_oos = _Fake5simHttp(
        buy_responses=[_FakeResp(200, "no free phones"), _FakeResp(200, "no free phones")]
    )
    with pytest.raises(FiveSimNoNumbersError):
        adapter.buy_activation(http_oos, country="england")


def test_install_5sim_sms_patch_and_restore(monkeypatch):
    monkeypatch.setenv("FIVESIM_API_KEY", "test-5sim-jwt")
    monkeypatch.setenv("FIVESIM_COUNTRY", "england")
    monkeypatch.setenv("FIVESIM_OPERATOR", "any")
    monkeypatch.setenv("FIVESIM_PRODUCT", "openai")
    monkeypatch.delenv("FIVESIM_MAX_PRICE", raising=False)
    http = _Fake5simHttp()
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
    patch = install_5sim_sms_patch(fake_mod)
    try:
        aid, phone = fake_mod.acquire_number()
        assert aid == "778899"
        assert phone == "447700900728"
        assert fake_mod._request_grizzly(http, {"action": "getStatus", "id": aid}) == "STATUS_OK:654321"
        assert fake_mod.set_status(aid, 6, http=http) == "ACCESS_ACTIVATION"
        fake_mod.cancel(aid, http=http, background=False)
    finally:
        patch.restore()
    assert fake_mod._request_grizzly(http, {}) == "ORIGINAL"


def test_sms_config_persists_5sim_and_reveals_by_provider(tmp_path: Path, monkeypatch):
    for key in (
        "SMS_PROVIDER",
        "FIVESIM_API_KEY",
        "FIVESIM_COUNTRY",
        "FIVESIM_OPERATOR",
        "FIVESIM_PRODUCT",
        "FIVESIM_MAX_PRICE",
        "HERO_SMS_API_KEY",
        "GETATEXT_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    env_path = tmp_path / ".env"
    store = SmsConfigStore(env_path)
    snap = store.save(
        {
            "provider": "5sim",
            "fivesim_country": "england,usa",
            "fivesim_operator": "virtual51",
            "fivesim_product": "openai",
            "fivesim_max_price": "0.18",
            "fivesim_credential": "jwt-5sim-secret",
            "credential": "hero-secret-key",
        }
    )
    assert snap["provider"] == "5sim"
    assert snap["fivesim_credential_configured"] is True
    assert snap["fivesim_country"] == "england,usa"
    assert snap["fivesim_operator"] == "virtual51"
    assert snap["fivesim_product"] == "openai"
    assert snap["fivesim_max_price"] == "0.18"
    assert "jwt-5sim-secret" not in repr(snap)
    assert store.reveal_credential("5sim") == "jwt-5sim-secret"
    assert store.reveal_credential("hero") == "hero-secret-key"
    values = dotenv_values(env_path)
    assert values["SMS_PROVIDER"] == "5sim"
    assert values["FIVESIM_API_KEY"] == "jwt-5sim-secret"


def test_5sim_retry_policy_and_artifact_log_parsing():
    assert classify_provider_failure("5sim 暂无可用号码：no free phones") is SmsFailure.NO_NUMBERS
    assert classify_provider_failure("5sim 余额不足：not enough user balance") is SmsFailure.NO_BALANCE
    assert classify_provider_failure("5sim API Key 无效：HTTP 401") is SmsFailure.BAD_KEY

    log_text = (
        "2026-12-14 19:30:00,000 [INFO] "
        "[SMS:5sim] acquired country=england price=0.08 action=buy-activation activation_id=778899 operator=virtual51\n"
        "2026-12-14 19:30:02,000 [INFO] "
        "[Codex] 短信已发送，开始轮询验证码 activation_id=778899\n"
        "2026-12-14 19:30:10,000 [INFO] "
        "[Codex] 手机号验证通过\n"
    )
    rows, cancel_errors = _parse_sms_log(log_text, relative="codex-test.log")
    assert cancel_errors == 0
    assert len(rows) == 1
    assert rows[0]["price"] == "0.08"
    assert rows[0]["status"] == "verified"


def test_subpath_reverse_proxy_auth_and_base_path_rendering(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("WEBUI_AUTH_CODE", "SecretPass*123")
    monkeypatch.setenv("WEBUI_BASE_PATH", "/codex-auto-sms-receiver")

    # 在临时项目目录中复用真实 templates，避免污染仓库 .env
    (tmp_path / "templates").symlink_to(repo_root / "templates")
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()
    log_dir.mkdir()

    settings = Settings(
        project_root=tmp_path,
        data_dir=data_dir,
        log_dir=log_dir,
        browser_executable=None,
        browser_timeout_seconds=60,
        host="0.0.0.0",
        port=5015,
    )
    app = create_app(settings)
    client = app.test_client()

    # 1. 健康检查在剥离前缀和带前缀两种模式下均返回 200
    assert client.get("/health").status_code == 200
    assert client.get("/codex-auto-sms-receiver/health").status_code == 200

    # 2. 通过 X-Forwarded-Prefix 访问首页未登录时，应重定向到带前缀的 /login
    prefix_headers = {"X-Forwarded-Prefix": "/codex-auto-sms-receiver", "X-Forwarded-Proto": "https"}
    resp = client.get("/", headers=prefix_headers)
    assert resp.status_code == 303
    assert resp.headers["Location"].startswith("/codex-auto-sms-receiver/login")

    # 3. 登录页表单 action 应带子路径前缀
    login_page = client.get("/login", headers=prefix_headers)
    assert login_page.status_code == 200
    assert 'action="/codex-auto-sms-receiver/login"' in login_page.get_data(as_text=True)

    # 4. 提交正确密码后应重定向回 /codex-auto-sms-receiver/
    post_resp = client.post(
        "/login",
        data={"password": "SecretPass*123", "next": "/"},
        headers=prefix_headers,
    )
    assert post_resp.status_code == 303
    assert post_resp.headers["Location"] == "/codex-auto-sms-receiver/"

    # 5. 登录后首页应注入 BASE_PATH="/codex-auto-sms-receiver" 且不与无前缀缓存串用
    index_with_prefix = client.get("/", headers=prefix_headers)
    assert index_with_prefix.status_code == 200
    html_prefixed = index_with_prefix.get_data(as_text=True)
    assert 'const BASE_PATH="/codex-auto-sms-receiver"' in html_prefixed
    assert 'id="selectProvider5sim"' in html_prefixed
    assert 'id="fivesimSelectionMode"' in html_prefixed
    assert 'id="query5simAllPrices"' in html_prefixed
    assert "data-fivesim-country" in html_prefixed
    assert "data-pick-5sim-country" not in html_prefixed

    index_root = client.get("/")
    assert index_root.status_code == 200
    assert 'const BASE_PATH=""' in index_root.get_data(as_text=True)

    # 6. /api/sms-config/reveal 按 provider 准确返回对应 Key
    save_resp = client.post(
        "/api/sms-config",
        json={
            "provider": "5sim",
            "fivesim_country": "england",
            "fivesim_operator": "any",
            "fivesim_product": "openai",
            "fivesim_credential": "my-5sim-token",
            "credential": "my-hero-token",
        },
        headers=prefix_headers,
    )
    assert save_resp.status_code == 200
    reveal_5sim = client.post(
        "/api/sms-config/reveal",
        json={"provider": "5sim", "confirmed": True},
        headers=prefix_headers,
    )
    assert reveal_5sim.status_code == 200
    assert reveal_5sim.get_json()["credential"] == "my-5sim-token"


def test_5sim_auto_mode_prefers_high_rate_and_rotates_after_cancel(tmp_path: Path, monkeypatch):
    cooldown_file = tmp_path / "fivesim-cooldown.json"
    monkeypatch.setenv("FIVESIM_API_KEY", "test-5sim-jwt")
    monkeypatch.setenv("FIVESIM_SELECTION_MODE", "auto")
    monkeypatch.setenv("FIVESIM_COUNTRY", "any")
    monkeypatch.setenv("FIVESIM_OPERATOR", "any")
    monkeypatch.setenv("FIVESIM_PRODUCT", "openai")
    monkeypatch.setenv("FIVESIM_MAX_PRICE", "0.20")
    monkeypatch.setenv("FIVESIM_COOLDOWN_FILE", str(cooldown_file))

    price_payload = {
        "openai": {
            "england": {
                "virtual51": {"cost": 0.0609, "count": 65000, "rate": 2.44, "rate24": 1.08},
                "virtual66": {"cost": 0.1250, "count": 7700, "rate": 27.64, "rate24": 38.80},
            },
            "poland": {
                "virtual58": {"cost": 0.0720, "count": 40, "rate": 26.92, "rate24": 69.57},
            },
        }
    }
    buy_responses = [
        _FakeResp(
            200,
            {
                "id": 1001,
                "phone": "+48500111222",
                "operator": "virtual58",
                "product": "openai",
                "price": 0.072,
                "status": "RECEIVED",
                "country": "poland",
            },
        ),
        _FakeResp(
            200,
            {
                "id": 1002,
                "phone": "+447700900111",
                "operator": "virtual66",
                "product": "openai",
                "price": 0.125,
                "status": "RECEIVED",
                "country": "england",
            },
        ),
    ]
    http = _Fake5simHttp(buy_responses=buy_responses, price_payload=price_payload)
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
    patch = install_5sim_sms_patch(fake_mod)
    try:
        # 第一次应优先挑选综合成功率最高的 poland/virtual58，而非最便宜但成功率极低的 england/virtual51
        aid1, _phone1 = fake_mod.acquire_number()
        assert aid1 == "1001"
        buy_urls = [c[0] for c in http.calls if "/user/buy/activation/" in c[0]]
        assert buy_urls[0].endswith("/user/buy/activation/poland/virtual58/openai")

        # 模拟 OpenAI 拒发取消后，立刻降权冷却 poland/virtual58
        fake_mod.cancel(aid1, http=http, background=False)

        # 第二次重试应自动轮换到次优高成功率的 england/virtual66
        aid2, _phone2 = fake_mod.acquire_number()
        assert aid2 == "1002"
        buy_urls = [c[0] for c in http.calls if "/user/buy/activation/" in c[0]]
        assert buy_urls[1].endswith("/user/buy/activation/england/virtual66/openai")
    finally:
        patch.restore()


def test_5sim_manual_mode_locks_country_operator_and_respects_max_price(tmp_path: Path):
    price_payload = {
        "england": {
            "openai": {
                "virtual66": {"cost": 0.1250, "count": 500, "rate": 28.0, "rate24": 39.0},
                "virtual51": {"cost": 0.0609, "count": 65000, "rate": 2.4, "rate24": 1.0},
            }
        }
    }
    http = _Fake5simHttp(price_payload=price_payload)
    adapter = FiveSimSmsAdapter(
        "test-5sim-jwt",
        country="england",
        operator="virtual66",
        product="openai",
        max_price="0.15",
        selection_mode="manual",
        proxy_url="",
        cooldown_file=tmp_path / "cd.json",
    )
    aid, _phone, _price, _c, _op = adapter.buy_activation(http)
    assert aid == "778899"
    buy_urls = [c[0] for c in http.calls if "/user/buy/activation/" in c[0]]
    assert buy_urls[0].endswith("/user/buy/activation/england/virtual66/openai")

    # 手动模式下如果锁定号段超价，应直接报无可用号码而不漂移到更便宜的 virtual51
    adapter_low_cap = FiveSimSmsAdapter(
        "test-5sim-jwt",
        country="england",
        operator="virtual66",
        product="openai",
        max_price="0.10",
        selection_mode="manual",
        proxy_url="",
        cooldown_file=tmp_path / "cd.json",
    )
    with pytest.raises(FiveSimNoNumbersError, match="超出上限"):
        adapter_low_cap.buy_activation(http)


def test_sms_config_saves_and_validates_5sim_selection_mode(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("FIVESIM_SELECTION_MODE", raising=False)
    store = SmsConfigStore(tmp_path / ".env")
    snap = store.save(
        {
            "provider": "5sim",
            "fivesim_selection_mode": "manual",
            "fivesim_country": "england",
            "fivesim_operator": "virtual66",
            "fivesim_product": "openai",
            "fivesim_credential": "jwt-manual",
        }
    )
    assert snap["fivesim_selection_mode"] == "manual"
    assert dotenv_values(tmp_path / ".env")["FIVESIM_SELECTION_MODE"] == "manual"

    with pytest.raises(ValueError, match="5sim 选号模式"):
        store.save({"provider": "5sim", "fivesim_selection_mode": "invalid_mode"})
