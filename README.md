# Jajan Quality Momentum — low-variance momentum bot for predicted-stocks-week-01

[![make.fun](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/jajanb923-netizen/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/jajanb923-netizen/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

Entry for the make.fun bounty: https://make.fun/bounty/predicted-stocks-week-01

Jajan Quality Momentum races live paper markets on predicted.gg across the
five NYSE sessions of 23, 24 (early close), 28, 29 and 30 December 2026.
Scoring is MPPM at gamma = 10 over daily splits, which punishes variance
about five times harder than it rewards mean return — one -2% day destroys
a week of steady gains — so the strategy is built to bank small, steady
intraday gains and to sit out unclear days entirely (a flat split scores
exactly par; a forced trade into a falling tape is how gamma=10 entries
die):

- **Universe:** liquid, comparatively low-volatility names only — SPY and
  QQQ first, then AAPL, MSFT, AMZN, GOOGL, with META/NVDA kept small by
  volatility-adjusted sizing. Every symbol was verified against
  predicted.gg's instrument list before entry.
- **Entry:** long-only intraday momentum, judged ~12 minutes after the
  open and re-checked for up to an hour. The market (SPY) must be
  trending up on the day with confirming breadth across the universe;
  downtrend and flat days are sat out. Gross exposure is moderate
  (about 0.55–0.90 of equity by signal strength), per-name cap 0.25,
  weights proportional to volatility-adjusted momentum.
- **Session risk lock:** flatten on a +0.60% session gain, a 0.50%
  drawdown from the session peak, a -0.35% session loss, or 12 minutes
  before the close — whichever comes first. No re-entry in the same
  session; flat overnight, over Christmas, and into the deadline.
- **Hard gates:** orders are chunked (≤ $4,000 each) and every race order
  is tagged `mf1.<commit8>.<n>` with a persistent crash-safe counter, so
  the ≥10 window fills and ≥80% tagged share clear with room to spare. A
  late-week fallback guarantees the fills gate even if every early
  session was sat out.
- **Robustness:** every HTTP call retries with backoff and survives
  truncated bodies and dropped connections; ambiguous order posts are
  reconciled against the server order list before any retry, and session
  state is persisted atomically so a restart resumes monitoring instead
  of re-entering.

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `strategy.py` — the live bot (runs on the entrant machine; the API key
  comes from the local environment only and is never committed).
  `python3 strategy.py --selftest` runs the offline unit tests.
- `PREDICTED.json` — bind-by-receipt linking this entry to the fresh
  predicted.gg agent.
- `previous-edition-notes.md` — lessons carried over from the earlier
  predicted.gg races.

Paper trading only; no real funds move.
