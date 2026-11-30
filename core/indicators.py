"""
Pluggable indicator library for the Quant Neeti backtesting platform.

Provides 50+ technical indicators organized by category, each implemented
as a subclass of BaseIndicator with a unified compute() interface.
"""

from __future__ import annotations

import abc
import math
from typing import Any, Dict, List, Type

import numpy as np
import pandas as pd


# Base classes & registry

class BaseIndicator(abc.ABC):
    """Abstract base for every indicator in the library."""

    @abc.abstractmethod
    def name(self) -> str:
        ...

    @abc.abstractmethod
    def category(self) -> str:
        ...

    @abc.abstractmethod
    def compute(self, df: pd.DataFrame, **params: Any) -> pd.Series | pd.DataFrame:
        """Compute the indicator on *df* (columns: open, high, low, close, volume).

        Returns a Series for single-valued outputs or a DataFrame for
        multi-valued outputs (e.g. Bollinger Bands → upper/middle/lower).
        """
        ...

    # helpers
    @staticmethod
    def _src(df: pd.DataFrame, source: str = "close") -> pd.Series:
        return df[source]


class IndicatorRegistry:
    """Auto-discovers and indexes all BaseIndicator subclasses."""

    _registry: Dict[str, BaseIndicator] = {}

    @classmethod
    def register(cls, indicator_cls: Type[BaseIndicator]) -> Type[BaseIndicator]:
        instance = indicator_cls()
        cls._registry[instance.name().upper()] = instance
        return indicator_cls

    @classmethod
    def get(cls, name: str) -> BaseIndicator | None:
        return cls._registry.get(name.upper())

    @classmethod
    def list_all(cls) -> List[str]:
        return sorted(cls._registry.keys())

    @classmethod
    def list_by_category(cls) -> Dict[str, List[str]]:
        cats: Dict[str, List[str]] = {}
        for n, ind in cls._registry.items():
            cats.setdefault(ind.category(), []).append(n)
        return {k: sorted(v) for k, v in cats.items()}


def _reg(cls: Type[BaseIndicator]) -> Type[BaseIndicator]:
    return IndicatorRegistry.register(cls)


# Helper utilities

def _ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()

def _sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period).mean()

def _rma(series: pd.Series, period: int) -> pd.Series:
    """Smoothed/Running Moving Average (Wilder's smoothing)."""
    return series.ewm(alpha=1 / period, adjust=False).mean()

def _wma(series: pd.Series, period: int) -> pd.Series:
    weights = np.arange(1, period + 1, dtype=float)
    return series.rolling(period).apply(lambda x: np.dot(x, weights) / weights.sum(), raw=True)

def _true_range(df: pd.DataFrame) -> pd.Series:
    high, low = df["high"], df["low"]
    prev_close = df["close"].shift(1)
    return pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)


# TREND INDICATORS (18)

@_reg
class SMA(BaseIndicator):
    """Simple Moving Average."""
    def name(self): return "SMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        return _sma(self._src(df, source), period)

@_reg
class EMA(BaseIndicator):
    """Exponential Moving Average."""
    def name(self): return "EMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        return _ema(self._src(df, source), period)

@_reg
class WMA(BaseIndicator):
    """Weighted Moving Average."""
    def name(self): return "WMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        return _wma(self._src(df, source), period)

@_reg
class SMMA_RMA(BaseIndicator):
    """Smoothed Moving Average (Wilder's RMA)."""
    def name(self): return "SMMA_RMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        return _rma(self._src(df, source), period)

@_reg
class HullMA(BaseIndicator):
    """Hull Moving Average — fast & smooth."""
    def name(self): return "HULLMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        src = self._src(df, source)
        half = int(period / 2)
        sqrt_p = int(math.sqrt(period))
        diff = 2 * _wma(src, half) - _wma(src, period)
        return _wma(diff, sqrt_p)

@_reg
class VWMA(BaseIndicator):
    """Volume-Weighted Moving Average."""
    def name(self): return "VWMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        src = self._src(df, source)
        return (src * df["volume"]).rolling(period).sum() / df["volume"].rolling(period).sum()

@_reg
class MACD(BaseIndicator):
    """MACD line, signal, and histogram."""
    def name(self): return "MACD"
    def category(self): return "Trend"
    def compute(self, df, *, fast=12, slow=26, signal=9, source="close", **kw):
        src = self._src(df, source)
        macd_line = _ema(src, fast) - _ema(src, slow)
        sig = _ema(macd_line, signal)
        return pd.DataFrame({"macd": macd_line, "signal": sig, "histogram": macd_line - sig})

