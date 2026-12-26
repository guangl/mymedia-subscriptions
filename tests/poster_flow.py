from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(channel="chrome")
    page = browser.new_page(
        viewport={"width": 1280, "height": 900},
        device_scale_factor=2,
        color_scheme="dark",
    )
    page.goto("http://127.0.0.1:18879/subscriptions")
    page.get_by_text("添加订阅", exact=True).click()
    with page.expect_response("**/api/subscriptions/discover") as response:
        page.get_by_role("button", name="番剧", exact=True).click()
    rows = response.value.json()
    print(len(rows), sum(bool(x.get("poster")) for x in rows), flush=True)
    art = page.locator(".calendarTile img").first
    art.wait_for()
    page.wait_for_function(
        "Array.from(document.querySelectorAll('.calendarTile img')).slice(0,6).every(i=>i.naturalWidth>240)"
    )
    print(
        page.locator(".calendarTile img").evaluate_all(
            "els=>els.slice(0,6).map(i=>[i.naturalWidth,i.naturalHeight,i.clientWidth])"
        ),
        flush=True,
    )
    page.wait_for_timeout(2500)
    page.screenshot(path="demo/poster-hd.png")
    page.route("**/anime_covers/**/*.jpg", lambda route: route.abort())
    page.reload()
    page.get_by_text("添加订阅", exact=True).click()
    page.get_by_role("button", name="番剧", exact=True).click()
    page.wait_for_function(
        "document.querySelector('.calendarTile img')?.naturalWidth>0"
    )
    assert "w240.webp" in art.get_attribute("src")
    print("fallback OK")
    browser.close()
