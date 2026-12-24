#!/usr/bin/env python3
"""
Daily Economic Calendar + Earnings Bot
Posts US & Canada economic events and earnings to Slack

Economic Calendar: Claude API with web search
Earnings: Nasdaq API, cross-checked with TradingView (deterministic, no AI).
          If Nasdaq is down, TradingView is used on its own.
"""

import os
import sys
import json
import logging
import re
import time
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

import anthropic
import requests
from dotenv import load_dotenv

load_dotenv()

# ============= CONFIGURATION =============
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL")
CACHE_FILE = Path("last_calendar.json")
REQUEST_TIMEOUT = 30
MAX_CONTENT_RETRIES = 2

# Nasdaq API (when it is up it answers in a second or two, so give up quickly)
NASDAQ_TIMEOUT = 15
NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings"
NASDAQ_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "origin": "https://www.nasdaq.com",
    "referer": "https://www.nasdaq.com/market-activity/earnings",
}

# Priority watchlist tickers to bold in output
WATCHLIST_US = ["TSLA", "NVDA", "AMZN", "AAPL", "META", "MSFT", "PLTR", "GOOG", "GOOGL",
                "AMD", "IREN", "SOFI", "NFLX", "MSTR", "BRK.B", "RKLB", "AVGO", "TSM",
                "MU", "HOOD", "NBIS", "ASTS" ,"SPCX"]
WATCHLIST_CAD = ["ENB", "SHOP", "TD", "RY", "T", "BNS", "BCE", "IAG", "CNQ", "CM",
                 "POW", "BMO", "DOL", "CLS", "PSLV", "WCP", "CSU", "SU", "SCZ", "BN", "CNR"]
WATCHLIST = set(WATCHLIST_US + WATCHLIST_CAD)

# Earnings config
MIN_MARKET_CAP = 1_000_000_000  # $1B
MAX_PER_SECTION = 6

# TradingView scanner - second earnings source. Adds companies Nasdaq misses, and
# drops Nasdaq listings for companies TradingView shows have ALREADY reported this
# quarter (Nasdaq's Zacks dates are sometimes algorithmic estimates, e.g. SPCX
# listed Nov 3 but actually reported Oct 20). If both say "upcoming" but on
# different days, Nasdaq's date is kept - TradingView was wrong on those (KALU, CVBF).
TRADINGVIEW_SCAN_URL = "https://scanner.tradingview.com/america/scan"
TV_EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "CBOE"}
TV_COLUMNS = ["name", "exchange", "type", "typespecs", "market_cap_basic",
              "earnings_release_next_trading_date_fq", "earnings_release_next_time",
              "earnings_release_trading_date_fq"]
TV_TIME_LABELS = {-1: "time-pre-market", 1: "time-after-hours"}  # 0 = not supplied
REPORTED_LOOKBACK_DAYS = 45  # a report this recent means this quarter is already out
TV_ONLY_NOTE = "_Nasdaq unavailable - TradingView dates only, please double-check_"

# ============= LOGGING =============
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('calendar_bot.log')
    ]
)
logger = logging.getLogger(__name__)

