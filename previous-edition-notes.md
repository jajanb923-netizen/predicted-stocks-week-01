# Previous-edition notes (written before building, 23 Dec 2026)

There is no previous predicted-stocks-week edition to study, so these notes
come from the closest prior races run by this entrant on 22 Dec 2026
(predicted-stocks-race-01 and the two crypto races) and from the scoring
formula in RULES.txt. Nothing here is invented leaderboard data.

- The earlier stocks bot ran cross-sectional momentum at ~150% gross in
  MSTR/MSFT/META/TSLA/AMZN/AAPL. That sizing is wrong for gamma=10 over
  five daily splits: variance is penalised roughly five times harder than
  mean return is rewarded, so one -2% split wipes out a week of gains.
  This entry therefore caps gross at 0.55–0.90 and prefers SPY/QQQ and
  mega-cap quality over high-beta names.
- What worked mechanically and is kept: Yahoo 5-minute chart quotes for
  intraday momentum, chunked orders (which make the >=10 fills gate and
  the >=80% tagged share easy), and `mf1.<commit8>.<n>` order tagging.
- What failed operationally and is fixed: the earlier bot died on an
  unretried `IncompleteRead`/`RemoteDisconnected` from urllib and on a VM
  restart. Every HTTP call here retries with backoff, ambiguous order
  posts are reconciled against the server order list before any retry,
  and session state plus the order counter persist atomically so a
  restart resumes monitoring instead of re-entering or reusing an id.
- Gain-locking per split mattered more than squeezing the last move:
  banking +0.6% and going flat beats riding a winner into a reversal
  when the score is computed per day. A flat day scores exactly par,
  which beats a forced trade on a downtrend day, so unclear tapes are
  sat out — with a late-week fallback so the minimum-fills gate can
  never be missed by caution alone.
