(() => {
  'use strict';

  const ACTIVE_ACCOUNT_STORAGE_KEY = 'lol_history_active_puuid';
  const CLIENT_ASSET_VERSION =
    document.querySelector('meta[name="app-asset-version"]')?.getAttribute('content') || '';

  const state = {
    accounts: [],
    activePuuid: null,
    overview: null,
    liveCooldownSeconds: 8,
    liveCooldownUntilByPuuid: new Map(), // puuid -> epoch ms when cooldown expires
    cooldownTickTimer: null,
    switchSeq: 0,
    encounters: {
      search: '',
      relation: 'all',
      minGames: 2,
      nickChanged: false,
      queue: 'all',
      sort: 'games_desc',
      limit: 100,
      offset: 0,
      total: 0,
      items: [],
    },
    expandedPuuids: new Map(), // player puuid -> detail data
    syncPollTimer: null,
    liveTimerInterval: null,
    liveBaseLengthSec: 0,
    liveFetchedAtMs: 0,
    lastKnownMatchCountByPuuid: new Map(),
    isPreviewMode: false,
    searchDebounce: null,
    pendingRemoveAccount: null,
  };

  const els = {
    accountTabs: document.getElementById('accountTabs'),
    addAccountBtn: document.getElementById('addAccountBtn'),
    syncIndicatorText: document.getElementById('syncIndicatorText'),
    syncStatusDot: document.getElementById('syncStatusDot'),
    refreshAllBtn: document.getElementById('refreshAllBtn'),
    refreshIcon: document.getElementById('refreshIcon'),
    apiKeyBanner: document.getElementById('apiKeyBanner'),
    apiKeyBannerDetail: document.getElementById('apiKeyBannerDetail'),
    syncProgressBar: document.getElementById('syncProgressBar'),
    syncPhaseLabel: document.getElementById('syncPhaseLabel'),
    syncProgressMeta: document.getElementById('syncProgressMeta'),
    syncProgressFill: document.getElementById('syncProgressFill'),
    syncProgressFoot: document.getElementById('syncProgressFoot'),
    liveContainer: document.getElementById('liveContainer'),
    previewNotice: document.getElementById('previewNotice'),
    previewNoticeText: document.getElementById('previewNoticeText'),
    previewLobbyBtn: document.getElementById('previewLobbyBtn'),
    exitPreviewBtn: document.getElementById('exitPreviewBtn'),
    checkLiveBtn: document.getElementById('checkLiveBtn'),
    statTotalMatches: document.getElementById('statTotalMatches'),
    statDateRange: document.getElementById('statDateRange'),
    statRecord: document.getElementById('statRecord'),
    statWinRate: document.getElementById('statWinRate'),
    statUniquePlayers: document.getElementById('statUniquePlayers'),
    statRepeatPlayers: document.getElementById('statRepeatPlayers'),
    statMostEncountered: document.getElementById('statMostEncountered'),
    statNickChanged: document.getElementById('statNickChanged'),
    runBackfillBtn: document.getElementById('runBackfillBtn'),
    resultsCount: document.getElementById('resultsCount'),
    searchInput: document.getElementById('searchInput'),
    queueFilterSelect: document.getElementById('queueFilterSelect'),
    sortSelect: document.getElementById('sortSelect'),
    filterChips: document.getElementById('filterChips'),
    includeSingleToggle: document.getElementById('includeSingleToggle'),
    encountersBody: document.getElementById('encountersBody'),
    paginationRow: document.getElementById('paginationRow'),
    loadMoreBtn: document.getElementById('loadMoreBtn'),
    footerMeta: document.getElementById('footerMeta'),
    // Add Account modal
    addAccountModal: document.getElementById('addAccountModal'),
    closeAddAccountModal: document.getElementById('closeAddAccountModal'),
    cancelAddAccountBtn: document.getElementById('cancelAddAccountBtn'),
    addAccountForm: document.getElementById('addAccountForm'),
    addGameName: document.getElementById('addGameName'),
    addTagLine: document.getElementById('addTagLine'),
    addPlatform: document.getElementById('addPlatform'),
    addAccountFeedback: document.getElementById('addAccountFeedback'),
    saveAddAccountBtn: document.getElementById('saveAddAccountBtn'),
    // Remove Account modal
    removeAccountModal: document.getElementById('removeAccountModal'),
    closeRemoveAccountModal: document.getElementById('closeRemoveAccountModal'),
    cancelRemoveAccountBtn: document.getElementById('cancelRemoveAccountBtn'),
    confirmRemoveAccountBtn: document.getElementById('confirmRemoveAccountBtn'),
    removeAccountCopy: document.getElementById('removeAccountCopy'),
    removeAccountFeedback: document.getElementById('removeAccountFeedback'),
    // Match Scoreboard modal
    matchDetailModal: document.getElementById('matchDetailModal'),
    closeMatchDetailModal: document.getElementById('closeMatchDetailModal'),
    matchDetailTitle: document.getElementById('matchDetailTitle'),
    matchDetailMeta: document.getElementById('matchDetailMeta'),
    matchDetailBody: document.getElementById('matchDetailBody'),
    toastRegion: document.getElementById('toastRegion'),
  };

  /* -------------------- Helpers -------------------- */

  function esc(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatNum(val) {
    return Number(val || 0).toLocaleString('en-US');
  }

  function ordinal(n) {
    const num = Math.floor(Number(n) || 0);
    const mod100 = num % 100;
    if (mod100 >= 11 && mod100 <= 13) return `${num}th`;
    const mod10 = num % 10;
    if (mod10 === 1) return `${num}st`;
    if (mod10 === 2) return `${num}nd`;
    if (mod10 === 3) return `${num}rd`;
    return `${num}th`;
  }

  function perfScoreClass(score) {
    const n = Number(score || 0);
    if (n >= 7.0) return 'high';
    if (n >= 4.5) return 'mid';
    return 'low';
  }

  function renderPerfTagBadge(tag, label) {
    const t = String(tag || '').toLowerCase();
    if (!t || t === 'normal') return '';
    const text = label || (t === 'mvp' ? 'MVP · Carry' : t === 'ace' ? 'ACE' : t === 'feed' ? 'Feed' : t === 'carry' ? 'Good Game' : '');
    if (!text) return '';
    const cls = t === 'mvp' ? 'badge-mvp' : t === 'ace' ? 'badge-ace' : t === 'feed' ? 'badge-feed' : 'badge-carry';
    return `<span class="badge ${cls}">${esc(text)}</span>`;
  }

  const ROLE_LABELS = {
    TOP: 'Top',
    JUNGLE: 'Jungle',
    MIDDLE: 'Mid',
    BOTTOM: 'ADC',
    UTILITY: 'Support',
  };

  const ROLE_ALIAS_MAP = {
    TOP: 'TOP',
    JUNGLE: 'JUNGLE',
    JGL: 'JUNGLE',
    JG: 'JUNGLE',
    MIDDLE: 'MIDDLE',
    MID: 'MIDDLE',
    BOTTOM: 'BOTTOM',
    BOT: 'BOTTOM',
    ADC: 'BOTTOM',
    UTILITY: 'UTILITY',
    SUP: 'UTILITY',
    SUPPORT: 'UTILITY',
  };

  function normalizeRoleCode(raw) {
    const cleaned = String(raw || '').trim().toUpperCase();
    return ROLE_ALIAS_MAP[cleaned] || '';
  }

  function renderRoleIcon(role, { size = 'sm', estimated = false, extraTitle = '' } = {}) {
    const code = normalizeRoleCode(role);
    if (!code) return '';
    const label = ROLE_LABELS[code] || code;
    const tip = `${estimated ? 'Estimated Role' : 'Role'}: ${label}${extraTitle ? ' · ' + extraTitle : ''}`;
    let svgBody = '';
    if (code === 'TOP') {
      svgBody =
        '<path d="M4 4h12l-2.6 2.6H6.6v6.8L4 16V4z" fill="currentColor"/>' +
        '<path d="M20 20H8l2.6-2.6h6.8v-6.8L20 8v12z" fill="currentColor" opacity="0.28"/>' +
        '<rect x="10.2" y="10.2" width="3.6" height="3.6" rx="0.5" fill="currentColor" opacity="0.28"/>';
    } else if (code === 'JUNGLE') {
      svgBody =
        '<path d="M12 3.2c-1.8 2.4-2.5 5.4-1.8 8.3l1.8 4.4 1.8-4.4c.7-2.9 0-5.9-1.8-8.3z" fill="currentColor"/>' +
        '<path d="M4.2 8.2c2.8.8 5 3.1 6.1 6.1l.9 2.9-2.8-.8c-2.5-1.1-4.1-4.2-4.2-8.2z" fill="currentColor"/>' +
        '<path d="M19.8 8.2c-2.8.8-5 3.1-6.1 6.1l-.9 2.9 2.8-.8c2.5-1.1 4.1-4.2 4.2-8.2z" fill="currentColor"/>' +
        '<path d="M10.4 18.2h3.2L12 21l-1.6-2.8z" fill="currentColor"/>';
    } else if (code === 'MIDDLE') {
      svgBody =
        '<path d="M4 4h8L9.4 6.6H6.6v2.8L4 12V4z" fill="currentColor" opacity="0.28"/>' +
        '<path d="M20 20h-8l2.6-2.6h2.8v-2.8L20 12v8z" fill="currentColor" opacity="0.28"/>' +
        '<path d="M17.2 4H20v2.8L6.8 20H4v-2.8L17.2 4z" fill="currentColor"/>';
    } else if (code === 'BOTTOM') {
      svgBody =
        '<path d="M4 4h12l-2.6 2.6H6.6v6.8L4 16V4z" fill="currentColor" opacity="0.28"/>' +
        '<path d="M20 20H8l2.6-2.6h6.8v-6.8L20 8v12z" fill="currentColor"/>' +
        '<rect x="10.2" y="10.2" width="3.6" height="3.6" rx="0.5" fill="currentColor" opacity="0.28"/>';
    } else {
      svgBody =
        '<path d="M12 3.8l2.2 2.9L12 9.6 9.8 6.7 12 3.8z" fill="currentColor"/>' +
        '<path d="M3.2 8.2h6.4l1.1 2.2-3.3 1.4-2.1-1.3-2.1-2.3z" fill="currentColor"/>' +
        '<path d="M20.8 8.2h-6.4l-1.1 2.2 3.3 1.4 2.1-1.3 2.1-2.3z" fill="currentColor"/>' +
        '<path d="M12 11.2l3.1 1.4-1.3 4.8L12 20.6l-1.8-3.2-1.3-4.8 3.1-1.4z" fill="currentColor"/>';
    }
    return `<span class="role-icon-sq role-${code.toLowerCase()} size-${size}${estimated ? ' is-estimated' : ''}" title="${esc(tip)}" aria-label="${esc(label)}"><svg viewBox="0 0 24 24" aria-hidden="true">${svgBody}</svg></span>`;
  }

  function formatDate(ms) {
    if (!ms) return '—';
    const d = new Date(Number(ms));
    return d.toLocaleDateString('en-US', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
    });
  }

  function formatDateTime(ms) {
    if (!ms) return '—';
    const d = new Date(Number(ms));
    return d.toLocaleString('en-US', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${String(r).padStart(2, '0')}`;
  }

  function formatEta(sec) {
    if (sec === null || sec === undefined) return '';
    const s = Math.max(0, Math.floor(Number(sec)));
    if (s <= 0) return 'Almost done';
    if (s < 60) return `~${s}s left`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `~${m}m ${rem}s left`;
  }

  function showToast(message, type = 'ok') {
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = message;
    els.toastRegion.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  function activeAccountQuery(paramName = 'puuid') {
    return state.activePuuid ? `${paramName}=${encodeURIComponent(state.activePuuid)}` : '';
  }

  function appendPuuidParam(url, paramName = 'puuid') {
    const qp = activeAccountQuery(paramName);
    if (!qp) return url;
    return url + (url.includes('?') ? '&' : '?') + qp;
  }

  function stopLiveClock() {
    if (state.liveTimerInterval) {
      clearInterval(state.liveTimerInterval);
      state.liveTimerInterval = null;
    }
  }

  function startLiveClock(initialSeconds) {
    stopLiveClock();
    state.liveBaseLengthSec = Math.max(0, Number(initialSeconds) || 0);
    state.liveFetchedAtMs = Date.now();
    const tick = () => {
      const clockEl = document.getElementById('liveMatchClock');
      if (!clockEl) return;
      const elapsed = Math.floor((Date.now() - state.liveFetchedAtMs) / 1000);
      clockEl.textContent = formatDuration(state.liveBaseLengthSec + elapsed);
    };
    tick();
    state.liveTimerInterval = setInterval(tick, 1000);
  }

  /* -------------------- Live Cooldown Timer -------------------- */

  function getActiveCooldownRemainingSec() {
    if (!state.activePuuid) return 0;
    const until = state.liveCooldownUntilByPuuid.get(state.activePuuid) || 0;
    return Math.max(0, Math.ceil((until - Date.now()) / 1000));
  }

  function setAccountCooldown(puuid, remainingSec) {
    if (!puuid) return;
    if (remainingSec > 0) {
      state.liveCooldownUntilByPuuid.set(puuid, Date.now() + remainingSec * 1000);
    } else {
      state.liveCooldownUntilByPuuid.delete(puuid);
    }
    renderCooldownButton();
    ensureCooldownTicker();
  }

  function renderCooldownButton() {
    const rem = getActiveCooldownRemainingSec();
    if (rem > 0) {
      els.checkLiveBtn.disabled = true;
      els.checkLiveBtn.textContent = `Check Lobby (${rem}s)`;
    } else {
      els.checkLiveBtn.disabled = false;
      els.checkLiveBtn.textContent = 'Check Lobby';
    }
  }

  function ensureCooldownTicker() {
    if (state.cooldownTickTimer) return;
    state.cooldownTickTimer = setInterval(() => {
      const now = Date.now();
      let anyActive = false;
      for (const [puuid, until] of state.liveCooldownUntilByPuuid.entries()) {
        if (until <= now) {
          state.liveCooldownUntilByPuuid.delete(puuid);
        } else {
          anyActive = true;
        }
      }
      renderCooldownButton();
      if (!anyActive) {
        clearInterval(state.cooldownTickTimer);
        state.cooldownTickTimer = null;
      }
    }, 300);
  }

  /* -------------------- Account Tabs -------------------- */

  function renderAccountTabs() {
    const accounts = state.accounts || [];
    if (!accounts.length) {
      els.accountTabs.innerHTML = `
        <div class="account-tab active">
          <span class="tab-label">No accounts</span>
        </div>
      `;
      return;
    }

    const canClose = accounts.length > 1;
    els.accountTabs.innerHTML = accounts.map((acc) => {
      const isActive = acc.puuid === state.activePuuid;
      const isSyncing = Boolean(acc.sync?.is_running) || ['discovering', 'backfilling', 'incremental', 'queued'].includes(acc.sync?.state);
      const syncDot = isSyncing ? `<span class="tab-sync-dot" title="${esc(acc.sync?.phase_label || 'Syncing')}"></span>` : '';
      const closeBtn = canClose
        ? `<button type="button" class="tab-close-btn" data-close-puuid="${esc(acc.puuid)}" title="Close ${esc(acc.riot_id)} tab" aria-label="Close ${esc(acc.riot_id)} tab">&times;</button>`
        : '';
      return `
        <div
          class="account-tab ${isActive ? 'active' : ''}"
          role="tab"
          aria-selected="${isActive ? 'true' : 'false'}"
          tabindex="0"
          data-tab-puuid="${esc(acc.puuid)}"
          title="${esc(acc.riot_id)} (${esc(acc.platform.toUpperCase())}) · ${acc.match_count ?? 0} ${acc.match_count === 1 ? 'match' : 'matches'}"
        >
          ${syncDot}
          <span class="tab-label">${esc(acc.riot_id)}</span>
          <span class="account-region">${esc(acc.platform.toUpperCase())}</span>
          ${closeBtn}
        </div>
      `;
    }).join('');

    els.accountTabs.querySelectorAll('[data-tab-puuid]').forEach((tabEl) => {
      const targetPuuid = tabEl.dataset.tabPuuid;
      tabEl.addEventListener('click', (e) => {
        if (e.target.closest('[data-close-puuid]')) return;
        switchAccount(targetPuuid);
      });
      tabEl.addEventListener('keydown', (e) => {
        if ((e.key === 'Enter' || e.key === ' ') && !e.target.closest('[data-close-puuid]')) {
          e.preventDefault();
          switchAccount(targetPuuid);
        }
      });
    });

    els.accountTabs.querySelectorAll('[data-close-puuid]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const puuid = btn.dataset.closePuuid;
        const found = state.accounts.find((a) => a.puuid === puuid);
        if (found) openRemoveAccountModal(found);
      });
    });
  }

  async function switchAccount(puuid) {
    if (!puuid || puuid === state.activePuuid) return;
    state.activePuuid = puuid;
    try {
      localStorage.setItem(ACTIVE_ACCOUNT_STORAGE_KEY, puuid);
    } catch {
      // Ignore storage errors
    }

    state.switchSeq += 1;
    const seq = state.switchSeq;
    state.isPreviewMode = false;
    state.expandedPuuids.clear();
    state.encounters.offset = 0;

    renderAccountTabs();
    renderCooldownButton();

    els.liveContainer.innerHTML = `
      <div class="state-panel loading-state">
        <span class="mini-spinner" aria-hidden="true"></span>
        <span>Loading active account data…</span>
      </div>
    `;
    els.encountersBody.innerHTML = `<tr><td colspan="8" class="table-empty">Loading data…</td></tr>`;

    await loadOverview(seq).catch(() => {});
    if (seq !== state.switchSeq) return;
    await Promise.allSettled([
      loadEncounters(true, seq),
      checkLiveGame(true, seq),
    ]);
  }

  /* -------------------- Overview & Sync -------------------- */

  async function loadOverview(seq = state.switchSeq) {
    const data = await apiFetch(appendPuuidParam('/api/overview'));
    if (seq !== state.switchSeq) return;
    if (data.asset_version && CLIENT_ASSET_VERSION && data.asset_version !== CLIENT_ASSET_VERSION) {
      try {
        if (sessionStorage.getItem('lol_asset_reload') !== data.asset_version) {
          sessionStorage.setItem('lol_asset_reload', data.asset_version);
          window.location.reload();
          return;
        }
      } catch {}
    }

    state.overview = data;
    if (Array.isArray(data.accounts)) {
      state.accounts = data.accounts;
    }
    if (data.live_cooldown_seconds) {
      state.liveCooldownSeconds = data.live_cooldown_seconds;
    }
    if (data.account?.puuid && (!state.activePuuid || !state.accounts.some((a) => a.puuid === state.activePuuid))) {
      state.activePuuid = data.account.puuid;
      try {
        localStorage.setItem(ACTIVE_ACCOUNT_STORAGE_KEY, state.activePuuid);
      } catch {}
    }

    const riotId = data.account?.riot_id || 'JitanX#SFO';
    document.title = `LoL Encounter & Live Lobby Tracker — ${riotId}`;
    els.footerMeta.textContent = `Data Dragon ${data.ddragon_version || '—'}`;
    renderAccountTabs();

    const s = data.stats || {};
    els.statTotalMatches.textContent = String(s.total_matches ?? 0);
    if (s.oldest_match_at && s.newest_match_at) {
      els.statDateRange.textContent = `${formatDate(s.oldest_match_at)} — ${formatDate(s.newest_match_at)}`;
    } else {
      els.statDateRange.textContent = 'No matches yet';
    }

    els.statRecord.textContent = `${s.wins ?? 0}W - ${s.losses ?? 0}L`;
    els.statWinRate.textContent = `${s.win_rate ?? 0}% win rate${s.remakes ? ` (${s.remakes} remake)` : ''}`;
    els.statUniquePlayers.textContent = String(s.unique_players ?? 0);
    els.statRepeatPlayers.textContent = String(s.repeat_players ?? 0);
    if (s.most_encountered) {
      els.statMostEncountered.textContent = `Most met: ${s.most_encountered.riot_id} (${s.most_encountered.count} games)`;
    } else {
      els.statMostEncountered.textContent = 'Most encountered';
    }
    els.statNickChanged.textContent = String(s.nick_changed_players ?? 0);

    applySyncState(data.sync, state.accounts.some((a) => a.sync?.is_running));
  }

  function applySyncState(sync, anyAccountBusy = false) {
    if (!sync) return;
    const st = sync.state || 'idle';
    const isActiveBusy = Boolean(sync.is_running) || ['discovering', 'backfilling', 'incremental', 'queued'].includes(st);
    const isKeyProblem = ['api_key_expired', 'unconfigured'].includes(st);

    els.syncStatusDot.className = 'status-dot ' + (isKeyProblem || st === 'error' ? 'error' : isActiveBusy ? 'busy' : 'ok');
    if (isKeyProblem) {
      els.syncIndicatorText.textContent = 'API Connection Error';
      els.apiKeyBanner.classList.remove('hidden');
      if (sync.last_error) {
        els.apiKeyBannerDetail.textContent = sync.last_error;
      }
    } else {
      els.apiKeyBanner.classList.add('hidden');
      els.syncIndicatorText.textContent = isActiveBusy
        ? (sync.rate_limit_wait_sec > 0 ? `Rate limit (${sync.rate_limit_wait_sec}s)` : (st === 'queued' ? 'Queued…' : 'Syncing…'))
        : `${sync.total_in_db ?? 0} matches archived`;
    }

    if (isActiveBusy || sync.rate_limit_wait_sec > 0) {
      els.syncProgressBar.classList.remove('hidden');
      els.syncPhaseLabel.textContent = `${sync.my_riot_id ? `${sync.my_riot_id} · ` : ''}${sync.phase_label || 'Sync in progress…'}`;
      const total = sync.total_discovered || 0;
      const done = total ? Math.max(0, total - (sync.remaining || 0)) : sync.total_in_db || 0;
      els.syncProgressMeta.textContent = total
        ? `${done} / ${total} matches (${sync.progress_pct ?? 0}%)`
        : `${sync.total_in_db ?? 0} matches in DB`;
      els.syncProgressFill.style.width = `${Math.min(100, Math.max(2, Number(sync.progress_pct) || 0))}%`;
      els.syncProgressFoot.innerHTML = `
        <span>Downloaded: <strong>+${sync.fetched_this_run ?? 0}</strong> · Remaining: <strong>${sync.remaining ?? 0}</strong></span>
        <span class="mono">${sync.rate_limit_wait_sec > 0 ? `429 Retry-After: ${sync.rate_limit_wait_sec}s` : formatEta(sync.eta_seconds)}</span>
      `;
    } else {
      els.syncProgressBar.classList.add('hidden');
    }

    if (isActiveBusy || anyAccountBusy || sync.rate_limit_wait_sec > 0) {
      ensureSyncPolling();
    } else {
      stopSyncPolling();
    }

    const puuid = sync.my_puuid || state.activePuuid;
    if (puuid) {
      const prevCount = state.lastKnownMatchCountByPuuid.get(puuid);
      const curCount = sync.total_in_db ?? 0;
      if (prevCount !== undefined && curCount > prevCount && puuid === state.activePuuid) {
        loadEncounters(false);
      }
      state.lastKnownMatchCountByPuuid.set(puuid, curCount);
    }
  }

  function ensureSyncPolling() {
    if (state.syncPollTimer) return;
    state.syncPollTimer = setInterval(async () => {
      try {
        const res = await apiFetch(appendPuuidParam('/api/sync/status'));
        if (Array.isArray(res.accounts)) {
          state.accounts = res.accounts;
          renderAccountTabs();
        }
        applySyncState(res, Boolean(res.any_running));
        if (!res.any_running && !res.is_running && !['discovering', 'backfilling', 'incremental', 'queued'].includes(res.state)) {
          stopSyncPolling();
          await loadOverview();
          await loadEncounters(false);
        }
      } catch {
        // Ignore transient poll hiccups
      }
    }, 1500);
  }

  function stopSyncPolling() {
    if (state.syncPollTimer) {
      clearInterval(state.syncPollTimer);
      state.syncPollTimer = null;
    }
  }

  /* -------------------- Live Game Lobby Scanner -------------------- */

  function renderMatchHistoryTable(matches, focusPuuid = '') {
    if (!matches || !matches.length) {
      return '<div class="old-nicks">No previous match records found.</div>';
    }
    const rows = matches.map((m) => {
      const relationBadge = m.same_team
        ? '<span class="badge badge-ally">Same Team</span>'
        : '<span class="badge badge-enemy">Enemy</span>';
      const resultBadge = m.is_remake
        ? '<span class="badge badge-remake">Remake</span>'
        : (m.my_win
          ? '<span class="badge badge-win">Victory</span>'
          : '<span class="badge badge-loss">Defeat</span>');
      const kda = `${m.their_kills}/${m.their_deaths}/${m.their_assists}`;
      const myKda = `${m.my_kills}/${m.my_deaths}/${m.my_assists}`;
      const pScore = Number(m.their_perf_score ?? 0);
      const perfPill = pScore > 0
        ? `<span class="perf-pill ${perfScoreClass(pScore)}">${pScore.toFixed(1)}</span>`
        : '';
      const tagBadge = renderPerfTagBadge(m.their_perf_tag, m.their_perf_label);
      return `
        <tr class="history-row-clickable ${m.is_remake ? 'row-remake' : m.my_win ? 'row-win' : 'row-loss'}" data-match-id="${esc(m.match_id)}" data-focus-puuid="${esc(focusPuuid)}" title="Open 10-player scoreboard">
          <td class="mono">${esc(formatDateTime(m.game_creation))}</td>
          <td class="mono">${esc(formatDuration(m.game_duration))}</td>
          <td>${esc(m.queue_label)}</td>
          <td>${relationBadge}</td>
          <td>
            <span class="champ-cell">
              ${renderRoleIcon(m.their_position, { size: 'sm' })}
              ${m.their_champion_icon ? `<img class="champ-icon-sm" src="${esc(m.their_champion_icon)}" alt="${esc(m.their_champion_display)}" loading="lazy" />` : ''}
              <span>${esc(m.their_champion_display || m.their_champion_name)}</span>
            </span>
          </td>
          <td class="mono">${esc(kda)}</td>
          <td>
            <span class="history-perf-cell">
              ${perfPill}
              ${tagBadge}
            </span>
          </td>
          <td>
            <span class="champ-cell">
              ${renderRoleIcon(m.my_position, { size: 'sm' })}
              ${m.my_champion_icon ? `<img class="champ-icon-sm" src="${esc(m.my_champion_icon)}" alt="${esc(m.my_champion_display)}" loading="lazy" />` : ''}
              <span class="mono" style="color:var(--text-muted)">${esc(myKda)}</span>
            </span>
          </td>
          <td>
            ${resultBadge}
            <span class="row-detail-hint">Details →</span>
          </td>
        </tr>
      `;
    }).join('');

    return `
      <div class="history-table-wrap">
        <table class="history-table">
          <thead>
            <tr>
              <th>Date</th>
              <th>Duration</th>
              <th>Mode</th>
              <th>Relation</th>
              <th>Their Champ</th>
              <th>KDA</th>
              <th>Performance</th>
              <th>My Game</th>
              <th>Result</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `;
  }

  function currentLiveClockHtml(isPreview) {
    if (isPreview) return '';
    const elapsed = Math.max(0, Math.floor((Date.now() - state.liveFetchedAtMs) / 1000));
    const current = Math.max(0, state.liveBaseLengthSec + elapsed);
    return ` · <span class="live-clock" id="liveMatchClock">${esc(formatDuration(current))}</span>`;
  }

  function renderRecognizedAlertsHtml(recognized) {
    if (!recognized || recognized.length === 0) return '';
    return `
        <div class="alerts-section">
          <h3 class="alerts-heading">Recognized Player Alerts</h3>
          ${recognized.map((p) => {
            const enc = p.encounter;
            const teamCls = p.team_id === 100 ? 'badge-blue' : 'badge-red';
            const scoreCls = enc.my_wins > enc.my_losses ? 'positive' : enc.my_losses > enc.my_wins ? 'negative' : '';
            const oldNicksHtml = enc.previous_names && enc.previous_names.length
              ? `<span class="old-nicks">(formerly: ${esc(enc.previous_names.join(', '))})</span>`
              : '';
            const nthLabel = `${ordinal(enc.next_encounter_number)} Encounter`;
            const avgScore = Number(enc.avg_perf_score ?? 0);
            const avgKdaText = enc.avg_kills !== undefined
              ? `Avg. ${enc.avg_kills}/${enc.avg_deaths}/${enc.avg_assists} · `
              : '';
            const avgScorePill = avgScore > 0
              ? `<span class="perf-pill ${perfScoreClass(avgScore)}" title="Player's average performance score">Score ${avgScore.toFixed(1)}</span>`
              : '';
            return `
              <article class="encounter-alert-card" data-alert-puuid="${esc(p.puuid)}">
                <div class="alert-card-head">
                  <div class="alert-player-block">
                    ${p.champion_icon ? `<img class="champ-avatar-lg" src="${esc(p.champion_icon)}" alt="${esc(p.champion_name)}" />` : ''}
                    <div class="alert-player-name">
                      <div class="alert-player-title">
                        <strong>${esc(p.riot_id)}</strong>
                        <span class="badge ${teamCls}">${esc(p.team_label)}</span>
                        ${oldNicksHtml}
                      </div>
                      <span style="font-size:12px;color:var(--text-muted)">
                        Champion: <strong style="color:var(--text)">${esc(p.champion_name)}</strong>
                        · ${esc(avgKdaText)}History: ${enc.same_team_count}× same team, ${enc.enemy_team_count}× enemy
                      </span>
                    </div>
                  </div>
                  <div class="alert-kpis">
                    ${avgScorePill}
                    <span class="encounter-nth">${esc(nthLabel)}</span>
                    <span class="score-pill ${scoreCls}">${enc.my_wins}W - ${enc.my_losses}L</span>
                  </div>
                </div>
                ${renderMatchHistoryTable(enc.matches, p.puuid)}
              </article>
            `;
          }).join('')}
        </div>
      `;
  }

  function renderActiveLobby(data) {
    stopLiveClock();

    if (data.is_preview) {
      els.previewNotice.classList.remove('hidden');
      els.exitPreviewBtn.classList.remove('hidden');
      els.previewLobbyBtn.classList.add('hidden');
      const resLabel = data.preview_match_result ? 'Victory' : 'Defeat';
      els.previewNoticeText.textContent = `Not a live match — simulating ${data.queue_label} (${resLabel}) from ${formatDateTime(data.preview_match_creation)}. Other players were checked against all prior games.`;
    } else {
      els.previewNotice.classList.add('hidden');
      els.exitPreviewBtn.classList.add('hidden');
      els.previewLobbyBtn.classList.remove('hidden');
    }

    state.lastLobby = data;
    if (!data.is_preview) {
      startLiveClock(data.game_length);
      // Auto-start the 5v5 Blitz analysis immediately with zero classic-lobby flash.
      const gameKey = data.account_puuid + ':' + data.game_id;
      if (state.autoAnalyzedGame !== gameKey) {
        state.autoAnalyzedGame = gameKey;
        startLobbyAnalysis(data);
        return;
      }
    }

    const recognized = data.recognized_players || [];
    const summaryBadge = recognized.length > 0
      ? `<span class="live-summary-badge warn">${recognized.length} recognized ${recognized.length === 1 ? 'player' : 'players'} detected</span>`
      : `<span class="live-summary-badge calm">No previously encountered players in this lobby</span>`;

    const clockHtml = data.is_preview
      ? `<span class="live-clock">${esc(formatDuration(data.game_length))} (Archive)</span>`
      : `<span class="live-clock" id="liveMatchClock">${esc(formatDuration(data.game_length))}</span>`;

    const alertCardsHtml = renderRecognizedAlertsHtml(recognized);

    const renderTeamRows = (players) => players.map((p) => {
      const classes = ['roster-row'];
      if (p.is_recognized) classes.push('is-recognized');
      if (p.is_me) classes.push('is-me');
      const prevHint = p.encounter?.previous_names?.length
        ? ` · formerly: ${esc(p.encounter.previous_names.join(', '))}`
        : '';
      let rightBadge = '<span style="font-size:11.5px;color:var(--text-dim)">First time</span>';
      if (p.is_me) {
        rightBadge = '<span class="badge badge-me">You</span>';
      } else if (p.is_bot) {
        rightBadge = '<span class="badge badge-remake">Bot</span>';
      } else if (p.encounter) {
        rightBadge = `<span class="badge" style="background:rgba(229,169,60,0.2);color:#f3c46c">${ordinal(p.encounter.next_encounter_number)} game · ${p.encounter.my_wins}W-${p.encounter.my_losses}L</span>`;
      }
      return `
        <div class="${classes.join(' ')}">
          <div class="roster-player">
            ${renderRoleIcon(p.role, { size: 'sm', estimated: Boolean(p.role_estimated) })}
            ${p.champion_icon ? `<img class="champ-icon-sm" src="${esc(p.champion_icon)}" alt="${esc(p.champion_name)}" />` : ''}
            <div class="roster-names">
              <strong>${esc(p.riot_id)}</strong>
              <span>${esc(p.champion_name)}${prevHint}</span>
            </div>
          </div>
          <div class="roster-tag">${rightBadge}</div>
        </div>
      `;
    }).join('');

    els.liveContainer.innerHTML = `
      <div class="live-game-bar">
        <div class="live-game-meta">
          <span class="live-queue">${esc(data.queue_label)}</span>
          ${clockHtml}
          <span class="mono" style="font-size:11.5px;color:var(--text-dim)">#${esc(data.game_id)}</span>
        </div>
        <div class="live-bar-actions">
          ${summaryBadge}
          <button type="button" class="btn btn-secondary btn-sm" id="analyzeLobbyBtn">5v5 Analysis (Last 10 Games)</button>
        </div>
      </div>
      ${alertCardsHtml}
      <div class="teams-grid">
        <div class="team-panel blue">
          <div class="team-panel-header">
            <span>Blue Team (Team 100)</span>
            <span class="mono">${data.blue_team.length} players</span>
          </div>
          ${renderTeamRows(data.blue_team)}
        </div>
        <div class="team-panel red">
          <div class="team-panel-header">
            <span>Red Team (Team 200)</span>
            <span class="mono">${data.red_team.length} players</span>
          </div>
          ${renderTeamRows(data.red_team)}
        </div>
      </div>
    `;

    const analyzeBtn = document.getElementById('analyzeLobbyBtn');
    if (analyzeBtn) analyzeBtn.addEventListener('click', () => startLobbyAnalysis(data));
  }

  /* -------------------- Blitz/OP.GG 5v5 Progressive Analysis -------------------- */
  function blitzScoreTier(score) {
    const n = Number(score || 0);
    if (n >= 7.0) return 'high';
    if (n >= 6.0) return 'good';
    if (n >= 4.5) return 'mid';
    return 'low';
  }

  function blitzKdaClass(kda) {
    const n = Number(kda || 0);
    if (n >= 4.0) return 'gold';
    if (n >= 3.0) return 'good';
    if (n >= 2.0) return 'mid';
    return 'low';
  }

  function computeTeamStats(players) {
    const withData = (players || []).filter((p) => p.summary && p.summary.valid_games > 0);
    const doneCount = (players || []).filter((p) => p.status === 'done').length;
    const totalCount = (players || []).filter((p) => p.status !== 'skipped').length;
    const gamesFetched = (players || []).reduce((acc, p) => acc + Number(p.games_fetched || 0), 0);
    const gamesTotal = (players || []).reduce((acc, p) => acc + Number(p.games_total || 0), 0);
    if (withData.length === 0) {
      return { avgScore: null, avgWr: null, loadedCount: 0, doneCount, totalCount, gamesFetched, gamesTotal };
    }
    const avgScore = withData.reduce((acc, p) => acc + Number(p.summary.avg_score || 0), 0) / withData.length;
    const avgWr = Math.round(withData.reduce((acc, p) => acc + Number(p.summary.winrate || 0), 0) / withData.length);
    return {
      avgScore: Math.round(avgScore * 10) / 10,
      avgWr,
      loadedCount: withData.length,
      doneCount,
      totalCount,
      gamesFetched,
      gamesTotal,
    };
  }

  function buildOptimisticBlitzJob(lobby) {
    const mapPlayer = (p) => {
      const skipped = Boolean(p.is_bot || !p.puuid);
      const enc = p.encounter || {};
      return {
        puuid: p.puuid || '',
        riot_id: p.riot_id || 'Player',
        team_id: p.team_id,
        is_my_team: Boolean(p.is_my_team),
        champion_id: p.champion_id,
        champion_name: p.champion_name || '',
        champion_icon: p.champion_icon || '',
        champion_loading: p.champion_loading || '',
        role: normalizeRoleCode(p.role || p.team_position),
        role_estimated: Boolean(p.role_estimated),
        is_me: Boolean(p.is_me),
        is_bot: Boolean(p.is_bot),
        is_recognized: Boolean(p.is_recognized),
        met_same_team_before: Boolean(p.met_same_team_before || Number(enc.same_team_count || 0) > 0),
        encounter: p.encounter || null,
        status: skipped ? 'skipped' : 'pending',
        games_fetched: 0,
        games_total: skipped ? 0 : 10,
        summary: null,
        error: null,
      };
    };
    const players = [
      ...(lobby.blue_team || []).map(mapPlayer),
      ...(lobby.red_team || []).map(mapPlayer),
    ];
    const pendingTotal = players.filter((p) => p.status === 'pending').length;
    return {
      job_id: 'pending:' + String(lobby.game_id || ''),
      game_id: String(lobby.game_id || ''),
      queue_label: lobby.queue_label || '',
      is_preview: Boolean(lobby.is_preview),
      my_team_id: Number(lobby.my_team_id || 100),
      recognized_count: Number(lobby.recognized_count || 0),
      same_team_recognized_count: Number(lobby.same_team_recognized_count || 0),
      status: 'running',
      error: null,
      total: pendingTotal,
      done: 0,
      wave: 0,
      max_waves: 10,
      total_games_fetched: 0,
      total_games_target: pendingTotal * 10,
      queued_requests: pendingTotal * 10,
      rate_limit_wait_sec: 0,
      players,
    };
  }

  function blitzCardSig(p) {
    const sm = p.summary;
    const valid = sm ? Number(sm.valid_games || 0) : 0;
    const score = sm ? Number(sm.avg_score || 0).toFixed(1) : '';
    const kda = sm ? Number(sm.kda || 0).toFixed(2) : '';
    const wr = sm ? String(sm.winrate ?? '') : '';
    const traitsLen = sm && sm.traits ? sm.traits.length : 0;
    const recentLen = sm && sm.recent ? sm.recent.length : 0;
    const encN = p.encounter ? p.encounter.next_encounter_number : 0;
    const sameMet = p.met_same_team_before ? 1 : 0;
    return `${p.status}|${p.role || ''}:${p.role_estimated ? 1 : 0}|${p.games_fetched || 0}/${p.games_total || 0}|${valid}|${score}|${kda}|${wr}|${traitsLen}|${recentLen}|${encN}|${sameMet}|${p.error || ''}`;
  }

  function blitzCardClasses(p) {
    const cls = ['bcard', `status-${p.status || 'pending'}`];
    if (p.is_me) cls.push('is-me');
    if (p.is_recognized) cls.push('is-recognized');
    if (p.met_same_team_before || Number(p.encounter?.same_team_count || 0) > 0) {
      cls.push('is-same-team-met');
    }
    return cls.join(' ');
  }

  function blitzCardParts(p) {
    const sm = p.summary;
    const hasGames = Boolean(sm && sm.valid_games > 0);
    const isDone = p.status === 'done';
    const isStillLoading = p.status === 'loading' || p.status === 'pending';
    const total = Math.max(0, Number(p.games_total || 10));
    const fetched = Math.min(Math.max(total, Number(p.games_fetched || 0)), Math.max(0, Number(p.games_fetched || 0)));
    const pct = total > 0 ? Math.min(100, Math.round((fetched / total) * 100)) : (isDone ? 100 : 0);

    const mainCode = hasGames ? (sm.main_role_code || normalizeRoleCode(sm.main_role)) : '';
    const cardRole = normalizeRoleCode(p.role) || mainCode;
    const cardRoleEstimated = Boolean(p.role_estimated) || (!normalizeRoleCode(p.role) && Boolean(mainCode));
    const extraRoleNote = (hasGames && mainCode && cardRole && mainCode !== cardRole)
      ? `Main role: ${ROLE_LABELS[mainCode] || mainCode}`
      : '';
    const roleIconHtml = renderRoleIcon(cardRole, { size: 'sm', estimated: cardRoleEstimated, extraTitle: extraRoleNote });

    const champSub = isStillLoading && fetched > 0
      ? `${p.champion_name || ''} · ${fetched}/${total} games`
      : hasGames && sm.current_champion_games > 0
        ? `${p.champion_name} · ${sm.current_champion_games}/${sm.valid_games}`
        : `${p.champion_name || ''}`;

    const scoreHtml = hasGames
      ? `<div class="bcard-score ${blitzScoreTier(sm.avg_score)}${!isDone ? ' is-live-updating' : ''}" title="Average performance score across ${sm.valid_games} analyzed ${sm.valid_games === 1 ? 'game' : 'games'} (1–10)"><strong>${Number(sm.avg_score || 0).toFixed(1)}</strong><small>SCORE</small></div>`
      : `<div class="bcard-score is-skeleton" aria-hidden="true"><strong>--</strong><small>SCORE</small></div>`;

    const sameCount = Number(p.encounter?.same_team_count || 0);
    let recPillHtml = '';
    if (p.encounter) {
      if (sameCount > 0) {
        recPillHtml = `<button type="button" class="bcard-rec-pill is-same-team" data-jump-rec="${esc(p.puuid)}" title="Played on the SAME TEAM ${sameCount} time(s) before (${p.encounter.same_team_wins}W-${p.encounter.same_team_losses}L). ${p.encounter.encounter_count} total games. Click for details.">★ ${sameCount}x Ally</button>`;
      } else {
        recPillHtml = `<button type="button" class="bcard-rec-pill" data-jump-rec="${esc(p.puuid)}" title="Encountered ${p.encounter.encounter_count} time(s) before (${p.encounter.my_wins}W-${p.encounter.my_losses}L). Click for details.">↻ ${ordinal(p.encounter.next_encounter_number)} Game</button>`;
      }
    }

    const pillsHtml = [
      roleIconHtml,
      p.is_me ? '<span class="bcard-me">YOU</span>' : '',
      recPillHtml,
    ].filter(Boolean).join('');

    let bodyHtml = '';
    if (hasGames) {
      const kdaNum = Number(sm.kda || 0);
      const kdaCls = blitzKdaClass(kdaNum);
      const wrCls = sm.winrate >= 55 ? 'good' : sm.winrate <= 45 ? 'bad' : '';
      const deathsCls = Number(sm.avg_deaths || 0) >= 7 ? 'd-bad' : '';
      const recentList = (sm.recent || []).slice(0, 10);
      const dots = recentList.map((g) => {
        const c = g.remake ? 'rm' : g.win ? 'w' : 'l';
        const scoreTxt = g.perf_score !== undefined ? ` · Score ${Number(g.perf_score).toFixed(1)}` : '';
        const t = `${g.champion} ${g.k}/${g.d}/${g.a}${g.remake ? ' (remake)' : scoreTxt}`;
        return `<span class="bsq ${c}" title="${esc(t)}"></span>`;
      }).join('');
      const pendingSlots = isStillLoading && total > recentList.length
        ? Math.min(10 - recentList.length, total - recentList.length)
        : 0;
      const pendingDots = pendingSlots > 0
        ? '<span class="bsq pending" title="Not fetched yet"></span>'.repeat(pendingSlots)
        : '';

      const compactMetric = sm.main_role === 'Support'
        ? `Vis ${sm.vision_per_min}`
        : `CS ${sm.cs_per_min}`;
      const metricTitle = `DMG ${sm.damage_share}% · KP ${sm.kill_participation}% · Vision ${sm.vision_per_min}/min · Gold ${sm.gold_per_min}/min`;
      const rightChip = isStillLoading
        ? `<span class="bcard-metric-chip mono bcard-live-count" title="${esc(metricTitle)}">${fetched}/${total}</span>`
        : `<span class="bcard-metric-chip mono" title="${esc(metricTitle)}">${esc(compactMetric)}</span>`;

      const traits = sm.traits || [];
      let tagsHtml = '';
      if (traits.length > 0) {
        const shown = traits.slice(0, 4);
        const rest = traits.slice(4);
        tagsHtml = shown.map((t) => `<span class="btag ${esc(t.kind)}" title="${esc(t.detail || t.label)}">${esc(t.label)}</span>`).join('');
        if (rest.length > 0) {
          tagsHtml += `<span class="btag more" title="${esc(rest.map((x) => x.label).join(' · '))}">+${rest.length}</span>`;
        }
      } else if (isStillLoading) {
        tagsHtml = `<span class="btag neutral">${fetched}/${total} games analyzed…</span>`;
      } else if (sm.top_champions && sm.top_champions.length > 0) {
        const top = sm.top_champions[0];
        tagsHtml = `<span class="btag neutral" title="Most played in the last ${sm.valid_games} games">Most: ${esc(top.name)} ×${top.games}</span>`;
      } else {
        tagsHtml = '<span class="btag neutral">Balanced profile</span>';
      }

      bodyHtml = `
        <div class="bcard-metrics">
          <div class="bcard-kda-block">
            <div class="bcard-kda-val ${kdaCls}"><strong>${kdaNum.toFixed(2)}</strong><span>KDA</span></div>
            <div class="bcard-kda-sub mono">${sm.avg_kills} / <span class="${deathsCls}">${sm.avg_deaths}</span> / ${sm.avg_assists}</div>
          </div>
          <div class="bcard-wr-block">
            <strong class="mono ${wrCls}">${sm.winrate}%</strong>
            <span class="mono">${sm.wins}W-${sm.losses}L</span>
          </div>
        </div>
        <div class="bcard-strip">
          <div class="bsqs" aria-label="Last 10 games">${dots}${pendingDots}</div>
          ${rightChip}
        </div>
        <div class="bcard-tags">${tagsHtml}</div>`;
    } else if (p.status === 'loading') {
      bodyHtml = `
        <div class="bcard-loading">
          <div class="bcard-load-head">
            <span class="mini-spinner" aria-hidden="true"></span>
            <span>Fetching games</span>
            <strong class="mono">${fetched}/${total || 10}</strong>
          </div>
          <div class="bcard-load-track"><div class="bcard-load-fill" style="width:${pct}%"></div></div>
          <div class="bcard-skel-row">
            <span class="bskel lg"></span>
            <span class="bskel sm"></span>
          </div>
          <div class="bcard-skel-tags">
            <span class="bskel pill"></span>
            <span class="bskel pill wide"></span>
          </div>
        </div>`;
    } else if (p.status === 'pending') {
      bodyHtml = `
        <div class="bcard-loading is-pending">
          <div class="bcard-load-head">
            <span class="bcard-wait-dot" aria-hidden="true"></span>
            <span>Queued…</span>
          </div>
          <div class="bcard-load-track"><div class="bcard-load-fill" style="width:0%"></div></div>
          <div class="bcard-skel-row">
            <span class="bskel lg"></span>
            <span class="bskel sm"></span>
          </div>
          <div class="bcard-skel-tags">
            <span class="bskel pill"></span>
            <span class="bskel pill wide"></span>
          </div>
        </div>`;
    } else if (p.status === 'skipped') {
      bodyHtml = `<div class="bcard-empty"><span>${p.is_bot ? 'Bot — no analysis' : 'Private profile — no analysis'}</span></div>`;
    } else {
      const msg = p.status === 'error' ? 'Failed to fetch' : 'Not enough games';
      bodyHtml = `<div class="bcard-empty" title="${esc(p.error || '')}"><span>${msg}</span></div>`;
    }

    return { pillsHtml, scoreHtml, champSub, heroProgPct: pct, heroProgVisible: isStillLoading && total > 0, bodyHtml, hasGames };
  }

  function renderBlitzCardShell(p, teamCode, idx) {
    const parts = blitzCardParts(p);
    const prevNames = p.encounter?.previous_names?.length
      ? ` (formerly: ${p.encounter.previous_names.join(', ')})`
      : '';
    const fullNameTitle = `${p.riot_id || ''}${prevNames}`;
    return `
      <article class="${blitzCardClasses(p)}" data-slot-key="${teamCode}:${idx}" data-card-sig="${esc(blitzCardSig(p))}" data-has-games="${parts.hasGames ? '1' : '0'}">
        <div class="bcard-hero">
          ${p.champion_loading ? `<img class="bcard-art" src="${esc(p.champion_loading)}" alt="" loading="lazy" onerror="this.remove()" />` : ''}
          <div class="bcard-hero-scrim" aria-hidden="true"></div>
          <div class="bcard-hero-top">
            <div class="bcard-pills" data-slot-pills>${parts.pillsHtml}</div>
            <div data-slot-score>${parts.scoreHtml}</div>
          </div>
          <div class="bcard-hero-bot">
            ${p.champion_icon ? `<img class="bcard-champ-icon" src="${esc(p.champion_icon)}" alt="${esc(p.champion_name)}" />` : '<span class="bcard-champ-icon placeholder"></span>'}
            <div class="bcard-ident">
              <strong title="${esc(fullNameTitle)}">${esc(p.riot_id || 'Player')}</strong>
              <span data-slot-champsub>${esc(parts.champSub)}</span>
            </div>
          </div>
          <div class="bcard-hero-prog${parts.heroProgVisible ? '' : ' hidden'}" data-slot-heroprog>
            <div class="bcard-hero-prog-fill" style="width:${parts.heroProgPct}%"></div>
          </div>
        </div>
        <div class="bcard-body" data-slot-body>${parts.bodyHtml}</div>
      </article>`;
  }

  function renderSameTeamPriorityBar(recognized) {
    if (!recognized || recognized.length === 0) return '';
    const sameTeamMet = recognized.filter((p) => Number(p.encounter?.same_team_count || 0) > 0);
    const enemyOnly = recognized.filter((p) => Number(p.encounter?.same_team_count || 0) === 0);

    if (sameTeamMet.length > 0) {
      const chips = sameTeamMet.map((p) => {
        const enc = p.encounter;
        const sideText = p.is_my_team ? 'On your team' : 'On enemy team';
        return `<button type="button" class="same-team-chip" data-jump-rec="${esc(p.puuid)}">${esc(p.riot_id)} · ${enc.same_team_count}x same team (${enc.same_team_wins}W-${enc.same_team_losses}L) · ${sideText}</button>`;
      }).join('');
      const moreEnemy = enemyOnly.length > 0
        ? `<span class="same-team-more">+${enemyOnly.length} former ${enemyOnly.length === 1 ? 'enemy' : 'enemies'}</span>`
        : '';
      return `
        <div class="blitz-same-team-bar has-ally" role="status">
          <span class="blitz-same-team-label">Played on same team before (${sameTeamMet.length}):</span>
          <div class="blitz-same-team-chips">${chips}${moreEnemy}</div>
        </div>`;
    }

    const enemyChips = enemyOnly.slice(0, 4).map((p) => {
      const enc = p.encounter;
      return `<button type="button" class="same-team-chip is-enemy-only" data-jump-rec="${esc(p.puuid)}">${esc(p.riot_id)} · ${enc.encounter_count}x enemy</button>`;
    }).join('');
    const restCount = enemyOnly.length > 4 ? `<span class="same-team-more">+${enemyOnly.length - 4}</span>` : '';
    return `
      <div class="blitz-same-team-bar" role="status">
        <span class="blitz-same-team-label">No former teammates · ${enemyOnly.length} former ${enemyOnly.length === 1 ? 'enemy' : 'enemies'}:</span>
        <div class="blitz-same-team-chips">${enemyChips}${restCount}</div>
      </div>`;
  }

  function formatTeamMetaText(stats) {
    if (stats.loadedCount === 0) {
      return stats.gamesTotal > 0 ? `${stats.gamesFetched}/${stats.gamesTotal} games` : `0/${stats.totalCount} ready`;
    }
    const base = `Avg ${stats.avgScore.toFixed(1)} Score · ${stats.avgWr}% WR`;
    if (stats.gamesTotal > 0 && stats.gamesFetched < stats.gamesTotal) {
      return `${base} · ${stats.gamesFetched}/${stats.gamesTotal} games`;
    }
    return base;
  }

  function formatVsScoreText(stats) {
    if (stats.avgScore === null) return '—';
    return stats.avgScore.toFixed(1);
  }

  function toggleBlitzAlertsDrawer(forceOpen = null, targetPuuid = null) {
    const drawer = document.getElementById('blitzAlertsDrawer');
    if (!drawer) return;
    const willOpen = forceOpen === null ? drawer.classList.contains('hidden') : Boolean(forceOpen);
    drawer.classList.toggle('hidden', !willOpen);
    const btn = document.getElementById('blitzRecToggleBtn');
    if (btn) btn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
    drawer.querySelectorAll('.encounter-alert-card.is-highlighted').forEach((el) => {
      el.classList.remove('is-highlighted');
    });
    if (willOpen) {
      const targetCard = targetPuuid
        ? Array.from(drawer.querySelectorAll('[data-alert-puuid]')).find((el) => el.dataset.alertPuuid === String(targetPuuid))
        : null;
      if (targetCard) {
        targetCard.classList.add('is-highlighted');
        targetCard.scrollIntoView({ behavior: 'smooth', block: 'center' });
      } else {
        drawer.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }
  }

  function renderBlitzBoard(job, { forceShell = false } = {}) {
    const blue = (job.players || []).filter((p) => p.team_id === 100);
    const red = (job.players || []).filter((p) => p.team_id !== 100);
    const blueStats = computeTeamStats(blue);
    const redStats = computeTeamStats(red);
    const myTeamId = Number(
      job.my_team_id
      || (job.players || []).find((p) => p.is_me)?.team_id
      || 100
    );

    const gamesTarget = Number(job.total_games_target || 0) || (Number(job.total || 0) * 10);
    const gamesFetched = Number(job.total_games_fetched || 0)
      || (job.players || []).reduce((acc, p) => acc + Number(p.games_fetched || 0), 0);
    const pct = gamesTarget > 0
      ? Math.min(100, Math.round((gamesFetched / gamesTarget) * 100))
      : (job.total ? Math.round((job.done / job.total) * 100) : 100);

    const recognized = state.lastLobby && String(state.lastLobby.game_id) === String(job.game_id)
      ? (state.lastLobby.recognized_players || [])
      : [];
    const failed = (job.players || []).filter((p) => p.status === 'error').length;
    const isRunning = job.status === 'running';
    const waitSec = Number(job.rate_limit_wait_sec || 0);
    const isQueued = isRunning && waitSec > 0;

    let progLabel = '';
    if (isQueued) {
      progLabel = `⏳ API rate limit queue · ${waitSec}s · ${gamesFetched}/${gamesTarget} games`;
    } else if (isRunning) {
      const wave = Number(job.wave || 0);
      const maxWaves = Number(job.max_waves || 10);
      progLabel = wave > 0
        ? `Wave ${wave}/${maxWaves} · ${gamesFetched}/${gamesTarget} games`
        : `Fetching match lists…`;
    } else if (failed > 0) {
      progLabel = `Ready · ${job.done}/${job.total} (${failed} failed)`;
    } else {
      progLabel = `Ready · ${job.done}/${job.total} players`;
    }

    let screen = els.liveContainer.querySelector('.blitz-screen');
    const needsShell = forceShell || !screen || screen.dataset.blitzJob !== String(job.job_id);

    if (needsShell) {
      const recBtnHtml = recognized.length > 0
        ? `<button type="button" class="btn-rec-toggle" id="blitzRecToggleBtn" aria-expanded="false" aria-controls="blitzAlertsDrawer">↻ ${recognized.length} Recognized</button>`
        : '';

      const sameTeamBarHtml = renderSameTeamPriorityBar(recognized);

      const alertsDrawerHtml = recognized.length > 0
        ? `<div class="blitz-alerts-drawer hidden" id="blitzAlertsDrawer">${renderRecognizedAlertsHtml(recognized)}</div>`
        : '';

      const myTeamBadge = '<span class="blitz-my-team-tag">YOUR TEAM</span>';

      els.liveContainer.innerHTML = `
        <div class="blitz-screen" data-blitz-job="${esc(job.job_id)}">
          <div class="blitz-topbar">
            <div class="blitz-meta">
              <span class="live-queue">${esc(job.queue_label || 'Live Match')}</span>
              ${job.game_id ? `<span class="mono blitz-game-id">#${esc(job.game_id)}</span>` : ''}
              ${currentLiveClockHtml(job.is_preview)}
              ${recBtnHtml}
            </div>
            <div class="blitz-top-right">
              <div class="blitz-progress ${isQueued ? 'is-queued' : isRunning ? 'is-running' : 'is-done'}" id="blitzProgressWrap">
                <span class="blitz-prog-text mono" id="blitzProgText">${esc(progLabel)}</span>
                <div class="blitz-prog-track"><div class="blitz-prog-fill" id="blitzProgFill" style="width:${pct}%"></div></div>
              </div>
              <button type="button" class="btn btn-ghost btn-sm" id="analysisBackBtn">Classic Lobby</button>
            </div>
          </div>
          ${sameTeamBarHtml}
          <div class="blitz-error-banner hidden" id="blitzErrorBanner"></div>
          <div class="blitz-team-block blue">
            <div class="blitz-team-head">
              <div class="blitz-team-title-group">
                <span class="blitz-team-label">BLUE TEAM</span>
                ${myTeamId === 100 ? myTeamBadge : ''}
              </div>
              <span class="blitz-team-meta mono" id="blitzBlueMeta">${esc(formatTeamMetaText(blueStats))}</span>
            </div>
            <div class="blitz-grid">
              ${blue.map((p, i) => renderBlitzCardShell(p, 100, i)).join('')}
            </div>
          </div>
          <div class="blitz-vs-divider" aria-hidden="true">
            <span class="blitz-vs-line"></span>
            <span class="blitz-vs-score blue mono" id="blitzVsBlue">${esc(formatVsScoreText(blueStats))}</span>
            <span class="blitz-vs-pill">VS</span>
            <span class="blitz-vs-score red mono" id="blitzVsRed">${esc(formatVsScoreText(redStats))}</span>
            <span class="blitz-vs-line"></span>
          </div>
          <div class="blitz-team-block red">
            <div class="blitz-team-head">
              <div class="blitz-team-title-group">
                <span class="blitz-team-label">RED TEAM</span>
                ${myTeamId !== 100 ? myTeamBadge : ''}
              </div>
              <span class="blitz-team-meta mono" id="blitzRedMeta">${esc(formatTeamMetaText(redStats))}</span>
            </div>
            <div class="blitz-grid">
              ${red.map((p, i) => renderBlitzCardShell(p, 200, i)).join('')}
            </div>
          </div>
          ${alertsDrawerHtml}
        </div>`;

      screen = els.liveContainer.querySelector('.blitz-screen');
      document.getElementById('analysisBackBtn')?.addEventListener('click', backToLobby);
      document.getElementById('blitzRecToggleBtn')?.addEventListener('click', () => toggleBlitzAlertsDrawer());
      screen.addEventListener('click', (e) => {
        const jumpEl = e.target.closest('[data-jump-rec]');
        if (jumpEl) {
          toggleBlitzAlertsDrawer(true, jumpEl.dataset.jumpRec || null);
        }
      });
    } else {
      const progWrap = document.getElementById('blitzProgressWrap');
      if (progWrap) {
        progWrap.classList.toggle('is-queued', isQueued);
        progWrap.classList.toggle('is-running', isRunning && !isQueued);
        progWrap.classList.toggle('is-done', !isRunning);
      }
      const progText = document.getElementById('blitzProgText');
      if (progText) progText.textContent = progLabel;
      const progFill = document.getElementById('blitzProgFill');
      if (progFill) progFill.style.width = `${pct}%`;

      const blueMeta = document.getElementById('blitzBlueMeta');
      if (blueMeta) blueMeta.textContent = formatTeamMetaText(blueStats);
      const redMeta = document.getElementById('blitzRedMeta');
      if (redMeta) redMeta.textContent = formatTeamMetaText(redStats);
      const vsBlue = document.getElementById('blitzVsBlue');
      if (vsBlue) vsBlue.textContent = formatVsScoreText(blueStats);
      const vsRed = document.getElementById('blitzVsRed');
      if (vsRed) vsRed.textContent = formatVsScoreText(redStats);

      // Surgical in-place patch so champion loading portraits never flicker across waves 1..10.
      const patchTeam = (list, teamCode) => {
        list.forEach((p, idx) => {
          const slotEl = screen.querySelector(`[data-slot-key="${teamCode}:${idx}"]`);
          if (!slotEl) return;
          const nextSig = blitzCardSig(p);
          if (slotEl.dataset.cardSig === nextSig) return;
          const hadGames = slotEl.dataset.hasGames === '1';
          const parts = blitzCardParts(p);
          slotEl.className = blitzCardClasses(p);
          slotEl.dataset.cardSig = nextSig;
          slotEl.dataset.hasGames = parts.hasGames ? '1' : '0';

          const pillsEl = slotEl.querySelector('[data-slot-pills]');
          if (pillsEl) pillsEl.innerHTML = parts.pillsHtml;
          const scoreEl = slotEl.querySelector('[data-slot-score]');
          if (scoreEl) scoreEl.innerHTML = parts.scoreHtml;
          const subEl = slotEl.querySelector('[data-slot-champsub]');
          if (subEl) subEl.textContent = parts.champSub;
          const heroProg = slotEl.querySelector('[data-slot-heroprog]');
          if (heroProg) {
            heroProg.classList.toggle('hidden', !parts.heroProgVisible);
            const fill = heroProg.querySelector('.bcard-hero-prog-fill');
            if (fill) fill.style.width = `${parts.heroProgPct}%`;
          }
          const bodyEl = slotEl.querySelector('[data-slot-body]');
          if (bodyEl) bodyEl.innerHTML = parts.bodyHtml;

          if (!hadGames && parts.hasGames) {
            slotEl.classList.add('just-loaded');
          }
        });
      };
      patchTeam(blue, 100);
      patchTeam(red, 200);
    }

    const errBanner = document.getElementById('blitzErrorBanner');
    if (errBanner) {
      if (job.status === 'error' && !(job.players || []).some((p) => p.status === 'done' || (p.summary && p.summary.valid_games > 0))) {
        errBanner.classList.remove('hidden');
        errBanner.textContent = `Analysis failed: ${job.error || 'Unknown error'}`;
      } else {
        errBanner.classList.add('hidden');
        errBanner.textContent = '';
      }
    }
  }

  function backToLobby() {
    state.analysisToken = (state.analysisToken || 0) + 1;
    if (state.lastLobby) renderActiveLobby(state.lastLobby);
  }

  async function startLobbyAnalysis(lobby) {
    if (lobby.is_preview) stopLiveClock();
    const token = (state.analysisToken = (state.analysisToken || 0) + 1);
    const seq = state.switchSeq;

    // Paint the 5v5 Blitz loading shell immediately so there is zero flash.
    renderBlitzBoard(buildOptimisticBlitzJob(lobby), { forceShell: true });

    try {
      let job = await apiFetch(appendPuuidParam('/api/live/analysis' + (lobby.is_preview ? '?preview=true' : '')), { method: 'POST' });
      if (token !== state.analysisToken || seq !== state.switchSeq) return;

      // Adopt the real server job_id in-place so champion loading portraits do not flicker.
      const mounted = els.liveContainer.querySelector('.blitz-screen');
      if (mounted && mounted.dataset.blitzJob && mounted.dataset.blitzJob.startsWith('pending:')) {
        mounted.dataset.blitzJob = String(job.job_id);
      }

      while (true) {
        if (token !== state.analysisToken || seq !== state.switchSeq) return;
        renderBlitzBoard(job);
        if (job.status === 'running') {
          await new Promise((r) => setTimeout(r, 900));
          if (token !== state.analysisToken || seq !== state.switchSeq) return;
          job = await apiFetch(`/api/live/analysis/${encodeURIComponent(job.job_id)}`);
          continue;
        }
        break;
      }
    } catch (err) {
      if (token === state.analysisToken) {
        showToast(`Could not start analysis: ${err.message}`, 'err');
        backToLobby();
      }
    }
  }

  function renderIdleLobby(data) {
    stopLiveClock();
    els.previewNotice.classList.add('hidden');
    els.exitPreviewBtn.classList.add('hidden');
    els.previewLobbyBtn.classList.remove('hidden');

    const syncInfo = data.incremental_sync;
    let syncBadgeHtml = '';
    if (data.error === 'api_key_expired') {
      syncBadgeHtml = `<div class="sync-feedback-line" style="color:#f4a4a4;border-color:rgba(217,88,88,0.35)">Server API key is invalid or not configured.</div>`;
    } else if (data.error === 'api_error') {
      syncBadgeHtml = `<div class="sync-feedback-line">${esc(data.message)}</div>`;
    } else if (syncInfo?.added_matches > 0) {
      syncBadgeHtml = `<div class="sync-feedback-line added">+${syncInfo.added_matches} new ${syncInfo.added_matches === 1 ? 'match' : 'matches'} automatically archived</div>`;
    } else if (syncInfo?.status === 'busy') {
      syncBadgeHtml = `<div class="sync-feedback-line">Background backfill running; live checks remain active.</div>`;
    } else if (data.cached && data.cooldown_remaining_sec > 0) {
      syncBadgeHtml = `<div class="sync-feedback-line">Last checked: ${esc(formatDateTime(data.checked_at))} · Cached (${data.cooldown_remaining_sec}s cooldown)</div>`;
    } else {
      syncBadgeHtml = `<div class="sync-feedback-line">Last checked: ${esc(formatDateTime(data.checked_at))} · Archive up to date</div>`;
    }

    const recent = data.recent_matches || [];
    const recentHtml = recent.length
      ? recent.map((m) => `
          <div class="recent-mini-row" data-score-match="${esc(m.match_id)}" title="Open 10-player scoreboard">
            ${renderRoleIcon(m.my_position, { size: 'sm' })}
            ${m.my_champion_icon ? `<img class="recent-mini-champ" src="${esc(m.my_champion_icon)}" alt="${esc(m.my_champion_display)}" />` : '<span class="recent-mini-champ"></span>'}
            <div class="recent-mini-meta">
              <strong>${esc(m.my_champion_display || m.my_champion_name)} · ${esc(m.queue_label)}${m.repeat_count > 0 ? ` <span class="repeat-flag" title="${m.repeat_count} previously encountered ${m.repeat_count === 1 ? 'player' : 'players'} in this match">↻ ${m.repeat_count} known</span>` : ''}</strong>
              <span>${esc(formatDateTime(m.game_creation))} · ${esc(formatDuration(m.game_duration))}</span>
            </div>
            <span class="mono" style="font-size:12px;color:var(--text-muted)">${m.my_kills}/${m.my_deaths}/${m.my_assists}</span>
            <span class="badge ${m.is_remake ? 'badge-remake' : m.my_win ? 'badge-win' : 'badge-loss'}">${m.is_remake ? 'Remake' : m.my_win ? 'W' : 'L'}</span>
            <span class="recent-mini-actions">
              <button type="button" class="mini-action-btn" data-score-btn="${esc(m.match_id)}" title="View 10-player scoreboard">Score</button>
              <button type="button" class="mini-action-btn" data-preview-btn="${esc(m.match_id)}" title="Open in live lobby preview mode">Preview</button>
            </span>
          </div>
        `).join('')
      : `<div style="font-size:12.5px;color:var(--text-dim)">No archived matches yet.</div>`;

    els.liveContainer.innerHTML = `
      <div class="state-panel">
        <div class="idle-layout">
          <div>
            <div class="idle-headline">
              <span class="idle-icon" aria-hidden="true">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M9 10h.01"/><path d="M15 10h.01"/><path d="M9 15h6"/></svg>
              </span>
              <h3>${esc(data.message || 'No active game found right now')}</h3>
            </div>
            <p class="idle-copy">
              Once you load into a match, click <strong>Refresh</strong> or <strong>Check Lobby</strong> to scan the other 9 players against your persistent PUUID archive. Live checks have a ${state.liveCooldownSeconds}-second cooldown for rate-limit safety.
            </p>
            ${syncBadgeHtml}
          </div>
          <div class="recent-mini-list">
            <div class="recent-mini-title">Recent Matches (Choose Score or Preview)</div>
            ${recentHtml}
          </div>
        </div>
      </div>
    `;

    els.liveContainer.querySelectorAll('[data-score-match]').forEach((row) => {
      row.addEventListener('click', (e) => {
        if (e.target.closest('[data-preview-btn]')) return;
        openMatchDetailModal(row.dataset.scoreMatch, state.activePuuid);
      });
    });
    els.liveContainer.querySelectorAll('[data-preview-btn]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        loadLobbyPreview(btn.dataset.previewBtn);
      });
    });
  }

  async function checkLiveGame(includeSync = true, seq = state.switchSeq) {
    const targetPuuid = state.activePuuid;
    state.isPreviewMode = false;
    els.checkLiveBtn.disabled = true;
    try {
      const url = appendPuuidParam(`/api/live?sync=${includeSync ? 'true' : 'false'}`);
      const data = await apiFetch(url);
      if (seq !== state.switchSeq) return;

      const resolvedPuuid = data.account_puuid || targetPuuid;
      if (resolvedPuuid && data.cooldown_remaining_sec !== undefined) {
        setAccountCooldown(resolvedPuuid, Number(data.cooldown_remaining_sec) || 0);
      }

      if (data.in_game) {
        renderActiveLobby(data);
      } else {
        renderIdleLobby(data);
      }
      if (!data.cached && data.incremental_sync?.added_matches > 0) {
        showToast(`${data.incremental_sync.added_matches} new ${data.incremental_sync.added_matches === 1 ? 'match' : 'matches'} archived.`);
        await loadOverview(seq);
        await loadEncounters(false, seq);
      }
    } catch (err) {
      if (seq === state.switchSeq) {
        els.liveContainer.innerHTML = `<div class="state-panel" style="color:#f4a4a4">Live lobby check failed: ${esc(err.message)}</div>`;
      }
    } finally {
      renderCooldownButton();
    }
  }

  async function loadLobbyPreview(matchId = null) {
    state.isPreviewMode = true;
    const base = appendPuuidParam('/api/live/preview');
    const url = matchId
      ? base + (base.includes('?') ? '&' : '?') + `match_id=${encodeURIComponent(matchId)}`
      : base;
    try {
      const data = await apiFetch(url);
      if (data.in_game) {
        renderActiveLobby(data);
        showToast('Opened match in preview mode.');
      } else {
        showToast(data.message || 'No preview data available.', 'err');
      }
    } catch (err) {
      showToast(`Preview error: ${err.message}`, 'err');
    }
  }

  /* -------------------- Encounters Table -------------------- */

  function buildEncountersQuery() {
    const p = new URLSearchParams();
    if (state.activePuuid) p.set('puuid', state.activePuuid);
    if (state.encounters.search) p.set('search', state.encounters.search);
    if (state.encounters.relation !== 'all') p.set('relation', state.encounters.relation);
    p.set('min_games', String(state.encounters.minGames));
    if (state.encounters.nickChanged) p.set('nick_changed', 'true');
    if (state.encounters.queue !== 'all') p.set('queue', state.encounters.queue);
    p.set('sort', state.encounters.sort);
    p.set('limit', String(state.encounters.limit));
    p.set('offset', String(state.encounters.offset));
    return p.toString();
  }

  async function loadEncounters(resetOffset = true, seq = state.switchSeq) {
    if (resetOffset) {
      state.encounters.offset = 0;
    }
    try {
      const data = await apiFetch(`/api/encounters?${buildEncountersQuery()}`);
      if (seq !== state.switchSeq) return;
      state.encounters.total = data.total;
      if (resetOffset) {
        state.encounters.items = data.items || [];
      } else if (state.encounters.offset > 0) {
        state.encounters.items = [...state.encounters.items, ...(data.items || [])];
      } else {
        state.encounters.items = data.items || [];
      }
      renderEncountersTable();
    } catch (err) {
      if (seq === state.switchSeq) {
        els.encountersBody.innerHTML = `<tr><td colspan="8" class="table-empty" style="color:#f4a4a4">Error: ${esc(err.message)}</td></tr>`;
      }
    }
  }

  function renderEncountersTable() {
    const { items, total } = state.encounters;
    els.resultsCount.textContent = `${total} ${total === 1 ? 'player' : 'players'}`;

    if (!items.length) {
      const hint = state.encounters.search && state.encounters.minGames > 1
        ? ` — check "Include 1-game encounters" to search single games too.`
        : '';
      els.encountersBody.innerHTML = `<tr><td colspan="8" class="table-empty">No matching players found${hint}</td></tr>`;
      els.paginationRow.classList.add('hidden');
      return;
    }

    const html = items.map((p) => {
      const isExpanded = state.expandedPuuids.has(p.puuid);
      const prevHtml = p.previous_names && p.previous_names.length
        ? `<div class="player-aliases">formerly: ${esc(p.previous_names.join(', '))}</div>`
        : '';
      const nickBadge = p.previous_names && p.previous_names.length
        ? `<span class="badge badge-nick">Renamed</span>`
        : '';
      const champsHtml = (p.top_champions_meta || []).map((c) =>
        `<span class="champ-chip" title="${esc(c.name)}${c.count > 1 ? ` · ${c.count}×` : ''}"><img src="${esc(c.icon_url)}" alt="${esc(c.name)}" loading="lazy" />${c.count > 1 ? `<span class="champ-count">${c.count}</span>` : ''}</span>`
      ).join('');
      const wrColor = p.win_rate >= 55 ? 'var(--win)' : p.win_rate <= 45 ? 'var(--loss)' : 'var(--text)';
      const avgScore = Number(p.avg_perf_score ?? 0);
      const scorePillHtml = `<span class="perf-pill ${perfScoreClass(avgScore)}" title="Average performance score (1.0–10.0)">${avgScore.toFixed(1)}</span>`;
      const avgKdaText = `${Number(p.avg_kills ?? 0).toFixed(1)}/${Number(p.avg_deaths ?? 0).toFixed(1)}/${Number(p.avg_assists ?? 0).toFixed(1)}`;
      const kdaRatioText = Number(p.kda_ratio ?? 0).toFixed(2);
      const mvpTag = (p.mvp_ace_count || 0) > 0
        ? `<span class="badge badge-mvp">${p.mvp_ace_count} MVP/ACE</span>`
        : '';
      const feedTag = (p.feed_count || 0) > 0
        ? `<span class="badge badge-feed">${p.feed_count} Feed</span>`
        : '';
      const scoreTagsHtml = (mvpTag || feedTag)
        ? `<div class="player-score-tags">${mvpTag}${feedTag}</div>`
        : '';

      let rowHtml = `
        <tr class="player-row ${isExpanded ? 'expanded' : ''}" data-puuid="${esc(p.puuid)}">
          <td>
            <div class="player-cell-main">
              <div class="player-cell-top">
                ${renderRoleIcon(p.main_role, { size: 'sm', extraTitle: 'Most played role' })}
                <span class="player-name">${esc(p.current_riot_id)}</span>
                ${nickBadge}
              </div>
              ${prevHtml}
            </div>
          </td>
          <td><span class="games-count-badge">${p.total_games} ${p.total_games === 1 ? 'game' : 'games'}</span></td>
          <td>
            <div class="player-score-cell">
              <div class="player-score-top">
                ${scorePillHtml}
                <span class="mono" style="font-size:12px;color:var(--text)">${esc(avgKdaText)}</span>
              </div>
              <span class="record-wr mono">${esc(kdaRatioText)} KDA</span>
              ${scoreTagsHtml}
            </div>
          </td>
          <td>
            <div class="record-block">
              <span class="mono" style="font-weight:600;color:${wrColor}">${p.my_wins}W - ${p.my_losses}L</span>
              <span class="record-wr mono">${p.win_rate}%${p.remakes ? ` · ${p.remakes} remake` : ''}</span>
            </div>
          </td>
          <td>
            <div class="split-lines">
              <span class="split-ally mono">${p.same_team_games ? `Ally: ${p.same_team_games} (${p.same_team_wins}W-${p.same_team_losses}L)` : 'Ally: 0'}</span>
              <span class="split-enemy mono">${p.enemy_team_games ? `Enemy: ${p.enemy_team_games} (${p.enemy_team_wins}W-${p.enemy_team_losses}L)` : 'Enemy: 0'}</span>
            </div>
          </td>
          <td><div class="champ-stack">${champsHtml}</div></td>
          <td class="mono" style="font-size:12px;color:var(--text-muted)">${esc(formatDate(p.last_met_at))}</td>
          <td style="text-align:right">
            <span class="chevron" aria-hidden="true">▾</span>
          </td>
        </tr>
      `;

      if (isExpanded) {
        const detail = state.expandedPuuids.get(p.puuid);
        rowHtml += `
          <tr class="detail-row">
            <td colspan="8">
              <div class="detail-drawer">
                ${renderPlayerDetailDrawer(detail)}
              </div>
            </td>
          </tr>
        `;
      }
      return rowHtml;
    }).join('');

    els.encountersBody.innerHTML = html;

    if (items.length < total) {
      els.paginationRow.classList.remove('hidden');
      els.loadMoreBtn.textContent = `Show More (${items.length} / ${total})`;
    } else {
      els.paginationRow.classList.add('hidden');
    }

    els.encountersBody.querySelectorAll('tr.player-row').forEach((tr) => {
      tr.addEventListener('click', () => toggleExpandPlayer(tr.dataset.puuid));
    });
  }

  function renderPlayerDetailDrawer(detail) {
    if (!detail) {
      return '<div style="color:var(--text-muted);font-size:12.5px">Loading details…</div>';
    }
    const aliases = detail.aliases || [];
    const aliasHtml = aliases.length > 1
      ? `
        <div class="alias-timeline">
          <span class="alias-timeline-label">Name History:</span>
          ${aliases.map((a) => `<span class="alias-pill" title="First: ${esc(formatDate(a.first_seen_at))} · Last: ${esc(formatDate(a.last_seen_at))}">${esc(a.riot_id)} (${a.match_count > 0 ? `${a.match_count} ${a.match_count === 1 ? 'game' : 'games'}` : 'Current Riot ID'})</span>`).join('')}
        </div>
      `
      : '';
    const avgScore = Number(detail.avg_perf_score ?? 0);
    const dmgVal = detail.avg_damage > 0 ? formatNum(detail.avg_damage) : '—';
    const mainRoleCode = normalizeRoleCode(detail.main_role);
    const mainRoleHtml = mainRoleCode
      ? `
        <div class="perf-stat-pair">
          <span>Main Role</span>
          ${renderRoleIcon(mainRoleCode, { size: 'sm' })}
          <strong>${esc(ROLE_LABELS[mainRoleCode] || mainRoleCode)}</strong>
        </div>
      `
      : '';
    const summaryHtml = `
      <div class="player-perf-summary">
        ${mainRoleHtml}
        <div class="perf-stat-pair">
          <span>Avg. K/D/A</span>
          <strong>${Number(detail.avg_kills ?? 0).toFixed(1)}/${Number(detail.avg_deaths ?? 0).toFixed(1)}/${Number(detail.avg_assists ?? 0).toFixed(1)} (${Number(detail.kda_ratio ?? 0).toFixed(2)})</strong>
        </div>
        <div class="perf-stat-pair">
          <span>Avg. Score</span>
          <span class="perf-pill ${perfScoreClass(avgScore)}">${avgScore.toFixed(1)}</span>
        </div>
        <div class="perf-stat-pair">
          <span>Avg. Damage</span>
          <strong>${esc(dmgVal)}</strong>
        </div>
        <div class="perf-stat-pair">
          <span>Avg. CS/min</span>
          <strong>${Number(detail.avg_cs_per_min ?? 0).toFixed(1)}</strong>
        </div>
        <div class="perf-stat-pair">
          <span>MVP/ACE</span>
          <strong style="color:${(detail.mvp_ace_count || 0) > 0 ? '#f2cf7e' : 'var(--text-muted)'}">${detail.mvp_ace_count || 0}</strong>
        </div>
        <div class="perf-stat-pair">
          <span>Feed</span>
          <strong style="color:${(detail.feed_count || 0) > 0 ? '#f49797' : 'var(--text-muted)'}">${detail.feed_count || 0}</strong>
        </div>
      </div>
    `;
    return aliasHtml + summaryHtml + renderMatchHistoryTable(detail.matches, detail.puuid);
  }

  /* -------------------- Match Scoreboard Modal -------------------- */

  let activeModalMatchReqSeq = 0;

  async function openMatchDetailModal(matchId, focusPuuid = '') {
    if (!matchId) return;
    activeModalMatchReqSeq += 1;
    const reqSeq = activeModalMatchReqSeq;

    els.matchDetailTitle.textContent = `Match Scoreboard · ${matchId}`;
    els.matchDetailMeta.textContent = 'Loading…';
    els.matchDetailBody.innerHTML = `
      <div class="state-panel loading-state">
        <span class="mini-spinner" aria-hidden="true"></span>
        <span>Loading 10-player scoreboard and detailed stats…</span>
      </div>
    `;
    els.matchDetailModal.classList.remove('hidden');

    try {
      const p = new URLSearchParams();
      if (state.activePuuid) p.set('account_puuid', state.activePuuid);
      if (focusPuuid) p.set('focus_puuid', focusPuuid);
      const qs = p.toString();
      const url = `/api/matches/${encodeURIComponent(matchId)}${qs ? `?${qs}` : ''}`;
      const data = await apiFetch(url);
      if (reqSeq !== activeModalMatchReqSeq) return;
      renderMatchScoreboard(data);
    } catch (err) {
      if (reqSeq !== activeModalMatchReqSeq) return;
      els.matchDetailMeta.textContent = 'Load error';
      els.matchDetailBody.innerHTML = `<div class="state-panel" style="color:#f4a4a4">Failed to load match details: ${esc(err.message)}</div>`;
    }
  }

  function closeMatchDetailModal() {
    activeModalMatchReqSeq += 1;
    els.matchDetailModal.classList.add('hidden');
  }

  function renderMatchScoreboard(data) {
    const myResultBadge = data.is_remake
      ? '<span class="badge badge-remake">Remake</span>'
      : data.account_win === true
        ? '<span class="badge badge-win">Victory</span>'
        : data.account_win === false
          ? '<span class="badge badge-loss">Defeat</span>'
          : '';
    els.matchDetailTitle.textContent = `${data.queue_label || 'Match'} · ${data.match_id}`;
    els.matchDetailMeta.innerHTML = `
      ${myResultBadge}
      <span class="mono">${esc(formatDateTime(data.game_creation))}</span>
      <span class="mono">${esc(formatDuration(data.game_duration))}</span>
      ${!data.stats_enriched ? '<span class="badge badge-nick">Basic DB data (damage/items not yet enriched)</span>' : ''}
    `;

    const renderTeam = (team, cls) => {
      if (!team) return '';
      const resultText = data.is_remake ? 'Remake' : team.win ? 'Victory' : 'Defeat';
      const resultCls = data.is_remake ? 'badge-remake' : team.win ? 'badge-win' : 'badge-loss';
      const playersHtml = (team.players || []).map((pl) => {
        const rowCls = [];
        if (pl.is_me) rowCls.push('sb-row-me');
        if (pl.is_focused && !pl.is_me) rowCls.push('sb-row-focus');
        const badges = [];
        if (pl.is_me) badges.push('<span class="badge badge-me">You</span>');
        else if (pl.is_focused) badges.push('<span class="badge badge-nick">Focus</span>');
        else if (pl.encounter_count >= 2) {
          badges.push(`<span class="badge" style="background:rgba(229,169,60,0.16);color:#f3c46c">${pl.encounter_count}x</span>`);
        }
        const prevNote = pl.previous_names && pl.previous_names.length
          ? ` · formerly: ${esc(pl.previous_names.join(', '))}`
          : '';
        const roleChip = renderRoleIcon(pl.team_position || pl.role_label, { size: 'sm' });
        const kdaRatio = pl.is_perfect_kda ? 'Perfect' : `${Number(pl.kda_ratio || 0).toFixed(2)} KDA`;
        const kpText = data.stats_enriched || pl.kp_pct > 0 ? ` · ${Number(pl.kp_pct || 0).toFixed(0)}% KP` : '';
        const dmgVal = data.stats_enriched ? formatNum(pl.total_damage_dealt_to_champions) : '—';
        const dmgShare = data.stats_enriched ? `${Number(pl.damage_share_pct || 0).toFixed(0)}%` : '';
        const dmgWidth = data.stats_enriched ? Math.max(0, Math.min(100, Number(pl.damage_pct_of_max || 0))) : 0;
        const goldVal = data.stats_enriched ? formatNum(pl.gold_earned) : '—';
        const visionVal = data.stats_enriched ? String(pl.vision_score ?? 0) : '—';
        const itemsHtml = (pl.item_icons || []).slice(0, 7).map((it, idx) => {
          const trinketCls = idx === 6 ? ' item-trinket' : '';
          if (it && it.id > 0 && it.icon_url) {
            return `<img class="item-icon${trinketCls}" src="${esc(it.icon_url)}" alt="Item ${it.id}" title="Item #${it.id}" loading="lazy" />`;
          }
          return `<span class="item-slot-empty${trinketCls}"></span>`;
        }).join('');
        const perfScore = Number(pl.perf_score ?? 5.0);
        const rankHtml = pl.perf_rank ? `<span class="mono" style="font-size:10.5px;color:var(--text-dim)">#${pl.perf_rank}</span>` : '';
        const tagBadge = renderPerfTagBadge(pl.perf_tag, pl.perf_label);

        return `
          <tr class="${rowCls.join(' ')}">
            <td>
              <div class="sb-player-cell">
                <div class="sb-champ-wrap">
                  ${pl.champion_icon ? `<img class="sb-champ-icon" src="${esc(pl.champion_icon)}" alt="${esc(pl.champion_display || pl.champion_name)}" loading="lazy" />` : '<span class="sb-champ-icon"></span>'}
                  ${pl.champ_level > 0 ? `<span class="sb-lvl">${pl.champ_level}</span>` : ''}
                </div>
                <div class="sb-names">
                  <strong>${roleChip}${esc(pl.riot_id)}${badges.join('')}</strong>
                  <span class="sb-sub">${esc(pl.champion_display || pl.champion_name)}${prevNote}</span>
                </div>
              </div>
            </td>
            <td class="mono">
              <div style="font-weight:600;color:var(--text)">${pl.kills}/${pl.deaths}/${pl.assists}</div>
              <div class="sb-sub">${esc(kdaRatio)}${esc(kpText)}</div>
            </td>
            <td class="dmg-cell">
              <div class="dmg-text mono">
                <span>${esc(dmgVal)}</span>
                <span style="color:var(--text-muted)">${esc(dmgShare)}</span>
              </div>
              <div class="dmg-bar-track">
                <div class="dmg-bar-fill" style="width:${dmgWidth}%"></div>
              </div>
            </td>
            <td class="mono">
              <div>${pl.cs} <span class="sb-sub">(${Number(pl.cs_per_min || 0).toFixed(1)}/m)</span></div>
              <div class="sb-sub">${esc(goldVal)} gold</div>
            </td>
            <td class="mono" style="text-align:center">${esc(visionVal)}</td>
            <td><div class="items-grid">${itemsHtml}</div></td>
            <td>
              <div class="history-perf-cell">
                <span class="perf-pill ${perfScoreClass(perfScore)}">${perfScore.toFixed(1)}</span>
                ${rankHtml}
                ${tagBadge}
              </div>
            </td>
          </tr>
        `;
      }).join('');

      return `
        <section class="scoreboard-team ${cls}">
          <div class="scoreboard-team-head">
            <div class="scoreboard-team-title">
              <span>${esc(team.team_label)}</span>
              <span class="badge ${resultCls}">${resultText}</span>
            </div>
            <div class="scoreboard-team-totals mono">
              <span>K/D/A: <strong style="color:var(--text)">${team.total_kills}/${team.total_deaths}/${team.total_assists}</strong></span>
              ${data.stats_enriched ? `<span>Damage: <strong style="color:var(--text)">${esc(formatNum(team.total_damage))}</strong></span>` : ''}
              ${data.stats_enriched ? `<span>Gold: <strong style="color:var(--text)">${esc(formatNum(team.total_gold))}</strong></span>` : ''}
            </div>
          </div>
          <div class="scoreboard-table-wrap">
            <table class="scoreboard-table">
              <thead>
                <tr>
                  <th>Player</th>
                  <th>KDA / KP</th>
                  <th>Damage</th>
                  <th>CS / Gold</th>
                  <th style="text-align:center">Vision</th>
                  <th>Items</th>
                  <th>Score / Tag</th>
                </tr>
              </thead>
              <tbody>${playersHtml}</tbody>
            </table>
          </div>
        </section>
      `;
    };

    els.matchDetailBody.innerHTML =
      renderTeam(data.blue_team, 'blue') +
      renderTeam(data.red_team, 'red');
  }

  async function toggleExpandPlayer(puuid) {
    if (state.expandedPuuids.has(puuid)) {
      state.expandedPuuids.delete(puuid);
      renderEncountersTable();
      return;
    }
    state.expandedPuuids.set(puuid, null);
    renderEncountersTable();
    try {
      const url = appendPuuidParam(`/api/encounters/${encodeURIComponent(puuid)}`, 'account_puuid');
      const detail = await apiFetch(url);
      state.expandedPuuids.set(puuid, detail);
      renderEncountersTable();
    } catch (err) {
      state.expandedPuuids.delete(puuid);
      showToast(`Failed to load details: ${err.message}`, 'err');
      renderEncountersTable();
    }
  }

  /* -------------------- Add / Remove Account Modals -------------------- */

  function openAddAccountModal() {
    els.addAccountFeedback.classList.add('hidden');
    els.addGameName.value = '';
    els.addTagLine.value = '';
    els.addPlatform.value = 'tr1';
    els.addAccountModal.classList.remove('hidden');
    setTimeout(() => els.addGameName.focus(), 40);
  }

  function closeAddAccountModal() {
    els.addAccountModal.classList.add('hidden');
  }

  function handleRiotIdSmartSplit() {
    const val = els.addGameName.value;
    if (val.includes('#')) {
      const idx = val.indexOf('#');
      const gn = val.slice(0, idx).trim();
      const tl = val.slice(idx + 1).replace(/#/g, '').trim();
      els.addGameName.value = gn;
      if (tl) els.addTagLine.value = tl;
    }
  }

  async function handleAddAccountSubmit(e) {
    e.preventDefault();
    handleRiotIdSmartSplit();
    const gameName = els.addGameName.value.trim();
    const tagLine = els.addTagLine.value.trim().replace(/^#/, '');
    const platform = els.addPlatform.value;
    if (!gameName || !tagLine) {
      els.addAccountFeedback.className = 'form-feedback error';
      els.addAccountFeedback.textContent = 'Please enter a valid Game Name and Tagline.';
      els.addAccountFeedback.classList.remove('hidden');
      return;
    }

    els.saveAddAccountBtn.disabled = true;
    els.saveAddAccountBtn.textContent = 'Verifying…';
    els.addAccountFeedback.classList.add('hidden');

    try {
      const res = await apiFetch('/api/accounts', {
        method: 'POST',
        body: JSON.stringify({ game_name: gameName, tag_line: tagLine, platform }),
      });
      state.accounts = res.accounts || [];
      const newAcc = res.account;
      showToast(`${newAcc.riot_id} (${newAcc.platform.toUpperCase()}) added; downloading missing matches.`);
      closeAddAccountModal();
      if (newAcc?.puuid) {
        state.activePuuid = '';
        await switchAccount(newAcc.puuid);
        ensureSyncPolling();
      } else {
        renderAccountTabs();
      }
    } catch (err) {
      els.addAccountFeedback.className = 'form-feedback error';
      els.addAccountFeedback.textContent = err.message;
      els.addAccountFeedback.classList.remove('hidden');
    } finally {
      els.saveAddAccountBtn.disabled = false;
      els.saveAddAccountBtn.textContent = 'Verify & Add';
    }
  }

  function openRemoveAccountModal(acc) {
    state.pendingRemoveAccount = acc;
    els.removeAccountFeedback.classList.add('hidden');
    els.removeAccountCopy.innerHTML = `<strong>${esc(acc.riot_id)} (${esc(acc.platform.toUpperCase())})</strong> will be closed from the top tab bar.`;
    els.removeAccountModal.classList.remove('hidden');
  }

  function closeRemoveAccountModal() {
    state.pendingRemoveAccount = null;
    els.removeAccountModal.classList.add('hidden');
  }

  async function handleConfirmRemoveAccount() {
    const acc = state.pendingRemoveAccount;
    if (!acc) return;
    els.confirmRemoveAccountBtn.disabled = true;
    els.removeAccountFeedback.classList.add('hidden');
    try {
      const res = await apiFetch(`/api/accounts/${encodeURIComponent(acc.puuid)}`, {
        method: 'DELETE',
      });
      state.accounts = res.accounts || [];
      state.liveCooldownUntilByPuuid.delete(acc.puuid);
      state.lastKnownMatchCountByPuuid.delete(acc.puuid);
      showToast(`Closed ${acc.riot_id} tab (archive preserved).`);
      closeRemoveAccountModal();

      if (state.activePuuid === acc.puuid && state.accounts.length > 0) {
        state.activePuuid = '';
        await switchAccount(state.accounts[0].puuid);
      } else {
        renderAccountTabs();
      }
    } catch (err) {
      els.removeAccountFeedback.className = 'form-feedback error';
      els.removeAccountFeedback.textContent = err.message;
      els.removeAccountFeedback.classList.remove('hidden');
    } finally {
      els.confirmRemoveAccountBtn.disabled = false;
    }
  }

  /* -------------------- Wire Events -------------------- */

  function bindEvents() {
    els.refreshAllBtn.addEventListener('click', async () => {
      els.refreshIcon.classList.add('spinning');
      els.refreshAllBtn.disabled = true;
      try {
        await checkLiveGame(true);
        await loadOverview();
        await loadEncounters(true);
      } finally {
        els.refreshIcon.classList.remove('spinning');
        els.refreshAllBtn.disabled = false;
      }
    });

    els.checkLiveBtn.addEventListener('click', () => checkLiveGame(true));
    els.previewLobbyBtn.addEventListener('click', () => loadLobbyPreview());
    els.exitPreviewBtn.addEventListener('click', () => checkLiveGame(false));

    els.runBackfillBtn.addEventListener('click', async () => {
      try {
        const res = await apiFetch(appendPuuidParam('/api/sync/backfill'), { method: 'POST' });
        if (Array.isArray(res.accounts)) {
          state.accounts = res.accounts;
          renderAccountTabs();
        }
        showToast(res.started ? 'Missing match & Riot ID scan started.' : 'Scan is already running or queued.');
        applySyncState(res.sync, true);
      } catch (err) {
        showToast(err.message, 'err');
      }
    });

    els.searchInput.addEventListener('input', () => {
      clearTimeout(state.searchDebounce);
      state.searchDebounce = setTimeout(() => {
        state.encounters.search = els.searchInput.value.trim();
        loadEncounters(true);
      }, 180);
    });

    els.queueFilterSelect.addEventListener('change', () => {
      state.encounters.queue = els.queueFilterSelect.value;
      loadEncounters(true);
    });

    els.sortSelect.addEventListener('change', () => {
      state.encounters.sort = els.sortSelect.value;
      loadEncounters(true);
    });

    els.includeSingleToggle.addEventListener('change', () => {
      if (els.includeSingleToggle.checked) {
        state.encounters.minGames = 1;
      } else {
        const activeMin = els.filterChips.querySelector('.chip.active[data-min]');
        state.encounters.minGames = activeMin ? Number(activeMin.dataset.min) : 2;
      }
      loadEncounters(true);
    });

    els.filterChips.querySelectorAll('.chip').forEach((chip) => {
      chip.addEventListener('click', () => {
        const { filter, min, nick } = chip.dataset;
        if (filter) {
          els.filterChips.querySelectorAll('.chip[data-filter]').forEach((c) => c.classList.remove('active'));
          chip.classList.add('active');
          state.encounters.relation = filter;
        } else if (min) {
          const already = chip.classList.contains('active');
          els.filterChips.querySelectorAll('.chip[data-min]').forEach((c) => c.classList.remove('active'));
          if (already) {
            state.encounters.minGames = els.includeSingleToggle.checked ? 1 : 2;
          } else {
            chip.classList.add('active');
            els.includeSingleToggle.checked = false;
            state.encounters.minGames = Number(min);
          }
        } else if (nick) {
          chip.classList.toggle('active');
          state.encounters.nickChanged = chip.classList.contains('active');
        }
        loadEncounters(true);
      });
    });

    els.loadMoreBtn.addEventListener('click', () => {
      state.encounters.offset += state.encounters.limit;
      loadEncounters(false);
    });

    // Modals
    els.addAccountBtn.addEventListener('click', openAddAccountModal);
    els.closeAddAccountModal.addEventListener('click', closeAddAccountModal);
    els.cancelAddAccountBtn.addEventListener('click', closeAddAccountModal);
    els.addAccountModal.addEventListener('click', (e) => {
      if (e.target === els.addAccountModal) closeAddAccountModal();
    });
    els.addGameName.addEventListener('input', handleRiotIdSmartSplit);
    els.addAccountForm.addEventListener('submit', handleAddAccountSubmit);

    els.closeRemoveAccountModal.addEventListener('click', closeRemoveAccountModal);
    els.cancelRemoveAccountBtn.addEventListener('click', closeRemoveAccountModal);
    els.removeAccountModal.addEventListener('click', (e) => {
      if (e.target === els.removeAccountModal) closeRemoveAccountModal();
    });
    els.confirmRemoveAccountBtn.addEventListener('click', handleConfirmRemoveAccount);

    els.closeMatchDetailModal.addEventListener('click', closeMatchDetailModal);
    els.matchDetailModal.addEventListener('click', (e) => {
      if (e.target === els.matchDetailModal) closeMatchDetailModal();
    });

    document.addEventListener('click', (e) => {
      const row = e.target.closest('tr.history-row-clickable');
      if (!row) return;
      const matchId = row.dataset.matchId;
      if (matchId) {
        openMatchDetailModal(matchId, row.dataset.focusPuuid || '');
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (!els.matchDetailModal.classList.contains('hidden')) closeMatchDetailModal();
      if (!els.addAccountModal.classList.contains('hidden')) closeAddAccountModal();
      if (!els.removeAccountModal.classList.contains('hidden')) closeRemoveAccountModal();
    });
  }

  async function init() {
    bindEvents();
    try {
      const saved = localStorage.getItem(ACTIVE_ACCOUNT_STORAGE_KEY);
      if (saved) state.activePuuid = saved;
    } catch {}

    await loadOverview().catch(() => {});
    await Promise.allSettled([
      loadEncounters(true),
      checkLiveGame(true),
    ]);
  }

  init();
})();