# ============= ECONOMIC CALENDAR PROMPT (no earnings) =============
ECON_PROMPT_TEMPLATE = """
CRITICAL CONTEXT:
- Today is {today_date} ({today_weekday})
- You are searching for: {tomorrow_date_short} ({tomorrow_weekday})
- If today is Friday, you are looking for MONDAY's calendar - search accordingly

Search for {tomorrow_date}'s US and Canada ECONOMIC CALENDAR ONLY. Do NOT include earnings.

SEARCH STRATEGY (do all searches):
1. Search: "US economic calendar {tomorrow_date_search}"
2. Search: "Canada economic calendar {tomorrow_date_search}" OR "StatCan releases {tomorrow_date_search}"

═══════════════════════════════════════════════════
KNOWN RECURRING ECONOMIC EVENTS - USE AS A CHECKLIST
═══════════════════════════════════════════════════
Cross-reference your search results against these. If the target date falls on the matching weekday, VERIFY whether these are scheduled:

WEEKLY (almost every week):
• Thursday 08:30 ET: 🇺🇸 Initial Jobless Claims — THIS IS WEEKLY, EVERY THURSDAY. If {tomorrow_weekday} is Thursday, this MUST appear unless it's a holiday.
• Wednesday 10:30 ET: 🇺🇸 EIA Crude Oil Inventories
• Monday 15:00 ET: 🇺🇸 Treasury International Capital (TIC) data (monthly but released on a Monday)

MONTHLY (check if date matches):
• First Friday: 🇺🇸 Nonfarm Payrolls & Unemployment Rate (08:30 ET)
• First business day: 🇺🇸 ISM Manufacturing PMI (10:00 ET)
• Third business day: 🇺🇸 ISM Services PMI (10:00 ET)
• ~10th-15th: 🇺🇸 CPI (08:30 ET), 🇺🇸 PPI (08:30 ET)
• ~15th: 🇺🇸 Retail Sales (08:30 ET)
• ~20th: 🇨🇦 CPI (08:30 ET)
• ~25th-28th: 🇺🇸 GDP (08:30 ET), 🇺🇸 PCE Price Index (08:30 ET), 🇺🇸 Durable Goods (08:30 ET)
• Mid-month: 🇺🇸 Industrial Production (09:15 ET), 🇺🇸 Housing Starts & Building Permits (08:30 ET)
• Various: 🇺🇸 Philadelphia Fed Manufacturing Index (Thursday, 08:30 ET, third week)
• Various: 🇺🇸 Michigan Consumer Sentiment (Friday, 10:00 ET, mid/end month)
• Various: 🇨🇦 GDP (end of month), 🇨🇦 Employment (first Friday after US NFP)
• 8 times/year: 🇺🇸 FOMC Rate Decision (14:00 ET), 🇨🇦 BoC Rate Decision (10:00 ET)

This checklist is a HINT, not a guarantee. Always verify with your search results. But if it's Thursday and Jobless Claims doesn't appear in your output, something is WRONG — search again.
═══════════════════════════════════════════════════

OUTPUT THIS EXACT FORMAT (economic data ONLY, no earnings section):

*Economic Data:*
• [Time] ET: 🇺🇸 [US Event]
• [Time] ET: 🇨🇦 [Canada Event]

STRICT RULES:
1. EVERY economic event gets its own bullet point - never combine multiple events on one line
2. EVERY economic event MUST have a country flag: 🇺🇸 for US, 🇨🇦 for Canada - NO EXCEPTIONS
3. SORT ECONOMIC DATA BY TIME - earliest first (08:30 before 09:45 before 10:00) - THIS IS MANDATORY
4. Output ONLY the economic data section - no preamble, notes, explanations, sources, no earnings
5. Search for Canada data (StatCan, BoC) - if none scheduled, don't include any
6. If genuinely no economic data after multiple searches: • No major releases scheduled
7. Use abbreviations: CPI, PPI, GDP, PCE, PMI, BoC, FOMC
8. Sort economic events by time STRICTLY ASCENDING (e.g., 08:30, 08:30, 09:45, 10:00, 11:45)
9. Start with *Economic Data:* - no text before it
10. Do NOT include any earnings information - that is handled separately

EXAMPLE OUTPUT:
*Economic Data:*
• 08:15 ET: 🇺🇸 ADP Employment Change (Feb)
• 08:30 ET: 🇺🇸 Initial Jobless Claims (week ending Feb 22)
• 10:00 ET: 🇺🇸 ISM Services PMI (Feb)
• 10:00 ET: 🇺🇸 Factory Orders (Jan)
• 10:30 ET: 🇺🇸 EIA Crude Oil Inventories"""


# ============= UTILITIES =============
def retry_with_backoff(max_retries=3, base_delay=2, exceptions=(Exception,)):
    """Decorator for retrying functions with exponential backoff."""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except exceptions as e:
                    if attempt == max_retries - 1:
                        logger.error(f"All {max_retries} attempts failed for {func.__name__}")
                        raise
                    delay = base_delay * (2 ** attempt)
                    logger.warning(f"Attempt {attempt + 1} failed: {e}. Retrying in {delay}s...")
                    time.sleep(delay)
        return wrapper
    return decorator


def flag_run(message: str) -> None:
    """Show a warning on the GitHub Actions run page (the run itself still passes)."""
    if os.getenv("GITHUB_ACTIONS") == "true":
        print(f"::warning title=Calendar bot::{message}", flush=True)


