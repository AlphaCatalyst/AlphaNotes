"""Offline consistency checks using published aggregates. Run with pandas and NumPy."""
from pathlib import Path

import numpy as np
import pandas as pd

DATA = Path(__file__).resolve().parent / "data"


def read(name, size):
    table = pd.read_csv(DATA / (name + ".csv"))
    assert len(table) == size, name
    return table


def fit(frame, value="EV亿"):
    x = np.column_stack((np.ones(len(frame)), np.log(frame.预计总出栏万头),
                         frame["负债率%"] / 10))
    y = np.log(frame[value].to_numpy())
    result = []
    for m in (x[:, :2], x):
        beta = np.linalg.lstsq(m, y, rcond=None)[0]
        result.append(1 - np.var(y - m @ beta) / np.var(y))
    return np.round(100 * np.array([*result, np.expm1(beta[2])]), 1)


for year, rows in read("timing", 32).groupby("年份"):
    leaders = rows[rows.非牧温样本反弹排名 <= 5]
    print(year, "前五至4月末已见顶", (leaders.相对4月末天数 <= 0).sum())
print(read("groups", 6).to_string(index=False))

prices = read("supply", 16)
x, y = np.log1p(prices.loc[prices.用于拟合 == 1, ["母猪同比%", "现货同比%"]].to_numpy().T / 100)
k, b = np.polyfit(x, y, 1)
n = 3602 * .985 * .9845
t = .9845
ratio = np.array([(3602 + 3602 * .985 + n) / 3, n * (t + t**2 + t**3) / 3])
ratio /= prices.iloc[-2:, 2].to_numpy()
base = prices.iloc[-2:, 1].to_numpy()
print("斜率 截距 R²", k, b, 1 - np.var(y - k*x) / y.var())
print("拟合外推", base * np.exp(b) * ratio**k)
for growth, power in ((.02, 3), (.02, 5), (.02, 6), (.04, 5)):
    print("单头增幅 弹性 Q3/Q4", growth, power, (base * (ratio * (1+growth))**-power).round(2))

peaks = read("peaks", 32)
small = peaks[~peaks.公司.isin(["牧原股份", "温氏股份"])].dropna(subset=["峰值隐含强季年化倍数"])
rel = small["下半年更强季度年化10倍亿元"] / small.峰值亿元
print("样本 低估 ±20%以内", len(rel), (rel < 1).sum(), ((rel - 1).abs() <= .2).sum())
print(small.groupby("周期年").峰值隐含强季年化倍数.median())

ev = read("ev", 20)
expected = read("expectations", 18)
assert np.allclose(expected["峰前当年预计生猪总出栏万头"], ev["预计总出栏万头"][:18])
np.testing.assert_allclose(ev.市值亿元 + ev.净债务代理亿 + ev.少数股东权益亿, ev.EV亿, atol=.00002)
hist = ev[ev.年份 < 2026]
common = set(hist[hist.年份 == 2022].公司) & set(hist[hist.年份 == 2024].公司)
for year, frame in hist.groupby("年份"):
    med = frame.groupby(frame["负债率%"] >= 70)[["市值元每头", "EV元每头"]].median()
    print(year, med, "折价%", (100 * (1 - med.loc[True] / med.loc[False])).round(1))
    print("R²(出栏)、R²(加负债率)、每10个百分点变化，单位%")
    print("市值", fit(frame, "市值亿元"), "EV", fit(frame), "共同样本", fit(frame[frame.公司.isin(common)]))
    slopes = [fit(frame.drop(i))[-1] for i in frame.index]
    print("逐一剔除", min(slopes), max(slopes))

order = ["东瑞股份", "巨星农牧"]
now = ev[ev.年份 == 2026].set_index("公司").loc[order]
cap, debt = now.市值亿元.to_numpy(), (now.EV亿-now.市值亿元).to_numpy()
rates = ev[ev.年份 == 2024].set_index("公司").loc[order].EV元每头.to_numpy()/10000
cases = read("scenarios", 77)
values = cases.iloc[:, :2].to_numpy() * rates - debt
np.testing.assert_allclose(values, cases.iloc[:, 6:8].to_numpy(), atol=.001)
print("恢复2024估值，东瑞/巨星打平所需万头", ((rates * [200, 450] - debt) / cap)[::-1] * cap / rates + debt / rates)
print("现价每头EV相等，巨星万头", 200 * now.EV亿.iloc[1] / now.EV亿.iloc[0])
print("涨幅相等所需东瑞溢价", ((450*rates[1]-debt[1])*cap[0]/cap[1]+debt[0])/200/rates[1]-1)
for q in (455, 360):
    for price in (15.5, 18, 19, 20):
        shares = np.array([2.57784001, 5.22979624])
        per_share = np.array([160, q]) * .12 * (price - np.array([11.5, 12])) / shares
        print("巨星肥猪万头 全国价 东瑞/巨星每股", q, price, per_share.round(2))