@_reg
class ADX(BaseIndicator):
    """Average Directional Index (with +DI / -DI)."""
    def name(self): return "ADX"
    def category(self): return "Trend"
    def compute(self, df, *, period=14, **kw):
        high, low, _close = df["high"], df["low"], df["close"]
        up_move = high.diff()
        down_move = -low.diff()
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
        tr = _true_range(df)
        atr = _rma(tr, period)
        plus_di = 100 * _rma(pd.Series(plus_dm, index=df.index), period) / atr
        minus_di = 100 * _rma(pd.Series(minus_dm, index=df.index), period) / atr
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
        adx = _rma(dx, period)
        return pd.DataFrame({"adx": adx, "plus_di": plus_di, "minus_di": minus_di})

@_reg
class ParabolicSAR(BaseIndicator):
    """Parabolic Stop and Reverse."""
    def name(self): return "PARABOLICSAR"
    def category(self): return "Trend"
    def compute(self, df, *, af_start=0.02, af_step=0.02, af_max=0.20, **kw):
        high, low = df["high"].values, df["low"].values
        n = len(df)
        sar = np.empty(n)
        af = af_start
        trend = 1  # 1 = up, -1 = down
        ep = high[0]
        sar[0] = low[0]
        for i in range(1, n):
            sar[i] = sar[i - 1] + af * (ep - sar[i - 1])
            if trend == 1:
                if low[i] < sar[i]:
                    trend = -1
                    sar[i] = ep
                    ep = low[i]
                    af = af_start
                else:
                    if high[i] > ep:
                        ep = high[i]
                        af = min(af + af_step, af_max)
                    sar[i] = min(sar[i], low[i - 1])
                    if i >= 2:
                        sar[i] = min(sar[i], low[i - 2])
            else:
                if high[i] > sar[i]:
                    trend = 1
                    sar[i] = ep
                    ep = high[i]
                    af = af_start
                else:
                    if low[i] < ep:
                        ep = low[i]
                        af = min(af + af_step, af_max)
                    sar[i] = max(sar[i], high[i - 1])
                    if i >= 2:
                        sar[i] = max(sar[i], high[i - 2])
        return pd.Series(sar, index=df.index, name="psar")

@_reg
class IchimokuCloud(BaseIndicator):
    """Ichimoku Kinko Hyo — 5 component lines."""
    def name(self): return "ICHIMOKU"
    def category(self): return "Trend"
    def compute(self, df, *, tenkan=9, kijun=26, senkou_b_period=52, displacement=26, **kw):
        high, low = df["high"], df["low"]
        tenkan_sen = (high.rolling(tenkan).max() + low.rolling(tenkan).min()) / 2
        kijun_sen = (high.rolling(kijun).max() + low.rolling(kijun).min()) / 2
        senkou_a = ((tenkan_sen + kijun_sen) / 2).shift(displacement)
        senkou_b = ((high.rolling(senkou_b_period).max() + low.rolling(senkou_b_period).min()) / 2).shift(displacement)
        chikou = df["close"].shift(-displacement)
        return pd.DataFrame({
            "tenkan_sen": tenkan_sen, "kijun_sen": kijun_sen,
            "senkou_a": senkou_a, "senkou_b": senkou_b, "chikou": chikou
        })

@_reg
class Supertrend(BaseIndicator):
    """Supertrend based on ATR."""
    def name(self): return "SUPERTREND"
    def category(self): return "Trend"
    def compute(self, df, *, period=10, multiplier=3.0, **kw):
        hl2 = (df["high"] + df["low"]) / 2
        atr = _rma(_true_range(df), period)
        upper = hl2 + multiplier * atr
        lower = hl2 - multiplier * atr
        close = df["close"]
        st = pd.Series(np.nan, index=df.index)
        direction = pd.Series(1, index=df.index)
        for i in range(1, len(df)):
            if close.iloc[i] > upper.iloc[i - 1]:
                direction.iloc[i] = 1
            elif close.iloc[i] < lower.iloc[i - 1]:
                direction.iloc[i] = -1
            else:
                direction.iloc[i] = direction.iloc[i - 1]
                if direction.iloc[i] == 1 and lower.iloc[i] < lower.iloc[i - 1]:
                    lower.iloc[i] = lower.iloc[i - 1]
                if direction.iloc[i] == -1 and upper.iloc[i] > upper.iloc[i - 1]:
                    upper.iloc[i] = upper.iloc[i - 1]
            st.iloc[i] = lower.iloc[i] if direction.iloc[i] == 1 else upper.iloc[i]
        return pd.DataFrame({"supertrend": st, "direction": direction})

@_reg
class Aroon(BaseIndicator):
    """Aroon Up and Down."""
    def name(self): return "AROON"
    def category(self): return "Trend"
    def compute(self, df, *, period=25, **kw):
        high, low = df["high"], df["low"]
        aroon_up = high.rolling(period + 1).apply(lambda x: x.argmax() / period * 100, raw=True)
        aroon_down = low.rolling(period + 1).apply(lambda x: x.argmin() / period * 100, raw=True)
        return pd.DataFrame({"aroon_up": aroon_up, "aroon_down": aroon_down})

