# AlgoDesk Re-Audit: Indicators, Screens, Backtest, Pages

Repository: github.com/Aakashsaurav/Algodesk\_google, commit e5bdbbd (previous audit: 2c1a8bb). Audit date: 2 Dec 2026. Source code was not modified. This report is written so it can be handed to a coding agent: every finding has an ID, evidence, and a fix with an acceptance test. Runnable probe scripts are in the separate `audit_probes` folder (see section 6).

## 0. Method

- Checked out the new commit, rebuilt a clean environment with the repo's pinned numpy 2.2 / pandas 2.3, plus TA-Lib 0.8.3, `ta` and pandas-ta 0.4.71b0 as references.
- Ran the test suite: **132 tests, 127 pass, 5 fail** (N-16).
- **Indicators:** compared every indicator in `indicators/toolkit.py` with TA-Lib on two 3,000-bar series (price about 500, and about 70,000 with tiny volatility), and compared the four backends (builtin, TA-Lib, `ta`, pandas-ta) with each other.
- **Screens:** built a 12-symbol synthetic universe, ran every registered screen through `ScreenerEngine.scan` with an injected data fetcher, and checked (a) look-ahead, (b) reported metrics against an independent TA-Lib calculation, (c) sensitivity to history length, (d) a symbol whose data stops early.
- **Backtest:** wrote an independent backtester and compared trades and metrics with `BacktestEngine`; cross-checked `PortfolioBacktestEngine` against it; ran a truncation test for look-ahead on all five strategies (14,700 signal checks each).
- **Pages:** read the client-side calculations in the React views, searched for random, mock or hard-coded values, and verified the backend calculators behind the Technicals and Options pages. I did **not** drive the UI in a browser, so Live Terminal, Deployments, Risk, Dashboard, API Usage and the S/R Validation Lab were checked by code reading only.

## 1. Bottom line for screening and backtesting

The core math is right. Indicators match TA-Lib, the single-symbol backtest matches an independent oracle to the paisa, screens show no look-ahead and their numbers match an independent calculation. That is a solid base.

What is not yet safe is a set of defaults and labels that produce **plausible but wrong results without any warning**. The six that matter most:

1. The EMA crossover strategy silently runs 9/21 instead of 20/50 on short history, and reports 20/50 (N-12).
2. Default costs treat swing trades as intraday: net profit overstated by 62% in my test (N-14).
3. Stop-loss and target are ignored on the entry bar (N-13).
4. Prices are still raw: the corporate-action code exists but nothing feeds it, and screener output is labelled split-adjusted anyway (N-15).
5. The stochastic shown everywhere is the fast stochastic, up to 50 points away from the standard one (N-03).
6. Halted or stale symbols appear in screens as current matches (N-06).

## 2. Status of earlier findings

| Earlier ID | Status on e5bdbbd | How I checked |
| --- | --- | --- |
| C-01 duplicate exit orders | **Fixed** | Same probe now sends exactly 1 order (was 5) |
| C-03 risk gate blocks exits, kill switch fails open | **Fixed** | Corrupt kill-switch file now counts as engaged; SELL passes the gate with the cap and kill switch |
| C-05 auth and exposure | **Largely fixed** | Of 106 routes, only login and claim are unprotected mutating routes; `server.ts` binds 127.0.0.1 unless a cloud runtime or ALLOW\_REMOTE is set |
| C-06 plugin validator bypass | **Improved, still a denylist** | The three bypass snippets I used are now rejected. Treat uploaded Python as trusted code regardless |
| C-04 raw prices | **Still open in practice** | See N-15 |
| H-01 entry-bar exits | **Still open** | Reproduced, see N-13 |
| H-08 cost defaults | **Still open** | Reproduced, see N-14 |
| C-02, H-02 to H-07, H-09, H-10 | **Not re-verified** | The ARCHITECTURE.md describes fixes (ambiguous-submission handling, reconcilers, per-fill pricing); I did not re-read those code paths or re-run them |

## 3. Indicators

### Verified correct

Maximum difference from TA-Lib after the warm-up region has converged (last 500 bars, both price scales):

