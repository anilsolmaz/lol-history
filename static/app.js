(() => {
  'use strict';

  const state = {
    overview: null,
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
    expandedPuuids: new Map(), // puuid -> detail data
    syncPollTimer: null,
    liveTimerInterval: null,
    liveBaseLengthSec: 0,
    liveFetchedAtMs: 0,
    lastKnownMatchCount: -1,
    isPreviewMode: false,
    searchDebounce: null,
  };

  const els = {
    accountRiotId: document.getElementById('accountRiotId'),
    accountPlatform: document.getElementById('accountPlatform'),
    syncIndicatorText: document.getElementById('syncIndicatorText'),
    syncStatusDot: document.getElementById('syncStatusDot'),
    refreshAllBtn: document.getElementById('refreshAllBtn'),
    refreshIcon: document.getElementById('refreshIcon'),
    openApiKeyBtn: document.getElementById('openApiKeyBtn'),
    bannerUpdateKeyBtn: document.getElementById('bannerUpdateKeyBtn'),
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
    apiKeyModal: document.getElementById('apiKeyModal'),
    closeApiKeyModal: document.getElementById('closeApiKeyModal'),
    cancelApiKeyBtn: document.getElementById('cancelApiKeyBtn'),
    apiKeyForm: document.getElementById('apiKeyForm'),
    currentMaskedKey: document.getElementById('currentMaskedKey'),
    newApiKeyInput: document.getElementById('newApiKeyInput'),
    cfgGameName: document.getElementById('cfgGameName'),
    cfgTagLine: document.getElementById('cfgTagLine'),
    cfgPlatform: document.getElementById('cfgPlatform'),
    apiKeyFeedback: document.getElementById('apiKeyFeedback'),
    saveApiKeyBtn: document.getElementById('saveApiKeyBtn'),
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

  function formatDate(ms) {
    if (!ms) return '—';
    const d = new Date(Number(ms));
    return d.toLocaleDateString('tr-TR', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
    });
  }

  function formatDateTime(ms) {
    if (!ms) return '—';
    const d = new Date(Number(ms));
    return d.toLocaleString('tr-TR', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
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
    if (s <= 0) return 'Neredeyse tamamlandı';
    if (s < 60) return `~${s} sn kaldı`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `~${m} dk ${rem} sn kaldı`;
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

  /* -------------------- Overview & Sync -------------------- */

  async function loadOverview() {
    const data = await apiFetch('/api/overview');
    state.overview = data;

    els.accountRiotId.textContent = data.account?.riot_id || 'JitanX#SFO';
    els.accountPlatform.textContent = (data.account?.platform || 'na1').toUpperCase();
    els.footerMeta.textContent = `Data Dragon ${data.ddragon_version || '—'}`;

    const s = data.stats || {};
    els.statTotalMatches.textContent = String(s.total_matches ?? 0);
    if (s.oldest_match_at && s.newest_match_at) {
      els.statDateRange.textContent = `${formatDate(s.oldest_match_at)} — ${formatDate(s.newest_match_at)}`;
    } else {
      els.statDateRange.textContent = 'Henüz maç yok';
    }

    els.statRecord.textContent = `${s.wins ?? 0}G - ${s.losses ?? 0}M`;
    els.statWinRate.textContent = `%${s.win_rate ?? 0} kazanma oranı${s.remakes ? ` (${s.remakes} remake)` : ''}`;
    els.statUniquePlayers.textContent = String(s.unique_players ?? 0);
    els.statRepeatPlayers.textContent = String(s.repeat_players ?? 0);
    if (s.most_encountered) {
      els.statMostEncountered.textContent = `En sık: ${s.most_encountered.riot_id} (${s.most_encountered.count} maç)`;
    } else {
      els.statMostEncountered.textContent = 'En sık denk gelinen';
    }
    els.statNickChanged.textContent = String(s.nick_changed_players ?? 0);

    applySyncState(data.sync);
  }

  function applySyncState(sync) {
    if (!sync) return;
    const st = sync.state || 'idle';
    const isBusy = Boolean(sync.is_running) || ['discovering', 'backfilling', 'incremental'].includes(st);
    const isKeyProblem = ['api_key_expired', 'unconfigured'].includes(st);

    els.syncStatusDot.className = 'status-dot ' + (isKeyProblem || st === 'error' ? 'error' : isBusy ? 'busy' : 'ok');
    if (isKeyProblem) {
      els.syncIndicatorText.textContent = 'API Key Gerekli';
      els.apiKeyBanner.classList.remove('hidden');
      if (sync.last_error) {
        els.apiKeyBannerDetail.textContent = sync.last_error;
      }
    } else {
      els.apiKeyBanner.classList.add('hidden');
      els.syncIndicatorText.textContent = isBusy
        ? (sync.rate_limit_wait_sec > 0 ? `Rate limit (${sync.rate_limit_wait_sec}s)` : 'Senkronize ediliyor…')
        : `${sync.total_in_db ?? 0} maç arşivde`;
    }

    if (isBusy || sync.rate_limit_wait_sec > 0) {
      els.syncProgressBar.classList.remove('hidden');
      els.syncPhaseLabel.textContent = sync.phase_label || 'Senkronizasyon çalışıyor…';
      const total = sync.total_discovered || 0;
      const done = total ? Math.max(0, total - (sync.remaining || 0)) : sync.total_in_db || 0;
      els.syncProgressMeta.textContent = total
        ? `${done} / ${total} maç (%${sync.progress_pct ?? 0})`
        : `${sync.total_in_db ?? 0} maç DB'de`;
      els.syncProgressFill.style.width = `${Math.min(100, Math.max(2, Number(sync.progress_pct) || 0))}%`;
      els.syncProgressFoot.innerHTML = `
        <span>Yeni indirilen: <strong>+${sync.fetched_this_run ?? 0}</strong> · Kalan: <strong>${sync.remaining ?? 0}</strong></span>
        <span class="mono">${sync.rate_limit_wait_sec > 0 ? `429 Retry-After: ${sync.rate_limit_wait_sec} sn` : formatEta(sync.eta_seconds)}</span>
      `;
      ensureSyncPolling();
    } else {
      els.syncProgressBar.classList.add('hidden');
      stopSyncPolling();
    }

    if (state.lastKnownMatchCount !== -1 && (sync.total_in_db ?? 0) > state.lastKnownMatchCount) {
      loadEncounters(false);
    }
    state.lastKnownMatchCount = sync.total_in_db ?? 0;
  }

  function ensureSyncPolling() {
    if (state.syncPollTimer) return;
    state.syncPollTimer = setInterval(async () => {
      try {
        const sync = await apiFetch('/api/sync/status');
        applySyncState(sync);
        if (!sync.is_running && !['discovering', 'backfilling', 'incremental'].includes(sync.state)) {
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

  function renderMatchHistoryTable(matches) {
    if (!matches || !matches.length) {
      return '<div class="old-nicks">Önceki maç kaydı bulunamadı.</div>';
    }
    const rows = matches.map((m) => {
      const relationBadge = m.same_team
        ? '<span class="badge badge-ally">Aynı Takım</span>'
        : '<span class="badge badge-enemy">Rakip</span>';
      const resultBadge = m.is_remake
        ? '<span class="badge badge-remake">Remake</span>'
        : (m.my_win
          ? '<span class="badge badge-win">Galibiyet</span>'
          : '<span class="badge badge-loss">Mağlubiyet</span>');
      const kda = `${m.their_kills}/${m.their_deaths}/${m.their_assists}`;
      const myKda = `${m.my_kills}/${m.my_deaths}/${m.my_assists}`;
      return `
        <tr>
          <td class="mono">${esc(formatDateTime(m.game_creation))}</td>
          <td class="mono">${esc(formatDuration(m.game_duration))}</td>
          <td>${esc(m.queue_label)}</td>
          <td>${relationBadge}</td>
          <td>
            <span class="champ-cell">
              ${m.their_champion_icon ? `<img class="champ-icon-sm" src="${esc(m.their_champion_icon)}" alt="${esc(m.their_champion_display)}" loading="lazy" />` : ''}
              <span>${esc(m.their_champion_display || m.their_champion_name)}</span>
            </span>
          </td>
          <td class="mono">${esc(kda)}</td>
          <td>
            <span class="champ-cell">
              ${m.my_champion_icon ? `<img class="champ-icon-sm" src="${esc(m.my_champion_icon)}" alt="${esc(m.my_champion_display)}" loading="lazy" />` : ''}
              <span class="mono" style="color:var(--text-muted)">${esc(myKda)}</span>
            </span>
          </td>
          <td>${resultBadge}</td>
        </tr>
      `;
    }).join('');

    return `
      <div class="history-table-wrap">
        <table class="history-table">
          <thead>
            <tr>
              <th>Tarih</th>
              <th>Süre</th>
              <th>Mod</th>
              <th>İlişki</th>
              <th>Şampiyonu</th>
              <th>KDA</th>
              <th>Benim Maçım</th>
              <th>Sonuç</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `;
  }

  function renderActiveLobby(data) {
    stopLiveClock();

    if (data.is_preview) {
      els.previewNotice.classList.remove('hidden');
      els.exitPreviewBtn.classList.remove('hidden');
      els.previewLobbyBtn.classList.add('hidden');
      const resLabel = data.preview_match_result ? 'Galibiyet' : 'Mağlubiyet';
      els.previewNoticeText.textContent = `Gerçek canlı maç değil — ${formatDateTime(data.preview_match_creation)} tarihli ${data.queue_label} (${resLabel}) maçı örnek alındı. Diğer oyuncular önceki tüm maçlara göre sorgulandı.`;
    } else {
      els.previewNotice.classList.add('hidden');
      els.exitPreviewBtn.classList.add('hidden');
      els.previewLobbyBtn.classList.remove('hidden');
    }

    const recognized = data.recognized_players || [];
    const summaryBadge = recognized.length > 0
      ? `<span class="live-summary-badge warn">${recognized.length} tanıdık oyuncu tespit edildi</span>`
      : `<span class="live-summary-badge calm">Bu lobide daha önce karşılaştığın oyuncu yok</span>`;

    const clockHtml = data.is_preview
      ? `<span class="live-clock">${esc(formatDuration(data.game_length))} (Arşiv)</span>`
      : `<span class="live-clock" id="liveMatchClock">${esc(formatDuration(data.game_length))}</span>`;

    const alertCardsHtml = recognized.length > 0
      ? `
        <div class="alerts-section">
          <h3 class="alerts-heading">Tanıdık Oyuncu Uyarı Kartları</h3>
          ${recognized.map((p) => {
            const enc = p.encounter;
            const teamCls = p.team_id === 100 ? 'badge-blue' : 'badge-red';
            const scoreCls = enc.my_wins > enc.my_losses ? 'positive' : enc.my_losses > enc.my_wins ? 'negative' : '';
            const oldNicksHtml = enc.previous_names && enc.previous_names.length
              ? `<span class="old-nicks">(eski nick: ${esc(enc.previous_names.join(', '))})</span>`
              : '';
            const nthLabel = data.is_preview
              ? `${enc.next_encounter_number}. Karşılaşma`
              : `${enc.next_encounter_number}. Karşılaşma`;
            return `
              <article class="encounter-alert-card">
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
                        Şampiyon: <strong style="color:var(--text)">${esc(p.champion_name)}</strong>
                        · Önceki: ${enc.same_team_count} kez aynı takım, ${enc.enemy_team_count} kez rakip
                      </span>
                    </div>
                  </div>
                  <div class="alert-kpis">
                    <span class="encounter-nth">${esc(nthLabel)}</span>
                    <span class="score-pill ${scoreCls}">${enc.my_wins}G - ${enc.my_losses}M</span>
                  </div>
                </div>
                ${renderMatchHistoryTable(enc.matches)}
              </article>
            `;
          }).join('')}
        </div>
      `
      : '';

    const renderTeamRows = (players) => players.map((p) => {
      const classes = ['roster-row'];
      if (p.is_recognized) classes.push('is-recognized');
      if (p.is_me) classes.push('is-me');
      const prevHint = p.encounter?.previous_names?.length
        ? ` · eski: ${esc(p.encounter.previous_names.join(', '))}`
        : '';
      let rightBadge = '<span style="font-size:11.5px;color:var(--text-dim)">İlk kez</span>';
      if (p.is_me) {
        rightBadge = '<span class="badge badge-me">Sen</span>';
      } else if (p.is_bot) {
        rightBadge = '<span class="badge badge-remake">Bot</span>';
      } else if (p.encounter) {
        rightBadge = `<span class="badge" style="background:rgba(229,169,60,0.2);color:#f3c46c">${p.encounter.next_encounter_number}. maç · ${p.encounter.my_wins}G-${p.encounter.my_losses}M</span>`;
      }
      return `
        <div class="${classes.join(' ')}">
          <div class="roster-player">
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
        ${summaryBadge}
      </div>
      ${alertCardsHtml}
      <div class="teams-grid">
        <div class="team-panel blue">
          <div class="team-panel-header">
            <span>Mavi Takım (Team 100)</span>
            <span class="mono">${data.blue_team.length} oyuncu</span>
          </div>
          ${renderTeamRows(data.blue_team)}
        </div>
        <div class="team-panel red">
          <div class="team-panel-header">
            <span>Kırmızı Takım (Team 200)</span>
            <span class="mono">${data.red_team.length} oyuncu</span>
          </div>
          ${renderTeamRows(data.red_team)}
        </div>
      </div>
    `;

    if (!data.is_preview) {
      startLiveClock(data.game_length);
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
      syncBadgeHtml = `<div class="sync-feedback-line" style="color:#f4a4a4;border-color:rgba(217,88,88,0.35)">API Key süresi dolmuş. Yeni anahtar girin.</div>`;
    } else if (data.error === 'api_error') {
      syncBadgeHtml = `<div class="sync-feedback-line">${esc(data.message)}</div>`;
    } else if (syncInfo?.added_matches > 0) {
      syncBadgeHtml = `<div class="sync-feedback-line added">+${syncInfo.added_matches} yeni maç otomatik olarak arşive eklendi</div>`;
    } else if (syncInfo?.status === 'busy') {
      syncBadgeHtml = `<div class="sync-feedback-line">Arka plan backfill çalışıyor; canlı kontrol aktif.</div>`;
    } else {
      syncBadgeHtml = `<div class="sync-feedback-line">Son kontrol: ${esc(formatDateTime(data.checked_at))} · Arşiv güncel</div>`;
    }

    const recent = data.recent_matches || [];
    const recentHtml = recent.length
      ? recent.map((m) => `
          <div class="recent-mini-row" data-preview-match="${esc(m.match_id)}" title="Bu maçı lobi önizleme modunda aç">
            ${m.my_champion_icon ? `<img class="recent-mini-champ" src="${esc(m.my_champion_icon)}" alt="${esc(m.my_champion_display)}" />` : '<span class="recent-mini-champ"></span>'}
            <div class="recent-mini-meta">
              <strong>${esc(m.my_champion_display || m.my_champion_name)} · ${esc(m.queue_label)}</strong>
              <span>${esc(formatDateTime(m.game_creation))} · ${esc(formatDuration(m.game_duration))}</span>
            </div>
            <span class="mono" style="font-size:12px;color:var(--text-muted)">${m.my_kills}/${m.my_deaths}/${m.my_assists}</span>
            <span class="badge ${m.is_remake ? 'badge-remake' : m.my_win ? 'badge-win' : 'badge-loss'}">${m.is_remake ? 'Remake' : m.my_win ? 'G' : 'M'}</span>
          </div>
        `).join('')
      : `<div style="font-size:12.5px;color:var(--text-dim)">Henüz arşivlenmiş maç yok.</div>`;

    els.liveContainer.innerHTML = `
      <div class="state-panel">
        <div class="idle-layout">
          <div>
            <div class="idle-headline">
              <span class="idle-icon" aria-hidden="true">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M9 10h.01"/><path d="M15 10h.01"/><path d="M9 15h6"/></svg>
              </span>
              <h3>${esc(data.message || 'Şu an aktif maç bulunamadı')}</h3>
            </div>
            <p class="idle-copy">
              Maça girdiğinizde <strong>Yenile</strong> veya <strong>Lobiyi Kontrol Et</strong> butonuna basmanız yeterli; 9 oyuncu anında kalıcı PUUID arşivinizde taranır ve geçmişiniz olanlar yüksek görünürlüklü uyarı kartıyla listelenir.
            </p>
            ${syncBadgeHtml}
          </div>
          <div class="recent-mini-list">
            <div class="recent-mini-title">Son Maçlar (Önizlemek için tıklayın)</div>
            ${recentHtml}
          </div>
        </div>
      </div>
    `;

    els.liveContainer.querySelectorAll('[data-preview-match]').forEach((row) => {
      row.addEventListener('click', () => loadLobbyPreview(row.dataset.previewMatch));
    });
  }

  async function checkLiveGame(includeSync = true) {
    state.isPreviewMode = false;
    els.checkLiveBtn.disabled = true;
    try {
      const data = await apiFetch(`/api/live?sync=${includeSync ? 'true' : 'false'}`);
      if (data.in_game) {
        renderActiveLobby(data);
      } else {
        renderIdleLobby(data);
      }
      if (data.incremental_sync?.added_matches > 0) {
        showToast(`${data.incremental_sync.added_matches} yeni maç arşive eklendi.`);
        await loadOverview();
        await loadEncounters(false);
      }
    } catch (err) {
      els.liveContainer.innerHTML = `<div class="state-panel" style="color:#f4a4a4">Canlı lobi kontrolü başarısız: ${esc(err.message)}</div>`;
    } finally {
      els.checkLiveBtn.disabled = false;
    }
  }

  async function loadLobbyPreview(matchId = null) {
    state.isPreviewMode = true;
    const qs = matchId ? `?match_id=${encodeURIComponent(matchId)}` : '';
    try {
      const data = await apiFetch(`/api/live/preview${qs}`);
      if (data.in_game) {
        renderActiveLobby(data);
        showToast('Son maç önizleme modunda açıldı.');
      } else {
        showToast(data.message || 'Önizleme verisi bulunamadı.', 'err');
      }
    } catch (err) {
      showToast(`Önizleme hatası: ${err.message}`, 'err');
    }
  }

  /* -------------------- Encounters Table -------------------- */

  function buildEncountersQuery() {
    const p = new URLSearchParams();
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

  async function loadEncounters(resetOffset = true) {
    if (resetOffset) {
      state.encounters.offset = 0;
    }
    try {
      const data = await apiFetch(`/api/encounters?${buildEncountersQuery()}`);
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
      els.encountersBody.innerHTML = `<tr><td colspan="7" class="table-empty" style="color:#f4a4a4">Hata: ${esc(err.message)}</td></tr>`;
    }
  }

  function renderEncountersTable() {
    const { items, total } = state.encounters;
    els.resultsCount.textContent = `${total} oyuncu`;

    if (!items.length) {
      const hint = state.encounters.search && state.encounters.minGames > 1
        ? ` — "1 maçlıkları dahil et" kutusunu işaretleyerek tek karşılaşmaları da arayabilirsiniz.`
        : '';
      els.encountersBody.innerHTML = `<tr><td colspan="7" class="table-empty">Eşleşen oyuncu bulunamadı${hint}</td></tr>`;
      els.paginationRow.classList.add('hidden');
      return;
    }

    const html = items.map((p) => {
      const isExpanded = state.expandedPuuids.has(p.puuid);
      const prevHtml = p.previous_names && p.previous_names.length
        ? `<div class="player-aliases">eski: ${esc(p.previous_names.join(', '))}</div>`
        : '';
      const nickBadge = p.previous_names && p.previous_names.length
        ? `<span class="badge badge-nick">Nick Değiştirdi</span>`
        : '';
      const champsHtml = (p.top_champions_meta || []).map((c) =>
        `<img src="${esc(c.icon_url)}" alt="${esc(c.name)}" title="${esc(c.name)}" loading="lazy" />`
      ).join('');
      const wrColor = p.win_rate >= 55 ? 'var(--win)' : p.win_rate <= 45 ? 'var(--loss)' : 'var(--text)';

      let rowHtml = `
        <tr class="player-row ${isExpanded ? 'expanded' : ''}" data-puuid="${esc(p.puuid)}">
          <td>
            <div class="player-cell-main">
              <div class="player-cell-top">
                <span class="player-name">${esc(p.current_riot_id)}</span>
                ${nickBadge}
              </div>
              ${prevHtml}
            </div>
          </td>
          <td><span class="games-count-badge">${p.total_games} maç</span></td>
          <td>
            <div class="record-block">
              <span class="mono" style="font-weight:600;color:${wrColor}">${p.my_wins}G - ${p.my_losses}M</span>
              <span class="record-wr mono">%${p.win_rate}</span>
            </div>
          </td>
          <td>
            <div class="split-lines">
              <span class="split-ally mono">${p.same_team_games ? `Aynı: ${p.same_team_games} (${p.same_team_wins}G-${p.same_team_losses}M)` : 'Aynı: 0'}</span>
              <span class="split-enemy mono">${p.enemy_team_games ? `Rakip: ${p.enemy_team_games} (${p.enemy_team_wins}G-${p.enemy_team_losses}M)` : 'Rakip: 0'}</span>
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
            <td colspan="7">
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
      els.loadMoreBtn.textContent = `Daha Fazla Göster (${items.length} / ${total})`;
    } else {
      els.paginationRow.classList.add('hidden');
    }

    els.encountersBody.querySelectorAll('tr.player-row').forEach((tr) => {
      tr.addEventListener('click', () => toggleExpandPlayer(tr.dataset.puuid));
    });
  }

  function renderPlayerDetailDrawer(detail) {
    if (!detail) {
      return '<div style="color:var(--text-muted);font-size:12.5px">Detaylar yükleniyor…</div>';
    }
    const aliases = detail.aliases || [];
    const aliasHtml = aliases.length > 1
      ? `
        <div class="alias-timeline">
          <span class="alias-timeline-label">Nick Geçmişi:</span>
          ${aliases.map((a) => `<span class="alias-pill" title="İlk: ${esc(formatDate(a.first_seen_at))} · Son: ${esc(formatDate(a.last_seen_at))}">${esc(a.riot_id)} (${a.match_count > 0 ? `${a.match_count} maç` : 'Güncel Riot ID'})</span>`).join('')}
        </div>
      `
      : '';
    return aliasHtml + renderMatchHistoryTable(detail.matches);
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
      const detail = await apiFetch(`/api/encounters/${encodeURIComponent(puuid)}`);
      state.expandedPuuids.set(puuid, detail);
      renderEncountersTable();
    } catch (err) {
      state.expandedPuuids.delete(puuid);
      showToast(`Detay yüklenemedi: ${err.message}`, 'err');
      renderEncountersTable();
    }
  }

  /* -------------------- API Key Modal -------------------- */

  async function openApiKeyModal() {
    els.apiKeyFeedback.classList.add('hidden');
    els.newApiKeyInput.value = '';
    els.apiKeyModal.classList.remove('hidden');
    try {
      const cfg = await apiFetch('/api/settings');
      els.currentMaskedKey.textContent = cfg.masked_api_key || 'Tanımlı değil';
      els.cfgGameName.value = cfg.game_name || 'JitanX';
      els.cfgTagLine.value = cfg.tag_line || 'SFO';
      els.cfgPlatform.value = cfg.platform || 'na1';
    } catch {
      els.currentMaskedKey.textContent = 'Okunamadı';
    }
    setTimeout(() => els.newApiKeyInput.focus(), 40);
  }

  function closeApiKeyModal() {
    els.apiKeyModal.classList.add('hidden');
  }

  async function handleApiKeySubmit(e) {
    e.preventDefault();
    const apiKey = els.newApiKeyInput.value.trim();
    if (!apiKey) return;

    els.saveApiKeyBtn.disabled = true;
    els.saveApiKeyBtn.textContent = 'Doğrulanıyor…';
    els.apiKeyFeedback.classList.add('hidden');

    try {
      const res = await apiFetch('/api/settings/api-key', {
        method: 'POST',
        body: JSON.stringify({
          api_key: apiKey,
          game_name: els.cfgGameName.value.trim() || null,
          tag_line: els.cfgTagLine.value.trim() || null,
          platform: els.cfgPlatform.value,
        }),
      });
      els.apiKeyFeedback.className = 'form-feedback success';
      els.apiKeyFeedback.textContent = `Başarılı! ${res.riot_id} doğrulandı (${res.masked_api_key}). Senkronizasyon başlatıldı.`;
      els.apiKeyFeedback.classList.remove('hidden');
      showToast('Riot API Key güncellendi ve doğrulandı.');
      await loadOverview();
      ensureSyncPolling();
      setTimeout(() => {
        closeApiKeyModal();
        checkLiveGame(false);
      }, 900);
    } catch (err) {
      els.apiKeyFeedback.className = 'form-feedback error';
      els.apiKeyFeedback.textContent = err.message;
      els.apiKeyFeedback.classList.remove('hidden');
    } finally {
      els.saveApiKeyBtn.disabled = false;
      els.saveApiKeyBtn.textContent = 'Doğrula ve Kaydet';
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
        const res = await apiFetch('/api/sync/backfill', { method: 'POST' });
        showToast(res.started ? 'Tam arşiv taraması başlatıldı.' : 'Tarama zaten çalışıyor.');
        applySyncState(res.sync);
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

    els.openApiKeyBtn.addEventListener('click', openApiKeyModal);
    els.bannerUpdateKeyBtn.addEventListener('click', openApiKeyModal);
    els.closeApiKeyModal.addEventListener('click', closeApiKeyModal);
    els.cancelApiKeyBtn.addEventListener('click', closeApiKeyModal);
    els.apiKeyModal.addEventListener('click', (e) => {
      if (e.target === els.apiKeyModal) closeApiKeyModal();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !els.apiKeyModal.classList.contains('hidden')) {
        closeApiKeyModal();
      }
    });
    els.apiKeyForm.addEventListener('submit', handleApiKeySubmit);
  }

  async function init() {
    bindEvents();
    await loadOverview().catch(() => {});
    await Promise.allSettled([
      loadEncounters(true),
      checkLiveGame(true),
    ]);
  }

  init();
})();