@_reg
class DEMA(BaseIndicator):
    """Double Exponential Moving Average."""
    def name(self): return "DEMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        src = self._src(df, source)
        e1 = _ema(src, period)
        return 2 * e1 - _ema(e1, period)

@_reg
class TEMA(BaseIndicator):
    """Triple Exponential Moving Average."""
    def name(self): return "TEMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        src = self._src(df, source)
        e1 = _ema(src, period)
        e2 = _ema(e1, period)
        e3 = _ema(e2, period)
        return 3 * e1 - 3 * e2 + e3

@_reg
class TRIX(BaseIndicator):
    """Triple-smoothed EMA rate of change."""
    def name(self): return "TRIX"
    def category(self): return "Trend"
    def compute(self, df, *, period=15, source="close", **kw):
        e3 = _ema(_ema(_ema(self._src(df, source), period), period), period)
        return e3.pct_change() * 100

@_reg
class KAMA(BaseIndicator):
    """Kaufman Adaptive Moving Average."""
    def name(self): return "KAMA"
    def category(self): return "Trend"
    def compute(self, df, *, period=10, fast=2, slow=30, source="close", **kw):
        src = self._src(df, source).values
        n = len(src)
        kama = np.full(n, np.nan)
        if n <= period:
            return pd.Series(kama, index=df.index)
        kama[period - 1] = src[period - 1]
        fast_sc = 2.0 / (fast + 1)
        slow_sc = 2.0 / (slow + 1)
        for i in range(period, n):
            direction = abs(src[i] - src[i - period])
            volatility = sum(abs(src[j] - src[j - 1]) for j in range(i - period + 1, i + 1))
            if volatility == 0:
                er = 0
            else:
                er = direction / volatility
            sc = (er * (fast_sc - slow_sc) + slow_sc) ** 2
            kama[i] = kama[i - 1] + sc * (src[i] - kama[i - 1])
        return pd.Series(kama, index=df.index, name="kama")

@_reg
class VortexIndicator(BaseIndicator):
    """Vortex Indicator (+VI / -VI)."""
    def name(self): return "VORTEX"
    def category(self): return "Trend"
    def compute(self, df, *, period=14, **kw):
        high, low = df["high"], df["low"]
        tr = _true_range(df)
        vm_plus = (high - low.shift(1)).abs()
        vm_minus = (low - high.shift(1)).abs()
        vi_plus = vm_plus.rolling(period).sum() / tr.rolling(period).sum()
        vi_minus = vm_minus.rolling(period).sum() / tr.rolling(period).sum()
        return pd.DataFrame({"vi_plus": vi_plus, "vi_minus": vi_minus})

@_reg
class LinearRegressionSlope(BaseIndicator):
    """Slope of linear regression line."""
    def name(self): return "LINREGSLOPE"
    def category(self): return "Trend"
    def compute(self, df, *, period=20, source="close", **kw):
        src = self._src(df, source)
        def _slope(vals):
            x = np.arange(len(vals))
            return np.polyfit(x, vals, 1)[0]
        return src.rolling(period).apply(_slope, raw=True)


# MOMENTUM INDICATORS (12)

@_reg
class RSI(BaseIndicator):
    """Relative Strength Index."""
    def name(self): return "RSI"
    def category(self): return "Momentum"
    def compute(self, df, *, period=14, source="close", **kw):
        delta = self._src(df, source).diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = _rma(gain, period)
        avg_loss = _rma(loss, period)
        rs = avg_gain / avg_loss.replace(0, np.nan)
        return 100 - 100 / (1 + rs)

@_reg
class StochasticOscillator(BaseIndicator):
    """Stochastic %K and %D."""
    def name(self): return "STOCHASTIC"
    def category(self): return "Momentum"
    def compute(self, df, *, k_period=14, d_period=3, **kw):
        low_min = df["low"].rolling(k_period).min()
        high_max = df["high"].rolling(k_period).max()
        k = 100 * (df["close"] - low_min) / (high_max - low_min).replace(0, np.nan)
        d = _sma(k, d_period)
        return pd.DataFrame({"k": k, "d": d})

@_reg
class StochasticRSI(BaseIndicator):
    """Stochastic RSI — RSI fed into Stochastic formula."""
    def name(self): return "STOCHRSI"
    def category(self): return "Momentum"
    def compute(self, df, *, rsi_period=14, stoch_period=14, k_smooth=3, d_smooth=3, source="close", **kw):
        rsi = IndicatorRegistry.get("RSI").compute(df, period=rsi_period, source=source)
        low_rsi = rsi.rolling(stoch_period).min()
        high_rsi = rsi.rolling(stoch_period).max()
        stoch_rsi = (rsi - low_rsi) / (high_rsi - low_rsi).replace(0, np.nan)
        k = _sma(stoch_rsi, k_smooth)
        d = _sma(k, d_smooth)
        return pd.DataFrame({"k": k, "d": d})

