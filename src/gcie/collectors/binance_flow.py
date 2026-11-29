"""Persist Binance spot and USD-M perpetual taker-flow candles page by page.

The Binance kline payload exposes taker-buy base/quote volume. Sell volume is
derived as total volume minus taker-buy volume; net taker flow is buy minus sell.
These are candle-level aggressor-flow estimates, not wallet-level flows.
"""
from __future__ import annotations

import argparse
import json
import time
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from gcie.collectors.public_market import JsonFetcher, public_json, utc_iso
from gcie.storage.sqlite_store import SQLiteResearchStore

DAY_MS = 86_400_000
ENDPOINTS = {
    "spot": ("https://api.binance.com", "/api/v3/klines"),
    "perpetual": ("https://fapi.binance.com", "/fapi/v1/klines"),
}


def interval_milliseconds(interval: str) -> int:
    """Convert a Binance interval such as 1m or 1h to milliseconds."""
    units = {"m": 60_000, "h": 3_600_000, "d": DAY_MS, "w": 7 * DAY_MS}
    try:
        amount, unit = int(interval[:-1]), interval[-1]
        if amount <= 0:
            raise ValueError
        return amount * units[unit]
    except (ValueError, KeyError, IndexError) as exc:
        raise ValueError(f"Unsupported Binance interval: {interval}") from exc


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid decimal in Binance kline field {field}") from exc
    if not result.is_finite():
        raise ValueError(f"Non-finite decimal in Binance kline field {field}")
    return result


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def normalize_kline(
    item: list[Any], *, symbol: str, market_type: str, interval: str, now_ms: int
) -> dict[str, Any] | None:
    """Normalize one Binance kline and derive candle-level taker flow."""
    if len(item) < 11:
        raise ValueError("Malformed Binance kline row")
    opened = int(item[0])
    close_time = int(item[6])
    if close_time >= now_ms:
        return None

    volume_base = _decimal(item[5], "volume")
    volume_quote = _decimal(item[7], "quote asset volume")
    taker_buy_base = _decimal(item[9], "taker buy base volume")
    taker_buy_quote = _decimal(item[10], "taker buy quote volume")
    taker_sell_base = volume_base - taker_buy_base
    taker_sell_quote = volume_quote - taker_buy_quote
    if taker_sell_base < 0 or taker_sell_quote < 0:
        raise ValueError("Binance taker-buy volume exceeds total candle volume")

    return {
        "venue": "binance",
        "market_type": market_type,
        "instrument": symbol,
        "metric": f"ohlcv_flow_{market_type}_{interval}",
        "event_time": utc_iso(opened),
        "event_time_ms": opened,
        "open": str(item[1]),
        "high": str(item[2]),
        "low": str(item[3]),
        "close": str(item[4]),
        "volume_base": str(item[5]),
        "volume_quote": str(item[7]),
        "trade_count": int(item[8]),
        "taker_buy_base": str(item[9]),
        "taker_sell_base": _decimal_text(taker_sell_base),
        "taker_buy_quote": str(item[10]),
        "taker_sell_quote": _decimal_text(taker_sell_quote),
        "net_taker_base": _decimal_text(taker_buy_base - taker_sell_base),
        "net_taker_quote": _decimal_text(taker_buy_quote - taker_sell_quote),
        "close_time_ms": close_time,
        "confirmed": True,
        "source_endpoint": ENDPOINTS[market_type][1],
    }


