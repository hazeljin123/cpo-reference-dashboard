#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""产物校验：写回/渲染前拦截空壳数据，失败则 exit 1（工作流禁止发布）。"""
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DATA = BASE / "data" / "dashboard_data.json"
HTML = BASE / "index.html"
CN_TZ = timezone(timedelta(hours=8))

errors = []

if not DATA.exists():
    errors.append("data/dashboard_data.json 不存在")
    sys.exit(1)

raw = DATA.read_text(encoding="utf-8")
if "__" in raw and "__CROSS__" in raw:
    errors.append("疑似未替换占位符")

try:
    d = json.loads(raw)
except Exception as e:
    print(f"JSON 解析失败: {e}")
    sys.exit(1)

# 顶层键齐全
required = ["generated_at", "today", "target_period", "window", "estimate",
            "daily", "history", "duty_tiers", "product_table", "tier_context"]
for k in required:
    if k not in d:
        errors.append(f"缺少顶层键: {k}")

# 报告日期必须是今天（北京时间）
today = datetime.now(CN_TZ).date().isoformat()
if d.get("today") != today:
    errors.append(f"报告日期 {d.get('today')} != 今天 {today}（可能抓到旧数据）")

# 观察窗：daily 应完整覆盖 [start, end]，而不是强行等于今天。
# 本看板按自然月观察窗（20日→次月19日）滚动；今天可能落在观察窗内或窗外，
# 因此数据完整性的判据是「daily 起止 == 观察窗起止」，不是「末日 == 今天」。
win = d.get("window") or {}
ws, we = win.get("start"), win.get("end")
if not ws or not we:
    errors.append("window 缺少 start/end")

# 数值字段类型与合理性
est = d.get("estimate") or {}
hr = est.get("hr")
if not isinstance(hr, (int, float)) or hr <= 0:
    errors.append(f"estimate.hr 无效: {hr}")
if not isinstance(est.get("duty_column"), int):
    errors.append("estimate.duty_column 非整数")

daily = d.get("daily") or []
if not isinstance(daily, list) or len(daily) < 1:
    errors.append("daily 为空")
else:
    first_date = daily[0].get("date")
    last_date = daily[-1].get("date")
    if ws and first_date != ws:
        errors.append(f"daily 第一天 {first_date} != 观察窗开始 {ws}")
    if we and last_date != we:
        errors.append(f"daily 最后一天 {last_date} != 观察窗结束 {we}")
    # 有真实价格数据的天数必须达到基本量（防止整窗全空）
    priced = sum(1 for x in daily if x.get("indonesia_usd") or x.get("malaysia_usd"))
    if priced < 5:
        errors.append(f"有价格数据的天数仅 {priced}，疑似数据源失效")

if not (d.get("product_table") or []):
    errors.append("product_table 为空")
if not (d.get("duty_tiers") or []):
    errors.append("duty_tiers 为空")

# HTML 体积下限（空壳往往几百字节）
if not HTML.exists() or HTML.stat().st_size < 4000:
    errors.append("index.html 缺失或过小")

if errors:
    print("=> DO NOT PUSH / DO NOT DEPLOY")
    for e in errors:
        print("  [FAIL]", e)
    sys.exit(1)

print(f"[OK] 校验通过 today={today} hr={hr:.2f} daily={len(daily)} html={HTML.stat().st_size}B")
