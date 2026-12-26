from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(channel="chrome")
    for width in (390, 1280):
        page = browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        page.on("pageerror", lambda msg: errors.append(str(msg)))
        page.goto("http://127.0.0.1:18879/subscriptions")
        page.wait_for_timeout(2100)
        print(page.locator("body").inner_text()[:130], flush=True)
        page.screenshot(path=f"demo/calendar-{width}.png")
        print(page.evaluate("document.documentElement.scrollWidth"), errors, flush=True)
        assert page.locator("button.subRow").count() == int(
            page.locator(".heading p").first.inner_text().split()[0]
        )
        page.locator("button.subRow").first.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for()
        assert "暂停订阅" in dialog.inner_text() or "恢复订阅" in dialog.inner_text()
        assert "正则" not in dialog.inner_text()
        page.keyboard.press("Escape")
        page.get_by_role("button", name="更多操作").click()
        assert not page.get_by_role("menuitem", name="设置").count()
        page.keyboard.press("Escape")
        page.locator('nav a[href="/settings"]').click()
        page.locator('a[href="#subscriptions"]').click()
        page.locator("#subscriptions").wait_for()
        assert page.get_by_text("启动调度").count() == 0
        page.locator('nav a[href="/subscriptions"]').click()
        requests = []
        page.on(
            "request",
            lambda r: (
                requests.append(r.post_data_json)
                if r.url.endswith("/discover")
                else None
            ),
        )
        page.get_by_role("button", name="添加订阅", exact=True).click()
        tiles = page.locator(".subTypes button")
        assert tiles.count() == 6
        assert page.locator(".subTypes button:disabled").count() == 5
        assert not requests
        page.screenshot(path=f"demo/add-{width}.png")
        page.get_by_role("button", name="番剧", exact=True).click()
        page.locator(".subResult").first.wait_for(timeout=20000)
        assert requests == [{"kind": "anime", "q": ""}]
        assert page.locator(".subDays button").count() == 7

        def click(name):
            page.get_by_role("button", name=name, exact=True).click()

        page.locator(".airSticker").first.wait_for()
        page.wait_for_timeout(3500)
        page.screenshot(path=f"demo/air-{width}.png")
        print("times", page.locator(".airProgress").inner_text(), flush=True)
        assert page.evaluate("document.documentElement.scrollWidth") == width
        page.get_by_label("选择季度", exact=True).first.click()
        page.get_by_role("option").nth(2).wait_for(timeout=3000)
        assert page.get_by_role("option").count() == 3
        page.wait_for_timeout(250)
        page.screenshot(path=f"demo/season-{width}.png")
        page.get_by_role("option").nth(2).click()
        page.locator(".calendarTile").first.wait_for(timeout=20000)
        assert page.locator(".subDays button").count() == 7
        assert not page.locator(".airProgress").count()
        page.locator("label", has_text="海报墙").click()
        page.locator(".calendarTile").nth(24).wait_for(state="attached", timeout=20000)
        assert page.get_by_role("button", name="下一季").is_disabled()
        assert page.locator(".subDays").count() == 0
        print("next season", page.locator(".calendarTile").count(), flush=True)
        click("上一季")
        page.locator(".calendarTile").nth(24).wait_for(state="attached", timeout=20000)
        click("上一季")
        page.locator(".calendarTile").nth(24).wait_for(state="attached", timeout=20000)
        page.locator("label", has_text="时间表").click()
        click("下一季")
        page.get_by_role("button", name="周二", exact=True).click()
        page.wait_for_function(
            "Array.from(document.querySelectorAll('.calendarTile img')).some(i=>i.naturalWidth>0)",
            timeout=20000,
        )
        page.wait_for_timeout(2500)
        page.screenshot(path=f"demo/anime-{width}.png")
        assert page.evaluate("document.documentElement.scrollWidth") == width
        page.get_by_placeholder("搜索番剧").fill("柯南")
        page.get_by_role("button", name="搜索", exact=True).click()
        page.locator(".subResult").first.wait_for(timeout=20000)
        assert requests[-1] == {"kind": "anime", "q": "柯南"}
        page.get_by_text("返回日历").click()
        page.get_by_text("返回类型").click()
        assert tiles.count() == 6
        assert not errors
        page.close()
    browser.close()
