"""天气：地区解析 → 取数 → 一句话念出来。

这一层只做"文本与网络"，不碰 WebSocket、不碰音频，方便直接跑离线自检。
谁在用：控制台的「地区与天气」栏目，以及语音对话里"今天天气怎么样"这条链路。

────────────────────────────────────────────────────────────────────────
一、地区从哪来（按优先级）
    1. data/config.json 的 region 段（控制台里填的省 / 市 / 区）；
    2. 里面只有城市名、没有坐标时，用 Open-Meteo 地理编码把中文城市名换成
       经纬度，并把坐标回填进配置——下一次提问就不用再解析；
    3. 全空时**不猜**：语音里直接说"我还不知道自己在哪个城市"。
       控制台的「自动识别」是唯一会做 IP 定位的入口，因为公网 IP 走代理时
       经常指出口位置而不是机器人所在的城市，不适合当默认值。

二、天气数据源
    主源 Open-Meteo（https://open-meteo.com）：免密钥、支持中文、结构化，
    current + 未来 3 天 daily 一次拿全。
    备源 wttr.in：主源超时/失败时兜底，只取当前天气与三天高低温。
    两条链路都是公开接口、不需要注册，机器人现场断网时只会退回缓存。

三、缓存
    data/weather_cache.json   最近一次成功结果，默认 10 分钟（可在界面调）。
        · 缓存新鲜 → 直接用，提问到出声只有几十毫秒；
        · 缓存过期 + 取数失败 → 仍然用这份旧数据，但文案里带"（数据是几点几分
          的，刚才没连上天气服务）"，不能因为网络抖一下就答不上来。
    data/geo_cache.json       城市名 → 坐标，30 天有效。

四、意图与文案
    detect() 只认"真的在问天气"的句子：要么有强意图词（天气 / 气温 / 下雨 /
    带伞 / 几度…），要么是"冷吗 / 热吗 / 下雨了吗"这类带疑问特征的短句。
    "今天天气真好""我喜欢下雨天"这类陈述句不接，交给模型正常聊天。
    compose() 把结构化数据拼成 60~100 字的口语，不带 Markdown、不带符号。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from typing import Any

log = logging.getLogger("weather")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CACHE_PATH = DATA_DIR / "weather_cache.json"
GEO_PATH = DATA_DIR / "geo_cache.json"

USER_AGENT = "elf3-voice-console/4.1 (local robot console)"
HTTP_TIMEOUT = 5.0            # 单次请求上限：语音链路最多等这么久
GEO_TTL = 30 * 24 * 3600      # 城市 → 坐标缓存 30 天
DEFAULT_TTL_MIN = 10
# 界面上缓存有效期只有三档；旧配置里的 3~60 任意值读出来时吸附到最近一档
TTL_CHOICES = (10, 20, 30)

_config: Any = None
_lock = threading.RLock()

# ---------------------------------------------------------------------------
# 天气码：WMO（Open-Meteo 用）→ 中文
#   brief 是"今天小雨"里的说法，verb 是"现在有小雨"里的说法，
#   kind 用来判断这次到底下不下雨（rain / snow / none）。
# ---------------------------------------------------------------------------
WMO_CODES: dict[int, dict[str, str]] = {
    0: {"brief": "晴", "verb": "晴", "kind": "none"},
    1: {"brief": "晴间少云", "verb": "晴间少云", "kind": "none"},
    2: {"brief": "多云", "verb": "多云", "kind": "none"},
    3: {"brief": "阴", "verb": "阴天", "kind": "none"},
    45: {"brief": "有雾", "verb": "有雾", "kind": "none"},
    48: {"brief": "有雾凇", "verb": "有雾凇", "kind": "none"},
    51: {"brief": "毛毛雨", "verb": "有毛毛雨", "kind": "rain"},
    53: {"brief": "毛毛雨", "verb": "有毛毛雨", "kind": "rain"},
    55: {"brief": "浓毛毛雨", "verb": "有浓毛毛雨", "kind": "rain"},
    56: {"brief": "冻毛毛雨", "verb": "有冻毛毛雨", "kind": "rain"},
    57: {"brief": "强冻毛毛雨", "verb": "有强冻毛毛雨", "kind": "rain"},
    61: {"brief": "小雨", "verb": "有小雨", "kind": "rain"},
    63: {"brief": "中雨", "verb": "有中雨", "kind": "rain"},
    65: {"brief": "大雨", "verb": "有大雨", "kind": "rain"},
    66: {"brief": "冻雨", "verb": "有冻雨", "kind": "rain"},
    67: {"brief": "强冻雨", "verb": "有强冻雨", "kind": "rain"},
    71: {"brief": "小雪", "verb": "有小雪", "kind": "snow"},
    73: {"brief": "中雪", "verb": "有中雪", "kind": "snow"},
    75: {"brief": "大雪", "verb": "有大雪", "kind": "snow"},
    77: {"brief": "雪粒", "verb": "有雪粒", "kind": "snow"},
    80: {"brief": "阵雨", "verb": "有阵雨", "kind": "rain"},
    81: {"brief": "阵雨", "verb": "有阵雨", "kind": "rain"},
    82: {"brief": "强阵雨", "verb": "有强阵雨", "kind": "rain"},
    85: {"brief": "阵雪", "verb": "有阵雪", "kind": "snow"},
    86: {"brief": "大阵雪", "verb": "有大阵雪", "kind": "snow"},
    95: {"brief": "雷阵雨", "verb": "有雷阵雨", "kind": "rain"},
    96: {"brief": "雷阵雨伴冰雹", "verb": "有雷阵雨伴冰雹", "kind": "rain"},
    99: {"brief": "强雷阵雨伴冰雹", "verb": "有强雷阵雨伴冰雹", "kind": "rain"},
}

# wttr.in 用的是 WWO 码，映射到最接近的 WMO 码，往下只有一套处理逻辑
WWO_TO_WMO = {
    113: 0, 116: 2, 119: 3, 122: 3, 143: 45, 248: 45, 260: 48,
    176: 80, 179: 71, 182: 66, 185: 56, 200: 95, 227: 71, 230: 75,
    263: 51, 266: 53, 281: 56, 284: 57,
    293: 61, 296: 61, 299: 63, 302: 63, 305: 65, 308: 65,
    311: 66, 314: 67, 317: 66, 320: 66,
    323: 71, 326: 71, 329: 73, 332: 73, 335: 75, 338: 75,
    350: 77, 374: 77, 377: 77,
    353: 80, 356: 81, 359: 82, 362: 85, 365: 85, 368: 86, 371: 86,
    386: 95, 389: 99, 392: 95, 395: 99,
}

WIND_DIRS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")

# 蒲福风级下限（km/h）：>= 该值就是这一级
WIND_LEVELS = (
    (118, 12), (103, 11), (89, 10), (75, 9), (62, 8), (50, 7),
    (39, 6), (29, 5), (20, 4), (12, 3), (6, 2), (1, 1),
)


# ---------------------------------------------------------------------------
# 配置绑定
# ---------------------------------------------------------------------------
def init(config: Any) -> None:
    """绑定 Config 实例。必须在读取任何配置之前调用一次。"""
    global _config
    _config = config


def _conf(key: str, default: Any = None) -> Any:
    if _config is None:
        return default
    value = _config.get("weather", key, default=default)
    return default if value is None else value


def enabled() -> bool:
    return bool(_conf("enabled", True))


def ttl_minutes() -> int:
    """缓存有效期（分钟），只可能是 10 / 20 / 30 之一。"""
    try:
        minutes = int(round(float(_conf("ttl_minutes", DEFAULT_TTL_MIN))))
    except (TypeError, ValueError):
        minutes = DEFAULT_TTL_MIN
    return min(TTL_CHOICES, key=lambda item: (abs(item - minutes), item))


def ttl_seconds() -> float:
    return max(1, ttl_minutes()) * 60.0


def norm_source(value: Any) -> str:
    """数据源只认 open-meteo / wttr，别的一律当默认。"""
    text = str(value or "").strip().lower()
    return text if text in ("open-meteo", "wttr") else "open-meteo"


def source_pref() -> str:
    return norm_source(_conf("source", "open-meteo"))


def _now_text(ts: float | None = None) -> str:
    return time.strftime("%H:%M", time.localtime(ts or time.time()))


# ---------------------------------------------------------------------------
# 地区
# ---------------------------------------------------------------------------
def region() -> dict[str, Any]:
    """当前配置里的地区（永远返回一个结构完整的字典，不返回 None）。"""
    raw = {}
    if _config is not None:
        raw = _config.get("region", default={}) or {}
    if not isinstance(raw, dict):
        raw = {}
    city = str(raw.get("city") or "").strip()
    province = str(raw.get("province") or "").strip()
    district = str(raw.get("district") or "").strip()
    try:
        lat = float(raw.get("lat") or 0.0)
        lon = float(raw.get("lon") or 0.0)
    except (TypeError, ValueError):
        lat = lon = 0.0
    return {
        "city": city,
        "province": province,
        "district": district,
        "lat": lat,
        "lon": lon,
        "source": str(raw.get("source") or "").strip(),
        "updated": str(raw.get("updated") or "").strip(),
        "label": " · ".join([p for p in (province, city) if p]) or city,
        "configured": bool(city),
        "located": bool(city and lat and lon),
    }


def set_region(patch: dict[str, Any]) -> dict[str, Any]:
    """保存地区：清掉旧坐标，按新城市重新解析，写回配置。

    返回结构里带 resolved / weather，界面保存后能立刻看到"解析成了哪儿、
    现在多少度"，不用再点一次刷新。
    """
    city = str((patch or {}).get("city") or "").strip()
    province = str((patch or {}).get("province") or "").strip()
    district = str((patch or {}).get("district") or "").strip()
    if city:
        city = _clean_place(city)
    if province:
        province = _clean_place(province)
    if district:
        district = _clean_place(district)

    record = {
        "province": province, "city": city, "district": district,
        "lat": 0.0, "lon": 0.0,
        "source": "manual" if city else "",
        "updated": time.strftime("%Y-%m-%d %H:%M:%S") if city else "",
    }
    if city:
        geo = geocode(city, province)
        if geo:
            record["lat"] = geo["lat"]
            record["lon"] = geo["lon"]
            # 用户没填省时用地理编码补上；区县只在真的比城市更细时才补——
            # Open-Meteo 的 admin2 对地级市返回的是"苏州市"，填进"区/县"反而怪
            record["province"] = record["province"] or geo.get("province", "")
            district_guess = _clean_place(geo.get("district", ""))
            same_as_city = district_guess.replace("市", "") == city.replace("市", "")
            record["district"] = record["district"] or ("" if same_as_city else district_guess)
            record["timezone"] = geo.get("timezone", "")

    if _config is not None:
        _config.update({"region": record})
    _drop_cache()

    out: dict[str, Any] = {"ok": True, "region": region()}
    if city and not record["lat"]:
        out["ok"] = False
        out["error"] = f"没找到「{city}」这个城市，换个写法再试试（例如「苏州」）"
        return out
    if city:
        data, err = fetch(force=True)
        if data:
            out["weather"] = slim(data)
            out["text"] = compose(detect("今天天气怎么样"), data, region())
        else:
            out["warning"] = f"地区已保存，但天气暂时取不到：{err}"
    return out


def clear_region() -> dict[str, Any]:
    if _config is not None:
        _config.update({"region": {
            "province": "", "city": "", "district": "",
            "lat": 0.0, "lon": 0.0, "source": "", "updated": "",
        }})
    _drop_cache()
    return {"ok": True, "region": region()}


def _clean_place(text: str) -> str:
    """城市名清洗：去掉"市/区/县"尾巴之外的多余修饰，保留中文与字母。"""
    value = unicodedata.normalize("NFKC", str(text or "")).strip()
    for suffix in ("特别行政区",):
        value = value.replace(suffix, "")
    return value[:24]


def locate_by_ip() -> dict[str, Any]:
    """按本机公网 IP 粗略定位（只在界面上手动触发）。

    走代理时拿到的是出口位置，可能指向别的城市，所以结果只填到输入框里
    让人确认，不直接写配置。

    原来只挂 ip.useragentinfo.com 与 ipapi.co 两家，两条链路在多数
    网络里都连不上，界面上就永远提示"定位服务连不上"。现在换成一组能直连的
    服务商并发探测，谁先回话用谁（正常一两百毫秒，全挂也有 4 秒上限）。
    """
    hit = _probe_ip_providers()
    if not hit:
        return {"ok": False, "error": "自动识别暂时不可用，请手动填写城市"}

    city = _strip_city(hit.get("city"))
    province = _strip_province(hit.get("province"))
    district = _strip_city(hit.get("district")) if hit.get("district") else ""
    if not city:
        return {"ok": False, "error": "没能识别出所在城市，请手动填写"}

    geo = geocode(city, province)
    return {
        "ok": True,
        "city": city,
        "province": province,
        "district": district,
        "lat": (geo or {}).get("lat", 0.0),
        "lon": (geo or {}).get("lon", 0.0),
        "note": "已自动识别所在城市，请确认后保存",
    }


# ---------------------------------------------------------------------------
# 公网 IP 定位：多家并发，先回话的赢
#   每家返回的字段都不一样，各自的解析函数统一成 {city, province, district,
#   lat, lon}；国家不是中国的直接丢掉。
# ---------------------------------------------------------------------------
LOCATE_TIMEOUT = 4.0

LOCATE_PROVIDERS = (
    ("ipip", "https://myip.ipip.net/json"),
    ("ip-api", "http://ip-api.com/json/?lang=zh-CN"),
    ("ip.sb", "https://api.ip.sb/geoip"),
)


def _strip_city(text: Any) -> str:
    value = _clean_place(text)
    return value[:-1] if value.endswith("市") and len(value) > 2 else value


def _strip_province(text: Any) -> str:
    value = _clean_place(text)
    for suffix in ("特别行政区", "维吾尔自治区", "壮族自治区", "回族自治区",
                   "自治区", "省"):
        if value.endswith(suffix) and len(value) > len(suffix) + 1:
            value = value[: -len(suffix)]
            break
    return value


def _is_cn(country: Any) -> bool:
    text = str(country or "").strip()
    return not text or "中国" in text or text.upper() == "CN"


def _parse_ipip(payload: dict[str, Any]) -> dict[str, Any] | None:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    location = data.get("location")
    if not isinstance(location, list):
        return None
    parts = [str(item or "").strip() for item in location]
    if not _is_cn(parts[0] if parts else ""):
        return None
    return {
        "city": parts[2] if len(parts) > 2 else "",
        "province": parts[1] if len(parts) > 1 else "",
        "district": parts[3] if len(parts) > 3 else "",
        "lat": 0.0,
        "lon": 0.0,
    }


def _parse_ipapi(payload: dict[str, Any]) -> dict[str, Any] | None:
    if str(payload.get("status") or "") != "success":
        return None
    if not _is_cn(payload.get("country") or payload.get("countryCode")):
        return None
    return {
        "city": payload.get("city") or "",
        "province": payload.get("regionName") or payload.get("region") or "",
        "district": "",
        "lat": payload.get("lat") or 0.0,
        "lon": payload.get("lon") or 0.0,
    }


def _parse_ipsb(payload: dict[str, Any]) -> dict[str, Any] | None:
    if not _is_cn(payload.get("country") or payload.get("country_code")):
        return None
    return {
        "city": payload.get("city") or "",
        "province": payload.get("region") or "",
        "district": "",
        "lat": payload.get("latitude") or 0.0,
        "lon": payload.get("longitude") or 0.0,
    }


_PARSERS = {"ipip": _parse_ipip, "ip-api": _parse_ipapi, "ip.sb": _parse_ipsb}


def _probe_one(name: str, url: str) -> dict[str, Any] | None:
    payload = _http_json(url, timeout=LOCATE_TIMEOUT)
    if not payload:
        return None
    try:
        return _PARSERS[name](payload)
    except (AttributeError, TypeError, ValueError):
        return None


def _probe_ip_providers() -> dict[str, Any] | None:
    """并发问几家，拿到第一个带城市名的结果就走，不等剩下的。"""
    pool = ThreadPoolExecutor(max_workers=len(LOCATE_PROVIDERS))
    futures = [pool.submit(_probe_one, name, url) for name, url in LOCATE_PROVIDERS]
    hit: dict[str, Any] | None = None
    try:
        for fut in as_completed(futures, timeout=LOCATE_TIMEOUT):
            try:
                res = fut.result()
            except Exception:  # noqa: BLE001 —— 单家失败不影响其他家
                continue
            if res and res.get("city"):
                hit = res
                break
    except (TimeoutError, FuturesTimeout):
        log.debug("IP 定位整体超时")
    finally:
        # 拿到结果就散：不等还在路上的请求，ThreadPoolExecutor 默认会 join
        pool.shutdown(wait=False, cancel_futures=True)
    return hit


# ---------------------------------------------------------------------------
# 地理编码
# ---------------------------------------------------------------------------
def _load_json(path: Path) -> dict[str, Any]:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _write_json(path: Path, payload: Any) -> None:
    """原子落盘：先写临时文件再替换，避免半个 JSON 把缓存读崩。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.debug("写缓存失败 %s: %s", path.name, exc)


