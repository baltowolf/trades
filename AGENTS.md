# AGENTS.md

This file guides agents working on this repository.

## Senior Engineering & Financial Integrity Standards

- **Real money, absolute priority.** The code manages real personal capital. Correctness and mathematical soundness are priority #1. Zero tolerance for calculation errors, unhandled exceptions, or lot-rounding mistakes.
- **Fail-closed.** A malformed `portfolio.json`, an unreachable MOEX ISS / smart-lab, or too few parsed company profiles must never produce recommendations. Exit with an error instead. A company without data is never silently marked as "passing".
- **Buy-and-hold scope.** There is NO profit-taking logic anymore: no grids, no stops, no time exits. Shares are held forever; the script only advises on fundamental exits (broken criteria), rebalancing (with dividend-loss accounting), and new candidates.
- **Self-checks.** Any non-trivial logic change must be covered in `--selftest` (inside the single script) before finalizing. Run `python buffett_portfolio.py --selftest` before every commit.
- **Russian comments and log messages.** Keep them Russian.

## Project

Single-file Buffett portfolio screener for MOEX (`buffett_portfolio.py`).
Python 3.14, sole external dependency: `requests`. One-shot run (no daemon,
no Telegram).

Files in the repo: `buffett_portfolio.py`, `portfolio.json` (the portfolio),
`README.md`, `AGENTS.md`, `.gitignore`. Nothing else — old tracker artifacts
(`moex_tracker.py`, `test_fixes.py`, `strategy_targets.json`, `STRATEGY.md`,
`state.json`, `notifications.json`, `screen_results.json`, `.env*`) are
intentionally gone.

## Data sources (do not swap for ad-hoc ones)

1. **MOEX ISS** — all TQBR shares: price, lot, cap, turnover, sectype.
2. **Smart-lab** `/q/{ticker}/f/y/` pages — IFRS 2021–2025 by year + an LTM
   column. Uniform for all sectors, including banks (ROE, NPL, capital
   adequacy) and IT. Parser keys on row labels (`Чистая прибыль, млрд руб`,
   `ROE, %`, `P/E`, `Дивиденд, руб/акцию`, `Долг/EBITDA`, ...); year values
   live in `<td>` indexes from the year-header row, LTM at max_index + 2.

Freshness rule: metric = LTM if present, else the last completed year. This
is deliberate: it exposed PLZL's debt blow-up (Долг/EBITDA 3.11 LTM vs 1.07
in 2025). Do not "fix" it back to year-values.

## Universe integrity

Scanned set = cap ≥ 50 bln ₽ AND daily turnover ≥ 30 mln ₽, ∪ cap ≥ 200 bln
(always, even on a quiet day), ∪ `MUST_SCAN` control list (banks, IT, blue
chips), ∪ current portfolio tickers. When the whole market shows zero
turnover (pre-open), the liquidity filter is disabled with a printed warning.
Skipped-by-liquidity tickers are printed explicitly — "no company missed"
must stay verifiable.

## Criteria (strict, all hard)

cap ≥ 100 bln ₽; net income > 0 in ≥ 4 of 5 years and LTM > 0; median ROE
(5 yrs) ≥ 15%; P/E ≤ 10; Долг/EBITDA ≤ 1.5 (banks: NPL ≤ 5%, capital ≥ 8%);
dividends LTM > 0. Negative-equity buyback artifacts (HEAD) → flag, not a
fail. Dividend history < 3 years → flag «проверить вручную». Everything is
CLI-overridable; defaults stay strict.

Portfolio construction: weights proportional to the quality score, clipped
to [5%, 15%], max 10 positions, share classes ао/ап deduped (ао wins).
Rebalancing: ±4 p.п. no-trade band; every sell prints the recurring dividend
loss (value × yield) vs the one-off commission.

## Code Style

- Single file, pure functions, module-level ALL_CAPS constants. No classes.
- Type hints on function signatures, not on locals.
- `requests` is the only external dependency; everything else is stdlib.
- No JSON files are written by the script: it reads `portfolio.json` and
  prints to console only.

## Git

- Working tree must remain clean.
- All production improvements must be committed and pushed to the upstream
  remote.
- `portfolio.json` is tracked (it is the portfolio record); runtime junk
  (`__pycache__`, `*.tmp`) stays gitignored.
