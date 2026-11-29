"""屋齡查詢與補值。

查詢順序（由準到不準）：
    1. 591 物件本身的屋齡                         source="591"
    2. 591 同社區其他物件的屋齡                    source="591_community"
    3. 實價登錄：同門牌（同號）                     source="lvr_exact"
    4. 實價登錄：門牌區段（例如 1~30號）包含本號      source="lvr_range"
    5. 實價登錄：座標半徑內（需先匯入座標）           source="lvr_nearby"
    6. 實價登錄：同路段／同巷弄                     source="lvr_road"
    7. 都查不到 → age_years = None，附 reason

只有第 1 項是刊登者填寫的值；其他都是推估值（is_estimate=True），
對外顯示時請標示為「推估屋齡」並附上資料來源。

實價登錄資料庫建立：
    1. 到 https://plvr.land.moi.gov.tw/DownloadOpenData 下載 CSV（可選多季）
       解壓縮後會有 a_lvr_land_a.csv、f_lvr_land_a.csv ... 等檔案
    2. python -m mcp_591.building_age build <CSV 資料夾>
    3. （可選）python -m mcp_591.building_age import-geo <address,lat,lng 的 CSV>
       用你自己的 geocoder 把門牌轉成座標後匯入，才能使用座標半徑查詢

資料存在 Postgres（和知識庫同一個資料庫），連線字串取自環境變數 DATABASE_URL，
也可以用 --db 或 resolve_age(db_path=...) 傳入連線字串覆寫。
注意：stdio 子行程不一定會繼承父行程的環境變數，請在 MCP 啟動設定中明確傳入 DATABASE_URL。

注意：stdio 模式下 stdout 是 MCP 的通訊管道，這個檔案（CLI 以外）不可以 print()。
"""

from __future__ import annotations

import csv
import datetime as dt
import math
import os
import re
import statistics
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import psycopg2
import psycopg2.errors
import psycopg2.extras
from psycopg2.extensions import connection as PgConnection

ATTRIBUTION_LVR = "資料來源：內政部不動產交易實價查詢服務網（政府資料開放授權條款-第1版）"

def _default_dsn() -> str | None:
    return os.environ.get("DATABASE_URL")

# 實價登錄檔名第一個字母 → 縣市
LVR_CITY_CODES: dict[str, str] = {
    "a": "台北市", "b": "台中市", "c": "基隆市", "d": "台南市", "e": "高雄市",
    "f": "新北市", "g": "宜蘭縣", "h": "桃園市", "i": "嘉義市", "j": "新竹縣",
    "k": "苗栗縣", "m": "南投縣", "n": "彰化縣", "o": "新竹市", "p": "雲林縣",
    "q": "嘉義縣", "t": "屏東縣", "u": "花蓮縣", "v": "台東縣", "w": "金門縣",
    "x": "澎湖縣", "z": "連江縣",
}

# ---------------------------------------------------------------------------
# 地址正規化
# ---------------------------------------------------------------------------

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(s: str) -> int:
    """一 → 1, 十 → 10, 十二 → 12, 二十三 → 23（夠應付「段」的數字）。"""
    if "十" in s:
        tens, _, ones = s.partition("十")
        return (_CN_DIGITS.get(tens, 1) if tens else 1) * 10 + (_CN_DIGITS.get(ones, 0) if ones else 0)
    return _CN_DIGITS.get(s, 0)


def parse_lvr_floors(raw: str | None) -> int | None:
    """實價登錄的「總樓層數」：「五層」「二十七層」→ 5、27；空白或看不懂 → None。"""
    s = unicodedata.normalize("NFKC", raw or "").strip().replace("層", "").replace("樓", "")
    if not s:
        return None
    if s.isdigit():
        n = int(s)
    else:
        n = _cn_to_int(s)
    return n if 1 <= n <= 120 else None


def parse_591_total_floors(raw) -> int | None:
    """591 的樓層字串（「3F/4F」「頂層加蓋 /5F」「3/4」「4樓/共5層」）→ 總樓層數。"""
    if raw is None:
        return None
    m = re.search(r"/\s*(?:共)?\s*(\d{1,3})\s*[F層樓]?", unicodedata.normalize("NFKC", str(raw)))
    if not m:
        return None
    n = int(m.group(1))
    return n if 1 <= n <= 120 else None


