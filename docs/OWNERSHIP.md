# Module ownership

Superseded on 2026-12-13 by the owner's charter: [ARCHITECTURE-4-MODULES.md](ARCHITECTURE-4-MODULES.md).

Summary: Unified System = infrastructure (connectivity, databases, auxiliary services,
installation, testing); Grid (`bybit-cluster-grid`) = market data (history and live),
storage, data API, distribution of compute tasks between PCs and fault tolerance; Math =
all computations including strategy tests; Terminan = user terminal (visualisation,
charts, control, system information).

The 2026-12-05 text of this file (strategy backtests in Grid `grid/backtest/`, Terminan
read-only) is kept in Git history of `main`; backtests now move to Math (`math_backtest`)
and Terminan gains control actions through the providers' APIs.
