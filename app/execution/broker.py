import logging
import uuid
from typing import Optional
import ccxt.async_support as ccxt
from app.config import get_settings

logger = logging.getLogger("futures-broker")


class FuturesBrokerExecutor:
    def __init__(self) -> None:
        settings = get_settings()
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
            return {
                "status": "filled_paper",
                "exchange_order_id": f"paper-fut-{uuid.uuid4().hex[:10]}",
                "price": price,
                "amount": amount,
                "raw": {
                    "simulated": True,
                    "market_type": "future",
                    "symbol": symbol,
                    "side": side,
                    "leverage": leverage,
                    "margin_mode": margin_mode,
                    "stop_loss": stop_loss,
                    "take_profit": take_profit,
                },
            }

        assert self.exchange is not None
        await self.exchange.load_markets()

        try:
            await self.exchange.set_margin_mode(margin_mode, symbol)
        except Exception as exc:
            logger.debug("Margin mode note for %s: %s", symbol, exc)

        try:
            await self.exchange.set_leverage(leverage, symbol)
        except Exception as exc:
            logger.warning("Failed to set leverage %sx for %s: %s", leverage, symbol, exc)

        prec_amount = float(self.exchange.amount_to_precision(symbol, amount))
        order = await self.exchange.create_market_order(symbol, entry_side, prec_amount)
        filled_price = float(order.get("average") or order.get("price") or price)
        filled_amount = float(order.get("filled") or prec_amount)

        sl_order = None
        tp_order = None

        if stop_loss:
            try:
                sl_px = float(self.exchange.price_to_precision(symbol, stop_loss))
                sl_order = await self.exchange.create_order(
                    symbol,
                    "STOP_MARKET",
                    exit_side,
                    filled_amount,
                    params={"stopPrice": sl_px, "reduceOnly": True},
                )
            except Exception as exc:
                logger.error("Failed placing SL order on %s: %s", symbol, exc)

        if take_profit:
            try:
                tp_px = float(self.exchange.price_to_precision(symbol, take_profit))
                tp_order = await self.exchange.create_order(
                    symbol,
                    "TAKE_PROFIT_MARKET",
                    exit_side,
                    filled_amount,
                    params={"stopPrice": tp_px, "reduceOnly": True},
                )
            except Exception as exc:
                logger.error("Failed placing TP order on %s: %s", symbol, exc)

        return {
            "status": order.get("status", "submitted"),
            "exchange_order_id": str(order.get("id", "")),
            "price": filled_price,
            "amount": filled_amount,
            "raw": {
                "entry_order": order,
                "sl_order": sl_order,
                "tp_order": tp_order,
            },
        }

    async def update_exchange_stop_loss(self, symbol: str, side: str, amount: float, new_sl: float) -> bool:
        """Replaces STOP_MARKET reduceOnly order on testnet/live when breakeven or trailing moves SL."""
        if self.mode == "paper" or not self.exchange:
            return True
        exit_side = "sell" if side == "LONG" else "buy"
        try:
            open_orders = await self.exchange.fetch_open_orders(symbol)
            for o in open_orders:
                if "STOP" in str(o.get("type", "")).upper() and "PROFIT" not in str(o.get("type", "")).upper():
                    await self.exchange.cancel_order(o["id"], symbol)
            sl_px = float(self.exchange.price_to_precision(symbol, new_sl))
            prec_amount = float(self.exchange.amount_to_precision(symbol, amount))
            await self.exchange.create_order(
                symbol,
                "STOP_MARKET",
                exit_side,
                prec_amount,
                params={"stopPrice": sl_px, "reduceOnly": True},
            )
            return True
        except Exception as exc:
            logger.warning("Could not update exchange SL for %s: %s", symbol, exc)
            return False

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