_CITY_RE = re.compile(r"^.{2,3}?[市縣]")
_DIST_RE = re.compile(r"^.{1,4}?[區鄉鎮市]")
_LI_LIN_RE = re.compile(r"^[^路街道巷弄號]{1,4}?[里村](\d+鄰)?|^\d+鄰")


def normalize_address(addr: str) -> str:
    """統一全形/半形、台/臺、段的數字寫法，去掉空白。

    注意：「100-1號」的 - 是「之」（100號之1），不是區段；只有「~」才代表區段門牌（1~30號）。
    """
    s = unicodedata.normalize("NFKC", addr or "")
    s = s.replace("臺", "台").replace("～", "~")
    s = re.sub(r"(?<=\d)[-－–—](?=\d+號)", "之", s)
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"([一二三四五六七八九十]+)段", lambda m: f"{_cn_to_int(m.group(1))}段", s)
    s = s.replace("(", "").replace(")", "")
    return s


def strip_admin(addr: str, city: str | None = None, district: str | None = None) -> str:
    """去掉開頭的縣市、行政區、里鄰，只留路段以後。"""
    s = normalize_address(addr)
    # 591 租屋的街道欄位常已含行政區（例如「信義區吳興街284巷」），組地址時會變成
    # 「台北市信義區信義區吳興街…」，所以縣市、行政區要重複剝到剝不動為止。
    prefixes = [p for p in (normalize_address(city or ""), normalize_address(district or "")) if p]
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if s.startswith(prefix):
                s = s[len(prefix):]
                changed = True
    if not city:
        s = _CITY_RE.sub("", s, count=1) if re.match(r"^.{2,3}?[市縣].{1,4}?[區鄉鎮市]", s) else s
    if not district:
        m = _DIST_RE.match(s)
        if m and not re.search(r"[路街道巷弄號段]", m.group(0)):
            s = s[m.end():]
    s = _LI_LIN_RE.sub("", s, count=1)
    return s


_ADDR_RE = re.compile(
    r"^(?P<road>.+?(?:大道|路|街|道)(?:\d+段)?)"
    r"(?:(?P<lane>\d+)巷)?"
    r"(?:(?P<alley>\d+)弄)?"
    r"(?:(?P<n1>\d+)(?:~(?P<n2>\d+))?(?:之\d+)?號)?"
)


@dataclass(frozen=True)
class AddrKey:
    road: str
    lane: str = ""
    alley: str = ""
    num_from: int | None = None
    num_to: int | None = None  # 區段門牌（1~30號）才有

    @property
    def is_range(self) -> bool:
        return self.num_to is not None and self.num_to != self.num_from

    @property
    def has_number(self) -> bool:
        return self.num_from is not None


def parse_address(addr: str, city: str | None = None, district: str | None = None) -> AddrKey | None:
    """把地址拆成 路段 / 巷 / 弄 / 號。解析不出路名時回傳 None。"""
    s = strip_admin(addr, city, district)
    m = _ADDR_RE.match(s)
    if not m:
        return None
    n1 = int(m.group("n1")) if m.group("n1") else None
    n2 = int(m.group("n2")) if m.group("n2") else None
    if n1 is not None and n2 is not None and n2 < n1:
        n1, n2 = n2, n1
    return AddrKey(road=m.group("road"), lane=m.group("lane") or "", alley=m.group("alley") or "",
                   num_from=n1, num_to=n2)


# ---------------------------------------------------------------------------
# 日期、屋齡
# ---------------------------------------------------------------------------

def parse_roc_date(raw: str | None) -> tuple[int, int] | None:
    """實價登錄的建築完成年月（民國），回傳 (西元年, 月)。

    常見格式：0870512、870512、1050512、08705、10505。
    """
    s = re.sub(r"\D", "", unicodedata.normalize("NFKC", raw or ""))
    if not s:
        return None
    cands: list[tuple[int, int]] = []
    if len(s) == 7:
        cands.append((int(s[:3]), int(s[3:5])))
    elif len(s) == 6:
        cands += [(int(s[:2]), int(s[2:4])), (int(s[:3]), int(s[3:5]))]
    elif len(s) == 5:
        cands += [(int(s[:3]), int(s[3:5])), (int(s[:2]), int(s[2:4]))]
    elif len(s) == 4:
        cands.append((int(s[:2]), int(s[2:4])))
    this_roc = dt.date.today().year - 1911
    for y, mth in cands:
        if 1 <= y <= this_roc and 1 <= mth <= 12:
            return y + 1911, mth
    return None