| Indicator | Builtin vs TA-Lib | Note |
| --- | --- | --- |
| SMA, EMA (20 and 200), ROC | below 1e-9 | exact |
| RSI (Wilder) | below 1e-13 | exact |
| ATR | below 1e-12 | exact |
| MACD line, signal, histogram | below 1e-10 | exact |
| ADX, +DI, -DI | below 1e-13 | exact |
| Bollinger Bands (population std) | up to 1.2e-6 at price 70,000 | sum-of-squares variance loses a little precision; harmless |
| Supertrend (10, 3) | 0 vs pandas-ta | directions and stop levels identical |

The recursive methods use the standard seeds (SMA seed for EMA, Wilder smoothing), so builtin results are the right reference.

### N-01 (High): the analytics requirements file cannot be installed

`requirements-analytics.txt` pins `pandas-ta>=0.3.14b0,<0.4.0`. PyPI now offers only 0.4.67b0 and 0.4.71b0, so `pip install -r requirements-analytics.txt` fails outright (reproduced). TA-Lib is not listed at all. Users end up with an unknown mix of backends.

**Fix:** drop the pandas-ta pin or move it to 0.4.x and test; list TA-Lib as an optional extra; show the active backend in every result (portfolio results already carry `ta_backends`; add it to single backtests and screens). **Acceptance:** a clean venv installs and `indicators/verify.py` passes.

### N-02 (Medium): warm-up values depend on which backend is installed

After about 100 to 200 bars all backends agree to 1e-13. Before that they differ: MACD signal by up to 2.4 (price 500) and 20 (price 70,000); `ta` EMA by up to 2.5 and 8.7; `ta` RSI by up to 3.9 and 5.5. The MACD line's first valid index is 25 in builtin and 33 in TA-Lib. The `ta` backend returns non-empty ATR and ADX values from bar 0, before they are meaningful. So the same strategy can trade differently on two machines when history is short.

**Fix:** make builtin the canonical implementation, use other libraries only for verification, and mask the first N values (N documented per indicator) on every backend. **Acceptance:** a test asserts identical output across backends from the first non-masked bar.

### N-03 (High): `stoch()` is the fast stochastic but is labelled as the standard one

`IndicatorToolkit.stoch(14, 3)` returns raw %K and its 3-bar average, which equals TA-Lib `STOCHF`. The Technicals page labels it 'Stochastic %K (14, 3)'. The standard (slow) stochastic that TradingView and Kite show, TA-Lib `STOCH(14,3,3)`, differs by up to 50 points (max 49.8 and 23.3 on my two series). When the high equals the low it returns 50, where TA-Lib returns 0.

**Fix:** add a `smooth_k` parameter defaulting to 3 (slow), keep `smooth_k=1` for fast, rename the UI row to say which one it is. **Acceptance:** default output equals TA-Lib `STOCH(14,3,0,3,0)`.

### N-05 (Medium): rolling high and low exclude the current bar

`rolling_high(window)` and `rolling_low(window)` use only the previous `window` bars. That is right for a breakout test (close above the prior N-bar high) but a user who expects the usual 'highest high over the last N bars including today' will silently get a different number. The behaviour is only in a helper docstring.

**Fix:** add `include_current: bool = False`, and state the semantics in the method docstring and in the authoring guide (section 5).

## 4. Screens

### Verified correct

- **No look-ahead:** for all 7 screens, scanning as of a past date with data cut at that date gives results identical to scanning with the full data (12 symbols each).
- **Metric values:** `close`, `change_pct`, `ema20`, `ema50`, `rsi14`, `atr_pct`, `vol_ratio` for all 12 symbols matched an independent TA-Lib calculation with 0 mismatches.
- No fake values: no `Math.random`, mock or demo data in `src/`.

### N-06 (High): stale or halted symbols appear as current matches

A symbol whose data ends 25 days before the as-of date is still returned by `all_metrics`, `golden_cross` and `trend_following`. The only hint is `last_date`; there is no stale flag and nothing in `missing_data`. Suspended, delisted or data-gapped names therefore show up as live matches.

