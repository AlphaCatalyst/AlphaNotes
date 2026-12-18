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
   - 北京时间 `09:15` 热度日更及备份，`15:15` 记录内地收盘时段的分时快照，`16:30` 起核验两地收盘日线。分时、原始归档、GFS 备份和待发布数据均保存在仓库外。参见下方切换步骤。
4. **单股 K 线与日成交量**
   - 成交量与 K 线共用日期、缩放窗口和十字准星，收盘价不低于开盘价为红色，否则为绿色。悬停或轻触查看当日股数；多股、板块词及相对收益模式不绘制量柱。
   - `series.volume_shares` 按 `series.dates` 对齐，单位为股。新浪 A 股、腾讯港股和 BaoStock 均直接用股数。仅腾讯 A 股的补缺数据为手（×100，存在整手舍入）。成交量不复权，缺失保留 `null`，不以成交额推算。

## 防错与交易日口径

- 每次日线同步整批抓取 10 个标的的原始行情（内地新浪、港股腾讯）及按日期生效的新浪前复权因子。`close` 为原始价格，`adj_close` 为前复权价，`open/high/low/qfq_close` 为同口径前复权 K 线；日涨跌由相邻前复权收盘价计算。指数不复权。不再混用腾讯后复权价格和 BaoStock 原价。
- 20D 超额 = `(股票期末/期初)/(基准期末/期初) - 1`，从双方都有数据的最近 21 个收盘点取 20 个区间。板块为养殖 ETF 159865，沪深 300 单列。港股收益按港元计算，不含汇兑收益；北京时间 15:15 港股未收盘，剔除未完成日 K。报价、静态收益区间、来源水位和综合热度观察日分别显示，实时刷新只影响报价和估值。
- PB、市值及头均 EV 用页面披露的财报底表重算，不混用实时接口的其他季报口径；港元按标注日期的 HKD/CNY 折算。无可靠汇率拒绝导出。东财按同一观测日的名次和市场池配对，不前填名次；抖音全零端点保留原始响应并隔离，水位只看有效 `hot_index`。少于两源时不输出综合分，热度卡片优先使用最近完整观察日。
- 入库前校验 OHLC、时间、价格连续性、交易日完整性、成交量单位及腾讯独立收盘报价；任一日线源失败则整批不覆盖，错误见 `meta_sync_log` 和 systemd 日志。导出前重算收益、热度、估值等一致性约束。定时发布只接受干净且与远端对齐的 `main`，提交前再查摘要和内容；浏览器核验 SHA-256 和超额，非法或过期实时报价退回标明日期的静态值。

## 日常数据 PR：管理员切换手册

**适用范围**：仅 `AlphaCatalyst/AlphaNotes`。开发机定时任务不再直推 `main`，不使用 Actions 的 `GITHUB_TOKEN`，不执行任何 PR 代码。建分支、开 PR、签发 Check、合并均由专用 GitHub App 的短期安装令牌完成，PR 和合并事件可正常触发后续工作流及 Pages。不要把 App 私钥交给 Actions、仓库或 PR。