def get_next_trading_day() -> datetime:
    """Return the next trading day, skipping weekends."""
    today = datetime.now()
    days_ahead = 1
    if today.weekday() == 4:
        days_ahead = 3
    elif today.weekday() == 5:
        days_ahead = 2
    elif today.weekday() == 6:
        days_ahead = 1
    next_day = today + timedelta(days=days_ahead)
    logger.info(f"Today is {today.strftime('%A')} - next trading day: {next_day.strftime('%A, %b %d')}")
    return next_day


def validate_economic_data(text: str) -> tuple[bool, str | None]:
    """Validate that the economic data response has expected structure."""
    if not text:
        return False, "Empty response"
    if len(text) < 20:
        return False, f"Response too short ({len(text)} chars)"
    if "*Economic Data:*" not in text and "Economic Data:" not in text:
        return False, "Missing Economic Data section"
    unwanted = ["Important Note", "Note:", "disclaimer", "not available", "shutdown", "beyond current"]
    for phrase in unwanted:
        if phrase.lower() in text.lower():
            return False, f"Contains unwanted explanatory text: '{phrase}'"
    return True, None


def save_to_cache(calendar: str, date_str: str) -> None:
    """Cache successful calendar for fallback."""
    try:
        CACHE_FILE.write_text(json.dumps({
            "date": date_str,
            "content": calendar,
            "cached_at": datetime.now().isoformat()
        }))
        logger.info("Calendar cached successfully")
    except Exception as e:
        logger.warning(f"Failed to cache calendar: {e}")


def load_from_cache() -> dict | None:
    """Load cached calendar if available."""
    try:
        if CACHE_FILE.exists():
            return json.loads(CACHE_FILE.read_text())
    except Exception as e:
        logger.warning(f"Failed to load cache: {e}")
    return None


# ============= EARNINGS (Nasdaq API + TradingView cross-check - deterministic) =============
def parse_market_cap(cap_str: str) -> float:
    """Parse Nasdaq market cap string like '$1,234,567,890' to float."""
    if not cap_str or cap_str == "N/A" or cap_str == "":
        return 0.0
    try:
        return float(cap_str.replace("$", "").replace(",", ""))
    except (ValueError, AttributeError):
        return 0.0


