# Quant + AI Futures Trading Agent v3 (Oracle 4 GB RAM Ready)

Production-grade **USDT-M Perpetual Futures** trading engine combining a deterministic multi-timeframe quantitative strategy, BTC regime filter, funding crowd filter, AI Veto Risk Officer, dynamic ATR SL/TP with auto breakeven trailing, fixed-fractional risk sizing, and a live compounding virtual wallet.

## Core v3 Architecture Upgrades
1. **Multi-Timeframe Quant Engine (`1h` + `4h` HTF):** Eliminates noisy 15m overtrading & RSI knife-catching. Only trades trend-aligned **Donchian(20) Breakouts** and **EMA20 Trend Pullbacks** when **ADX >= 20**.
2. **BTC Market Regime Filter:** Evaluates BTC on `4h` + `1h` every cycle. Blocks altcoin LONGs during BTC downtrends/dumps and blocks altcoin SHORTs during BTC uptrends/pumps.
3. **AI Role Upgraded to Chief Risk Officer (Veto Filter):** Instead of asking an LLM to guess price direction, the Quant Engine proposes a concrete trade and the AI audits breaking news, exploits, macro risk, and funding crowding to output `APPROVE` or `VETO` (+ dynamic `risk_multiplier` 0.5–1.0).
4. **Dynamic ATR Stop-Loss / Take-Profit & Fixed-Fractional Risk Sizing:** Every coin gets volatility-adjusted SL (`1.5 * ATR`) and TP (`3.0 * ATR`, min 1:2 R:R). Position size is computed dynamically from SL distance so every trade risks a fixed **1.5% of live compounding equity**.
5. **Auto Breakeven & ATR Trailing Stop:** Once a trade hits `+1.0R`, SL automatically moves to Breakeven (+fee buffer) and trails price using `1.2 * ATR` (updates live exchange SL orders in testnet/live mode too).
6. **Correlation Guard & Funding Filter:** Max 2 positions in the same direction (prevents 3 correlated altcoin longs blowing up together) + skips crowded funding setups before wasting LLM tokens.
7. **Live Compounding Virtual Wallet & Analytics:** Includes realistic taker fees in paper PnL, tracks live equity (`GET /wallet`), and computes Win Rate, Profit Factor, Expectancy, and Avg R-Multiple (`GET /analytics`).

## Quick Upgrade / Start

```bash
unzip -o ai-trading-agent-v3.zip
cd ai-trading-agent-v3

cp .env.example .env
nano .env   # Add GEMINI_API_KEY & TELEGRAM_BOT_TOKEN

docker compose up -d --build
docker compose logs -f agent-worker
```

## API Endpoints (`http://<SERVER_IP>:8000/docs`)
- `GET /wallet` — Live compounding virtual equity, ROI, fees paid, free margin
- `GET /analytics` — Win rate, Profit Factor, Expectancy, Avg R-multiple, per-setup breakdown
- `GET /regime` — Current BTC 4h/1h Market Regime status
- `GET /scanner` — All-coins USDT Futures scanner summary
- `GET /positions` — Open & closed Futures positions (with trailing status & R-multiple)
- `POST /backtest` — v3 Quant strategy backtester (HTF + ADX + ATR + Breakeven Trailing)