def geocode(name: str, province: str = "") -> dict[str, Any] | None:
    """中文城市名 → 经纬度。命中磁盘缓存就不联网。"""
    city = _clean_place(name)
    if not city:
        return None
    key = f"{city}|{_clean_place(province)}"

    with _lock:
        cache = _load_json(GEO_PATH)
        hit = cache.get(key)
        if isinstance(hit, dict) and time.time() - float(hit.get("at") or 0) < GEO_TTL:
            return hit.get("geo")

    query = urllib.parse.urlencode({
        "name": city, "count": 8, "language": "zh", "format": "json",
    })
    payload = _http_json(f"https://geocoding-api.open-meteo.com/v1/search?{query}")
    results = (payload or {}).get("results") or []
    if not results:
        return None

    # 优先国内、省名对得上的那条；都没有就取人口最多的（Open-Meteo 已按相关度排）
    best = None
    for item in results:
        if str(item.get("country_code") or "").upper() != "CN":
            continue
        admin1 = str(item.get("admin1") or "")
        if province and province not in admin1 and admin1 not in province:
            continue
        best = item
        break
    if best is None:
        for item in results:
            if str(item.get("country_code") or "").upper() == "CN":
                best = item
                break
    best = best or results[0]

    geo = {
        "city": str(best.get("name") or city),
        "province": str(best.get("admin1") or province),
        "district": str(best.get("admin2") or ""),
        "lat": round(float(best.get("latitude") or 0.0), 4),
        "lon": round(float(best.get("longitude") or 0.0), 4),
        "timezone": str(best.get("timezone") or "Asia/Shanghai"),
    }
    with _lock:
        cache = _load_json(GEO_PATH)
        cache[key] = {"at": time.time(), "geo": geo}
        _write_json(GEO_PATH, cache)
    return geo


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------
_openers: dict[bool, Any] = {}


