"""天氣核心邏輯:地址轉座標、查詢歷史天氣摘要(含風)。

不依賴 agent_framework 或 MCP,兩邊都由這裡取用。
"""

import contextlib
import os
from datetime import date, timedelta

import numpy as np
import openmeteo_requests
import pandas as pd
import requests_cache
from geopy.exc import GeopyError
from geopy.geocoders import Nominatim
from retry_requests import retry

# ---- 模組層級設定(只建立一次)----
_cache = requests_cache.CachedSession(".cache", expire_after=60 * 60 * 24 * 30)
_openmeteo = openmeteo_requests.Client(
    session=retry(_cache, retries=3, backoff_factor=0.2)
)
_URL = "https://archive-api.open-meteo.com/v1/archive"
_ARCHIVE_DELAY_DAYS = 6
# 最近這段時間的資料之後可能被修正，不寫入/讀取快取，避免把暫時值快取 30 天
_RECENT_NOCACHE_DAYS = 60
# 超過這個天數(約 5 年)就改回傳每年統計，避免長期查詢（例如屋齡 30 年）產生數百列資料
_YEARLY_AFTER_DAYS = 1830

# 請求的變數清單。讀取時依「名稱」對應索引,避免順序改動後資料錯位。
_HOURLY_VARS = [
    "temperature_2m",
    "rain",
    "relative_humidity_2m",
    "wind_speed_10m",
    "wind_speed_100m",
    "wind_direction_10m",
    "wind_direction_100m",
    "wind_gusts_10m",
]

_COMPASS = [
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
]