- 每次仅允许从当时的 `main` 生成一个直接子提交，恰好修改 `reports/hog-heat/data/{heat-v2.json,manifest.json}` 两个普通文件。基准配置、公式、热度权重、财报、来源、事件、文字、脚本、权限、工作流不能借数据更新改动。主干以外的 PR 文件只用 Git 读取，绝不签出执行。
- 采集器和独立复核器分别核验时间、日历、相对收益、基准、前复权因子、OHLC、成交量股数、排名热度及估值。开发机对照私有原始归档，并比较私有导出字节、Git 树、远程提交和父 SHA。签发的 `hog-heat-integrity` 绑定 head SHA。自动合并另查专用 App ID、Check ID、PR 作者及来源、审查状态和 `main`，传预期 head SHA 给 squash API；GitHub 严格最新基线规则负责阻止最后一刻的 `main` 漂移。合并后复核父提交和整棵树。分支、标签、讨论或审核发生变化则转人工。
- [港交所全日收市竞价](https://www.hkex.com.hk/Global/Exchange/FAQ/Securities-Market/Trading/CAS?sc_lang=zh-HK)在北京时间 16:08–16:10 随机收市，数据商可能再延迟。保留原 `15:15` 启动时刻，仅先采一次分时；在 `16:30 / 16:50 / 17:30` 至多三次免费重建，成功即停，等待时不持有数据库锁。港股时间戳必须达到 `16:08` 且日期、价量等对齐，不能仅因报价相同判定收盘。半日市、异地休市、异常除权、新旧数据冲突宁可暂停待审。

### 分阶段启用（只由管理员操作）

1. **准备**：创建只安装到本仓库的专用 GitHub App，仓库权限仅 `Contents: read/write`、`Pull requests: read/write`、`Checks: read/write` 和默认 `Metadata: read`。不授予管理、工作流、强推或保护绕过权限，无需 webhook、Actions 写权限或原生 auto-merge。确认允许 squash；不要启用合并队列。开发机 Python 3.10+ 需原有采集依赖及受维护的 `cryptography`，Git、`flock`、`tar`；收盘服务超时应覆盖等候和复核（建议至少 3 小时）。私钥置于仓库外 root 专用目录，归 root，权限 `0600`。不要在 Git、日志或聊天里粘贴凭据。
2. **切换**：避开任务执行期，人工审核并合并本次程序 PR，立即在生产工作区确认无改动，`git fetch origin main && git switch main && git merge --ff-only origin/main`，确认与 `origin/main` 一致。旧脚本即便拉到新代码也可能继续执行旧直推逻辑，必须在下一轮之前切妥。执行 `python3 -B -m pytest -q -p no:cacheprovider reports/hog-heat/scripts`。不要手动运行付费 `sync-heat` 做验收。
3. **只建 PR**：为早晚两个 service 配置仓库外 root 专有 `EnvironmentFile`（不改 timer），保留原数据目录及原有采集环境变量。设置下列变量，`PIG_APPROVED_COMMIT` 为人工审核通过的主干完整 SHA。若使用 systemd drop-in，更新后由管理员 `systemctl daemon-reload`，不重启或补跑已执行任务。先在 `pr` 模式等正常调度，确认真实 PR 仅含两文件且 Check 来自该 App，人工合并一次，验证 Pages 摘要和备份。下一步前确保人工 PR 签发命令的管理员可用。

   ```ini
   PIG_PR_MODE=pr
   PIG_APP_ID=<App ID，不是 Client ID>
   PIG_INSTALLATION_ID=<安装 ID>
   PIG_APP_KEY=<仓库外绝对路径>
   PIG_APPROVED_COMMIT=<经人工审核的 40 位 SHA>
   ```

4. **严格保护后才可自动合并**：在 GitHub Settings → Rules → Rulesets 为 `main` 设置 Active 的分支规则：必须经 PR、禁止删除及强推、无 bypass（含 App）、必需检查 `hog-heat-integrity`，来源选此 App，勾选 Require branches to be up to date before merging。不可选 Any source 或 GitHub Actions。不得取消原有审查要求；如有全局必需审批，仍须人工完成，不能为 App 设豁免。该规则针对所有 PR，先实测一次下述普通代码 PR 流程；如果规则读取结果缺失、无来源绑定或无法保证无绕过，保留 `pr` 模式。
5. **启用**：只在上述实测完成后，把两个 service 的 `PIG_PR_MODE` 设为 `auto`。定时发布仅处理自身生成并校验的日常数据 PR；不扫描或合并其他 PR。检查日志里的合并 SHA、树、Pages 部署结果及实际清单摘要。脚本、配置、`.github` 等受信文件变更后需人工验收、快进生产工作区并更新批准 SHA。

### 普通代码 PR 额外步骤（只签发，不合并）

启用上述必需检查后，每个普通代码/规则 PR 都需要**主机管理员及 GitHub 仓库管理员**确认。仅支持本仓库普通分支，不能使用保留前缀 `hog-heat/`、App 创建的 PR 或纯数据 PR。先更新分支到最新 `main`、关闭该 PR 原生自动合并和队列，完成代码审查及测试，记录审核过的完整 head SHA。生产机管理员只在与远端同步的干净 `main` 根目录、受信环境中执行（加载上述 App 变量，勿签出 PR）：

```bash
python3 -B reports/hog-heat/scripts/confirm_code_pr.py <PR编号> <已审完整head_SHA>
```

命令要求交互式 root 终端。按隐藏提示在本机输入管理员本人短期 GitHub 用户令牌（只需本仓库 Metadata 读，用于 `/user` 与仓库管理员身份核对；不作为参数、不写盘），再按提示输入包含仓库、PR 编号和完整 SHA 的确认语。程序在确认前后复查主干和 PR。此处安装令牌只申请 Contents、PR 读和 Checks 写，唯一业务写入为签发 Check。**仍须人工在 GitHub 完成合并**；此命令不批准 review、不切换分支、不合并。若 head 或 base 改变，重新审查、更新并确认新 SHA。

### 失败恢复与回退

- `PIG_PR_MODE=pr` 退回只建 PR；缺省或 `local` 只采集备份并保留私有候选，明确报未发布。切换模式不影响已启动进程；若在途需立即停止发布，先在 GitHub 把 PR 转草稿或关闭并核查状态，必要时由管理员暂停 App。保留原线上验证快照；切勿恢复直推脚本或解除保护。
- 早报先采集、备份，再访问 GitHub。仓库外 `$PIG_HEAT_DATA_DIR/outbox/日期/{heat,eod}` 保存候选和 `ready.json`。同日普通重启不会再收费；即使超时或中断也拒绝再次付费。有完整票据、同日未超过 3 小时且基线未变时，可在原 service 环境执行 `reports/hog-heat/scripts/publish_pig_heat_v2.sh heat --resume`（或 `eod --resume`），只复核与续发，不再采集。无票据、写请求结果未知、分支冲突、换基线或过期均须人工核对，不能删票据、强推或重跑付费流程。
- 如果已合并错误变更，按普通人工 PR 流程回退相应改动，核实恢复后的 Pages 和数据库，保留原始归档。恢复时从 `pr` 再到 `auto`；不得将未经复核的旧快照直接覆盖新数据。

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