def _opener(direct: bool):
    """代理 / 直连两个 opener 各建一次。

    Windows 上 getproxies() 要读注册表，每请求都取会白等几十毫秒；
    而"先走系统代理、失败再直连"能同时覆盖家里（代理）和现场（直连）。
    """
    opener = _openers.get(direct)
    if opener is None:
        handler = urllib.request.ProxyHandler(
            {} if direct else urllib.request.getproxies()
        )
        opener = urllib.request.build_opener(handler)
        _openers[direct] = opener
    return opener


def _http_json(url: str, timeout: float = HTTP_TIMEOUT) -> dict[str, Any] | None:
    """GET JSON。先按系统代理试，失败再直连——两种环境都能跑。"""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    for direct in (False, True):
        try:
            req = urllib.request.Request(url, headers=headers)
            with _opener(direct).open(req, timeout=timeout) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                json.JSONDecodeError, OSError, ValueError) as exc:
            log.debug("请求失败 %s（direct=%s）：%s", url, direct, exc)
            continue
    return None


def _fetch_open_meteo(lat: float, lon: float, tz: str) -> dict[str, Any] | None:
    query = urllib.parse.urlencode({
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
                   "is_day,precipitation,weather_code,wind_speed_10m,wind_direction_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max",
        "timezone": tz or "auto",
        "forecast_days": 4,
        "wind_speed_unit": "kmh",
    })
    payload = _http_json(f"https://api.open-meteo.com/v1/forecast?{query}")
    if not payload:
        return None
    current = payload.get("current") or {}
    daily = payload.get("daily") or {}
    dates = daily.get("time") or []
    rows: list[dict[str, Any]] = []
    for idx, date in enumerate(dates):
        rows.append({
            "date": date,
            "code": _as_int((daily.get("weather_code") or [None])[idx]),
            "tmax": _as_float((daily.get("temperature_2m_max") or [None])[idx]),
            "tmin": _as_float((daily.get("temperature_2m_min") or [None])[idx]),
            "pop": _as_int((daily.get("precipitation_probability_max") or [None])[idx]),
        })
    if not rows:
        return None
    return {
        "source": "open-meteo",
        "fetched": time.time(),
        "timezone": str(payload.get("timezone") or tz or ""),
        "current": {
            "time": str(current.get("time") or ""),
            "temp": _as_float(current.get("temperature_2m")),
            "feels": _as_float(current.get("apparent_temperature")),
            "humidity": _as_int(current.get("relative_humidity_2m")),
            "code": _as_int(current.get("weather_code")),
            "wind_kmh": _as_float(current.get("wind_speed_10m")),
            "wind_deg": _as_float(current.get("wind_direction_10m")),
            "precip": _as_float(current.get("precipitation")),
            "is_day": _as_int(current.get("is_day")),
        },
        "daily": rows,
    }


