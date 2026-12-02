#!/usr/bin/env python3
"""Fetch CoinMarketCap data for the Momentum Screener and write data.json.

Usage:
  python3 fetch.py            # full fetch: market context + token universe
  python3 fetch.py --refresh  # refresh prices of the tokens already in data.json

Authentication, in order:
  1. The stored CoinMarketCap connector credential, reached through the
     surrogate exchange in dynamic_credentials.py (used when this script
     runs in the workspace where the connector lives).
  2. The CMC_API_KEY environment variable (used by anyone else running
     this script with their own key).

The key never appears in this file, in data.json or in index.html.
Do not commit a key to the repo.

Endpoints used (named explicitly, as the hackathon requires):
  /v1/global-metrics/quotes/latest
  /v1/cryptocurrency/listings/latest (sorted by market_cap, by
      percent_change_24h descending and ascending, and by volume_24h)
  /v1/cryptocurrency/quotes/latest (refresh mode only)

Momentum score, per token (documented on the page too):
  score = 0.5 * percent_change_24h
        + 0.3 * percent_change_7d
        + 0.2 * clamp(volume_change_24h, -100, 200)
  volume_surge = 1 + volume_change_24h / 100  (today's volume vs yesterday)
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://pro-api.coinmarketcap.com"
WORKDIR = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(WORKDIR, "data.json")
PAGE_PATH = os.path.join(WORKDIR, "index.html")
EVIDENCE_PATH = os.path.join(WORKDIR, "evidence", "sample-listings-latest.json")

ENDPOINTS_USED = [
    "/v1/global-metrics/quotes/latest",
    "/v1/cryptocurrency/listings/latest",
    "/v1/cryptocurrency/quotes/latest",
]

CREDITS = {"used": 0}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def build_auth():
    """Return a function that authenticates a request, or raise."""
    try:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request

        def auth(request):
            add_surrogate_to_request(
                request, "custom.coinmarketcap",
                allowed_hosts=["pro-api.coinmarketcap.com"])

        return auth, "connector"
    except Exception:
        key = os.environ.get("CMC_API_KEY")
        if not key:
            raise SystemExit(
                "No API key available. Set CMC_API_KEY, or run this where "
                "the custom.coinmarketcap connector is registered.")
        def auth(request):  # noqa: E306
            request.add_header("X-CMC_PRO_API_KEY", key)

        return auth, "env"


AUTH, AUTH_SOURCE = build_auth()


def call(path, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url)
    request.add_header("Accept", "application/json")
    AUTH(request)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    status = data.get("status", {})
    if status.get("error_code") != 0:
        raise RuntimeError("CMC %s failed: %s" % (path, status))
    CREDITS["used"] += status.get("credit_count", 0)
    return data


def clamp(value, low, high):
    return max(low, min(high, value))


def token_row(item):
    q = item["quote"]["USD"]
    pc24 = q.get("percent_change_24h") or 0.0
    pc7d = q.get("percent_change_7d") or 0.0
    vc24 = q.get("volume_change_24h") or 0.0
    score = 0.5 * pc24 + 0.3 * pc7d + 0.2 * clamp(vc24, -100, 200)
    return {
        "id": item["id"],
        "name": item["name"],
        "symbol": item["symbol"],
        "slug": item.get("slug", ""),
        "rank": item.get("cmc_rank"),
        "price": q.get("price"),
        "market_cap": q.get("market_cap"),
        "volume_24h": q.get("volume_24h"),
        "volume_change_24h": vc24,
        "volume_surge": round(1 + vc24 / 100.0, 2),
        "percent_change_1h": q.get("percent_change_1h"),
        "percent_change_24h": pc24,
        "percent_change_7d": pc7d,
        "percent_change_30d": q.get("percent_change_30d"),
        "momentum_score": round(score, 2),
    }


def write_outputs(payload):
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    if os.path.exists(PAGE_PATH):
        with open(PAGE_PATH, "r", encoding="utf-8") as f:
            html = f.read()
        start = html.find("// __DATA_START__")
        end = html.find("// __DATA_END__")
        if start != -1 and end != -1 and end > start:
            block = ("// __DATA_START__\n"
                     "const EMBEDDED_DATA = "
                     + json.dumps(payload)
                     + ";\n// __DATA_END__")
            html = html[:start] + block + html[end + len("// __DATA_END__"):]
            with open(PAGE_PATH, "w", encoding="utf-8") as f:
                f.write(html)
            print("embedded snapshot updated in index.html")
        else:
            print("index.html has no data markers, embedded snapshot skipped")
    print("wrote %s (%d tokens)" % (DATA_PATH, len(payload["tokens"])))


def fetch_market():
    """Fetch the global market block (totals, dominance). One credit."""
    market_raw = call("/v1/global-metrics/quotes/latest", {"convert": "USD"})
    mq = market_raw["data"]["quote"]["USD"]
    return {
        "total_market_cap": mq.get("total_market_cap"),
        "total_volume_24h": mq.get("total_volume_24h"),
        "btc_dominance": market_raw["data"].get("btc_dominance"),
        "eth_dominance": market_raw["data"].get("eth_dominance"),
        "active_cryptocurrencies": market_raw["data"].get("active_cryptocurrencies"),
        "total_market_cap_yesterday_change":
            mq.get("total_market_cap_yesterday_percentage_change"),
    }


MARKET_MAX_AGE_SECS = 4 * 3600  # market block re-fetched when older than this


def full_fetch():
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    market = fetch_market()
    by_id = {}
    for params in (
        {"limit": 200, "convert": "USD", "sort": "market_cap",
         "sort_dir": "desc"},
        {"limit": 100, "convert": "USD", "sort": "percent_change_24h",
         "sort_dir": "desc"},
        {"limit": 100, "convert": "USD", "sort": "percent_change_24h",
         "sort_dir": "asc"},
        {"limit": 50, "convert": "USD", "sort": "volume_24h",
         "sort_dir": "desc"},
    ):
        resp = call("/v1/cryptocurrency/listings/latest", params)
        for item in resp["data"]:
            by_id[item["id"]] = item
    tokens = [token_row(item) for item in by_id.values()]
    tokens.sort(key=lambda t: t["momentum_score"], reverse=True)
    payload = {
        "generated_at": now,
        "source": "CoinMarketCap Pro API",
        "endpoints_used": ENDPOINTS_USED,
        "market": market,
        "market_updated_at": now,
        "tokens": tokens,
    }
    sample = call("/v1/cryptocurrency/listings/latest",
                  {"limit": 5, "convert": "USD", "sort": "market_cap"})
    os.makedirs(os.path.dirname(EVIDENCE_PATH), exist_ok=True)
    with open(EVIDENCE_PATH, "w", encoding="utf-8") as f:
        json.dump(sample, f, indent=2)
    print("saved sample API response to %s" % EVIDENCE_PATH)
    write_outputs(payload)


def refresh():
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        payload = json.load(f)
    # Defensive dedupe: exactly one row per token id. Older snapshots
    # carried duplicate rows (identical except for a wrong rank), which
    # showed the same coin twice in the table, twice in the Trending
    # Coins card, and inflated every count on the page.
    seen = set()
    deduped = []
    removed = 0
    for t in payload["tokens"]:
        if t.get("id") in seen:
            removed += 1
            continue
        seen.add(t.get("id"))
        deduped.append(t)
    payload["tokens"] = deduped
    # Refresh by CoinMarketCap id, never by symbol: several symbols are
    # shared by more than one token (BTC is Bitcoin and a micro-cap, MEME
    # is four different tokens), and the symbol lookup only returns the
    # biggest one — a by-symbol refresh silently left 29 tokens stale and,
    # worse, used to overwrite the smaller tokens with the big one's
    # price. Ids are unique, so every token comes back.
    ids = [t["id"] for t in payload["tokens"]]
    fresh = {}
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        resp = call("/v1/cryptocurrency/quotes/latest",
                    {"id": ",".join(str(x) for x in chunk), "convert": "USD"})
        for item in resp["data"].values():
            fresh[item["id"]] = item
    updated = 0
    missing = []
    for token in payload["tokens"]:
        item = fresh.get(token.get("id"))
        if not item:
            missing.append(token.get("symbol"))
            continue
        row = token_row(item)
        row["rank"] = token.get("rank")
        token.update(row)
        updated += 1
    payload["tokens"].sort(key=lambda t: t["momentum_score"], reverse=True)
    now = datetime.now(timezone.utc)
    # The market block (totals, dominance) is not part of the price
    # refresh, so without this it would go stale while the page still
    # says "Updated just now". Re-fetch it when it is older than 4
    # hours: one extra credit, about 6 a day, so the monthly budget
    # (about 14,400 for the price refreshes) still fits in 15,000.
    market_at = payload.get("market_updated_at")
    market_age = None
    if market_at:
        try:
            market_age = (now - datetime.fromisoformat(
                market_at.replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            market_age = None
    if market_age is None or market_age > MARKET_MAX_AGE_SECS:
        payload["market"] = fetch_market()
        payload["market_updated_at"] = now.isoformat().replace("+00:00", "Z")
        print("market block refreshed")
    payload["generated_at"] = now.isoformat().replace("+00:00", "Z")
    write_outputs(payload)
    print("refreshed %d of %d tokens (removed %d duplicate rows)"
          % (updated, len(payload["tokens"]), removed))
    if missing:
        print("not refreshed (no fresh quote returned): %s"
              % ", ".join(missing))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--refresh":
        refresh()
    else:
        full_fetch()
    print("auth source: %s | credits used this run: %d"
          % (AUTH_SOURCE, CREDITS["used"]))
