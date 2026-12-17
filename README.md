# 印尼 CPO 参考价测算看板

自动测算印尼下月毛棕榈油（CPO）参考价（Harga Referensi）及四大产品的出口税费，每日更新。

- **在线看板**：https://hazeljin123.github.io/cpo-reference-dashboard/
- **更新机制**：GitHub Actions 每天北京时间 16:30（UTC 08:30）自动抓取数据、生成看板并发布；也可在 Actions 页面手动触发。
- **数据来源**：Bappebti、GIMNI、新浪财经（FCPO / 汇率）、open.er-api.com。

## 说明文档

测算方法、法规依据与误差说明见 [测算说明.md](测算说明.md)。

## 本地运行

```bash
python3 scripts/build_dashboard.py
python3 scripts/validate_output.py
```

生成 `index.html`（自包含单文件，可直接打开）与 `data/dashboard_data.json`。