@_reg
class CCI(BaseIndicator):
    """Commodity Channel Index."""
    def name(self): return "CCI"
    def category(self): return "Momentum"
    def compute(self, df, *, period=20, **kw):
        tp = (df["high"] + df["low"] + df["close"]) / 3
        sma_tp = _sma(tp, period)
        mad = tp.rolling(period).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
        return (tp - sma_tp) / (0.015 * mad).replace(0, np.nan)

@_reg
class WilliamsR(BaseIndicator):
    """Williams %R."""
    def name(self): return "WILLIAMSR"
    def category(self): return "Momentum"
    def compute(self, df, *, period=14, **kw):
        hh = df["high"].rolling(period).max()
        ll = df["low"].rolling(period).min()
        return -100 * (hh - df["close"]) / (hh - ll).replace(0, np.nan)

@_reg
class ROC(BaseIndicator):
    """Rate of Change."""
    def name(self): return "ROC"
    def category(self): return "Momentum"
    def compute(self, df, *, period=12, source="close", **kw):
        src = self._src(df, source)
        return (src / src.shift(period) - 1) * 100

@_reg
class MomentumIndicator(BaseIndicator):
    """Price momentum (difference)."""
    def name(self): return "MOMENTUM"
    def category(self): return "Momentum"
    def compute(self, df, *, period=10, source="close", **kw):
        src = self._src(df, source)
        return src - src.shift(period)

@_reg
class AwesomeOscillator(BaseIndicator):
    """Awesome Oscillator (5-period SMA minus 34-period SMA of midpoint)."""
    def name(self): return "AO"
    def category(self): return "Momentum"
    def compute(self, df, *, fast=5, slow=34, **kw):
        mid = (df["high"] + df["low"]) / 2
        return _sma(mid, fast) - _sma(mid, slow)

@_reg
class TSI(BaseIndicator):
    """True Strength Index."""
    def name(self): return "TSI"
    def category(self): return "Momentum"
    def compute(self, df, *, long=25, short=13, signal=7, source="close", **kw):
        delta = self._src(df, source).diff()
        double_smooth = _ema(_ema(delta, long), short)
        double_smooth_abs = _ema(_ema(delta.abs(), long), short)
        tsi = 100 * double_smooth / double_smooth_abs.replace(0, np.nan)
        sig = _ema(tsi, signal)
        return pd.DataFrame({"tsi": tsi, "signal": sig})

@_reg
class UltimateOscillator(BaseIndicator):
    """Ultimate Oscillator (3-period weighted)."""
    def name(self): return "ULTOSC"
    def category(self): return "Momentum"
    def compute(self, df, *, p1=7, p2=14, p3=28, **kw):
        close, high, low = df["close"], df["high"], df["low"]
        prev_close = close.shift(1)
        bp = close - pd.concat([low, prev_close], axis=1).min(axis=1)
        tr = pd.concat([high, prev_close], axis=1).max(axis=1) - pd.concat([low, prev_close], axis=1).min(axis=1)
        avg1 = bp.rolling(p1).sum() / tr.rolling(p1).sum()
        avg2 = bp.rolling(p2).sum() / tr.rolling(p2).sum()
        avg3 = bp.rolling(p3).sum() / tr.rolling(p3).sum()
        return 100 * (4 * avg1 + 2 * avg2 + avg3) / 7

@_reg
class FisherTransform(BaseIndicator):
    """Ehlers Fisher Transform."""
    def name(self): return "FISHER"
    def category(self): return "Momentum"
    def compute(self, df, *, period=9, **kw):
        hl2 = (df["high"] + df["low"]) / 2
        low_min = hl2.rolling(period).min()
        high_max = hl2.rolling(period).max()
        raw = 2 * ((hl2 - low_min) / (high_max - low_min).replace(0, np.nan)) - 1
        raw = raw.clip(-0.999, 0.999)
        val = 0.5 * np.log((1 + raw) / (1 - raw))
        return val

@_reg
class RVI(BaseIndicator):
    """Relative Vigor Index."""
    def name(self): return "RVI"
    def category(self): return "Momentum"
    def compute(self, df, *, period=10, **kw):
        o, h, lo, c = df["open"], df["high"], df["low"], df["close"]
        num = ((c - o) + 2 * (c.shift(1) - o.shift(1)) + 2 * (c.shift(2) - o.shift(2)) + (c.shift(3) - o.shift(3))) / 6
        den = ((h - lo) + 2 * (h.shift(1) - lo.shift(1)) + 2 * (h.shift(2) - lo.shift(2)) + (h.shift(3) - lo.shift(3))) / 6
        rvi = _sma(num, period) / _sma(den, period).replace(0, np.nan)
        sig = (rvi + 2 * rvi.shift(1) + 2 * rvi.shift(2) + rvi.shift(3)) / 6
        return pd.DataFrame({"rvi": rvi, "signal": sig})


# VOLATILITY INDICATORS (8)

