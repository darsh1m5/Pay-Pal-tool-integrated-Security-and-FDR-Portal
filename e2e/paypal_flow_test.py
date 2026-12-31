"""Browser test of the PayPal flows, without a PayPal account or network access.

The real app runs in this process. PayPal's API is replaced by the same fake the backend tests use,
and the PayPal checkout page is replaced by a small page with "Pay" and "Cancel" links.

    backend/.venv/bin/python e2e/paypal_flow_test.py [--browser-path /path/to/chrome]
"""

import argparse
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "e2e" / "screenshots"
PORT = 8011
BASE = f"http://localhost:{PORT}"

tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.update(
    DATABASE_URL=f"sqlite:///{(Path(tmp.name) / 'e2e.db').as_posix()}",
    UPLOAD_DIR=str(Path(tmp.name) / "uploads"),
    RUN_SCHEDULER="0",
    AUTO_SEED="1",
    DEMO_MODE="1",
    APP_BASE_URL=BASE,
    PAYPAL_CLIENT_ID="e2e-client",
    PAYPAL_CLIENT_SECRET="e2e-secret",
    PAYPAL_CURRENCY="USD",
    PAYPAL_INR_PER_UNIT="83",
)
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend" / "tests")]

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from playwright.sync_api import Page, Route, expect, sync_playwright  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import paypal  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Fdr, FdrStatus, Institution, User  # noqa: E402
from app.rules import RuleContext  # noqa: E402
from test_payments import FakePayPal  # noqa: E402

fake = FakePayPal()


def start_server() -> uvicorn.Server:
    paypal._transport = httpx.MockTransport(fake)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 40
    while not server.started:
        assert time.time() < deadline, "backend did not start"
        time.sleep(0.2)
    return server


def set_up_data() -> int:
    """Deccan Crest owes Rs 8,30,000 and has one released deposit. Returns that deposit's id."""
    with SessionLocal() as db:
        inst_id = db.scalar(select(User.institution_id).where(User.email == "deccan.crest@fdrportal.demo"))
        held = RuleContext.load(db).held_by_institution.get(inst_id, 0.0)
        db.get(Institution, inst_id).required_deposit = Decimal(str(held)) + 830000
        fdr = Fdr(
            institution_id=inst_id, fdr_number="E2E-RELEASED-001", bank_name="State Bank of India",
            amount=Decimal("800000"), maturity_amount=Decimal("830000"), interest_rate=Decimal("7"),
            issue_date=date.today() - timedelta(days=500), maturity_date=date.today() - timedelta(days=30),
            status=FdrStatus.released, lien_to_aicte=True,
        )
        db.add(fdr)
        db.commit()
        return fdr.id


def paypal_checkout_page(route: Route) -> None:
    order_id = parse_qs(urlsplit(route.request.url).query)["token"][0]
    fake.approve(order_id)
    back = f"{BASE}/payments/return?token={order_id}"
    route.fulfill(
        content_type="text/html",
        body=f'<h1>Fake PayPal</h1><a id="pay" href="{back}">Pay</a> <a id="cancel" href="{back}&cancelled=1">Cancel</a>',
    )


def sign_in(page: Page, email: str, password: str) -> None:
    page.goto(f"{BASE}/login")
    page.evaluate("localStorage.clear()")
    page.goto(f"{BASE}/login")
    page.fill('input[type="email"]', email)
    page.fill('input[type="password"]', password)
    page.click('button:has-text("Sign in to portal")')
    page.wait_for_selector('button[title="Sign out"]')


def shot(page: Page, name: str) -> None:
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(500)
    page.screenshot(path=str(SHOTS / name))


def run(browser_path: str | None) -> None:
    fdr_id = set_up_data()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=browser_path)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("https://www.sandbox.paypal.com/**", paypal_checkout_page)

        sign_in(page, "deccan.crest@fdrportal.demo", "Inst@2026")
        card = page.get_by_test_id("paypal-shortfall-card")
        expect(card).to_contain_text("₹8,30,000")
        shot(page, "30_paypal_shortfall.png")

        card.get_by_role("button", name="with PayPal").click()
        page.click("#cancel")
        expect(page.get_by_text("Payment cancelled")).to_be_visible()
        assert fake.calls("POST", "/capture") == 0
        print("  ✓ Cancelling on PayPal charges nothing")

        page.click("text=Back to home")
        card.get_by_role("button", name="with PayPal").click()
        fake.lose_capture_reply = True
        page.click("#pay")
        expect(page.get_by_text("Payment not confirmed yet")).to_be_visible()
        shot(page, "31_paypal_unconfirmed.png")
        page.click('button:has-text("Check again")')
        expect(page.get_by_text("Payment received")).to_be_visible()
        assert fake.calls("POST", "/capture") == 1
        shot(page, "32_paypal_received.png")
        print("  ✓ A lost reply is recovered with one capture")

        page.click("text=Payment history")
        expect(page.locator("main tbody tr")).to_have_count(2)
        shot(page, "33_payments.png")
        page.locator("tbody tr", has_text="Completed").click()
        expect(page.get_by_text("PayPal payment received")).to_be_visible()
        shot(page, "34_payment_detail.png")
        print("  ✓ Payment history and details")

        sign_in(page, "approver@fdrportal.demo", "Approve@2026")
        page.goto(f"{BASE}/deposits/{fdr_id}")
        refund = page.get_by_test_id("paypal-refund-card")
        refund.get_by_label("PayPal receiver email").fill("institution@example.com")
        refund.get_by_role("button", name="Send refund").click()
        expect(refund).to_contain_text("Pending")
        shot(page, "35_paypal_refund_pending.png")
        fake.settle_payout("BATCH-1", "SUCCESS")
        refund.get_by_role("button", name="Check status").click()
        expect(refund).to_contain_text("Completed")
        print("  ✓ Refund is pending until PayPal settles it")

        sign_in(page, "auditor@fdrportal.demo", "Audit@2026")
        page.goto(f"{BASE}/payments")
        page.locator("main tbody tr").first.click()
        expect(page.get_by_text("PayPal refund settled")).to_be_visible()
        expect(page.get_by_role("button", name="Check status with PayPal")).to_have_count(0)
        page.goto(f"{BASE}/audit")
        page.click('button:has-text("Check the record"), button:has-text("Verify integrity")')
        page.wait_for_selector("text=Intact.")
        print("  ✓ Auditor can read but not act; audit chain intact")

        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{BASE}/payments")
        shot(page, "36_payments_mobile.png")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "page scrolls sideways on a phone"
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-path", default=None, help="Use this Chrome instead of Playwright's Chromium")
    args = parser.parse_args()
    if not (ROOT / "frontend" / "dist" / "index.html").is_file():
        npm = "npm.cmd" if sys.platform == "win32" else "npm"
        subprocess.run([npm, "run", "build"], cwd=ROOT / "frontend", check=True)
    SHOTS.mkdir(parents=True, exist_ok=True)
    server = start_server()
    try:
        run(args.browser_path)
    finally:
        server.should_exit = True
    print("ALL PAYPAL BROWSER CHECKS PASSED")
