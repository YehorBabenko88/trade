# Retirement of the donor repositories strattester and meta_analyse (2026-12-22)

Both repositories were absorbed into the module repositories with full Git history and then dissolved
into the module code. This folder keeps what is not in Git (issues, pull requests, comments) and the
evidence that nothing else is lost, so the repositories themselves can be deleted.

## Code and history

| Donor | main at retirement | Every branch head (count) is an ancestor of |
|---|---|---|
| YehorBabenko88/strattester | `cb2a742922091ddb234a377c1882abbfe68b32f6` | bybit-cluster-grid `claude/archive-grid-branches-20261218` (`e01e3727`), 235 of 235 |
| YehorBabenko88/meta_analyse | `7e23f7a460e703e2c18918f44113d28579d9a565` | Terminan `claude/archive-terminan-branches-20261218` (`09849095`), 97 of 97 |

`branch-heads.txt` in each subfolder lists every branch name and SHA as they were on 2026-12-22.
Neither repository had tags or releases. Checked with `git merge-base --is-ancestor <head> <archive>`.

## Where the functionality lives now

strattester (absorbed into Grid in `a7309bc7`, dissolved in Grid `7b5b60f1`):
- engine, research, strategies, persistence, job worker → Math `python/math_backtest/` (relocated from
  Grid `grid/backtest` with per-file provenance in Math `docs/backtest-relocation-20261213/provenance.json`;
  134 test files under Math `tests/backtest/`);
- Bybit market data (mark/index/premium price, open interest, funding, long/short ratio) → Grid
  `grid/derivatives_backfill.py`, `grid/bybit.py`, Grid's PostgreSQL history (replaces the private SQLite/sharded store);
- Windows service, installer, updater, Telegram, Tailscale, ops scripts → dropped in favour of Grid's own
  (`installer/`, `grid/telegram_bot.py`, `grid/tailscale_provisioning.py`, `grid/deployment_agent.py`) and UNI lifecycle.

meta_analyse (absorbed into Terminan under `meta/`, dissolved in Terminan `889a0c8`):
- MetaScalp desktop companion → Terminan `terminan/companion/` (46 test files in `tests/companion`, CI job `companion.yml`);
- Bybit client, raw trade and order-book streams → Grid `/market/v1` and `/market/v1/live` (`grid_market`, `grid_live`);
- PostgreSQL storage, Bybit archive downloader, history backfill → Grid (`grid/archive_download.py`, Grid history);
- order-flow / wall / crossing / profile computations → Math (`orderflow_metrics`, `market_math_wall_tracker`,
  `market_math_crossing`, `market_profile_math`); the paper engine parity oracle is pinned to Terminan `9d0fb5c7`.

No workflow in any of the four mains checks out either repository. References that remain are historical
evidence (UNI `acceptance/20261106/*`, Math `docs/donor-research-20261213/alpha-provenance.json`); links in them
to pull requests and Actions artifacts of these repositories stop resolving once the repositories are deleted.

## Exports (GitHub REST, 2026-12-22)

| File | strattester | meta_analyse |
|---|---|---|
| issues-and-prs.json (issues and pull requests, all states) | 124 | 86 |
| issue-comments.json | 86 | 171 |
| review-comments.json | 0 | 0 |
| releases.json | 0 | 0 |
