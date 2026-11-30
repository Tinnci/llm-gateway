"""Deterministic local clock, season, Chinese lunar calendar & 24 solar terms."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
import math
import re

from .confidence import is_clock_time_query

_CST = timezone(timedelta(hours=8))
_LUNAR_MONTH_NAMES = (
    "正月",
    "二月",
    "三月",
    "四月",
    "五月",
    "六月",
    "七月",
    "八月",
    "九月",
    "十月",
    "冬月",
    "腊月",
)
_LUNAR_DAY_NAMES = (
    "初一",
    "初二",
    "初三",
    "初四",
    "初五",
    "初六",
    "初七",
    "初八",
    "初九",
    "初十",
    "十一",
    "十二",
    "十三",
    "十四",
    "十五",
    "十六",
    "十七",
    "十八",
    "十九",
    "二十",
    "廿一",
    "廿二",
    "廿三",
    "廿四",
    "廿五",
    "廿六",
    "廿七",
    "廿八",
    "廿九",
    "三十",
)
_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_SOLAR_TERM_NAMES = (
    ("春分", 0),
    ("清明", 15),
    ("谷雨", 30),
    ("立夏", 45),
    ("小满", 60),
    ("芒种", 75),
    ("夏至", 90),
    ("小暑", 105),
    ("大暑", 120),
    ("立秋", 135),
    ("处暑", 150),
    ("白露", 165),
    ("秋分", 180),
    ("寒露", 195),
    ("霜降", 210),
    ("立冬", 225),
    ("小雪", 240),
    ("大雪", 255),
    ("冬至", 270),
    ("小寒", 285),
    ("大寒", 300),
    ("立春", 315),
    ("雨水", 330),
    ("惊蛰", 345),
)

_PREV_TURN_TIME_RE = re.compile(
    r"(?:上一个|上一轮|上次|刚才那次|之前).{0,6}(?:对话|聊天|交流|说话|问题).{0,4}(?:时间|几点|什么时候)|"
    r"上一个对话的时间"
)
_SOLAR_TERM_RE = re.compile(r"(节气)")
_LUNAR_QUERY_RE = re.compile(r"(?:农历|阴历|初几)")
_QUESTION_CUE_RE = re.compile(r"(什么|多少|几|哪|吗|\?|？)")
_SEASON_QUERY_RE = re.compile(r"(?:现在|当前|目前|今天).{0,4}(?:是什么|什么|哪个)?季节")
_CLOCK_EXCLUDE_RE = re.compile(
    r"(总督|总统|总理|首相|州长|天气|预报|假期|节气|农历|阴历|"
    r"计时器|闹钟|提醒|几点开|几点关|几点睡|明天|昨天|后天|前天)"
)


def _jd(dt_utc: datetime) -> float:
    return dt_utc.timestamp() / 86400.0 + 2440587.5


def _sun_lon(jd: float) -> float:
    """Mean-to-apparent solar ecliptic longitude in degrees (Meeus Ch. 25)."""
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + 36000.76983 * t + 0.0003032 * t * t) % 360.0
    m = math.radians((357.52911 + 35999.05029 * t - 0.0001537 * t * t) % 360.0)
    c = (
        (1.914602 - 0.004817 * t - 0.000014 * t * t) * math.sin(m)
        + (0.019993 - 0.000101 * t) * math.sin(2 * m)
        + 0.000289 * math.sin(3 * m)
    )
    omega = math.radians(125.04 - 1934.136 * t)
    return (l0 + c - 0.00569 - 0.00478 * math.sin(omega)) % 360.0


def _moon_lon(jd: float) -> float:
    """Lunar apparent ecliptic longitude in degrees."""
    t = (jd - 2451545.0) / 36525.0
    lp = (218.3164477 + 481267.88123421 * t) % 360.0
    d = math.radians((297.8501921 + 445267.1114034 * t) % 360.0)
    m = math.radians((357.5291092 + 35999.0502909 * t) % 360.0)
    mp = math.radians((134.9633964 + 477198.8675055 * t) % 360.0)
    f = math.radians((93.2720950 + 483202.0175233 * t) % 360.0)
    sigma = (
        6.288774 * math.sin(mp)
        + 1.274027 * math.sin(2 * d - mp)
        + 0.658314 * math.sin(2 * d)
        + 0.213618 * math.sin(2 * mp)
        - 0.185116 * math.sin(m)
        - 0.114332 * math.sin(2 * f)
    )
    return (lp + sigma) % 360.0


def _new_moon_jd(approx_jd: float) -> float:
    jd = approx_jd
    for _ in range(10):
        diff = (_moon_lon(jd) - _sun_lon(jd) + 180.0) % 360.0 - 180.0
        jd -= diff / 12.190749
    return jd


def _jd_to_cst_date(jd: float) -> date:
    ts = (jd - 2440587.5) * 86400.0
    return datetime.fromtimestamp(ts, tz=UTC).astimezone(_CST).date()


def _solar_term_jd(year: int, lon_deg: int) -> float:
    # Approximate day-of-year around March 20 (0 deg): +1 day per ~0.9856 deg
    approx_days = (lon_deg % 360) / 360.0 * 365.2422
    base = datetime(year, 3, 21, 0, 0, tzinfo=UTC) + timedelta(days=approx_days)
    if base.year > year:
        base = datetime(year - 1, 3, 21, 0, 0, tzinfo=UTC) + timedelta(days=approx_days)
    jd = _jd(base)
    for _ in range(8):
        diff = (_sun_lon(jd) - lon_deg + 180.0) % 360.0 - 180.0
        jd -= diff / 0.9856
    return jd


def solar_terms_for_year(year: int) -> list[tuple[str, date]]:
    """Return sorted [(name, cst_date), ...] for all 24 solar terms in *year*."""
    items = [(name, _jd_to_cst_date(_solar_term_jd(year, deg))) for name, deg in _SOLAR_TERM_NAMES]
    items.sort(key=lambda pair: pair[1])
    return items


def gregorian_to_lunar(d: date) -> tuple[int, int, int, bool]:
    """Convert Gregorian *date* to Chinese lunar (year, month, day, is_leap) under GB/T 33661-2017."""

    def ws_date(year: int) -> tuple[float, date]:
        jd = _solar_term_jd(year, 270)
        return jd, _jd_to_cst_date(jd)

    ws_prev_jd, ws_prev_d = ws_date(d.year - 1)
    ws_curr_jd, ws_curr_d = ws_date(d.year)
    if d >= ws_curr_d:
        ws0_jd, ws0_d = ws_curr_jd, ws_curr_d
        ws1_jd, ws1_d = ws_date(d.year + 1)
    else:
        ws0_jd, ws0_d = ws_prev_jd, ws_prev_d
        ws1_jd, ws1_d = ws_curr_jd, ws_curr_d

    nm = _new_moon_jd(ws0_jd)
    while _jd_to_cst_date(nm) > ws0_d:
        nm = _new_moon_jd(nm - 29.53059)

    nm_list: list[tuple[float, date]] = []
    cur = nm
    for _ in range(17):
        cur_d = _jd_to_cst_date(cur)
        nm_list.append((cur, cur_d))
        if cur_d > ws1_d and len(nm_list) >= 14:
            break
        cur = _new_moon_jd(cur + 29.53059)

    idx0 = max(i for i, (_, dt_s) in enumerate(nm_list) if dt_s <= ws0_d)
    idx1 = max(i for i, (_, dt_s) in enumerate(nm_list) if dt_s <= ws1_d)
    sui = nm_list[idx0 : idx1 + 1]
    has_leap = (len(sui) - 1) == 13

    zq_dates: set[date] = set()
    for step in range(14):
        deg = (270 + step * 30) % 360
        jd_z = ws0_jd + step * 30.4368
        for _ in range(8):
            diff = (_sun_lon(jd_z) - deg + 180.0) % 360.0 - 180.0
            jd_z -= diff / 0.9856
        zq_dates.add(_jd_to_cst_date(jd_z))

    leap_seen = False
    m_num = 11
    results: list[tuple[int, int, bool]] = []
    for i in range(len(sui) - 1):
        s_d = sui[i][1]
        e_d = sui[i + 1][1]
        has_zq = any(s_d <= zd < e_d for zd in zq_dates)
        if has_leap and not leap_seen and i > 0 and not has_zq:
            leap_seen = True
            prev_m = results[-1][1]
            results.append((ws0_d.year if prev_m >= 11 else ws0_d.year + 1, prev_m, True))
        else:
            if m_num == 13:
                m_num = 1
            l_yr = ws0_d.year if (i <= 2 and m_num >= 11) else ws0_d.year + 1
            results.append((l_yr, m_num, False))
            m_num += 1

    target_idx = max(i for i, (_, dt_s) in enumerate(sui[:-1]) if dt_s <= d)
    ly, lm, is_leap = results[target_idx]
    ld = (d - sui[target_idx][1]).days + 1
    return ly, lm, ld, is_leap


def format_lunar_date(d: date) -> str:
    """Format *d* as Chinese lunar month+day, e.g. '十月廿一'."""
    _ly, lm, ld, is_leap = gregorian_to_lunar(d)
    prefix = "闰" if is_leap else ""
    m_str = _LUNAR_MONTH_NAMES[(lm - 1) % 12]
    d_str = _LUNAR_DAY_NAMES[max(0, min(29, ld - 1))]
    return f"{prefix}{m_str}{d_str}"


def nearest_solar_term(d: date) -> tuple[str, date, str, str | None, date | None]:
    """Return (nearest_name, nearest_date, nearest_lunar, next_name, next_date)."""
    candidates = [
        *solar_terms_for_year(d.year - 1),
        *solar_terms_for_year(d.year),
        *solar_terms_for_year(d.year + 1),
    ]
    best_name, best_date = min(
        candidates,
        key=lambda item: (abs((item[1] - d).days), 0 if item[1] >= d else 1),
    )
    next_item = next(((n, dt) for n, dt in candidates if dt > d), None)
    return (
        best_name,
        best_date,
        format_lunar_date(best_date),
        next_item[0] if next_item else None,
        next_item[1] if next_item else None,
    )


def season_for_date(d: date) -> str:
    """Return the Chinese meteorological/solar-term season for *d*."""
    terms = dict(solar_terms_for_year(d.year))
    if d < terms.get("立春", date(d.year, 2, 4)):
        return "冬季"
    if d < terms.get("立夏", date(d.year, 5, 5)):
        return "春季"
    if d < terms.get("立秋", date(d.year, 8, 7)):
        return "夏季"
    if d < terms.get("立冬", date(d.year, 11, 7)):
        return "秋季"
    return "冬季"


def _format_elapsed_zh(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}秒"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}分{rem}秒" if rem else f"{mins}分钟"
    hrs, m = divmod(mins, 60)
    return f"{hrs}小时{m}分" if m else f"{hrs}小时"


def try_answer_local_time_calendar(
    text: str,
    now_dt: datetime,
    *,
    prev_turn_dt: datetime | None = None,
) -> str | None:
    """Deterministically answer clock, season, lunar date, solar term, and prev-turn queries."""
    value = str(text or "").strip()
    if not value:
        return None

    local_now = now_dt.astimezone(_CST) if now_dt.tzinfo else now_dt.replace(tzinfo=_CST)
    today = local_now.date()

    if _PREV_TURN_TIME_RE.search(value):
        if prev_turn_dt is None:
            return "这是本轮新对话的开始，暂时没有更早的对话时间记录。"
        prev_local = (
            prev_turn_dt.astimezone(_CST)
            if prev_turn_dt.tzinfo
            else prev_turn_dt.replace(tzinfo=_CST)
        )
        elapsed = _format_elapsed_zh((local_now - prev_local).total_seconds())
        return f"你上一个对话是在{prev_local.strftime('%H:%M:%S')}，大约{elapsed}前。"

    if _SOLAR_TERM_RE.search(value) and not any(
        w in value for w in ("天气", "预报", "有哪些", "介绍", "科普")
    ):
        name, dt_val, lunar_str, next_name, next_dt = nearest_solar_term(today)
        msg = f"离得最近的一个节气是{name}，公历{dt_val.month}月{dt_val.day}日，农历{lunar_str}。"
        if next_name and next_dt and next_name != name:
            msg = (
                f"离得最近的一个节气是{name}，公历{dt_val.month}月{dt_val.day}日，农历{lunar_str}；"
                f"下一个节气是{next_name}，在{next_dt.month}月{next_dt.day}日。"
            )
        return msg

    if (
        _LUNAR_QUERY_RE.search(value)
        and _QUESTION_CUE_RE.search(value)
        and not any(
            w in value
            for w in ("明天", "昨天", "后天", "前天", "明年", "去年", "生日", "春节", "中秋", "端午")
        )
    ):
        return (
            f"今天是公历{today.year}年{today.month}月{today.day}日，"
            f"农历{format_lunar_date(today)}。"
        )

    if _SEASON_QUERY_RE.search(value):
        return f"今天是{today.year}年{today.month}月{today.day}日，现在是{season_for_date(today)}。"

    if is_clock_time_query(value) and not _CLOCK_EXCLUDE_RE.search(value):
        wd = _WEEKDAYS_ZH[today.weekday()]
        lunar_str = format_lunar_date(today)
        if any(w in value for w in ("几点", "时间", "time")):
            return (
                f"现在是{local_now.strftime('%H:%M')}，"
                f"{today.year}年{today.month}月{today.day}日星期{wd}，农历{lunar_str}。"
            )
        return (
            f"今天是{today.year}年{today.month}月{today.day}日星期{wd}，农历{lunar_str}。"
        )

    return None
