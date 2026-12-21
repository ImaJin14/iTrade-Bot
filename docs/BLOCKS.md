# Changing your strategy

1. Copy `config/templates/smc.yaml` and fill it in.
2. Upload it: `ats strategy upload my.yaml`, or use the web page (`ats web`).
3. Fix anything it lists. Incomplete files are kept as drafts.
4. Switch to it: `ats strategy activate 1`.

To change something, edit the file, raise `version`, and upload again. Old versions
are never overwritten, so going back is `ats strategy activate` with the old number.

**Switching turns live trading off** and voids the old test evidence, because the new
rules have not been tested. A strategy file cannot change the risk limits, and it cannot
contain code.

The wording fields (`entry_rules` and so on) are kept for reference. **Only the blocks
are executed**, so make sure they say the same thing.

## Setup block: where the order goes

**order_block_limit** finds the latest break of structure, goes back to the extreme that
started that move, and takes the last opposite-colour candle there as the order block. It
places a limit order in it. The stop goes beyond the block's full range plus the buffer,
and the target is `target_r` times the risk. One order block is only ever ordered once.

| Setting | Meaning |
|---|---|
| `zone` | Use the candle's `body` or its full `range` |
| `entry_at` | `near_edge` (touched first), `middle` or `far_edge` |
| `require_untouched` | `true` skips a block price has already returned to |
| `max_age_candles` | How long after the break the block may be used |
| `stop_buffer_atr`, `atr_period` | Room beyond the block, in average true ranges |

## Rule blocks

Each can be mandatory, a confirmation or an optional filter.

| Block | Passes when |
|---|---|
| `trend_direction` | The last structure break on that timeframe agrees with the trade |
| `structure_break` | The latest BOS, CHOCH or either agrees and is recent enough |
| `liquidity_sweep` | A swing was taken and price closed back inside, recently |
| `sweep_then_choch` | A sweep came first, then a CHOCH, both in the trade direction |
| `session` | The time and weekday are inside your windows |
| `moving_average_side` | Price is on the trade's side of a simple moving average |
| `stop_size` | The stop is between two sizes, measured in ATR |

## How the terms are defined

- **Swing:** a high with `swing_strength` lower highs on each side; lows mirror this. It
  only counts once those later candles have closed.
- **BOS / CHOCH:** a break of the latest swing with / against the previous direction.
  `break_by` decides whether a wick is enough. MSS is not separate; use `choch`.
- **Sweep:** the first time price goes past a swing, if it closes back inside within
  `reclaim_within` candles.
- Blocks look at the last 500 closed candles of their timeframe.

Not available yet: fair value gaps, equal highs and lows, previous-day and session levels,
partial exits, trailing stops and break-even moves. A rule that needs one needs a new block.
