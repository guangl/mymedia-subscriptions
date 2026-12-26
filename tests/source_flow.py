from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(channel="chrome")
    for width in (390, 1280):
        page = browser.new_page(
            viewport=dict(width=width, height=900), color_scheme="dark"
        )
        page.goto("http://127.0.0.1:18879/subscriptions")
        page.get_by_role("button", name="更多操作").click()
        assert not page.get_by_role("menuitem", name="设置").count()
        page.keyboard.press("Escape")
        page.locator('nav a[href="/settings"]').click()
        page.locator('a[href="#subscriptions"]').click()
        page.locator("#subscriptions").wait_for()
        field = page.get_by_label("个人 RSS 链接", exact=True)
        field.wait_for()
        assert field.get_attribute("type") == "password"
        assert page.evaluate("document.documentElement.scrollWidth") == width
        page.screenshot(path=f"demo/anibt-{width}.png")
        field.fill("https://invalid.example/rss/subscriptions.xml?key=redaction-test")
        page.get_by_role("button", name="连接并同步").click()
        page.get_by_text("请粘贴 AniBT", exact=False).wait_for(timeout=4000)
        assert "redaction-test" not in page.locator("body").inner_text()
        assert field.input_value() == ""
        page.locator('nav a[href="/subscriptions"]').click()
        page.get_by_role("button", name="更多操作").click()
        page.get_by_role("menuitem", name="下载任务").click()
        page.get_by_label("资源链接", exact=True).fill("orel_demo")
        page.route(
            "**/api/subscriptions/torrent",
            lambda route: route.fulfill(
                json={"name": "orel_demo.torrent", "content": "ZDQ6aW5mb2RlZQ=="}
            ),
        )
        with page.expect_download(timeout=4000) as pending:
            page.get_by_role("button", name="下载种子").click()
        assert pending.value.suggested_filename == "orel_demo.torrent"
        assert page.evaluate("document.documentElement.scrollWidth") == width
        print(width, "ok", flush=True)
        page.close()
    browser.close()
