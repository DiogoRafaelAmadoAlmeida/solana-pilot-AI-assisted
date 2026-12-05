# Solana Pilot

Solana Pilot is a local Python trading desk with a browser dashboard. It discovers recently profiled and boosted Solana tokens, scores short-term market activity, and can simulate trades or route real swaps through Jupiter.

The default mode is paper trading. The engine starts paused. Live trading requires importing and unlocking a wallet, switching to Live mode, and starting the engine. The dashboard listens on `127.0.0.1` only.

## Run on AlmaLinux 10

Install Python 3.12 and the build tools if they are not already present:

```bash
sudo dnf install -y python3 python3-pip python3-devel gcc openssl-devel libffi-devel
cd /home/dioalma/Documents/Codex/2026-11-08/build-me-a-fully-autonomous-solana
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python run.py
```

The dashboard opens at <http://127.0.0.1:8787>. Keep the terminal open while it runs; `Ctrl+C` stops the service. To choose another local port, run `PORT=8788 python run.py`.

### Keep it running with systemd

An example user service is in `deploy/solana-pilot.service`. Check its `WorkingDirectory` and `ExecStart` paths, then install it with:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/solana-pilot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now solana-pilot
```

The service does not open a browser. Visit <http://127.0.0.1:8787> yourself. If you want it to keep running after logout, enable user lingering with `sudo loginctl enable-linger "$USER"`.

## Market data and swaps

- DEX Screener's free API supplies recent token profiles, boosts, pair activity, liquidity, and prices.
- The default Solana RPC is the public mainnet endpoint. For better availability, set `SOLANA_RPC_URL` to an RPC endpoint you trust.
- Jupiter Swap API V2 supplies routes and lands signed swaps. Keyless requests work at a low rate. A free Jupiter developer key raises the request limit; set `JUPITER_API_KEY` before starting or enter it in the dashboard. A key entered in the dashboard stays in process memory and clears when the app restarts.
- Integrates optional local LLM inference through Ollama, enabling AI-assisted trading decisions without requiring paid cloud AI services.

## Strategy behavior

Token position marks use the same highest-liquidity pool selection as scanner entry prices, avoiding a higher quote from a shallow alternate pool.

The scanner reviews the latest token profiles and boosts every ~40 seconds, with position marks refreshed about every 12 seconds. **Conservative Momentum is the only strategy.** Its default guardrails are a 30-minute maximum hold, +12% take profit, −8% stop, $5,000 minimum pool liquidity, $1,000 minimum 5-minute volume, at least 5 buys, buy flow above 75% of sells, and up to 3 positions in either mode. It skips tokens that gained more than 25% in 5 minutes or more than 50% in 15 minutes. Automatic entries also require at least 16 fresh, closed one-minute candles, aligned positive 1m/5m/15m closes, and a latest closed 1m candle no older than 150 seconds. The price, size, and loss-cap controls remain adjustable; those edits do not switch the underlying strategy.

Since the last Paper performance reset, the ledger has 874 closed trades and +$7.50 net P&L; the account balance is $22.50. The win rate is 43.4%, but average P&L is only about +$0.009 per trade and profit factor is 1.035. There were 484 stop exits totaling −$211.94 and 368 take-profit exits totaling +$218.86. Realized equity drawdown reached $11.90 before recovering, so this is a thin edge with high risk. The full ledger spans multiple balance resets and shows −$8.67 combined trade P&L; that figure is not current account performance.

We replayed all 874 post-reset entries using their saved market snapshots and recorded net Paper outcomes. A 70/30 chronological split gave the existing strategy +$8.95 on 611 earlier trades, then −$1.44 on 263 later holdout trades. Skipping entries whose 15-minute market move was already above 50% kept 635 trades, raised net P&L to +$22.94, and improved profit factor from 1.035 to 1.159. On the later holdout, the rule kept 188 trades and returned +$6.30 with profit factor 1.157; the baseline lost $1.44 with profit factor 0.977. Nearby 40% and 60% cutoffs also remained profitable on the holdout, which suggests the result is not tied to one exact threshold. This is a skip-only replay: it leaves cash idle after a skipped entry instead of simulating what other eligible token the bot might have chosen. It is evidence for the new filter, not proof of future profitability.

The recorded 12%/8% exits remain unchanged. One-minute candle highs and lows did not reconcile closely enough with the app's monitored marks and fills to support a trustworthy exit-rule replay, so I did not use that simulation to tune take profit or stop loss. The local dataset is much larger now, but it still covers only a short market period and one token universe.

The live ledger currently has only 18 round trips from an earlier configuration: net −$4.06, with 7 stop-loss exits totaling −$3.82 and 8 take-profit exits totaling −$0.02. These fills are too few and predate the current Conservative-only setup, so they cannot validate current Live performance. Realized losses exceeding the configured stop threshold can occur when thin-token prices gap or a sell route executes below the observed mark.

Paper fills model a 0.30% pool fee on each side plus approximate constant-product pool impact based on order size and scanner liquidity. Paper unrealized P&L and exits use estimated net liquidation proceeds. Live positions use the actual SOL input, token output, and verified mint decimals to calculate their entry basis; if decimals cannot be verified, the dashboard records that it is using the market mark as a fallback. Before a live buy, the bot asks Jupiter for a reverse token-to-SOL route using the buy quote's estimated token output; it skips the buy if Jupiter cannot quote an immediate sell route. This reduces one class of stranded entries but does not guarantee future liquidity or an eventual sell. Before a live take-profit transaction is submitted, the bot checks Jupiter's quoted SOL output against the configured USD profit target and skips the transaction if the quote is below that floor. The quote is still an estimate and final proceeds can vary with slippage. Defaults remain a **$15 USD paper account** with **$3 USD entries** and a **$5 USD realized-loss cap**; live testing uses the same **$3 USD entries** and **$5 USD daily cap**, a **$15 USD wallet budget**, a **$2 USD fee reserve**, and up to 3 live positions. Live orders are converted to SOL using the current DEX Screener SOL/USD price and remain bounded to at most 1 SOL per entry. Both modes show USD as the main accounting unit; live balances and fills also show their SOL amounts or equivalents. Live buys check the on-chain SOL balance before entry and preserve the configured fee reserve.

The Paper balance can be reset to its configured starting balance from the strategy panel while Paper mode is selected, the engine is paused, and no Paper positions are open. The reset preserves closed trades and does not start the engine.

These are trade-management rules, not a safety audit. Public market data can be delayed, manipulated, incomplete, or wash-traded. The mint/freeze-authority check is a basic signal only. Some pairs have no route, can be unsellable, or can move sharply before a stop order lands. A failed or unavailable price lookup may delay an exit. The dashboard cannot guarantee a fill price or profit.

## Wallet handling

Private keys and seed phrases are submitted only to the loopback app. The app encrypts the 64-byte Solana keypair with AES-GCM and a key derived from the vault password using scrypt before writing it to `data/solana-pilot.sqlite3`. The database directory is restricted to the current user. The keypair remains in process memory while unlocked and is cleared when you lock it or stop the app. Python cannot guarantee zeroization of secret bytes in process memory.

Seed phrase import supports Phantom's common `m/44'/501'/account'/0'` path and the legacy `m/44'/501'/account'` path, with account indexes 0 through 20. The dashboard reads the native SOL balance with Solana RPC `getBalance` (lamports), converts it to SOL, then estimates USD locally using its SOL/USD quote. Importing a wallet grants this process signing authority. Use a separate, low-balance trading wallet and never expose this dashboard beyond your own computer. The application has no remote login or multi-user mode.