**Fix:** add `max_stale_trading_days` (default 3): symbols whose last bar is older are excluded and listed in `missing_data` with a reason. **Acceptance:** the probe returns no row for that symbol.

### N-07 (Medium): `oversold_rebound` under-reports its warm-up

`required_bars` is 57, but the screen also uses EMA 50, ATR 14 and Supertrend. With only 57 bars of history, RSI differs from the full-history value by up to 1.4 points and one of 240 evaluations changed its match result. The live screener sizes its warm-up from `required_bars`, so live and end-of-day can disagree.

**Fix:** compute `required_bars` from every indicator the screen uses. **Acceptance:** a generic test evaluates each screen with full history and with exactly `required_bars` bars and requires identical `matched` and metrics within 0.01 (the probe `screen_check.py` T3 does this).

### N-08 (Medium): the warm-up heuristic guesses from parameter names

`BaseScreen.required_bars` scans integer parameters whose names contain tokens such as period, ema, rsi, atr, window, len or lookback. A custom parameter called `n`, `span`, `fast` or `bars` is ignored, so warm-up is too short for user-written screens.

**Fix:** add an explicit `lookback_bars(params)` that custom screens must override, and a generic warm-up invariance test that runs on every plugin at load time.

### N-09 (Medium): metric keys do not follow the parameters

Screens emit fixed keys (`ema20`, `ema50`, `rsi14`, `sma50`, `sma200`) even when the user sets other periods. The column labels are dynamic, so the table looks right, but exports, alerts and API consumers receive an `ema20` that holds EMA(9).

**Fix:** build keys from parameters (for example `ema_9`) or keep stable keys such as `ema_fast` and `ema_slow`.

### N-10 (Low): 'Golden Cross' is a state, not a cross

The screen matches whenever SMA 50 is above SMA 200, so any long-running uptrend matches. Rename it, or add a `cross_within_bars` parameter to find actual crossovers.

### N-11 (Medium): live and end-of-day paths differ in two ways

End-of-day reads all cached history; live warms up from `required_bars` (see N-07). Live also evaluates the still-forming bar as if it were closed, so ENTERED and EXITED alerts can flap within a bar. **Fix:** option `closed_bars_only` for live screens, and the warm-up fix above.

## 5. Backtest

### Verified correct

- **Single-symbol engine vs independent oracle** (700 daily bars, EMA 9/21, 14 trades, zero costs): with stops off and with stop 3% / target 8%, all trades matched on entry date, exit date, prices and quantity, and final equity, total return, CAGR, max drawdown, Sharpe, win rate and profit factor were equal (111.52% return, CAGR 32.32, drawdown 17.18, Sharpe 1.33, profit factor 5.38 in the first case).
- **Portfolio engine vs single engine** (one symbol, one slot, true zero-cost profile): same 15 trades, same dates and prices; final equity differs by about 16 rupees on 41,455 profit because the portfolio engine sizes slightly smaller. Multi-symbol invariants held: never more than the allowed concurrent positions, no trade larger than capital, per-symbol P&L sums to total.
- **No look-ahead in any shipped strategy:** truncating the data at 5 cut points and comparing signals gave 0 mismatches in 14,700 checks per strategy.

### N-12 (Critical): the strategy silently changes your parameters

`backtest/strategies/ema_crossover.py` lines 38 and 39: if fewer than `slow + 5` candles are available and the parameters are the defaults 20/50, `prepare()` replaces them with 9/21. The result still reports `params` 20/50 and the label 'EMA 20 / 50 Crossover'. Reproduced: with 45 bars the engine made 1 trade while a correct 20/50 produced 0; with 52 bars it made 2 trades versus 0.

**Fix:** delete the substitution. If there is not enough history, return no signals and add a warning to the result ('insufficient history: needs N bars'). **Acceptance:** with 45 bars the engine returns zero trades and a warning; a unit test enforces that no strategy changes its own parameters.

### N-13 (High): stop-loss and target are not applied on the entry bar

`backtest/engine.py` line 591 (and the same logic in `portfolio.py`) skips exit checks on the bar where the trade was entered. I set the entry day's low 10% below the open with a 3% stop: the engine did not stop out and held the trade until a strategy exit 27 days later. On daily bars with 3 to 5% stops this hides stops that a real account would have hit. The bias can go either way, so results are unreliable.

