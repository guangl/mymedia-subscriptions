import json
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright

from subscriptions import app
from subscriptions.engine import Engine

with TemporaryDirectory(dir="demo") as tmp, sync_playwright() as p:
    app.engine = Engine(Path(tmp) / "state.json")
    app.st = app.engine.state
    app.PREVIEW = True

    def local(route):
        result = app.command(
            route.request.url.split("/")[-1], route.request.post_data_json
        )
        if isinstance(result, dict):
            route.fulfill(json=result)
        else:
            route.fulfill(json=json.loads(result.body))

    browser = p.chromium.launch(channel="chrome")
    page = browser.new_page(viewport={"width": 390, "height": 900})
    page.route("**/api/subscriptions/state", local)
    page.route("**/api/subscriptions/save", local)
    page.route("**/api/subscriptions/delete", local)
    page.goto("http://127.0.0.1:18879/subscriptions")
    page.get_by_text("添加订阅", exact=True).click()
    page.get_by_role("button", name="番剧", exact=True).click()
    page.locator(".subResult img").first.wait_for(timeout=15000)
    tile = page.locator(".calendarTile").first
    assert (
        tile.locator(".posterFrame img").evaluate(
            "el => getComputedStyle(el).objectFit"
        )
        == "cover"
    )
    art = tile.locator(".posterFrame").bounding_box()
    plus = tile.locator(".subMark").bounding_box()
    assert abs(art["width"] / art["height"] - 2 / 3) < 0.01
    assert (
        0 <= plus["y"] - art["y"] < 12
        and 0 <= art["x"] + art["width"] - plus["x"] - plus["width"] < 12
    )
    tile.locator(".workCard").click()
    tile.locator('.workCard[aria-pressed="true"]').wait_for(timeout=6000)
    assert page.get_by_role("dialog").count() == 0
    page.locator(".calendarTile").nth(1).locator(".subMark").click()
    page.locator('.calendarTile [aria-pressed="true"]').nth(1).wait_for()
    assert len(app.st["shows"]) == 2 and not app.st["jobs"]
    assert all(
        x["automatic"] and " / " not in x["title"] for x in app.st["shows"].values()
    )
    page.wait_for_timeout(2000)
    page.screenshot(path="demo/anime-390.png")
    print(
        "saved",
        next(iter(app.st["shows"].values()))["title"],
        "covers",
        page.locator(".subResult img").count(),
    )
    page.set_viewport_size({"width": 1280, "height": 900})
    page.wait_for_timeout(1300)
    page.screenshot(path="demo/anime-1280.png")
    print(
        page.locator(".subCalendar").evaluate(
            "(el)=>getComputedStyle(el).gridTemplateColumns"
        )
    )
    dialogs = []

    def reject_dialog(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", reject_dialog)
    tile.locator(".subMark").click()
    assert not dialogs
    tile.locator('.workCard[aria-pressed="false"]').wait_for()
    assert len(app.st["shows"]) == 1 and not app.st["jobs"]
    browser.close()