def age_from(year: int, month: int, today: dt.date | None = None) -> float:
    today = today or dt.date.today()
    months = (today.year - year) * 12 + (today.month - month)
    return round(max(months, 0) / 12, 1)


def parse_591_age(raw) -> float | None:
    """591 的 age 欄位：可能是 12、"12"、"12.5年"、""、"預售"。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw >= 0 else None
    m = re.search(r"\d+(?:\.\d+)?", unicodedata.normalize("NFKC", str(raw)))
    return float(m.group(0)) if m else None


# ---------------------------------------------------------------------------
# 實價登錄資料庫
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lvr (
    id SERIAL PRIMARY KEY,
    city TEXT NOT NULL,
    district TEXT NOT NULL,
    address TEXT NOT NULL,
    road TEXT NOT NULL,
    lane TEXT NOT NULL,
    alley TEXT NOT NULL,
    num_from INTEGER,
    num_to INTEGER,
    building_type TEXT,
    completed_year INTEGER NOT NULL,
    completed_month INTEGER NOT NULL,
    trade_date TEXT NOT NULL DEFAULT '',
    total_floors INTEGER,
    UNIQUE(address, completed_year, completed_month, trade_date)
);
ALTER TABLE lvr ADD COLUMN IF NOT EXISTS total_floors INTEGER;
CREATE INDEX IF NOT EXISTS idx_lvr_road ON lvr(city, district, road, lane, alley);
CREATE INDEX IF NOT EXISTS idx_lvr_address ON lvr(address);
CREATE TABLE IF NOT EXISTS geo (
    address TEXT PRIMARY KEY,
    lat DOUBLE PRECISION NOT NULL,
    lng DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_geo_latlng ON geo(lat, lng);
"""


def _connect(dsn: str | None = None) -> PgConnection:
    dsn = dsn or _default_dsn()
    if not dsn:
        raise RuntimeError("缺少 DATABASE_URL（或 --db 連線字串）")
    return psycopg2.connect(dsn)


def _cur(conn: PgConnection):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _ensure_schema(conn: PgConnection) -> None:
    with conn.cursor() as cur:
        cur.execute(_SCHEMA)
    conn.commit()


def _norm_city(city: str | None) -> str:
    return normalize_address(city or "")


