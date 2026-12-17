#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""产物校验：写回/渲染前拦截空壳数据，失败则 exit 1（工作流禁止发布）。"""
import json
import sys
from datetime import datetime, timedelta, timezone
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

# 数据覆盖日期必须是今天（北京时间）
today = datetime.now(CN_TZ).date().isoformat()
if d.get("today") != today:
    errors.append(f"数据日期 {d.get('today')} != 今天 {today}（可能抓到旧数据）")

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
    last_date = daily[-1].get("date")
    if last_date != today:
        errors.append(f"daily 最后一天 {last_date} != 今天 {today}")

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
