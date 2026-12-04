"""
Whisky Auctioneer Lot Scraper
-----------------------------
Resilient Playwright scraper for extracting auction lot metadata to CSV.
Designed to handle WAF rate-limiting  gracefully via persistent browser
profiles, sequential pacing, and automatic resume/retry queues.
"""

import argparse
import asyncio
import csv
import logging
import random
import re
from datetime import datetime
from pathlib import Path
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

# --- Configuration ---
PROFILE_DIR = Path("browser_profile")
OUTPUT_DIR = Path("output")
FINAL_CSV = OUTPUT_DIR / "lots_data.csv"
FAILED_CSV = OUTPUT_DIR / "failed_lots.csv"

CSV_HEADERS = [
    "LOT", "TITLE", "URL", "CURRENT BID", "THUMBNAIL URL",
    "ABV", "SIZE", "CLOSE DATE", "DESCRIPTION",
    "AGE", "VINTAGE", "CASK TYPE", "REGION",
]

FAILED_HEADERS = [
    "LOT", "TITLE", "URL", "CURRENT BID", "THUMBNAIL URL",
    "ABV_PREVIEW", "SIZE_PREVIEW", "REASON", "TIMESTAMP",
]

# Known WAF / interstitial messages that signal temporary access restriction
SECURITY_PHRASES = (
    "establishing a secure connection",
    "hold tight",
    "access denied",
    "checking your browser",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


class AccessRestrictedError(Exception):
    """Raised when the site returns HTTP 403/429 or a security challenge page."""


def build_auction_url(month: str, year: str) -> str:
    return f"https://whiskyauctioneer.com/whisky-auctions/{month.lower()}-{year}-auction/lots"


# --- CSV & State Persistence ---

def load_existing_lot_ids(csv_path: Path) -> set[str]:
    """Read already-scraped Lot IDs so interrupted runs resume without duplicates."""
    if not csv_path.is_file():
        return set()
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        return {row["LOT"].strip() for row in csv.DictReader(f) if row.get("LOT")}


def append_csv_row(csv_path: Path, headers: list[str], row: dict) -> None:
    """Append a single row and flush immediately so progress survives crashes."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.is_file()
    with csv_path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        if write_header:
            writer.writeheader()
        writer.writerow(row)
        f.flush()


def log_failed_lot(lot: dict, reason: str) -> None:
    append_csv_row(
        FAILED_CSV,
        FAILED_HEADERS,
        {
            "LOT": lot.get("sku", ""),
            "TITLE": lot.get("title", ""),
            "URL": lot.get("link", ""),
            "CURRENT BID": lot.get("current_bid", "0"),
            "THUMBNAIL URL": lot.get("first_img_url", ""),
            "ABV_PREVIEW": lot.get("abv_preview", ""),
            "SIZE_PREVIEW": lot.get("size_preview", ""),
            "REASON": reason,
            "TIMESTAMP": datetime.now().isoformat(timespec="seconds"),
        },
    )


def load_failed_lots() -> list[dict]:
    """Load unique failed lots for --retry-failed recovery passes."""
    if not FAILED_CSV.is_file():
        return []
    lots, seen = [], set()
    with FAILED_CSV.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            sku = (row.get("LOT") or "").strip()
            if sku and sku not in seen:
                seen.add(sku)
                lots.append({
                    "sku": sku,
                    "title": row.get("TITLE", ""),
                    "link": row.get("URL", ""),
                    "current_bid": row.get("CURRENT BID", "0"),
                    "first_img_url": row.get("THUMBNAIL URL", ""),
                    "abv_preview": row.get("ABV_PREVIEW", ""),
                    "size_preview": row.get("SIZE_PREVIEW", ""),
                })
    return lots


def remove_from_failed_csv(sku: str) -> None:
    """Clean up a lot from the failed queue once it succeeds on retry."""
    if not FAILED_CSV.is_file():
        return
    with FAILED_CSV.open("r", encoding="utf-8", newline="") as f:
        remaining = [r for r in csv.DictReader(f) if (r.get("LOT") or "").strip() != sku]
    with FAILED_CSV.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FAILED_HEADERS)
        writer.writeheader()
        writer.writerows(remaining)


# --- Browser & Access Checks ---

async def launch_browser(playwright):
    """
    Use a persistent user profile so cookies and session trust carry across runs.
    Prefers locally installed Chrome/Edge over Playwright's bundled Chromium
    to avoid default automation flags that trigger WAF 403s.
    """
    launch_opts = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": False,
        "viewport": {"width": 1366, "height": 768},
        "ignore_default_args": ["--enable-automation"],
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    for channel in ("chrome", "msedge", None):
        try:
            label = channel or "Playwright Chromium"
            log.info("Launching persistent browser (%s)...", label)
            if channel:
                return await playwright.chromium.launch_persistent_context(channel=channel, **launch_opts)
            return await playwright.chromium.launch_persistent_context(**launch_opts)
        except Exception:
            continue
    raise RuntimeError("No compatible Chromium browser found.")


async def verify_page_access(page, response, url: str) -> None:
    """Stop early if we hit a 403, 429, or WAF interstitial page."""
    status = response.status if response else None
    if status in (403, 429):
        raise AccessRestrictedError(f"HTTP {status} on {url}")

    try:
        body = (await page.inner_text("body")).lower()
    except Exception:
        body = ""

    for phrase in SECURITY_PHRASES:
        if phrase in body:
            raise AccessRestrictedError(f"Security challenge ('{phrase}') on {url}")


async def get_text(parent, selector: str) -> str:
    """Safely pull trimmed text from a selector; returns empty string if absent."""
    try:
        el = await parent.query_selector(selector)
        return (await el.inner_text()).strip() if el else ""
    except Exception:
        return ""


# --- Extraction Logic ---

async def scrape_listing_page(page) -> list[dict]:
    """Parse all lot cards visible on the current auction listing page."""
    try:
        await page.wait_for_selector("div.lot-teaser", timeout=30000)
    except PlaywrightTimeout:
        log.warning("Timed out waiting for lot grid.")
        return []

    lots = []
    for card in await page.query_selector_all("div.lot-teaser"):
        sku = (await get_text(card, "div.sku")).lstrip("#")
        title_el = await card.query_selector("h3.teaser-title a")
        title = (await title_el.inner_text()).strip() if title_el else "TITLE NOT FOUND"
        href = await title_el.get_attribute("href") if title_el else None

        # Try known bid selectors in priority order
        current_bid = "0"
        for sel in ("div.bid__stat--text", ".bid-amount", ".current-bid", ".hammer-price", "p.price"):
            raw = await get_text(card, sel)
            match = re.search(r"[\d,]+", raw)
            if match:
                current_bid = match.group(0)
                break

        img_el = await card.query_selector("div.teaser-image img")
        img_url = await img_el.get_attribute("src") if img_el else ""

        if sku and href:
            full_url = href if href.startswith("http") else f"https://whiskyauctioneer.com{href}"
            lots.append({
                "sku": sku,
                "title": title,
                "link": full_url,
                "current_bid": current_bid,
                "first_img_url": img_url or "",
                "abv_preview": await get_text(card, ".attributes-stats__item--abv"),
                "size_preview": await get_text(card, ".attributes-stats__item--size"),
            })
    return lots


async def scrape_lot_details(page, lot: dict, referer: str) -> dict:
    """
    Open an individual lot page and extract detailed whisky attributes.
    Waits for full 'load' (not just domcontentloaded) so session cookies settle.
    """
    response = await page.goto(lot["link"], wait_until="load", referer=referer, timeout=60000)
    await verify_page_access(page, response, lot["link"])
    await asyncio.sleep(random.uniform(1.0, 2.0))

    abv_raw = await get_text(page, '.field-icon[data-bs-content="ABV"]')
    size_raw = await get_text(page, '.field-icon[data-bs-content="Size"]')

    # Close date sits in a sibling div next to the "Closed" label
    close_date = ""
    try:
        closed_lbl = await page.query_selector('span.field__label:has-text("Closed")')
        if closed_lbl:
            container = await closed_lbl.evaluate_handle("el => el.closest('.auction-info > div')")
            date_el = await container.query_selector("div:nth-child(2)") if container else None
            if date_el:
                close_date = (await date_el.inner_text()).strip()
    except Exception:
        pass

    region_els = await page.query_selector_all(".field--name-field-region .field__item")
    region = ", ".join([(await el.inner_text()).strip() for el in region_els]) if region_els else ""

    return {
        "LOT": lot["sku"],
        "TITLE": lot["title"],
        "URL": lot["link"],
        "CURRENT BID": lot["current_bid"],
        "THUMBNAIL URL": lot["first_img_url"],
        "ABV": (abv_raw.split("\n")[-1].strip() if abv_raw else "") or lot["abv_preview"],
        "SIZE": (size_raw.split("\n")[-1].strip() if size_raw else "") or lot["size_preview"],
        "CLOSE DATE": close_date,
        "DESCRIPTION": await get_text(page, ".lot-details .field--name-body.field__item"),
        "AGE": await get_text(page, ".field--name-field-age .field__item"),
        "VINTAGE": await get_text(page, ".field--name-field-vintage .field__item"),
        "CASK TYPE": await get_text(page, ".field--name-field-cask-type .field__item"),
        "REGION": region,
    }


async def process_lots(
    detail_page, lots: list[dict], existing_ids: set[str], referer: str,
    min_delay: float, max_delay: float, cooldown: int,
    stats: dict, retry_mode: bool = False
) -> None:
    """Process lots sequentially with human-like pacing and a single cooldown retry."""
    for lot in lots:
        sku = lot["sku"]
        if sku in existing_ids:
            log.info("Skipping Lot %s (already saved).", sku)
            stats["skipped"] += 1
            continue

        for attempt in (1, 2):
            try:
                row = await scrape_lot_details(detail_page, lot, referer)
                if not (row["LOT"] and row["TITLE"] and row["URL"]):
                    raise ValueError("Missing required core fields.")

                append_csv_row(FINAL_CSV, CSV_HEADERS, row)
                existing_ids.add(sku)
                stats["saved"] += 1

                if retry_mode:
                    remove_from_failed_csv(sku)

                log.info("Saved Lot %s - %s", sku, row["TITLE"][:45])
                break

            except AccessRestrictedError as err:
                if attempt == 1:
                    log.warning("%s — cooling down for %ds before one retry...", err, cooldown)
                    await asyncio.sleep(cooldown)
                else:
                    log.error("%s — persisted after cooldown. Stopping safely.", err)
                    log_failed_lot(lot, str(err))
                    stats["failed"] += 1
                    raise

            except Exception as err:
                log.warning("Transient error on Lot %s: %s", sku, err)
                log_failed_lot(lot, f"ERROR: {err}")
                stats["failed"] += 1
                break

        await asyncio.sleep(random.uniform(min_delay, max_delay))


# --- Authentication & Runner ---

async def ensure_authenticated(page) -> bool:
    """Check for an active session in the persistent profile; prompt for manual login if needed."""
    response = await page.goto("https://whiskyauctioneer.com", wait_until="load", timeout=60000)
    await verify_page_access(page, response, "https://whiskyauctioneer.com")

    if await page.query_selector('a[href*="/user/logout"]'):
        log.info("Existing authenticated session detected.")
        return True

    log.info("Manual login required. Please sign in via the open browser window (5 min timeout)...")
    for _ in range(300):
        if ("/user/" in page.url and "/login" not in page.url) or await page.query_selector('a[href*="/user/logout"]'):
            log.info("Login detected.")
            return True
        await asyncio.sleep(1)
    return False


async def main() -> None:
    parser = argparse.ArgumentParser(description="Resilient Whisky Auctioneer Scraper")
    parser.add_argument("--month", required=True, help="Auction month (e.g., october)")
    parser.add_argument("--year", required=True, help="Auction year (e.g., 2025)")
    parser.add_argument("--min-delay", type=float, default=6.0)
    parser.add_argument("--max-delay", type=float, default=12.0)
    parser.add_argument("--cooldown", type=int, default=45)
    parser.add_argument("--retry-failed", action="store_true", help="Retry lots from failed_lots.csv")
    args = parser.parse_args()

    existing_ids = load_existing_lot_ids(FINAL_CSV)
    log.info("Loaded %d existing lots from %s.", len(existing_ids), FINAL_CSV)
    stats = {"saved": 0, "skipped": 0, "failed": 0}

    async with async_playwright() as p:
        context = await launch_browser(p)
        list_page = context.pages[0] if context.pages else await context.new_page()
        detail_page = await context.new_page()

        try:
            if not await ensure_authenticated(list_page):
                log.error("Login timed out. Exiting.")
                return

            lots_url = build_auction_url(args.month, args.year)

            if args.retry_failed:
                failed_lots = load_failed_lots()
                log.info("Retrying %d failed lots...", len(failed_lots))
                await process_lots(
                    detail_page, failed_lots, existing_ids, lots_url,
                    args.min_delay, args.max_delay, args.cooldown, stats, retry_mode=True
                )
                return

            log.info("Navigating to %s", lots_url)
            response = await list_page.goto(lots_url, wait_until="load", timeout=60000)
            await verify_page_access(list_page, response, lots_url)

            page_num = 1
            while True:
                log.info("Processing listing page %d...", page_num)
                lots = await scrape_listing_page(list_page)
                log.info("Found %d lots on page %d.", len(lots), page_num)

                await process_lots(
                    detail_page, lots, existing_ids, list_page.url,
                    args.min_delay, args.max_delay, args.cooldown, stats
                )

                # Locate the pagination "Next" link
                next_btn = None
                for sel in ('a[rel="next"]', "li.pager__item--next a", ".pagination-next a", '.page-link[aria-label="Next"]'):
                    btn = await list_page.query_selector(sel)
                    if btn and await btn.is_visible():
                        next_btn = btn
                        break

                if not next_btn:
                    log.info("Reached the last page.")
                    break

                log.info("Moving to page %d...", page_num + 1)
                await next_btn.click()
                await list_page.wait_for_load_state("load")
                await asyncio.sleep(random.uniform(args.min_delay, args.max_delay))
                page_num += 1

        except AccessRestrictedError:
            log.warning("Halted safely to respect site access limits. Re-run later to resume.")
        except KeyboardInterrupt:
            log.info("Stopped by user. All completed lots are safely saved.")
        finally:
            log.info("Run Summary — Saved: %d | Skipped: %d | Failed: %d", stats["saved"], stats["skipped"], stats["failed"])
            await context.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
