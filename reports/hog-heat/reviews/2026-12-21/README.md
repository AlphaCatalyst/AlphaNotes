# 生猪热点面板 V2 · 顶部热度图和 K 线第二轮实测

2026-12-21 · [在线面板](https://alphacatalyst.github.io/AlphaNotes/reports/hog-heat/) · [原 Issue #14](https://github.com/AlphaCatalyst/AlphaNotes/issues/14) · [测试版本](https://github.com/AlphaCatalyst/AlphaNotes/tree/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat)

**最能解释“点几次就找不到刚才的图”的操作**是误点滑块说明文字、拖动过程中图表上下挪动、切股导致同一条线换色。最影响历史复盘的是综合热度会随新数据重新计算，个别历史信号跨过了颜色阈值。建议将两类问题分开验证。

[下载 1,485 行跨版本核对表](heat-20261218-diff.csv) · [查看复核脚本](compare_snapshots.py)

以下补充发现已拆为 7 条 GitHub Issue，见[跟踪清单](https://github.com/AlphaCatalyst/AlphaNotes/issues/14#issuecomment-7916579235)。测试用桌面鼠标操作。默认页面宽 720px，另用 390px 和 1440px 视口核对布局，没有使用实体手机。以下均为 2026 年的观察日。历史数据以仓库快照为准。

## 一、四条最短的复现路径

| 优先级 | 操作 | 观察到的结果 | 建议验收 |
|---|---|---|---|
| 高 | 东瑞 → 综合热度 → K 线 → 3M。只点滑块上面第一行「时间轴缩放滑块」的说明文字，位置在整块左侧约四分之一 | 没有碰到把手，09-19 至 12-17 变成 **01-13 至 04-12**。窗口仍写 90 天，热度全空，底下写无峰。数字随点击横坐标变化。宽屏也能复现 | 说明文字、空隙不接收导航手势。点击文字不改变日期、基日、预设和数据 |
| 高 | 东瑞 → 小红书 → 贴合有数区间。水平拖动左把手，跨过 09-13 后再拖回 | 提示条插入后，图顶从 y=259 变为 315，滑块从 y=638 变为 694，反向操作又上移 56px。鼠标松开后落在别处 | 同一次拖动中把手和主图的纵向位置不变。提示条预留空间或放到图外 |
| 高 | 「牧原＋生猪＋猪价」→ 加东瑞和神农 → 取消牧原 | 起初生猪和东瑞同蓝，猪价和神农同绿。取消牧原，生猪变红，猪价变蓝，和东瑞同色。图例有虚实线，读数表只用同色圆点 | 热词按稳定代码配色。所有选入顺序都维持同一颜色，浮窗保留虚实线或独立图形 |
| 高 | 从 K 线选牧原＋东瑞，看到「相对涨跌幅」高亮，取消牧原。再选两股，先点一下已经高亮的「相对涨跌幅」，再取消牧原 | 第一遍只剩东瑞时显示 K 线，第二遍却显示相对涨跌幅。自动切换有提示，按钮背后仍保留上次单股模式 | 点已选按钮不应改变后续行为。返回单股的规则固定，或者在切换前明确标注将回到哪个模式 |

[导航手势的监听范围](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L2386-L2432) · [数据起点提示](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1563-L1576) · [颜色表](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L845-L857) · [下轨模式选择](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1418-L1434)

## 二、数据和图形容易让人得出不同的结论

### 历史热度能否代表当时看得到的信号？

比较 12 月 18 日 [00:44 版](https://github.com/AlphaCatalyst/AlphaNotes/blob/24c867a47a15b2c5886cc4a86e959f379c78911e/reports/hog-heat/data/heat-v2.json) 与 [09:16 版](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/data/heat-v2.json)。两个相邻版本之间[只更新了数据和清单](https://github.com/AlphaCatalyst/AlphaNotes/commit/f61eee131db646676d0b18f878d37d33ea8f4ed1)。排除刚补取来源的 12 月 16、17 日，只取截至 12 月 15 日两版均有综合值的标的日。逐行核对小红书搜索、用户、互动，抖音指数，东财名次、分位以及三路已发布的标准分。

| 覆盖对象 | 可比标的日 | 综合热度 H 数值有变 | 跨过主图颜色阈值 |
|---|---:|---:|---:|
| 7 只股票 | 1,337 | 459 | 3 |
| 2 个关键词 | 148 | 66 | 0 |
| 合计 | 1,485 | 525 | 3 |

最大变动 0.05σ。**只有 3 条改变分档**。这里用面板显示精度，按 [上轨实际着色](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L900) 判断，不能把全部数值变动都当成信号反转。

| 公司与观察日 | 00:44 版 | 09:16 版 | 图上变化 |
|---|---:|---:|---|
| 神农 11-07 | +0.99σ | +1.02σ | 中性 → 升温 |
| 神农 12-04 | −0.99σ | −1.01σ | 中性 → 降温 |
| 牧原 12-14 | −1.00σ | −0.99σ | 降温 → 中性 |

神农 11-07 的三路标准分在两版都是 −0.02、+0.66、+2.68。单项标准化使用当日以前的数据，但[跨平台相关系数取整段末尾 120 天](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/scripts/pig_heat_v2.py#L1124-L1142)，[整段使用同一组系数并回写历史](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/scripts/pig_heat_v2.py#L1281-L1290)。这给后来的数据影响早期综合分留下了路径。切换前端显示区间本身不会触发这一步。

**建议验收**　每个观察日只用此前可得样本估计相关系数，或固定并注明参数版本。对同一套历史输入追加未来 30 天，早期综合分和颜色应保持一致。若真实来源修订，保留首次发布版和修订版，分别显示事件发生日和数据首次可见时间。峰值需后续数据确认时，单列确认日。用首次可见时间判断谁领先。

### 休市区间画出了没有逐日成交依据的走势

牧原 → 相对涨跌幅 → 关闭两条基准 → 拖到 09-27 至 10-10。09-30 的区间涨幅为 +1.77%，10-08 为 −1.39%。10-01 至 10-07 悬停显示休市或无值，图上却是跨七天的实线斜坡，MA5 和 MA20 也跨越休市空档。切回 K 线时这几天是空白。

保留共同自然日轴便于观察热度，休市段断线或用带说明的虚线。避免用斜率暗示价格在某个假日拐头。另将区间拖至 10-01 至 10-14，收益轴会在不同高度同时出现「−0%」「+0%」，请按可见波幅调整刻度精度并标出真实零线。[曲线绘制与刻度](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L2007-L2025)

### 两种比较会出现相反的排序

| 操作 | 实测 | 改进 |
|---|---|---|
| 12-17 牧原和东瑞卡片 → 两股对比 → 小红书 | 卡片牧原 82、东瑞 163。曲线牧原 470、东瑞 214。前者为综合水平相对历史中位数的指数，后者为原始搜索分。单股搜索分旁的 σ 也基于合成水平 | 分列「原始搜索分」和「相对自身历史的关注度指数（中位数=100）」，说明 σ 的来源。比较谁更受关注和谁异常升温要分开 |
| 12-17 牧原＋德康 → 东财人气 | 德康第 350、牧原第 491，图线德康更高。按各自池子，德康前 12.44%、牧原前 8.80%，牧原更靠前 | 现有池子说明保留。跨市场默认按各自分位画，浮窗列名次、样本数与分位。分位也不能直接代表绝对关注人数 |

[小红书指数计算](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/scripts/pig_heat_v2.py#L1256-L1263) · [上轨取值](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1664-L1674) · [东财对比](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1710-L1742)

## 三、鼠标和控件容易误读的地方

| 操作 | 实测 | 建议 |
|---|---|---|
| 牧原＋生猪＋猪价 → 取消两条基准 | 沪深 300 消失，养殖 ETF 仍画在下轨，12-17 浮窗仍显示 −0.9% | 如必须保留代理基准，明确标为固定。否则尊重取消勾选 |
| 牧原＋东瑞 → 取消牧原再加回 | 组合、日期、基日没变，底部缩略图从牧原价格变为东瑞价格。第一项是热词时则改用 ETF，缩略图没有名称 | 显示预览对象和指标，允许固定，避免因选择顺序改变 |
| 神农 → 三源同屏拆解 → 1M → 12-17 | 指向抖音 +2.6σ 的峰，唯一高亮点仍在小红书 −0.8σ。鼠标纵向从 480 移到 539，圆点都在 540 | 三线各有同色圆点或高亮离指针最近的一条，浮窗对应行同步强调 |
| 牧原 → 抖音 → 关闭叠加搜索热度 → 1Y | 搜索线消失，标题仍写「综合热度＋搜索热度」。11-13 和 11-16 的事件标签重叠，移动几像素会读到其他日期。3M 宽屏也有交叠 | 标题随开关变化，邻近事件合并或错层，点标签定位准确日期 |
| 牧原 → 3M → 分别读 10-21、11-13 的成交量 | 浮窗分别是 45,268,150 股和 59,137,539 股，图例始终显示 12-17 的 2360.5 万股 | 图例注明「区间末日」或联动显示选中日，保留末日和选中日的区分 |
| 东瑞 → 小红书 → 拖到年初 | 同屏提示已覆盖 96 天、请查看近 91 天。主图右拖看更早，滑块右拖看更晚 | 统一实际跨度，提示说明拖哪一个区域。图上明确区分未收录、样本不足和零值 |

[导航预览](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1344-L1354) · [基准线](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1993-L1999) · [三源悬浮点](https://github.com/AlphaCatalyst/AlphaNotes/blob/f61eee131db646676d0b18f878d37d33ea8f4ed1/reports/hog-heat/index.html#L1794-L1804)

## 四、屏幕宽度对读图的影响

- **390px 宽，神农 1Y K 线**。每根实体宽约 0.53 CSS 像素，鼠标横坐标 330、331、332 依次落到 12-14、12-15、12-17，在当前缩放和整数坐标下跳过了 12-16。建议提供键盘逐交易日浏览，或放大后精确定位。
- **390px 宽，全部 9 标的**。主图约 317 × 135px，标题渲染高度约 4px，导航把手约 4 × 10px。3M 悬停 11-13，浮窗约 301 × 465px，遮住两轨和滑块。建议将读数放在图外，事件详情折叠，多股可按行浏览。
- **1440px 宽**。说明文字误触和事件标签碰撞仍能复现。单纯放大图表解决不了这些问题。

## 建议回归顺序

1. 先固定图表和滑块位置，收窄可点击区域，统一模式切换规则和颜色。
2. 再验证历史数据只使用当时可得的输入，区分休市、缺失和真实零值，统一比较口径。
3. 最后用相同操作测试三种宽度。每次回到原组合，核对绘图对象、预览对象、基日和鼠标所指事件是否还是原来的内容。

## GitHub 任务链接

- [#15 时间轴误触与拖动跳位](https://github.com/AlphaCatalyst/AlphaNotes/issues/15)
- [#16 组合、颜色、基准和缩略图](https://github.com/AlphaCatalyst/AlphaNotes/issues/16)
- [#17 历史热度回写与信号时点](https://github.com/AlphaCatalyst/AlphaNotes/issues/17)
- [#18 小红书和东财比较口径](https://github.com/AlphaCatalyst/AlphaNotes/issues/18)
- [#19 休市连线与收益刻度](https://github.com/AlphaCatalyst/AlphaNotes/issues/19)
- [#20 十字线、事件与成交量](https://github.com/AlphaCatalyst/AlphaNotes/issues/20)
- [#21 窄屏逐日定位和浮窗](https://github.com/AlphaCatalyst/AlphaNotes/issues/21)
