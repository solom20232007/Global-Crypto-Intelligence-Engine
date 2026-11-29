from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

from gcie.collectors.binance_flow import collect_binance_flow, normalize_kline
from gcie.storage.sqlite_store import SQLiteResearchStore

MINUTE = 60_000


def kline(opened, *, volume="10", quote="100", buy_base="7", buy_quote="70"):
    return [
        opened, "9", "11", "8", "10", volume, opened + MINUTE - 1,
        quote, 12, buy_base, buy_quote, "0",
    ]


@pytest.mark.parametrize(
    ("market", "expected_host", "expected_path", "market_type"),
    [
        ("spot", "api.binance.com", "/api/v3/klines", "spot"),
        ("perpetual", "fapi.binance.com", "/fapi/v1/klines", "perpetual"),
    ],
)
def test_normalize_binance_flow_and_market_routing(
    tmp_path, market, expected_host, expected_path, market_type
):
    calls = []

    def fetch(url):
        calls.append(url)
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        assert parsed.netloc == expected_host
        assert parsed.path == expected_path
        assert params["symbol"] == ["ABCUSDT"]
        return [kline(0)]

    db = tmp_path / "flow.sqlite"
    result = collect_binance_flow(
        symbol="abcusdt", market_type=market, interval="1m",
        start_ms=0, end_ms=MINUTE, database=db, fetcher=fetch,
        now_ms=10 * MINUTE, pause_seconds=0,
    )
    assert result["rows_saved"] == 1
    assert len(calls) == 1
    row = SQLiteResearchStore(db).get_observations(
        venue="binance", metric=f"ohlcv_flow_{market}_1m", instrument="ABCUSDT",
        start_ms=0, end_ms=MINUTE,
    )[0]
    assert row["market_type"] == market_type
    assert row["taker_buy_base"] == "7"
    assert row["taker_sell_base"] == "3"
    assert row["taker_buy_quote"] == "70"
    assert row["taker_sell_quote"] == "30"
    assert row["net_taker_base"] == "4"
    assert row["net_taker_quote"] == "40"
    assert row["confirmed"] is True


def test_flow_decimal_math_does_not_use_binary_float():
    row = normalize_kline(
        kline(0, volume="0.3000", quote="0.9000", buy_base="0.1000", buy_quote="0.3000"),
        symbol="ABCUSDT", market_type="spot", interval="1m", now_ms=MINUTE + 1,
    )
    assert row is not None
    assert Decimal(row["taker_sell_base"]) == Decimal("0.2000")
    assert Decimal(row["net_taker_base"]) == Decimal("-0.1000")


def test_unconfirmed_candles_are_not_persisted(tmp_path):
    db = tmp_path / "flow.sqlite"
    result = collect_binance_flow(
        symbol="ABCUSDT", market_type="spot", interval="1m",
        start_ms=0, end_ms=MINUTE, database=db,
        fetcher=lambda _url: [kline(0)], now_ms=MINUTE - 1, pause_seconds=0,
    )
    assert result["rows_saved"] == 0
    assert SQLiteResearchStore(db).counts()["observations"] == 0


def test_page_level_persistence_survives_a_later_page_failure(tmp_path):
    db = tmp_path / "flow.sqlite"
    calls = []

    def failing_fetch(url):
        params = parse_qs(urlparse(url).query)
        calls.append(int(params["startTime"][0]))
        if len(calls) == 1:
            return [kline(0)]
        raise ConnectionError("network interrupted")

    with pytest.raises(ConnectionError):
        collect_binance_flow(
            symbol="ABCUSDT", market_type="spot", interval="1m",
            start_ms=0, end_ms=3 * MINUTE, database=db, fetcher=failing_fetch,
            now_ms=10 * MINUTE, limit=1, chunk_ms=3 * MINUTE, pause_seconds=0,
        )
    store = SQLiteResearchStore(db)
    assert store.counts()["raw_pages"] == 1
    assert store.counts()["observations"] == 1
    checkpoint = store.get_checkpoint(
        venue="binance", metric="ohlcv_flow_spot_1m", instrument="ABCUSDT",
        partition_start_ms=0, partition_end_ms=3 * MINUTE,
    )
    assert checkpoint["status"] == "running"
    assert checkpoint["next_cursor"] == str(MINUTE)


