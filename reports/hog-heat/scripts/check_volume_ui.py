"""Offline Chromium smoke check: python check_volume_ui.py [export-directory]."""

import hashlib
import json
import sys
from datetime import date
from pathlib import Path

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def check(browser, payload, mobile):
    width = 390 if mobile else 1366
    page = browser.new_page(viewport={"width": width, "height": 900}, is_mobile=mobile, has_touch=mobile)
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        url = route.request.url
        raw = json.dumps(payload, ensure_ascii=False).encode()
        if url.split("?", 1)[0].endswith("/index.html"):
            route.fulfill(path=ROOT / "index.html", content_type="text/html")
        elif "/data/manifest.json?" in url:
            route.fulfill(json={"data_file": "heat-v2.json", "sha256": hashlib.sha256(raw).hexdigest()})
        elif "/data/heat-v2.json?" in url:
            route.fulfill(body=raw, content_type="application/json")
        else:
            route.abort()

    page.route("**/*", serve)
    page.goto("http://localhost/index.html")
    page.locator("#dailyVolume").wait_for()
    gaps = page.locator("#heatGaps")
    missing = {eid for source in payload["meta"]["sources_status"].values()
               for eid in source.get("missing_entities", [])}
    assert gaps.is_visible() == bool(missing)
    if missing:
        warning = gaps.inner_text()
        assert payload["meta"]["heat_observation_date"] in warning
        assert all(e["name"] in warning for e in payload["entities"] if e["entity_id"] in missing)
    for entity in payload["entities"]:
        if entity["tier"] == 1:
            latest = entity["latest"]
            row = page.locator(f'#tierTableBody [data-eid="{entity["entity_id"]}"]')
            assert latest["rs_end"][5:] in row.inner_text() and latest["rs_start"][5:] in row.inner_text()
            assert str(latest["close"]) in row.inner_text() or f'{latest["close"]:.2f}' in row.inner_text()
    page.locator("#dualChartWrap").evaluate("e => e.scrollIntoView({block: 'center', behavior: 'instant'})")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    def assert_alignment():
        assert page.evaluate("""() => {
            const candles = [...document.querySelectorAll('#dualSvg > rect[stroke]')];
            const bars = [...document.querySelectorAll('#dailyVolume rect')];
            const cross = document.querySelector('#dualCross');
            const hit = document.querySelector('#dualHit');
            return bars.length > 0 && bars.every(b => {
                const c = candles.find(x => x.getAttribute('x') === b.getAttribute('x'));
                return c && c.getAttribute('stroke') === b.getAttribute('fill')
                    && c.getAttribute('width') === b.getAttribute('width')
                    && c.getBoundingClientRect().bottom < b.getBoundingClientRect().top
                    && Math.abs(b.getBoundingClientRect().bottom - hit.getBoundingClientRect().bottom) < 1;
            }) && +cross.getAttribute('y2') === +hit.getAttribute('y') + +hit.getAttribute('height')
                && hit.getBoundingClientRect().bottom < document.querySelector('#navSvg').getBoundingClientRect().top;
        }""")

    def inspect(series):
        assert_alignment()
        bar = page.locator("#dailyVolume rect").nth(10)
        day = bar.get_attribute("data-date")
        vol = series["volume_shares"][series["dates"].index(day)]
        box = bar.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        if mobile:
            page.touchscreen.tap(x, y)
        else:
            page.mouse.move(x, y)
        # Phones read the values below the chart; the floating tooltip would cover the candles.
        tip = page.locator("#chartReadout" if mobile else "#dualTooltip")
        tip.wait_for()
        weekday = "一二三四五六日"[date.fromisoformat(day).weekday()]
        page.wait_for_function("s => document.querySelector(s).innerText.includes('股')", arg="#chartReadout" if mobile else "#dualTooltip")
        assert f"{day}（周{weekday}）" in tip.inner_text() and f"{vol:,} 股" in tip.inner_text(), tip.inner_text()
        assert tip.bounding_box()["x"] + tip.bounding_box()["width"] <= width
        assert not mobile or not page.locator("#dualTooltip").is_visible()
        assert abs(page.locator("#dualCross").bounding_box()["x"] - x) < 1
        return x, y

    def wait_change(previous):
        page.wait_for_function("old => document.querySelector('#rangeBadge').textContent !== old", arg=previous)
        assert_alignment()

    stocks = {e["entity_id"]: e["series"] for e in payload["entities"] if e["entity_type"] == "stock"}
    badge = page.locator("#rangeBadge")
    x, y = inspect(stocks["001201.SZ"])
    previous = badge.text_content()
    if mobile:
        session = page.context.new_cdp_session(page)
        for event, points in [("touchStart", [x]), ("touchMove", [x + 40]), ("touchEnd", [])]:
            session.send("Input.dispatchTouchEvent", {"type": event, "touchPoints": [{"x": px, "y": y} for px in points]})
        wait_change(previous)
        previous = badge.text_content()
        for event, points in [("touchStart", [160, 220]), ("touchMove", [110, 270]), ("touchEnd", [])]:
            session.send("Input.dispatchTouchEvent", {"type": event, "touchPoints": [{"x": px, "y": y} for px in points]})
    else:
        page.keyboard.down("Control")
        for _ in range(4):
            page.mouse.wheel(0, -120)
            page.wait_for_timeout(60)
        wait_change(previous)
        for _ in range(4):
            page.mouse.wheel(0, 120)
            page.wait_for_timeout(60)
        page.keyboard.up("Control")
        page.wait_for_function("t => document.querySelector('#rangeBadge').textContent === t", arg=previous)
        page.keyboard.down("Control")
        page.mouse.wheel(0, -120)
        page.keyboard.up("Control")
        wait_change(previous)
        previous = badge.text_content()
        handle = page.locator("#navHandleL").bounding_box()
        page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + 3)
        page.mouse.down()
        page.mouse.move(handle["x"] - 90, handle["y"] + 3)
        page.mouse.up()
    wait_change(previous)
    page.locator('[data-days="30"]').click()
    page.wait_for_function("document.querySelector('#rangeBadge').textContent.endsWith('30天')")
    page.locator('.ent-chip[data-eid="02419.HK"]').click()
    assert not page.locator("#dailyVolume").count()
    page.locator('.ent-chip[data-eid="001201.SZ"]').click()
    page.locator("#dualChartWrap").evaluate("e => e.scrollIntoView({block: 'center', behavior: 'instant'})")
    inspect(stocks["02419.HK"])
    for mode in ("pct", "excess"):
        page.locator(f'[data-mmode="{mode}"]').click()
        assert not page.locator("#dailyVolume").count()
    page.locator('[data-mmode="kline"]').click()
    assert_alignment()
    page.goto("http://localhost/index.html?id=SECTOR_HOG")
    page.locator("#dualSvg").wait_for()
    assert not page.locator("#dailyVolume").count()
    if not mobile:
        # Legacy and date-shifted arrays must leave the whole volume track empty.
        dr = stocks["001201.SZ"]
        original = dr.pop("volume_shares")
        for bad in (None, original[1:]):
            if bad is not None:
                dr["volume_shares"] = bad
            page.goto("http://localhost/index.html")
            page.locator("#dailyVolume").wait_for()
            assert not page.locator("#dailyVolume rect").count()
            assert "暂无数据" in page.locator("#chartLegend").inner_text()
        dr["volume_shares"] = original
        # Even a correctly hashed payload must never render the corrupted 20D value.
        latest = payload["entities"][0]["latest"]
        rs = latest["rs_20d_sector"]
        latest["rs_20d_sector"] = 17.4889
        page.goto("http://localhost/index.html")
        page.locator("#errBanner").wait_for()
        assert not page.locator("#tierTableBody tr.entity-row").count()
        latest["rs_20d_sector"] = rs
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    data = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data"
    payload = json.loads((data / "heat-v2.json").read_text())
    manifest = json.loads((data / "manifest.json").read_text())
    assert manifest["sha256"] == hashlib.sha256((data / "heat-v2.json").read_bytes()).hexdigest()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for mobile in (False, True):
            check(browser, payload, mobile)
        browser.close()
    print("PASS: volume bars, dates, colors, tooltip, zoom, navigator, mobile gestures and mode changes")