def build_lvr_db(csv_dir: Path | str, dsn: str | None = None) -> dict:
    """匯入實價登錄 CSV（*_lvr_land_a.csv 買賣、*_lvr_land_c.csv 租賃）。

    預售屋（_b）沒有建築完成年月，略過。可重複執行，重複資料會被忽略。
    """
    csv_dir = Path(csv_dir)
    conn = _connect(dsn)
    _ensure_schema(conn)
    cur = conn.cursor()

    files = sorted(
        p for p in csv_dir.rglob("*.csv")
        if re.match(r"^[a-z]_lvr_land_[ac]\.csv$", p.name, re.I)
    )
    stats = {"files": len(files), "rows_read": 0, "rows_inserted": 0, "rows_updated": 0,
             "skipped": 0, "floors_parsed": 0}
    for path in files:
        city = LVR_CITY_CODES.get(path.name[0].lower())
        if not city:
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            batch: dict[tuple, tuple] = {}  # 同一批內相同唯一鍵只留一筆（ON CONFLICT DO UPDATE 不允許同批重複）
            for row in reader:
                stats["rows_read"] += 1
                address = (row.get("土地位置建物門牌") or "").strip()
                district = normalize_address(row.get("鄉鎮市區") or "")
                completed = parse_roc_date(row.get("建築完成年月"))
                # 第二列是英文欄位名稱，或純土地交易，都會在這裡被濾掉
                if not address or not district or not completed:
                    stats["skipped"] += 1
                    continue
                key = parse_address(address, city, district)
                if key is None or not key.has_number:
                    stats["skipped"] += 1
                    continue
                floors = parse_lvr_floors(row.get("總樓層數"))
                if floors is not None:
                    stats["floors_parsed"] += 1
                norm_addr = normalize_address(address)
                trade = (row.get("交易年月日") or "").strip()
                batch[(norm_addr, completed[0], completed[1], trade)] = (
                    _norm_city(city), district, norm_addr,
                    key.road, key.lane, key.alley, key.num_from, key.num_to,
                    (row.get("建物型態") or "").strip(),
                    completed[0], completed[1], trade, floors,
                )
            if batch:
                # execute_values 回傳 RETURNING 的列數 = 實際新增筆數（重複的被 DO NOTHING 略過）
                # 新資料：新增；已存在的列：只在總樓層數不同時更新（舊資料匯入時沒有這欄）。
                # xmax = 0 表示這列是新插入的，否則是更新。
                res = psycopg2.extras.execute_values(
                    cur,
                    "INSERT INTO lvr (city, district, address, road, lane, alley,"
                    " num_from, num_to, building_type, completed_year, completed_month, trade_date,"
                    " total_floors) VALUES %s"
                    " ON CONFLICT (address, completed_year, completed_month, trade_date)"
                    " DO UPDATE SET total_floors = EXCLUDED.total_floors"
                    " WHERE lvr.total_floors IS DISTINCT FROM EXCLUDED.total_floors"
                    " RETURNING (xmax = 0)",
                    list(batch.values()), page_size=2000, fetch=True,
                )
                n_new = sum(1 for r in res if r[0])
                stats["rows_inserted"] += n_new
                stats["rows_updated"] += len(res) - n_new
            conn.commit()
    cur.close()
    conn.close()
    stats["db"] = "postgres"
    return stats


def import_geo(csv_path: Path | str, dsn: str | None = None) -> dict:
    """匯入門牌座標：CSV 欄位 address,lat,lng（address 要和實價登錄的門牌一致）。"""
    conn = _connect(dsn)
    _ensure_schema(conn)
    rows = []
    with Path(csv_path).open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            try:
                rows.append((normalize_address(row["address"]), float(row["lat"]), float(row["lng"])))
            except (KeyError, ValueError):
                continue
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO geo (address, lat, lng) VALUES %s"
            " ON CONFLICT (address) DO UPDATE SET lat = EXCLUDED.lat, lng = EXCLUDED.lng",
            rows, page_size=2000,
        )
    conn.commit()
    conn.close()
    return {"imported": len(rows), "db": "postgres"}


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------

