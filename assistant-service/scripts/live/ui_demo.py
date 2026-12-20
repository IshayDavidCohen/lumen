"""Headless click-through of the live Assistant page (Vite with mocked batches, live backend)."""
import re
import sys

from playwright.sync_api import expect, sync_playwright
from ui_common import APP

URL = f"{APP}/assistant"
OUT = "/out"
results = []


def check(name, fn):
    try:
        fn()
        results.append((name, True, ""))
        print("PASS ", name, flush=True)
    except Exception as exc:  # noqa: BLE001
        results.append((name, False, str(exc).splitlines()[0][:200]))
        page.screenshot(path=f"{OUT}/fail-{len(results)}.png")
        print("   ", " | ".join(l.strip() for l in str(exc).splitlines()[1:6]), flush=True)
        print("FAIL ", name, "-", str(exc).splitlines()[0][:200], flush=True)


with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 1400, "height": 950})
    console_errors, failed = [], []
    page.on("console", lambda m: m.type == "error" and console_errors.append(m.text))
    page.on("requestfailed", lambda r: failed.append(f"{r.method} {r.url} {r.failure}"))
    page.on("response", lambda r: ":8100" in r.url and r.status >= 500 and failed.append(f"{r.status} {r.url}"))
    page.goto(URL)
    composer = page.get_by_label("Message")

    def choose(mode, batches):
        page.get_by_role("radio", name=re.compile(mode, re.I)).click()
        picker = page.get_by_label("Select batches")
        if batches is not None and picker.count():
            picker.click()
            page.get_by_label("Search batches").fill("")  # the search persists between openings
            for opt in page.get_by_role("option").all():
                if opt.get_attribute("aria-selected") == "true":
                    opt.click()
            for b in batches:
                page.get_by_label("Search batches").fill(b)
                option = page.get_by_role("option", name=re.compile(b)).first
                if option.get_attribute("aria-selected") != "true":
                    option.click()
            page.keyboard.press("Escape")

    def send(text):
        composer.fill(text)
        page.get_by_label("Send").click()

    def graph():
        choose("graph", ["batch-0419"])
        send("Plot mean latency by iteration")
        expect(page.locator(".js-plotly-plot").last).to_be_visible(timeout=20000)
        page.screenshot(path=f"{OUT}/1-graph.png")

    def follow_up():
        send("Exclude iteration 2")
        expect(page.locator(".js-plotly-plot")).to_have_count(2, timeout=20000)

    def history():
        expect(page.get_by_role("navigation", name="Conversations")).to_contain_text(
            "Plot mean latency by iteration", timeout=10000)

    def analyze():
        choose("analyze", ["batch-0419", "batch-0420"])
        send("What changed between these batches?")
        expect(page.get_by_text(re.compile("Compared with batch-0419, batch-0420"))).to_be_visible(timeout=20000)
        page.screenshot(path=f"{OUT}/2-analyze.png", full_page=True)

    def stop():
        choose("graph", ["batch-0419"])
        send("Plot mean latency by iteration #slow")
        expect(page.get_by_role("status").last).to_be_visible(timeout=10000)
        page.reload()  # reload mid-reply: polling resumes
        expect(page.get_by_role("status").last).to_be_visible(timeout=10000)
        page.get_by_label("Stop").click()
        expect(page.get_by_text(re.compile("stopped|cancel", re.I)).last).to_be_visible(timeout=10000)
        page.screenshot(path=f"{OUT}/3-stopped.png")

    def retry():
        send(f"Plot mean latency by iteration #fail {__import__('uuid').uuid4().hex[:6]}")  # fails once per text
        expect(page.get_by_role("alert").last).to_be_visible(timeout=15000)
        charts = page.locator(".js-plotly-plot").count()
        page.get_by_role("button", name=re.compile("retry", re.I)).last.click()
        # Retry resends the request as a new turn; the failed reply stays in history with its error.
        expect(page.locator(".js-plotly-plot")).to_have_count(charts + 1, timeout=20000)
        page.screenshot(path=f"{OUT}/4-retried.png")

    for name, fn in [("graph on batch-0419 renders a Plotly chart", graph),
                     ("follow-up 'Exclude iteration 2' adds a second chart", follow_up),
                     ("history sidebar lists the conversation", history),
                     ("analyze on 0419 + 0420 answers", analyze),
                     ("reload mid-reply resumes, Stop cancels", stop),
                     ("#fail shows an error, Retry recovers", retry)]:
        check(name, fn)
    real = [f for f in failed if "ERR_ABORTED" not in f]  # aborted by the app (reload, AbortSignal): benign
    check("no 5xx or failed requests to the backend", lambda: (_ for _ in ()).throw(AssertionError(real)) if real else None)
    print("console errors:", console_errors[:5])
    browser.close()
print(f"{sum(r[1] for r in results)}/{len(results)} UI checks passed")
sys.exit(0 if all(r[1] for r in results) else 1)
