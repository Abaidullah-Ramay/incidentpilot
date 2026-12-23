"""Browser smoke test of the Streamlit UI against a running API (fixture mode).

Drives the locally installed Google Chrome through Playwright (``channel="chrome"``; no browser download):
loads the app, starts an investigation on the demo incident, waits for tool decisions and the validated report,
checks the narrow layout, and fails on uncaught page errors. Optionally saves screenshots.

    uv run --group e2e python scripts/ui_smoke.py --screenshots docs/screenshots
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import Page, sync_playwright


def run(base_url: str, shots: Path | None, case_button: str) -> list[str]:
    errors: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page: Page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
        page.goto(base_url, wait_until="networkidle")
        page.get_by_text("IncidentPilot", exact=False).first.wait_for(timeout=30_000)
        page.get_by_text("FIXTURE", exact=False).first.wait_for(timeout=15_000)

        page.get_by_role("button", name=case_button).click()
        page.get_by_text("Reported-service telemetry").wait_for(timeout=20_000)
        page.wait_for_timeout(1500)
        if shots:
            page.screenshot(path=str(shots / "01-incident.png"), full_page=True)

        page.get_by_role("button", name="Start investigation").click()
        page.get_by_role("tab", name="Investigation").click()
        page.get_by_text("Tool decisions").wait_for(timeout=20_000)
        page.get_by_text("Evidence board").first.wait_for(timeout=20_000)
        page.get_by_text("completed").first.wait_for(timeout=30_000)
        page.wait_for_timeout(1500)
        if shots:
            page.screenshot(path=str(shots / "02-investigation.png"), full_page=True)

        page.get_by_role("tab", name="Report").click()
        page.get_by_text("Proposed remediation").wait_for(timeout=20_000)
        page.get_by_text("Requires human approval").first.wait_for(timeout=10_000)
        page.wait_for_timeout(800)
        if shots:
            page.screenshot(path=str(shots / "03-report.png"), full_page=True)

        page.get_by_role("tab", name="Evaluation").click()
        page.wait_for_timeout(1500)
        if shots:
            page.screenshot(path=str(shots / "04-evaluation.png"), full_page=True)

        page.set_viewport_size({"width": 820, "height": 1000})
        page.get_by_role("tab", name="Report").click()
        page.get_by_text("Proposed remediation").wait_for(timeout=10_000)
        page.wait_for_timeout(800)
        if shots:
            page.screenshot(path=str(shots / "05-report-narrow.png"), full_page=True)

        exceptions = page.locator("[data-testid='stException']").count()
        if exceptions:
            errors.append(f"{exceptions} Streamlit exception block(s) rendered")
        browser.close()
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8505")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--case-button", default="Demo · 5xx after rollout")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    errors = run(args.url, args.screenshots, args.case_button)
    if errors:
        print("UI smoke FAILED:\n  " + "\n  ".join(errors))
        return 1
    print("UI smoke passed: incident view, live investigation, report, evaluation and narrow layout rendered.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
