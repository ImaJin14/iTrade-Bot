# Strategy specification: please fill this in

The system trades only what is written here. Nothing is guessed, and it refuses to
run while an answer is missing. Write in plain words; short answers are fine.

Write each rule so that **two people looking at the same chart would always agree**.
"Strong rejection" cannot be coded. "The candle closes above the previous candle's
high" can.

When it is done, the answers go into `config/strategy.yaml`, each rule gets code and
a test, and you approve the result before any backtest counts.

## A. The basics

Trading style, main timeframe, minimum reward to risk, risk per trade, most open orders,
most trades per day, and when you stop after losses.

## B. Timeframes and trend

1. Which timeframes set the direction, from highest to lowest?
2. What exactly makes the trend bullish? Bearish? Neither?
3. Must all of them agree? What happens when they do not?

## C. Market structure

1. **Swing high and low:** how many candles on each side must be lower or higher?
2. **BOS:** does a wick through the swing count, or must the candle close beyond it?
3. **MSS and CHOCH:** how does each differ from a BOS for you? On which timeframe?
4. **Order block:** which candle is it? Is the zone its body or its full range?
5. How large must the move away from the order block be?
6. When does an order block stop being valid? After one touch? After some time?
7. **Liquidity:** what counts? Equal highs or lows (how close?), session or previous-day highs and lows?
8. **Sweep:** must price close back inside? Within how many candles?
9. Do you use fair value gaps or premium and discount zones? If so, how?

## D. Entry

1. List the conditions in the order they must happen.
2. Where exactly does the limit order go: the edge, the middle, another level?
3. After the setup appears, how long may the order wait before it is cancelled?
4. What else cancels it (for example, price reaches the target first)?

## E. Stop-loss

1. Beyond which exact point? How much buffer, in pips, ATR or percent?
2. Is there a stop that is too wide or too tight to take?

## F. Take-profit and exit

1. A fixed multiple, the next liquidity level, or both? Which one wins?
2. Partial exits? How much, and where?
3. Move to break-even or trail? When exactly?
4. Any reason to close early (opposite CHOCH, news, end of week)?

## G. Confirmations and filters

For each, say whether it is **mandatory**, a **confirmation** or **optional**.
How many confirmations are needed at minimum? List any indicators with settings.

## H. When and what

1. Sessions, with times and time zone.
2. Days or hours to avoid. May trades stay open overnight, or over a weekend?
3. News: minutes to stay out before and after. Which events?
4. Exact instruments, the broker or exchange for each, and the account type.

## I. Limits

1. Risk per trade; daily, weekly and monthly loss limits; maximum drawdown.
2. Maximum open positions, and maximum trades per day and month.
3. After a stop-out, may the same zone be traded again? How many times?

## J. Examples

These matter most, because they become the tests. For each: instrument, date, time
with time zone, timeframe, entry, stop, target and a screenshot.

- At least **5 trades you would take**, including some that lost.
- At least **5 that look close but you would skip**, and why.
