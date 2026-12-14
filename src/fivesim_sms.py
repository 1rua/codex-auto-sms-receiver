"""5sim 接码平台 REST API v1 适配器与运行时补丁。

官方文档：https://5sim.net/docs
鉴权方式：HTTP 请求头 ``Authorization: Bearer <API_KEY>``
核心接口：
    - GET /v1/user/profile
    - GET /v1/guest/countries
    - GET /v1/guest/prices?product=<product>[&country=<country>]
    - GET /v1/user/buy/activation/{country}/{operator}/{product}
    - GET /v1/user/check/{id}
    - GET /v1/user/finish/{id}
    - GET /v1/user/cancel/{id}
    - GET /v1/user/ban/{id}
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from types import ModuleType
from typing import Any, Mapping
from urllib.parse import quote


FIVESIM_API_BASE = "https://5sim.net/v1"
FIVESIM_DEFAULT_COUNTRY = "any"
FIVESIM_DEFAULT_OPERATOR = "any"
FIVESIM_DEFAULT_PRODUCT = "openai"

_PRICE_CACHE_TTL_SECONDS = 45.0


class FiveSimSmsError(RuntimeError):
    """5sim 请求基础异常。"""


class FiveSimNoNumbersError(FiveSimSmsError):
    """5sim 暂无可用号码异常。"""


class FiveSimNoBalanceError(FiveSimSmsError):
    """5sim 余额不足异常。"""


def _phone_digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _normalize_country_slug(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return re.sub(r"[^a-z0-9_-]+", "", text)


def _normalize_countries(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = re.split(r"[,\s;，；]+", str(value or "").strip())
    result: list[str] = []
    for item in items:
        slug = _normalize_country_slug(item)
        if slug and slug not in result:
            result.append(slug)
    return result or [FIVESIM_DEFAULT_COUNTRY]


def _normalize_operator(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return FIVESIM_DEFAULT_OPERATOR
    cleaned = re.sub(r"[^a-z0-9_-]+", "", text)
    return cleaned or FIVESIM_DEFAULT_OPERATOR


def _normalize_product(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"", "dr", "chatgpt", "openai"}:
        return FIVESIM_DEFAULT_PRODUCT
    cleaned = re.sub(r"[^a-z0-9_-]+", "", text)
    return cleaned or FIVESIM_DEFAULT_PRODUCT


def _parse_optional_price(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None


def _first_proxy(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return next((str(item).strip() for item in value if str(item).strip()), "")
    text = str(value or "").strip()
    if not text or text == "[]":
        return ""
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, list):
            return _first_proxy(parsed)
    return next(
        (item.strip() for item in re.split(r"[\r\n,;]+", text) if item.strip()),
        "",
    )


def _fivesim_proxy_url() -> str:
    explicit = _first_proxy(os.getenv("FIVESIM_PROXY", ""))
    if explicit:
        return explicit
    return _first_proxy(os.getenv("PROXY_POOL", ""))


def _extract_code(payload: Mapping[str, Any]) -> str:
    sms_list = payload.get("sms")
    if isinstance(sms_list, list):
        for item in reversed(sms_list):
            if isinstance(item, Mapping):
                direct_code = str(item.get("code") or "").strip()
                if direct_code:
                    return direct_code
                body = str(item.get("text") or "").strip()
                if body:
                    match = re.search(r"\b(\d{4,8})\b", body)
                    if match:
                        return match.group(1)
            elif isinstance(item, str) and item.strip():
                match = re.search(r"\b(\d{4,8})\b", item)
                if match:
                    return match.group(1)
    direct = str(payload.get("code") or "").strip()
    if direct:
        return direct
    return ""


def flatten_5sim_prices(
    raw_payload: Mapping[str, Any],
    *,
    product: str = FIVESIM_DEFAULT_PRODUCT,
    country: str = "",
) -> list[dict[str, Any]]:
    """兼容 5sim 两种价格响应嵌套结构并输出统一列表。

    - 带 country 与 product 时返回 ``{country: {product: {operator: {cost, count, rate}}}}``
    - 仅带 product 时返回 ``{product: {country: {operator: {cost, count, rate}}}}``
    """

    if not isinstance(raw_payload, Mapping):
        return []

    target_product = _normalize_product(product)
    target_country = _normalize_country_slug(country)
    rows: list[dict[str, Any]] = []

    def _append_operators(c_name: str, p_name: str, operators_map: Mapping[str, Any]) -> None:
        if target_country and target_country != "any" and c_name != target_country:
            return
        if target_product and p_name != target_product:
            return
        for op_name, info in operators_map.items():
            if not isinstance(info, Mapping):
                continue
            try:
                cost = float(info.get("cost"))
            except (TypeError, ValueError):
                continue
            try:
                count = int(info.get("count") or 0)
            except (TypeError, ValueError):
                count = 0
            try:
                rate = float(info.get("rate") or 0.0)
            except (TypeError, ValueError):
                rate = 0.0
            rows.append(
                {
                    "country": c_name,
                    "product": p_name,
                    "operator": str(op_name).strip().lower(),
                    "cost": cost,
                    "count": count,
                    "rate": rate,
                }
            )

    # 结构 A: {product: {country: {operator: {...}}}}
    if target_product in raw_payload and isinstance(raw_payload[target_product], Mapping):
        countries_map = raw_payload[target_product]
        for c_name, operators_map in countries_map.items():
            if isinstance(operators_map, Mapping):
                _append_operators(str(c_name).strip().lower(), target_product, operators_map)
        return rows

    # 结构 B: {country: {product: {operator: {...}}}}
    for c_name, products_map in raw_payload.items():
        if not isinstance(products_map, Mapping):
            continue
        for p_name, operators_map in products_map.items():
            if isinstance(operators_map, Mapping):
                _append_operators(
                    str(c_name).strip().lower(),
                    str(p_name).strip().lower(),
                    operators_map,
                )
    return rows


class FiveSimSmsAdapter:
    """5sim v1 REST API 鉴权客户端。"""

    def __init__(
        self,
        api_key: str,
        *,
        country: str | list[str] | None = None,
        operator: str | None = None,
        product: str | None = None,
        max_price: float | str | Decimal | None = None,
        proxy_url: str | None = None,
        provider_error: type[Exception] = FiveSimSmsError,
        no_numbers_error: type[Exception] = FiveSimNoNumbersError,
        no_balance_error: type[Exception] = FiveSimNoBalanceError,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        raw_country = (
            country
            if country is not None
            else os.getenv("FIVESIM_COUNTRY", FIVESIM_DEFAULT_COUNTRY)
        )
        self._countries = _normalize_countries(raw_country)
        self._operator = _normalize_operator(
            operator if operator is not None else os.getenv("FIVESIM_OPERATOR", FIVESIM_DEFAULT_OPERATOR)
        )
        self._product = _normalize_product(
            product if product is not None else os.getenv("FIVESIM_PRODUCT", FIVESIM_DEFAULT_PRODUCT)
        )
        raw_max_price = (
            max_price
            if max_price is not None
            else os.getenv("FIVESIM_MAX_PRICE", "")
        )
        self._max_price = _parse_optional_price(raw_max_price)
        self._proxy_url = _fivesim_proxy_url() if proxy_url is None else _first_proxy(proxy_url)
        self._provider_error = provider_error
        self._no_numbers_error = no_numbers_error
        self._no_balance_error = no_balance_error
        self._price_cache_lock = threading.RLock()
        self._price_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}

    def _headers(self, *, authenticated: bool = True) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if authenticated:
            if not self._api_key:
                raise self._provider_error("5sim API key is empty")
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _configure_http(self, http: Any) -> None:
        if not self._proxy_url:
            return
        try:
            current = getattr(http, "proxies", None)
            proxies = dict(current) if isinstance(current, Mapping) else {}
            proxies.update({"http": self._proxy_url, "https": self._proxy_url})
            http.proxies = proxies
        except Exception as exc:
            raise self._provider_error(
                f"5sim proxy configuration failed ({type(exc).__name__})"
            ) from exc

    def _sanitize(self, text: str) -> str:
        safe = str(text or "").replace("\r", " ").replace("\n", " ").strip()[:240]
        if self._api_key:
            safe = safe.replace(self._api_key, "[redacted]")
        safe = re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", safe)
        return safe

    def _raise_classified_error(self, error_text: str, status_code: int) -> None:
        safe = self._sanitize(error_text)
        lower = safe.casefold()
        if status_code in {401, 403} or any(
            marker in lower
            for marker in ("unauthorized", "invalid token", "bad token", "forbidden", "bad key")
        ):
            raise self._provider_error(f"5sim API Key 无效：{safe or f'HTTP {status_code}'}")
        if status_code == 402 or any(
            marker in lower
            for marker in ("not enough user balance", "not enough balance", "insufficient", "no balance")
        ):
            raise self._no_balance_error(f"5sim 余额不足：{safe or f'HTTP {status_code}'}")
        if any(
            marker in lower
            for marker in ("no free phones", "no product", "no number", "out of stock", "not available")
        ):
            raise self._no_numbers_error(f"5sim 暂无可用号码：{safe or f'HTTP {status_code}'}")
        raise self._provider_error(f"5sim 请求失败 (HTTP {status_code})：{safe or 'unknown error'}")

    def _call(
        self,
        http: Any,
        endpoint: str,
        *,
        authenticated: bool = True,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._configure_http(http)
        url = f"{FIVESIM_API_BASE}/{endpoint.lstrip('/')}"
        headers = self._headers(authenticated=authenticated)
        try:
            if params:
                response = http.get(url, headers=headers, params=dict(params))
            else:
                response = http.get(url, headers=headers)
        except Exception as exc:
            raise self._provider_error(f"5sim request failed ({type(exc).__name__})") from exc

        status_code = int(getattr(response, "status_code", 0) or 0)
        raw_text = str(getattr(response, "text", "") or "").strip()

        if status_code in {401, 403}:
            self._raise_classified_error(raw_text or f"HTTP {status_code}", status_code)

        data: Any = None
        try:
            data = response.json()
        except Exception:
            if raw_text and raw_text[:1] in {"{", "["}:
                try:
                    data = json.loads(raw_text)
                except ValueError:
                    data = None

        # 5sim 在无号/余额不足/参数错误时常返回 HTTP 200 纯文本（如 "no free phones"）
        if not isinstance(data, dict):
            if status_code >= 400 or raw_text:
                self._raise_classified_error(raw_text or f"HTTP {status_code}", status_code)
            raise self._provider_error(f"5sim 返回空响应 (HTTP {status_code})")

        if status_code >= 400:
            err_msg = str(data.get("message") or data.get("error") or raw_text)
            self._raise_classified_error(err_msg, status_code)

        return data

    def get_profile(self, http: Any) -> dict[str, Any]:
        return self._call(http, "/user/profile", authenticated=True)

    def get_countries(self, http: Any) -> dict[str, Any]:
        return self._call(http, "/guest/countries", authenticated=False)

    def get_prices(
        self,
        http: Any,
        *,
        country: str = "",
        product: str | None = None,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        prod = _normalize_product(product or self._product)
        ctry = _normalize_country_slug(country)
        cache_key = (ctry or "any", prod)
        now = time.monotonic()
        if use_cache:
            with self._price_cache_lock:
                cached = self._price_cache.get(cache_key)
                if cached is not None and (now - cached[0]) < _PRICE_CACHE_TTL_SECONDS:
                    return [dict(item) for item in cached[1]]

        params: dict[str, str] = {"product": prod}
        if ctry and ctry != "any":
            params["country"] = ctry
        payload = self._call(http, "/guest/prices", authenticated=False, params=params)
        rows = flatten_5sim_prices(payload, product=prod, country=ctry)
        with self._price_cache_lock:
            self._price_cache[cache_key] = (time.monotonic(), [dict(item) for item in rows])
        return rows

    def _select_candidates_within_budget(
        self,
        http: Any,
        *,
        country: str,
        operator: str,
        product: str,
        max_price: Decimal,
    ) -> list[tuple[str, str, float]]:
        rows = self.get_prices(http, country=country, product=product, use_cache=True)
        matched: list[dict[str, Any]] = []
        for row in rows:
            if int(row.get("count") or 0) <= 0:
                continue
            if operator != "any" and str(row.get("operator") or "") != operator:
                continue
            try:
                cost_dec = Decimal(str(row.get("cost")))
            except InvalidOperation:
                continue
            if cost_dec <= max_price:
                matched.append(row)
        # 优先选择有历史成功率记录且价格较低的运营商
        matched.sort(
            key=lambda item: (
                0 if float(item.get("rate") or 0.0) > 0 else 1,
                float(item.get("cost") or 0.0),
                -float(item.get("rate") or 0.0),
                -int(item.get("count") or 0),
            )
        )
        return [
            (str(item["country"]), str(item["operator"]), float(item["cost"]))
            for item in matched
        ]

    def _buy_once(
        self,
        http: Any,
        *,
        country: str,
        operator: str,
        product: str,
    ) -> tuple[str, str, str, str, str]:
        endpoint = (
            f"/user/buy/activation/{quote(country, safe='')}/"
            f"{quote(operator, safe='')}/{quote(product, safe='')}"
        )
        data = self._call(http, endpoint, authenticated=True)
        activation_id = str(data.get("id") or "").strip()
        phone = _phone_digits(data.get("phone"))
        price_val = data.get("price")
        price = str(price_val).strip() if price_val not in (None, "") else "auto"
        used_country = _normalize_country_slug(data.get("country")) or country
        used_operator = _normalize_operator(data.get("operator")) or operator
        if not activation_id or not phone:
            raise self._provider_error("5sim buy/activation 返回了无效的 id 或 phone")
        return activation_id, phone, price, used_country, used_operator

    def buy_activation(
        self,
        http: Any,
        *,
        country: str | None = None,
        operator: str | None = None,
        product: str | None = None,
    ) -> tuple[str, str, str, str, str]:
        countries = _normalize_countries(country) if country else list(self._countries)
        op = _normalize_operator(operator) if operator else self._operator
        prod = _normalize_product(product) if product else self._product

        last_no_numbers: Exception | None = None
        for target_country in countries:
            if self._max_price is not None:
                try:
                    candidates = self._select_candidates_within_budget(
                        http,
                        country=target_country,
                        operator=op,
                        product=prod,
                        max_price=self._max_price,
                    )
                except Exception as exc:
                    if isinstance(exc, (self._no_balance_error, self._provider_error)):
                        # 公开价格接口偶发波动时，不阻断余额/鉴权错误以外的兜底尝试
                        candidates = []
                    else:
                        candidates = []
                if not candidates:
                    last_no_numbers = self._no_numbers_error(
                        f"5sim 暂无符合最高价 {self._max_price} 的可用号码（country={target_country}）"
                    )
                    continue
                for cand_country, cand_op, _cand_cost in candidates[:8]:
                    try:
                        return self._buy_once(
                            http,
                            country=cand_country,
                            operator=cand_op,
                            product=prod,
                        )
                    except self._no_numbers_error as exc:
                        last_no_numbers = exc
                        continue
                continue

            try:
                return self._buy_once(
                    http,
                    country=target_country,
                    operator=op,
                    product=prod,
                )
            except self._no_numbers_error as exc:
                last_no_numbers = exc
                continue

        if last_no_numbers is not None:
            raise last_no_numbers
        raise self._no_numbers_error("5sim 暂无可用号码")

    def check_order(self, http: Any, activation_id: Any) -> str:
        order_id = str(activation_id or "").strip()
        if not order_id:
            raise self._provider_error("5sim order id is empty")
        data = self._call(http, f"/user/check/{quote(order_id, safe='')}", authenticated=True)
        code = _extract_code(data)
        if code:
            return f"STATUS_OK:{code}"
        status = str(data.get("status") or "").strip().upper()
        if status in {"CANCELED", "CANCELLED", "BANNED", "TIMEOUT", "FINISHED"}:
            return "STATUS_CANCEL"
        return "STATUS_WAIT_CODE"

    def finish_order(self, http: Any, activation_id: Any) -> dict[str, Any]:
        order_id = str(activation_id or "").strip()
        return self._call(http, f"/user/finish/{quote(order_id, safe='')}", authenticated=True)

    def cancel_order(self, http: Any, activation_id: Any) -> dict[str, Any]:
        order_id = str(activation_id or "").strip()
        return self._call(http, f"/user/cancel/{quote(order_id, safe='')}", authenticated=True)

    def ban_order(self, http: Any, activation_id: Any) -> dict[str, Any]:
        order_id = str(activation_id or "").strip()
        return self._call(http, f"/user/ban/{quote(order_id, safe='')}", authenticated=True)


class _RuntimeFiveSimCoordinator:
    """将 5sim 订单生命周期桥接到上游 sms_provider 契约。"""

    def __init__(self, module: Any, adapter: FiveSimSmsAdapter) -> None:
        self.module = module
        self.adapter = adapter

    def request_dispatch(self, http: Any, params: Mapping[str, Any]) -> str:
        action = str(params.get("action") or "").strip()
        if action in {"getStatus", "getStatusV2"}:
            return self.adapter.check_order(http, params.get("id"))
        if action == "setStatus":
            status = str(params.get("status") or "").strip()
            if status == "8":
                self.adapter.cancel_order(http, params.get("id"))
                return "ACCESS_CANCEL"
            if status == "6":
                self.adapter.finish_order(http, params.get("id"))
                return "ACCESS_ACTIVATION"
            return "ACCESS_READY"
        raise self.adapter._provider_error(f"5sim unsupported action: {action}")

    def acquire_number(self, http: Any = None, service: str | None = None, country: str | None = None):
        own_http = http is None
        http = http or self.module._http()
        try:
            activation_id, phone, price, used_country, used_operator = self.adapter.buy_activation(
                http,
                country=country,
                product=service,
            )
            acquired = getattr(self.module, "_ACQUIRED_AT", None)
            if isinstance(acquired, dict):
                acquired[activation_id] = time.time()
            logger = getattr(self.module, "logger", None)
            if logger is not None:
                logger.info(
                    "[SMS:5sim] acquired country=%s price=%s action=buy-activation activation_id=%s operator=%s",
                    used_country,
                    price,
                    activation_id,
                    used_operator,
                )
            return activation_id, phone
        finally:
            if own_http:
                try:
                    http.close()
                except Exception:
                    pass

    def set_status(self, activation_id: Any, status: int, http: Any = None) -> str:
        code = int(status)
        if code == 8:
            self.cancel(activation_id, http=http, background=False)
            return "ACCESS_CANCEL"
        if code == 6:
            self.complete(activation_id, http=http)
            return "ACCESS_ACTIVATION"
        return "ACCESS_READY"

    def complete(self, activation_id: Any, http: Any = None) -> None:
        client = http or self.module._http()
        own_client = client is not http
        try:
            try:
                self.adapter.finish_order(client, activation_id)
            except Exception as exc:
                logger = getattr(self.module, "logger", None)
                if logger is not None:
                    logger.warning("[SMS:5sim] finish failed (%s)", type(exc).__name__)
            acquired = getattr(self.module, "_ACQUIRED_AT", None)
            if isinstance(acquired, dict):
                acquired.pop(str(activation_id), None)
            logger = getattr(self.module, "logger", None)
            if logger is not None:
                logger.info("[SMS:5sim] completed activation_id=%s", activation_id)
        finally:
            if own_client:
                try:
                    client.close()
                except Exception:
                    pass

    def cancel(self, activation_id: Any, http: Any = None, background: bool = True) -> None:
        def do_cancel() -> None:
            client = http if (not background and http is not None) else self.module._http()
            own_client = client is not http
            try:
                for attempt in range(2):
                    try:
                        self.adapter.cancel_order(client, activation_id)
                        acquired = getattr(self.module, "_ACQUIRED_AT", None)
                        if isinstance(acquired, dict):
                            acquired.pop(str(activation_id), None)
                        logger = getattr(self.module, "logger", None)
                        if logger is not None:
                            logger.info("[SMS:5sim] cancelled activation_id=%s", activation_id)
                        return
                    except Exception as exc:
                        if attempt == 0:
                            time.sleep(3)
                        else:
                            logger = getattr(self.module, "logger", None)
                            if logger is not None:
                                logger.warning("[SMS:5sim] cancel failed (%s)", type(exc).__name__)
            finally:
                if own_client:
                    try:
                        client.close()
                    except Exception:
                        pass

        if background:
            threading.Thread(
                target=do_cancel,
                name=f"sms-cancel-5sim-{activation_id}",
                daemon=True,
            ).start()
            return
        do_cancel()


_PATCH_LOCK = threading.RLock()


@dataclass
class FiveSimSmsPatch:
    module: ModuleType | Any
    original_request: Any
    patched_request: Any
    original_functions: dict[str, Any] = field(default_factory=dict)
    patched_functions: dict[str, Any] = field(default_factory=dict)
    _restored: bool = field(default=False, init=False, repr=False)

    def restore(self) -> None:
        with _PATCH_LOCK:
            if self._restored:
                return
            for name, original in self.original_functions.items():
                if getattr(self.module, name, None) is self.patched_functions.get(name):
                    setattr(self.module, name, original)
            if getattr(self.module, "_request_grizzly", None) is self.patched_request:
                self.module._request_grizzly = self.original_request
            self._restored = True


def install_5sim_sms_patch(sms_provider: ModuleType | Any) -> FiveSimSmsPatch:
    """将 5sim 适配器安装到上游 sms_provider 生命周期上。"""

    adapter = FiveSimSmsAdapter(
        os.getenv("FIVESIM_API_KEY", ""),
        provider_error=sms_provider.SmsProviderError,
        no_numbers_error=sms_provider.SmsNoNumbersError,
        no_balance_error=sms_provider.SmsNoBalanceError,
    )
    logger = getattr(sms_provider, "logger", None)
    if logger is not None:
        logger.info(
            "[SMS:5sim] API transport=%s country=%s operator=%s product=%s max_price=%s",
            "proxy" if adapter._proxy_url else "direct",
            ",".join(adapter._countries),
            adapter._operator,
            adapter._product,
            str(adapter._max_price) if adapter._max_price is not None else "auto",
        )

    with _PATCH_LOCK:
        original_request = sms_provider._request_grizzly
        lifecycle_names = ("acquire_number", "set_status", "complete", "cancel")
        original_functions = {
            name: getattr(sms_provider, name)
            for name in lifecycle_names
            if callable(getattr(sms_provider, name, None))
        }
        coordinator = _RuntimeFiveSimCoordinator(sms_provider, adapter)

        def fivesim_request(http: Any, params: Mapping[str, Any]) -> str:
            return coordinator.request_dispatch(http, params)

        sms_provider._request_grizzly = fivesim_request
        patched_functions: dict[str, Any] = {}
        for name in lifecycle_names:
            if name not in original_functions:
                continue
            patched = getattr(coordinator, name)
            patched_functions[name] = patched
            setattr(sms_provider, name, patched)

        return FiveSimSmsPatch(
            module=sms_provider,
            original_request=original_request,
            patched_request=fivesim_request,
            original_functions=original_functions,
            patched_functions=patched_functions,
        )


__all__ = [
    "FIVESIM_API_BASE",
    "FIVESIM_DEFAULT_COUNTRY",
    "FIVESIM_DEFAULT_OPERATOR",
    "FIVESIM_DEFAULT_PRODUCT",
    "FiveSimNoBalanceError",
    "FiveSimNoNumbersError",
    "FiveSimSmsAdapter",
    "FiveSimSmsError",
    "FiveSimSmsPatch",
    "flatten_5sim_prices",
    "install_5sim_sms_patch",
]