def _fetch_wttr(city: str, lat: float = 0.0, lon: float = 0.0) -> dict[str, Any] | None:
    """wttr.in 取数。

    优先用经纬度拼路径，不要拿中文城市名去查——`wttr.in/苏州` 这种
    非 ASCII 路径在 urllib 里直接编码失败，等于选了 wttr 也用不上，最后又
    悄悄退回 open-meteo。坐标是地理编码拿到的，直接问更准。
    """
    if lat and lon:
        path = f"{round(float(lat), 4)},{round(float(lon), 4)}"
    else:
        path = urllib.parse.quote(str(city or "").strip())
    url = f"https://wttr.in/{path}?format=j1&lang=zh"
    payload = _http_json(url)
    if not payload:
        return None
    cond = (payload.get("current_condition") or [{}])[0]
    if not cond:
        return None
    days = payload.get("weather") or []
    rows: list[dict[str, Any]] = []
    for item in days[:4]:
        hourly = item.get("hourly") or [{}]
        pop = 0
        for slot in hourly:
            pop = max(pop, _as_int(slot.get("chanceofrain")) or 0, _as_int(slot.get("chanceofsnow")) or 0)
        rows.append({
            "date": str(item.get("date") or ""),
            "code": _wwo(_as_int(cond.get("weatherCode")) if not rows else _wwo_of_day(item)),
            "tmax": _as_float(item.get("maxtempC")),
            "tmin": _as_float(item.get("mintempC")),
            "pop": pop,
        })
    if not rows:
        return None
    code = _wwo(_as_int(cond.get("weatherCode")))
    return {
        "source": "wttr.in",
        "fetched": time.time(),
        "timezone": "",
        "current": {
            "time": str(cond.get("localObsDateTime") or ""),
            "temp": _as_float(cond.get("temp_C")),
            "feels": _as_float(cond.get("FeelsLikeC")),
            "humidity": _as_int(cond.get("humidity")),
            "code": code,
            "wind_kmh": _as_float(cond.get("windspeedKmph")),
            "wind_deg": _wwo_dir(str(cond.get("winddir16Point") or "")),
            "precip": _as_float(cond.get("precipMM")),
            "is_day": 1,
        },
        "daily": rows,
    }