**Fix:** after an open-price fill, evaluate stop and target against the same bar using a conservative order (stop before target). **Acceptance:** the reproduction above exits at the stop on the entry day.

### N-14 (High): default costs and segment are wrong for swing trading

- The portfolio engine defaults to the `zerodha` profile with segment `equity_intraday` and holding type MIS, even on daily bars. On the same 15 trades (average hold 7.3 days): charges **3,551** and net profit **37,919** as intraday versus charges **17,786** and net **23,468** as delivery. The default overstates profit by 62%.
- The single-symbol engine defaults to flat 10 bps (5 slippage plus 5 fee per side) and reports `flat_bps`, while its `deploy_spec` says `zerodha` (`engine.py` lines 781 and 824). The two engines disagree by default.
- Unknown `charges_profile` names are accepted silently and reported as `custom` with Zerodha rates: typing `zero_cost` (the real name is `zero`) charged full costs.

**Fix:** infer segment and holding type from the strategy's holding period and timeframe; reject unknown profile names with the list of valid ones; use the same default in both engines; print the cost model in the result header. **Acceptance:** a daily swing strategy defaults to delivery charges, and an invalid profile raises an error.

### N-15 (High): the corporate-action pipeline exists but is not connected

`core/historical.py` now has `apply_corporate_actions` and a `corporate_actions` table. But `record_corporate_action` has no callers outside that file and the tests, so the table is always empty; `download()` still defaults to `adjustment_mode='raw'`; the backtest engine never passes a mode. Meanwhile `screener/engine.py` line 553 stamps `adjustment_basis: split_adjusted_ohlcv` and line 631 returns a note saying data are split-adjusted, regardless of the real mode. A split therefore still shows up as a crash, and the label says otherwise.

**Fix:** ingest actions automatically (NSE corporate-action feed or broker data), default equities to `split_adjusted`, and derive every label from the mode actually used. **Acceptance:** a 1:5 split fixture gives the same signals as a split-free series, and the label shows `raw` when raw data is used.

### N-16 (Medium): five tests fail on a clean checkout

The two logout tests and the zerodha checksum test patch `urllib` but the code uses `requests`, so they reach the network; the as-of universe test needs local universe CSV files; the SPA test fails because the built bundle is no longer committed (`has_spa_bundle()` is false until a build runs); and the credential-vault migration test also fails (I did not diagnose it). **Fix:** make tests hermetic (temp directories, network blocked, build step in CI).

## 6. Pages and displayed values

No random, mock or demo data was found in `src/`. Findings:

### N-17 (Medium): the Backtest results page recomputes statistics differently from the backend

`BacktestResultsView.tsx` recomputes wins, streaks and drawdown from the trade list. It counts a trade as a win when P&L is **at least zero** (a breakeven counts as a win); the backend counts wins as above zero. The per-symbol drawdown is a closed-trade, rupee drawdown, and its fallback percentage divides by **initial capital**, not peak equity. 'Monthly return %' is the **sum** of per-trade returns, not a compounded or equity-based return. Numbers on one page can therefore disagree with the headline metrics.

**Fix:** have the backend return all statistics (combined and per symbol, gross and net) and make the page display them only.

### N-18 (Medium): Technicals page

- The stochastic row is the fast stochastic (N-03).
- Field `ltp` is the last cached close, not a live price.
- Pivots are computed from the previous bar, so on intraday timeframes they are not daily pivots (the classic and Camarilla formulas themselves are correct).
- The ATR% row is counted as Neutral and dilutes the buy/sell tally; the Supertrend row puts a price level in the same 'value' column as oscillator readings.

### N-19 (Low): Options page

Black-Scholes is correct against textbook values (call 10.45, put 5.57, delta 0.6368, gamma 0.018762). Greeks are rounded to 2 decimals, so theta shows -0.02 (true -0.0176) and vega 0.38 (0.3752). For a 22,000/22,200 bull call spread, `max_profit` is 7,409 and `max_loss` -7,591 against the exact 7,500 / -7,500, and the breakeven is 22,101.21 instead of 22,100, because charges and slippage are included without being labelled. Show gross and net separately.