def collect_binance_flow(
    *,
    symbol: str,
    market_type: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    database: str | Path,
    fetcher: JsonFetcher = public_json,
    now_ms: int | None = None,
    limit: int = 1000,
    chunk_ms: int = DAY_MS,
    pause_seconds: float = 0.05,
) -> dict[str, int]:
    """Collect bounded Binance flow candles with one SQLite commit per API page.

    The requested range is half-open [start_ms, end_ms). Raw responses, normalized
    rows, and the partition cursor are committed atomically. Re-running a failed
    command safely replays unfinished partitions without duplicating observations.
    """
    symbol = symbol.strip().upper()
    if not symbol:
        raise ValueError("symbol is required")
    if market_type not in ENDPOINTS:
        raise ValueError("market_type must be 'spot' or 'perpetual'")
    step = interval_milliseconds(interval)
    if start_ms < 0 or end_ms <= start_ms:
        raise ValueError("Require 0 <= start_ms < end_ms")
    if not 1 <= limit <= 1000:
        raise ValueError("Binance kline limit must be between 1 and 1000")
    if chunk_ms <= 0:
        raise ValueError("chunk_ms must be positive")

    now = int(time.time() * 1000) if now_ms is None else now_ms
    base, path = ENDPOINTS[market_type]
    # Checkpoint identity does not include market_type, so encode it in the metric.
    metric = f"ohlcv_flow_{market_type}_{interval}"
    store = SQLiteResearchStore(database)
    stats = {
        "partitions_total": 0,
        "partitions_skipped": 0,
        "pages_committed": 0,
        "rows_saved": 0,
    }

    cursor_partition = start_ms
    while cursor_partition < end_ms:
        boundary = (cursor_partition // chunk_ms + 1) * chunk_ms
        partition_end = min(boundary, end_ms)
        stats["partitions_total"] += 1
        key = {
            "venue": "binance", "metric": metric, "instrument": symbol,
            "partition_start_ms": cursor_partition, "partition_end_ms": partition_end,
        }
        checkpoint = store.get_checkpoint(**key)
        if checkpoint is not None and checkpoint["status"] == "complete":
            stats["partitions_skipped"] += 1
            cursor_partition = partition_end
            continue

        # An unfinished/current partition gets a run suffix because the raw response
        # may legitimately change when the last candle closes on a later invocation.
        run_suffix = "" if partition_end <= now else f"@{now}"
        cursor = cursor_partition
        # Resume from the last atomically committed page for closed partitions.
        # Current partitions are deliberately replayed so newly closed candles are
        # not missed when the same time window is collected again.
        if checkpoint is not None and partition_end <= now:
            saved_cursor = checkpoint.get("next_cursor")
            if saved_cursor is not None:
                candidate = int(saved_cursor)
                if cursor_partition < candidate < partition_end:
                    cursor = candidate
        while cursor < partition_end:
            params = urlencode({
                "symbol": symbol, "interval": interval, "startTime": cursor,
                "endTime": partition_end - 1, "limit": limit,
            })
            url = f"{base}{path}?{params}"
            payload = fetcher(url)
            if not isinstance(payload, list):
                raise ValueError(f"Unexpected Binance kline response for {symbol}")
            if not payload:
                page_key = (
                    f"binance:{market_type}:{metric}:{symbol}:"
                    f"{cursor_partition}-{partition_end}:{cursor}{run_suffix}"
                )
                store.commit_page(
                    **key, page_key=page_key, raw_payload={"url": url, "response": payload},
                    observations=[], request_cursor=str(cursor), next_cursor=str(partition_end),
                    status="complete" if partition_end <= now else "running",
                )
                stats["pages_committed"] += 1
                break

            page_last: int | None = None
            rows: list[dict[str, Any]] = []
            for item in payload:
                if len(item) < 11:
                    raise ValueError("Malformed Binance kline row")
                opened = int(item[0])
                page_last = opened if page_last is None else max(page_last, opened)
                if cursor_partition <= opened < partition_end:
                    row = normalize_kline(
                        item, symbol=symbol, market_type=market_type,
                        interval=interval, now_ms=now,
                    )
                    if row is not None:
                        rows.append(row)
            if page_last is None or page_last < cursor:
                raise RuntimeError("Binance kline pagination did not advance")
            next_cursor = page_last + step
            if next_cursor <= cursor:
                raise RuntimeError("Binance kline pagination did not advance")
            finished = next_cursor >= partition_end
            page_key = (
                f"binance:{market_type}:{metric}:{symbol}:"
                f"{cursor_partition}-{partition_end}:{cursor}{run_suffix}"
            )
            store.commit_page(
                **key, page_key=page_key, raw_payload={"url": url, "response": payload},
                observations=rows, request_cursor=str(cursor), next_cursor=str(next_cursor),
                status="complete" if finished and partition_end <= now else "running",
            )
            stats["pages_committed"] += 1
            stats["rows_saved"] += len(rows)
            cursor = next_cursor
            if pause_seconds and cursor < partition_end:
                time.sleep(pause_seconds)

        cursor_partition = partition_end

    return stats


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instrument", required=True, help="Binance symbol, e.g. ABCUSDT")
    parser.add_argument("--market", choices=tuple(ENDPOINTS), required=True)
    parser.add_argument("--interval", default="1m")
    parser.add_argument(
        "--start-ms", required=True, type=int, help="Inclusive UTC epoch milliseconds"
    )
    parser.add_argument(
        "--end-ms", required=True, type=int, help="Exclusive UTC epoch milliseconds"
    )
    parser.add_argument("--db", required=True, type=Path, help="Persistent SQLite database path")
    parser.add_argument("--chunk-ms", type=int, default=DAY_MS)
    parser.add_argument("--limit", type=int, default=1000)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    stats = collect_binance_flow(
        symbol=args.instrument, market_type=args.market, interval=args.interval,
        start_ms=args.start_ms, end_ms=args.end_ms, database=args.db,
        chunk_ms=args.chunk_ms, limit=args.limit,
    )
    print(json.dumps({
        "status": "ok", "venue": "binance", "instrument": args.instrument.upper(),
        "market": args.market, "interval": args.interval, "db": str(args.db), **stats,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
