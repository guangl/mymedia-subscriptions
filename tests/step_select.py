from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(channel="chrome")
    page = browser.new_page()
    page.goto("http://127.0.0.1:18879/subscriptions")
    page.get_by_text("添加订阅", exact=True).click()
    page.get_by_role("button", name="番剧", exact=True).click()
    prev = page.get_by_role("button", name="上一季", exact=True)
    nxt = page.get_by_role("button", name="下一季", exact=True)
    control = page.get_by_label("选择季度", exact=True).first
    prev.wait_for()
    page.mouse.move(0, 0)
    for theme in ["dark", "light"]:
        page.emulate_media(color_scheme=theme)
        for width in [390, 1280]:
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(450)
            styles = [
                item.evaluate(
                    """el=>{const s=getComputedStyle(el);return [el.getBoundingClientRect().y,s.height,s.border,s.borderRadius,s.backgroundColor]}"""
                )
                for item in [prev, control, nxt]
            ]
            print(theme, width, styles, flush=True)
            page.locator(".airTools").screenshot(path=f"demo/step-{theme}-{width}.png")
            assert styles[0] == styles[1] == styles[2]
            assert page.evaluate("document.documentElement.scrollWidth") == width
    prev.click()
    assert prev.is_disabled()
    control.click()
    page.get_by_role("option").nth(2).click()
    assert nxt.is_disabled()
    prev.click()
    assert prev.is_enabled() and nxt.is_enabled()
    browser.close()
