from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from .engine import TradingEngine
from .integrations import Discovery, Jupiter, SolanaData
from .ollama import validate_ollama_url
from .security import WalletState, decrypt_keypair, encrypt_keypair, parse_wallet_secret
from .store import Store


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
DB = ROOT / "data" / "solana-pilot.sqlite3"
store = Store(DB)
wallet = WalletState()
http = httpx.AsyncClient(
    headers={"User-Agent": "SolanaPilot/1.0"},
    timeout=httpx.Timeout(20, connect=8),
    follow_redirects=False,
)
chain = SolanaData(http, os.getenv("SOLANA_RPC_URL", ""))
discovery = Discovery(http, chain)
jupiter = Jupiter(http, os.getenv("JUPITER_API_KEY", ""))
engine = TradingEngine(store, chain, discovery, jupiter, wallet, http)
wallet_balance_cache: dict[str, Any] = {"at": 0.0, "lamports": None, "error": None, "address": None}


def _solana_rpc_network(rpc_url: str) -> str:
    host = (urlparse(rpc_url).hostname or "").lower()
    if "devnet" in host:
        return "devnet"
    if "testnet" in host:
        return "testnet"
    if "mainnet" in host:
        return "mainnet"
    return "custom RPC (cluster unverified)"


class WalletImport(BaseModel):
    kind: str = Field(pattern="^(mnemonic|private_key)$")
    secret: str = Field(min_length=20, max_length=1500)
    password: str = Field(min_length=10, max_length=200)
    mnemonic_passphrase: str = Field(default="", max_length=200)
    account_index: int = Field(default=0, ge=0, le=20)
    derivation: str = Field(default="bip44_change", pattern="^(bip44_change|bip44)$")