def _tv_scan(filters: list) -> dict:
    """Run a TradingView scanner query -> {ticker: fields} for US-listed common stocks / ADRs."""
    response = requests.post(
        TRADINGVIEW_SCAN_URL,
        json={"markets": ["america"], "columns": TV_COLUMNS, "filter": filters,
              "range": [0, 3000], "ignore_unknown_fields": True},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    data = response.json().get("data")
    if not isinstance(data, list):  # an empty day is [], anything else is an error
        raise ValueError("TradingView returned no data list")

    stocks = {}
    for row in data:
        d = dict(zip(TV_COLUMNS, row["d"]))
        if d["exchange"] not in TV_EXCHANGES or d["type"] not in ("stock", "dr"):
            continue
        if "preferred" in (d["typespecs"] or []):
            continue
        ticker = (d["name"] or "").upper()
        # Same ticker on two listings: keep the larger
        if ticker not in stocks or (d["market_cap_basic"] or 0) > (stocks[ticker]["market_cap_basic"] or 0):
            stocks[ticker] = d
    return stocks


def _tv_date(ts) -> str | None:
    """TradingView trading-date timestamp (UTC midnight) -> 'YYYY-MM-DD'."""
    if ts is None:
        return None
    return (datetime(1970, 1, 1) + timedelta(seconds=int(ts))).strftime("%Y-%m-%d")


@retry_with_backoff(max_retries=3, base_delay=2, exceptions=(requests.RequestException,))
def fetch_tradingview_earnings(date_str: str, nasdaq_tickers: list[str]) -> tuple[dict, dict]:
    """TradingView's earnings dates.

    Returns (reporting, last_reported):
      reporting     - {ticker: fields} for companies TradingView says report on date_str
      last_reported - {ticker: 'YYYY-MM-DD' or None} last report date for the given Nasdaq tickers
    """
    start = int((datetime.strptime(date_str, "%Y-%m-%d") - datetime(1970, 1, 1)).total_seconds())
    reporting = _tv_scan([
        {"left": "earnings_release_next_trading_date_fq", "operation": "egreater", "right": start},
        {"left": "earnings_release_next_trading_date_fq", "operation": "eless", "right": start + 86399},
    ])
    last_reported = {}
    if nasdaq_tickers:
        found = _tv_scan([{"left": "name", "operation": "in_range", "right": nasdaq_tickers}])
        last_reported = {t: _tv_date(d["earnings_release_trading_date_fq"]) for t, d in found.items()}
    logger.info(f"TradingView: {len(reporting)} companies report on {date_str}; "
                f"found {len(last_reported)}/{len(nasdaq_tickers)} Nasdaq tickers")
    return reporting, last_reported


def merge_tradingview(rows: list, date_str: str, reporting: dict, last_reported: dict) -> list:
    """Apply TradingView to Nasdaq's rows.

    - Nasdaq company that TradingView shows already reported this quarter -> dropped
    - Nasdaq company with no time given -> TradingView's before/after-market time filled in
    - Company TradingView has for date_str but Nasdaq doesn't -> added (if >= $1B or watchlist)
    """
    merged, dropped, added = [], [], []
    nasdaq_tickers = set()
    target = datetime.strptime(date_str, "%Y-%m-%d")

    for row in rows:
        ticker = (row.get("symbol") or "").strip().upper()
        nasdaq_tickers.add(ticker)
        last = last_reported.get(ticker)
        if last and 0 < (target - datetime.strptime(last, "%Y-%m-%d")).days <= REPORTED_LOOKBACK_DAYS:
            dropped.append(f"{ticker} (already reported {last})")
            continue
        time_label = (row.get("time") or "").strip().lower()
        if ticker in reporting and time_label not in ("time-pre-market", "time-after-hours"):
            tv_time = TV_TIME_LABELS.get(reporting[ticker]["earnings_release_next_time"])
            if tv_time:
                row = {**row, "time": tv_time}
        merged.append(row)

    for ticker, d in reporting.items():
        if ticker in nasdaq_tickers:
            continue
        market_cap = d["market_cap_basic"] or 0
        if market_cap < MIN_MARKET_CAP and ticker not in WATCHLIST:
            continue
        merged.append({
            "symbol": ticker,
            "marketCap": f"${market_cap:,.0f}",
            "time": TV_TIME_LABELS.get(d["earnings_release_next_time"], "time-not-supplied"),
        })
        added.append(ticker)

    if dropped:
        logger.info(f"Dropped (already reported per TradingView): {', '.join(dropped)}")
    if added:
        logger.info(f"Added from TradingView (missing on Nasdaq): {', '.join(added)}")
    return merged


@retry_with_backoff(max_retries=2, base_delay=2, exceptions=(requests.RequestException,))
def fetch_nasdaq_rows(date_str: str) -> list:
    """Nasdaq's earnings rows for the date ([] if none are listed)."""
    logger.info(f"Fetching earnings from Nasdaq API for {date_str}")
    response = requests.get(
        NASDAQ_EARNINGS_URL,
        params={"date": date_str},
        headers=NASDAQ_HEADERS,
        timeout=NASDAQ_TIMEOUT,
    )
    response.raise_for_status()
    rows = response.json()["data"]["rows"] or []
    logger.info(f"Nasdaq API returned {len(rows)} companies")
    return rows


def fetch_earnings(date_str: str) -> str:
    """Earnings from Nasdaq cross-checked with TradingView, formatted for Slack.

    If one source fails the other is used alone; raises only if both fail.
    """
    nasdaq_ok = True
    try:
        rows = fetch_nasdaq_rows(date_str)
    except Exception as e:
        logger.warning(f"Nasdaq failed - using TradingView only: {e}")
        nasdaq_ok, rows = False, []

    try:
        candidates = sorted({
            (row.get("symbol") or "").strip().upper() for row in rows
            if parse_market_cap(row.get("marketCap", "")) >= MIN_MARKET_CAP
            or (row.get("symbol") or "").strip().upper() in WATCHLIST
        })
        reporting, last_reported = fetch_tradingview_earnings(date_str, candidates)
        rows = merge_tradingview(rows, date_str, reporting, last_reported)
    except Exception as e:
        if not nasdaq_ok:
            raise RuntimeError(f"Nasdaq and TradingView both failed: {e}") from e
        logger.warning(f"TradingView earnings check failed - using Nasdaq only: {e}")
        flag_run("TradingView failed - earnings came from Nasdaq only")

    if nasdaq_ok:
        return format_earnings(rows)
    flag_run("Nasdaq failed - earnings came from TradingView only")
    return format_earnings(rows, split_unknown_time=True) + f"\n{TV_ONLY_NOTE}"


def format_earnings(rows: list, split_unknown_time: bool = False) -> str:
    """Format earnings rows for Slack.

    Companies with no time given go under After Market, or on their own line if
    split_unknown_time (TradingView alone often has no time).
    """
    if not rows:
        return "*Earnings:*\n• No major earnings scheduled"

    before_market = []
    after_market = []
    unknown_time = []

    for row in rows:
        ticker = (row.get("symbol") or "").strip()
        market_cap = parse_market_cap(row.get("marketCap", ""))
        time_label = (row.get("time") or "").strip().lower()

        # Include if market cap > $1B OR if on watchlist
        is_watchlist = ticker.upper() in WATCHLIST
        if market_cap < MIN_MARKET_CAP and not is_watchlist:
            continue

        # Ticker only, bolded if watchlist
        if is_watchlist:
            entry = f"*{ticker}*"
        else:
            entry = ticker

        sort_key = market_cap

        if time_label == "time-pre-market":
            before_market.append((sort_key, entry))
        elif split_unknown_time and time_label != "time-after-hours":
            unknown_time.append((sort_key, entry))
        else:
            after_market.append((sort_key, entry))

    # Sort by market cap descending
    before_market.sort(key=lambda x: x[0], reverse=True)
    after_market.sort(key=lambda x: x[0], reverse=True)
    unknown_time.sort(key=lambda x: x[0], reverse=True)

    # Take top N, but force-include watchlist tickers that didn't make the cut
    def top_with_watchlist(items):
        top = items[:MAX_PER_SECTION]
        top_entries = {e for _, e in top}
        for _, entry in items[MAX_PER_SECTION:]:
            if entry.startswith("*") and entry not in top_entries:
                top.append((0, entry))
        return [e for _, e in top]

    before_market = top_with_watchlist(before_market)
    after_market = top_with_watchlist(after_market)
    unknown_time = top_with_watchlist(unknown_time)

    # Log watchlist hits
    all_entries = before_market + after_market + unknown_time
    watchlist_hits = [e for e in all_entries if e.startswith("*")]
    if watchlist_hits:
        logger.info(f"Watchlist hits: {', '.join(watchlist_hits)}")

    lines = ["*Earnings:*"]
    if before_market:
        lines.append(f"• Before Market: {', '.join(before_market)}")
    if after_market:
        lines.append(f"• After Market: {', '.join(after_market)}")
    if unknown_time:
        lines.append(f"• Time Not Given: {', '.join(unknown_time)}")
    if not all_entries:
        lines.append("• No major earnings scheduled")

    return "\n".join(lines)


# ============= ECONOMIC CALENDAR (Claude API) =============
MAX_PAUSE_CONTINUATIONS = 5
SEARCH_BLOCK_TYPES = ("server_tool_use", "web_search_tool_result")
BULLET_PREFIXES = ("•", "- ", "* ")


def _final_answer_text(content) -> str:
    """Text written after the model's last web search — its final answer.

    With web search the response interleaves text with search blocks; text
    before the last search is the model narrating its work ("Let me search...")
    and must not be posted.
    """
    last_search = max(
        (i for i, block in enumerate(content) if block.type in SEARCH_BLOCK_TYPES),
        default=-1,
    )
    final = "".join(b.text for b in content[last_search + 1:] if b.type == "text")
    if final.strip():
        return final
    # No text after the last search: fall back to all text
    return "".join(b.text for b in content if b.type == "text")


def extract_economic_data(text: str) -> str | None:
    """Keep only the LAST 'Economic Data:' section and its bullet lines.

    Drops anything the model writes around it — reasoning ("Let me re-check..."),
    earlier drafts of the list, and trailing "Sources/reasoning" notes.
    """
    # Convert markdown bold (**) to Slack bold (*)
    text = text.replace("**", "*")

    idx = text.rfind("Economic Data:")
    if idx == -1:
        return None
    section = text[idx:].split("\n", 1)
    body = section[1] if len(section) > 1 else ""

    bullets, seen = [], set()
    for line in body.splitlines():
        line = line.strip()
        if not line:
            if bullets:
                break  # blank line after the list ends it
            continue
        prefix = next((p for p in BULLET_PREFIXES if line.startswith(p)), None)
        if prefix is None:
            break  # first non-bullet line ends the list
        item = "• " + line[len(prefix):].strip()
        if item not in seen:
            seen.add(item)
            bullets.append(item)

    if not bullets:
        return None
    return "*Economic Data:*\n" + "\n".join(bullets)


def _call_claude_api(prompt: str) -> str | None:
    """Make a Claude API call and return only the final Economic Data list."""
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    messages = [{"role": "user", "content": prompt}]

    for _ in range(MAX_PAUSE_CONTINUATIONS + 1):
        message = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=4096,
            tools=[{"type": "web_search_20250305", "name": "web_search"}],
            messages=messages
        )
        # Long web-search turns can pause; send the partial turn back to resume
        if message.stop_reason != "pause_turn":
            break
        logger.info("Response paused mid-search — resuming")
        messages.append({"role": "assistant", "content": message.content})
    else:
        logger.error(f"Still paused after {MAX_PAUSE_CONTINUATIONS} continuations")
        return None

    if message.stop_reason == "max_tokens":
        logger.warning("Response hit max_tokens — output may be truncated")

    text = _final_answer_text(message.content)
    if not text:
        logger.error("No text content in API response")
        return None

    econ = extract_economic_data(text)
    if not econ:
        logger.error(f"No Economic Data bullets found in response: {text[:300]!r}")
    return econ


