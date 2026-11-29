# Binance spot/futures flow collection v1

This collector stores confirmed Binance 1-minute candles for both spot and USD-M
perpetual markets. It uses public endpoints and does not require API credentials.

## What is stored

For each candle, the Binance kline response provides total base/quote volume and
taker-buy base/quote volume. The collector derives:

- `taker_sell_base = volume_base - taker_buy_base`
- `taker_sell_quote = volume_quote - taker_buy_quote`
- `net_taker_base = taker_buy_base - taker_sell_base`
- `net_taker_quote = taker_buy_quote - taker_sell_quote`

The net fields are candle-level taker-flow / CVD estimates. They do not identify
wallets, prove organic demand, or show whether a trader opened or closed a position.
Keep the raw Binance page alongside each normalized observation.

## Run

Install the project in a Python 3.11+ environment:

```bash
python -m pip install -e ".[dev]"
```

Collect spot flow:

```bash
gcie-binance-flow --instrument ABCUSDT --market spot --interval 1m \
  --start-ms 1795900800000 --end-ms 1795904400000 \
  --db data/raw/research.sqlite
```

Collect USD-M perpetual flow for the same interval:

```bash
gcie-binance-flow --instrument ABCUSDT --market perpetual --interval 1m \
  --start-ms 1795900800000 --end-ms 1795904400000 \
  --db data/raw/research.sqlite
```

The time range is UTC epoch milliseconds and is half-open: `[start_ms, end_ms)`.
The database path must live on persistent storage if collection is scheduled on a
worker. A temporary GitHub Actions runner is not a durable database host.

## Persistence and resume guarantees

- Each API response page is committed separately.
- Raw response JSON, normalized rows, and the partition cursor are committed in
  one SQLite transaction.
- Re-running a failed historical partition resumes at its last committed cursor.
- Current/future-reaching partitions are replayed on the next run so newly closed
  candles are not missed.
- Observation keys include venue, market type, instrument, metric, and event time;
  spot and perpetual rows cannot overwrite one another.
- Only candles whose close time has passed are normalized.

## Current scope and limitations

This first increment collects spot and USD-M perpetual taker flow only. Existing
collectors continue to provide Binance funding history and Bybit historical open
interest. Binance historical open-interest integration, automated instrument
discovery, coverage/gap reports, and the persistent scheduled worker are separate
follow-up tasks. Do not interpret this collector alone as a buy/sell signal.
