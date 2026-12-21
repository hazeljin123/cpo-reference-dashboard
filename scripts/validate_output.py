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
            "daily", "history", "duty_tiers", "product_table", "tier_context", "monthly", "spot"]
for k in required:
    if k not in d:
        errors.append(f"缺少顶层键: {k}")

# 报告日期必须是今天（北京时间）
today = datetime.now(CN_TZ).date().isoformat()
if d.get("today") != today:
    errors.append(f"报告日期 {d.get('today')} != 今天 {today}（可能抓到旧数据）")

# 观察窗：daily 应覆盖 [start, min(end, today)]。
# 看板按自然月观察窗（20日→次月19日）滚动，目标观察期自动选中"观察窗尚未结束"的那一期；
# 因此今天的日期一定落在观察窗内，daily 只需生成到今天，末日 = min(观察窗结束, 今天)。
win = d.get("window") or {}
ws, we = win.get("start"), win.get("end")
if not ws or not we:
    errors.append("window 缺少 start/end")
if ws and we:
    if ws > today:
        errors.append(f"观察窗开始 {ws} 晚于今天 {today}，目标期选取错误")
    if we < today:
        errors.append(f"观察窗结束 {we} 早于今天 {today}，应滚动到下一观察期")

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
    expected_last = min(we, today) if we else today
    if ws and first_date != ws:
        errors.append(f"daily 第一天 {first_date} != 观察窗开始 {ws}")
    if last_date != expected_last:
        errors.append(f"daily 最后一天 {last_date} != 应覆盖日 {expected_last}")
    # 有真实价格数据的天数需占已过观察天数的一半以上（观察期刚开始时天数少也正常，
    # 只要求"大部分已过交易日有价"，防止整窗全空/数据源整体失效）
    priced = sum(1 for x in daily if x.get("indonesia_usd") or x.get("malaysia_usd"))
    if len(daily) >= 1 and priced < max(1, len(daily) // 2):
        errors.append(f"有价格数据的天数仅 {priced}/{len(daily)}，疑似数据源失效")

if not (d.get("product_table") or []):
    errors.append("product_table 为空")
else:
    # 每个产品的税费对比应为三期（当期/下期/下下期），每期含 bk/pe/total
    first = d["product_table"][0]
    prds = first.get("periods") if isinstance(first, dict) else None
    if not isinstance(prds, list) or len(prds) != 3:
        errors.append(f"product_table.periods 应为 3 期，实际 {len(prds) if isinstance(prds, list) else '缺失'}")
    elif any(not isinstance(x, dict) or any(k not in x for k in ("period", "bk", "pe", "total")) for x in prds):
        errors.append("product_table.periods 某期缺少 period/bk/pe/total")
if not (d.get("duty_tiers") or []):
    errors.append("duty_tiers 为空")

# 顶部连续三个月参考价：必须是 3 期、期号连续、至少首期有官方 HR
monthly = d.get("monthly") or []
if not isinstance(monthly, list) or len(monthly) != 3:
    errors.append(f"monthly 应为 3 期，实际 {len(monthly) if isinstance(monthly, list) else type(monthly).__name__}")
else:
    def _ym(s):
        try:
            return int(s[:4]) * 12 + int(s[5:7])
        except Exception:
            return None
    yms = [_ym(m.get("period")) for m in monthly]
    if None in yms:
        errors.append("monthly 存在非法 period")
    elif not (yms[1] == yms[0] + 1 and yms[2] == yms[1] + 1):
        errors.append(f"monthly 期号不连续: {[m.get('period') for m in monthly]}")
    if monthly[0].get("kind") != "official":
        errors.append("monthly 首期应为官方价")
    if not isinstance(monthly[0].get("hr"), (int, float)) or not monthly[0].get("hr"):
        errors.append("monthly 首期官方 HR 无效")
    # 至少前两期都要有 HR（当期官方 + 上一期估值）
    for idx in (1,):
        if not isinstance(monthly[idx].get("hr"), (int, float)) or not monthly[idx].get("hr"):
            errors.append(f"monthly 第 {idx+1} 期 HR 缺失")

# HTML 体积下限（空壳往往几百字节）
if not HTML.exists() or HTML.stat().st_size < 4000:
    errors.append("index.html 缺失或过小")

if errors:
    print("=> DO NOT PUSH / DO NOT DEPLOY")
    for e in errors:
        print("  [FAIL]", e)
    sys.exit(1)

print(f"[OK] 校验通过 today={today} hr={hr:.2f} daily={len(daily)} html={HTML.stat().st_size}B")
