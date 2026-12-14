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
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping
from urllib.parse import quote


FIVESIM_API_BASE = "https://5sim.net/v1"
FIVESIM_DEFAULT_COUNTRY = "any"
FIVESIM_DEFAULT_OPERATOR = "any"
FIVESIM_DEFAULT_PRODUCT = "openai"
FIVESIM_DEFAULT_SELECTION_MODE = "auto"

_PRICE_CACHE_TTL_SECONDS = 45.0
_ROUTE_FAIL_COOLDOWN_SECONDS = 300.0
_ROUTE_OOS_COOLDOWN_SECONDS = 45.0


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


def _normalize_selection_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"manual", "fixed"}:
        return "manual"
    return "auto"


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


def _extract_digits_code(text: str) -> str:
    body = str(text or "").strip()
    if not body:
        return ""
    # 兼容 OpenAI 可能发送的 123-456 格式或连续 4-8 位数字验证码
    hyphen = re.search(r"\b(\d{3})-(\d{3})\b", body)
    if hyphen:
        return hyphen.group(1) + hyphen.group(2)
    match = re.search(r"\b(\d{4,8})\b", body)
    return match.group(1) if match else ""


def _extract_code(payload: Mapping[str, Any]) -> str:
    sms_list = payload.get("sms")
    if isinstance(sms_list, list):
        for item in reversed(sms_list):
            if isinstance(item, Mapping):
                direct_code = _extract_digits_code(str(item.get("code") or "")) or str(item.get("code") or "").strip()
                if direct_code:
                    return direct_code
                body_code = _extract_digits_code(str(item.get("text") or ""))
                if body_code:
                    return body_code
            elif isinstance(item, str) and item.strip():
                body_code = _extract_digits_code(item)
                if body_code:
                    return body_code
    direct = str(payload.get("code") or "").strip()
    if direct:
        return _extract_digits_code(direct) or direct
    return ""


def _effective_rate(row: Mapping[str, Any]) -> float:
    """综合当前成功率与 24h 成功率，用于高成功率号段优先排序。"""

    try:
        rate = float(row.get("rate") or 0.0)
    except (TypeError, ValueError):
        rate = 0.0
    raw_rate24 = row.get("rate24")
    if raw_rate24 is None or raw_rate24 == "":
        return rate
    try:
        rate24 = float(raw_rate24)
    except (TypeError, ValueError):
        return rate
    if rate > 0 and rate24 > 0:
        return round(rate * 0.6 + rate24 * 0.4, 2)
    return max(rate, rate24)


def sort_5sim_offers(
    offers: list[dict[str, Any]],
    *,
    sort_by: str = "rate",
) -> list[dict[str, Any]]:
    """按成功率优先（默认）或价格优先排序 5sim 报价。"""

    mode = str(sort_by or "rate").strip().lower()
    copied = [dict(item) for item in offers]
    if mode == "cost":
        copied.sort(
            key=lambda item: (
                float(item.get("cost") or 0.0),
                -_effective_rate(item),
                -int(item.get("count") or 0),
            )
        )
    else:
        copied.sort(
            key=lambda item: (
                -_effective_rate(item),
                float(item.get("cost") or 0.0),
                -int(item.get("count") or 0),
            )
        )
    return copied


