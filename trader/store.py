from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .strategy import STRATEGY_PRESETS


CANDLE_RETENTION_SECONDS = 90 * 24 * 60 * 60
CANDLE_MAX_ROWS = 1_000_000
CANDLE_DATABASE_FOOTPRINT_LIMIT = 512 * 1024 * 1024


DEFAULTS: dict[str, Any] = {
    "mode": "paper",
    "strategy_preset": "conservative_momentum",
    "min_buys_5m": 5,
    "min_buy_sell_ratio": 0.75,
    "min_momentum_15m_pct": 0.0,
    "max_momentum_5m_pct": 25.0,
    "max_momentum_15m_pct": 50.0,
    "require_15m_history": True,
    "live_trade_size_usd": 3.0,
    "paper_trade_size_usd": 3.0,
    "max_positions": 3,
    "max_live_positions": 3,
    "live_wallet_budget_usd": 15.0,
    "live_fee_reserve_usd": 2.0,
    "take_profit_pct": 12.0,
    "stop_loss_pct": 8.0,
    "max_hold_minutes": 30,
    "min_liquidity_usd": 5000,
    "min_volume_5m_usd": 1000,
    "max_daily_loss_live_usd": 5.0,
    "max_daily_loss_usd": 5.0,
    "ollama_enabled": False,
    "ollama_base_url": "http://127.0.0.1:11434",
    "ollama_model": "",
    "ollama_min_confidence": 0.65,
    "paper_balance_usd": 15.0,
    "paper_start_balance_usd": 15.0,
    "paper_session_pnl_baseline_usd": 0.0,
    "paper_session_pnl_baseline_day": 0,
    "paper_performance_reset_at": 0.0,
    # Retained for existing databases created by the original SOL-denominated paper mode.
    "paper_balance_sol": 5.0,
    "paper_start_balance_sol": 5.0,
    "last_scan": None,
    "last_error": None,
}


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.db_path.parent.chmod(0o700)
        except OSError:
            pass
        self.lock = threading.RLock()
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wallet (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    pubkey TEXT NOT NULL,
                    salt BLOB NOT NULL,
                    nonce BLOB NOT NULL,
                    ciphertext BLOB NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS positions (
                    mint TEXT PRIMARY KEY,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    mode TEXT NOT NULL,
                    side TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    mint TEXT NOT NULL,
                    amount_sol REAL NOT NULL,
                    price_usd REAL NOT NULL,
                    pnl_sol REAL NOT NULL DEFAULT 0,
                    signature TEXT,
                    status TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    amount_usd REAL NOT NULL DEFAULT 0,
                    pnl_usd REAL NOT NULL DEFAULT 0,
                    quote_currency TEXT NOT NULL DEFAULT 'SOL',
                    sol_price_usd REAL NOT NULL DEFAULT 0,
                    pair_address TEXT,
                    market_context TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS candle_bars (
                    pool_address TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    opened_at INTEGER NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume_usd REAL NOT NULL,
                    collected_at REAL NOT NULL,
                    source TEXT NOT NULL DEFAULT 'geckoterminal',
                    PRIMARY KEY(pool_address, timeframe, opened_at)
                );
                CREATE INDEX IF NOT EXISTS idx_candle_bars_opened_at
                    ON candle_bars(opened_at);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                """
            )
            trade_columns = {row[1] for row in db.execute("PRAGMA table_info(trades)").fetchall()}
            if "amount_usd" not in trade_columns:
                db.execute("ALTER TABLE trades ADD COLUMN amount_usd REAL NOT NULL DEFAULT 0")
            if "pnl_usd" not in trade_columns:
                db.execute("ALTER TABLE trades ADD COLUMN pnl_usd REAL NOT NULL DEFAULT 0")
            if "quote_currency" not in trade_columns:
                db.execute("ALTER TABLE trades ADD COLUMN quote_currency TEXT NOT NULL DEFAULT 'SOL'")
            if "sol_price_usd" not in trade_columns:
                db.execute("ALTER TABLE trades ADD COLUMN sol_price_usd REAL NOT NULL DEFAULT 0")
            if "pair_address" not in trade_columns:
                db.execute("ALTER TABLE trades ADD COLUMN pair_address TEXT")
            if "market_context" not in trade_columns:
                db.execute("ALTER TABLE trades ADD COLUMN market_context TEXT NOT NULL DEFAULT '{}'")
            for key, value in DEFAULTS.items():
                db.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, json.dumps(value)),
                )
            defaults_version = db.execute(
                "SELECT value FROM settings WHERE key='live_budget_defaults_version'"
            ).fetchone()
            if defaults_version is None or json.loads(defaults_version["value"]) < 1:
                # The user requested live trial settings sized to the existing $15 paper account.
                for key, value in {
                    "live_trade_size_usd": 3.0,
                    "max_daily_loss_live_usd": 5.0,
                    "max_live_positions": 4,
                    "live_wallet_budget_usd": 15.0,
                    "live_fee_reserve_usd": 2.0,
                }.items():
                    db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)),
                    )
                db.execute(
                    "INSERT INTO settings (key, value) VALUES ('live_budget_defaults_version', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value='1'"
                )
            preset_row = db.execute(
                "SELECT value FROM settings WHERE key='strategy_preset'"
            ).fetchone()
            preset = json.loads(preset_row["value"]) if preset_row else "conservative_momentum"
            if preset == "fast_momentum":
                # Upgrade old Fast-profile databases to the sole supported strategy.
                # Order sizes, loss caps, wallet data, positions, and trade history stay intact.
                for key, value in STRATEGY_PRESETS["conservative_momentum"].items():
                    db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)),
                    )
                db.execute(
                    "INSERT INTO settings (key, value) VALUES ('strategy_preset', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps("conservative_momentum"),),
                )
                db.execute(
                    "INSERT INTO events (created_at, level, message) VALUES (?, ?, ?)",
                    (time.time(), "info", "Strategy set to the sole Conservative Momentum profile."),
                )
            elif preset != "conservative_momentum":
                # Legacy Custom thresholds remain as configured, while the entry logic
                # always follows the Conservative Momentum rules.
                db.execute(
                    "INSERT INTO settings (key, value) VALUES ('strategy_preset', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps("conservative_momentum"),),
                )
            db.commit()
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA journal_size_limit=67108864")
        db.execute("PRAGMA wal_autocheckpoint=1000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def settings(self) -> dict[str, Any]:
        with self.lock, self.connect() as db:
            rows = db.execute("SELECT key, value FROM settings").fetchall()
        result = dict(DEFAULTS)
        result.update({row["key"]: json.loads(row["value"]) for row in rows})
        return result

    def set_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self.lock, self.connect() as db:
            for key, value in updates.items():
                db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value)),
                )
            db.commit()
        return self.settings()

    def save_wallet(self, pubkey: str, salt: bytes, nonce: bytes, ciphertext: bytes) -> None:
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO wallet(id, pubkey, salt, nonce, ciphertext, updated_at) "
                "VALUES (1, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "pubkey=excluded.pubkey, salt=excluded.salt, nonce=excluded.nonce, "
                "ciphertext=excluded.ciphertext, updated_at=excluded.updated_at",
                (pubkey, salt, nonce, ciphertext, time.time()),
            )
            db.commit()

    def wallet_record(self) -> dict[str, Any] | None:
        with self.lock, self.connect() as db:
            row = db.execute("SELECT * FROM wallet WHERE id=1").fetchone()
        return dict(row) if row else None

    def delete_wallet(self) -> None:
        with self.lock, self.connect() as db:
            db.execute("DELETE FROM wallet WHERE id=1")
            db.commit()

    def save_position(self, data: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO positions(mint, data) VALUES (?, ?) "
                "ON CONFLICT(mint) DO UPDATE SET data=excluded.data",
                (data["mint"], json.dumps(data)),
            )
            db.commit()

    def delete_position(self, mint: str) -> None:
        with self.lock, self.connect() as db:
            db.execute("DELETE FROM positions WHERE mint=?", (mint,))
            db.commit()

    def positions(self) -> list[dict[str, Any]]:
        with self.lock, self.connect() as db:
            rows = db.execute("SELECT data FROM positions").fetchall()
        return [json.loads(row["data"]) for row in rows]

    def add_trade(self, *, mode: str, side: str, symbol: str, mint: str,
                  price_usd: float, amount_sol: float = 0, amount_usd: float = 0,
                  pnl_sol: float = 0, pnl_usd: float = 0,
                  signature: str | None = None, status: str = "filled", note: str = "",
                  quote_currency: str | None = None, sol_price_usd: float = 0,
                  pair_address: str | None = None,
                  market_context: dict[str, Any] | None = None) -> str:
        trade_id = uuid.uuid4().hex[:12]
        quote_currency = quote_currency or ("USD" if mode == "paper" else "SOL")
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO trades(id, created_at, mode, side, symbol, mint, amount_sol, "
                "price_usd, pnl_sol, signature, status, note, amount_usd, pnl_usd, quote_currency, sol_price_usd, "
                "pair_address, market_context) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trade_id, time.time(), mode, side, symbol, mint, amount_sol, price_usd,
                 pnl_sol, signature, status, note, amount_usd, pnl_usd, quote_currency, sol_price_usd,
                 pair_address, json.dumps(market_context or {}, separators=(",", ":"))),
            )
            db.commit()
        return trade_id

    def save_candles(self, pool_address: str, candles: list[dict[str, Any]], *,
                     timeframe: str = "1m", source: str = "geckoterminal") -> int:
        """Upsert candles while retaining at most 90 days and one million bars."""
        if not pool_address or timeframe not in {"1m", "5m", "15m", "1h", "4h", "12h", "1d"}:
            return 0
        collected_at = time.time()
        rows: list[tuple[Any, ...]] = []
        for candle in candles:
            try:
                opened_at = int(candle["opened_at"])
                open_price = float(candle["open"])
                high = float(candle["high"])
                low = float(candle["low"])
                close = float(candle["close"])
                volume = max(0.0, float(candle.get("volume_usd", 0)))
                if min(open_price, high, low, close) <= 0 or high < max(open_price, close) or low > min(open_price, close):
                    continue
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            rows.append((pool_address, timeframe, opened_at, open_price, high, low,
                         close, volume, collected_at, source[:32]))
        if not rows:
            return 0

        with self.lock:
            if self._storage_footprint_bytes() >= CANDLE_DATABASE_FOOTPRINT_LIMIT:
                self._compact_candle_storage()
                if self._storage_footprint_bytes() >= CANDLE_DATABASE_FOOTPRINT_LIMIT:
                    return 0
            with self.connect() as db:
                db.executemany(
                    "INSERT INTO candle_bars(pool_address, timeframe, opened_at, open, high, low, close, "
                    "volume_usd, collected_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(pool_address, timeframe, opened_at) DO UPDATE SET "
                    "open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, "
                    "volume_usd=excluded.volume_usd, collected_at=excluded.collected_at, source=excluded.source",
                    rows,
                )
                cutoff = int(collected_at - CANDLE_RETENTION_SECONDS)
                db.execute("DELETE FROM candle_bars WHERE opened_at < ?", (cutoff,))
                count = int(db.execute("SELECT COUNT(*) FROM candle_bars").fetchone()[0])
                if count > CANDLE_MAX_ROWS:
                    excess = count - CANDLE_MAX_ROWS
                    db.execute(
                        "DELETE FROM candle_bars WHERE rowid IN "
                        "(SELECT rowid FROM candle_bars ORDER BY opened_at ASC LIMIT ?)",
                        (excess,),
                    )
                db.commit()
        if self._storage_footprint_bytes() >= CANDLE_DATABASE_FOOTPRINT_LIMIT:
            with self.lock:
                self._compact_candle_storage()
        return len(rows)

    def candle_history(self, pool_address: str, *, timeframe: str = "1m",
                       start_at: int | None = None, end_at: int | None = None,
                       limit: int = 100_000) -> list[dict[str, Any]]:
        clauses = ["pool_address=?", "timeframe=?"]
        params: list[Any] = [pool_address, timeframe]
        if start_at is not None:
            clauses.append("opened_at>=?")
            params.append(int(start_at))
        if end_at is not None:
            clauses.append("opened_at<=?")
            params.append(int(end_at))
        params.append(max(1, min(int(limit), CANDLE_MAX_ROWS)))
        with self.lock, self.connect() as db:
            rows = db.execute(
                "SELECT pool_address, timeframe, opened_at, open, high, low, close, volume_usd, collected_at, source "
                f"FROM (SELECT pool_address, timeframe, opened_at, open, high, low, close, volume_usd, collected_at, source "
                f"FROM candle_bars WHERE {' AND '.join(clauses)} ORDER BY opened_at DESC LIMIT ?) "
                "ORDER BY opened_at ASC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def candle_storage_stats(self) -> dict[str, Any]:
        with self.lock, self.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS bars, MIN(opened_at) AS oldest_at, MAX(opened_at) AS newest_at "
                "FROM candle_bars"
            ).fetchone()
        return {
            "bars": int(row["bars"] or 0),
            "oldest_at": row["oldest_at"],
            "newest_at": row["newest_at"],
            "sqlite_bytes": self._storage_footprint_bytes(),
            "bar_limit": CANDLE_MAX_ROWS,
            "footprint_limit_bytes": CANDLE_DATABASE_FOOTPRINT_LIMIT,
            "retention_days": CANDLE_RETENTION_SECONDS // (24 * 60 * 60),
        }

    def _storage_footprint_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += Path(f"{self.db_path}{suffix}").stat().st_size
            except OSError:
                pass
        return total

    def _compact_candle_storage(self) -> None:
        """Drop the oldest half of candle bars and compact only under disk pressure."""
        with self.connect() as db:
            count = int(db.execute("SELECT COUNT(*) FROM candle_bars").fetchone()[0])
            if count:
                db.execute(
                    "DELETE FROM candle_bars WHERE rowid IN "
                    "(SELECT rowid FROM candle_bars ORDER BY opened_at ASC LIMIT ?)",
                    (max(1, count // 2),),
                )
                db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            db.execute("VACUUM")

    def trades(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock, self.connect() as db:
            rows = db.execute("SELECT * FROM trades ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def has_uncertain_buy(self, mint: str, mode: str, *, within_seconds: int = 86400) -> bool:
        with self.lock, self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM trades WHERE mint=? AND mode=? AND side='BUY' "
                "AND status='uncertain' AND created_at>=? LIMIT 1",
                (mint, mode, time.time() - within_seconds),
            ).fetchone()
        return row is not None

    def daily_realized(self, mode: str = "live", sol_price_usd: float = 0) -> float:
        start = time.time() - (time.time() % 86400)
        with self.lock, self.connect() as db:
            rows = db.execute(
                "SELECT pnl_usd, pnl_sol, quote_currency, sol_price_usd FROM trades "
                "WHERE mode=? AND side='SELL' AND status='filled' AND created_at>=?",
                (mode, start),
            ).fetchall()
        total = 0.0
        for row in rows:
            if mode == "paper" or row["quote_currency"] == "USD":
                total += float(row["pnl_usd"])
            else:
                # Older live fills only recorded SOL; convert them at the current spot as an estimate.
                rate = float(row["sol_price_usd"] or sol_price_usd or 0)
                total += float(row["pnl_sol"]) * rate
        return total

    def paper_session_realized(self) -> float:
        """Return today's Paper P&L net of the most recent Paper reset baseline."""
        realized_today = self.daily_realized("paper")
        settings = self.settings()
        today = int(time.time() // 86400)
        if int(settings.get("paper_session_pnl_baseline_day") or 0) != today:
            return realized_today
        return realized_today - float(settings.get("paper_session_pnl_baseline_usd") or 0.0)

    def event(self, level: str, message: str) -> None:
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO events(created_at, level, message) VALUES (?, ?, ?)",
                       (time.time(), level, message[:500]))
            db.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 250)")
            db.commit()

    def events(self, limit: int = 40) -> list[dict[str, Any]]:
        with self.lock, self.connect() as db:
            rows = db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]
