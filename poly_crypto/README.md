# sim_poly_crypto — Crypto Options Paper Bot

Paper-mode Polymarket trading bot comparing Deribit option-implied probabilities (smile + total-variance term structure interpolation) against live Polymarket CLOB orderbooks on 6h–14d BTC, ETH, and SOL markets.

- **Strict Paper Mode**: `$2,000` virtual deposit (`data/sim_crypto.db`, WAL-SQLite). Sends zero real orders.
- **Public APIs only**: Deribit Public REST API + Binance Spot cross-check + Polymarket Gamma/CLOB APIs (no LLM).
- **Two-circuit Resolver**: CLOB `/markets/{condition_id}` + Gamma `closed=true`.
- **Unit Tests**: `pytest -v`
