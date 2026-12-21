#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
印尼 CPO 参考价(Harga Referensi)测算面板生成器
--------------------------------------------------
运行： python3 scripts/build_dashboard.py
输出： cpo_reference_dashboard/dashboard.html （自包含单文件面板）

数据来源：
  - Bappebti 每日交易所价格（ICDX CPO 期货、鹿特丹 CPO 远期）
  - GIMNI 历史 HR / BK / PE（源自 Kepmendag JDIH）
  - open.er-api.com 汇率
  - 马来西亚 FCPO：新浪财经逐日收盘（主），data/fcpo_manual.csv（date,close_myr）可覆盖
  - 汇率：新浪财经历史汇率日线，取观察窗均值（印尼侧官方口径）
"""

import os
import re
import json
import csv
import html
import urllib.request
import urllib.error
from datetime import date, timedelta, datetime, timezone
from pathlib import Path

# GitHub Actions runner 使用 UTC；对外展示与"今天"判定固定用北京时间
CN_TZ = timezone(timedelta(hours=8))
def now_cn():
    return datetime.now(CN_TZ)

# CI 中 git checkout 会把缓存文件 mtime 重置为检出时刻，导致基于 mtime 的
# "新鲜"判断永远成立、数据被冻结。设置 CPO_FORCE_REFRESH=1 强制回源。
FORCE_REFRESH = os.environ.get("CPO_FORCE_REFRESH", "0") == "1"

BASE = Path(__file__).resolve().parent.parent
DATA_DIR = BASE / "data"
OUT_HTML = BASE / "index.html"
DATA_JSON = DATA_DIR / "dashboard_data.json"
FCPO_MANUAL = DATA_DIR / "fcpo_manual.csv"
GIMNI_CACHE = DATA_DIR / "gimni_cpo.csv"
ARCHIVE_JSON = DATA_DIR / "estimate_archive.json"

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125 Safari/537.36"}

# ---------------- 法规常量 ----------------
# PMK 38/2024 jo. PMK 68/2025 Lampiran C：CPO 出口税(Bea Keluar) 17 档，每档 $50/吨
DUTY_TIERS = [
    (0,    680,    0,   1),
    (680,  730,    5,   2),
    (730,  780,   19,   3),
    (780,  830,   33,   4),
    (830,  880,   52,   5),
    (880,  930,   74,   6),
    (930,  980,  124,   7),
    (980,  1030, 148,   8),
    (1030, 1080, 178,   9),
    (1080, 1130, 201,  10),
    (1130, 1180, 220,  11),
    (1180, 1230, 240,  12),
    (1230, 1280, 250,  13),
    (1280, 1330, 260,  14),
    (1330, 1380, 274,  15),
    (1380, 1430, 280,  16),
    (1430, None, 288,  17),
]
LEVY_RATES = [(date(2024,10,1), 0.075), (date(2025,5,17), 0.10), (date(2026,3,1), 0.125)]

# 四大产品税费规则
# duty(BK)：PMK 38/2024 jo.68/2025 附件C 各行 × 17个价格档列
# levy(PE)：PMK 69/2025 jo.9/2026 附件A 产品组（CPO组II 12.5%；RBD Olein/Stearin组IV 10%；PFAD组III 12%）
PRODUCTS = [
    {"name": "CPO（毛棕榈油）",             "levy_rate": 0.125,
     "duty": [0,3,18,33,52,74,124,148,178,201,220,240,250,260,270,280,288]},
    {"name": "24度棕榈液油 RBD Palm Olein", "levy_rate": 0.10,
     "duty": [0,0,0,2,12,26,71,88,104,118,137,140,150,160,170,180,192]},
    {"name": "棕榈硬脂 RBD Palm Stearin",   "levy_rate": 0.10,
     "duty": [0,0,0,0,4,15,56,67,84,103,105,108,114,122,129,137,146]},
    {"name": "PFAD（棕榈脂肪酸馏出物）",     "levy_rate": 0.12,
     "duty": [0,0,0,0,5,13,59,64,81,115,132,132,141,150,160,169,181]},
]

def duty_of(hr):
    """返回 (税率USD/MT, 档位序号, 区间下限, 区间上限)"""
    for lo, hi, rate, col in DUTY_TIERS:
        if hr <= lo if hi is None else (hr > lo and hr <= hi):
            return rate, col, lo, hi
    return DUTY_TIERS[-1][2], DUTY_TIERS[-1][3], 1430, None

def levy_rate_of(d):
    r = LEVY_RATES[0][1]
    for dt, rate in LEVY_RATES:
        if d >= dt:
            r = rate
    return r

def window_for(period):
    """period = 'YYYY-MM' 生效月 -> 观察窗 [M-2月20日, M-1月19日]"""
    y, m = int(period[:4]), int(period[5:7])
    def shift(month_delta):
        mm = m + month_delta
        yy = y
        while mm <= 0:
            mm += 12; yy -= 1
        while mm > 12:
            mm -= 12; yy += 1
        return yy, mm
    y1, m1 = shift(-2)
    y2, m2 = shift(-1)
    return date(y1, m1, 20), date(y2, m2, 19)

def add_months(period, k):
    """生效期字符串加减月份：'YYYY-MM' + k -> 'YYYY-MM'。"""
    y, m = int(period[:4]), int(period[5:7]) + k
    y += (m - 1) // 12
    m = (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"

def load_archive():
    """读取月度参考价估值存档。不存在或损坏时返回空结构。"""
    try:
        d = json.loads(ARCHIVE_JSON.read_text(encoding="utf-8"))
        if isinstance(d.get("periods"), dict):
            return d
    except Exception:
        pass
    return {"_comment": "月度参考价估值存档", "periods": {}}

def save_archive(arc):
    ARCHIVE_JSON.write_text(json.dumps(arc, ensure_ascii=False, indent=2), encoding="utf-8")

def active_period(today):
    """今天所处的观察期对应的生效期——观察窗一结束就自动滚到下一期。

    观察窗固定为 [M月20日, M+1月19日]，对应生效期 M+2（见 window_for）。
      - 今天 >= 20 号：落在「本月20日→次月19日」窗，生效期 = 本月+2
      - 今天 1~19 号：落在「上月20日→本月19日」窗，生效期 = 本月+1
    例：2026-12-21 -> 2027-02（观察窗 2026-12-20 → 2027-01-19）。
    """
    base = f"{today.year:04d}-{today.month:02d}"
    return add_months(base, 2 if today.day >= 20 else 1)

def hr_from_sources(vals):
    """Permendag 35/2025：三价源；价差>40 取中位数+最接近中位数两源均值，否则三源均值。
    vals: dict source->float，可能缺源。返回 (hr, 使用源列表, 价差, 说明)"""
    use = {k: v for k, v in vals.items() if v is not None}
    if not use:
        return None, [], None, "无数据"
    xs = sorted(use.items(), key=lambda kv: kv[1])
    if len(xs) == 1:
        return xs[0][1], [xs[0][0]], 0, f"仅 {xs[0][0]} 一源，退化为单源"
    spread = xs[-1][1] - xs[0][1]
    if len(xs) == 2:
        return (xs[0][1] + xs[1][1]) / 2, [k for k, _ in xs], spread, "两源均值"
    med = xs[1]
    others = [xs[0], xs[2]]
    closest = min(others, key=lambda kv: abs(kv[1] - med[1]))
    if spread > 40:
        return (med[1] + closest[1]) / 2, [med[0], closest[0]], spread, f"价差${spread:.2f}>40，取中位数+最近源"
    return sum(v for _, v in xs) / 3, [k for k, _ in xs], spread, f"价差${spread:.2f}≤40，三源均值"

# ---------------- 抓取 ----------------
def fetch(url, timeout=30, post=False):
    req = urllib.request.Request(url, headers=UA, data=b"" if post else None, method="POST" if post else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "ignore")
    except Exception as e:
        print("[warn] fetch failed:", url, e)
        return ""

def parse_bappebti(h):
    """解析 Bappebti show 页面 -> dict"""
    out = {"cpo_icdx": {}, "cpo_rotterdam": {}, "all_cpo_rotterdam": {}}
    cur = None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", h, re.S):
        tds = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", td))).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) == 5 and re.match(r"^[A-Z]{2,5}$", tds[0].strip()):
            cur = tds[0].strip()
            tds = tds[1:]
        if not cur or len(tds) != 4:
            continue
        if cur != "CPO":
            continue
        typ, loc, price_s, unit = tds
        if unit not in ("Rp/kg", "US$/MT"):
            continue
        price_s = price_s.replace(".", "").replace(",", ".") if "," in price_s else price_s.replace(",", "")
        try:
            price = float(price_s)
        except ValueError:
            continue
        if price <= 0:
            continue
        if "Jakarta ICDX" in loc and "Futures" in typ:
            m = re.search(r"(?:bln)\s+([A-Za-z0-9/]+)", typ)
            out["cpo_icdx"][(m.group(1) if m else "nearby")] = price
        if "Roterdam" in loc or "Rotterdam" in loc:
            m = re.search(r"(?:bln)\s+([A-Za-z0-9/]*)", typ)
            key = m.group(1).strip() if m else "generic"
            if key:
                out["cpo_rotterdam"][key] = price
                out["all_cpo_rotterdam"][key] = price
    return out

BP_CACHE = DATA_DIR / "bappebti_cache"

def fetch_bappebti(d):
    cache = BP_CACHE / f"{d.isoformat()}.json"
    if cache.exists():
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            pass
    url = f"https://bappebti.go.id/harga_komoditi_bursa/show?tgl={d.isoformat()}"
    h = fetch(url, post=True, timeout=15)
    if not h or "TANGGAL" not in h:
        return None
    out = parse_bappebti(h)
    BP_CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(out), encoding="utf-8")
    return out

def fetch_fx():
    s = fetch("https://open.er-api.com/v6/latest/USD", timeout=20)
    try:
        r = json.loads(s)["rates"]
        return {"IDR": r["IDR"], "MYR": r["MYR"], "CNY": r["CNY"], "date": json.loads(s).get("time_last_update_utc", "")}
    except Exception:
        return {"IDR": None, "MYR": None, "CNY": None, "date": ""}

FX_CACHE = DATA_DIR / "fx_history"

def fetch_sina_fx_history(symbol):
    """新浪历史汇率日线。symbol: fx_susdidr / fx_susdmyr。返回 {date: close}"""
    cache = FX_CACHE / f"{symbol}.json"
    fresh = (not FORCE_REFRESH) and cache.exists() and (datetime.now().timestamp() - cache.stat().st_mtime) < 12 * 3600
    if fresh:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            pass
    req = urllib.request.Request(
        f"https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20t=/NewForexService.getDayKLine?symbol={symbol}",
        headers={**UA, "Referer": "https://finance.sina.com.cn"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            s = r.read().decode("utf-8", "ignore")
    except Exception as e:
        print("[warn] sina fx fetch failed:", symbol, e)
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
        return {}
    out = {}
    for m in re.finditer(r"(\d{4}-\d{2}-\d{2}),([\d.]+),([\d.]+),([\d.]+),([\d.]+)", s):
        out[m.group(1)] = float(m.group(4))  # 收盘价
    if out:
        FX_CACHE.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out), encoding="utf-8")
    return out

def avg_window(d, start, end):
    vals = [v for k, v in d.items() if start <= k <= end]
    return sum(vals) / len(vals) if vals else None

def fetch_sina_fcpo():
    """新浪 FCPO 马棕连续合约历史日线。返回 {date: close_myr}"""
    cache = FX_CACHE / "fcpo_sina.json"
    fresh = (not FORCE_REFRESH) and cache.exists() and (datetime.now().timestamp() - cache.stat().st_mtime) < 12 * 3600
    if fresh:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            pass
    req = urllib.request.Request(
        "https://stock2.finance.sina.com.cn/futures/api/json.php/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=FCPO",
        headers={**UA, "Referer": "https://finance.sina.com.cn"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            arr = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        print("[warn] sina FCPO fetch failed:", e)
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
        return {}
    out = {row["date"]: float(row["close"]) for row in arr}
    if out:
        FX_CACHE.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out), encoding="utf-8")
    return out

# 官方折算口径校准系数（通过回测2026年多个月官方三源均价反推）
# 印尼: 用窗口期平均 USDIDR（回测误差 <0.1%）
# 马来: 用等效汇率 4.2737（FCPO均价/官方马来源，4个月均值，范围4.2244~4.3065）
MYR_EFFECTIVE_FX = 4.2737

def load_gimni():
    """返回 [{period, hr, duty, levy_rate, levy}]"""
    fresh = (not FORCE_REFRESH) and GIMNI_CACHE.exists() and (datetime.now().timestamp() - GIMNI_CACHE.stat().st_mtime) < 6 * 3600
    if not fresh:
        s = fetch("https://gimni.org/harga-cpo/export?format=csv", timeout=20)
        if s and "Harga Referensi" in s:
            GIMNI_CACHE.write_text(s, encoding="utf-8")
    if GIMNI_CACHE.exists():
        s = GIMNI_CACHE.read_text(encoding="utf-8")
    else:
        s = ""
    rows = list(csv.DictReader(s.lstrip("\ufeff").splitlines()))
    by = {}
    for r in rows:
        if "Harga Referensi Kemendag" not in r["Seri"]:
            continue
        dt = r["Tanggal"][:7]
        try:
            v = float(r["Nilai"].replace(",", "."))
        except ValueError:
            continue
        by.setdefault(dt, {})["hr"] = v
    for r in rows:
        if "Bea Keluar" in r["Seri"]:
            dt = r["Tanggal"][:7]
            try:
                by.setdefault(dt, {})["duty"] = float(r["Nilai"].replace(",", "."))
            except ValueError:
                pass
    for r in rows:
        if "Pungutan Ekspor" in r["Seri"] and r["Satuan"] == "%":
            dt = r["Tanggal"][:7]
            try:
                by.setdefault(dt, {})["levy_rate"] = float(r["Nilai"].replace(",", ".")) / 100
            except ValueError:
                pass
    # GIMNI 页面更新有滞后，补入已由 Kemendag 公告核实的近月数据
    verified = {
        "2026-11": {"hr": 978.90, "duty": 124, "levy_rate": 0.125},
        "2026-12": {"hr": 951.18, "duty": 124, "levy_rate": 0.125},
    }
    for k, v in verified.items():
        by.setdefault(k, {}).update(v)
    out = []
    for k in sorted(by):
        v = by[k]
        if "hr" in v:
            out.append({"period": k, "hr": v["hr"], "duty": v.get("duty"), "levy_rate": v.get("levy_rate")})
    return out

def load_fcpo_manual():
    out = {}
    if FCPO_MANUAL.exists():
        for r in csv.DictReader(FCPO_MANUAL.read_text(encoding="utf-8-sig").splitlines()):
            try:
                out[r["date"].strip()] = float(r["close_myr"])
            except (ValueError, KeyError):
                pass
    return out

def fetch_te_fcpo():
    """从 Trading Economics 抓取最近一个 FCPO 价格(MYR/T)与日期，best-effort"""
    s = fetch("https://tradingeconomics.com/commodity/palm-oil", timeout=25)
    m = re.search(r"Palm Oil rose to\s+([\d,\.]+)\s+MYR/T on\s+([A-Za-z]+\s+\d+,\s+\d{4})", s)
    if not m:
        m = re.search(r"Palm Oil (?:rose|fell|declined|advanced) to\s+([\d,\.]+)\s+MYR/T on\s+([A-Za-z]+\s+\d+,\s+\d{4})", s)
    if m:
        try:
            price = float(m.group(1).replace(",", ""))
            dt = datetime.strptime(m.group(2), "%B %d, %Y").date()
            return {"price": price, "date": dt.isoformat()}
        except Exception:
            pass
    m = re.search(r"Palm Oil[^\n]{0,80}?([\d,]{4,7}\.\d{2})[^\n]{0,40}MYR", s)
    if m:
        try:
            return {"price": float(m.group(1).replace(",", "")), "date": None}
        except Exception:
            pass
    return None

# ---------------- 计算 ----------------
def build_payload(today=None):
    today = today or now_cn().date()
    period = active_period(today)
    ws, we = window_for(period)
    fx = fetch_fx()
    manual = load_fcpo_manual()
    # 新浪：马棕 FCPO 逐日收盘 + 窗口期历史汇率（官方折算口径）
    fcpo_sina = fetch_sina_fcpo()
    idr_hist = fetch_sina_fx_history("fx_susdidr")
    myr_hist = fetch_sina_fx_history("fx_susdmyr")
    # 窗口期平均汇率 = 官方口径（印尼侧回测误差<0.1%）
    idr_fx_window = avg_window(idr_hist, ws.isoformat(), we.isoformat()) or fx.get("IDR")
    myr_fx_window = avg_window(myr_hist, ws.isoformat(), we.isoformat()) or fx.get("MYR")
    # GIMNI 历史 HR 仅供参考展示，网络失败不应阻断面板生成
    try:
        history = load_gimni()
    except Exception as e:
        print("[warn] GIMNI history skipped:", e)
        history = []

    # 预先并行抓取窗口内所有 Bappebti 日数据（缓存命中则瞬时返回）
    dates = []
    d = ws
    while d <= min(we, today):
        dates.append(d)
        d += timedelta(days=1)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        bp_list = list(ex.map(fetch_bappebti, dates))

    daily = []
    for d, bp in zip(dates, bp_list):
        if bp:
            icdx = bp["cpo_icdx"]
            # 取最近月（key 排序：数字月优先；这里直接取第一个非零）
            icdx_pick = next(iter(icdx.values()), None)
            rot = bp["cpo_rotterdam"].get("generic") or next(iter(bp["cpo_rotterdam"].values()), None)
            rot_all = list(bp["all_cpo_rotterdam"].values())
        else:
            icdx_pick = rot = None
            rot_all = []
        # 马来西亚 FCPO：优先手工补录，其次新浪逐日数据
        my_myr = manual.get(d.isoformat())
        my_source = "manual" if my_myr is not None else None
        if my_myr is None and d.isoformat() in fcpo_sina:
            my_myr = fcpo_sina[d.isoformat()]
            my_source = "sina"
        if my_myr is None:
            my_source = "missing"
        # 印尼按窗口平均汇率折美元；马来按官方等效汇率 4.2737 折美元
        id_usd = icdx_pick * 1000 / idr_fx_window if (icdx_pick and idr_fx_window) else None
        my_usd = my_myr / MYR_EFFECTIVE_FX if my_myr else None
        daily.append({
            "date": d.isoformat(),
            "icdx_rp_kg": icdx_pick,
            "rotterdam_usd": rot,
            "rotterdam_avg": sum(rot_all) / len(rot_all) if rot_all else None,
            "my_myr": my_myr,
            "indonesia_usd": id_usd,
            "malaysia_usd": my_usd,
            "my_source": my_source,
        })

    # 累计均值与每日估算
    run = {"indonesia_usd": [], "malaysia_usd": [], "rotterdam_usd": []}
    for row in daily:
        for k in run:
            if row.get(k) is not None:
                run[k].append(row[k])
        avgs = {k: (sum(v) / len(v) if v else None) for k, v in run.items()}
        vals = {"印尼交易所": avgs["indonesia_usd"], "马来西亚交易所": avgs["malaysia_usd"], "鹿特丹": avgs["rotterdam_usd"]}
        hr, used, spread, note = hr_from_sources(vals)
        row["avg_id"] = avgs["indonesia_usd"]
        row["avg_my"] = avgs["malaysia_usd"]
        row["avg_rot"] = avgs["rotterdam_usd"]
        row["hr_est"] = hr
        row["used"] = used
        row["spread"] = spread
        row["note"] = note
        row["n_days"] = len(run["indonesia_usd"])

    latest = daily[-1] if daily else {}
    hr_est = latest.get("hr_est")
    prev_period = f"{today.year:04d}-{today.month:02d}"
    prev = next((x for x in history if x["period"] == prev_period), None)
    if prev is None and history:
        prev = history[-1]
    hr_prev = prev["hr"] if prev else None
    duty_prev = prev.get("duty") if prev else None
    levy_prev = prev.get("levy_rate") if prev else None

    duty_est = duty_of(hr_est)[0] if hr_est else None
    duty_col = duty_of(hr_est)[1] if hr_est else None
    duty_prev_col = duty_of(hr_prev)[1] if hr_prev else None
    steps = (duty_prev_col - duty_col) if (duty_col and duty_prev_col) else None

    # 四大产品税费对比表（三期：当期官方 / 下一期估值 / 当前观察期测算）
    # 三期 HR 来源：当期取官方 history，中间期取存档估值，当前期取 hr_est。
    # 档位列一律按 HR 现算（duty_of），不依赖存档里可能过期的 col。
    arc_pt = load_archive().get("periods", {})
    base_p = prev["period"] if prev else add_months(period, -2)
    mid_p = add_months(base_p, 1)
    three = [
        (base_p, hr_prev),
        (mid_p, (arc_pt.get(mid_p) or {}).get("hr")),
        (add_months(base_p, 2), hr_est),
    ]
    product_table = []
    for prod in PRODUCTS:
        periods = []
        for pp, hr_m in three:
            col_m = duty_of(hr_m)[1] if hr_m else None
            bk_m = prod["duty"][col_m - 1] if col_m else None
            pe_m = hr_m * prod["levy_rate"] if hr_m else None
            periods.append({
                "period": pp, "hr": hr_m, "col": col_m,
                "bk": bk_m, "pe": pe_m,
                "total": bk_m + pe_m if bk_m is not None and pe_m is not None else None,
            })
        t0, t2 = periods[0]["total"], periods[2]["total"]
        product_table.append({
            "name": prod["name"],
            "levy_rate": prod["levy_rate"],
            "periods": periods,
            "delta": (t2 - t0) if (t0 is not None and t2 is not None) else None,
        })

    # 两项差额：后台计算，面板只显示结果，不展示计算公式（当期 → 当前测算期）
    by_name = {r["name"]: r for r in product_table}
    def _pick(prefix):
        return next((r for k, r in by_name.items() if k.startswith(prefix)), None)
    r_cpo = _pick("CPO"); r_oln = _pick("24度"); r_rps = _pick("棕榈硬脂"); r_pfad = _pick("PFAD")
    def _tot(r, i):
        return r["periods"][i]["total"] if r else None
    cpo_delta = (_tot(r_cpo, 2) - _tot(r_cpo, 0)) if (_tot(r_cpo, 0) is not None and _tot(r_cpo, 2) is not None) else None
    bundle_delta = None
    if all(r and _tot(r, 0) is not None and _tot(r, 2) is not None for r in (r_oln, r_rps, r_pfad)):
        def _bundle(i):
            raw = _tot(r_oln, i)*0.95*0.82 + _tot(r_rps, i)*0.95*0.175 + _tot(r_pfad, i)*0.045
            return raw / 0.95 / 0.825
        bundle_delta = _bundle(0) - _bundle(2)
    deltas = {"cpo": cpo_delta, "bundle": bundle_delta}

    # 本月参考价所在档位 上下各三档的参考价范围（用于面板展示）
    tier_context = []
    if duty_prev_col:
        for lo, hi, rate, col in DUTY_TIERS:
            if duty_prev_col - 3 <= col <= duty_prev_col + 3:
                rng = f"≤ {lo}" if hi is None else f"{lo} – {hi}"
                tier_context.append({"col": col, "range": rng, "duty": rate, "current": col == duty_prev_col})

    # ---- 月度参考价存档：把当前观察期的估值写入存档（已定格的期不覆盖） ----
    arc = load_archive()
    arc_periods = arc.setdefault("periods", {})
    cur_rec = arc_periods.get(period)
    # 若该期尚未定格（无 frozen 标记），用当前估值刷新；定格期保留历史值
    if not (cur_rec and cur_rec.get("frozen")):
        arc_periods[period] = {
            "hr": hr_est,
            "duty": duty_est,
            "duty_column": duty_col,
            "source": "estimate",
            "window": {"start": ws.isoformat(), "end": we.isoformat()},
            "as_of": today.isoformat(),
            "note": f"{len(daily)} 个交易日累计估值",
        }
    # 观察窗已结束的期（calendar 上 end < 今天）标记为定格，往后不再刷新
    for pp, rec in arc_periods.items():
        try:
            pend = date.fromisoformat(rec.get("window", {}).get("end", "9999-12-31"))
            if pend < today and not rec.get("frozen"):
                rec["frozen"] = True
                rec["frozen_on"] = today.isoformat()
        except Exception:
            pass
    save_archive(arc)

    # ---- 顶部连续三个月参考价：当期(target-2)官方 / target-1 / target ----
    # 官方当期取 history 最新一条（prev），其余两期优先取存档估值。
    def _month_card(pp, kind):
        ws_p, we_p = window_for(pp)
        rec = arc_periods.get(pp)
        if kind == "official":
            return {
                "period": pp, "kind": "official",
                "hr": hr_prev, "duty": duty_prev, "col": duty_prev_col,
                "window": {"start": ws_p.isoformat(), "end": we_p.isoformat()},
                "note": f"{pp} 官方公布价",
            }
        if rec and rec.get("hr") is not None:
            return {
                "period": pp, "kind": kind,
                "hr": rec.get("hr"), "duty": rec.get("duty"), "col": rec.get("duty_column"),
                "window": {"start": ws_p.isoformat(), "end": we_p.isoformat()},
                "note": rec.get("note"),
                "frozen": bool(rec.get("frozen")),
                "as_of": rec.get("as_of"),
            }
        return {
            "period": pp, "kind": kind,
            "hr": None, "duty": None, "col": None,
            "window": {"start": ws_p.isoformat(), "end": we_p.isoformat()},
            "note": "该期估值尚未生成",
        }

    cur_period = prev["period"] if prev else add_months(period, -2)
    monthly = [
        _month_card(cur_period, "official"),
        _month_card(add_months(cur_period, 1), "estimate"),
        _month_card(add_months(cur_period, 2), "estimate"),
    ]
    # 当前正在测算的那一期（=target）附加"昨日测算值"：
    # daily 倒数第二天的累计估值，严格对应"昨天那个时点"算出的估值。
    # 跨期滚动时按 period 匹配，自动跟随当前观察期；观察期首日无昨日值则留空。
    for mc in monthly:
        if mc.get("period") == period:
            mc["is_target"] = True
            mc["yesterday_hr"] = daily[-2].get("hr_est") if len(daily) >= 2 else None
            mc["yesterday_date"] = daily[-2].get("date") if len(daily) >= 2 else None

    # ---- 下下期静态估测：把观察窗内价格全部固定在"今天当日"的单日水平 ----
    # 取最后一个有完整三价源数据的交易日（优先今天，缺失则回退最近一日）
    spot_day = None
    for row in reversed(daily):
        if any(row.get(k) is not None for k in ("indonesia_usd", "malaysia_usd", "rotterdam_usd")):
            spot_day = row
            break
    spot_vals = {
        "印尼交易所": spot_day.get("indonesia_usd") if spot_day else None,
        "马来西亚交易所": spot_day.get("malaysia_usd") if spot_day else None,
        "鹿特丹": spot_day.get("rotterdam_usd") if spot_day else None,
    }
    spot_hr, spot_used, spot_spread, spot_note = hr_from_sources(spot_vals)
    spot_duty = duty_of(spot_hr)[0] if spot_hr else None
    spot_col = duty_of(spot_hr)[1] if spot_hr else None
    # 静态估测期 = 当前观察期的下一期（观察窗再往后推一个月）
    nn_period = add_months(period, 1)
    nn_ws, nn_we = window_for(nn_period)
    spot = {
        "price_date": spot_day.get("date") if spot_day else None,
        "period": nn_period,
        "window": {"start": nn_ws.isoformat(), "end": nn_we.isoformat()},
        "sources": spot_vals,
        "hr": spot_hr,
        "used": spot_used,
        "spread": spot_spread,
        "note": spot_note,
        "duty": spot_duty,
        "duty_column": spot_col,
        "levy_rate": levy_rate_of(today),
        "levy_usd": spot_hr * levy_rate_of(today) if spot_hr else None,
        "vs_official_hr": (spot_hr - hr_prev) if (spot_hr and hr_prev) else None,
        "vs_official_duty_steps": (duty_of(hr_prev)[1] - spot_col) if (spot_col and hr_prev) else None,
    }

    return {
        "generated_at": now_cn().isoformat(timespec="seconds"),
        "today": today.isoformat(),
        "target_period": period,
        "window": {"start": ws.isoformat(), "end": we.isoformat()},
        "fx": fx,
        "fx_window": {"IDR": idr_fx_window, "MYR": myr_fx_window, "MYR_effective": MYR_EFFECTIVE_FX},
        "fcpo_source": "sina" if fcpo_sina else "manual/missing",
        "official": {"period": prev["period"] if prev else None, "hr": hr_prev, "duty": duty_prev, "levy_rate": levy_prev},
        "estimate": {"hr": hr_est, "duty": duty_est, "duty_column": duty_col, "steps_down": steps,
                     "levy_rate": levy_rate_of(today), "levy_usd": hr_est * levy_rate_of(today) if hr_est else None,
                     "used": latest.get("used"), "note": latest.get("note")},
        "daily": daily,
        "history": history,
        "duty_tiers": DUTY_TIERS,
        "product_table": product_table,
        "deltas": deltas,
        "tier_context": tier_context,
        "spot": spot,
        "monthly": monthly,
    }

# ---------------- HTML 渲染 ----------------
def esc(s):
    return html.escape(str(s)) if s is not None else "—"

def fmt(v, n=2):
    return f"{v:,.{n}f}" if isinstance(v, (int, float)) else "—"

def render_html(p):
    """精简面板：仅呈现 当前官方参考价 / 下期测算 / 分档变化 / 四产品税费表"""
    est = p["estimate"]
    off = p["official"]
    pt = p["product_table"]
    fxw = p.get("fx_window", {})
    dl = p.get("deltas", {})
    tc = p.get("tier_context", [])
    sp = p.get("spot", {})
    monthly = p.get("monthly", [])

    # 顶部连续三个月参考价卡片
    def _month_label(pp):
        return f"{int(pp[5:7])}月" if pp else "—"
    month_cards = ""
    prev_hr = None
    for i, m in enumerate(monthly):
        pp = m.get("period")
        mhr = m.get("hr")
        kind = m.get("kind")
        is_target = bool(m.get("is_target"))
        # 颜色：官方默认白，测算 cyan，当前观察期用 amber 强调
        if kind == "official":
            val_cls = ""
            tag = "官方"
        elif is_target:
            val_cls = "cyan"
            tag = "测算中" if not m.get("frozen") else "已收敛"
        else:
            val_cls = "cyan"
            tag = "已收敛" if m.get("frozen") else "估值"
        # 环比上月
        if mhr is not None and prev_hr is not None:
            chg = mhr - prev_hr
            chg_cls = "green" if chg < 0 else "red" if chg > 0 else ""
            chg_txt = f"{chg:+,.2f}"
        else:
            chg_cls, chg_txt = "", "—"
        col = m.get("col")
        duty = m.get("duty")
        note_bits = []
        if duty is not None and col is not None:
            note_bits.append(f"第 {col} 档 · BK ${fmt(duty,0)}/MT")
        if chg_txt != "—":
            note_bits.append(f"环比 <span class='{chg_cls}'>{chg_txt}</span>")
        if m.get("frozen") and m.get("as_of"):
            note_bits.append(f"截至 {m['as_of'][5:]}")
        # 当前观察期：追加"昨日测算值"对比行
        yest_html = ""
        if is_target:
            yhr = m.get("yesterday_hr")
            ydate = m.get("yesterday_date")
            if yhr is not None:
                ychg = mhr - yhr if mhr is not None else None
                ycls = "green" if (ychg is not None and ychg < 0) else "red" if (ychg is not None and ychg > 0) else ""
                ytxt = f"{ychg:+,.2f}" if ychg is not None else "—"
                yest_html = f'''<div class="yest">昨日测算（{esc(ydate[5:]) if ydate else "昨日"}）<b>${fmt(yhr)}</b> <span class="{ycls}">{ytxt}</span></div>'''
            else:
                yest_html = '''<div class="yest muted">昨日测算 — · 观察期首日/休市无值</div>'''
        month_cards += f'''<div class="card{" target" if is_target else ""}"><div class="lbl">{_month_label(pp)} · {tag}</div><div class="val {val_cls}">${fmt(mhr)}<span style="font-size:14px;color:var(--sub)">/MT</span></div><div class="note">{' · '.join(note_bits) if note_bits else esc(m.get("note"))}</div>{yest_html}</div>'''
        if mhr is not None:
            prev_hr = mhr

    # 下下期静态估测面板
    sp_hr = sp.get("hr")
    sp_sources = sp.get("sources", {})
    sp_delta = sp.get("vs_official_hr")
    sp_steps = sp.get("vs_official_duty_steps")
    sp_delta_cls = "green" if (sp_delta is not None and sp_delta < 0) else "red" if (sp_delta is not None and sp_delta > 0) else ""
    sp_delta_txt = f"{sp_delta:+,.2f}" if sp_delta is not None else "—"
    if sp_steps is None:
        sp_steps_txt = "—"
    elif sp_steps > 0:
        sp_steps_txt = f"降 {sp_steps} 档"
    elif sp_steps < 0:
        sp_steps_txt = f"升 {-sp_steps} 档"
    else:
        sp_steps_txt = "档位不变"

    # 分档变化文案
    steps = est.get("steps_down")
    if steps is None:
        step_txt = "待数据齐全"
        step_cls = ""
    elif steps > 0:
        step_txt = f"下降 {steps} 档"
        step_cls = "green"
    elif steps == 0:
        step_txt = "档位不变"
        step_cls = ""
    else:
        step_txt = f"上升 {-steps} 档"
        step_cls = "red"

    duty_now = off.get("duty")
    duty_next = est.get("duty")
    col_now = next((c for lo, hi, r, c in p["duty_tiers"] if r == duty_now), "—")
    col_next = est.get("duty_column")
    levy_pct = est.get("levy_rate", 0) * 100
    levy_delta = (est.get("levy_usd") - off["hr"] * off["levy_rate"]) if (est.get("levy_usd") and off.get("hr") and off.get("levy_rate")) else None

    # 四产品税费表（三期，每期 BK/PE/合计 三列）
    # 三期表头信息取自首行的 periods
    p3 = (pt[0]["periods"] if pt and pt[0].get("periods") else [])
    def _m_label(pp):
        return f"{int(pp[5:7])}月" if pp else "—"
    hdr3 = ""
    for j, pd in enumerate(p3):
        sep = " sep" if j > 0 else ""
        if j == 0:
            title = "当期"
        elif j == len(p3) - 1:
            title = "下下期（预估）"
        else:
            title = "下期（估值）"
        hdr3 += f'<th colspan="3" class="grp{sep}">{title} {_m_label(pd["period"])} · HR ${fmt(pd["hr"],0)}</th>'
    sub3 = ""
    for j in range(len(p3)):
        sep = ' class="sep"' if j > 0 else ""
        sub3 += f'<th{sep}>BK</th><th>PE</th><th>合计</th>'

    prod_rows = ""
    for r in pt:
        pcells = ""
        for j, pd in enumerate(r["periods"]):
            sep = ' class="sep"' if j > 0 else ""
            pcells += f'''<td{sep}>{fmt(pd["bk"],0)}</td><td>{fmt(pd["pe"])}</td><td class="tot">{fmt(pd["total"])}</td>'''
        prod_rows += f'''<tr>
<td class="name">{esc(r["name"])}</td>
<td class="sub">{fmt(r["levy_rate"]*100,2)}%</td>
{pcells}<td class="delta {'green' if (r['delta'] or 0)<0 else 'red' if (r['delta'] or 0)>0 else ''}">{fmt(r["delta"]) if r["delta"] is not None else "—"}</td>
</tr>'''

    # 档位上下文表（本月参考价上下各三档）
    tier_rows = ""
    for t in tc:
        cls = ' class="cur-row"' if t["current"] else ""
        tag = '<span class="cur-tag">当前</span>' if t["current"] else ""
        tier_rows += f'''<tr{cls}>
<td>第 {t["col"]} 档</td>
<td class="rng">{esc(t["range"])}</td>
<td>{tag}</td>
</tr>'''

    html_s = f'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>印尼CPO参考价测算</title>
<style>
:root{{--bg:#0d1420;--panel:#141d2b;--line:#243244;--txt:#e8eef7;--sub:#7b8a9e;--cyan:#4dd0e1;--red:#ef5350;--green:#26a69a;--amber:#ffb74d}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.6}}
.wrap{{max-width:1080px;margin:0 auto;padding:32px 20px 56px}}
h1{{font-size:22px;margin:0 0 6px}}h2{{font-size:16px;margin:0 0 16px;color:var(--cyan);font-weight:600}}
.sub{{color:var(--sub);font-size:12px}}
.cards{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin:24px 0 32px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:22px}}
.card.target{{border-color:var(--cyan);box-shadow:0 0 0 1px rgba(77,208,225,.25)}}
.card .lbl{{color:var(--sub);font-size:12px}}
.card .val{{font-size:32px;font-weight:700;margin:10px 0 4px;letter-spacing:-.5px}}
.card .val.sm{{font-size:24px}}
.card .note{{color:var(--sub);font-size:11px;margin-top:8px}}
.card .yest{{margin-top:12px;padding-top:10px;border-top:1px dashed var(--line);font-size:11px;color:var(--sub)}}
.card .yest b{{color:var(--txt);font-size:13px;margin:0 2px}}
.card .yest.muted{{color:var(--sub);opacity:.75}}
.cyan{{color:var(--cyan)}}.red{{color:var(--red)}}.green{{color:var(--green)}}
.panel{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:22px;margin-bottom:20px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:11px 8px;text-align:right;border-bottom:1px solid var(--line)}}
th{{color:var(--sub);font-size:11px;font-weight:500;white-space:nowrap}}
td.name{{text-align:left;font-weight:600;white-space:nowrap}}td.sub,th.sub{{color:var(--sub)}}
td.sep{{border-left:1px solid var(--line)}}
td.tot{{font-weight:600}}td.delta{{font-weight:600}}
thead tr th{{border-bottom:2px solid var(--line)}}
tbody tr:last-child td{{border-bottom:none}}
.grp{{color:var(--amber);font-size:14px;font-weight:600;letter-spacing:1px}}
.delta-grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
.delta-item{{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:20px;text-align:center}}
.d-lbl{{color:var(--sub);font-size:12px}}
.d-val{{font-size:32px;font-weight:700;margin:8px 0 2px}}
.d-unit{{color:var(--sub);font-size:11px}}
tr.cur-row td{{background:rgba(77,208,225,.10)}}
td.rng{{text-align:left;font-weight:600;color:var(--cyan)}}
.cur-tag{{color:var(--amber);font-size:11px;font-weight:600}}
@media(max-width:760px){{.delta-grid{{grid-template-columns:1fr}}}}
@media(max-width:760px){{.cards{{grid-template-columns:1fr}}.panel{{overflow-x:auto}}}}
</style></head><body><div class="wrap">
<h1>印尼 CPO 参考价测算</h1>
<div class="sub">当期 {esc(off.get("period"))} · 测算目标 {esc(p["target_period"])} · 观察窗 {esc(p["window"]["start"])} → {esc(p["window"]["end"])} · 生成 {esc(p["generated_at"][:16])}</div>

<div class="cards">
{month_cards}
</div>
<div class="sub" style="margin:-16px 0 24px">左起依次为当期官方价、下一期估值、当前观察窗测算价；观察窗结束后估值自动定格，每月 20 号自动滚动到新一期。</div>

<div class="panel">
<h2>本月参考价上下各三档（当前 ${fmt(off.get("hr"),0)}/MT）</h2>
<table>
<thead><tr><th style="text-align:left">档位</th><th style="text-align:left">参考价范围 US$/MT</th><th></th></tr></thead>
<tbody>{tier_rows}</tbody>
</table>
</div>

<div class="panel">
<h2>四大产品出口税费对比（US$/MT）</h2>
<table>
<thead><tr>
<th rowspan="2" style="text-align:left">产品</th><th rowspan="2" class="sub">PE 费率</th>
{hdr3}<th rowspan="2">合计变化</th>
</tr><tr>
{sub3}
</tr></thead>
<tbody>{prod_rows}</tbody>
</table>
<div class="sub" style="margin-top:14px">合计变化 = 下下期（预估）− 当期 · BK=出口税(Bea Keluar) · PE=出口征费(Pungutan Ekspor) · 合计=BK+PE</div>
</div>

<div class="panel">
<h2>税费差额（当期 {_m_label(p3[0]['period']) if p3 else ''} → 下下期 {_m_label(p3[-1]['period']) if p3 else ''}）</h2>
<div class="delta-grid">
<div class="delta-item">
<div class="d-lbl">CPO · 合计差额</div>
<div class="d-val green">−{fmt(dl.get("cpo"))}</div>
<div class="d-unit">US$/MT</div>
</div>
<div class="delta-item">
<div class="d-lbl">精炼产品组合 · 合计差额</div>
<div class="d-val green">−{fmt(dl.get("bundle"))}</div>
<div class="d-unit">US$/MT</div>
</div>
</div>
</div>

<div class="panel">
<h2>下下期静态估测 · {esc(sp.get("period"))}</h2>
<div class="sub" style="margin-bottom:16px">假设观察窗 {esc((sp.get("window") or {}).get("start"))} → {esc((sp.get("window") or {}).get("end"))} 内三价源均固定在 {esc(sp.get("price_date"))}（今日）水平，按中位数规则推算的参考价。用于静态估测，非逐日收敛结果。</div>
<div class="delta-grid">
<div class="delta-item">
<div class="d-lbl">静态参考价 HR（{esc(sp.get("period"))}）</div>
<div class="d-val cyan">${fmt(sp_hr)}<span style="font-size:14px;color:var(--sub)">/MT</span></div>
<div class="d-unit">{esc(sp.get("note"))}</div>
</div>
<div class="delta-item">
<div class="d-lbl">较当期 {esc(off.get("hr")) and "$"}{fmt(off.get("hr"),0)}/MT</div>
<div class="d-val {sp_delta_cls}">{sp_delta_txt}</div>
<div class="d-unit">US$/MT · BK {sp_steps_txt} → ${fmt(sp.get("duty"),0)}/MT（第 {esc(sp.get("duty_column"))} 档）</div>
</div>
</div>
<table style="margin-top:18px">
<thead><tr><th style="text-align:left">今日价源（{esc(sp.get("price_date"))}）</th><th>折美元 US$/MT</th><th>状态</th></tr></thead>
<tbody>
<tr><td class="name">印尼交易所 ICDX</td><td>{fmt(sp_sources.get("印尼交易所"))}</td><td class="sub">{'采用' if "印尼交易所" in (sp.get("used") or []) else '剔除'}</td></tr>
<tr><td class="name">马来西亚交易所 FCPO</td><td>{fmt(sp_sources.get("马来西亚交易所"))}</td><td class="sub">{'采用' if "马来西亚交易所" in (sp.get("used") or []) else '剔除'}</td></tr>
<tr><td class="name">鹿特丹港</td><td>{fmt(sp_sources.get("鹿特丹"))}</td><td class="sub">{'采用' if "鹿特丹" in (sp.get("used") or []) else '剔除'}</td></tr>
</tbody>
</table>
<div class="sub" style="margin-top:14px">三源价差 ${fmt(sp.get("spread"))} · PE 按 {fmt((sp.get("levy_rate") or 0)*100,1)}% 计 ${fmt(sp.get("levy_usd"))}/MT · 合计税费 ${fmt((sp.get("duty") or 0)+(sp.get("levy_usd") or 0))}/MT</div>
</div>

</div></body></html>'''
    return html_s

def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    today = now_cn().date()
    payload = build_payload(today)
    DATA_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    OUT_HTML.write_text(render_html(payload), encoding="utf-8")
    e = payload["estimate"]
    print(f"[OK] target={payload['target_period']} window={payload['window']}")
    print(f"[OK] HR est={e['hr']:.2f}  duty={e['duty']} (col {e['duty_column']})  steps_down={e['steps_down']}  levy={e['levy_usd']:.2f}")
    print(f"[OK] wrote {OUT_HTML}")

if __name__ == "__main__":
    main()
