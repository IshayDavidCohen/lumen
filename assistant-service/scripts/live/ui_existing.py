"""Existing Lumen workflows still work next to the Assistant (VITE_MOCK=true)."""
import re
import sys
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright
from ui_common import APP

results = []


def check(name, cond, detail=""):
    results.append(cond)
    print("PASS " if cond else "FAIL ", name, "" if cond else detail, flush=True)


with sync_playwright() as p:
    page = p.chromium.launch().new_page(viewport={"width": 1400, "height": 900})
    errors = []
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.on("pageerror", lambda e: errors.append(str(e)))

    for path, text in [("/dashboard", None), ("/ingest", None), ("/topology", None), ("/datasets", None)]:
        page.goto(APP + path)
        page.wait_for_load_state("networkidle")
        check(f"{path} renders", page.locator("main, #root").first.inner_text().strip() != "")

    # Batches: list, search, open
    page.goto(APP + "/batches")
    search = page.get_by_placeholder("Search batches…")
    expect(search).to_be_visible()
    search.fill("0420")
    expect(page.get_by_text("batch-0420").first).to_be_visible(timeout=10000)
    check("batches: search finds batch-0420", True)
    page.get_by_text("batch-0420").first.click()
    actions = page.get_by_role("complementary", name="Batch actions")
    expect(actions).to_be_visible(timeout=10000)
    check("batches: opening a batch shows its details and actions", "open=batch-0420" in page.url, page.url)
    page.screenshot(path="/out/batches-open.png")

    # A file's iteration opens in Data with a batch/iteration filter
    files = page.get_by_role("region", name="Files in batch").or_(page.locator("[aria-label='Files in batch']"))
    files.locator("[aria-expanded]").first.click()
    link = files.get_by_role("link").first
    expect(link).to_be_visible(timeout=5000)
    sql = parse_qs(urlparse(link.get_attribute("href")).query)["sql"][0]
    check("batches -> Data: the link filters by the batch run and iteration",
          ("run-0420" in sql or "batch-0420" in sql) and "iteration = 0" in sql, sql)
    link.click()
    page.wait_for_url(re.compile(r"/data"), timeout=10000)
    page.wait_for_timeout(1500)
    check("Data: the incoming ?sql is consumed and cleared from the URL", "sql=" not in page.url, page.url)
    page.get_by_role("button", name=re.compile("Execute")).click()
    page.wait_for_timeout(2500)
    page.screenshot(path="/out/data-from-batch.png")
    body = page.locator("body").inner_text()
    check("Data: Execute returns rows for the loaded query",
          bool(re.search(r"\d+ rows?", body)) and not re.search(r"query failed|syntax error", body, re.I),
          body[-400:])

    # Data on its own
    page.goto(APP + "/data")
    page.wait_for_load_state("networkidle")
    check("Data: page renders with the Execute action",
          page.get_by_role("button", name=re.compile("Execute")).count() > 0)

    # Batches -> Assistant hand-off, no conversation created until sending
    page.goto(APP + "/batches?open=batch-0419")
    page.get_by_role("button", name="Open in Assistant").click()
    page.wait_for_url(re.compile(r"/assistant"), timeout=10000)
    page.wait_for_timeout(1500)
    chips = page.get_by_text("batch-0419")
    check("Open in Assistant: batch-0419 is preselected, the URL is cleaned",
          chips.count() > 0 and "batch=" not in page.url, page.url)
    page.screenshot(path="/out/assistant-handoff.png")

    check("no console errors", not [e for e in errors if "Failed to load resource" not in e], errors[:4])
print(f"{sum(results)}/{len(results)} existing-workflow checks passed")
sys.exit(0 if all(results) else 1)