def _wwo_of_day(item: dict[str, Any]) -> int:
    """wttr 的 daily 没有单一天气码，取正午那一档。"""
    hourly = item.get("hourly") or []
    if len(hourly) >= 5:
        return _wwo(_as_int(hourly[4].get("weatherCode")))
    return 0


def _wwo(code: int | None) -> int:
    return WWO_TO_WMO.get(code or 0, 3)


def _wwo_dir(point: str) -> float:
    table = {
        "N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5, "E": 90, "ESE": 112.5,
        "SE": 135, "SSE": 157.5, "S": 180, "SSW": 202.5, "SW": 225,
        "WSW": 247.5, "W": 270, "WNW": 292.5, "NW": 315, "NNW": 337.5,
    }
    return table.get(point.upper(), 0.0)


def _as_float(value: Any) -> float | None:
    try:
        return round(float(value), 1) if value is not None else None
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    try:
        return int(round(float(value))) if value is not None else None
    except (TypeError, ValueError):
        return None


def _cache_key(place: dict[str, Any], source: str) -> str:
    """缓存按"地区 + 数据源"分桶：换了源就重新取，别拿另一家的结果冒充。"""
    return (f"{place.get('city', '')}|{place.get('lat', 0)}|"
            f"{place.get('lon', 0)}|{norm_source(source)}")