def test_short_pages_continue_until_empty_page_or_end(tmp_path):
    db = tmp_path / "flow.sqlite"
    history = [kline(i * MINUTE) for i in range(4)]
    calls = []

    def capped_fetch(url):
        params = parse_qs(urlparse(url).query)
        cursor = int(params["startTime"][0])
        calls.append(cursor)
        return [row for row in history if row[0] >= cursor][:1]

    result = collect_binance_flow(
        symbol="ABCUSDT", market_type="spot", interval="1m",
        start_ms=0, end_ms=4 * MINUTE, database=db, fetcher=capped_fetch,
        now_ms=10 * MINUTE, limit=1000, chunk_ms=4 * MINUTE, pause_seconds=0,
    )
    assert result["rows_saved"] == 4
    assert calls == [0, MINUTE, 2 * MINUTE, 3 * MINUTE]
    assert SQLiteResearchStore(db).counts()["observations"] == 4



def test_rerun_resumes_from_last_committed_page(tmp_path):
    db = tmp_path / "flow.sqlite"
    first_calls = []

    def fail_after_first_page(url):
        cursor = int(parse_qs(urlparse(url).query)["startTime"][0])
        first_calls.append(cursor)
        if len(first_calls) == 1:
            return [kline(0)]
        raise ConnectionError("network interrupted")

    with pytest.raises(ConnectionError):
        collect_binance_flow(
            symbol="ABCUSDT", market_type="spot", interval="1m",
            start_ms=0, end_ms=3 * MINUTE, database=db,
            fetcher=fail_after_first_page, now_ms=10 * MINUTE,
            limit=1, chunk_ms=3 * MINUTE, pause_seconds=0,
        )

    resumed_calls = []

    def resume(url):
        cursor = int(parse_qs(urlparse(url).query)["startTime"][0])
        resumed_calls.append(cursor)
        return [kline(cursor)]

    result = collect_binance_flow(
        symbol="ABCUSDT", market_type="spot", interval="1m",
        start_ms=0, end_ms=3 * MINUTE, database=db,
        fetcher=resume, now_ms=10 * MINUTE,
        limit=1, chunk_ms=3 * MINUTE, pause_seconds=0,
    )
    assert resumed_calls == [MINUTE, 2 * MINUTE]
    assert result["rows_saved"] == 2
    store = SQLiteResearchStore(db)
    assert store.counts()["observations"] == 3
    checkpoint = store.get_checkpoint(
        venue="binance", metric="ohlcv_flow_spot_1m", instrument="ABCUSDT",
        partition_start_ms=0, partition_end_ms=3 * MINUTE,
    )
    assert checkpoint["status"] == "complete"



def test_spot_and_perpetual_use_distinct_checkpoint_keys(tmp_path):
    db = tmp_path / "both-markets.sqlite"

    for market in ("spot", "perpetual"):
        collect_binance_flow(
            symbol="ABCUSDT", market_type=market, interval="1m",
            start_ms=0, end_ms=MINUTE, database=db,
            fetcher=lambda _url: [kline(0)], now_ms=10 * MINUTE,
            pause_seconds=0,
        )

    store = SQLiteResearchStore(db)
    assert store.counts()["observations"] == 2
    assert store.counts()["checkpoints"] == 2
    for market in ("spot", "perpetual"):
        rows = store.get_observations(
            venue="binance", metric=f"ohlcv_flow_{market}_1m",
            instrument="ABCUSDT", start_ms=0, end_ms=MINUTE,
        )
        assert len(rows) == 1
        assert rows[0]["market_type"] == market
