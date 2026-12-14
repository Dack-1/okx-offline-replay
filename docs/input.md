# Local snapshot, schema 1

Create a concrete example with `python3 -m okx_amd example --output case.json`. The entire example is generated locally. Prices, fees and other decimals should be strings or exact integers, not floating-point JSON numbers.

- `start`, `end`: start inclusive and end exclusive, Unix UTC milliseconds at one-hour boundaries. Replay is limited to 90 days; up to two prior days of candles can warm up the example configuration. Four-hour intervals align to UTC.
- `instruments`: versioned linear USDT perpetual metadata. Each row has `instId`, `batch`, `listed`, `effective`, `known_at`, `valid_to`, `state`, `source`, `terms` and `underlying`. A version must have been known when the candle becomes visible and cover the whole candle interval. Use the generated record to see the required term fields.
- `candles`: 1-hour rows, with `trade` and `mark` kept separate, confirmed as `"1"`. Provide three nonnegative volume columns for trade rows and none for mark rows. `known_at` cannot precede `end`; a later-published version requires a nonempty `publication_ref`. Same-time conflicting values are not arbitrarily resolved.
- `rankings`: hourly snapshots with `cutoff`, `known_at`, `status` and `ranks`. Each rank is `[instId, batch, rank]`. Missing, explicitly unknown or late snapshots are not replaced with later rankings. Membership is supplied, not calculated from current liquidity.
- `expected_funding`: rows of `[instId, batch, UTC_day_start, [expected_settlement_times]]`. An empty list explicitly asserts a known no-settlement day. A missing day means unknown, not zero.
- `realized_funding`: each row has `key` as `[instId, batch]`, `funding_time`, `known_at`, `realized_rate` and `refs`. The replay checks the visible coverage against the provided funding schedule before producing an entry intent. These are inputs to a hypothetical cost check, not cashflows booked to an account.

## Interpreting output

`known_at` and `decision_time` are when the replay could know or act on the result. The event's market timestamp can be earlier. `dependencies` records what each decision used. `ENTRY_INTENT` never has executed quantity; `fills_simulated` is always zero. Use the digests to compare the same inputs and rule version, not to claim a test on historical data passed.