def _read_cache() -> dict[str, Any] | None:
    data = _load_json(CACHE_PATH)
    return data if data.get("key") else None


def _drop_cache() -> None:
    try:
        if CACHE_PATH.exists():
            CACHE_PATH.unlink()
    except OSError:
        pass


def invalidate() -> None:
    """配置里换了数据源 / 缓存时长：作废上一次结果，下次提问重新取。"""
    _drop_cache()


def fetch(force: bool = False, source: str | None = None) -> tuple[dict[str, Any] | None, str]:
    """取当前地区天气。返回 (数据, 错误说明)。

    force=True 忽略缓存新鲜度，但仍然保留"取失败就用旧数据"的兜底。
    source 传了就用这次指定的数据源（界面上"立即刷新"会把下拉里当前选的
    那个带过来），不传才读配置。
    """
    place = region()
    if not place["city"]:
        return None, "还没设置地区"

    pref = norm_source(source) if source else source_pref()
    key = _cache_key(place, pref)
    cached = _read_cache()
    fresh = bool(
        cached and cached.get("key") == key
        and time.time() - float(cached.get("at") or 0) < ttl_seconds()
    )
    if cached and cached.get("key") == key and fresh and not force:
        data = dict(cached.get("data") or {})
        data["cached"] = True
        data["age_s"] = int(time.time() - float(cached.get("at") or 0))
        return data, ""

    # 坐标缺失（手填了城市还没解析过）就先解析一次，并把结果回填配置
    if not (place["lat"] and place["lon"]):
        geo = geocode(place["city"], place["province"])
        if not geo:
            return None, f"没找到「{place['city']}」这个城市"
        place = dict(place, lat=geo["lat"], lon=geo["lon"])
        if _config is not None:
            _config.update({"region": {
                "lat": geo["lat"], "lon": geo["lon"],
                "province": place["province"] or geo.get("province", ""),
                "source": place["source"] or "manual",
            }})
        key = _cache_key(place, pref)

    data = None
    if pref == "open-meteo":
        data = _fetch_open_meteo(place["lat"], place["lon"], "")
        if data is None:
            data = _fetch_wttr(place["city"], place["lat"], place["lon"])
    else:
        data = _fetch_wttr(place["city"], place["lat"], place["lon"])
        if data is None:
            data = _fetch_open_meteo(place["lat"], place["lon"], "")

    if data is None:
        if cached and cached.get("key") == key:
            old = dict(cached.get("data") or {})
            old["cached"] = True
            old["stale"] = True
            old["age_s"] = int(time.time() - float(cached.get("at") or 0))
            return old, "天气服务连不上，用的是上一次的数据"
        return None, "天气服务连不上"

    with _lock:
        _write_json(CACHE_PATH, {"key": key, "at": time.time(), "data": data})
    data["cached"] = False
    data["age_s"] = 0
    return data, ""


# ---------------------------------------------------------------------------
# 意图识别
# ---------------------------------------------------------------------------
# 强意图词：出现即可疑，再叠加"疑问特征或短句"才定案
_STRONG = (
    "天气", "气温", "温度", "几度", "多少度", "下雨", "下雪", "雨伞",
    "带伞", "带不带伞", "冷不冷", "热不热", "冷吗", "热吗", "风大不大",
    "风大吗", "穿什么", "穿多少", "阴天", "晴天", "降水", "下不下雨",
    "会不会下", "有没有雨", "晒不晒", "要不要带伞",
)
# 只出现单字/弱词时必须带疑问特征，避免把"今天好冷""外面下雨了"当成提问
_WEAK = ("冷", "热", "雨", "雪", "风", "晒", "湿")
_QUESTION = (
    "吗", "呢", "吧", "怎么样", "怎样", "如何", "多少", "几度", "会不会",
    "要不要", "需不需要", "能不能", "大不大", "冷不冷", "热不热", "什么时候",
    "什么", "啥", "几",
)
# 省略句的尾巴："后天天气""明天带伞"这种不用疑问词也是在问
_TAIL_ASK = ("天气", "气温", "温度", "几度", "带伞", "雨伞")
# 作品名 / 闲聊里的"天气""下雨"不是提问
_BLOCK = ("天气之子", "天气预报员", "天气预爆", "电影", "电视剧", "小说", "歌词", "唱的")


