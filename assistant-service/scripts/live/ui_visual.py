"""Visual regression in light and dark: conversation, fullscreen chart, PNG download,
error states, restricted conversation. Screenshots go to /out/<theme>-<state>.png."""
import re
import struct
import sys
import uuid

from playwright.sync_api import expect, sync_playwright
from ui_common import APP, DEMO, seeded

PHASE = sys.argv[1] if len(sys.argv) > 1 else "main"  # main | restricted (run.sh revokes access first)
APP = f"{APP}/assistant"
CID = seeded(DEMO) if PHASE == "main" else None
results = []


def check(name, cond, detail=""):
    results.append(cond)
    print("PASS " if cond else "FAIL ", name, detail if not cond else "", flush=True)


def png_size(path):
    data = open(path, "rb").read(32)
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", data[16:24])


with sync_playwright() as p:
    browser = p.chromium.launch()
    for theme in ("light", "dark"):
        ctx = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
        ctx.add_init_script(f"localStorage.setItem('lumen-theme', '{theme}')")
        page = ctx.new_page()
        errors = []
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        shot = lambda name: page.screenshot(path=f"/out/{theme}-{name}.png")  # noqa: E731

        if PHASE == "main":
            page.goto(f"{APP}/{CID}")
            page.locator(".js-plotly-plot").nth(1).wait_for()
            page.wait_for_timeout(1200)
            check(f"{theme}: theme applied", page.evaluate("document.documentElement.classList.contains('dark')")
                  == (theme == "dark"))
            shot("conversation")

            with page.expect_download() as d:
                page.get_by_label("Download PNG").first.click()
            path = d.value.path()
            size = png_size(path)
            check(f"{theme}: inline Download PNG is a real PNG ({d.value.suggested_filename})",
                  size is not None and size[0] > 300 and size[1] > 200, str(size))

            page.get_by_label("Fullscreen").first.click()
            exit_button = page.get_by_label("Exit fullscreen")
            expect(exit_button).to_be_visible()
            page.wait_for_timeout(800)
            shot("fullscreen")
            with page.expect_download() as d:
                page.get_by_label("Download PNG").last.click()
            size = png_size(d.value.path())
            check(f"{theme}: fullscreen Download PNG is a real PNG", size is not None and size[0] > 300, str(size))
            exit_button.click()
            expect(exit_button).to_have_count(0)
            check(f"{theme}: Exit fullscreen returns to the conversation", True)

            # A failed reply with Retry
            alerts = page.get_by_role("alert").count()
            page.get_by_label("Message").fill(f"Plot mean latency by iteration #fail {uuid.uuid4().hex[:6]}")
            page.get_by_label("Send").click()
            expect(page.get_by_role("alert")).to_have_count(alerts + 1, timeout=15000)
            page.wait_for_timeout(500)
            shot("failed-reply")
            check(f"{theme}: failed reply shows its error and Retry",
                  page.get_by_role("button", name=re.compile("retry", re.I)).count() > 0)

            # The service unreachable: sending shows an error toast, the draft is kept
            page.route(re.compile(r"localhost:8100/"), lambda r: r.abort())
            page.get_by_label("Message").fill("Plot mean latency by iteration")
            page.get_by_label("Send").click()
            expect(page.get_by_text("Unable to connect to the server").first).to_be_visible(timeout=10000)
            shot("api-unreachable")
            check(f"{theme}: unreachable API shows 'Unable to connect to the server'", True)
            page.unroute(re.compile(r"localhost:8100/"))

            # The database down: 503 message from the service
            body = '{"code":"SERVER_ERROR","message":"The assistant database is unavailable. Try again shortly."}'
            page.route(re.compile(r"localhost:8100/.*/messages$"),
                       lambda r: r.fulfill(status=503, body=body, content_type="application/json",
                                           headers={"Access-Control-Allow-Origin": "http://localhost:5173"}))
            page.wait_for_timeout(4500)  # let the previous toast go
            page.get_by_label("Message").fill("Plot mean latency by iteration")
            page.get_by_label("Send").click()
            expect(page.get_by_text("The assistant database is unavailable").first).to_be_visible(timeout=10000)
            shot("database-503")
            check(f"{theme}: 503 shows the service's message", True)
            page.unroute(re.compile(r"localhost:8100/.*/messages$"))

            # Connection lost while a reply runs, then Stop once it is back
            page.wait_for_timeout(4500)
            page.get_by_label("Message").fill("Plot mean latency by iteration #slow")
            page.get_by_label("Send").click()
            expect(page.get_by_role("status").last).to_be_visible(timeout=10000)
            page.route(re.compile(r"localhost:8100/assistant/executions/"), lambda r: r.abort())
            page.wait_for_timeout(9000)
            shot("connection-lost")
            text = page.locator("main, section").last.inner_text()
            check(f"{theme}: polling failures are shown while a reply runs",
                  bool(re.search(r"connection|reconnect|reach", text, re.I)), text[-300:])
            page.unroute(re.compile(r"localhost:8100/assistant/executions/"))
            page.wait_for_timeout(4000)
            page.get_by_label("Stop").click()
            expect(page.get_by_text("Stopped").last).to_be_visible(timeout=10000)
            shot("stopped")
            check(f"{theme}: Stop after reconnecting", True)
        else:
            page.goto(APP)
            item = page.get_by_role("navigation", name="Conversations").get_by_text("Restricted conversation")
            expect(item.first).to_be_visible(timeout=10000)
            shot("restricted-history")
            item.first.click()
            page.wait_for_timeout(1500)
            shot("restricted-opened")
            main = page.locator("section").last
            check(f"{theme}: restricted conversation listed and opens without its hidden turns",
                  page.locator(".js-plotly-plot").count() == 0
                  and "Plot mean latency" not in main.inner_text(), main.inner_text()[:200])
        check(f"{theme}: no console errors", not [e for e in errors if "Failed to load resource" not in e], errors[:3])
        ctx.close()
print(f"{sum(results)}/{len(results)} visual checks passed")
sys.exit(0 if all(results) else 1)
