# 生猪股市热点分析面板（V3）

> 线上访问：[AlphaNotes · 生猪股市热点分析面板](https://alphacatalyst.github.io/AlphaNotes/reports/hog-heat/)

## 核心设计

1. **核心 8 股 + 2 板块词，外加 885573 扩展 25 股**
   - **一级核心（双雄置顶）**：牧原股份（`002714.SZ`）、东瑞股份（`001201.SZ`），配套板块脉冲词「生猪」「猪价」。
   - **二级关注**：温氏股份（`300498.SZ`）、神农集团（`605296.SH`）、德康农牧（`02419.HK`，港股）、巨星农牧（`603477.SH`）、华统股份（`002840.SZ`）、新五丰（`600975.SH`）。温氏只接免费行情、东财人气和 2026Q3 财报；小红书、抖音按未收录处理，只有东财一源时不出综合分。
   - **同花顺猪肉板块 885573 底表**：33 股（含北交所 `920970.BJ`，东财排名用 `SZ920970`、日线取新浪），2026Q3 财报核验（德康港股仅 2026H1，绝不标作 Q3），生猪营收占比按最近一期可拆分披露，缺失写明原因。扩展 25 股只接免费日线和东财人气，失败单独隔离为告警，不影响核心发布。
   - **主基准**：等权、逐日再平衡的纯生猪篮子（牧原、温氏、东瑞、神农、巨星、新五丰；单股视角剔除自身，成员不足 4 只即停算）；养殖 ETF 159865 与沪深300 为次要参考。
2. **4:4:2 多平台稳健综合热度**
   - 小红书蒲公英（40%）× 抖音指数（40%）× 东财人气排名（20%）。
   - 采用**交易日 / 休市日分层 60 日滚动中位数与 MAD 稳健 z**（不含当天，零未来函数，消除周末假降温）并经 `3·tanh(z/3)` 软截断；合成 `H = w′z/√(w′Rw)`，相关矩阵 `R` 只取 `[t−120, t)`。曲线按当日实际来源分段（常规来源齐全为实线，否则点线），表格按 3/3、2/3 分组，不混排绝对分；东财跨池只比分位。
   - **首发冻结**：每个观测日第一次算出的值写入 `fact_heat_first_release` 后不再改动，图表和峰值用首发值，修订值单列 `h_revised`；`first_avail` 记录该值所用来源中最晚的首次可得时间。v3 上线日之前的历史为回算期。
   - **峰值**：只在来源齐全日、按当前窗口检测，同时给出观测日、首次可得时间、次一交易日；观测日休市不给当日收益，超额收益按 `(1+个股)/(1+基准)−1`。
3. **盘中每 10 分钟准实时行情与低频静态发布**
   - 前端打开秒读 `data/manifest.json` + `data/heat-v2.json`（以 `sha256` 参数破缓存，保持仓库精简）；交易时段（A 股 09:25–11:35 / 13:00–15:05，港股 09:30–12:00 / 13:00–16:10，北京时间）通过浏览器直连腾讯公共行情接口每 10 分钟刷新核心 8 股、大盘与养殖 ETF（`159865`）；盘中价只作“盘中参考”胶囊展示，非交易时段置灰，不进入日线、20D 与估值。
   - 北京时间（UTC+8）工作日 `09:15` 热度日更、备份；`15:15` 只留分时末档；`16:30` 起核验两地收盘，必要时 `16:50`、`17:30` 独立复核。交易时段每 10 分钟本地沉淀有效分时至 SQLite WAL 主库，配套原始归档与 GFS 滚动快照备份。
4. **宏观副图、期货曲线与月度销售（全部免费源）**
   - K 线下方：全国能繁母猪存栏（农业农村部季末官方点 + 机构同口径样本环比推算，读数只显示当日已公布的点）与全国生猪现货、大商所生猪主力连续，与主图共用日期轴。
   - 新浪生猪期货曲线；沙盘默认 2027 猪价取 2027 年各合约收盘简单均价（宏观缺失时用配置快照），滑块 8–20 元/kg，显示盈亏平衡线，亏损情景不给 PE 估值。
   - 公司月度销售简报来自巨潮公告，解析器须先复现上月种子值且隐含均重在 80–180 kg 内才接受；德康港股无月报，标缺失。
5. **单股 K 线与日成交量**
   - 成交量与 K 线共用日期、缩放窗口和十字准星，收盘价不低于开盘价为红色，否则为绿色。悬停或轻触查看当日股数；多股、板块词及相对收益模式不绘制量柱。
   - `series.volume_shares` 按 `series.dates` 对齐，单位为股。新浪 A 股、腾讯港股和 BaoStock 均直接用股数。仅腾讯 A 股的补缺数据为手（×100，存在整手舍入）。成交量不复权，缺失保留 `null`，不以成交额推算。

## 防错与交易日口径

- 每次日线同步整批抓取 10 个标的的原始行情（内地新浪、港股腾讯）及按日期生效的新浪前复权因子。`close` 为原始价格，`adj_close` 为前复权价，`open/high/low/qfq_close` 为同口径前复权 K 线；日涨跌由相邻前复权收盘价计算。指数不复权。不再混用腾讯后复权价格和 BaoStock 原价。
- 20D 超额 = `(股票期末/期初)/(基准期末/期初) - 1`，从双方都有数据的最近 21 个收盘点取 20 个区间。板块为养殖 ETF 159865，沪深 300 单列。港股收益按港元计算，不含汇兑收益；北京时间 15:15 港股未收盘，剔除未完成日 K。报价、静态收益区间、来源水位和综合热度观察日分别显示，实时刷新只影响报价和估值。
- PB、市值及头均 EV 用页面披露的财报底表重算，不混用实时接口的其他季报口径；港元按标注日期的 HKD/CNY 折算。无可靠汇率拒绝导出。东财按同一观测日的名次和市场池配对，不前填名次；抖音全零端点保留原始响应并隔离，水位只看有效 `hot_index`。少于两源时不输出综合分，热度卡片优先使用最近完整观察日。
- 入库前校验 OHLC、时间、价格连续性、交易日完整性、成交量单位及腾讯独立收盘报价；任一日线源失败则整批不覆盖，错误见 `meta_sync_log` 和 systemd 日志。导出前重算收益、热度、估值等一致性约束。定时发布只接受干净且与远端对齐的 `main`，提交前再查摘要和内容；浏览器核验 SHA-256 和超额，非法或过期实时报价退回标明日期的静态值。

## 异常隔离与收盘窗口

- TikHub 仅在尚未发送 HTTP 请求的 TCP/TLS 连接失败时退避 1、2 秒，最多建立三次连接。证书错误不重试，POST 一旦开始就不重试、不跟随重定向；可能已扣费时保守计入预算。当天有付费尝试记录（含未完成、失败）则拒绝再次发起付费同步。
- 单次网络故障且其他数据有效时记 `degraded`，日志保留关键词、观察日与请求阶段；按昨日真实有效观测逐源列出 `missing_entities`，缺失不补零、不造综合分。HTTP、格式、预算、行情、计算异常或多次网络失败仍阻止晨报发布，采集命令返回失败也尝试备份。不得为补一个词重跑 `heat`。
- 分时逐标的校验，超过 35 分钟的报价拒收；港股另验汇率。部分拒收时 `meta_sync_log` 记录 `partial`、条数与原因，无有效报价则失败，数据库异常整批回滚。日线仍是全部通过才写，不能用过期报价代替收盘价。
- 15:15 只采末档（向下取整为 15:10），不重建、不等待、不发布。收盘每次只请求免费行情一次；须内地时标不早于 15:00、港股时标不早于当日收盘门槛（常规日 16:08，港股半日市 11:58）、港股日线和报价成交股数一致，并通过全部日线校验。A 股开市而港股全日休市（如圣诞节）时，德康沿用上一港股交易日的有效收盘并在校验日志标明“港股休市”，不阻塞 A 股发布。前两窗若行情尚未结算，记录原因、保留原快照并等后续定时触发；末窗仍未齐则失败告警。远端同步后若已有当日导出，复验通过便跳过。节假日或单边休市不假造共同收盘。
- **交易日历**：`config/trading_calendar.json` 列出 2026–2027 年 A 股（SSE/SZSE/BSE）与港股（HKEX）休市日及港股半日市，并注明来源；超出覆盖年份时打 `CalendarCoverageWarning` 并退回“周一至周五开市”的默认逻辑，须在每年 12 月公告发布后续配。A 股休市日（周末或法定假日）`publish_pig_heat_v2.sh` 在任何 git 同步与付费请求前以 0 退出，`pig_heat_v2.py sync-heat/sync-intraday/sync-eod` 也有同样的前置闸门（人工补采可加 `--ignore-calendar`）。

## 管理员切换与当日免费恢复

须先合并代码，再在开发机以管理员身份、避开运行中任务执行。已有 `alphanotes-pig-eod.service` 应调用 `publish_pig_heat_v2.sh eod` 并设置 `PIG_HEAT_DATA_DIR`。**仅合并代码不会更新 `/etc` 中的 timer**。沿用原定时发布通道，不需要 GitHub App，不更改权限。以下为同日 16:30 后切换并恢复的完整命令；只切换时去掉最后的 `recover` 一行。

```bash
(
  set -euo pipefail
  cd /data/codebase/quant/notes/AlphaNotes
  test "$(git branch --show-current)" = main
  test -z "$(git status --porcelain)"
  git fetch origin main
  git merge --ff-only origin/main
  test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)"
  cd reports/hog-heat
  unit=alphanotes-pig-eod.timer
  drop="$unit.d/20-settled-close.conf"
  dst="/etc/systemd/system/$drop"
  test ! -e "$dst" || cmp "systemd/$drop" "$dst"
  install -D -m 0644 "systemd/$drop" "$dst"
  systemctl daemon-reload
  systemctl enable "$unit"
  systemctl restart "$unit"
  systemctl show "$unit" -p ActiveState -p TimersCalendar -p NextElapseUSecRealtime
  export PIG_HEAT_DATA_DIR=/data/alphasieve/data/pig_heat
  scripts/publish_pig_heat_v2.sh recover 2026-12-21
)
```

核对 `ActiveState=active`、`TimersCalendar` 包含 `15:15`、`16:30,50` 和 `17:30`，时区均为 `Asia/Shanghai`。drop-in 重置原日历、关闭随机延迟和补触发；仅重启 timer，不启动晨报或服务。回退时须**同步回退代码和该 drop-in**（仅移除本次安装的 `20-settled-close.conf`，随后 `systemctl daemon-reload && systemctl restart alphanotes-pig-eod.timer`）；只撤 timer 会失去晚间窗口。

`recover` 限北京时间当天。它仅同步免费日线至生产库并重算、校验，补当日缺失备份且验证还原；已有当日备份则验 SHA-256、不覆盖。不会补请求热度或伪造遗漏分时，也不会改仓库数据、提交或推送。跨日不要用旧日期强行恢复，让下一轮正常日更按最新数据重建。

**管理员发布**：取命令末尾 `Verified recovery` 输出的目录为 `OUT`，在 `reports/hog-heat` 下用 `python3 scripts/pig_heat_v2.py verify-export --export-dir "$OUT"` 复核。确认尚无更新快照，按仓库现有审查流程将其中 `heat-v2.json` 和 `manifest.json` **同时**更新至 `reports/hog-heat/data/` 并审批合入；不要传库、原始响应或备份。也可等待下一次正常定时发布，无需额外运行晨报。若没有合规人工发布权限，恢复本身不等同上线。

Pages 部署成功后，从 `reports/hog-heat` 运行（`OUT` 为实际发布的导出目录）：

```bash
(
  set -eu
  check=$(mktemp -d)
  trap 'rm -rf -- "$check"' EXIT
  url=https://alphacatalyst.github.io/AlphaNotes/reports/hog-heat/data
  for f in manifest.json heat-v2.json; do
    curl -fsS "$url/$f?verify=$(date +%s)" -o "$check/$f"
    cmp "$OUT/$f" "$check/$f"
  done
  python3 scripts/pig_heat_v2.py verify-export --export-dir "$check"
)
```

## 无付费重建与验收

先在独占采集锁下用 SQLite 在线备份创建独立副本，保留原始库与归档；不要直接复制正在写入的 WAL 数据库文件。以下命令只对副本运行，不推送。`rebuild-market` 仅请求免费行情和因子，`compute-export` 和 `verify-export` 离线。

离线与免费回放（不需要生产库）：`scripts/replay.py` 把已发布快照的原始热度观测回放进临时库，再跑 v3 全流程；`free-rebuild` 额外实时请求新浪/腾讯日线、东财人气与宏观免费源，付费接口在进程内被替换为直接报错，且拒绝写入 `data/`。

```bash
python3 scripts/replay.py free-rebuild --out "$(mktemp -d)"
python3 scripts/pig_heat_v2.py verify-export --export-dir "$OUT/export"
```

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
- 估值对比与小沙盘基于公开财报底表与最近收盘价重算（盘中价只作参考，不进入估值）；完全成本超过 90 天或未标注月份置灰，不进沙盘默认值。情景测算仅作研究辅助，不构成任何投资建议。