@retry_with_backoff(max_retries=3, base_delay=2, exceptions=(anthropic.APIError, anthropic.APIConnectionError))
def fetch_economic_calendar(tomorrow: datetime) -> str | None:
    """Fetch economic calendar using Claude API with content quality retries."""
    today = datetime.now()

    today_str = today.strftime("%A, %B %d, %Y")
    today_weekday = today.strftime("%A")
    tomorrow_str = tomorrow.strftime("%A, %B %d, %Y")
    tomorrow_weekday = tomorrow.strftime("%A")
    tomorrow_short = tomorrow.strftime("%A, %b %d, %Y")
    tomorrow_search = tomorrow.strftime("%B %d %Y")

    prompt = ECON_PROMPT_TEMPLATE.format(
        today_date=today_str,
        today_weekday=today_weekday,
        tomorrow_date=tomorrow_str,
        tomorrow_weekday=tomorrow_weekday,
        tomorrow_date_short=tomorrow_short,
        tomorrow_date_search=tomorrow_search
    )

    logger.info(f"Fetching economic calendar for: {tomorrow_str}")

    last_error = None
    for attempt in range(MAX_CONTENT_RETRIES + 1):
        if attempt > 0:
            logger.warning(f"Content quality retry {attempt}/{MAX_CONTENT_RETRIES} (reason: {last_error})")

        econ_text = _call_claude_api(prompt)

        if not econ_text:
            last_error = "Empty response from API"
            continue

        is_valid, error = validate_economic_data(econ_text)
        if is_valid:
            logger.info(f"Economic calendar fetched successfully on attempt {attempt + 1}")
            return econ_text
        else:
            last_error = error
            logger.warning(f"Validation failed on attempt {attempt + 1}: {error}")

    logger.error(f"All {MAX_CONTENT_RETRIES + 1} economic calendar attempts failed. Last error: {last_error}")
    return None