### N-20 (Low): static labels and fallbacks

Besides the adjustment label (N-15), the chart symbol falls back to the literal 'RELIANCE', and the results header date falls back to the current date.

### Not verified

Live Terminal, Deployments, Risk Limits, Dashboard, API Usage Counter, S/R Validation Lab and Scanner Alerts were not checked beyond a code search; they need a browser-driven pass against a seeded backend.

## 7. Writing one script each for an indicator, a screen and a strategy

**Today.** A screen is one `.py` file with a `BaseScreen` class (`id`, `params`, `evaluate`) in `screener/screens/`; a strategy is one file with `BacktestStrategy` (`prepare`, `signal_at`) in `backtest/strategies/`. Both hot-reload and can be saved through the upload endpoint. There is **no indicator plugin type**: `save_python_plugin` accepts only `screen` and `strategy`, so a new indicator must be written inline in the screen or strategy file, or added to `indicators/toolkit.py` (a core file). The same indicator cannot be shared between a screen and a strategy without editing core code.

**Traps in a single-file script today**

- `ParamSpec` silently clamps values to `min_val` and `max_val`; a user who enters 5 for a parameter with `min_val=10` gets 10 with no message.
- Warm-up is guessed from parameter names (N-08); name the parameter with 'period', 'window', 'lookback' or override `required_bars`.
- `prepare()` receives the entire series, so nothing stops a script from using future bars (for example a centered rolling window); there is no guard.
- `rolling_high/low` exclude the current bar (N-05); `stoch` is fast (N-03).
- Metric keys should be generated from parameters (N-09).

**Target design (for the agent)**

1. Add `kind='indicator'` to the plugin system: `indicators/custom/*.py` with a `BaseIndicator` (`id`, `params`, `warmup(params)`, `compute(candles, params) -> Dict[str, List[Optional[float]]]`), hot-reloaded and validated like screens.
2. Expose it as `toolkit.custom('my_indicator', **params)` so a screen or strategy in any file can call it, and list it in the UI.
3. Run automatic contract tests on every plugin at load time and show failures in the UI: (a) truncation invariance (value at bar i unchanged when later bars are removed), (b) warm-up invariance (values unchanged with history = declared warm-up), (c) output length equals input length with leading None only, (d) no parameter is silently altered (warn on clamping).
4. Keep one-file authoring working: a single file may define an indicator, a screen and a strategy that call each other.

**Acceptance:** a user pastes one file containing a custom indicator, a screen using it and a strategy using it; all three appear in the UI, pass the contract tests, and `scan` and `run` produce results that match an independent calculation.

## 8. Fix list for the coding agent, in priority order

| Priority | IDs | Why | Acceptance test |
| --- | --- | --- | --- |
| 1 | N-12 | Wrong strategy silently runs | 45-bar run returns 0 trades plus warning |
| 2 | N-14 | Profit overstated by default | Swing strategy defaults to delivery; bad profile name raises |
| 3 | N-13 | Stops skipped on entry bar | Entry-day breach exits at stop |
| 4 | N-15 | Splits corrupt results; labels false | Split fixture invariance; label shows true mode |
| 5 | N-03, N-05 | Wrong stochastic, ambiguous rolling high | Equals TA-Lib STOCH; `include_current` tested |
| 6 | N-06 | Halted symbols shown as live | Stale symbol excluded and listed |
| 7 | N-07, N-08, N-09, N-11 | Warm-up and key correctness for custom screens | Generic warm-up invariance test passes |
| 8 | N-01, N-02 | Install fails; backend differences | Clean install passes verify; backend parity test |
| 9 | N-17, N-18, N-19, N-20 | Page numbers consistent | Pages show backend-computed values only |
| 10 | N-16 and the indicator plugin (section 7) | Hermetic tests; single-file authoring | CI green offline; plugin acceptance above |

The probe scripts in the `audit_probes` folder reproduce each finding; turn each into a pytest test before fixing, and keep it as the regression test.
