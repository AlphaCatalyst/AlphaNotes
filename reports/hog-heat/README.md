# 生猪股市热点分析面板（V2）

> 线上访问：[AlphaNotes · 生猪股市热点分析面板](https://alphacatalyst.github.io/AlphaNotes/reports/hog-heat/)

## 核心设计

1. **7 股分级关注池 + 2 板块词**
   - **一级核心（双雄置顶）**：牧原股份（`002714.SZ`）、东瑞股份（`001201.SZ`），配套板块脉冲词「生猪」「猪价」。
   - **二级关注（分组次要区）**：神农集团（`605296.SH`）、德康农牧（`02419.HK`，港股）、巨星农牧（`603477.SH`）、华统股份（`002840.SZ`）、新五丰（`600975.SH`）。
2. **4:4:2 多平台稳健综合热度**
   - 小红书蒲公英（40%）× 抖音指数（40%）× 东财人气排名（20%）。
   - 采用**交易日 / 休市日分层 60 日滚动中位数与 MAD 稳健 z**（不含当天，零未来函数，消除周末假降温）并经 `3·tanh(z/3)` 软截断；缺源标的（如东瑞股份 `2/3 源·缺抖音`）通过相关矩阵方差校正输出连续曲线，并显式标注来源覆盖、不与三源齐全股混排绝对分；港股德康农牧按各自市场池容量做百分位与对数对齐。
3. **盘中每 10 分钟准实时行情与低频静态发布**
   - 前端打开秒读 `data/manifest.json` + `data/heat-v2.json`（以 `sha256` 参数破缓存，保持仓库精简）；交易时段通过浏览器直连公共实时行情接口每 10 分钟刷新 7 股、大盘与养殖 ETF（`159865`）。
   - 服务端在交易日 `09:15`（热度日更）与 `15:15`（收盘定格）低频推送更新，并在交易时段每 10 分钟本地沉淀完整盘中分时轨迹至 SQLite WAL 主库，配套不可变原始归档与 GFS 滚动快照备份。
4. **单股 K 线与日成交量**
   - 成交量与 K 线共用日期、缩放窗口和十字准星，收盘价不低于开盘价为红色，否则为绿色。悬停或轻触查看当日股数；多股、板块词及相对收益模式不绘制量柱。
   - `series.volume_shares` 按 `series.dates` 对齐，单位为股。新浪 A 股、腾讯港股和 BaoStock 均直接用股数。仅腾讯 A 股的补缺数据为手（×100，存在整手舍入）。成交量不复权，缺失保留 `null`，不以成交额推算。

## 防错与交易日口径

- 每次日线同步整批抓取 10 个标的的原始行情（内地新浪、港股腾讯）及按日期生效的新浪前复权因子。`close` 为原始价格，`adj_close` 为前复权价，`open/high/low/qfq_close` 为同口径前复权 K 线；日涨跌由相邻前复权收盘价计算。指数不复权。不再混用腾讯后复权价格和 BaoStock 原价。
- 20D 超额 = `(股票期末/期初)/(基准期末/期初) - 1`，从双方都有数据的最近 21 个收盘点取 20 个区间。板块为养殖 ETF 159865，沪深 300 单列。港股收益按港元计算，不含汇兑收益；北京时间 15:15 港股未收盘，剔除未完成日 K。报价、静态收益区间、来源水位和综合热度观察日分别显示，实时刷新只影响报价和估值。
- PB、市值及头均 EV 用页面披露的财报底表重算，不混用实时接口的其他季报口径；港元按标注日期的 HKD/CNY 折算。无可靠汇率拒绝导出。东财按同一观测日的名次和市场池配对，不前填名次；抖音全零端点保留原始响应并隔离，水位只看有效 `hot_index`。少于两源时不输出综合分，热度卡片优先使用最近完整观察日。
- 入库前校验 OHLC、时间、价格连续性、交易日完整性、成交量单位及腾讯独立收盘报价；任一日线源失败则整批不覆盖，错误见 `meta_sync_log` 和 systemd 日志。导出前重算收益、热度、估值等一致性约束。定时发布只接受干净且与远端对齐的 `main`，提交前再查摘要和内容；浏览器核验 SHA-256 和超额，非法或过期实时报价退回标明日期的静态值。

## 无付费重建与验收

先在独占采集锁下用 SQLite 在线备份创建独立副本，保留原始库与归档；不要直接复制正在写入的 WAL 数据库文件。以下命令只对副本运行，不推送。`rebuild-market` 仅请求免费行情和因子，`compute-export` 和 `verify-export` 离线。

```bash
python3 scripts/pig_heat_v2.py rebuild-market --data-dir "$DB_COPY_ROOT" --export-dir "$CHECK_OUTPUT"
python3 scripts/pig_heat_v2.py compute-export --data-dir "$DB_COPY_ROOT" --export-dir "$CHECK_OUTPUT"
python3 scripts/pig_heat_v2.py verify-export --export-dir "$CHECK_OUTPUT"
python3 scripts/pig_heat_v2.py backup --data-dir "$DB_COPY_ROOT" --verify-restore
```

## 成交量补录与验证

常规日行情同步自动写入成交量。若只需对已有 K 线补空缺，可在本目录运行下列命令，使用已有 SQLite 的隔离副本和独立输出目录。`sync-volume` 不重算热度、不改价格、不调用付费接口、不发布；`--baostock-dir` 可选。

```bash
python3 scripts/pig_heat_v2.py sync-volume --data-dir "$DB_COPY_ROOT" --export-dir "$CHECK_OUTPUT" --baostock-dir "$BAOSTOCK_DAILY_DIR"
python3 -m pytest -q scripts
python3 scripts/check_volume_ui.py "$CHECK_OUTPUT"  # 需要 Playwright 和 Chromium
```

补录前应先确认副本中 `db/pig_heat.sqlite3` 的日 K 已更新。发布时从最新数据库统一导出数据和清单，勿用测试快照覆盖新数据。

## 口径与免责声明

- 本面板展示的是**相对自身平时的异常关注度**，并非绝对人气榜或收益预测。学术研究表明散户注意力冲击常伴随短期情绪波动，请结合基本面与估值独立判断。
- 第 3 屏估值对比与小沙盘基于公开季报底表与实时现价动态重算，情景测算仅作研究辅助，不构成任何投资建议。
