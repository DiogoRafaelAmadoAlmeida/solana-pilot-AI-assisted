from __future__ import annotations

import asyncio
import math
import time
from decimal import Decimal, InvalidOperation
from typing import Any

from .integrations import SOL_MINT, Discovery, ExecutionUncertain, Jupiter, SolanaData
from .ollama import OllamaAdvisor
from .security import WalletState
from .store import Store
from .strategy import (
    STRATEGY_PRESETS,
    exit_reason,
    paper_entry_basis,
    paper_liquidation_value,
    score_candidate,
)


LAMPORTS = 1_000_000_000


class TradingEngine:
    def __init__(self, store: Store, data: SolanaData, discovery: Discovery,
                 jupiter: Jupiter, wallet: WalletState, http: Any | None = None) -> None:
        self.store = store
        self.data = data
        self.discovery = discovery
        self.jupiter = jupiter
        self.wallet = wallet
        self.ollama = OllamaAdvisor(http) if http is not None else None
        self._last_exit_advice_at = 0.0
        self.active = False
        self.last_scan_at = 0.0
        self.sol_price_usd = 0.0
        self.markets: list[dict[str, Any]] = []
        self._trade_lock = asyncio.Lock()
        self._stopping = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._last_candle_warning_at = 0.0

    @staticmethod
    def _market_context(token: dict[str, Any], signal: dict[str, Any] | None = None) -> dict[str, Any]:
        """Keep a compact, credential-free snapshot of the data used by the signal."""
        numeric_fields = (
            "price_usd", "liquidity_usd", "volume_5m_usd", "volume_1h_usd",
            "buys_5m", "sells_5m", "buys_1h", "sells_1h", "change_5m_pct",
            "change_1h_pct", "change_15m_pct", "pair_created_at",
        )
        context: dict[str, Any] = {}
        for key in numeric_fields:
            try:
                value = float(token[key])
                if math.isfinite(value):
                    context[key] = value
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        for key in ("mint", "symbol", "dex", "quote_symbol", "pair_address"):
            if token.get(key) is not None:
                context[key] = str(token[key])[:80]
        selected_signal = signal or token.get("signal") or {}
        reasons = selected_signal.get("reasons") or []
        context["signal"] = {
            "score": int(selected_signal.get("score") or 0),
            "eligible": bool(selected_signal.get("eligible")),
            "reasons": [str(reason)[:80] for reason in reasons[:8]],
            "age_seconds": int(selected_signal.get("age_seconds") or 0),
        }
        features = token.get("candle_features")
        if isinstance(features, dict):
            candle_snapshot: dict[str, Any] = {}
            for key, value in features.items():
                if isinstance(value, bool):
                    candle_snapshot[key] = value
                elif isinstance(value, (int, float)) and math.isfinite(float(value)):
                    candle_snapshot[key] = value
            if candle_snapshot:
                context["candle_features"] = candle_snapshot
        return context

    def public_config(self) -> dict[str, Any]:
        config = self.store.settings()
        config.pop("trade_size_sol", None)
        config.pop("max_daily_loss_sol", None)
        config.pop("live_budget_defaults_version", None)
        config.pop("paper_start_balance_sol", None)
        config.pop("paper_balance_sol", None)
        config.pop("paper_start_balance_usd", None)
        config.pop("paper_session_pnl_baseline_usd", None)
        config.pop("paper_session_pnl_baseline_day", None)
        config.pop("paper_performance_reset_at", None)
        return config

    def set_mode(self, mode: str) -> None:
        if mode not in {"paper", "live"}:
            raise ValueError("Mode must be paper or live.")
        if mode == "live" and not self.wallet.unlocked:
            raise ValueError("Unlock your wallet before switching to live trading.")
        self.store.set_settings({"mode": mode})
        self.store.event("info", f"Trading mode set to {mode}.")

    async def set_strategy_preset(self, preset: str) -> None:
        if preset not in STRATEGY_PRESETS:
            raise ValueError("Conservative Momentum is the only supported strategy.")
        async with self._trade_lock:
            if self.active:
                raise ValueError("Pause the engine before changing strategy presets.")
            if self.store.positions():
                raise ValueError("Close all open positions before changing strategy presets.")
            updates = dict(STRATEGY_PRESETS[preset])
            updates["strategy_preset"] = preset
            self.store.set_settings(updates)
            self.store.event("info", "Conservative Momentum settings applied.")

    def start(self) -> None:
        mode = self.store.settings()["mode"]
        if mode == "live" and not self.wallet.unlocked:
            raise ValueError("Unlock your wallet before starting live trading.")
        self.active = True
        self._stopping.clear()
        self.store.event("success", f"Bot started in {mode} mode.")

    def stop(self) -> None:
        self.active = False
        self.store.event("info", "Bot paused. Open positions remain monitored for exits.")

    async def reset_paper_balance(self) -> float:
        """Restore the paper bankroll without touching positions or trade history."""
        async with self._trade_lock:
            config = self.store.settings()
            if config["mode"] != "paper":
                raise ValueError("Switch to Paper mode before resetting the paper balance.")
            if self.active:
                raise ValueError("Pause the engine before resetting the paper balance.")
            if any(position.get("mode") == "paper" for position in self.store.positions()):
                raise ValueError("Close all paper positions before resetting the balance.")
            balance = float(config.get("paper_start_balance_usd") or 15.0)
            daily_realized = self.store.daily_realized("paper")
            reset_at = time.time()
            self.store.set_settings({
                "paper_balance_usd": balance,
                "paper_session_pnl_baseline_usd": daily_realized,
                "paper_session_pnl_baseline_day": int(reset_at // 86400),
                "paper_performance_reset_at": reset_at,
            })
            self.store.event(
                "info",
                f"Paper balance reset to ${balance:.2f}; Session P&L and performance stats reset; trade history retained.",
            )
            return balance

    async def launch(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="solana-pilot-engine")

    async def shutdown(self) -> None:
        self.active = False
        self._stopping.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.wallet.keypair = None
        self.wallet.pubkey = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.store.set_settings({"last_error": str(exc)[:250]})
                self.store.event("error", f"Engine cycle failed: {exc}")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=12)
            except asyncio.TimeoutError:
                pass

    async def scan(self, force: bool = True) -> list[dict[str, Any]]:
        self.markets = await self.discovery.scan(force=force)
        self.last_scan_at = time.time()
        config = self.store.settings()
        for token in self.markets:
            token["signal"] = score_candidate(token, config, self.last_scan_at)
        self.store.set_settings({"last_scan": self.last_scan_at, "last_error": None})
        return self.markets

    async def tick(self) -> None:
        now = time.time()
        if not self.markets or now - self.last_scan_at >= 40:
            try:
                await self.scan(force=True)
            except Exception as exc:
                self.store.event("warning", f"Token scan unavailable: {exc}")
        await self._refresh_open_positions()
        config = self.store.settings()
        mode = config["mode"]
        sol_price = 0.0
        if mode == "live":
            try:
                sol_price = await self.discovery.sol_price_usd()
                self.sol_price_usd = sol_price
            except Exception:
                pass
        if not self.active or not self.markets:
            return
        loss_limit = float(config["max_daily_loss_usd"] if mode == "paper" else config["max_daily_loss_live_usd"])
        if self.store.daily_realized(mode, sol_price) <= -abs(loss_limit):
            self.active = False
            self.store.event("warning", "Daily loss limit reached. New entries have been paused.")
            return
        positions = [position for position in self.store.positions() if position["mode"] == mode]
        position_limit = int(config["max_live_positions"] if mode == "live" else config["max_positions"])
        if len(positions) >= position_limit:
            return
        existing = {position["mint"] for position in positions}
        daily_entries = {trade["mint"] for trade in self.store.trades(100)
                         if trade["mode"] == mode and trade["side"] == "BUY"
                         and now - float(trade["created_at"]) < 3600}
        ranked = []
        for token in self.markets:
            signal = score_candidate(token, config, now)
            token["signal"] = signal
            if signal["eligible"] and token["mint"] not in existing and token["mint"] not in daily_entries:
                if mode != "live" or not token.get("authority_check_unavailable"):
                    ranked.append(token)
        ranked.sort(key=lambda token: token["signal"]["score"], reverse=True)
        if config.get("ollama_enabled") and ranked:
            try:
                if self.ollama is None:
                    raise RuntimeError("Ollama client is unavailable.")
                advice = await self.ollama.decide(
                    config, "entry", [
                        {"id": str(index), "market": self._market_context(token, token["signal"])}
                        for index, token in enumerate(ranked)
                    ],
                )
                ranked = [token for index, token in enumerate(ranked)
                          if advice[str(index)]["action"] == "buy"
                          and advice[str(index)]["confidence"] >= float(config.get("ollama_min_confidence", 0.65))]
                if ranked:
                    self.store.event("info", f"Ollama approved {len(ranked)} qualified entry candidate(s).")
                else:
                    self.store.event("info", "Ollama skipped all qualified entry candidates.")
            except Exception as exc:
                self.store.event("warning", f"Ollama entry filter unavailable; no automatic entry this scan: {exc}")
                return
        for token in ranked[:max(0, position_limit - len(positions))]:
            try:
                if mode == "paper":
                    await self.buy(token["mint"], size_usd=float(config["paper_trade_size_usd"]), automatic=True)
                else:
                    await self.buy(token["mint"], size_usd=float(config["live_trade_size_usd"]), automatic=True)
            except Exception as exc:
                self.store.event("warning", f"Entry skipped for {token['symbol']}: {exc}")

    async def _refresh_open_positions(self) -> None:
        positions = self.store.positions()
        candidate_rows = sorted(
            self.markets,
            key=lambda market: int((market.get("signal") or {}).get("score") or 0),
            reverse=True,
        )[:6]
        try:
            capture = await self.discovery.capture_candles(
                positions + candidate_rows, self.store, max_requests=1,
            )
            if capture["errors"] and time.time() - self._last_candle_warning_at >= 300:
                self.store.event("warning", "Candle history capture is temporarily unavailable; trading continues without it.")
                self._last_candle_warning_at = time.time()
        except Exception:
            if time.time() - self._last_candle_warning_at >= 300:
                self.store.event("warning", "Candle history capture failed; trading continues without it.")
                self._last_candle_warning_at = time.time()
        early_exit_candidates: list[tuple[dict[str, Any], float]] = []
        for position in positions:
            if position.get("last_candle_features"):
                self.store.save_position(position)
        if not positions:
            return
        prices = await self.discovery.prices([position["mint"] for position in positions])
        config = self.store.settings()
        for position in positions:
            price = prices.get(position["mint"])
            if not price:
                continue
            position["current_price_usd"] = price
            position["updated_at"] = time.time()
            position["last_mark_context"] = {
                "price_usd": price,
                "observed_at": position["updated_at"],
                "source": "DexScreener deepest available pool",
            }
            self.store.save_position(position)
            reason = exit_reason(position, config, price)
            if reason:
                try:
                    await self.sell(position["mint"], reason=reason)
                except Exception as exc:
                    self.store.event("warning", f"Exit for {position['symbol']} is waiting: {exc}")
            elif (config.get("ollama_enabled") and position["mode"] == config.get("mode")
                  and time.time() - self._last_exit_advice_at >= 60):
                early_exit_candidates.append((position, price))
        if early_exit_candidates and self.ollama:
            self._last_exit_advice_at = time.time()
            try:
                items = []
                for index, (position, price) in enumerate(early_exit_candidates):
                    entry = float(position.get("entry_price_usd") or 0)
                    market = next((row for row in self.markets if row.get("mint") == position["mint"]), {})
                    items.append({
                        "id": str(index), "market": self._market_context(market) if market else {},
                        "position": {"symbol": str(position.get("symbol") or "")[:24],
                                     "return_pct": (price / entry - 1) * 100 if entry else 0,
                                     "held_minutes": max(0, (time.time() - float(position.get("opened_at") or time.time())) / 60),
                                     "take_profit_pct": float(config["take_profit_pct"]),
                                     "stop_loss_pct": float(config["stop_loss_pct"]),
                                     "max_hold_minutes": int(config["max_hold_minutes"])},
                    })
                advice = await self.ollama.decide(config, "exit", items)
                for index, (position, _price) in enumerate(early_exit_candidates):
                    decision = advice[str(index)]
                    if decision["action"] == "sell" and decision["confidence"] >= float(config.get("ollama_min_confidence", 0.65)):
                        try:
                            await self.sell(position["mint"], reason="Ollama momentum exit")
                        except Exception as exc:
                            self.store.event("warning", f"Ollama early exit for {position['symbol']} is waiting: {exc}")
            except Exception as exc:
                self.store.event("warning", f"Ollama early-exit advice unavailable; hard risk exits remain active: {exc}")

    async def buy(self, mint: str, *, size_usd: float | None = None,
                  automatic: bool = False) -> dict[str, Any]:
        async with self._trade_lock:
            config = self.store.settings()
            mode = config["mode"]
            if self.store.has_uncertain_buy(mint, mode):
                raise ValueError("A recent trade has an uncertain execution status. Check its transaction before retrying.")
            token = next((row for row in self.markets if row["mint"] == mint), None)
            if not token:
                raise ValueError("That token is not in the latest scan. Refresh the scan first.")
            if token.get("freeze_authority"):
                raise ValueError("This token has an active freeze authority.")
            if mode == "live" and token.get("authority_check_unavailable"):
                raise ValueError("Could not verify token mint authorities over RPC.")
            open_positions = [position for position in self.store.positions() if position["mode"] == mode]
            if any(position["mint"] == mint for position in open_positions):
                raise ValueError("You already hold this token.")
            position_limit = int(config["max_live_positions"] if mode == "live" else config["max_positions"])
            if len(open_positions) >= position_limit:
                raise ValueError("Maximum open positions reached.")
            if mode == "paper":
                size = float(size_usd if size_usd is not None else config["paper_trade_size_usd"])
                if not 0.25 <= size <= 15.0:
                    raise ValueError("Paper order size must be between $0.25 and $15 USD.")
                balance = float(config["paper_balance_usd"])
                if size > balance:
                    raise ValueError("Paper balance is too low for this order.")
                loss_limit = abs(float(config["max_daily_loss_usd"]))
                if self.store.daily_realized(mode) <= -loss_limit:
                    raise ValueError("Paper daily loss limit is reached.")
                self.store.set_settings({"paper_balance_usd": balance - size})
                mark_price = float(token["price_usd"])
                liquidity = float(token.get("liquidity_usd") or 0)
                entry_basis = paper_entry_basis(mark_price, size, liquidity)
                position = {
                    "mint": mint, "symbol": token["symbol"], "name": token["name"], "mode": mode,
                    "amount_atomic": None, "amount_tokens": None, "decimals": None,
                    "entry_price_usd": entry_basis, "entry_mark_price_usd": mark_price,
                    "entry_price_basis_source": "modeled buy fee and pool impact",
                    "current_price_usd": mark_price, "liquidity_usd": liquidity,
                    "invested_usd": size, "opened_at": time.time(), "signature": None,
                    "pair_address": token.get("pair_address"),
                    "entry_market_context": self._market_context(
                        token, score_candidate(token, config, time.time())
                    ),
                }
                self.store.save_position(position)
                self.store.add_trade(mode=mode, side="BUY", symbol=token["symbol"], mint=mint,
                                     amount_usd=size, price_usd=entry_basis, status="filled",
                                     note="paper fill; modeled 0.30% fee plus pool impact", quote_currency="USD",
                                     pair_address=position.get("pair_address"),
                                     market_context=position["entry_market_context"])
                self.store.event("success", f"Paper buy: {token['symbol']} for ${size:.2f}.")
                return {"ok": True, "mode": mode, "position": position}
            size_dollars = float(size_usd if size_usd is not None else config["live_trade_size_usd"])
            if not 1.0 <= size_dollars <= 2000.0:
                raise ValueError("Live order size must be between $1 and $2,000 USD.")
            if not self.wallet.keypair:
                raise ValueError("Unlock your wallet to place live trades.")
            sol_price = await self.discovery.sol_price_usd()
            if sol_price <= 0:
                raise RuntimeError("Could not get a current SOL/USD price; live order was not submitted.")
            size = size_dollars / sol_price
            if size > 1.0:
                raise ValueError("This USD size exceeds the 1 SOL per-entry limit at the current SOL price.")
            if self.store.daily_realized(mode, sol_price) <= -abs(float(config["max_daily_loss_live_usd"])):
                raise ValueError("Daily loss limit is reached.")
            budget_usd = float(config["live_wallet_budget_usd"])
            reserve_usd = float(config["live_fee_reserve_usd"])
            allocated_usd = sum(
                float(position.get("invested_usd") or (
                    float(position.get("invested_sol") or 0)
                    * float(position.get("entry_sol_price_usd") or sol_price)
                ))
                for position in open_positions
            )
            order_budget = max(0.0, budget_usd - reserve_usd - allocated_usd)
            if reserve_usd >= budget_usd or size_dollars > order_budget:
                raise ValueError(
                    f"Live budget allows ${order_budget:.2f} USD more in open positions; "
                    f"the ${reserve_usd:.2f} fee reserve is protected."
                )
            try:
                balance_sol = await self.data.sol_balance(str(self.wallet.keypair.pubkey()))
            except Exception as exc:
                raise RuntimeError(f"Could not verify the wallet's SOL balance; no order was submitted: {exc}") from exc
            available_usd = balance_sol * sol_price
            if available_usd < size_dollars + reserve_usd:
                raise ValueError(
                    f"Wallet has about ${available_usd:.2f} in SOL; this order needs ${size_dollars:.2f} "
                    f"and must leave ${reserve_usd:.2f} for fees and account setup."
                )
            try:
                result = await self.jupiter.swap(
                    self.wallet.keypair, SOL_MINT, mint, int(size * LAMPORTS),
                    verify_reverse_route=True,
                )
            except ExecutionUncertain as exc:
                self.store.add_trade(mode=mode, side="BUY", symbol=token["symbol"], mint=mint,
                                     amount_sol=size, amount_usd=size_dollars, price_usd=token["price_usd"],
                                     signature=exc.signature, status="uncertain",
                                     note="check signature before retrying", quote_currency="USD",
                                     sol_price_usd=sol_price, pair_address=token.get("pair_address"),
                                     market_context=self._market_context(
                                         token, score_candidate(token, config, time.time())
                                     ))
                self.store.event("warning", f"Execution response lost for {token['symbol']}; check the transaction before retrying.")
                raise
            order = result.get("_order") or {}
            input_atomic = _int(result.get("totalInputAmount") or result.get("inputAmountResult") or order.get("inAmount"))
            output_atomic = _int(result.get("totalOutputAmount") or result.get("outputAmountResult") or order.get("outAmount"))
            if input_atomic <= 0 or output_atomic <= 0:
                raise RuntimeError("Swap completed without usable token amounts; check the wallet before retrying.")
            try:
                decimals = await self.data.token_decimals(mint)
                if not 0 <= decimals <= 255:
                    raise ValueError("Invalid SPL token decimals")
            except Exception:
                decimals = None
            amount_sol = input_atomic / LAMPORTS
            invested_usd = amount_sol * sol_price
            mark_price = float(token["price_usd"])
            amount_tokens = output_atomic / (10 ** decimals) if decimals is not None else None
            fill_price = _effective_entry_price_usd(invested_usd, output_atomic, decimals)
            price = fill_price if fill_price is not None else mark_price
            position = {
                "mint": mint, "symbol": token["symbol"], "name": token["name"], "mode": mode,
                "amount_atomic": str(output_atomic), "amount_tokens": amount_tokens,
                "decimals": decimals, "entry_price_usd": price, "entry_mark_price_usd": mark_price,
                "entry_price_basis_source": "Jupiter executed amounts" if fill_price is not None else "market mark fallback",
                "current_price_usd": mark_price,
                "invested_sol": amount_sol, "invested_usd": invested_usd,
                "entry_sol_price_usd": sol_price, "opened_at": time.time(),
                "signature": result.get("signature"),
                "pair_address": token.get("pair_address"),
                "entry_market_context": self._market_context(
                    token, score_candidate(token, config, time.time())
                ),
            }
            if fill_price is None:
                self.store.event(
                    "warning",
                    f"Could not verify {token['symbol']} mint decimals after its fill; the market mark is used as a temporary entry basis.",
                )
            self.store.save_position(position)
            self.store.add_trade(mode=mode, side="BUY", symbol=token["symbol"], mint=mint,
                                 amount_sol=amount_sol, amount_usd=invested_usd, price_usd=price,
                                 signature=result.get("signature"), status="filled", note="Jupiter swap",
                                 quote_currency="USD", sol_price_usd=sol_price,
                                 pair_address=position.get("pair_address"),
                                 market_context=position["entry_market_context"])
            self.store.event("success", f"Live buy filled: {token['symbol']} for ${invested_usd:.2f} (~{amount_sol:.4f} SOL).")
            return {"ok": True, "mode": mode, "position": position, "signature": result.get("signature")}

    async def sell(self, mint: str, *, reason: str = "manual sell") -> dict[str, Any]:
        async with self._trade_lock:
            position = next((row for row in self.store.positions() if row["mint"] == mint), None)
            if not position:
                raise ValueError("No open position for that token.")
            price = float(position.get("current_price_usd") or position["entry_price_usd"])
            mode = position["mode"]
            if mode == "paper":
                proceeds = paper_liquidation_value(position, price)
                pnl = proceeds - float(position["invested_usd"])
                invested_usd = float(position.get("invested_usd") or 0)
                exit_fill_price_usd = (
                    float(position.get("entry_price_usd") or 0) * proceeds / invested_usd
                    if invested_usd > 0 else 0.0
                )
                config = self.store.settings()
                self.store.set_settings({"paper_balance_usd": float(config["paper_balance_usd"]) + proceeds})
                signature = None
            else:
                if not self.wallet.keypair:
                    raise ValueError("Unlock your wallet before selling this live position.")
                amount_atomic = _int(position.get("amount_atomic"))
                if amount_atomic <= 0:
                    raise ValueError("Token amount is missing; the bot will not submit a guessed sell size.")
                try:
                    current_sol_price = await self.discovery.sol_price_usd()
                except Exception:
                    current_sol_price = 0.0
                sol_price = current_sol_price
                if sol_price <= 0:
                    sol_price = float(position.get("entry_sol_price_usd") or 0)
                invested_sol = float(position.get("invested_sol") or 0)
                invested_usd = float(position.get("invested_usd") or (invested_sol * sol_price))
                minimum_output_atomic = None
                if reason == "take profit":
                    if current_sol_price <= 0:
                        raise RuntimeError("Cannot verify the USD take-profit target without a current SOL/USD quote; sale was not submitted.")
                    take_profit_pct = float(self.store.settings()["take_profit_pct"])
                    target_usd = invested_usd * (1 + take_profit_pct / 100)
                    minimum_output_atomic = math.ceil(target_usd / current_sol_price * LAMPORTS)
                result = await self.jupiter.swap(
                    self.wallet.keypair, mint, SOL_MINT, amount_atomic,
                    minimum_output_atomic=minimum_output_atomic,
                )
                order = result.get("_order") or {}
                received = _int(result.get("totalOutputAmount") or result.get("outputAmountResult") or order.get("outAmount"))
                proceeds = received / LAMPORTS
                proceeds_usd = proceeds * sol_price
                pnl_sol = proceeds - invested_sol
                pnl_usd = proceeds_usd - invested_usd
                token_amount = float(position.get("amount_tokens") or 0)
                exit_fill_price_usd = proceeds_usd / token_amount if token_amount > 0 else 0.0
                signature = result.get("signature")
            self.store.delete_position(mint)
            exit_context = {
                "price_usd": price,
                "observed_at": float(position.get("updated_at") or time.time()),
                "source": (position.get("last_mark_context") or {}).get(
                    "source", "last monitored market mark"
                ),
                "reason": reason,
                "fill_price_usd": exit_fill_price_usd,
                "proceeds_usd": proceeds if mode == "paper" else proceeds_usd,
                "candle_features": position.get("last_candle_features"),
            }
            round_trip_context = {
                "entry": position.get("entry_market_context") or {},
                "exit": exit_context,
            }
            if mode == "paper":
                self.store.add_trade(mode=mode, side="SELL", symbol=position["symbol"], mint=mint,
                                     amount_usd=proceeds, price_usd=price, pnl_usd=pnl,
                                     status="filled", note=reason, quote_currency="USD",
                                     pair_address=position.get("pair_address"),
                                     market_context=round_trip_context)
                self.store.event("success", f"Paper sell filled: {position['symbol']} ({reason}, {pnl:+.2f} USD).")
                return {"ok": True, "proceeds_usd": proceeds, "pnl_usd": pnl, "signature": signature}
            self.store.add_trade(mode=mode, side="SELL", symbol=position["symbol"], mint=mint,
                                 amount_sol=proceeds, amount_usd=proceeds_usd, price_usd=price,
                                 pnl_sol=pnl_sol, pnl_usd=pnl_usd, signature=signature,
                                 status="filled", note=reason, quote_currency="USD",
                                 sol_price_usd=sol_price, pair_address=position.get("pair_address"),
                                 market_context=round_trip_context)
            self.store.event("success", f"Live sell filled: {position['symbol']} ({reason}, {pnl_usd:+.2f} USD / {pnl_sol:+.4f} SOL).")
            return {"ok": True, "proceeds_usd": proceeds_usd, "proceeds_sol": proceeds,
                    "pnl_usd": pnl_usd, "pnl_sol": pnl_sol, "signature": signature}

    def state(self, sol_price_usd: float | None = None) -> dict[str, Any]:
        sol_price_usd = self.sol_price_usd if sol_price_usd is None else sol_price_usd
        config = self.public_config()
        positions = self.store.positions()
        for position in positions:
            entry = float(position.get("entry_price_usd") or 0)
            mark = float(position.get("current_price_usd") or entry)
            if position.get("mode") == "paper":
                position["value_usd"] = paper_liquidation_value(position, mark)
                position["pnl_usd"] = position["value_usd"] - float(position.get("invested_usd") or 0)
                invested = float(position.get("invested_usd") or 0)
                position["pnl_pct"] = position["pnl_usd"] / invested * 100 if invested > 0 else 0
            else:
                position["pnl_pct"] = (mark / entry - 1) * 100 if entry else 0
                invested_sol = float(position.get("invested_sol") or 0)
                invested_usd = float(position.get("invested_usd") or (invested_sol * float(position.get("entry_sol_price_usd") or sol_price_usd)))
                position["invested_usd"] = invested_usd
                position["value_usd"] = invested_usd * (mark / entry if entry else 1)
                position["pnl_usd"] = position["value_usd"] - invested_usd
                position["value_sol"] = position["value_usd"] / sol_price_usd if sol_price_usd > 0 else invested_sol * (mark / entry if entry else 1)
                position["pnl_sol"] = position["value_sol"] - invested_sol
        live_wallet_balance = None
        return {
            "active": self.active,
            "mode": config["mode"],
            "config": config,
            "wallet": {"address": self.wallet.pubkey, "unlocked": self.wallet.unlocked,
                       "configured": self.store.wallet_record() is not None,
                       "balance_sol": live_wallet_balance},
            "positions": positions,
            "trades": self.store.trades(60),
            "events": self.store.events(30),
            "markets": self.markets,
            "last_scan_at": self.last_scan_at,
            "daily_realized_live": self.store.daily_realized("live", sol_price_usd),
            "daily_realized_live_sol": (self.store.daily_realized("live", sol_price_usd) / sol_price_usd
                                         if sol_price_usd > 0 else None),
            "daily_realized_paper": self.store.daily_realized("paper"),
            "session_realized_paper": self.store.paper_session_realized(),
            "paper_performance_reset_at": float(
                self.store.settings().get("paper_performance_reset_at") or 0.0
            ),
            "paper_balance_usd": float(config["paper_balance_usd"]),
            "sol_price_usd": sol_price_usd,
            "position_limit": int(config["max_live_positions"] if config["mode"] == "live" else config["max_positions"]),
            "jupiter_key_set": bool(self.jupiter.api_key),
        }


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _effective_entry_price_usd(invested_usd: float, output_atomic: int,
                               decimals: int | None) -> float | None:
    """Derive the executed USD cost per token from actual swap amounts."""
    if invested_usd <= 0 or output_atomic <= 0 or decimals is None:
        return None
    try:
        tokens = Decimal(output_atomic).scaleb(-decimals)
        price = float(Decimal(str(invested_usd)) / tokens)
    except (InvalidOperation, OverflowError, ValueError, ZeroDivisionError):
        return None
    return price if math.isfinite(price) and price > 0 else None