def flatten_5sim_prices(
    raw_payload: Mapping[str, Any],
    *,
    product: str = FIVESIM_DEFAULT_PRODUCT,
    country: str = "",
) -> list[dict[str, Any]]:
    """兼容 5sim 两种价格响应嵌套结构并输出统一列表。

    - 带 country 与 product 时返回 ``{country: {product: {operator: {cost, count, rate, rate24}}}}``
    - 仅带 product 时返回 ``{product: {country: {operator: {cost, count, rate, rate24}}}}``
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
            raw_r24 = info.get("rate24")
            try:
                rate24 = float(raw_r24) if raw_r24 not in (None, "") else None
            except (TypeError, ValueError):
                rate24 = None
            row: dict[str, Any] = {
                "country": c_name,
                "product": p_name,
                "operator": str(op_name).strip().lower(),
                "cost": cost,
                "count": count,
                "rate": rate,
                "rate24": rate24,
            }
            row["score"] = _effective_rate(row)
            rows.append(row)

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
    """5sim v1 REST API 鉴权客户端，支持自动择优（成功率优先+冷却轮换）与手动指定模式。"""

    def __init__(
        self,
        api_key: str,
        *,
        country: str | list[str] | None = None,
        operator: str | None = None,
        product: str | None = None,
        max_price: float | str | Decimal | None = None,
        selection_mode: str | None = None,
        proxy_url: str | None = None,
        cooldown_file: Path | str | None = None,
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
        self._selection_mode = _normalize_selection_mode(
            selection_mode
            if selection_mode is not None
            else os.getenv("FIVESIM_SELECTION_MODE", FIVESIM_DEFAULT_SELECTION_MODE)
        )
        self._proxy_url = _fivesim_proxy_url() if proxy_url is None else _first_proxy(proxy_url)
        self._cooldown_file_override = Path(cooldown_file) if cooldown_file else None
        self._provider_error = provider_error
        self._no_numbers_error = no_numbers_error
        self._no_balance_error = no_balance_error
        self._price_cache_lock = threading.RLock()
        self._price_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
        self._route_lock = threading.RLock()
        # key: "country/operator" -> (fail_count, cooldown_until_wall_ts)
        self._route_cooldowns: dict[str, tuple[int, float]] = {}

    def _cooldown_path(self) -> Path | None:
        if self._cooldown_file_override is not None:
            return self._cooldown_file_override
        explicit = str(os.getenv("FIVESIM_COOLDOWN_FILE", "") or "").strip()
        if explicit:
            return Path(explicit)
        data_dir = Path(__file__).resolve().parents[1] / "data"
        if data_dir.is_dir():
            return data_dir / "fivesim-route-cooldown.json"
        return None

    @staticmethod
    def _route_key(country: str, operator: str) -> str:
        return f"{_normalize_country_slug(country) or 'any'}/{_normalize_operator(operator)}"

    def _load_route_cooldowns(self) -> dict[str, tuple[int, float]]:
        now = time.time()
        merged: dict[str, tuple[int, float]] = {}
        path = self._cooldown_path()
        if path is not None and path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key, entry in loaded.items():
                        if not isinstance(entry, Mapping):
                            continue
                        until = float(entry.get("until") or 0.0)
                        fails = int(entry.get("fails") or 0)
                        if until > now and fails > 0:
                            merged[str(key)] = (fails, until)
            except Exception:
                pass
        with self._route_lock:
            for key, (fails, until) in list(self._route_cooldowns.items()):
                if until <= now:
                    self._route_cooldowns.pop(key, None)
                    continue
                prev = merged.get(key)
                if prev is None or until > prev[1] or fails > prev[0]:
                    merged[key] = (max(fails, prev[0] if prev else 0), max(until, prev[1] if prev else 0.0))
        return merged

    def record_route_outcome(
        self,
        country: str,
        operator: str,
        *,
        ok: bool,
        cooldown_seconds: float = _ROUTE_FAIL_COOLDOWN_SECONDS,
    ) -> None:
        """记录某个 (国家, 运营商) 号段的使用结果，失败时自动降权冷却。"""

        key = self._route_key(country, operator)
        now = time.time()
        with self._route_lock:
            if ok:
                self._route_cooldowns.pop(key, None)
            else:
                prev_fails, _ = self._route_cooldowns.get(key, (0, 0.0))
                new_fails = prev_fails + 1
                duration = min(1800.0, float(cooldown_seconds) * min(new_fails, 4))
                self._route_cooldowns[key] = (new_fails, now + duration)

        path = self._cooldown_path()
        if path is None:
            return
        try:
            data: dict[str, Any] = {}
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            # 清理过期记录
            data = {
                k: v
                for k, v in data.items()
                if isinstance(v, Mapping) and float(v.get("until") or 0.0) > now
            }
            if ok:
                data.pop(key, None)
            else:
                prev = data.get(key) if isinstance(data.get(key), Mapping) else {}
                new_fails = int(prev.get("fails") or 0) + 1
                duration = min(1800.0, float(cooldown_seconds) * min(new_fails, 4))
                data[key] = {
                    "fails": new_fails,
                    "until": now + duration,
                    "updated_at": now,
                }
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass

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

    def _select_auto_candidates(
        self,
        http: Any,
        *,
        country: str,
        operator: str,
        product: str,
        max_price: Decimal | None,
    ) -> list[tuple[str, str, float]]:
        rows = self.get_prices(http, country=country, product=product, use_cache=True)
        cooldowns = self._load_route_cooldowns()
        now = time.time()
        matched: list[dict[str, Any]] = []
        for row in rows:
            if int(row.get("count") or 0) <= 0:
                continue
            if operator != "any" and str(row.get("operator") or "") != operator:
                continue
            if max_price is not None:
                try:
                    cost_dec = Decimal(str(row.get("cost")))
                except InvalidOperation:
                    continue
                if cost_dec > max_price:
                    continue
            matched.append(row)

        def _rank(item: Mapping[str, Any]) -> tuple[int, int, float, float, int]:
            key = self._route_key(str(item.get("country") or ""), str(item.get("operator") or ""))
            fails, until = cooldowns.get(key, (0, 0.0))
            is_cooling = 1 if until > now else 0
            eff_rate = _effective_rate(item)
            return (
                is_cooling,
                fails,
                -eff_rate,
                float(item.get("cost") or 0.0),
                -int(item.get("count") or 0),
            )

        matched.sort(key=_rank)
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

    def _buy_manual(
        self,
        http: Any,
        *,
        countries: list[str],
        operator: str,
        product: str,
    ) -> tuple[str, str, str, str, str]:
        """手动指定模式：严格按用户配置的国家与运营商下单，不做自动跨运营商替换。"""

        last_no_numbers: Exception | None = None
        for target_country in countries:
            if self._max_price is not None and target_country != "any" and operator != "any":
                try:
                    rows = self.get_prices(http, country=target_country, product=product, use_cache=True)
                    matched = [
                        row
                        for row in rows
                        if str(row.get("operator") or "") == operator
                    ]
                    if matched:
                        row = matched[0]
                        if int(row.get("count") or 0) <= 0:
                            last_no_numbers = self._no_numbers_error(
                                f"5sim 手动号段暂无库存（{target_country}/{operator}）"
                            )
                            continue
                        if Decimal(str(row.get("cost"))) > self._max_price:
                            last_no_numbers = self._no_numbers_error(
                                f"5sim 手动号段价格 {row.get('cost')} 超出上限 {self._max_price}（{target_country}/{operator}）"
                            )
                            continue
                except Exception:
                    pass

            try:
                return self._buy_once(
                    http,
                    country=target_country,
                    operator=operator,
                    product=product,
                )
            except self._no_numbers_error as exc:
                last_no_numbers = exc
                continue

        if last_no_numbers is not None:
            raise last_no_numbers
        raise self._no_numbers_error("5sim 手动指定号段暂无可用号码")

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

        if self._selection_mode == "manual":
            return self._buy_manual(
                http,
                countries=countries,
                operator=op,
                product=prod,
            )

        last_no_numbers: Exception | None = None
        for target_country in countries:
            need_catalog = self._max_price is not None or target_country == "any" or op == "any"
            if need_catalog:
                catalog_ok = False
                candidates: list[tuple[str, str, float]] = []
                try:
                    candidates = self._select_auto_candidates(
                        http,
                        country=target_country,
                        operator=op,
                        product=prod,
                        max_price=self._max_price,
                    )
                    catalog_ok = True
                except Exception:
                    catalog_ok = False

                if catalog_ok:
                    if not candidates:
                        budget_tip = f"最高价 {self._max_price} 内" if self._max_price is not None else ""
                        last_no_numbers = self._no_numbers_error(
                            f"5sim 暂无符合条件的{budget_tip}可用号码（country={target_country}）"
                        )
                        continue
                    for cand_country, cand_op, _cand_cost in candidates[:12]:
                        try:
                            return self._buy_once(
                                http,
                                country=cand_country,
                                operator=cand_op,
                                product=prod,
                            )
                        except self._no_numbers_error as exc:
                            self.record_route_outcome(
                                cand_country,
                                cand_op,
                                ok=False,
                                cooldown_seconds=_ROUTE_OOS_COOLDOWN_SECONDS,
                            )
                            last_no_numbers = exc
                            continue
                    continue
                if self._max_price is not None:
                    last_no_numbers = self._no_numbers_error(
                        f"5sim 价格接口不可用，已阻止在未校验最高价 {self._max_price} 的情况下购号"
                    )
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
        self._lock = threading.RLock()
        self._activation_routes: dict[str, tuple[str, str]] = {}

    def _remember_route(self, activation_id: Any, country: str, operator: str) -> None:
        key = str(activation_id or "").strip()
        if key:
            with self._lock:
                self._activation_routes[key] = (country, operator)

    def _pop_route(self, activation_id: Any) -> tuple[str, str] | None:
        key = str(activation_id or "").strip()
        if not key:
            return None
        with self._lock:
            return self._activation_routes.pop(key, None)

    def request_dispatch(self, http: Any, params: Mapping[str, Any]) -> str:
        action = str(params.get("action") or "").strip()
        if action in {"getStatus", "getStatusV2"}:
            return self.adapter.check_order(http, params.get("id"))
        if action == "setStatus":
            status = str(params.get("status") or "").strip()
            if status == "8":
                route = self._pop_route(params.get("id"))
                if route is not None:
                    self.adapter.record_route_outcome(route[0], route[1], ok=False)
                self.adapter.cancel_order(http, params.get("id"))
                return "ACCESS_CANCEL"
            if status == "6":
                route = self._pop_route(params.get("id"))
                if route is not None:
                    self.adapter.record_route_outcome(route[0], route[1], ok=True)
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
            self._remember_route(activation_id, used_country, used_operator)
            acquired = getattr(self.module, "_ACQUIRED_AT", None)
            if isinstance(acquired, dict):
                acquired[activation_id] = time.time()
            logger = getattr(self.module, "logger", None)
            if logger is not None:
                logger.info(
                    "[SMS:5sim] acquired country=%s price=%s action=buy-activation activation_id=%s operator=%s mode=%s",
                    used_country,
                    price,
                    activation_id,
                    used_operator,
                    self.adapter._selection_mode,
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
        route = self._pop_route(activation_id)
        if route is not None:
            self.adapter.record_route_outcome(route[0], route[1], ok=True)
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
        route = self._pop_route(activation_id)
        if route is not None:
            # 立刻同步降权冷却，确保紧接着的换号重试立即切换到下一个高成功率号段
            self.adapter.record_route_outcome(route[0], route[1], ok=False)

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
            "[SMS:5sim] API transport=%s mode=%s country=%s operator=%s product=%s max_price=%s",
            "proxy" if adapter._proxy_url else "direct",
            adapter._selection_mode,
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
    "FIVESIM_DEFAULT_SELECTION_MODE",
    "FiveSimNoBalanceError",
    "FiveSimNoNumbersError",
    "FiveSimSmsAdapter",
    "FiveSimSmsError",
    "FiveSimSmsPatch",
    "flatten_5sim_prices",
    "install_5sim_sms_patch",
    "sort_5sim_offers",
]
