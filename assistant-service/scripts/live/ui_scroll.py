"""Scroll pinning when the composer grows: pinned views stay at the bottom; a reader stays put."""
import sys
from playwright.sync_api import sync_playwright
from ui_common import APP, DEMO, seeded

CID = seeded(DEMO)
GAP = "(() => { const s = document.querySelector('main section .overflow-y-auto, section .overflow-y-auto'); \
return s.scrollHeight - s.scrollTop - s.clientHeight; })()"
TOP = "document.querySelector('section .overflow-y-auto').scrollTop"
ok = True


def report(name, cond, detail):
    global ok
    ok &= cond
    print("PASS " if cond else "FAIL ", name, detail, flush=True)


with sync_playwright() as p:
    page = p.chromium.launch().new_page(viewport={"width": 1400, "height": 800})
    page.goto(f"{APP}/assistant/{CID}")
    page.locator(".js-plotly-plot").nth(1).wait_for()
    page.wait_for_timeout(1500)
    composer = page.get_by_label("Message")
    report("starts pinned to the bottom", page.evaluate(GAP) < 2, page.evaluate(GAP))

    composer.fill("line\n" * 8)  # the composer grows by several lines
    page.wait_for_timeout(400)
    report("pinned: a growing composer keeps the bottom in view", page.evaluate(GAP) < 2, f"gap={page.evaluate(GAP)}")
    page.screenshot(path="/out/scroll-pinned.png")

    composer.fill("")
    page.wait_for_timeout(300)
    page.evaluate("document.querySelector('section .overflow-y-auto').scrollTop = 200")  # reading earlier messages
    page.wait_for_timeout(300)
    before = page.evaluate(TOP)
    composer.fill("line\n" * 8)
    page.wait_for_timeout(400)
    report("reading: a growing composer does not move the view", page.evaluate(TOP) == before,
           f"scrollTop {before} -> {page.evaluate(TOP)}")
    composer.fill("")
    page.wait_for_timeout(300)
    report("reading: a shrinking composer does not move the view", abs(page.evaluate(TOP) - before) < 2,
           f"scrollTop {before} -> {page.evaluate(TOP)}")
sys.exit(0 if ok else 1)