def _compass(deg):
    """角度 -> 16 方位字串;沒有風向(NaN)時回傳 None。"""
    if pd.isna(deg):
        return None
    return _COMPASS[int((deg + 11.25) // 22.5) % 16]


def _finalize_wind(table: pd.DataFrame) -> pd.DataFrame:
    """把 u/v 分量還原成風向(度與 16 方位),並移除輔助欄位。

    風向是環狀數值:350° 和 10° 的算術平均是 180°(南風),但實際上幾乎是北風。
    所以先拆成 u/v 分量再平均,最後用 atan2 還原。結果是「主導風向」(風的來向)。
    """
    table = table.copy()
    for h in ("10m", "100m"):
        u = table.pop(f"u_{h}")
        v = table.pop(f"v_{h}")
        deg = np.degrees(np.arctan2(-u, -v)) % 360
        deg = deg.where(np.hypot(u, v) > 1e-6)  # 完全無風時方向沒有意義
        table[f"wind_dir_{h}_deg"] = deg.round(0) % 360  # 359.6° 四捨五入後要是 0°,不是 360°
        table[f"wind_dir_{h}"] = deg.map(_compass)
    return table


def _build_report(
    df: pd.DataFrame, start: date, end: date, timezone: str, truncated: bool
) -> dict:
    """把每小時資料聚合成每日/每月摘要。不碰網路,方便單獨測試。"""
    df = df.copy()
    # 風速 + 風向 -> u/v 分量(用於正確地平均風向)
    for h in ("10", "100"):
        rad = np.radians(df[f"wd{h}"])
        df[f"u_{h}m"] = -df[f"ws{h}"] * np.sin(rad)
        df[f"v_{h}m"] = -df[f"ws{h}"] * np.cos(rad)

    # ---- 先聚合成每日 ----
    daily = (
        df.resample("D")
        .agg(
            temp_mean=("temp", "mean"),
            temp_max=("temp", "max"),
            temp_min=("temp", "min"),
            rain_sum=("rain", "sum"),
            rh_mean=("rh", "mean"),
            wind_spd_10m_mean=("ws10", "mean"),
            wind_spd_10m_max=("ws10", "max"),
            wind_spd_100m_mean=("ws100", "mean"),
            wind_spd_100m_max=("ws100", "max"),
            wind_gust_10m_max=("gust", "max"),
            u_10m=("u_10m", "mean"),
            v_10m=("v_10m", "mean"),
            u_100m=("u_100m", "mean"),
            v_100m=("v_100m", "mean"),
        )
        # 雨量加總遇到全是 NaN 會變成 0，dropna(how="all") 濾不掉，所以以溫度為準
        .dropna(subset=["temp_mean"])
    )

    if daily.empty:
        return {"error": "此範圍內無資料。"}

    # ---- 依區間長度決定回傳粒度 ----
    if len(daily) <= 31:
        granularity = "daily"
        table = daily
        label = "%Y-%m-%d"
    else:
        if len(daily) <= _YEARLY_AFTER_DAYS:
            granularity, freq, label = "monthly", "MS", "%Y-%m"
        else:
            granularity, freq, label = "yearly", "YS", "%Y"
        table = daily.resample(freq).agg(
            temp_mean=("temp_mean", "mean"),
            temp_max=("temp_max", "max"),
            temp_min=("temp_min", "min"),
            rain_total=("rain_sum", "sum"),
            rainy_days=("rain_sum", lambda s: int((s >= 1).sum())),
            rh_mean=("rh_mean", "mean"),
            wind_spd_10m_mean=("wind_spd_10m_mean", "mean"),
            wind_spd_10m_max=("wind_spd_10m_max", "max"),
            wind_spd_100m_mean=("wind_spd_100m_mean", "mean"),
            wind_spd_100m_max=("wind_spd_100m_max", "max"),
            wind_gust_10m_max=("wind_gust_10m_max", "max"),
            u_10m=("u_10m", "mean"),
            v_10m=("v_10m", "mean"),
            u_100m=("u_100m", "mean"),
            v_100m=("v_100m", "mean"),
        )

    table = _finalize_wind(table).round(1)
    table.index = table.index.strftime(label)
    # NaN 不是合法 JSON,統一換成 None
    data = table.astype(object).where(table.notna(), None).to_dict(orient="index")

    # 整段期間的主導風向
    overall = _finalize_wind(
        daily[["u_10m", "v_10m", "u_100m", "v_100m"]].mean().to_frame().T
    )

    result = {
        "period": f"{start} ~ {end}",
        "timezone": timezone,
        "granularity": granularity,
        "highlights": {
            "hottest_day": {
                "date": str(daily["temp_max"].idxmax().date()),
                "temp_c": round(float(daily["temp_max"].max()), 1),
            },
            "coldest_day": {
                "date": str(daily["temp_min"].idxmin().date()),
                "temp_c": round(float(daily["temp_min"].min()), 1),
            },
            "wettest_day": {
                "date": str(daily["rain_sum"].idxmax().date()),
                "rain_mm": round(float(daily["rain_sum"].max()), 1),
            },
            "strongest_gust_day": {
                "date": str(daily["wind_gust_10m_max"].idxmax().date()),
                "gust_kmh": round(float(daily["wind_gust_10m_max"].max()), 1),
            },
            "total_rain_mm": round(float(daily["rain_sum"].sum()), 1),
            "prevailing_wind_dir_10m": overall["wind_dir_10m"].iloc[0],
            "prevailing_wind_dir_100m": overall["wind_dir_100m"].iloc[0],
        },
        "data": data,
    }
    if truncated:
        result["note"] = f"結束日期超過可用範圍,已截至 {end}。"
    return result


def get_coordinates(
    address: str,
) -> dict:
    # user_agent 用 .env 裡的 project_name,避免被 OpenStreetMap 阻擋
    geolocator = Nominatim(
        user_agent=os.environ.get("project_name", "weather-agent"),
        timeout=10,
    )
    try:
        location = geolocator.geocode(address, language="zh-TW")
    except GeopyError as e:  # 逾時、服務不可用等都屬於 GeopyError
        return {"error": f"地理編碼服務失敗:{e}"}

    if location is None:
        return {"error": f"找不到「{address}」,請提供更完整的地址或地名。"}

    return {
        "latitude": location.latitude,
        "longitude": location.longitude,
        "matched_address": location.address,
    }


def get_weather(
    start_date: str,
    end_date: str,
    latitude: float,
    longitude: float,
    timezone: str = "Asia/Taipei",
) -> dict:
    # ---- 驗證輸入 ----
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except ValueError:
        return {"error": "日期必須是 YYYY-MM-DD 格式。"}

    if start > end:
        return {"error": "開始日期不能晚於結束日期。"}
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return {"error": "緯度/經度無效。"}

    latest = date.today() - timedelta(days=_ARCHIVE_DELAY_DAYS)
    if start > latest:
        return {"error": f"資料尚未更新。最新可用日期為 {latest}。"}
    truncated = end > latest
    end = min(end, latest)  # 自動截到可用範圍

    # ---- 呼叫 API ----
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "timezone": timezone,
        "wind_speed_unit": "kmh",
        "hourly": _HOURLY_VARS,
    }
    # 近期資料不走快取（見 _RECENT_NOCACHE_DAYS）
    nocache = end > date.today() - timedelta(days=_RECENT_NOCACHE_DAYS)
    disabled = getattr(_cache, "cache_disabled", None)
    ctx = disabled() if (nocache and callable(disabled)) else contextlib.nullcontext()
    try:
        with ctx:
            response = _openmeteo.weather_api(_URL, params=params)[0]
    except Exception as e:
        return {"error": f"天氣 API 請求失敗:{e}"}

    hourly = response.Hourly()
    values = {
        name: hourly.Variables(i).ValuesAsNumpy()
        for i, name in enumerate(_HOURLY_VARS)
    }

    # 時間軸:先用 UTC 建立,再轉成指定時區
    times = pd.date_range(
        start=pd.to_datetime(hourly.Time(), unit="s", utc=True),
        periods=len(values["temperature_2m"]),
        freq=pd.Timedelta(seconds=hourly.Interval()),
    ).tz_convert(timezone)

    df = pd.DataFrame(
        {
            "temp": values["temperature_2m"],
            "rain": values["rain"],
            "rh": values["relative_humidity_2m"],
            "ws10": values["wind_speed_10m"],
            "ws100": values["wind_speed_100m"],
            "wd10": values["wind_direction_10m"],
            "wd100": values["wind_direction_100m"],
            "gust": values["wind_gusts_10m"],
        },
        index=times,
    )

    return _build_report(df, start, end, timezone, truncated)

# ---- 工具描述(MCP server 與 agent 共用,避免兩邊說明不一致)----
GET_COORDINATES_DESC = "將使用者輸入的地址或地名轉換為緯度與經度。找不到時會回傳 error。"

GET_WEATHER_DESC = (
    "取得指定地點與日期範圍的歷史天氣摘要(溫度、降雨、相對濕度、風)。"
    "若範圍小於或等於 31 天,則返回每日統計數據;32 天到約 5 年返回每月統計數據;更長的範圍(例如查整棟建築的屋齡期間)返回每年統計數據。"
    "此外還包含重點摘要(最熱/最冷/最多雨/最強陣風的一天、整段期間的主導風向)與總量統計。"
    "單位:溫度為 °C、雨量為 mm、濕度為 %、風速與陣風為 km/h。"
    "風向為「風的來向」,同時提供角度(_deg)與 16 方位(例如 NE 代表東北風)。"
    "wind_*_10m 為離地 10 公尺,wind_*_100m 為離地 100 公尺。"
    "資料僅提供至大約 6 天前。"
)
