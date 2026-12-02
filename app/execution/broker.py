import logging
import uuid
from typing import Optional
import ccxt.async_support as ccxt
from app.config import get_settings
from app.execution.exits import apply_slippage

logger = logging.getLogger("futures-broker")


class OrderRejected(Exception):
    """The entry was not opened (or was opened and immediately flattened). Nothing is left on the exchange."""


class FuturesBrokerExecutor:
    def __init__(self) -> None:
        settings = get_settings()
        self.settings = settings
        self.mode = settings.trading_mode
        self.market_type = settings.market_type
        self.exchange_id = settings.exchange_id
        self.exchange = None

        if self.mode in ("testnet", "live"):
            exchange_cls = getattr(ccxt, self.exchange_id)
            self.exchange = exchange_cls(
                {
                    "apiKey": settings.exchange_api_key,
                    "secret": settings.exchange_api_secret,
                    "enableRateLimit": True,
                    "options": {"defaultType": self.market_type},
                }
            )
            if self.mode == "testnet":
                self.exchange.set_sandbox_mode(True)

    async def close(self) -> None:
        if self.exchange:
            await self.exchange.close()

    async def open_futures_position(
        self,
        *,
        symbol: str,
        side: str,
        amount: float,
        price: float,
        leverage: int,
        margin_mode: str,
        stop_loss: Optional[float],
        take_profit: Optional[float],
    ) -> dict:
        entry_side = "buy" if side == "LONG" else "sell"
        exit_side = "sell" if side == "LONG" else "buy"

        if self.mode == "paper":
            # A market order never fills at the last traded price: model the spread/slippage.
            fill = apply_slippage(price, entry_side, self.settings.entry_slippage_pct)
            return {
                "status": "filled_paper",
                "exchange_order_id": f"paper-fut-{uuid.uuid4().hex[:10]}",
                "price": fill,
                "amount": amount,
                "raw": {
                    "simulated": True,
                    "market_type": "future",
                    "symbol": symbol,
                    "side": side,
                    "reference_price": price,
                    "slippage_pct": self.settings.entry_slippage_pct,
                    "leverage": leverage,
                    "margin_mode": margin_mode,
                    "stop_loss": stop_loss,
                    "take_profit": take_profit,
                },
            }

        assert self.exchange is not None
        await self.exchange.load_markets()
        market = self.exchange.market(symbol)

        if not stop_loss:
            raise OrderRejected(f"{symbol}: refusing to open a leveraged position without a stop-loss")

        prec_amount = float(self.exchange.amount_to_precision(symbol, amount))
        min_amount = float(((market.get("limits") or {}).get("amount") or {}).get("min") or 0.0)
        min_cost = float(((market.get("limits") or {}).get("cost") or {}).get("min") or 0.0)
        if prec_amount <= 0 or prec_amount < min_amount or prec_amount * price < min_cost:
            raise OrderRejected(f"{symbol}: size {prec_amount} is below the exchange minimum")

        try:
            await self.exchange.set_margin_mode(margin_mode, symbol)
        except Exception as exc:  # exchanges raise when the mode is already set
            logger.debug("Margin mode note for %s: %s", symbol, exc)

        # Sizing assumed this leverage; trading with whatever the account had before is not acceptable.
        try:
            await self.exchange.set_leverage(leverage, symbol)
        except Exception as exc:
            raise OrderRejected(f"{symbol}: could not set leverage {leverage}x ({exc})") from exc

        order = await self.exchange.create_market_order(symbol, entry_side, prec_amount)
        filled_price = float(order.get("average") or order.get("price") or price)
        filled_amount = float(order.get("filled") or prec_amount)

        # The protective stop is mandatory. If it cannot be placed, flatten immediately.
        try:
            sl_px = float(self.exchange.price_to_precision(symbol, stop_loss))
            sl_order = await self.exchange.create_order(
                symbol, "STOP_MARKET", exit_side, filled_amount, params={"stopPrice": sl_px, "reduceOnly": True}
            )
        except Exception as exc:
            logger.critical("SL placement FAILED on %s (%s) — closing the position at market", symbol, exc)
            await self.close_position_market(symbol, side, filled_amount)
            raise OrderRejected(f"{symbol}: stop-loss rejected, position flattened ({exc})") from exc

        tp_order = None
        if take_profit:
            try:
                tp_px = float(self.exchange.price_to_precision(symbol, take_profit))
                tp_order = await self.exchange.create_order(
                    symbol, "TAKE_PROFIT_MARKET", exit_side, filled_amount, params={"stopPrice": tp_px, "reduceOnly": True}
                )
            except Exception as exc:  # non-fatal: the stop still protects the position
                logger.error("Failed placing TP order on %s: %s", symbol, exc)

        return {
            "status": order.get("status", "submitted"),
            "exchange_order_id": str(order.get("id", "")),
            "price": filled_price,
            "amount": filled_amount,
            "raw": {"entry_order": order, "sl_order": sl_order, "tp_order": tp_order},
        }

    async def close_position_market(self, symbol: str, side: str, amount: float) -> Optional[dict]:
        """Flattens a position with a reduce-only market order and cancels its resting SL/TP orders."""
        if self.mode == "paper" or not self.exchange:
            return None
        exit_side = "sell" if side == "LONG" else "buy"
        prec_amount = float(self.exchange.amount_to_precision(symbol, amount))
        order = await self.exchange.create_market_order(symbol, exit_side, prec_amount, params={"reduceOnly": True})
        try:
            await self.exchange.cancel_all_orders(symbol)
        except Exception as exc:
            logger.warning("Could not cancel resting orders on %s: %s", symbol, exc)
        return order

    async def update_exchange_stop_loss(self, symbol: str, side: str, amount: float, new_sl: float) -> bool:
        """
        Moves the protective stop on testnet/live. The NEW stop is placed first and the old one
        cancelled only afterwards, so the position is never left without a stop in between.
        """
        if self.mode == "paper" or not self.exchange:
            return True
        exit_side = "sell" if side == "LONG" else "buy"
        try:
            open_orders = await self.exchange.fetch_open_orders(symbol)
            old_stops = [
                o for o in open_orders
                if "STOP" in str(o.get("type", "")).upper() and "PROFIT" not in str(o.get("type", "")).upper()
            ]
            sl_px = float(self.exchange.price_to_precision(symbol, new_sl))
            prec_amount = float(self.exchange.amount_to_precision(symbol, amount))
            await self.exchange.create_order(
                symbol, "STOP_MARKET", exit_side, prec_amount, params={"stopPrice": sl_px, "reduceOnly": True}
            )
        except Exception as exc:
            logger.warning("Could not move exchange SL for %s (old stop kept): %s", symbol, exc)
            return False
        for o in old_stops:
            try:
                await self.exchange.cancel_order(o["id"], symbol)
            except Exception as exc:
                logger.warning("Old stop %s on %s was not cancelled: %s", o.get("id"), symbol, exc)
        return True

    async def fetch_last_exit_fill(self, symbol: str, side: str, since_ms: Optional[int] = None) -> Optional[float]:
        """Volume-weighted price of the fills that closed a position (the real exit, not the current ticker)."""
        if self.mode == "paper" or not self.exchange:
            return None
        exit_side = "sell" if side == "LONG" else "buy"
        try:
            trades = await self.exchange.fetch_my_trades(symbol, since=since_ms, limit=50)
            fills = [t for t in trades if t.get("side") == exit_side and t.get("amount")]
            if not fills:
                return None
            last_order = fills[-1].get("order")
            fills = [t for t in fills if t.get("order") == last_order]
            qty = sum(float(t["amount"]) for t in fills)
            return sum(float(t["price"]) * float(t["amount"]) for t in fills) / qty if qty > 0 else None
        except Exception as exc:
            logger.warning("Could not fetch exit fills for %s: %s", symbol, exc)
            return None

    async def fetch_active_exchange_symbols(self) -> Optional[set[str]]:
        if self.mode == "paper" or not self.exchange:
            return None
        try:
            positions = await self.exchange.fetch_positions()
            active = set()
            for p in positions:
                contracts = abs(float(p.get("contracts") or 0.0))
                if contracts > 0 and p.get("symbol"):
                    active.add(p["symbol"])
            return active
        except Exception as exc:
            logger.warning("Could not sync exchange positions: %s", exc)
            return None