class WalletUnlock(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class ModeRequest(BaseModel):
    mode: str = Field(pattern="^(paper|live)$")


class StrategyPresetRequest(BaseModel):
    preset: str = Field(pattern="^conservative_momentum$")


class ConfigRequest(BaseModel):
    ollama_enabled: bool | None = None
    ollama_base_url: str | None = Field(default=None, min_length=10, max_length=300)
    ollama_model: str | None = Field(default=None, max_length=120)
    ollama_min_confidence: float | None = Field(default=None, ge=0.5, le=0.95)
    live_trade_size_usd: float | None = Field(default=None, ge=1.0, le=2000.0)
    paper_trade_size_usd: float | None = Field(default=None, ge=0.25, le=15.0)
    max_positions: int | None = Field(default=None, ge=1, le=12)
    max_live_positions: int | None = Field(default=None, ge=1, le=12)
    live_wallet_budget_usd: float | None = Field(default=None, ge=5.0, le=2000.0)
    live_fee_reserve_usd: float | None = Field(default=None, ge=1.0, le=500.0)
    take_profit_pct: float | None = Field(default=None, ge=1, le=100)
    stop_loss_pct: float | None = Field(default=None, ge=1, le=80)
    max_hold_minutes: int | None = Field(default=None, ge=1, le=240)
    min_liquidity_usd: float | None = Field(default=None, ge=500, le=10_000_000)
    min_volume_5m_usd: float | None = Field(default=None, ge=100, le=10_000_000)
    max_daily_loss_live_usd: float | None = Field(default=None, ge=1.0, le=2000.0)
    max_daily_loss_usd: float | None = Field(default=None, ge=0.25, le=15.0)


class BuyRequest(BaseModel):
    mint: str = Field(min_length=32, max_length=48)
    size_usd: float | None = Field(default=None, ge=0.25, le=2000.0)


class SellRequest(BaseModel):
    mint: str = Field(min_length=32, max_length=48)


class JupiterKeyRequest(BaseModel):
    api_key: str = Field(default="", max_length=500)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await engine.launch()
    try:
        yield
    finally:
        await engine.shutdown()
        await http.aclose()


app = FastAPI(title="Solana Pilot", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.middleware("http")
async def local_only(request: Request, call_next):
    host = request.url.hostname
    if host not in {"localhost", "127.0.0.1", "::1"}:
        return JSONResponse({"detail": "Local dashboard only."}, status_code=403)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and urlparse(origin).hostname not in {"localhost", "127.0.0.1", "::1"}:
            return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    return response


@app.exception_handler(ValueError)
async def value_error_handler(_request: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.get("/")
async def index():
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))


@app.get("/assets/{asset}")
async def asset(asset: str):
    if asset not in {"app.css", "app.js"}:
        raise HTTPException(404)
    media_type = "text/css" if asset.endswith(".css") else "text/javascript"
    return Response((STATIC / asset).read_bytes(), media_type=media_type)


@app.get("/api/health")
async def health():
    return {"ok": True, "service": "Solana Pilot", "time": time.time()}


@app.get("/api/state")
async def state():
    body = engine.state()
    if wallet.unlocked and wallet.pubkey and (
        wallet_balance_cache.get("address") != wallet.pubkey
        or time.time() - wallet_balance_cache["at"] > 20
    ):
        try:
            lamports = await chain.sol_balance_lamports(wallet.pubkey)
            wallet_balance_cache.update({"at": time.time(), "lamports": lamports,
                                         "error": None, "address": wallet.pubkey})
        except Exception:
            wallet_balance_cache.update({"at": time.time(), "lamports": None,
                                         "error": "Native SOL balance lookup failed. Check the Solana RPC connection.",
                                         "address": wallet.pubkey})
    lamports = wallet_balance_cache.get("lamports")
    balance_sol = (lamports / 1_000_000_000
                   if wallet.unlocked and lamports is not None else None)
    body["wallet"]["balance_lamports"] = lamports if wallet.unlocked else None
    body["wallet"]["balance_sol"] = balance_sol
    body["wallet"]["balance_usd"] = (
        balance_sol * body["sol_price_usd"]
        if balance_sol is not None and body["sol_price_usd"] > 0 else None
    )
    body["wallet"]["balance_status"] = (
        "locked" if not wallet.unlocked else ("error" if wallet_balance_cache["error"] else
        ("ready" if balance_sol is not None else "loading"))
    )
    body["wallet"]["balance_error"] = wallet_balance_cache["error"] if wallet.unlocked else None
    body["wallet"]["solana_network"] = _solana_rpc_network(chain.rpc_url)
    return body


@app.get("/api/config")
async def get_config():
    return engine.public_config()


@app.get("/api/ollama/status")
async def ollama_status():
    config = store.settings()
    try:
        base_url = validate_ollama_url(str(config.get("ollama_base_url") or ""))
        response = await http.get(f"{base_url}/api/tags", timeout=httpx.Timeout(4.0, connect=2.0))
        response.raise_for_status()
        models = [str(row.get("name", "")) for row in response.json().get("models", []) if row.get("name")]
        configured = str(config.get("ollama_model") or "").strip()
        found = any(name == configured or name.split(":", 1)[0] == configured.split(":", 1)[0]
                    for name in models) if configured else False
        return {"ok": True, "models": models, "configured_model": configured,
                "configured_model_available": found}
    except Exception as exc:
        return {"ok": False, "models": [], "error": f"Ollama is unreachable or returned an invalid response ({type(exc).__name__})."}


@app.post("/api/config")
async def update_config(body: ConfigRequest):
    updates = body.model_dump(exclude_none=True)
    if "ollama_base_url" in updates:
        try:
            updates["ollama_base_url"] = validate_ollama_url(updates["ollama_base_url"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if "ollama_model" in updates:
        updates["ollama_model"] = updates["ollama_model"].strip()
    if updates:
        current = store.settings()
        candidate = {**current, **updates}
        budget = float(candidate["live_wallet_budget_usd"])
        reserve = float(candidate["live_fee_reserve_usd"])
        if reserve >= budget:
            raise HTTPException(400, "Live fee reserve must be lower than the live wallet budget.")
        if float(candidate["live_trade_size_usd"]) > budget - reserve:
            raise HTTPException(400, "Live entry size must fit within the wallet budget after the fee reserve.")
        if float(candidate["max_daily_loss_live_usd"]) > budget:
            raise HTTPException(400, "Live daily loss cap cannot exceed the live wallet budget.")
        profile_fields = {
            "max_positions", "max_live_positions", "take_profit_pct", "stop_loss_pct",
            "max_hold_minutes", "min_liquidity_usd", "min_volume_5m_usd",
        }
        if profile_fields.intersection(updates):
            updates["strategy_preset"] = "conservative_momentum"
        store.set_settings(updates)
        store.event("info", "Strategy settings updated.")
    return engine.public_config()


@app.post("/api/strategy/preset")
async def set_strategy_preset(body: StrategyPresetRequest):
    try:
        await engine.set_strategy_preset(body.preset)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"strategy_preset": body.preset, "config": engine.public_config()}


@app.post("/api/paper/reset")
async def reset_paper_balance():
    try:
        balance = await engine.reset_paper_balance()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"balance_usd": balance, "session_pnl_usd": 0.0, "history_preserved": True}


@app.post("/api/mode")
async def update_mode(body: ModeRequest):
    try:
        engine.set_mode(body.mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"mode": body.mode}


@app.post("/api/bot/start")
async def start_bot():
    try:
        engine.start()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"active": engine.active}


@app.post("/api/bot/stop")
async def stop_bot():
    engine.stop()
    return {"active": engine.active}