@_reg
class BollingerBands(BaseIndicator):
    """Bollinger Bands — upper, middle, lower."""
    def name(self): return "BBANDS"
    def category(self): return "Volatility"
    def compute(self, df, *, period=20, std_dev=2.0, source="close", **kw):
        src = self._src(df, source)
        mid = _sma(src, period)
        sd = src.rolling(period).std()
        return pd.DataFrame({
            "upper": mid + std_dev * sd,
            "middle": mid,
            "lower": mid - std_dev * sd,
            "width": (2 * std_dev * sd) / mid.replace(0, np.nan)
        })

@_reg
class ATR(BaseIndicator):
    """Average True Range."""
    def name(self): return "ATR"
    def category(self): return "Volatility"
    def compute(self, df, *, period=14, **kw):
        return _rma(_true_range(df), period)

@_reg
class KeltnerChannels(BaseIndicator):
    """Keltner Channels — EMA ± ATR multiplier."""
    def name(self): return "KELTNER"
    def category(self): return "Volatility"
    def compute(self, df, *, period=20, atr_period=10, multiplier=1.5, source="close", **kw):
        mid = _ema(self._src(df, source), period)
        atr = _rma(_true_range(df), atr_period)
        return pd.DataFrame({"upper": mid + multiplier * atr, "middle": mid, "lower": mid - multiplier * atr})

@_reg
class DonchianChannels(BaseIndicator):
    """Donchian Channels — highest high / lowest low."""
    def name(self): return "DONCHIAN"
    def category(self): return "Volatility"
    def compute(self, df, *, period=20, **kw):
        upper = df["high"].rolling(period).max()
        lower = df["low"].rolling(period).min()
        return pd.DataFrame({"upper": upper, "middle": (upper + lower) / 2, "lower": lower})

@_reg
class StandardDeviation(BaseIndicator):
    """Rolling standard deviation."""
    def name(self): return "STDDEV"
    def category(self): return "Volatility"
    def compute(self, df, *, period=20, source="close", **kw):
        return self._src(df, source).rolling(period).std()

@_reg
class HistoricalVolatility(BaseIndicator):
    """Annualized historical volatility of log returns."""
    def name(self): return "HISTVOL"
    def category(self): return "Volatility"
    def compute(self, df, *, period=20, source="close", ann_factor=252, **kw):
        log_ret = np.log(self._src(df, source) / self._src(df, source).shift(1))
        return log_ret.rolling(period).std() * np.sqrt(ann_factor) * 100

@_reg
class ChaikinVolatility(BaseIndicator):
    """Chaikin Volatility — ROC of EMA(H-L)."""
    def name(self): return "CHAIKINVOL"
    def category(self): return "Volatility"
    def compute(self, df, *, ema_period=10, roc_period=10, **kw):
        hl = df["high"] - df["low"]
        ema_hl = _ema(hl, ema_period)
        return (ema_hl / ema_hl.shift(roc_period) - 1) * 100

@_reg
class BollingerBandWidth(BaseIndicator):
    """Bollinger Band Width (standalone convenience)."""
    def name(self): return "BBWIDTH"
    def category(self): return "Volatility"
    def compute(self, df, *, period=20, std_dev=2.0, source="close", **kw):
        bb = IndicatorRegistry.get("BBANDS").compute(df, period=period, std_dev=std_dev, source=source)
        return bb["width"]


# VOLUME INDICATORS (10)

@_reg
class OBV(BaseIndicator):
    """On-Balance Volume."""
    def name(self): return "OBV"
    def category(self): return "Volume"
    def compute(self, df, **kw):
        sign = np.sign(df["close"].diff())
        return (sign * df["volume"]).cumsum()

@_reg
class VWAP(BaseIndicator):
    """Volume Weighted Average Price (cumulative intraday or rolling)."""
    def name(self): return "VWAP"
    def category(self): return "Volume"
    def compute(self, df, *, period=None, **kw):
        tp = (df["high"] + df["low"] + df["close"]) / 3
        if period:
            return (tp * df["volume"]).rolling(period).sum() / df["volume"].rolling(period).sum()
        cum_vol = df["volume"].cumsum()
        return (tp * df["volume"]).cumsum() / cum_vol.replace(0, np.nan)

@_reg
class AccumulationDistribution(BaseIndicator):
    """Accumulation/Distribution Line."""
    def name(self): return "AD"
    def category(self): return "Volume"
    def compute(self, df, **kw):
        clv = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / (df["high"] - df["low"]).replace(0, np.nan)
        return (clv.fillna(0) * df["volume"]).cumsum()

@_reg
class ChaikinMoneyFlow(BaseIndicator):
    """Chaikin Money Flow."""
    def name(self): return "CMF"
    def category(self): return "Volume"
    def compute(self, df, *, period=20, **kw):
        clv = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / (df["high"] - df["low"]).replace(0, np.nan)
        mf_vol = clv.fillna(0) * df["volume"]
        return mf_vol.rolling(period).sum() / df["volume"].rolling(period).sum()