## Configuration

### Local Ollama decisions

Ollama is optional and disabled by default. To enable it, install Ollama, start its local service, download a model that fits your computer (for example `ollama pull qwen3:8b`), then open **Tune strategy** and set the local URL and exact model tag. Use **Check Ollama connection** to confirm the service and model list.

```bash
ollama serve
```

When enabled, Ollama sees only compact market candles/metrics and position performance. The existing deterministic entry requirements must pass first; Ollama can then approve or skip an entry. It can suggest an early exit, while configured take-profit, stop-loss, and max-hold rules always take priority. If the local model is unavailable or returns invalid data, the engine skips new automatic entries and continues enforcing existing hard exits. Ollama requests are restricted to loopback addresses and never include wallet secrets, API keys, or signing data.

Ollama decisions are heuristic model output, not evidence of profitability. Begin in Paper mode and review outcomes before enabling this feature for Live trading.

The browser can adjust position size, number of open positions, entry liquidity and volume thresholds, take profit, stop loss, holding time, and the daily realized-loss cap. Advanced runtime settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `PORT` | `8787` | Local dashboard port |
| `HOST` | `127.0.0.1` | Must remain a loopback address |
| `SOLANA_RPC_URL` | Public Solana RPC | Mainnet balance and mint metadata reads |
| `JUPITER_API_KEY` | unset | Optional free Jupiter API key |
| `OPEN_BROWSER` | `1` | Set to `0` for a background service |

The local SQLite database contains wallet ciphertext, settings, positions, trades, and logs. Back up the encrypted database only if you can also protect the vault password.
