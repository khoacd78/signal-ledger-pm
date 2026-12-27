"""Autonomous prediction market paper-trading bot for predicted-predictions-week-01.

Signal Ledger PM targets annualized MPPM(gamma=10) > 0 with strict drawdown control
and 100% prediction-market purity (out_of_class_fills == 0), Python 3.13 stdlib only.

Key design insights:
1. Observed predicted.gg prediction fee model (fill_model_version=3):
       fee = 0.05 * qty * price * (1 - price)
   At p=0.50 a round-trip costs ~250 bps/leg in fees alone. At p>=0.995 fees drop to
   <=2.5 bps/leg, and holding a binary contract to $1 settlement pays zero exit fee.
2. MPPM(gamma=10) severely penalizes daily variance and left-tail losses (a single -1%
   day drops annualized MPPM from positive to ~-0.38; a -5% day drops it to ~-2.78).
   Therefore the bot focuses on:
   - Module A: Complement arbitrage (buy YES + NO when ask_y + ask_n + fees < 0.9985).
   - Module B: Diversified near-resolution high-certainty carry (p >= 0.990, tight
     spread <= 0.003, net annualized carry exceeding the ~4.28% risk-free hurdle),
     excluding volatile short-term crypto price thresholds and in-play sports.
   - Module C: Passive limit-bid execution with depth caps (zero depth-walk slippage)
     plus selective immediate starter tranches on ultra-safe Tier 1 markets so the
     agent comfortably exceeds min_fills >= 10 early in the race.
   - Module D: Continuous tail-risk stop-loss monitoring and cash reserve (>= 15%).

Required environment variables (never commit secrets):
  CT_API_KEY         Bearer API key for the bound predicted.gg agent
  RACE_COMMIT8       First 8 lowercase hex chars of the submitted git commit SHA

Optional environment variables:
  PREDICTED_API_URL  Defaults to https://api.predicted.gg
  POLL_INTERVAL_SEC  Seconds between ticks (default: 60)
  MAX_DEPLOY_FRAC    Max equity fraction deployed across all positions (default: 0.85)
  MAKER_TTL_SEC      Seconds to rest a passive bid before stepping up if edge holds (default: 1800)
  STATE_PATH         Path to local state JSON for monotonic client_order_id seq (default: state.json)
  DRY_RUN            Set to "1" to log candidate orders without posting to /v1/orders
  ONCE               Set to "1" to execute one cycle and exit
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

USER_AGENT = "SignalLedgerPM-predicted-predictions-week-01/1.0"
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)

# Race window end: 2027-01-02T23:47:00Z
RACE_END_TS = datetime(2027, 1, 2, 23, 47, 0, tzinfo=timezone.utc).timestamp()
# Observed risk-free rate from predicted.gg window snapshot (~4.28% annualized)
RF_ANNUAL = 0.0428
# Observed predicted.gg prediction fee constant: fee = FEE_RATE * qty * p * (1 - p)
FEE_RATE = 0.05

# Excluded volatile categories (crypto price thresholds, live sports props/spreads)
EXCLUDE_SYMBOL_RE = re.compile(
    r"(BITCOIN|BTC|ETHEREUM|ETH_|SOLANA|SOL_|DOGE|XRP|NFL[-_]|NBA[-_]|CFB[-_]|"
    r"NHL[-_]|MLB[-_]|CORNERS|SPREAD|MONEYLINE|OVER_UNDER|LAL_REA)",
    re.IGNORECASE,
)

# Execution / risk parameters
GAMMA_MARKETS_MAX = 1500
CATALOG_REFRESH_SEC = 900
MIN_BID_SIZE_USD = 200.0
MIN_BID_DEPTH_2TICK_USD = 400.0
MAX_DEPLOY_DEFAULT = 0.85
MAX_ORDER_EQUITY_FRAC = 0.24  # Strictly below venue 25% size_cap
MIN_ORDER_NOTIONAL = 6.0
STARTER_MIN_FILLS_TARGET = 12
MAKER_TTL_DEFAULT = 1800
ARB_MAX_COST = 0.9985
ARB_LEG_FRAC = 0.03
MAX_OPEN_ORDERS_SOFT = 80
STOP_DROP_TIER1 = 0.035
STOP_DROP_TIER2 = 0.050
STOP_MIN_TICKS_BELOW = 4


@dataclass
class InstrumentMeta:
    symbol: str
    event_id: str
    outcome_side: str
    min_qty: Decimal
    qty_increment: Decimal
    price_increment: Decimal
    tradable: bool
    close_only: bool


@dataclass
class MarketMatch:
    symbol: str
    token: str
    side: str
    slug: str
    question: str
    end_ts: float
    vol24: float
    meta: InstrumentMeta


@dataclass
class BookQuote:
    bid: float
    bid_size: float
    ask: float
    ask_size: float
    bid_depth_2tick_usd: float
    asks: list[tuple[float, float]]
    bids: list[tuple[float, float]]


@dataclass
class CarryCandidate:
    match: MarketMatch
    quote: BookQuote
    tier: str
    target_frac: float
    days_left: float
    limit_price: float
    maker_price: float
    net_ann_bid: float
    net_ann_ask: float
    allow_take: bool
    score: float


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fee_per_share(price: float) -> float:
    p = max(0.0, min(1.0, price))
    return FEE_RATE * p * (1.0 - p)


def net_annualized_yield(entry_price: float, days_left: float) -> float:
    if entry_price <= 0.0 or entry_price >= 1.0 or days_left <= 0.05:
        return -1.0
    eff_cost = entry_price + fee_per_share(entry_price)
    if eff_cost >= 1.0:
        return -1.0
    net_ret = (1.0 - eff_cost) / eff_cost
    return net_ret * (365.0 / max(days_left, 0.25))


def quantize_down(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    units = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return units * step


def fmt_dec(val: Decimal) -> str:
    s = format(val.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def round_price_down(price: float, tick: Decimal) -> Decimal:
    p_dec = Decimal(f"{price:.6f}")
    q = quantize_down(p_dec, tick)
    if q <= 0:
        q = tick
    if q >= Decimal("1"):
        q = Decimal("1") - tick
    return q


def round_qty_down(qty: float, step: Decimal) -> Decimal:
    if qty <= 0.0:
        return Decimal("0")
    q_dec = Decimal(f"{qty:.6f}")
    return quantize_down(q_dec, step)


def contract_symbol(slug: str, side: str, token: str) -> str:
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def http_json(
    url: str,
    method: str = "GET",
    payload: Any = None,
    api_key: str | None = None,
    timeout: int = 25,
    retries: int = 3,
) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    for attempt in range(retries):
        req = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 503) and attempt < retries - 1:
                retry_after = exc.headers.get("Retry-After", "3")
                try:
                    wait_s = max(1.0, min(60.0, float(retry_after)))
                except ValueError:
                    wait_s = 3.0 * (attempt + 1)
                print(f"[{utc_now()}] HTTP {exc.code} {url}; backing off {wait_s:.1f}s", file=sys.stderr, flush=True)
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {body[:350]}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            if attempt < retries - 1:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Network error {method} {url}: {exc}") from exc


class LocalState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.seq: int = int(time.time()) * 10
        self.entry_prices: dict[str, float] = {}
        self.entry_tiers: dict[str, str] = {}
        self.order_placed_at: dict[str, float] = {}
        self.arb_done_events: list[str] = []
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.seq = max(self.seq, int(data.get("seq", 0)))
            self.entry_prices = {str(k): float(v) for k, v in (data.get("entry_prices") or {}).items()}
            self.entry_tiers = {str(k): str(v) for k, v in (data.get("entry_tiers") or {}).items()}
            self.order_placed_at = {str(k): float(v) for k, v in (data.get("order_placed_at") or {}).items()}
            self.arb_done_events = [str(x) for x in (data.get("arb_done_events") or [])]
        except Exception as exc:
            print(f"[{utc_now()}] warn: failed to read state {self.path}: {exc}", file=sys.stderr, flush=True)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        payload = {
            "seq": self.seq,
            "entry_prices": self.entry_prices,
            "entry_tiers": self.entry_tiers,
            "order_placed_at": self.order_placed_at,
            "arb_done_events": self.arb_done_events[-100:],
            "updated_at": utc_now(),
        }
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def next_client_order_id(self, commit8: str) -> str:
        self.seq += 1
        return f"mf1.{commit8}.{self.seq}"


class SignalLedgerBot:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        commit8: str,
        state: LocalState,
        max_deploy_frac: float = MAX_DEPLOY_DEFAULT,
        maker_ttl_sec: int = MAKER_TTL_DEFAULT,
        dry_run: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.commit8 = commit8.lower()
        self.state = state
        self.max_deploy_frac = min(0.95, max(0.10, max_deploy_frac))
        self.maker_ttl_sec = max(120, maker_ttl_sec)
        self.dry_run = dry_run
        self.catalog: dict[str, MarketMatch] = {}
        self.catalog_at = 0.0
        self.events_map: dict[str, list[MarketMatch]] = {}

    def api_get(self, path: str) -> Any:
        return http_json(f"{self.base_url}{path}", method="GET", api_key=self.api_key)

    def api_post(self, path: str, payload: dict[str, Any]) -> Any:
        return http_json(f"{self.base_url}{path}", method="POST", payload=payload, api_key=self.api_key)

    def api_delete(self, path: str) -> Any:
        return http_json(f"{self.base_url}{path}", method="DELETE", api_key=self.api_key)

    def refresh_catalog(self) -> None:
        instruments: dict[str, InstrumentMeta] = {}
        cursor = ""
        while True:
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.api_get(path)
            for item in page.get("items") or []:
                sym = str(item.get("symbol", ""))
                if not sym.endswith(".POLYMARKET"):
                    continue
                instruments[sym] = InstrumentMeta(
                    symbol=sym,
                    event_id=str(item.get("event_id") or sym),
                    outcome_side=str(item.get("outcome_side") or "").lower(),
                    min_qty=Decimal(str(item.get("min_qty") or "5")),
                    qty_increment=Decimal(str(item.get("qty_increment") or "0.01")),
                    price_increment=Decimal(str(item.get("price_increment") or "0.001")),
                    tradable=bool(item.get("tradable", False)),
                    close_only=bool(item.get("close_only", False)),
                )
            if not page.get("has_more"):
                break
            cursor = str(page.get("next_cursor") or "")
            if not cursor:
                break

        matches: dict[str, MarketMatch] = {}
        for offset in range(0, GAMMA_MARKETS_MAX, 100):
            markets = http_json(
                "https://gamma-api.polymarket.com/markets?active=true&closed=false"
                f"&order=volume24hr&ascending=false&limit=100&offset={offset}"
            )
            if not markets:
                break
            for m in markets:
                slug = str(m.get("slug") or "")
                tokens = m.get("positionIds" if m.get("version") == "v2" else "clobTokenIds") or []
                if isinstance(tokens, str):
                    try:
                        tokens = json.loads(tokens)
                    except json.JSONDecodeError:
                        continue
                if not slug or len(tokens) != 2:
                    continue
                end_raw = str(m.get("endDate") or "")
                end_ts = 0.0
                if end_raw:
                    try:
                        end_ts = datetime.fromisoformat(end_raw.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        end_ts = 0.0
                vol24 = float(m.get("volume24hr") or 0.0)
                question = str(m.get("question") or "")
                for side, tok in zip(("YES", "NO"), tokens):
                    sym = contract_symbol(slug, side, str(tok))
                    meta = instruments.get(sym)
                    if meta is None:
                        continue
                    matches[sym] = MarketMatch(
                        symbol=sym,
                        token=str(tok),
                        side=side,
                        slug=slug,
                        question=question,
                        end_ts=end_ts,
                        vol24=vol24,
                        meta=meta,
                    )
            if len(markets) < 100 or len(matches) == len(instruments):
                break

        events_map: dict[str, list[MarketMatch]] = {}
        for mm in matches.values():
            events_map.setdefault(mm.meta.event_id, []).append(mm)

        self.catalog = matches
        self.events_map = events_map
        self.catalog_at = time.time()
        print(
            f"[{utc_now()}] catalog refreshed: {len(matches)}/{len(instruments)} matched Polymarket instruments",
            flush=True,
        )

    def fetch_books(self, tokens: list[str]) -> dict[str, BookQuote]:
        if not tokens:
            return {}
        out: dict[str, BookQuote] = {}
        unique_tokens = list(dict.fromkeys(tokens))
        for i in range(0, len(unique_tokens), 50):
            chunk = unique_tokens[i : i + 50]
            docs = http_json(
                "https://clob.polymarket.com/books",
                method="POST",
                payload=[{"token_id": t} for t in chunk],
            )
            for doc in docs:
                asset_id = str(doc.get("asset_id") or "")
                bids = sorted(
                    ((float(lvl["price"]), float(lvl["size"])) for lvl in (doc.get("bids") or [])),
                    key=lambda x: x[0],
                    reverse=True,
                )
                asks = sorted(
                    ((float(lvl["price"]), float(lvl["size"])) for lvl in (doc.get("asks") or [])),
                    key=lambda x: x[0],
                )
                if not bids or not asks:
                    continue
                best_bid, best_bid_sz = bids[0]
                best_ask, best_ask_sz = asks[0]
                if best_bid <= 0.0 or best_ask <= 0.0 or best_ask < best_bid:
                    continue
                bid_depth_2tick = sum(p * s for p, s in bids if p >= best_bid - 0.0021)
                out[asset_id] = BookQuote(
                    bid=best_bid,
                    bid_size=best_bid_sz,
                    ask=best_ask,
                    ask_size=best_ask_sz,
                    bid_depth_2tick_usd=bid_depth_2tick,
                    asks=asks[:5],
                    bids=bids[:5],
                )
        return out

    def get_open_orders(self) -> list[dict[str, Any]]:
        orders: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(5):
            path = "/v1/orders?limit=200"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.api_get(path)
            for item in page.get("items") or []:
                status = str(item.get("status") or "")
                if status in ("accepted", "new", "partially_filled", "pending"):
                    orders.append(item)
            if not page.get("has_more"):
                break
            cursor = str(page.get("next_cursor") or "")
            if not cursor:
                break
        return orders

    def count_filled_orders(self) -> int:
        fills = 0
        cursor = ""
        for _ in range(5):
            path = "/v1/orders?limit=200"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.api_get(path)
            for item in page.get("items") or []:
                if item.get("asset_class") != ASSET_CLASS:
                    continue
                fq = float(item.get("filled_qty") or 0.0)
                if fq > 0.0:
                    fills += 1
            if not page.get("has_more"):
                break
            cursor = str(page.get("next_cursor") or "")
            if not cursor:
                break
        return fills

    def place_limit_order(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        limit_price: Decimal,
        position_effect: str | None = None,
        reason: str = "",
    ) -> dict[str, Any] | None:
        cid = self.state.next_client_order_id(self.commit8)
        payload: dict[str, Any] = {
            "client_order_id": cid,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "limit",
            "qty": fmt_dec(qty),
            "limit_price": fmt_dec(limit_price),
            "time_in_force": TIME_IN_FORCE,
        }
        if position_effect:
            payload["position_effect"] = position_effect

        if self.dry_run:
            print(
                f"[{utc_now()}] DRY_RUN {side.upper()} {payload['qty']} {symbol} @ {payload['limit_price']} "
                f"id={cid} reason={reason}",
                flush=True,
            )
            return {"order": {"id": f"dry_{cid}", "status": "dry_run", "client_order_id": cid}}

        try:
            resp = self.api_post("/v1/orders", payload)
            order = resp.get("order") or {}
            oid = str(order.get("id") or "")
            status = str(order.get("status") or "accepted")
            if oid:
                self.state.order_placed_at[oid] = time.time()
            self.state.save()
            print(
                f"[{utc_now()}] {side.upper()} {payload['qty']} {symbol} @ {payload['limit_price']} "
                f"id={cid} order={oid} status={status} reason={reason}",
                flush=True,
            )
            return resp
        except Exception as exc:
            print(f"[{utc_now()}] ORDER REFUSED {symbol} ({reason}): {exc}", file=sys.stderr, flush=True)
            return None

    def cancel_own_order(self, order: dict[str, Any], why: str) -> None:
        # SAFETY: Never cancel resting mf1: bind orders or orders in other asset classes!
        cid = str(order.get("client_order_id") or "")
        if order.get("asset_class") != ASSET_CLASS or not cid.startswith("mf1."):
            return
        oid = str(order.get("id") or "")
        if not oid:
            return
        if self.dry_run:
            print(f"[{utc_now()}] DRY_RUN CANCEL {oid} ({order.get('symbol')}) why={why}", flush=True)
            return
        try:
            self.api_delete(f"/v1/orders/{oid}")
            self.state.order_placed_at.pop(oid, None)
            self.state.save()
            print(f"[{utc_now()}] CANCEL {oid} ({order.get('symbol')}) why={why}", flush=True)
        except Exception as exc:
            print(f"[{utc_now()}] CANCEL FAILED {oid}: {exc}", file=sys.stderr, flush=True)

    def build_carry_candidates(self, books: dict[str, BookQuote], now_ts: float) -> list[CarryCandidate]:
        cands: list[CarryCandidate] = []
        for mm in self.catalog.values():
            if not mm.meta.tradable or mm.meta.close_only:
                continue
            if EXCLUDE_SYMBOL_RE.search(mm.symbol) or EXCLUDE_SYMBOL_RE.search(mm.slug):
                continue
            if mm.end_ts <= 0.0:
                continue
            # Prefer contracts resolving before race end (2h safety buffer); allow tiny
            # secondary slice for ultra-safe <=13d contracts converging toward $1.00.
            days_left = (mm.end_ts - now_ts) / 86400.0
            in_window = mm.end_ts <= (RACE_END_TS - 7200.0) and days_left >= 0.25
            near_post = (not in_window) and 0.25 <= days_left <= 13.5
            if not (in_window or near_post):
                continue
            q = books.get(mm.token)
            if q is None:
                continue
            spread = q.ask - q.bid
            if q.bid * q.bid_size < MIN_BID_SIZE_USD or q.bid_depth_2tick_usd < MIN_BID_DEPTH_2TICK_USD:
                continue

            net_ann_bid = net_annualized_yield(q.bid, days_left)
            net_ann_ask = net_annualized_yield(q.ask, days_left)
            tick = float(mm.meta.price_increment)

            tier = ""
            target_frac = 0.0
            allow_take = False
            maker_price = q.bid
            if spread >= 2.0 * tick - 1e-9:
                maker_price = min(q.ask - tick, q.bid + tick)

            if in_window and q.bid >= 0.996 and q.ask <= 0.999 and spread <= 0.0021:
                if net_ann_bid >= 0.060:
                    tier = "T1A"
                    target_frac = 0.10
                    allow_take = (q.ask <= 0.9985 and net_ann_ask >= 0.115 and spread <= 0.0021)
            elif in_window and q.bid >= 0.994 and q.ask <= 0.997 and spread <= 0.0021:
                if net_ann_bid >= 0.120:
                    tier = "T1B"
                    target_frac = 0.08
                    allow_take = (net_ann_ask >= 0.180 and spread <= 0.0021)
            elif in_window and q.bid >= 0.990 and q.ask <= 0.994 and spread <= 0.0031:
                if net_ann_bid >= 0.250:
                    tier = "T2"
                    target_frac = 0.025
                    allow_take = False  # Passive maker bid only for higher-tail Tier 2
            elif near_post and q.bid >= 0.996 and q.ask <= 0.998 and spread <= 0.0015:
                if net_ann_bid >= 0.080:
                    tier = "T1P"
                    target_frac = 0.04
                    allow_take = False

            if not tier:
                continue

            # Rank by risk-adjusted excess yield above rf (preferring Tier 1 certainty & in-window settlement)
            certainty_bonus = {"T1A": 1.4, "T1B": 1.2, "T1P": 0.95, "T2": 0.75}[tier]
            score = (net_ann_bid - RF_ANNUAL) * certainty_bonus
            cands.append(
                CarryCandidate(
                    match=mm,
                    quote=q,
                    tier=tier,
                    target_frac=target_frac,
                    days_left=days_left,
                    limit_price=maker_price,
                    maker_price=maker_price,
                    net_ann_bid=net_ann_bid,
                    net_ann_ask=net_ann_ask,
                    allow_take=allow_take,
                    score=score,
                )
            )
        cands.sort(key=lambda c: c.score, reverse=True)
        return cands

    def check_tail_stops(
        self,
        positions: dict[str, dict[str, Any]],
        open_by_sym: dict[str, list[dict[str, Any]]],
        books: dict[str, BookQuote],
    ) -> None:
        for sym, pos in positions.items():
            qty_txt = str(pos.get("qty") or "0")
            qty_val = float(qty_txt)
            if qty_val <= 0.0 or not sym.endswith(".POLYMARKET"):
                continue
            mm = self.catalog.get(sym)
            if mm is None:
                continue
            q = books.get(mm.token)
            if q is None:
                continue
            avg_entry = float(pos.get("avg_price") or self.state.entry_prices.get(sym) or 0.0)
            if avg_entry <= 0.0:
                avg_entry = q.bid
            else:
                self.state.entry_prices.setdefault(sym, avg_entry)

            tier = self.state.entry_tiers.get(sym, "T1B")
            drop = avg_entry - q.bid
            thresh = STOP_DROP_TIER2 if tier == "T2" else STOP_DROP_TIER1
            tick = float(mm.meta.price_increment)
            if drop >= thresh and drop >= STOP_MIN_TICKS_BELOW * tick:
                # Cancel any resting buys on this symbol first
                for ord_item in open_by_sym.get(sym, []):
                    if ord_item.get("side") == "buy":
                        self.cancel_own_order(ord_item, "tail_stop")
                has_open_sell = any(o.get("side") == "sell" for o in open_by_sym.get(sym, []))
                if has_open_sell:
                    continue
                stop_px = round_price_down(max(0.01, q.bid - tick), mm.meta.price_increment)
                self.place_limit_order(
                    symbol=sym,
                    side="sell",
                    qty=Decimal(qty_txt),
                    limit_price=stop_px,
                    position_effect="close",
                    reason=f"tail_stop entry={avg_entry:.3f} bid={q.bid:.3f}",
                )

    def scan_complement_arb(
        self,
        equity: float,
        cash: float,
        deployed: float,
        positions: dict[str, dict[str, Any]],
        open_by_sym: dict[str, list[dict[str, Any]]],
        books: dict[str, BookQuote],
    ) -> float:
        for event_id, pair in self.events_map.items():
            if len(pair) != 2 or event_id in self.state.arb_done_events:
                continue
            by_side = {m.side: m for m in pair}
            if "YES" not in by_side or "NO" not in by_side:
                continue
            ym, nm = by_side["YES"], by_side["NO"]
            if not (ym.meta.tradable and nm.meta.tradable and not ym.meta.close_only and not nm.meta.close_only):
                continue
            if ym.symbol in positions or nm.symbol in positions:
                continue
            if open_by_sym.get(ym.symbol) or open_by_sym.get(nm.symbol):
                continue
            yq, nq = books.get(ym.token), books.get(nm.token)
            if yq is None or nq is None:
                continue
            total_cost = yq.ask + nq.ask + fee_per_share(yq.ask) + fee_per_share(nq.ask)
            if total_cost >= ARB_MAX_COST:
                continue
            max_leg_usd = min(equity * ARB_LEG_FRAC, (self.max_deploy_frac * equity - deployed) / 2.0, cash * 0.45)
            if max_leg_usd < MIN_ORDER_NOTIONAL:
                continue
            step = max(ym.meta.qty_increment, nm.meta.qty_increment)
            min_q = max(ym.meta.min_qty, nm.meta.min_qty)
            raw_qty = min(yq.ask_size * 0.8, nq.ask_size * 0.8, max_leg_usd / max(yq.ask, nq.ask))
            qty = round_qty_down(raw_qty, step)
            if qty < min_q:
                continue
            r1 = self.place_limit_order(
                ym.symbol, "buy", qty, round_price_down(yq.ask, ym.meta.price_increment),
                reason=f"comp_arb cost={total_cost:.4f}",
            )
            r2 = self.place_limit_order(
                nm.symbol, "buy", qty, round_price_down(nq.ask, nm.meta.price_increment),
                reason=f"comp_arb cost={total_cost:.4f}",
            )
            if r1 and r2:
                self.state.arb_done_events.append(event_id)
                self.state.save()
                deployed += float(qty) * total_cost
                cash -= float(qty) * total_cost
        return deployed

    def run_step(self) -> None:
        now_ts = time.time()
        if not self.catalog or now_ts - self.catalog_at >= CATALOG_REFRESH_SEC:
            self.refresh_catalog()

        account = self.api_get("/v1/account")
        equity = float(account.get("equity") or 0.0)
        cash = float(account.get("cash") or 0.0)
        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError("Invalid account equity")

        pos_resp = self.api_get("/v1/positions")
        positions: dict[str, dict[str, Any]] = {}
        deployed = 0.0
        for item in pos_resp.get("items") or []:
            sym = str(item.get("symbol") or "")
            qty = float(item.get("qty") or 0.0)
            if qty > 0.0:
                positions[sym] = item
                mv = float(item.get("market_value") or (qty * float(item.get("mark_price") or item.get("avg_price") or 1.0)))
                deployed += max(0.0, mv)

        open_orders = self.get_open_orders()
        open_pred = [o for o in open_orders if o.get("asset_class") == ASSET_CLASS]
        open_by_sym: dict[str, list[dict[str, Any]]] = {}
        reserved_buy_usd = 0.0
        for o in open_pred:
            sym = str(o.get("symbol") or "")
            open_by_sym.setdefault(sym, []).append(o)
            if o.get("side") == "buy":
                rem = max(0.0, float(o.get("qty") or 0.0) - float(o.get("filled_qty") or 0.0))
                lp = float(o.get("limit_price") or 0.0)
                reserved_buy_usd += rem * lp

        tokens = [m.token for m in self.catalog.values()]
        books = self.fetch_books(tokens)

        # 1. Monitor tail-risk stops on open positions
        self.check_tail_stops(positions, open_by_sym, books)

        # 2. Check complement arbitrage
        if cash > MIN_ORDER_NOTIONAL * 2 and len(open_pred) < MAX_OPEN_ORDERS_SOFT:
            deployed = self.scan_complement_arb(equity, cash - reserved_buy_usd, deployed + reserved_buy_usd, positions, open_by_sym, books) - reserved_buy_usd

        # 3. Build ranked carry candidates
        candidates = self.build_carry_candidates(books, now_ts)
        cand_by_sym = {c.match.symbol: c for c in candidates}

        # 4. Cancel stale or out-of-band passive buy orders (never touching mf1: bind order)
        stale_promoted: set[str] = set()
        for o in list(open_pred):
            if o.get("side") != "buy":
                continue
            sym = str(o.get("symbol") or "")
            oid = str(o.get("id") or "")
            placed_at = self.state.order_placed_at.get(oid, now_ts)
            age = now_ts - placed_at
            cand = cand_by_sym.get(sym)
            if cand is None:
                self.cancel_own_order(o, "no_longer_eligible")
                continue
            lp = float(o.get("limit_price") or 0.0)
            if lp > cand.quote.ask + 0.0005:
                self.cancel_own_order(o, "limit_above_ask")
                continue
            if age >= self.maker_ttl_sec and cand.allow_take and lp < cand.quote.ask - 1e-6:
                self.cancel_own_order(o, "maker_ttl_step_up")
                stale_promoted.add(sym)

        # Refresh open count/reservation after any cancels
        if stale_promoted:
            open_orders = self.get_open_orders()
            open_pred = [o for o in open_orders if o.get("asset_class") == ASSET_CLASS]
            open_by_sym = {}
            reserved_buy_usd = 0.0
            for o in open_pred:
                sym = str(o.get("symbol") or "")
                open_by_sym.setdefault(sym, []).append(o)
                if o.get("side") == "buy":
                    rem = max(0.0, float(o.get("qty") or 0.0) - float(o.get("filled_qty") or 0.0))
                    reserved_buy_usd += rem * float(o.get("limit_price") or 0.0)

        filled_count = self.count_filled_orders()
        total_committed = deployed + reserved_buy_usd
        max_deploy_usd = equity * self.max_deploy_frac
        avail_cash = max(0.0, cash - reserved_buy_usd)
        print(
            f"[{utc_now()}] equity=${equity:,.2f} cash=${cash:,.2f} deployed=${deployed:,.2f} "
            f"reserved=${reserved_buy_usd:,.2f} open_pred={len(open_pred)} fills={filled_count} cands={len(candidates)}",
            flush=True,
        )

        # Track held events so we stay diversified across uncorrelated events
        held_event_side: dict[str, str] = {}
        for sym in list(positions.keys()) + list(open_by_sym.keys()):
            mm = self.catalog.get(sym)
            if mm is not None:
                held_event_side[mm.meta.event_id] = mm.side

        # 5. Allocate to ranked carry candidates
        for cand in candidates:
            if len(open_pred) >= MAX_OPEN_ORDERS_SOFT:
                break
            sym = cand.match.symbol
            if open_by_sym.get(sym):
                continue
            eid = cand.match.meta.event_id
            existing_side = held_event_side.get(eid)
            if existing_side and existing_side != cand.match.side:
                continue
            budget_left = min(max_deploy_usd - total_committed, avail_cash)
            if budget_left < MIN_ORDER_NOTIONAL:
                break

            pos = positions.get(sym)
            pos_val = 0.0
            if pos:
                pos_val = float(pos.get("market_value") or (float(pos.get("qty") or 0.0) * cand.quote.bid))
            target_usd = equity * cand.target_frac
            needed_usd = target_usd - pos_val
            if needed_usd < max(MIN_ORDER_NOTIONAL, equity * 0.004):
                continue

            # Choose limit price & order size:
            # - If promoted after maker TTL or seeding initial diversified fills on high-carry T1A/T1B,
            #   allow taking strictly at top-of-book ask (never walking the book!).
            take_now = cand.allow_take and (
                sym in stale_promoted
                or (filled_count < STARTER_MIN_FILLS_TARGET and pos_val == 0.0 and cand.tier in ("T1A", "T1B"))
            )
            if take_now:
                price_f = cand.quote.ask
                size_cap_usd = cand.quote.ask * cand.quote.ask_size * 0.85
                tranche_mult = 0.50 if (sym not in stale_promoted and filled_count < STARTER_MIN_FILLS_TARGET) else 1.0
                order_usd = min(needed_usd * tranche_mult, budget_left, equity * MAX_ORDER_EQUITY_FRAC, size_cap_usd)
                mode = f"take_{cand.tier}"
                ann_y = cand.net_ann_ask
            else:
                price_f = cand.maker_price
                # Cap passive order sensibly so it doesn't swamp the resting queue
                order_usd = min(needed_usd, budget_left, equity * MAX_ORDER_EQUITY_FRAC)
                mode = f"maker_{cand.tier}"
                ann_y = cand.net_ann_bid

            limit_dec = round_price_down(price_f, cand.match.meta.price_increment)
            limit_f = float(limit_dec)
            if limit_f <= 0.0 or limit_f >= 1.0:
                continue
            qty_dec = round_qty_down(order_usd / limit_f, cand.match.meta.qty_increment)
            if qty_dec < cand.match.meta.min_qty:
                continue
            notional_est = float(qty_dec) * limit_f
            if notional_est < MIN_ORDER_NOTIONAL:
                continue

            resp = self.place_limit_order(
                symbol=sym,
                side="buy",
                qty=qty_dec,
                limit_price=limit_dec,
                reason=f"{mode} ann={ann_y*100:.1f}% d={cand.days_left:.1f}",
            )
            if resp is not None:
                self.state.entry_tiers[sym] = cand.tier
                self.state.entry_prices.setdefault(sym, limit_f)
                self.state.save()
                total_committed += notional_est
                avail_cash -= notional_est
                held_event_side[eid] = cand.match.side
                open_by_sym.setdefault(sym, []).append({"symbol": sym, "side": "buy"})
                open_pred.append({"symbol": sym, "side": "buy"})


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        raise RuntimeError("Missing CT_API_KEY environment variable")
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters")

    poll_sec = max(15, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    max_deploy_frac = float(os.environ.get("MAX_DEPLOY_FRAC", str(MAX_DEPLOY_DEFAULT)))
    maker_ttl_sec = int(os.environ.get("MAKER_TTL_SEC", str(MAKER_TTL_DEFAULT)))
    state_path = Path(os.environ.get("STATE_PATH", "state.json"))
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    run_once = os.environ.get("ONCE", "") == "1"

    state = LocalState(state_path)
    bot = SignalLedgerBot(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        state=state,
        max_deploy_frac=max_deploy_frac,
        maker_ttl_sec=maker_ttl_sec,
        dry_run=dry_run,
    )
    print(
        f"[{utc_now()}] SignalLedgerPM starting (commit8={commit8}, poll={poll_sec}s, "
        f"max_deploy={max_deploy_frac:.2f}, maker_ttl={maker_ttl_sec}s, dry_run={dry_run})",
        flush=True,
    )

    while True:
        try:
            bot.run_step()
        except KeyboardInterrupt:
            print(f"[{utc_now()}] stopping cleanly", flush=True)
            break
        except Exception as exc:
            print(f"[{utc_now()}] cycle error: {exc}", file=sys.stderr, flush=True)
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