@_reg
class MoneyFlowIndex(BaseIndicator):
    """Money Flow Index — volume-weighted RSI."""
    def name(self): return "MFI"
    def category(self): return "Volume"
    def compute(self, df, *, period=14, **kw):
        tp = (df["high"] + df["low"] + df["close"]) / 3
        rmf = tp * df["volume"]
        delta = tp.diff()
        pos_flow = pd.Series(np.where(delta > 0, rmf, 0), index=df.index)
        neg_flow = pd.Series(np.where(delta < 0, rmf, 0), index=df.index)
        pos_sum = pos_flow.rolling(period).sum()
        neg_sum = neg_flow.rolling(period).sum()
        return 100 - 100 / (1 + pos_sum / neg_sum.replace(0, np.nan))

@_reg
class VolumeOscillator(BaseIndicator):
    """Volume Oscillator — fast EMA vs slow EMA of volume."""
    def name(self): return "VOLOSC"
    def category(self): return "Volume"
    def compute(self, df, *, fast=5, slow=20, **kw):
        fast_ema = _ema(df["volume"], fast)
        slow_ema = _ema(df["volume"], slow)
        return (fast_ema - slow_ema) / slow_ema.replace(0, np.nan) * 100

@_reg
class EaseOfMovement(BaseIndicator):
    """Ease of Movement."""
    def name(self): return "EMV"
    def category(self): return "Volume"
    def compute(self, df, *, period=14, **kw):
        dm = ((df["high"] + df["low"]) / 2) - ((df["high"].shift(1) + df["low"].shift(1)) / 2)
        br = df["volume"] / (df["high"] - df["low"]).replace(0, np.nan) / 1e6
        emv = dm / br.replace(0, np.nan)
        return _sma(emv, period)

@_reg
class ForceIndex(BaseIndicator):
    """Force Index — price change × volume."""
    def name(self): return "FORCE"
    def category(self): return "Volume"
    def compute(self, df, *, period=13, **kw):
        fi = df["close"].diff() * df["volume"]
        return _ema(fi, period)

@_reg
class KlingerOscillator(BaseIndicator):
    """Klinger Volume Oscillator."""
    def name(self): return "KLINGER"
    def category(self): return "Volume"
    def compute(self, df, *, fast=34, slow=55, signal=13, **kw):
        hlc = df["high"] + df["low"] + df["close"]
        trend = pd.Series(np.where(hlc > hlc.shift(1), 1, -1), index=df.index, dtype=float)
        dm_val = df["high"] - df["low"]
        vf = df["volume"] * trend * (2 * (dm_val / dm_val.rolling(2).mean().replace(0, np.nan)) - 1).abs()
        kvo = _ema(vf, fast) - _ema(vf, slow)
        sig = _ema(kvo, signal)
        return pd.DataFrame({"klinger": kvo, "signal": sig})

@_reg
class VolumeProfile(BaseIndicator):
    """Volume Profile — volume distribution by price level."""
    def name(self): return "VOLPROFILE"
    def category(self): return "Volume"
    def compute(self, df, *, bins=20, **kw):
        prices = df["close"]
        price_range = np.linspace(prices.min(), prices.max(), bins + 1)
        vol_at_price = np.zeros(bins)
        for i in range(bins):
            mask = (prices >= price_range[i]) & (prices < price_range[i + 1])
            vol_at_price[i] = df.loc[mask, "volume"].sum()
        poc_idx = vol_at_price.argmax()
        poc_price = (price_range[poc_idx] + price_range[poc_idx + 1]) / 2
        return pd.Series(poc_price, index=df.index[-1:], name="poc").reindex(df.index, method="ffill")


# SUPPORT/RESISTANCE & PRICE ACTION (6)

@_reg
class PivotPoints(BaseIndicator):
    """Pivot Points (standard, fibonacci, camarilla, woodie)."""
    def name(self): return "PIVOTS"
    def category(self): return "Support/Resistance"
    def compute(self, df, *, method="standard", **kw):
        h, lo, c = df["high"].shift(1), df["low"].shift(1), df["close"].shift(1)
        pivot = (h + lo + c) / 3
        if method == "fibonacci":
            r1 = pivot + 0.382 * (h - lo)
            r2 = pivot + 0.618 * (h - lo)
            r3 = pivot + (h - lo)
            s1 = pivot - 0.382 * (h - lo)
            s2 = pivot - 0.618 * (h - lo)
            s3 = pivot - (h - lo)
        elif method == "camarilla":
            r1 = c + (h - lo) * 1.1 / 12
            r2 = c + (h - lo) * 1.1 / 6
            r3 = c + (h - lo) * 1.1 / 4
            s1 = c - (h - lo) * 1.1 / 12
            s2 = c - (h - lo) * 1.1 / 6
            s3 = c - (h - lo) * 1.1 / 4
        elif method == "woodie":
            pivot = (h + lo + 2 * c) / 4
            r1 = 2 * pivot - lo
            r2 = pivot + (h - lo)
            r3 = r1 + (h - lo)
            s1 = 2 * pivot - h
            s2 = pivot - (h - lo)
            s3 = s1 - (h - lo)
        else:  # standard
            r1 = 2 * pivot - lo
            r2 = pivot + (h - lo)
            r3 = h + 2 * (pivot - lo)
            s1 = 2 * pivot - h
            s2 = pivot - (h - lo)
            s3 = lo - 2 * (h - pivot)
        return pd.DataFrame({"pivot": pivot, "r1": r1, "r2": r2, "r3": r3, "s1": s1, "s2": s2, "s3": s3})

