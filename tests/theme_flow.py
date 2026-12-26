from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome")
    for theme, width in [("dark", 390), ("light", 1280), ("dark", 1280)]:
        page = b.new_page(viewport=dict(width=width, height=930), color_scheme=theme)
        posted = []

        def mock(route):
            posted.append(route.request.post_data_json)
            route.fulfill(json={"ok": True})

        page.route("**/api/subscriptions/interval", mock)
        page.route("**/api/subscriptions/import", mock)
        page.goto("http://127.0.0.1:18879/subscriptions")
        page.get_by_role("button", name="更多操作").click()
        menu = page.get_by_role("menu")
        menu.wait_for()
        page.wait_for_timeout(300)
        menu.screenshot(path=f"demo/menu-{theme}-{width}.png")
        print(menu.evaluate("e=>getComputedStyle(e).backgroundColor"), flush=True)
        assert not page.get_by_role("menuitem", name="设置").count()
        page.keyboard.press("Escape")
        page.locator('nav a[href="/settings"]').click()
        page.locator('a[href="#subscriptions"]').click()
        page.locator("#subscriptions").wait_for()
        page.get_by_label("个人 RSS 链接", exact=True).wait_for()
        page.wait_for_timeout(450)
        page.screenshot(path=f"demo/settings-{theme}-{width}.png")
        print(
            page.locator("#subscriptions").evaluate(
                "e=>getComputedStyle(e).backgroundColor"
            ),
            flush=True,
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        field = page.get_by_label("检查间隔（分钟）")
        field.fill("67")
        page.get_by_role("button", name="保存", exact=True).click(timeout=3500)
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="导入订阅").click()
        chooser.value.set_files(
            {"name": "test.json", "mimeType": "application/json", "buffer": b"[]"}
        )
        page.wait_for_timeout(500)
        assert posted == [dict(minutes=67), dict(rows=[])], posted
        page.close()
    b.close()