def _summarize(rows: list[dict], source: str, match_level: str,
               *, tight: float, loose: float, extra_note: str = "") -> dict | None:
    """把多筆實價登錄紀錄彙整成一個推估值。

    同一門牌的多次交易只算一次（取最新一筆交易的完工年月），避免熱門門牌主導中位數。
    tight / loose：屋齡範圍在 tight 年內 → medium 以上；超過 loose 年 → 不給單一值。
    """
    latest: dict[str, dict] = {}
    for r in rows:
        prev = latest.get(r["address"])
        if prev is None or (r["trade_date"] or "") > (prev["trade_date"] or ""):
            latest[r["address"]] = r
    if not latest:
        return None

    ages = sorted(age_from(r["completed_year"], r["completed_month"]) for r in latest.values())
    median = round(statistics.median(ages), 1)
    spread = ages[-1] - ages[0]

    if spread <= 1:
        confidence = "high" if match_level == "exact_address" else "medium"
    elif spread <= tight:
        confidence = "medium" if match_level in ("exact_address", "address_range") else "low"
    else:
        confidence = "low"

    samples = sorted(latest.values(), key=lambda r: (r["completed_year"], r["completed_month"]))
    mid = samples[len(samples) // 2]
    # 樣本由舊到新平均抽出最多 5 筆（不是只取最舊的 5 筆），才看得出整體分布
    n = len(samples)
    pick = sorted({round(i * (n - 1) / 4) for i in range(5)}) if n > 5 else list(range(n))
    shown = [samples[i] for i in pick]
    result = {
        "age_years": median if spread <= loose else None,
        "is_estimate": True,
        "completed": f"{mid['completed_year']}-{mid['completed_month']:02d}" if spread <= 1 else None,
        "source": source,
        "match_level": match_level,
        "confidence": confidence,
        "age_range": [ages[0], ages[-1]],
        "sample_size": len(latest),
        "samples": [
            {
                "address": r["address"],
                "completed": f"{r['completed_year']}-{r['completed_month']:02d}",
                "building_type": r["building_type"],
                "total_floors": r.get("total_floors"),
            }
            for r in shown
        ],
        "samples_note": (f"從 {n} 筆中依屋齡由舊到新平均抽出 {len(shown)} 筆，不是全部" if n > len(shown) else None),
        "attribution": ATTRIBUTION_LVR,
    }
    notes = []
    if result["age_years"] is None:
        notes.append(f"範圍內屋齡差距 {spread:.0f} 年，無法給出單一推估值，僅提供範圍")
    if extra_note:
        notes.append(extra_note)
    if notes:
        result["note"] = "；".join(notes)
    return result


MIN_BUILDINGS = 3  # 篩選後至少要有幾棟建物，否則放棄篩選（樣本太少不可靠）


def _building_key(r: dict) -> tuple:
    return (r["lane"], r["alley"], r["num_from"], r["num_to"])


def _type_class(total_floors: int) -> str:
    """實價登錄建物型態的定義：公寓＝5 樓含以下無電梯；華廈＝10 層含以下有電梯；住宅大樓＝11 層以上。"""
    return "公寓" if total_floors <= 5 else "華廈" if total_floors <= 10 else "住宅大樓"


def narrow_by_floors(rows: list[dict], total_floors: int | None) -> tuple[list[dict], dict | None]:
    """同路段樣本太雜時，用 591 的總樓層數縮小範圍。

    第一層：總樓層數相同；第二層：建物型態同一類（依總樓層推）。
    篩完不到 MIN_BUILDINGS 棟就不篩，回傳原樣本。第二個回傳值說明有沒有篩、怎麼篩。
    """
    if not total_floors or not rows:
        return rows, None
    total_b = len({_building_key(r) for r in rows})
    same = [r for r in rows if r.get("total_floors") == total_floors]
    if len({_building_key(r) for r in same}) >= MIN_BUILDINGS:
        return same, {"method": "same_total_floors", "total_floors": total_floors,
                      "buildings_kept": len({_building_key(r) for r in same}), "buildings_before": total_b}
    cls = _type_class(total_floors)
    typed = [r for r in rows if str(r.get("building_type") or "").startswith(cls)]
    if len({_building_key(r) for r in typed}) >= MIN_BUILDINGS:
        return typed, {"method": "same_building_type", "building_type": cls, "total_floors": total_floors,
                       "buildings_kept": len({_building_key(r) for r in typed}), "buildings_before": total_b}
    info = {"method": "none", "total_floors": total_floors,
            "reason": f"依總樓層 {total_floors} 層或型態「{cls}」篩選後不足 {MIN_BUILDINGS} 棟，未篩選",
            "buildings_before": total_b}
    # 樣本組成：依建物型態統計棟數；總樓層與此物件相差 3 層以上的視為型態不同
    by_building: dict[tuple, dict] = {}
    for r in rows:
        by_building.setdefault(_building_key(r), r)
    mix: dict[str, int] = {}
    far = known = 0
    for r in by_building.values():
        t = re.split(r"[（(]", str(r.get("building_type") or "未標示"))[0] or "未標示"
        mix[t] = mix.get(t, 0) + 1
        if r.get("total_floors"):
            known += 1
            if abs(r["total_floors"] - total_floors) >= 3:
                far += 1
    info["sample_mix"] = dict(sorted(mix.items(), key=lambda kv: -kv[1]))
    if known and far / known > 0.5:
        info["mismatch"] = (f"同路段 {total_b} 棟中，有 {far} 棟的總樓層與此物件（{total_floors} 層）相差 3 層以上，"
                            "樣本以不同型態的建物為主，參考價值有限")
    return rows, info


def _floor_note(info: dict | None) -> str:
    if not info:
        return ""
    if info["method"] == "same_total_floors":
        return (f"已用 591 刊登的總樓層數（{info['total_floors']} 層）篩選同路段建物："
                f"{info['buildings_before']} 棟縮小為 {info['buildings_kept']} 棟")
    if info["method"] == "same_building_type":
        return (f"已依 591 總樓層（{info['total_floors']} 層）推得建物型態為「{info['building_type']}」，"
                f"篩選同路段建物：{info['buildings_before']} 棟縮小為 {info['buildings_kept']} 棟")
    return "；".join(x for x in (info["reason"], info.get("mismatch")) if x)


def _fetch(conn: PgConnection, sql: str, params=None) -> list[dict]:
    with _cur(conn) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def lookup_lvr_by_address(conn: PgConnection, address: str,
                          city: str | None, district: str | None,
                          total_floors: int | None = None) -> dict | None:
    key = parse_address(address, city, district)
    if key is None:
        return None
    where = "road = %s AND lane = %s AND alley = %s"
    params: list = [key.road, key.lane, key.alley]
    if city:
        where += " AND city = %s"
        params.append(_norm_city(city))
    if district:
        where += " AND district = %s"
        params.append(normalize_address(district))
    rows = _fetch(conn, f"SELECT * FROM lvr WHERE {where}", params)
    lane_fallback = False
    if not rows and (key.lane or key.alley):
        # 巷弄內沒有登記資料：退回同一條路（含各巷弄）。範圍通常較寬，信心一律 low。
        where2 = "road = %s"
        params2: list = [key.road]
        if city:
            where2 += " AND city = %s"
            params2.append(_norm_city(city))
        if district:
            where2 += " AND district = %s"
            params2.append(normalize_address(district))
        rows = _fetch(conn, f"SELECT * FROM lvr WHERE {where2}", params2)
        lane_fallback = True
    if not rows:
        return None
    if lane_fallback:
        rows, finfo = narrow_by_floors(rows, total_floors)
        note = "巷弄內查無實價登錄資料，改用同一條路（含各巷弄）推估，範圍可能很寬"
        res = _summarize(rows, "lvr_road", "same_road", tight=3, loose=5,
                         extra_note="；".join(x for x in (note, _floor_note(finfo)) if x))
        if res:
            res["confidence"] = "low"
            if finfo:
                res["floor_filter"] = finfo
        return res

    if key.has_number:
        n = key.num_from
        exact = [r for r in rows if r["num_to"] is None and r["num_from"] == n]
        if exact:
            return _summarize(exact, "lvr_exact", "exact_address", tight=3, loose=5)
        in_range = [r for r in rows if r["num_to"] is not None and r["num_from"] <= n <= r["num_to"]]
        if in_range:
            # 區段門牌只能確定在同一段號碼內，一個區段可能涵蓋好幾棟
            return _summarize(in_range, "lvr_range", "address_range", tight=3, loose=10,
                              extra_note="實價登錄門牌為區段（例如 1~30號），可能涵蓋多棟建物")

    level = "same_alley" if key.alley else "same_lane" if key.lane else "same_road"
    rows, finfo = narrow_by_floors(rows, total_floors)
    note = "591 地址沒有門牌號碼或查無同號資料，以同路段／巷弄推估"
    res = _summarize(rows, "lvr_road", level, tight=3, loose=5,
                     extra_note="；".join(x for x in (note, _floor_note(finfo)) if x))
    if res and finfo:
        res["floor_filter"] = finfo
    return res


def lookup_lvr_by_coordinate(conn: PgConnection, lat: float, lng: float,
                             radius_m: float) -> dict | None:
    if not _fetch(conn, "SELECT 1 FROM geo LIMIT 1"):
        return None
    dlat = radius_m / 111_320
    dlng = radius_m / (111_320 * max(math.cos(math.radians(lat)), 0.01))
    rows = _fetch(
        conn,
        "SELECT lvr.*, geo.lat AS g_lat, geo.lng AS g_lng FROM geo"
        " JOIN lvr ON lvr.address = geo.address"
        " WHERE geo.lat BETWEEN %s AND %s AND geo.lng BETWEEN %s AND %s",
        (lat - dlat, lat + dlat, lng - dlng, lng + dlng),
    )
    rows = [r for r in rows if _haversine_m(lat, lng, r["g_lat"], r["g_lng"]) <= radius_m]
    if not rows:
        return None
    res = _summarize(rows, "lvr_nearby", "nearby", tight=3, loose=5,
                     extra_note=f"以座標 {radius_m:.0f}m 內實價登錄資料推估；591 座標可能經過模糊化")
    if res and res["confidence"] == "high":
        res["confidence"] = "medium"
    return res


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# 591 同社區回推
# ---------------------------------------------------------------------------

# 同一個社區的結果短時間內重複使用：前 10 筆物件常常有好幾間在同一社區，不要每間都重打 591
_COMMUNITY_CACHE: dict[tuple, tuple[float, dict | None]] = {}
_COMMUNITY_TTL_S = 3600


def lookup_591_community(client, region_id: int, section_ids: list[int], community: str,
                         exclude_post_id: str | None = None, max_details: int = 5,
                         budget_s: float = 20.0) -> dict | None:
    """用社區名稱搜尋 591，從同社區其他物件取屋齡。

    先看列表裡有沒有屋齡欄位；沒有才逐筆打詳細頁（最多 max_details 筆，避免大量請求）。
    budget_s：整個查詢的時間上限。client 每個請求有自己的 timeout，這裡再加總量上限，
    避免連續幾次逾時把工具拖到好幾十秒。
    """
    if not community:
        return None
    cache_key = (region_id, tuple(section_ids), community)
    hit = _COMMUNITY_CACHE.get(cache_key)
    if hit and time.monotonic() - hit[0] < _COMMUNITY_TTL_S:
        return hit[1]

    t_end = time.monotonic() + budget_s
    resp = client.search_sale(region_id=region_id, section_ids=section_ids,
                              keywords=community, page_size=30)
    listings = [h for h in resp.get("data", []) if "post_id" in h]
    exclude = str(exclude_post_id or "").lstrip("S")

    ages: list[float] = []
    used: list[str] = []
    checked = 0
    for h in listings:
        if time.monotonic() > t_end:
            break
        pid = str(h["post_id"]).lstrip("S")
        if pid == exclude:
            continue
        # 列表欄位名稱不固定，先試列表、再打詳細頁
        age = parse_591_age(h.get("houseage") or h.get("age"))
        same_community = (h.get("community_name") or h.get("casesname")) == community
        if age is None or not same_community:
            if checked >= max_details:
                continue
            checked += 1
            try:
                d = (client.get_sale_detail(pid) or {}).get("data") or {}
            except Exception:
                continue
            if not isinstance(d, dict) or d.get("casesname") != community:
                continue
            age = parse_591_age(d.get("age"))
        if age is not None:
            ages.append(age)
            used.append(pid)

    result = _community_result(ages, used, community)
    _COMMUNITY_CACHE[cache_key] = (time.monotonic(), result)
    return result


def _community_result(ages: list[float], used: list[str], community: str) -> dict | None:
    if not ages:
        return None
    ages = sorted(ages)
    spread = ages[-1] - ages[0]
    median = round(statistics.median(ages), 1)
    # 同社區屋齡應該一致；差很多代表社區名稱撞名或有人填錯
    if spread <= 1:
        confidence = "high" if len(ages) >= 2 else "medium"
    elif spread <= 3:
        confidence = "medium"
    else:
        confidence = "low"
    return {
        "age_years": median if spread <= 5 else None,
        "is_estimate": True,
        "completed": None,
        "source": "591_community",
        "match_level": "same_community",
        "confidence": confidence,
        "age_range": [ages[0], ages[-1]],
        "sample_size": len(ages),
        "samples": [{"post_id": p} for p in used[:5]],
        "note": f"依 591 同社區「{community}」其他物件刊登的屋齡推估",
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

_CONF_RANK = {"high": 3, "medium": 2, "low": 1}


def resolve_age(
    *,
    listed_age=None,
    address: str | None = None,
    city: str | None = None,
    district: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    radius_m: float = 50,
    community_lookup=None,
    db_path: str | None = None,  # Postgres 連線字串；預設取 DATABASE_URL
    total_floors: int | None = None,  # 591 刊登的總樓層數；用來縮小「同路段」樣本
) -> dict:
    """依序嘗試各來源，回傳第一個「高可信度」結果；都不夠高時回傳最好的那個。

    community_lookup：無參數的 callable，回傳 lookup_591_community 的結果（可為 None）。
    用 callable 是為了只有在需要時才打 591 API。
    """
    tried: list[str] = []

    age = parse_591_age(listed_age)
    if age is not None:
        return {
            "age_years": age,
            "is_estimate": False,
            "completed": None,
            "source": "591",
            "match_level": "listing",
            "confidence": "high",
            "note": "591 刊登者填寫的屋齡（通常抄自謄本，但未經驗證）",
        }
    tried.append("591：屋齡空白")

    candidates: list[dict] = []

    def consider(res: dict | None, label: str) -> bool:
        if res is None:
            tried.append(f"{label}：查無資料")
            return False
        candidates.append(res)
        tried.append(f"{label}：{res['confidence']}")
        return res["confidence"] == "high" and res.get("age_years") is not None

    if community_lookup is not None:
        try:
            if consider(community_lookup(), "591 同社區"):
                return _finish(candidates[-1], tried)
        except Exception as e:  # 591 擋請求或逾時時，不要讓整個工具失敗
            tried.append(f"591 同社區：錯誤 {type(e).__name__}")

    dsn = db_path or _default_dsn()
    conn = None
    if not dsn:
        tried.append("實價登錄：缺少環境變數 DATABASE_URL")
    else:
        try:
            conn = _connect(dsn)
        except psycopg2.Error as e:
            tried.append(f"實價登錄：無法連線資料庫（{type(e).__name__}）")
    if conn is not None:
        try:
            if address:
                if consider(lookup_lvr_by_address(conn, address, city, district, total_floors), "實價登錄門牌"):
                    return _finish(candidates[-1], tried)
            if lat is not None and lng is not None:
                consider(lookup_lvr_by_coordinate(conn, float(lat), float(lng), radius_m),
                         f"實價登錄座標 {radius_m:.0f}m")
        except psycopg2.errors.UndefinedTable:
            tried.append("實價登錄：資料表不存在，請先執行 build")
        except psycopg2.Error as e:
            tried.append(f"實價登錄：查詢錯誤（{type(e).__name__}）")
        finally:
            conn.close()

    usable = [c for c in candidates if c.get("age_years") is not None]
    if usable:
        best = max(usable, key=lambda c: (_CONF_RANK[c["confidence"]], -_spread(c)))
        return _finish(best, tried)
    if candidates:  # 只有範圍、沒有單一值
        return _finish(min(candidates, key=_spread), tried)
    return {
        "age_years": None,
        "is_estimate": False,
        "completed": None,
        "source": None,
        "match_level": None,
        "confidence": None,
        "reason": "所有來源都查不到屋齡",
        "tried": tried,
    }


def _spread(c: dict) -> float:
    r = c.get("age_range") or [0, 0]
    return r[1] - r[0]


def _finish(res: dict, tried: list[str]) -> dict:
    return {**res, "tried": tried}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _main(argv: list[str]) -> int:
    import argparse
    import json

    p = argparse.ArgumentParser(prog="python -m mcp_591.building_age")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="匯入實價登錄 CSV")
    b.add_argument("csv_dir")
    b.add_argument("--db", default=None, help="Postgres 連線字串，預設取 DATABASE_URL")

    g = sub.add_parser("import-geo", help="匯入門牌座標（address,lat,lng）")
    g.add_argument("csv_path")
    g.add_argument("--db", default=None)

    q = sub.add_parser("query", help="測試查詢")
    q.add_argument("--address")
    q.add_argument("--city")
    q.add_argument("--district")
    q.add_argument("--lat", type=float)
    q.add_argument("--lng", type=float)
    q.add_argument("--radius", type=float, default=50)
    q.add_argument("--floors", type=int, default=None, help="總樓層數（591 的 /N F），用來縮小同路段樣本")
    q.add_argument("--db", default=None)

    a = p.parse_args(argv)
    if a.cmd == "build":
        out = build_lvr_db(a.csv_dir, a.db)
    elif a.cmd == "import-geo":
        out = import_geo(a.csv_path, a.db)
    else:
        out = resolve_age(address=a.address, city=a.city, district=a.district,
                          lat=a.lat, lng=a.lng, radius_m=a.radius, db_path=a.db,
                          total_floors=a.floors)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