def normalize(text: str) -> str:
    """归一化：全角转半角、去掉空白与标点，只留下能比对的字。"""
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    out = []
    for ch in value:
        if ch.isspace():
            continue
        if unicodedata.category(ch)[0] in ("P", "S", "Z"):
            continue
        out.append(ch)
    return "".join(out)


def detect(text: str) -> dict[str, Any] | None:
    """这句话是在问天气吗？是就返回 {day, focus, raw}，否则 None。"""
    raw = str(text or "").strip()
    compact = normalize(raw)
    if not compact:
        return None
    if any(word in compact for word in _BLOCK):
        return None

    asked = any(word in compact for word in _QUESTION)
    tail_ask = len(compact) <= 6 and compact.endswith(_TAIL_ASK)
    strong = any(word in compact for word in _STRONG)
    weak = any(word in compact for word in _WEAK)
    # 强意图词 + （疑问特征 / 短省略句）；只有"冷/热/雨"这类弱词时必须带疑问特征，
    # 否则"今天好冷""我喜欢下雨天"这类陈述会被当成提问
    if not (strong and (asked or tail_ask)):
        if not (weak and asked):
            return None

    if "后天" in compact:
        day = "after"
    elif "明天" in compact or "明儿" in compact or "明日" in compact:
        day = "tomorrow"
    elif "今天" in compact or "今日" in compact or "白天" in compact:
        day = "today"
    else:
        day = "now"

    if any(word in compact for word in ("伞", "雨", "雪", "降水", "淋")):
        focus = "rain"
    elif any(word in compact for word in ("度", "温度", "气温", "冷", "热", "穿")):
        focus = "temp"
    else:
        focus = "general"

    return {"day": day, "focus": focus, "raw": raw, "compact": compact}


# ---------------------------------------------------------------------------
# 文案
# ---------------------------------------------------------------------------
def _code_info(code: int | None) -> dict[str, str]:
    return WMO_CODES.get(int(code or 0), WMO_CODES[3])


def wind_dir_text(deg: float | None) -> str:
    if deg is None:
        return ""
    idx = int(((float(deg) % 360) / 45.0) + 0.5) % 8
    return f"{WIND_DIRS[idx]}风"


def wind_level(kmh: float | None) -> int:
    if kmh is None:
        return 0
    for floor, level in WIND_LEVELS:
        if kmh >= floor:
            return level
    return 0


def _round(value: float | None, default: int = 0) -> int:
    return int(round(value)) if value is not None else default


def _umbrella(pop: int, kind: str) -> str:
    if kind == "snow":
        return "，路上当心打滑" if pop >= 40 else ""
    if pop >= 60:
        return "，出门记得带把伞"
    if pop >= 35:
        return "，出门带把伞比较稳妥"
    if pop <= 10:
        return "，不用带伞"
    return "，带不带伞都行"


def _advice(tmax: float | None, tmin: float | None) -> str:
    """穿不穿、带不带外套这类一句话建议（只在没有降水建议时兜底）。"""
    if tmax is not None and tmax >= 33:
        return "，挺热的，注意防晒补水"
    if tmin is not None and tmin <= 0:
        return "，挺冷的，注意保暖"
    if tmax is not None and tmax <= 10:
        return "，挺冷的，多穿点"
    if tmin is not None and tmin <= 3:
        return "，早晚挺冷的，注意保暖"
    if tmax is not None and tmax >= 28:
        return "，有点热，注意补水"
    if tmax is not None and tmin is not None and tmax - tmin >= 10:
        return "，早晚温差大，适当添件衣服"
    return "，不冷不热挺舒服"