# ============= COMBINED OUTPUT =============
def build_slack_message(economic_data: str, earnings_data: str, date_short: str) -> str:
    """Combine economic calendar and earnings into one Slack message."""
    return f"📊 US & Canada Market Calendar - {date_short}\n\n{economic_data}\n\n{earnings_data}"


# ============= SLACK =============
@retry_with_backoff(max_retries=3, base_delay=1, exceptions=(requests.RequestException,))
def post_to_slack(message: str) -> bool:
    """Post message to Slack via webhook."""
    response = requests.post(
        SLACK_WEBHOOK_URL,
        json={
            "text": message,
            "unfurl_links": False,
            "unfurl_media": False
        },
        headers={'Content-Type': 'application/json'},
        timeout=REQUEST_TIMEOUT
    )
    if response.status_code == 200:
        logger.info("Posted to Slack successfully")
        return True
    else:
        logger.error(f"Slack webhook error: {response.status_code} - {response.text}")
        return False


# ============= MAIN =============
def main(dry_run: bool = False, use_cache: bool = False) -> int:
    """Main execution function. Returns exit code."""
    logger.info("=" * 50)
    logger.info("Economic Calendar + Earnings Bot - Starting")
    logger.info(f"Mode: {'DRY RUN' if dry_run else 'LIVE'}")
    logger.info("=" * 50)

    # Verify configuration
    if not ANTHROPIC_API_KEY:
        logger.error("ANTHROPIC_API_KEY not found in environment")
        return 1
    if not SLACK_WEBHOOK_URL and not dry_run:
        logger.error("SLACK_WEBHOOK_URL not found in environment")
        return 1

    tomorrow = get_next_trading_day()
    tomorrow_short = tomorrow.strftime("%A, %b %d, %Y")
    tomorrow_api = tomorrow.strftime("%Y-%m-%d")

    # === FETCH BOTH IN PARALLEL (sequential here, but independent) ===

    # 1. Economic Calendar (Claude API)
    economic_data = None
    if use_cache:
        cached = load_from_cache()
        if cached:
            logger.info(f"Using cached data from {cached.get('cached_at', 'unknown')}")
            # Post cached full message as-is
            if dry_run:
                print("\n" + "=" * 50)
                print("DRY RUN (cached) - Would post to Slack:")
                print("=" * 50 + "\n")
                print(cached["content"])
                return 0
            return 0 if post_to_slack(cached["content"]) else 1

    try:
        economic_data = fetch_economic_calendar(tomorrow)
    except Exception as e:
        logger.error(f"Failed to fetch economic calendar: {e}")

    if not economic_data:
        logger.warning("Economic calendar failed - using fallback")
        flag_run("Economic data could not be fetched")
        economic_data = "*Economic Data:*\n• Unable to fetch economic data"

    # 2. Earnings (Nasdaq + TradingView - deterministic)
    earnings_data = None
    try:
        earnings_data = fetch_earnings(tomorrow_api)
    except Exception as e:
        logger.error(f"Failed to fetch earnings: {e}")

    if not earnings_data:
        logger.warning("Earnings fetch failed - using fallback")
        flag_run("Earnings could not be fetched - Nasdaq and TradingView both failed")
        earnings_data = "*Earnings:*\n• Unable to fetch earnings data"

    # === COMBINE ===
    full_message = build_slack_message(economic_data, earnings_data, tomorrow_short)

    # Cache successful result
    save_to_cache(full_message, tomorrow.strftime("%A, %B %d, %Y"))

    # Dry run - just print
    if dry_run:
        print("\n" + "=" * 50)
        print("DRY RUN - Would post to Slack:")
        print("=" * 50 + "\n")
        print(full_message)
        print("\n" + "=" * 50)
        return 0

    # Post to Slack
    try:
        success = post_to_slack(full_message)
    except Exception as e:
        logger.error(f"Failed to post to Slack: {e}")
        return 1

    if success:
        logger.info("SUCCESS: Calendar + Earnings posted to Slack")
        return 0
    else:
        logger.error("FAILED: Could not post to Slack")
        return 1


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv or "-d" in sys.argv
    use_cache = "--cache" in sys.argv or "-c" in sys.argv

    if "--help" in sys.argv or "-h" in sys.argv:
        print("""
Economic Calendar + Earnings Bot

Usage: python economic_calendar_bot.py [OPTIONS]

Options:
  --dry-run, -d    Fetch calendar but don't post to Slack (prints to console)
  --cache, -c      Use cached calendar instead of fetching new one
  --help, -h       Show this help message

Environment Variables (in .env file):
  ANTHROPIC_API_KEY    Your Anthropic API key
  SLACK_WEBHOOK_URL    Slack incoming webhook URL
        """)
        sys.exit(0)

    exit_code = main(dry_run=dry_run, use_cache=use_cache)
    sys.exit(exit_code)