@app.post("/api/scan")
async def force_scan():
    try:
        markets = await engine.scan(force=True)
        return {"count": len(markets), "markets": markets, "scanned_at": engine.last_scan_at}
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"DEX Screener request failed: {exc}") from exc


@app.post("/api/wallet/import")
async def import_wallet(body: WalletImport):
    if any(position["mode"] == "live" for position in store.positions()):
        raise HTTPException(409, "Sell existing live positions before replacing the wallet.")
    replacing = store.wallet_record() is not None
    try:
        keypair = parse_wallet_secret(body.secret, body.kind, body.mnemonic_passphrase,
                                      body.account_index, body.derivation)
        salt, nonce, ciphertext = encrypt_keypair(keypair, body.password)
    except Exception as exc:
        raise HTTPException(400, f"Wallet could not be imported: {exc}") from exc
    if replacing:
        engine.stop()
        if store.settings()["mode"] == "live":
            store.set_settings({"mode": "paper"})
    store.save_wallet(str(keypair.pubkey()), salt, nonce, ciphertext)
    wallet.keypair = keypair
    wallet.pubkey = str(keypair.pubkey())
    wallet_balance_cache.update({"at": 0.0, "lamports": None, "error": None, "address": None})
    store.event("success", f"Wallet {wallet.pubkey[:5]}…{wallet.pubkey[-5:]} {'replaced' if replacing else 'imported'} and unlocked.")
    return {"address": wallet.pubkey, "unlocked": True, "encrypted_at_rest": True,
            "derivation": body.derivation if body.kind == "mnemonic" else None,
            "account_index": body.account_index if body.kind == "mnemonic" else None}


@app.post("/api/wallet/unlock")
async def unlock_wallet(body: WalletUnlock):
    record = store.wallet_record()
    if not record:
        raise HTTPException(404, "No wallet is configured.")
    try:
        keypair = decrypt_keypair(record, body.password)
    except Exception as exc:
        raise HTTPException(400, "Password is incorrect or the local wallet data is damaged.") from exc
    wallet.keypair = keypair
    wallet.pubkey = str(keypair.pubkey())
    wallet_balance_cache.update({"at": 0.0, "lamports": None, "error": None, "address": None})
    store.event("success", "Wallet unlocked in this process.")
    return {"address": wallet.pubkey, "unlocked": True}


@app.post("/api/wallet/lock")
async def lock_wallet():
    wallet.keypair = None
    wallet.pubkey = None
    wallet_balance_cache.update({"at": 0.0, "lamports": None, "error": None, "address": None})
    if store.settings()["mode"] == "live":
        engine.stop()
        store.event("warning", "Wallet locked. Live position exits need the wallet unlocked.")
    else:
        store.event("info", "Wallet locked.")
    return {"unlocked": False}


@app.post("/api/wallet/refresh-balance")
async def refresh_wallet_balance():
    if not wallet.unlocked or not wallet.pubkey:
        raise HTTPException(409, "Unlock the wallet before refreshing its native SOL balance.")
    wallet_balance_cache["at"] = 0.0
    body = await state()
    if body["wallet"]["balance_status"] == "error":
        raise HTTPException(502, body["wallet"]["balance_error"])
    return body["wallet"]


@app.delete("/api/wallet")
async def delete_wallet():
    if any(position["mode"] == "live" for position in store.positions()):
        raise HTTPException(409, "Sell existing live positions before removing the wallet.")
    engine.stop()
    wallet.keypair = None
    wallet.pubkey = None
    store.delete_wallet()
    store.set_settings({"mode": "paper"})
    store.event("info", "Encrypted local wallet removed.")
    return {"configured": False}


@app.post("/api/integrations/jupiter-key")
async def set_jupiter_key(body: JupiterKeyRequest):
    jupiter.set_api_key(body.api_key.strip())
    store.event("info", "Jupiter API key set for this process." if body.api_key else "Jupiter API key cleared.")
    return {"configured": bool(jupiter.api_key), "keyless_rate_limit": "0.5 requests/second"}


@app.post("/api/trade/buy")
async def buy(body: BuyRequest):
    try:
        return await engine.buy(body.mint, size_usd=body.size_usd)
    except (ValueError, RuntimeError, httpx.HTTPError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/trade/sell")
async def sell(body: SellRequest):
    try:
        return await engine.sell(body.mint)
    except (ValueError, RuntimeError, httpx.HTTPError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/trade/flatten")
async def flatten():
    results = []
    errors = []
    for position in store.positions():
        try:
            results.append({"mint": position["mint"], **await engine.sell(position["mint"], reason="flatten all")})
        except Exception as exc:
            errors.append({"mint": position["mint"], "error": str(exc)})
    engine.stop()
    return {"closed": len(results), "errors": errors}
