# OKX offline AMD replay

A small, offline research tool that replays a four-hour range, sweep, reclaim and retest sequence from local, time-stamped snapshots. It exposes when a signal became knowable, why a setup was rejected, and the assumptions used at each transition.

This is a **signal replay**, not a portfolio backtest or exchange client. `ENTRY_INTENT` is an event in a research ledger, not a fill. The tool never connects to an exchange, submits an order, computes realized P&L, or reads account credentials. It is not affiliated with OKX. The example uses fabricated prices, instruments and contract terms. Its results do not measure profitability.

## Quick start

From the repository root with Python 3.9 or later. No dependencies to install.

```sh
python3 -m okx_amd replay --output demo.out.json
python3 -m okx_amd example --output synthetic-input.json
python3 -m okx_amd replay --input synthetic-input.json --output replay.out.json
python3 -m unittest discover -s tests -v
```

Use fresh output filenames. With the supplied example, both replay commands produce 269 events and the same input, configuration and event digests. There is one research-only entry intent and one late signal recorded as missed. The top-level source label differs: the built-in input is marked synthetic, and local files are marked user supplied and unverified.

## Use your own data

Start with the generated input as a schema example. See [input format](docs/input.md) for publication timestamps, candles, contract versions, ranking and funding coverage. You supply the point-in-time inputs; the tool does not infer historical rankings from today's market or fill missing funding rows. Treat absence of a signal as inconclusive if coverage is incomplete.

Only the research configuration in `okx_amd/example_config.json` is included. Its fees and thresholds are illustrative. The code checks decision-time visibility; it cannot verify the truth of timestamps or contract metadata supplied by a user.

## License

[MIT](LICENSE). This independent release does not include any private project history, deployment configuration, historical market archives or account records.
