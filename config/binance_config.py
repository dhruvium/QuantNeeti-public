"""Environment-driven Binance market-data configuration (read lazily at call time)."""

import os


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "")
    return value.strip() or default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def rest_primary() -> str:
    return _env("BINANCE_REST_PRIMARY", "")


def rest_fallback() -> str:
    return _env("BINANCE_REST_FALLBACK", "")


def ws_primary() -> str:
    return _env("BINANCE_WS_PRIMARY", "")


def ws_fallback() -> str:
    return _env("BINANCE_WS_FALLBACK", "")


def crypto_enabled() -> bool:
    return os.environ.get("BINANCE_CRYPTO_ENABLED", "0").strip().lower() not in ("0", "false", "no")


def fallback_sticky_seconds() -> int:
    return _env_int("BINANCE_FALLBACK_STICKY_SECONDS", 3600)


def http_timeout() -> int:
    return _env_int("BINANCE_HTTP_TIMEOUT", 10)


def max_retries() -> int:
    return _env_int("BINANCE_MAX_RETRIES", 3)


def klines_max_bars() -> int:
    return _env_int("BINANCE_KLINES_MAX_BARS", 5000)


def klines_max_pages() -> int:
    return _env_int("BINANCE_KLINES_MAX_PAGES", 10)


def weight_budget_per_min() -> int:
    return _env_int("BINANCE_WEIGHT_BUDGET_PER_MIN", 1800)


def exchangeinfo_ttl() -> int:
    return _env_int("BINANCE_EXCHANGEINFO_TTL", 86400)


def exchangeinfo_path() -> str:
    # Relative to the repo root (the directory containing config/), matching
    # how data/cache.py resolves its artifact directory.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return _env("BINANCE_EXCHANGEINFO_PATH", os.path.join(root, "cache", "binance_exchangeinfo.json"))


def klines_cache_min_age() -> int:
    # 0 = auto (staleness threshold = 2 x interval seconds).
    return _env_int("BINANCE_KLINES_CACHE_MIN_AGE", 0)