def compose(intent: dict[str, Any] | None, data: dict[str, Any],
            place: dict[str, Any] | None = None) -> str:
    """把结构化天气拼成一句能直接念出来的话。"""
    intent = intent or {"day": "today", "focus": "general"}
    place = place or region()
    city = place.get("city") or "这里"
    current = data.get("current") or {}
    daily = data.get("daily") or []
    if not daily:
        return f"{city}的天气暂时取不到，稍后再问我一次吧。"

    day = str(intent.get("day") or "today")
    index = {"now": 0, "today": 0, "tomorrow": 1, "after": 2}.get(day, 0)
    index = min(index, len(daily) - 1)
    today = daily[index]
    now_info = _code_info(current.get("code"))
    day_info = _code_info(today.get("code"))

    temp = _round(current.get("temp"))
    feels = _round(current.get("feels"), temp)
    humidity = _round(current.get("humidity"))
    tmax = _round(today.get("tmax"), temp)
    tmin = _round(today.get("tmin"), temp)
    pop = _round(today.get("pop"))
    kind = day_info.get("kind", "none")
    focus = str(intent.get("focus") or "general")
    noun = {"tomorrow": "明天", "after": "后天"}.get(day, "今天")

    if day in ("tomorrow", "after"):
        if focus == "rain":
            tail = _umbrella(pop, kind) or _advice(tmax, tmin)
            return (f"{city}{noun}{day_info['brief']}，{tmin} 到 {tmax} 度，"
                    f"降水概率 {pop}%{tail}。")
        if focus == "temp":
            # 问"冷不冷"时先给温度区间，天气现象放后面，别一上来先说下雨
            return f"{city}{noun} {tmin} 到 {tmax} 度，{day_info['brief']}{_advice(tmax, tmin)}。"
        return f"{city}{noun}{day_info['brief']}，{tmin} 到 {tmax} 度，降水概率 {pop}%{_umbrella(pop, kind)}。"

    if focus == "rain":
        lead = f"{city}现在{now_info['verb']}"
        if current.get("temp") is not None:
            lead += f"，{temp} 度"
        tail = _umbrella(pop, kind)
        if kind == "none" and pop < 35:
            tail = "，暂时不用带伞"
        return f"{lead}。今天{day_info['brief']}，降水概率 {pop}%{tail}。"

    if focus == "temp":
        lead = f"{city}现在 {temp} 度"
        if abs(feels - temp) >= 2:
            lead += f"，体感 {feels} 度"
        return f"{lead}。今天 {tmin} 到 {tmax} 度{_advice(tmax, tmin)}。"

    # general：现在 + 今天概况
    parts = [f"{city}现在{now_info['verb']}"]
    if current.get("temp") is not None:
        parts.append(f"{temp} 度")
    if abs(feels - temp) >= 2:
        parts.append(f"体感 {feels} 度")
    if _conf("detail", True) and humidity:
        parts.append(f"湿度 {humidity}%")
    head = "，".join(parts)

    today_phrase = f"今天{day_info['brief']}"
    if today.get("code") == current.get("code") or day_info["brief"] == now_info["brief"]:
        today_phrase = f"今天全天{day_info['brief']}"
    body = f"{today_phrase}，最高 {tmax} 度、最低 {tmin} 度"
    if pop:
        body += f"，降水概率 {pop}%"
    tail = _umbrella(pop, kind) or _advice(tmax, tmin)
    text = f"{head}。{body}{tail}。"
    if len(text) > 108:
        # 太长就砍掉湿度那一截，保证 TTS 一口气念完不喘
        parts = [p for p in parts if not p.startswith("湿度")]
        text = "，".join(parts) + f"。{body}{tail}。"
    return text


def slim(data: dict[str, Any]) -> dict[str, Any]:
    """给界面用的精简结构（不把整包原始数据丢给浏览器）。"""
    current = data.get("current") or {}
    daily = data.get("daily") or []
    today = daily[0] if daily else {}
    info = _code_info(current.get("code"))
    return {
        "source": data.get("source", ""),
        "cached": bool(data.get("cached")),
        "stale": bool(data.get("stale")),
        "age_s": int(data.get("age_s") or 0),
        "fetched_at": time.strftime("%H:%M", time.localtime(float(data.get("fetched") or time.time()))),
        "text": info.get("brief", ""),
        "temp": _as_float(current.get("temp")),
        "feels": _as_float(current.get("feels")),
        "humidity": _as_int(current.get("humidity")),
        "wind": wind_dir_text(current.get("wind_deg")),
        "wind_level": wind_level(current.get("wind_kmh")),
        "code": _as_int(current.get("code")),
        "tmax": _as_float(today.get("tmax")),
        "tmin": _as_float(today.get("tmin")),
        "pop": _as_int(today.get("pop")),
    }


def answer(text: str | None = None, *, intent: dict[str, Any] | None = None,
           force: bool = False) -> dict[str, Any]:
    """一站式：识别意图 → 取数 → 出文案。语音链路和界面都走这里。"""
    if intent is None:
        intent = detect(text or "")
    if intent is None:
        return {"ok": False, "error": "没听出在问天气", "text": ""}

    place = region()
    if not place["city"]:
        return {
            "ok": False,
            "error": "还没设置地区",
            "text": "我还不知道自己在哪个城市，先去控制台把地区设一下吧。",
        }

    data, err = fetch(force=force)
    if not data:
        return {"ok": False, "error": err, "text": "天气服务暂时连不上，稍后再问我一次吧。"}
    reply = compose(intent, data, place)
    return {
        "ok": True,
        "intent": intent,
        "place": place,
        "text": reply,
        "weather": slim(data),
        "warning": err,
    }


def status() -> dict[str, Any]:
    """给 /api/bootstrap 和控制台栏目用的状态摘要。"""
    place = region()
    cached = _read_cache() or {}
    data = cached.get("data") or {}
    age = int(time.time() - float(cached.get("at") or 0)) if cached.get("at") else None
    return {
        "region": place,
        "enabled": enabled(),
        "source": source_pref(),
        "ttl_minutes": ttl_minutes(),
        "cache": {
            "ok": bool(cached and cached.get("key") == _cache_key(place, source_pref())),
            "age_s": age,
            "fresh": bool(age is not None and age < ttl_seconds()),
            "fetched_at": time.strftime("%H:%M", time.localtime(float(cached.get("at") or 0))) if cached.get("at") else "",
            "weather": slim(dict(data, fetched=cached.get("at"))) if data else None,
        },
    }
