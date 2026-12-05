const $ = (selector) => document.querySelector(selector);
const toastStack = $('#toast-stack');
let latestState = null;
let marketFilter = '';
let busy = false;

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
  });
  let body = {};
  try { body = await response.json(); } catch { /* response may be empty */ }
  if (!response.ok) throw new Error(body.detail || body.error || `Request failed (${response.status})`);
  return body;
}

function notify(message, kind = '') {
  const item = document.createElement('div');
  item.className = `toast ${kind}`;
  item.textContent = message;
  toastStack.append(item);
  setTimeout(() => item.remove(), 4400);
}

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
}
function num(value, digits = 2) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return n.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
function solEquivalent(usd, solPrice, digits = 4) {
  const dollars = Number(usd);
  const rate = Number(solPrice);
  return Number.isFinite(dollars) && Number.isFinite(rate) && rate > 0
    ? `~${num(dollars / rate, digits)} SOL`
    : 'SOL equivalent unavailable';
}
function shortAddress(value) {
  const s = String(value || '');
  return s.length > 15 ? `${s.slice(0, 5)}…${s.slice(-5)}` : (s || '—');
}
function shortUsd(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return '—';
  if (n >= 1_000_000) return `$${(n / 1_000_000).toFixed(1)}m`;
  if (n >= 10_000) return `$${(n / 1000).toFixed(1)}k`;
  if (n >= 1000) return `$${(n / 1000).toFixed(2)}k`;
  if (n >= 1) return `$${n.toFixed(2)}`;
  if (n >= 0.01) return `$${n.toFixed(4)}`;
  return `$${n.toExponential(2)}`;
}
function timeAgo(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}
function timestamp(value) {
  const d = new Date(Number(value) * 1000);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

async function refresh(showError = false) {
  try {
    const state = await api('/api/state');
    latestState = state;
    render(state);
  } catch (error) {
    if (showError) notify(error.message, 'error');
  }
}

function render(state) {
  const config = state.config || {};
  const wallet = state.wallet || {};
  const positions = state.positions || [];
  const modePositions = positions.filter(position => position.mode === state.mode);
  const markets = state.markets || [];
  const trades = state.trades || [];
  const events = state.events || [];
  const isPaper = state.mode !== 'live';
  const pnl = isPaper
    ? Number(state.session_realized_paper ?? state.daily_realized_paper ?? 0)
    : Number(state.daily_realized_live || 0);

  $('#engine-title').textContent = state.active ? 'Engine is running' : 'Engine paused';
  $('#engine-badge').textContent = state.active ? 'ACTIVE' : 'PAUSED';
  $('#engine-badge').className = `status-badge ${state.active ? 'running' : 'paused'}`;
  $('#engine-icon').classList.toggle('running', Boolean(state.active));
  $('#engine-copy').textContent = state.active
    ? `Scanning for entries · managing ${positions.length} open position${positions.length === 1 ? '' : 's'}`
    : 'Markets are still being scanned. Start the engine when you’re ready.';
  $('#engine-toggle').innerHTML = state.active ? '<span class="button-play">■</span> Pause engine' : '<span class="button-play">▶</span> Start engine';
  $('#mode-select').value = state.mode || 'paper';
  $('#metric-positions').textContent = String(modePositions.length);
  $('#metric-max-positions').textContent = String(state.position_limit ?? (isPaper ? config.max_positions : config.max_live_positions) ?? 5);
  $('#nav-position-count').textContent = String(positions.length);
  $('#position-heading-count').textContent = String(positions.length);
  $('#positions-caption').textContent = modePositions.length ? `${modePositions.length} ${state.mode} position${modePositions.length === 1 ? '' : 's'} being monitored` : `No ${state.mode} positions open`;
  const livePnlSol = state.daily_realized_live_sol;
  $('#metric-pnl').innerHTML = `${pnl >= 0 ? '+' : '−'}$${num(Math.abs(pnl), 2)} <small>USD</small>${isPaper ? '' : `<small class="metric-equivalent">${livePnlSol == null ? 'SOL equivalent unavailable' : `${livePnlSol >= 0 ? '+' : '−'}${num(Math.abs(livePnlSol), 4)} SOL`}</small>`}`;
  $('#metric-pnl').classList.toggle('positive', pnl >= 0);
  $('#metric-pnl').classList.toggle('negative', pnl < 0);
  $('#pnl-note').textContent = `Realized today · ${state.mode || 'paper'}`;
  $('#metric-markets').textContent = String(markets.length);
  $('#nav-market-count').textContent = String(markets.length);
  const readyCount = markets.filter(token => token.signal?.eligible).length;
  $('#scan-caption').textContent = state.last_scan_at
    ? `Updated ${timeAgo(Date.now() / 1000 - state.last_scan_at)} ago · ${readyCount} ready`
    : 'Waiting for first scan';
  $('#metric-wallet').innerHTML = isPaper
    ? `$${num(state.paper_balance_usd, 2)} <small>USD</small>`
    : (wallet.balance_usd == null ? '— <small>USD</small>' : `$${num(wallet.balance_usd, 2)} <small>USD</small>`);
  $('#wallet-caption').textContent = isPaper
    ? 'Paper account · USD only'
    : (wallet.balance_status === 'error'
      ? 'Could not read native SOL balance · check RPC connection'
      : (wallet.unlocked && wallet.balance_sol != null
        ? `${num(wallet.balance_sol, 9)} native SOL · USD converted locally`
        : (wallet.configured ? 'Unlock to view native SOL balance' : 'Connect a local wallet to view')));
  $('#setting-size').innerHTML = isPaper
    ? `$${num(config.paper_trade_size_usd, 2)} USD`
    : `$${num(config.live_trade_size_usd, 2)} USD <small>${solEquivalent(config.live_trade_size_usd, state.sol_price_usd)}</small>`;
  $('#setting-budget').innerHTML = isPaper
    ? `$${num(state.paper_balance_usd, 2)} paper`
    : `$${num(config.live_wallet_budget_usd, 2)} USD <small>${solEquivalent(config.live_wallet_budget_usd, state.sol_price_usd)} · $${num(config.live_fee_reserve_usd, 2)} reserve</small>`;
  const paperReset = $('#paper-reset');
  const paperResetNote = $('#paper-reset-note');
  const hasPaperPositions = positions.some(position => position.mode === 'paper');
  paperReset.classList.toggle('hidden', !isPaper);
  paperResetNote.classList.toggle('hidden', !isPaper);
  paperReset.disabled = Boolean(state.active || hasPaperPositions);
  paperReset.textContent = `Reset Paper balance to $${num(config.paper_start_balance_usd ?? 15, 2)}`;
  paperResetNote.textContent = state.active
    ? 'Pause the engine first. Trade history is kept.'
    : (hasPaperPositions ? 'Close paper positions first. Trade history is kept.' : 'Resets Paper balance and performance stats; trade history is kept.');
  $('#setting-tp').textContent = `+${num(config.take_profit_pct, 0)}%`;
  $('#setting-sl').textContent = `−${num(config.stop_loss_pct, 0)}%`;
  $('#setting-hold').textContent = `${config.max_hold_minutes ?? 30} min`;
  $('#setting-liquidity').textContent = shortUsd(config.min_liquidity_usd);
  $('#setting-volume').textContent = shortUsd(config.min_volume_5m_usd);
  $('#setting-positions').textContent = String(isPaper
    ? (config.max_positions ?? 3)
    : (config.max_live_positions ?? 3));
  $('#strategy-preset').textContent = 'Conservative momentum';
  $('#strategy-preset-copy').textContent = 'Aligned candles · avoids 15m spikes';
  $('#strategy-tag').textContent = 'STEADY';
  $('#setting-loss').innerHTML = isPaper
    ? `$${num(config.max_daily_loss_usd, 2)} USD`
    : `$${num(config.max_daily_loss_live_usd, 2)} USD <small>${solEquivalent(config.max_daily_loss_live_usd, state.sol_price_usd)}</small>`;
  $('#chart-unit').textContent = 'USD';
  $('#chart-equity-label').textContent = isPaper ? 'PAPER EQUITY' : 'WALLET BALANCE';
  $('#chart-equity').textContent = isPaper
    ? `$${num(state.paper_balance_usd, 2)}`
    : (wallet.balance_sol == null ? '— USD' : `${wallet.balance_usd == null ? '— USD' : `$${num(wallet.balance_usd, 2)}`} · ${num(wallet.balance_sol, 9)} SOL`);
  const resetAt = Number(state.paper_performance_reset_at || 0);
  const performanceTrades = isPaper
    ? trades.filter(t => Number(t.created_at) > resetAt)
    : trades;
  const closed = performanceTrades.filter(t => t.mode === state.mode && t.side === 'SELL' && t.status === 'filled' && (t.quote_currency || 'SOL') === 'USD');
  $('#chart-trades').textContent = String(closed.length);
  const wins = closed.filter(t => Number(t.pnl_usd || 0) > 0).length;
  $('#chart-winrate').textContent = closed.length
    ? `${Math.round(wins / closed.length * 100)}%`
    : (isPaper && resetAt ? '0%' : '—');

  const configured = Boolean(wallet.configured);
  $('#wallet-setup').classList.toggle('hidden', configured);
  $('#wallet-connected').classList.toggle('hidden', !configured);
  $('#vault-status').textContent = wallet.unlocked ? 'UNLOCKED' : (configured ? 'LOCKED' : 'LOCKED');
  $('#vault-status').classList.toggle('unlocked', Boolean(wallet.unlocked));
  $('#wallet-address').textContent = shortAddress(wallet.address || (configured ? 'Locked' : ''));
  $('#wallet-sol-balance').textContent = wallet.balance_sol == null
    ? (wallet.balance_status === 'error' ? 'Balance lookup failed' : (wallet.unlocked ? 'Reading native SOL…' : 'Unlock to view'))
    : `${wallet.balance_usd == null ? 'USD unavailable' : `$${num(wallet.balance_usd, 2)}`} · ${num(wallet.balance_sol, 9)} SOL`;
  $('#wallet-balance-status').textContent = wallet.balance_error || (wallet.balance_sol == null
    ? (wallet.unlocked ? `Requesting native SOL (lamports) from ${wallet.solana_network || 'configured Solana'} RPC.` : 'Unlock wallet to request its native SOL balance.')
    : `Native SOL balance received from ${wallet.solana_network || 'configured Solana'} RPC · ${Number(wallet.balance_lamports).toLocaleString()} lamports · USD uses local conversion.`);
  $('#wallet-balance-status').classList.toggle('error', wallet.balance_status === 'error');
  $('#wallet-balance-refresh').classList.toggle('hidden', !wallet.unlocked);
  $('#wallet-avatar').textContent = wallet.address ? wallet.address.slice(0, 1).toUpperCase() : 'W';
  $('#api-key-status').textContent = state.jupiter_key_set ? 'Jupiter key set · swaps ready' : 'Key required for swaps';

  renderPositions(positions);
  renderMarkets(markets, positions);
  renderActivity(trades);
  renderEvents(events);
  renderChart(closed, state.mode);
}

function renderPositions(positions) {
  const body = $('#positions-body');
  if (!positions.length) {
    body.innerHTML = '<tr><td colspan="6" class="empty-cell">No open positions yet. Start in paper mode to try the strategy.</td></tr>';
    return;
  }
  body.innerHTML = positions.map(position => {
    const pct = Number(position.pnl_pct || 0);
    const isPaper = position.mode === 'paper';
    const pnlAmount = Number(position.pnl_usd || 0);
    const up = pct >= 0;
    const sizeUsd = Number(position.invested_usd || 0);
    const size = isPaper
      ? `$${num(sizeUsd, 2)} USD`
      : `$${num(sizeUsd, 2)} USD<span class="market-sub">${solEquivalent(sizeUsd, latestState?.sol_price_usd)}</span>`;
    const pnlSolText = !isPaper && position.pnl_sol != null
      ? ` · ${Number(position.pnl_sol) >= 0 ? '+' : '−'}${num(Math.abs(Number(position.pnl_sol)), 4)} SOL`
      : '';
    const pnlText = `${up ? '+' : '−'}$${num(Math.abs(pnlAmount), 2)} USD<span class="market-sub">${isPaper ? '' : `${pnlSolText} · `}${up ? '+' : ''}${num(pct, 2)}%</span>`;
    const explorer = `https://dexscreener.com/solana/${encodeURIComponent(position.mint)}`;
    return `<tr>
      <td><div class="asset-cell"><span class="asset-avatar">${esc((position.symbol || 'T').slice(0, 2).toUpperCase())}</span><span class="asset-meta"><strong>${esc(position.symbol)}</strong><span>${esc(position.mode.toUpperCase())} · <a href="${explorer}" target="_blank" rel="noreferrer">${shortAddress(position.mint)}</a></span></span></div></td>
      <td>${shortUsd(position.entry_price_usd)} <span class="market-sub">${shortUsd(position.current_price_usd)}</span></td>
      <td>${size}</td>
      <td class="${up ? 'positive' : 'negative'}">${pnlText}</td>
      <td>${timeAgo(Date.now() / 1000 - Number(position.opened_at || Date.now() / 1000))}</td>
      <td><button class="buy-small sell-position" data-mint="${esc(position.mint)}">Sell</button></td>
    </tr>`;
  }).join('');
  body.querySelectorAll('.sell-position').forEach(button => button.addEventListener('click', () => sell(button.dataset.mint)));
}

function renderMarkets(markets, positions) {
  const body = $('#markets-body');
  const held = new Set(positions.map(position => position.mint));
  const filtered = markets.filter(token => `${token.symbol} ${token.name} ${token.mint}`.toLowerCase().includes(marketFilter));
  if (!filtered.length) {
    body.innerHTML = '<tr><td colspan="6" class="empty-cell">No matching tokens right now. Try another search or rescan.</td></tr>';
    return;
  }
  body.innerHTML = filtered.map(token => {
    const change = Number(token.change_5m_pct || 0);
    const score = token.signal?.score ?? '—';
    const ready = Boolean(token.signal?.eligible);
    const signalTitle = token.signal?.reasons?.join('; ') || (ready ? 'Entry conditions met' : 'Signal not available');
    const flagged = Boolean(token.mint_authority);
    const canBuy = !held.has(token.mint);
    const dexLink = `https://dexscreener.com/solana/${encodeURIComponent(token.mint)}`;
    const age = token.pair_created_at ? `${timeAgo(Date.now() / 1000 - token.pair_created_at)} old` : 'new pair';
    return `<tr>
      <td><div class="asset-cell"><span class="asset-avatar">${esc((token.symbol || 'T').slice(0, 2).toUpperCase())}</span><span class="asset-meta"><strong>${esc(token.symbol || 'TOKEN')}${flagged ? '<span class="risk-flag" title="Mint authority is active">⚑</span>' : ''}</strong><span>${esc(token.name || 'Unknown token')} · <a href="${esc(dexLink)}" target="_blank" rel="noreferrer">${esc(token.dex || 'DEX')}</a></span></span></div></td>
      <td><span class="change-pill ${change >= 0 ? 'change-up' : 'change-down'}">${change >= 0 ? '+' : ''}${num(change, 2)}%</span></td>
      <td>${shortUsd(token.liquidity_usd)}<span class="market-sub">${esc(age)}</span></td>
      <td>${shortUsd(token.volume_5m_usd)}<span class="market-sub">${Number(token.buys_5m || 0)} buys · ${Number(token.sells_5m || 0)} sells</span></td>
      <td><span class="signal-score" title="${esc(signalTitle)}"><span class="signal-bar"><i style="width:${Number.isFinite(Number(score)) ? Math.max(0, Math.min(100, Number(score))) : 0}%"></i></span><span class="signal-number">${esc(score)}</span><span class="signal-state ${ready ? 'ready' : 'watch'}">${ready ? 'READY' : 'WATCH'}</span></span></td>
      <td><button class="buy-small market-buy" data-mint="${esc(token.mint)}" ${canBuy ? '' : 'disabled'}>${canBuy ? 'Buy' : 'Held'}</button></td>
    </tr>`;
  }).join('');
  body.querySelectorAll('.market-buy').forEach(button => button.addEventListener('click', () => buy(button.dataset.mint)));
}

function renderActivity(trades) {
  const list = $('#activity-list');
  if (!trades.length) {
    list.innerHTML = '<div class="empty-activity">Trade fills and bot events will appear here.</div>';
    return;
  }
  list.innerHTML = trades.slice(0, 12).map(trade => {
    const side = trade.side === 'BUY' ? 'BUY' : 'SELL';
    const currency = trade.quote_currency || 'SOL';
    const usdBased = currency === 'USD';
    const text = trade.status === 'uncertain'
      ? `Check ${esc(trade.symbol)} transaction`
      : (side === 'BUY' ? `Bought ${esc(trade.symbol)}` : `Sold ${esc(trade.symbol)}`);
    const tradePnl = usdBased ? Number(trade.pnl_usd || 0) : Number(trade.pnl_sol || 0);
    const solDetail = trade.mode === 'live'
      ? (side === 'BUY'
        ? `<small>~${num(trade.amount_sol, 4)} SOL</small>`
        : `<small>${Number(trade.pnl_sol || 0) >= 0 ? '+' : '−'}${num(Math.abs(Number(trade.pnl_sol || 0)), 4)} SOL</small>`)
      : '';
    const suffix = side === 'BUY'
      ? (usdBased ? `−$${num(trade.amount_usd, 2)}${solDetail}` : `−${num(trade.amount_sol, 3)} SOL`)
      : (usdBased ? `${tradePnl >= 0 ? '+' : '−'}$${num(Math.abs(tradePnl), 2)}${solDetail}` : `${tradePnl >= 0 ? '+' : '−'}${num(Math.abs(Number(trade.pnl_sol || 0)), 3)} SOL`);
    const signature = trade.signature ? ` · <a href="https://solscan.io/tx/${encodeURIComponent(trade.signature)}" target="_blank" rel="noreferrer">view tx ↗</a>` : '';
    const modeLabel = trade.mode === 'paper' && !usdBased ? 'paper · legacy SOL' : trade.mode;
    return `<div class="activity-row"><span class="activity-symbol">${esc((trade.symbol || 'T').slice(0, 1))}</span><span class="activity-copy"><strong>${text}</strong><span>${esc(modeLabel)} · ${esc(trade.note || trade.status)}${signature}</span></span><span class="activity-amount ${side === 'SELL' && tradePnl >= 0 ? 'positive' : ''}">${suffix}</span><time class="activity-time">${timestamp(trade.created_at)}</time></div>`;
  }).join('');
}

function renderEvents(events) {
  const feed = $('#event-feed');
  if (!events.length) {
    feed.innerHTML = '<div class="empty-activity">The engine is ready when you are.</div>';
    return;
  }
  feed.innerHTML = events.slice(0, 8).map(event => `<div class="event-row"><span class="event-mark event-${esc(event.level)}"></span><div><p>${esc(event.message)}</p><time>${timestamp(event.created_at)}</time></div></div>`).join('');
}

function renderChart(closed, mode) {
  if (!closed.length) {
    const baseline = 'M0,80 L800,80';
    $('#chart-line').setAttribute('d', baseline);
    $('#chart-area').setAttribute('d', `${baseline} L800,160 L0,160 Z`);
    $('#chart-dot').setAttribute('cx', '800');
    $('#chart-dot').setAttribute('cy', '80');
    return;
  }
  const values = [0];
  let cumulative = 0;
  closed.slice().reverse().forEach(trade => {
    cumulative += Number(trade.pnl_usd || 0);
    values.push(cumulative);
  });
  const count = Math.min(30, values.length);
  const series = values.slice(-count);
  const min = Math.min(-0.05, ...series);
  const max = Math.max(0.05, ...series);
  const range = max - min || 1;
  const points = series.map((value, index) => {
    const x = series.length <= 1 ? 400 : (index / (series.length - 1)) * 800;
    const y = 150 - ((value - min) / range) * 130;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const path = `M${points.join(' L')}`;
  const last = points[points.length - 1].split(',');
  $('#chart-line').setAttribute('d', path);
  $('#chart-area').setAttribute('d', `${path} L800,160 L0,160 Z`);
  $('#chart-dot').setAttribute('cx', last[0]);
  $('#chart-dot').setAttribute('cy', last[1]);
}

async function toggleEngine() {
  if (!latestState) return;
  try {
    if (latestState.active) {
      await api('/api/bot/stop', { method: 'POST', body: '{}' });
      notify('Engine paused. Open positions remain monitored.');
    } else {
      if (latestState.mode === 'paper') {
        const size = latestState.config.paper_trade_size_usd;
        if (!confirm(`Start autonomous paper trading with a $${num(latestState.paper_balance_usd, 2)} USD account and $${num(size, 2)} USD entries?`)) return;
      } else {
        if (!latestState.wallet.unlocked) throw new Error('Unlock your wallet before starting live trading.');
        const size = latestState.config.live_trade_size_usd;
        if (!confirm(`Start autonomous LIVE trading? It will spend $${num(size, 2)} USD per entry (${solEquivalent(size, latestState.sol_price_usd)}), with up to ${latestState.config.max_live_positions} positions and a $${num(latestState.config.live_wallet_budget_usd, 2)} budget. It will keep $${num(latestState.config.live_fee_reserve_usd, 2)} in SOL for fees and setup.`)) return;
      }
      await api('/api/bot/start', { method: 'POST', body: '{}' });
      notify(`Engine started in ${latestState.mode} mode.`);
    }
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

async function switchMode(mode) {
  try {
    if (mode === 'live') {
      if (!latestState?.wallet?.unlocked) throw new Error('Import and unlock a wallet before switching to live mode.');
      if (!confirm('Enable live trading mode? Swaps will use real SOL and can lose funds.')) {
        $('#mode-select').value = 'paper';
        return;
      }
    }
    await api('/api/mode', { method: 'POST', body: JSON.stringify({ mode }) });
    notify(`Trading mode set to ${mode}.`);
    await refresh();
  } catch (error) {
    $('#mode-select').value = latestState?.mode || 'paper';
    notify(error.message, 'error');
  }
}

async function scan() {
  const buttons = [$('#scan-button'), $('#market-refresh')];
  buttons.forEach(button => button.disabled = true);
  try {
    const result = await api('/api/scan', { method: 'POST', body: '{}' });
    notify(`Scan complete · ${result.count} tokens found.`);
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
  finally { buttons.forEach(button => button.disabled = false); }
}

async function buy(mint) {
  const token = latestState?.markets?.find(item => item.mint === mint);
  const mode = latestState?.mode || 'paper';
  if (!token) return;
  const body = { mint };
  if (mode === 'paper') {
    body.size_usd = Number(latestState.config.paper_trade_size_usd);
    if (!confirm(`Paper buy ${token.symbol} for $${num(body.size_usd, 2)} USD?`)) return;
  } else {
    if (!latestState.wallet.unlocked) { notify('Unlock your wallet before live trading.', 'error'); return; }
    const sizeUsd = Number(latestState.config.live_trade_size_usd);
    if (!confirm(`Buy ${token.symbol} for $${num(sizeUsd, 2)} USD (${solEquivalent(sizeUsd, latestState.sol_price_usd)}) from your live wallet?`)) return;
    body.size_usd = sizeUsd;
  }
  try {
    const result = await api('/api/trade/buy', { method: 'POST', body: JSON.stringify(body) });
    notify(`${mode === 'paper' ? 'Paper' : 'Live'} buy filled · ${token.symbol}.`);
    if (result.signature) notify(`Transaction: ${result.signature}`);
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

async function sell(mint) {
  const position = latestState?.positions?.find(item => item.mint === mint);
  if (!position) return;
  if (position.mode === 'live' && !confirm(`Sell the full ${position.symbol} position from your live wallet?`)) return;
  try {
    const result = await api('/api/trade/sell', { method: 'POST', body: JSON.stringify({ mint }) });
    if (position.mode === 'paper') notify(`Paper position closed · ${result.pnl_usd >= 0 ? '+' : '−'}$${num(Math.abs(result.pnl_usd), 2)} USD.`);
    else notify(`Live position closed · ${result.pnl_usd >= 0 ? '+' : '−'}$${num(Math.abs(result.pnl_usd), 2)} USD (${result.pnl_sol >= 0 ? '+' : '−'}${num(Math.abs(result.pnl_sol), 4)} SOL).`);
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

function openWalletDialog(changeWallet = false) {
  const configured = Boolean(latestState?.wallet?.configured);
  const replacing = configured && changeWallet;
  const modal = $('#wallet-modal');
  modal.dataset.replacing = String(replacing);
  $('#wallet-import-form').classList.toggle('hidden', configured && !replacing);
  $('#wallet-unlock-form').classList.toggle('hidden', !configured || replacing);
  $('#wallet-modal-title').textContent = replacing ? 'Change wallet' : (configured ? 'Unlock wallet' : 'Connect a wallet');
  $('#wallet-modal-copy').textContent = replacing
    ? 'Enter the correct recovery phrase and choose a vault password. The stored wallet will be replaced; Live mode will pause and return to Paper.'
    : 'Your secret is encrypted with a password you choose and stored only in this app’s local database.';
  $('#wallet-import-submit').textContent = replacing ? 'Encrypt & replace wallet' : 'Encrypt & connect';
  if (replacing) {
    $('#wallet-kind').value = 'mnemonic';
    $('#wallet-kind').dispatchEvent(new Event('change'));
  }
  modal.showModal();
  setTimeout(() => (configured && !replacing ? $('#unlock-password') : $('#wallet-secret')).focus(), 50);
}

async function importWallet() {
  const secretField = $('#wallet-secret');
  const payload = {
    kind: $('#wallet-kind').value,
    secret: secretField.value.trim(),
    password: $('#wallet-password').value,
    mnemonic_passphrase: $('#mnemonic-passphrase').value,
    derivation: $('#wallet-derivation').value,
    account_index: Number($('#wallet-account-index').value || 0),
  };
  if (payload.password.length < 10) { notify('Use a vault password with at least 10 characters.', 'error'); return; }
  if (!payload.secret) { notify('Enter a private key or seed phrase.', 'error'); return; }
  const submit = $('#wallet-import-submit'); submit.disabled = true;
  try {
    const result = await api('/api/wallet/import', { method: 'POST', body: JSON.stringify(payload) });
    const replacing = $('#wallet-modal').dataset.replacing === 'true';
    $('#wallet-modal').close();
    notify(`${replacing ? 'Wallet replaced' : 'Wallet encrypted and connected'} · ${shortAddress(result.address)}. Verify this matches the funded wallet.`);
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
  finally {
    submit.disabled = false;
    secretField.value = '';
    $('#wallet-password').value = '';
    $('#mnemonic-passphrase').value = '';
  }
}

async function unlockWallet() {
  const password = $('#unlock-password').value;
  try {
    const result = await api('/api/wallet/unlock', { method: 'POST', body: JSON.stringify({ password }) });
    $('#unlock-password').value = '';
    $('#wallet-modal').close();
    notify(`Wallet unlocked · ${shortAddress(result.address)}.`);
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

function openSettings() {
  const config = latestState?.config || {};
  $('#cfg-paper-size').value = config.paper_trade_size_usd ?? 3;
  $('#cfg-live-size').value = config.live_trade_size_usd ?? 3;
  $('#cfg-positions').value = config.max_positions ?? 5;
  $('#cfg-live-positions').value = config.max_live_positions ?? 4;
  $('#cfg-live-budget').value = config.live_wallet_budget_usd ?? 15;
  $('#cfg-live-reserve').value = config.live_fee_reserve_usd ?? 2;
  $('#cfg-tp').value = config.take_profit_pct ?? 8;
  $('#cfg-sl').value = config.stop_loss_pct ?? 12;
  $('#cfg-hold').value = config.max_hold_minutes ?? 8;
  $('#cfg-paper-loss').value = config.max_daily_loss_usd ?? 5;
  $('#cfg-live-loss').value = config.max_daily_loss_live_usd ?? 50;
  updateLiveEquivalents();
  $('#cfg-liquidity').value = config.min_liquidity_usd ?? 1500;
  $('#cfg-volume').value = config.min_volume_5m_usd ?? 250;
  $('#cfg-ollama-enabled').checked = Boolean(config.ollama_enabled);
  $('#cfg-ollama-url').value = config.ollama_base_url ?? 'http://127.0.0.1:11434';
  $('#cfg-ollama-model').value = config.ollama_model ?? '';
  $('#cfg-ollama-confidence').value = config.ollama_min_confidence ?? 0.65;
  $('#settings-modal').showModal();
}

function updateLiveEquivalents() {
  const price = latestState?.sol_price_usd;
  const size = Number($('#cfg-live-size').value);
  const loss = Number($('#cfg-live-loss').value);
  const budget = Number($('#cfg-live-budget').value);
  const reserve = Number($('#cfg-live-reserve').value);
  $('#live-size-equivalent').textContent = solEquivalent(size, price);
  $('#live-loss-equivalent').textContent = solEquivalent(loss, price);
  $('#live-budget-equivalent').textContent = solEquivalent(budget, price);
  $('#live-reserve-equivalent').textContent = solEquivalent(reserve, price);
}

async function saveSettings() {
  const body = {
    live_trade_size_usd: Number($('#cfg-live-size').value),
    paper_trade_size_usd: Number($('#cfg-paper-size').value),
    max_positions: Number($('#cfg-positions').value),
    max_live_positions: Number($('#cfg-live-positions').value),
    live_wallet_budget_usd: Number($('#cfg-live-budget').value),
    live_fee_reserve_usd: Number($('#cfg-live-reserve').value),
    take_profit_pct: Number($('#cfg-tp').value),
    stop_loss_pct: Number($('#cfg-sl').value),
    max_hold_minutes: Number($('#cfg-hold').value),
    max_daily_loss_live_usd: Number($('#cfg-live-loss').value),
    max_daily_loss_usd: Number($('#cfg-paper-loss').value),
    min_liquidity_usd: Number($('#cfg-liquidity').value),
    min_volume_5m_usd: Number($('#cfg-volume').value),
    ollama_enabled: $('#cfg-ollama-enabled').checked,
    ollama_base_url: $('#cfg-ollama-url').value.trim(),
    ollama_model: $('#cfg-ollama-model').value.trim(),
    ollama_min_confidence: Number($('#cfg-ollama-confidence').value),
  };
  try {
    await api('/api/config', { method: 'POST', body: JSON.stringify(body) });
    $('#settings-modal').close();
    notify('Strategy guardrails saved.');
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

async function checkOllama() {
  try {
    const result = await api('/api/ollama/status');
    const message = !result.ok ? result.error
      : result.configured_model && !result.configured_model_available
        ? `Connected, but model ${result.configured_model} is not installed. Available: ${result.models.join(', ') || 'none'}.`
        : `Ollama connected; ${result.models.length} model(s) available.`;
    notify(message, result.ok && (!result.configured_model || result.configured_model_available) ? '' : 'error');
  } catch (error) { notify(error.message, 'error'); }
}

async function setupJupiterKey() {
  try {
    const result = await api('/api/integrations/jupiter-key', { method: 'POST', body: JSON.stringify({ api_key: $('#jupiter-key-input').value.trim() }) });
    $('#jupiter-key-input').value = '';
    $('#api-key-modal').close();
    notify(result.configured ? 'Jupiter key active for this session.' : 'Jupiter key cleared.');
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

async function resetPaperBalance() {
  if (!latestState || latestState.mode !== 'paper') return;
  const target = Number(latestState.config.paper_start_balance_usd ?? 15);
  if (!confirm(`Reset the Paper balance to $${num(target, 2)}? Closed trade history will be kept.`)) return;
  try {
    const result = await api('/api/paper/reset', { method: 'POST', body: '{}' });
    notify(`Paper balance reset to $${num(result.balance_usd, 2)}. Session P&L, Closed Trades, Win Rate, and chart reset. Trade history kept.`);
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
}

function updateClock() {
  const now = new Date();
  $('#local-date').textContent = now.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
  $('#local-time').textContent = now.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

$('#engine-toggle').addEventListener('click', toggleEngine);
$('#mode-select').addEventListener('change', event => switchMode(event.target.value));
$('#scan-button').addEventListener('click', scan);
$('#market-refresh').addEventListener('click', scan);
$('#refresh-button').addEventListener('click', () => refresh(true));
$('#market-search').addEventListener('input', event => { marketFilter = event.target.value.trim().toLowerCase(); if (latestState) renderMarkets(latestState.markets || [], latestState.positions || []); });
$('#settings-open').addEventListener('click', openSettings);
$('#settings-edit').addEventListener('click', openSettings);
$('#settings-save').addEventListener('click', saveSettings);
$('#ollama-check').addEventListener('click', checkOllama);
$('#paper-reset').addEventListener('click', resetPaperBalance);
$('#cfg-live-size').addEventListener('input', updateLiveEquivalents);
$('#cfg-live-loss').addEventListener('input', updateLiveEquivalents);
$('#cfg-live-budget').addEventListener('input', updateLiveEquivalents);
$('#cfg-live-reserve').addEventListener('input', updateLiveEquivalents);
$('#wallet-import-open').addEventListener('click', openWalletDialog);
$('#wallet-avatar').addEventListener('click', openWalletDialog);
$('#wallet-change').addEventListener('click', () => {
  if (!confirm('Replace the stored wallet? The app will pause Live mode, and you should verify the new address before trading.')) return;
  openWalletDialog(true);
});
$('#wallet-import-submit').addEventListener('click', importWallet);
$('#wallet-unlock-submit').addEventListener('click', unlockWallet);
$('#wallet-kind').addEventListener('change', event => {
  const mnemonic = event.target.value === 'mnemonic';
  $('#wallet-secret').placeholder = mnemonic ? 'Enter your 12 or 24 word recovery phrase' : 'Paste your private key';
  $('#wallet-secret').previousElementSibling.textContent = mnemonic ? 'Seed phrase' : 'Private key';
  $('#mnemonic-passphrase-wrap').classList.toggle('hidden', !mnemonic);
  $('#mnemonic-derivation-wrap').classList.toggle('hidden', !mnemonic);
});
$('#wallet-balance-refresh').addEventListener('click', async () => {
  const button = $('#wallet-balance-refresh'); button.disabled = true;
  try { await api('/api/wallet/refresh-balance', { method: 'POST', body: '{}' }); await refresh(); notify('Native SOL balance refreshed.'); }
  catch (error) { notify(error.message, 'error'); await refresh(); }
  finally { button.disabled = false; }
});
$('#wallet-lock').addEventListener('click', async () => {
  try { await api('/api/wallet/lock', { method: 'POST', body: '{}' }); notify('Wallet locked in memory.'); await refresh(); }
  catch (error) { notify(error.message, 'error'); }
});
$('#wallet-remove').addEventListener('click', async () => {
  if (!confirm('Remove the encrypted wallet from this device? This does not affect the on-chain wallet.')) return;
  try { await api('/api/wallet', { method: 'DELETE' }); notify('Local wallet removed.'); await refresh(); }
  catch (error) { notify(error.message, 'error'); }
});
$('#copy-address').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText(latestState.wallet.address); notify('Wallet address copied.'); }
  catch { notify('Clipboard access is unavailable in this browser.', 'error'); }
});
$('#api-key-open').addEventListener('click', () => $('#api-key-modal').showModal());
$('#jupiter-key-save').addEventListener('click', setupJupiterKey);
$('#flatten-button').addEventListener('click', async () => {
  if (!latestState?.positions?.length) { notify('There are no open positions.'); return; }
  if (!confirm(`Sell all ${latestState.positions.length} open position${latestState.positions.length === 1 ? '' : 's'} and pause the engine?`)) return;
  try {
    const result = await api('/api/trade/flatten', { method: 'POST', body: '{}' });
    notify(`Flatten finished · ${result.closed} closed${result.errors.length ? ` · ${result.errors.length} waiting` : ''}.`, result.errors.length ? 'warning' : '');
    await refresh();
  } catch (error) { notify(error.message, 'error'); }
});
document.querySelectorAll('.nav-item').forEach(item => item.addEventListener('click', () => {
  document.querySelectorAll('.nav-item').forEach(link => link.classList.toggle('active', link === item));
}));

updateClock();
setInterval(updateClock, 15_000);
refresh(true);
setInterval(() => refresh(false), 12_000);