@_reg
class FibonacciRetracement(BaseIndicator):
    """Fibonacci Retracement/Extension levels from rolling high/low."""
    def name(self): return "FIBRETRACEMENT"
    def category(self): return "Support/Resistance"
    def compute(self, df, *, period=100, **kw):
        high = df["high"].rolling(period).max()
        low = df["low"].rolling(period).min()
        diff = high - low
        levels = {}
        for pct in [0, 23.6, 38.2, 50, 61.8, 78.6, 100]:
            levels[f"fib_{pct}"] = high - diff * (pct / 100)
        return pd.DataFrame(levels)

@_reg
class ZigZag(BaseIndicator):
    """ZigZag indicator (identifies significant swings)."""
    def name(self): return "ZIGZAG"
    def category(self): return "Support/Resistance"
    def compute(self, df, *, pct_threshold=5.0, **kw):
        close = df["close"].values
        n = len(close)
        zz = np.full(n, np.nan)
        last_extreme = close[0]
        last_idx = 0
        direction = 0  # 0=unknown, 1=up, -1=down
        zz[0] = close[0]
        threshold = pct_threshold / 100
        for i in range(1, n):
            pct_change = (close[i] - last_extreme) / last_extreme
            if direction == 0:
                if pct_change >= threshold:
                    direction = 1
                elif pct_change <= -threshold:
                    direction = -1
            elif direction == 1:
                if close[i] > last_extreme:
                    last_extreme = close[i]
                    last_idx = i
                elif (close[i] - last_extreme) / last_extreme <= -threshold:
                    zz[last_idx] = last_extreme
                    direction = -1
                    last_extreme = close[i]
                    last_idx = i
            else:
                if close[i] < last_extreme:
                    last_extreme = close[i]
                    last_idx = i
                elif (close[i] - last_extreme) / last_extreme >= threshold:
                    zz[last_idx] = last_extreme
                    direction = 1
                    last_extreme = close[i]
                    last_idx = i
        zz[last_idx] = last_extreme
        return pd.Series(zz, index=df.index, name="zigzag")

@_reg
class PriceChannels(BaseIndicator):
    """Price Channels — rolling highest high / lowest low."""
    def name(self): return "PRICECHANNEL"
    def category(self): return "Support/Resistance"
    def compute(self, df, *, period=20, **kw):
        upper = df["high"].rolling(period).max()
        lower = df["low"].rolling(period).min()
        return pd.DataFrame({"upper": upper, "middle": (upper + lower) / 2, "lower": lower})

@_reg
class HeikinAshi(BaseIndicator):
    """Heikin-Ashi candle transformation."""
    def name(self): return "HEIKINASHI"
    def category(self): return "Support/Resistance"
    def compute(self, df, **kw):
        ha_close = (df["open"] + df["high"] + df["low"] + df["close"]) / 4
        ha_open = pd.Series(np.nan, index=df.index)
        ha_open.iloc[0] = (df["open"].iloc[0] + df["close"].iloc[0]) / 2
        for i in range(1, len(df)):
            ha_open.iloc[i] = (ha_open.iloc[i - 1] + ha_close.iloc[i - 1]) / 2
        ha_high = pd.concat([df["high"], ha_open, ha_close], axis=1).max(axis=1)
        ha_low = pd.concat([df["low"], ha_open, ha_close], axis=1).min(axis=1)
        return pd.DataFrame({"ha_open": ha_open, "ha_high": ha_high, "ha_low": ha_low, "ha_close": ha_close})

@_reg
class RenkoBars(BaseIndicator):
    """Renko brick size estimator (returns brick direction series)."""
    def name(self): return "RENKO"
    def category(self): return "Support/Resistance"
    def compute(self, df, *, brick_size=None, **kw):
        close = df["close"]
        if brick_size is None:
            atr_val = _rma(_true_range(df), 14)
            brick_size = atr_val.median()
        direction = pd.Series(0, index=df.index)
        base = close.iloc[0]
        for i in range(1, len(close)):
            diff = close.iloc[i] - base
            if diff >= brick_size:
                direction.iloc[i] = 1
                base += brick_size * int(diff / brick_size)
            elif diff <= -brick_size:
                direction.iloc[i] = -1
                base -= brick_size * int(abs(diff) / brick_size)
        return direction


# OTHERS / COMPOSITE (9)

@_reg
class ElderRayIndex(BaseIndicator):
    """Elder Ray — bull power + bear power."""
    def name(self): return "ELDERRAY"
    def category(self): return "Composite"
    def compute(self, df, *, period=13, **kw):
        ema_val = _ema(df["close"], period)
        return pd.DataFrame({"bull_power": df["high"] - ema_val, "bear_power": df["low"] - ema_val})

@_reg
class ChoppinessIndex(BaseIndicator):
    """Choppiness Index — measures trend vs chop."""
    def name(self): return "CHOP"
    def category(self): return "Composite"
    def compute(self, df, *, period=14, **kw):
        tr = _true_range(df)
        atr_sum = tr.rolling(period).sum()
        high_max = df["high"].rolling(period).max()
        low_min = df["low"].rolling(period).min()
        return 100 * np.log10(atr_sum / (high_max - low_min).replace(0, np.nan)) / np.log10(period)

@_reg
class CoppockCurve(BaseIndicator):
    """Coppock Curve — long-term momentum."""
    def name(self): return "COPPOCK"
    def category(self): return "Composite"
    def compute(self, df, *, roc1=14, roc2=11, wma_period=10, source="close", **kw):
        src = self._src(df, source)
        r1 = (src / src.shift(roc1) - 1) * 100
        r2 = (src / src.shift(roc2) - 1) * 100
        return _wma(r1 + r2, wma_period)

@_reg
class MassIndex(BaseIndicator):
    """Mass Index — reversal signal based on range expansion."""
    def name(self): return "MASSINDEX"
    def category(self): return "Composite"
    def compute(self, df, *, period=9, sum_period=25, **kw):
        hl = df["high"] - df["low"]
        single = _ema(hl, period)
        double = _ema(single, period)
        ratio = single / double.replace(0, np.nan)
        return ratio.rolling(sum_period).sum()

@_reg
class DetrendedPriceOscillator(BaseIndicator):
    """Detrended Price Oscillator."""
    def name(self): return "DPO"
    def category(self): return "Composite"
    def compute(self, df, *, period=20, source="close", **kw):
        src = self._src(df, source)
        shift_amt = int(period / 2) + 1
        return src.shift(shift_amt) - _sma(src, period)

@_reg
class RainbowMA(BaseIndicator):
    """Rainbow Moving Average — cascade of SMAs."""
    def name(self): return "RAINBOWMA"
    def category(self): return "Composite"
    def compute(self, df, *, period=2, levels=10, source="close", **kw):
        result = {}
        src = self._src(df, source)
        current = src
        for i in range(1, levels + 1):
            current = _sma(current, period)
            result[f"sma_{i}"] = current
        return pd.DataFrame(result)

@_reg
class EnvelopeBands(BaseIndicator):
    """Envelope Bands — SMA ± percentage."""
    def name(self): return "ENVELOPE"
    def category(self): return "Composite"
    def compute(self, df, *, period=20, pct=2.5, source="close", **kw):
        mid = _sma(self._src(df, source), period)
        return pd.DataFrame({"upper": mid * (1 + pct / 100), "middle": mid, "lower": mid * (1 - pct / 100)})

@_reg
class KnowSureThing(BaseIndicator):
    """Know Sure Thing (KST) — weighted ROC oscillator."""
    def name(self): return "KST"
    def category(self): return "Composite"
    def compute(self, df, *, r1=10, r2=15, r3=20, r4=30, s1=10, s2=10, s3=10, s4=15, signal_period=9, source="close", **kw):
        src = self._src(df, source)
        roc1 = _sma((src / src.shift(r1) - 1) * 100, s1) * 1
        roc2 = _sma((src / src.shift(r2) - 1) * 100, s2) * 2
        roc3 = _sma((src / src.shift(r3) - 1) * 100, s3) * 3
        roc4 = _sma((src / src.shift(r4) - 1) * 100, s4) * 4
        kst = roc1 + roc2 + roc3 + roc4
        sig = _sma(kst, signal_period)
        return pd.DataFrame({"kst": kst, "signal": sig})

@_reg
class McClellanOscillator(BaseIndicator):
    """DEPRECATED — McClellan Oscillator placeholder (single-symbol proxy).

    True McClellan needs market-wide advance/decline breadth, which a
    single-symbol OHLCV frame cannot provide; this approximation
    (up/down bars as the adv/dec proxy) is not the real indicator.
    Do not use in new strategies; scheduled for removal.
    """
    def name(self): return "MCCLELLAN"
    def category(self): return "Composite"
    def compute(self, df, **kw):
        # Approximation: use advancing/declining volume ratio as proxy
        adv = (df["close"] > df["close"].shift(1)).astype(float)
        dec = (df["close"] < df["close"].shift(1)).astype(float)
        net = adv - dec
        fast = _ema(net, 19)
        slow = _ema(net, 39)
        return fast - slow
