// 视频合成页面：候选池勾选、本集编排拖放排序、集列表操作。原生 HTML5 drag，无新依赖。
(function () {
  'use strict';
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  let pool = [];
  let plan = []; // 已选歌曲（顺序即合成顺序）
  let episodeNo = null;
  let pollTimer = null;
  let detailEpisode = null;
  // 投稿防重入：epNo -> {phase:'confirming'|'starting'|'uploading'}
  // 确认弹窗/请求/上传全程占位，重复点击直接忽略，确认只弹一次；
  // 异步投稿终态（published / 回 built）由轮询检测并只提示一次。
  const publishing = new Map();

  const $ = (id) => document.getElementById(id);
  const fmtDur = (s) => `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, '0')}`;
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const ytUrl = (item) => `https://www.youtube.com/watch?v=${encodeURIComponent(item.video_id)}`;
  const ytLink = (item) => `<a class="comp-yt" href="${ytUrl(item)}" target="_blank" rel="noopener"
      title="在 YouTube 打开" aria-label="在 YouTube 打开"><i class="bi bi-youtube"></i></a>`;
  // 拖放数据约定：候选池 pool:<video_id>，编排区 plan:<index>
  const DRAG_TYPE = 'application/x-compilation';

  // macOS 式通知横幅：右上角固定定位卡片，多条堆叠，自动消失，可手动关闭
  const TOAST_META = {
    success: { title: '成功', icon: 'bi-check-lg', duration: 3000 },
    danger: { title: '出错了', icon: 'bi-exclamation-lg', duration: 5000 },
    warning: { title: '注意', icon: 'bi-exclamation-triangle-fill', duration: 5000 },
    info: { title: '提示', icon: 'bi-info-lg', duration: 4000 },
  };
  function showToast(message, type = 'danger') {
    const meta = TOAST_META[type] || TOAST_META.info;
    const box = $('compilationToasts');
    const toast = document.createElement('div');
    toast.className = `comp-toast comp-toast-${type in TOAST_META ? type : 'info'}`;
    toast.setAttribute('role', type === 'danger' ? 'alert' : 'status');
    toast.innerHTML = `<span class="comp-toast-icon"><i class="bi ${meta.icon}"></i></span>
      <span class="comp-toast-main">
        <span class="comp-toast-title">${meta.title}</span>
        <span class="comp-toast-body d-block"></span>
      </span>
      <button type="button" class="comp-toast-close" aria-label="关闭通知">
        <i class="bi bi-x-lg"></i></button>`;
    toast.querySelector('.comp-toast-body').textContent = message;
    let timer = null;
    const dismiss = () => {
      if (toast.classList.contains('leaving')) return;
      clearTimeout(timer);
      toast.classList.add('leaving');
      setTimeout(() => toast.remove(), 320);
    };
    toast.querySelector('.comp-toast-close').addEventListener('click', dismiss);
    box.appendChild(toast);
    timer = setTimeout(dismiss, meta.duration);
  }

  async function api(path, options = {}) {
    const resp = await fetch(path, {
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.success === false) {
      throw new Error(data.message || `请求失败 ${resp.status}`);
    }
    return data;
  }

  const langLabel = (item) => item.language_label
    || (item.category === 'EN+ZH bilingual single' ? '中英双语' : item.language);
  function planLanguage() {
    return plan.length ? plan[0].language : '';
  }

  // 修剪：trim_start/trim_end 为 null/undefined=自动（片头保留，
  // 片尾非末首自动去品牌约 7.7 秒）；数字含 0=手动按数字裁。
  const BRAND_SECONDS = 7.7;
  const TRIM_PRESETS = {
    auto: [null, null],
    tail: [0, BRAND_SECONDS],
    head: [BRAND_SECONDS, 0],
    both: [BRAND_SECONDS, BRAND_SECONDS],
    none: [0, 0],
  };
  function effectiveDuration(item, idx, list = plan) {
    const head = item.trim_start != null ? Number(item.trim_start) : 0;
    const tail = item.trim_end != null ? Number(item.trim_end)
      : (idx === list.length - 1 ? 0 : BRAND_SECONDS);
    return Math.max(0, Number(item.duration || 0) - head - tail);
  }
  function trimLabel(item) {
    if (item.trim_start == null && item.trim_end == null) return '';
    const fmt = (v) => (v == null ? '自动' : `${Number(v)}s`);
    return ` · 修剪 头${fmt(item.trim_start)}/尾${fmt(item.trim_end)}`;
  }

  function renderPlan() {
    const total = plan.reduce((sum, i, idx) => sum + effectiveDuration(i, idx), 0);
    const lang = planLanguage();
    $('planEpisodeBadge').textContent = episodeNo ? `第${episodeNo}集` : '第-集';
    if (plan.length) {
      const minutes = Math.round(total / 60);
      let title = `${lang}儿歌合集｜wekiz 经典启蒙儿歌${minutes}分钟超长版 第${episodeNo || '-'}集`;
      if (lang === '英文' && window.COMPILATION_ZH_SUBTITLES) title += ' 中文字幕';
      $('planTitle').textContent = title;
      $('planSummary').textContent = `${plan.length}首 · 总时长 ${fmtDur(total)}`;
    } else {
      $('planTitle').textContent = '尚未选歌';
      $('planSummary').textContent = '';
    }
    $('subtitlePendingAlert').classList.toggle('d-none',
      !(lang === '英文' && window.COMPILATION_ZH_SUBTITLES));

    const list = $('planList');
    list.innerHTML = '';
    if (!plan.length) {
      list.innerHTML = '<div class="comp-plan-empty">从左侧候选池拖歌曲到这里<br>或勾选加入</div>';
      return;
    }
    plan.forEach((item, idx) => {
      const row = document.createElement('div');
      row.className = 'comp-row comp-plan-row';
      row.draggable = true;
      row.dataset.index = idx;
      row.innerHTML = `<i class="bi bi-grip-vertical comp-grip"></i>
        <span class="text-muted comp-plan-index">${idx + 1}.</span>
        <span class="comp-main-text">
          <span class="comp-title" title="${esc(item.title)}">${esc(item.title)}</span>
          <span class="comp-meta">${esc(item.channel || '')} · ${esc(langLabel(item) || '')} · ${fmtDur(item.duration || 0)}${esc(trimLabel(item))}</span>
        </span>${ytLink(item)}`;
      const trimBtn = document.createElement('button');
      trimBtn.className = 'btn btn-sm btn-outline-secondary comp-trim-btn'
        + (item.trim_start != null || item.trim_end != null ? ' is-set' : '');
      trimBtn.textContent = '修剪';
      trimBtn.onclick = () => openTrim(idx);
      row.appendChild(trimBtn);
      const remove = document.createElement('button');
      remove.className = 'btn btn-sm btn-outline-danger comp-remove-btn';
      remove.textContent = '移出';
      remove.onclick = () => { plan.splice(idx, 1); renderPlan(); renderPool(); };
      row.appendChild(remove);
      row.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData(DRAG_TYPE, `plan:${idx}`);
        e.dataTransfer.setData('text/plain', item.title);
        e.dataTransfer.effectAllowed = 'move';
      });
      row.addEventListener('dragover', (e) => {
        if (!e.dataTransfer.types.includes(DRAG_TYPE)) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
      });
      row.addEventListener('drop', (e) => {
        e.preventDefault();
        e.stopPropagation();
        $('planList').classList.remove('comp-drop-active');
        const data = e.dataTransfer.getData(DRAG_TYPE);
        const rect = row.getBoundingClientRect();
        const after = e.clientY > rect.top + rect.height / 2;
        let to = Number(row.dataset.index) + (after ? 1 : 0);
        if (data.startsWith('pool:')) {
          addToPlanById(data.slice(5), to);
        } else if (data.startsWith('plan:')) {
          const from = Number(data.slice(5));
          if (Number.isNaN(from)) return;
          const [moved] = plan.splice(from, 1);
          if (from < to) to -= 1;
          plan.splice(to, 0, moved);
          renderPlan();
        }
      });
      list.appendChild(row);
    });
  }

  function addToPlan(item, insertAt) {
    if (plan.some((i) => i.video_id === item.video_id)) return;
    const lang = planLanguage();
    if (lang && item.language !== lang) {
      // 语言不混排：编排时即时拦截
      showToast(`语言混排拦截：本集语言是${lang}，不能加入${item.language}歌曲《${item.title}》`);
      return;
    }
    if (item.cc_by === false) {
      showToast(`《${item.title}》非 CC BY，不能加入本集`);
      return;
    }
    if (insertAt == null || insertAt >= plan.length) plan.push(item);
    else plan.splice(Math.max(0, insertAt), 0, item);
    renderPlan();
    renderPool();
  }

  function addToPlanById(videoId, insertAt) {
    const item = pool.find((i) => i.video_id === videoId);
    if (!item) { showToast('该歌曲不在当前候选池列表中，先清除筛选再拖'); return; }
    if (item.used || item.selectable === false) {
      showToast(`《${item.title}》不可选${item.exclusion_reason ? '：' + item.exclusion_reason : ''}`);
      return;
    }
    addToPlan(item, insertAt);
  }

  // ---- 修剪弹窗（单首/批量共用，预设填入数字，可再改） ----
  let trimTarget = null; // {idx} 单首；{bulk:true} 全部
  let trimModal = null;
  function parseTrimInput(id) {
    const v = $(id).value.trim();
    return v === '' ? null : Number(v);
  }
  function setTrimInputs(head, tail) {
    $('trimStartInput').value = head == null ? '' : head;
    $('trimEndInput').value = tail == null ? '' : tail;
    updateTrimInfo();
  }
  function updateTrimInfo() {
    const head = parseTrimInput('trimStartInput');
    const tail = parseTrimInput('trimEndInput');
    document.querySelectorAll('#trimPresets [data-preset]').forEach((btn) => {
      const [ph, pt] = TRIM_PRESETS[btn.dataset.preset];
      btn.classList.toggle('active', ph === head && pt === tail);
    });
    const retained = (item, idx, list) => {
      const h = head != null ? head : 0;
      const t = tail != null ? tail
        : (idx === list.length - 1 ? 0 : BRAND_SECONDS);
      return Math.max(0, Number(item.duration || 0) - h - t);
    };
    if (trimTarget?.bulk) {
      const total = plan.reduce((s, i, idx) => s + retained(i, idx, plan), 0);
      $('trimRetainedInfo').textContent =
        `应用到全部 ${plan.length} 首后预计总时长 ${fmtDur(total)}`;
    } else if (trimTarget) {
      const item = plan[trimTarget.idx];
      $('trimRetainedInfo').textContent = item
        ? `保留 ${fmtDur(retained(item, trimTarget.idx, plan))}（原 ${fmtDur(item.duration || 0)}）`
        : '';
    }
  }
  function openTrim(idx) {
    if (!plan.length) { showToast('编排区还没有歌曲', 'info'); return; }
    trimTarget = idx == null ? { bulk: true } : { idx };
    if (trimTarget.bulk) {
      $('trimModalTitle').textContent = '批量修剪（全部歌曲）';
      $('trimTargetInfo').textContent = `本集共 ${plan.length} 首，保存后每首都按此设置`;
      setTrimInputs(null, null);
    } else {
      const item = plan[idx];
      $('trimModalTitle').textContent = '修剪';
      $('trimTargetInfo').textContent = `第 ${idx + 1} 首《${item.title}》· ${fmtDur(item.duration || 0)}`;
      setTrimInputs(item.trim_start ?? null, item.trim_end ?? null);
    }
    trimModal = trimModal || new bootstrap.Modal($('trimModal'));
    trimModal.show();
  }
  document.querySelectorAll('#trimPresets [data-preset]').forEach((btn) => {
    btn.onclick = () => setTrimInputs(...TRIM_PRESETS[btn.dataset.preset]);
  });
  $('trimStartInput').oninput = updateTrimInfo;
  $('trimEndInput').oninput = updateTrimInfo;
  $('trimResetBtn').onclick = () => setTrimInputs(null, null);
  $('bulkTrimBtn').onclick = () => openTrim(null);
  $('trimSaveBtn').onclick = () => {
    const head = parseTrimInput('trimStartInput');
    const tail = parseTrimInput('trimEndInput');
    if ([head, tail].some((v) => v != null && (Number.isNaN(v) || v < 0))) {
      showToast('修剪秒数不能为负数');
      return;
    }
    const targets = trimTarget?.bulk ? plan : [plan[trimTarget.idx]];
    for (const item of targets) {
      if ((head || 0) + (tail || 0) >= Number(item.duration || 0) - 1) {
        showToast(`《${item.title}》修剪太多，保留段至少 1 秒`);
        return;
      }
    }
    for (const item of targets) {
      item.trim_start = head;
      item.trim_end = tail;
    }
    trimModal?.hide();
    renderPlan();
    showToast(trimTarget?.bulk ? '已应用到全部歌曲，保存计划后生效'
      : '修剪已设置，保存计划后生效', 'success');
  };

  function renderPool() {
    const list = $('poolList');
    list.innerHTML = '';
    if (!pool.length) {
      list.innerHTML = '<div class="text-muted p-3">候选池为空：先在 YouTube 监控里配置作者频道。</div>';
      return;
    }
    pool.forEach((item) => {
      const checked = plan.some((i) => i.video_id === item.video_id);
      const selectable = !item.used && item.selectable !== false;
      const row = document.createElement('div');
      row.className = 'comp-row comp-pool-row' + (checked ? ' in-plan' : '')
        + (selectable ? '' : ' unselectable');
      row.draggable = selectable && !checked;
      const cc = item.cc_by === true ? '<span class="badge bg-success">CC BY</span>'
        : item.cc_by === false ? '<span class="badge bg-danger">非 CC BY</span>'
        : '<span class="badge bg-warning text-dark">未核验</span>';
      const note = item.used ? ' · 已用'
        : item.exclusion_reason ? ` · <span class="text-danger">${esc(item.exclusion_reason)}，不可选</span>`
        : !item.category ? ' · 非单曲/待确认，不可选' : '';
      // 固定栅格：勾选/内容/徽标/核验/YouTube 各占固定列，无核验按钮时留空槽位防跳动
      row.innerHTML = `<span class="comp-check"><input type="checkbox" class="form-check-input" ${checked ? 'checked' : ''}
          ${!selectable && !checked ? 'disabled' : ''} aria-label="加入本集"></span>
        <span class="comp-main-text">
          <span class="comp-title" title="${esc(item.title)}">${esc(item.title)}</span>
          <span class="comp-meta">${esc(item.channel || '')} · ${esc(langLabel(item) || '未分类')} · ${fmtDur(item.duration || 0)}${note}</span>
        </span><span class="comp-badge-slot">${cc}</span><span class="comp-verify-slot"></span>${ytLink(item)}`;
      if (item.cc_by === null || item.cc_by === undefined) {
        const vb = document.createElement('button');
        vb.type = 'button';
        vb.className = 'btn btn-sm btn-outline-warning';
        vb.textContent = '核验';
        vb.onclick = () => verifyItem(item);
        row.querySelector('.comp-verify-slot').appendChild(vb);
      }
      row.querySelector('input').onchange = (e) => {
        if (e.target.checked) addToPlan(item);
        else {
          plan = plan.filter((i) => i.video_id !== item.video_id);
          renderPlan(); renderPool();
        }
      };
      row.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData(DRAG_TYPE, `pool:${item.video_id}`);
        e.dataTransfer.setData('text/plain', item.title);
        e.dataTransfer.effectAllowed = 'copyMove';
      });
      list.appendChild(row);
    });
  }

  function renderMonitorSync(report) {
    const box = $('monitorSyncInfo');
    const summary = $('monitorSummary');
    if (!box || !report || !report.authors) {
      if (box) box.innerHTML = '';
      if (summary) summary.textContent = '监控作者同步详情';
      return;
    }
    const t = report.totals || {};
    if (summary) {
      summary.textContent = `监控作者同步 · 入池 ${t.pooled ?? 0} 首`
        + ` · 黑名单拦截 ${t.blocked_blacklist ?? 0}`
        + ` · 含韩语已排除 ${t.excluded_korean ?? 0}`
        + (t.excluded_other_language ? ` · 其他语言已排除 ${t.excluded_other_language}` : '')
        + ` · 最近同步 ${report.last_sync_at || '-'}`;
    }
    const rows = report.authors.map((a) => {
      const ids = (a.channel_ids || []).join(', ') || '无频道ID';
      let badge;
      if (a.blacklisted) badge = `<span class="badge bg-danger">已排除：版权品牌（拦 ${a.blocked_blacklist} 首）</span>`;
      else if (!a.enabled) badge = '<span class="badge bg-secondary">已停用</span>';
      else badge = `<span class="badge bg-success">入池 ${a.pooled} 首</span>`;
      const extra = a.blacklisted || !a.enabled ? ''
        : ` · 发现 ${a.discovered} · 未核验 ${a.unverified} · 非单曲 ${a.skipped_non_single}`
          + (a.excluded_korean ? ` · 含韩语已排除 ${a.excluded_korean}` : '')
          + (a.excluded_other_language ? ` · 其他语言已排除 ${a.excluded_other_language}` : '');
      const d = a.diagnostics || {};
      const diag = d.channel_mode ? `<br><small class="text-muted">诊断：模式 ${esc(d.channel_mode)}`
        + (d.start_date ? ` · ${esc(d.start_date)} → ${esc(d.end_date || '现在')}` : '')
        + ` · offset ${d.historical_offset ?? 0} · 每轮上限 ${d.max_results ?? '-'}`
        + ` · 历史记录 ${d.history_total ?? 0} 条 · 最近运行发现 ${d.last_run_discovered ?? 0} 条`
        + (d.last_run_time ? ` · 最后运行 ${esc(d.last_run_time)}` : '')
        + (d.hint ? `<br><span class="text-warning">${esc(d.hint)}</span>` : '')
        + '</small>' : '';
      return `<div class="d-flex justify-content-between align-items-center border-bottom py-1">
        <span><strong>${esc(a.name || '未命名监控')}</strong>
        <small class="text-muted">${esc(ids)}</small>${extra}${diag}</span>${badge}</div>`;
    }).join('');
    box.innerHTML = rows
      + (t.corrected_stock ? `<div class="text-muted py-1">存量误归已修正 ${t.corrected_stock} 首</div>` : '');
  }

  async function verifyItem(item) {
    try {
      const data = await api(`/compilation/api/pool/${encodeURIComponent(item.video_id)}/verify`,
        { method: 'POST', body: '{}' });
      showToast(data.item.cc_by ? `《${item.title}》CC BY 核验通过`
        : `《${item.title}》非 CC BY，已永久跳过不可选`,
        data.item.cc_by ? 'success' : 'warning');
      await loadPool();
    } catch (e) { showToast(e.message); }
  }

  async function loadPool() {
    const params = new URLSearchParams({
      language: $('filterLanguage').value,
      author: $('filterAuthor').value,
      q: $('filterQuery').value,
    });
    const data = await api(`/compilation/api/pool?${params}`);
    pool = data.items;
    $('syncInfo').textContent = `单条投稿已排除 ${data.synced_single_count ?? 0} 首`;
    renderMonitorSync(data.monitor_sync);
    episodeNo = data.next_episode;
    const authorSel = $('filterAuthor');
    const current = authorSel.value;
    authorSel.innerHTML = '<option value="">全部作者</option>' +
      data.authors.map((a) => `<option ${a === current ? 'selected' : ''}>${a}</option>`).join('');
    renderPool();
    renderPlan();
  }

  // 往集状态：中文徽标（颜色区分），未知状态原样显示
  const EP_STATUS = {
    planned: { label: '已计划', cls: 'bg-secondary bg-opacity-10 text-secondary border border-secondary-subtle' },
    building: { label: '合成中', cls: 'bg-primary bg-opacity-10 text-primary border border-primary-subtle', spin: true },
    built: { label: '待投稿', cls: 'bg-warning bg-opacity-10 text-warning-emphasis border border-warning-subtle' },
    uploading: { label: '投稿中', cls: 'bg-primary bg-opacity-10 text-primary border border-primary-subtle', spin: true },
    published: { label: '已投稿', cls: 'bg-success bg-opacity-10 text-success border border-success-subtle' },
    failed: { label: '合成失败', cls: 'bg-danger bg-opacity-10 text-danger border border-danger-subtle' },
  };
  // building 是整个管线（核验→下载→合并→收尾）的总状态，徽标按
  // 当前进度阶段显示，下载阶段就显示「下载中」，不再一律「合成中」
  const BUILD_STAGE_LABELS = {
    queued: '排队中', verify: '核验授权中', download: '下载中',
    subtitle: '翻译字幕中', merge: '合成中', merge_burn: '合成中',
    finalize: '生成封面中',
  };
  const epStatusMeta = (epOrStatus) => {
    const ep = typeof epOrStatus === 'object' && epOrStatus !== null
      ? epOrStatus : { status: epOrStatus };
    const m = EP_STATUS[ep.status]
      || { label: ep.status || '-', cls: 'bg-secondary bg-opacity-10 text-secondary border border-secondary-subtle' };
    if (ep.status === 'building') {
      const stageLabel = BUILD_STAGE_LABELS[ep.progress?.stage];
      return { ...m, label: stageLabel || '准备中' };
    }
    return m;
  };
  const epStatusBadge = (ep) => {
    const m = epStatusMeta(ep);
    return `<span class="comp-ep-status ${m.cls}">`
      + (m.spin ? '<span class="spinner-border" role="status" aria-hidden="true"></span>' : '')
      + `${esc(m.label)}</span>`;
  };
  // 真实进度条：building 显示百分比+阶段详情；超阈值无更新提示可能卡住
  const progressHtml = (ep) => {
    const prog = ep.progress || {};
    if (ep.status !== 'building' && ep.status !== 'uploading'
        && !(ep.status === 'failed' && prog.percent)) return '';
    const percent = Math.max(0, Math.min(100, Number(prog.percent) || 0));
    const detail = prog.detail || prog.stage_label || (ep.status === 'uploading' ? '投稿上传中' : '准备中');
    const barCls = ep.status === 'failed' ? 'bg-danger'
      : (prog.stalled ? 'bg-warning' : 'bg-primary progress-bar-striped progress-bar-animated');
    let html = `<span class="comp-progress d-block">
      <span class="progress" role="progressbar" aria-valuenow="${percent.toFixed(0)}"
        aria-valuemin="0" aria-valuemax="100">
        <span class="progress-bar ${barCls}" style="width:${percent}%"></span></span>
      <span class="comp-progress-text">${percent.toFixed(0)}% · ${esc(detail)}</span>`;
    if (prog.stalled) {
      const mins = Math.max(1, Math.round((prog.stall_seconds || 0) / 60));
      html += `<span class="comp-progress-stalled">⚠ 已 ${mins} 分钟无进度更新，`
        + `可能卡住（最后阶段：${esc(detail)}）</span>`;
    }
    return html + '</span>';
  };
  const renderDetailProgress = (ep) => {
    const box = $('detailProgress');
    if (!box) return;
    const html = ep ? progressHtml(ep) : '';
    box.innerHTML = html;
    box.classList.toggle('d-none', !html);
  };
  const coverPlaceholder = '<span class="comp-cover-empty"><i class="bi bi-image"></i>无封面</span>';

  // 投稿（防重复）：确认只弹一次，点击立即禁用按钮并提示投稿中；
  // 后端异步上传 + 幂等守卫，进度靠 loadEpisodes 轮询展示，
  // 成功/失败终态在轮询里只 toast 一次，失败回 built 可重试。
  async function publishEpisode(epNo, btn) {
    if (publishing.has(epNo)) return;  // 已在确认/投稿中，忽略重复点击
    publishing.set(epNo, { phase: 'confirming' });
    if (!confirm(`确认投稿第${epNo}集？请先核对投稿信息。`)) {
      publishing.delete(epNo);
      return;
    }
    publishing.set(epNo, { phase: 'starting' });
    if (btn) { btn.disabled = true; btn.textContent = '投稿中…'; }
    const detailBtn = $('detailPublishBtn');
    if (detailEpisode === epNo && detailBtn) {
      detailBtn.disabled = true; detailBtn.textContent = '投稿中…';
    }
    showToast(`第${epNo}集投稿中，请勿重复点击`, 'info');
    try {
      const r = await api(`/compilation/api/episodes/${epNo}/publish`,
        { method: 'POST', body: '{}' });
      if (r.status === 'uploading') {
        publishing.set(epNo, { phase: 'uploading' });
        loadEpisodes();  // 立即刷新为 uploading + 启动轮询看进度
      } else {
        // 同步模式直接完成：先删占位，避免轮询终态再提示一次
        publishing.delete(epNo);
        showToast(`投稿成功 ${r.bvid || ''}`, 'success');
        loadEpisodes();
        if (detailEpisode === epNo) openDetail(epNo);
      }
    } catch (e) {
      publishing.delete(epNo);
      showToast(e.message);
      loadEpisodes();  // 失败回 built，按钮恢复可重试
      if (detailEpisode === epNo) openDetail(epNo);
    }
  }

  async function loadEpisodes() {
    const data = await api('/compilation/api/episodes');
    const tbody = $('episodeRows');
    tbody.innerHTML = '';
    let active = publishing.size > 0;
    data.episodes.forEach((ep) => {
      if (ep.status === 'building' || ep.status === 'uploading') active = true;
      // 异步投稿终态只提示一次：published 成功 / 回 built（或 failed）失败
      const pub = publishing.get(ep.episode);
      if (pub && pub.phase === 'uploading') {
        if (ep.status === 'published') {
          publishing.delete(ep.episode);
          showToast(`投稿成功 ${ep.bvid || ''}`, 'success');
          if (detailEpisode === ep.episode) openDetail(ep.episode);
        } else if (ep.status === 'built' || ep.status === 'failed') {
          publishing.delete(ep.episode);
          showToast(ep.error_message || `第${ep.episode}集投稿失败，可重试`);
          if (detailEpisode === ep.episode) openDetail(ep.episode);
        }
      }
      if (detailEpisode === ep.episode) {
        renderDetailProgress(ep);
        const detailBtn = $('detailPublishBtn');
        if (detailBtn) {
          detailBtn.disabled = !ep.can_publish || publishing.has(ep.episode);
          detailBtn.textContent = ep.status === 'uploading'
            || publishing.has(ep.episode) ? '投稿中…'
            : (ep.status === 'published' ? '已投稿' : '页面内投稿');
        }
        const detailStatus = $('detailStatus');
        if (detailStatus) {
          detailStatus.textContent = epStatusMeta(ep).label
            + (ep.bvid ? ` · ${ep.bvid}` : '');
        }
      }
      const tr = document.createElement('tr');
      const pending = ep.language === '英文' && ep.subtitle_status === 'pending';
      tr.innerHTML = `<td class="comp-ep-no">第${ep.episode}集</td>
        <td class="comp-ep-nowrap"><span class="comp-ep-lang">${esc(ep.language || '-')}</span></td>
        <td><span class="comp-ep-title">${esc(ep.title || '')}</span>
        ${pending ? '<span class="comp-ep-sub"><span class="badge bg-warning text-dark">中文字幕未完成，禁止投稿</span></span>' : ''}
        ${ep.error_message ? `<span class="comp-ep-sub text-danger">${esc(ep.error_message)}</span>` : ''}
        ${progressHtml(ep)}</td>
        <td class="comp-ep-nowrap">${epStatusBadge(ep)}${ep.bvid ? `<span class="comp-ep-bvid">${esc(ep.bvid)}</span>` : ''}</td>
        <td>${ep.output_dir ? `<img class="comp-cover-thumb" src="/compilation/api/episodes/${ep.episode}/cover/horizontal" alt="第${ep.episode}集横版封面" loading="lazy">` : coverPlaceholder}</td>`;
      const coverImg = tr.querySelector('.comp-cover-thumb');
      if (coverImg) coverImg.onerror = () => { coverImg.outerHTML = coverPlaceholder; };
      // 操作收纳：主按钮 详情/编辑 + 投稿，其余进「更多」下拉，一行整齐
      const ops = document.createElement('td');
      const opsBox = document.createElement('div');
      opsBox.className = 'comp-ep-ops';
      ops.appendChild(opsBox);
      const mkBtn = (text, cls, fn, disabled) => {
        const b = document.createElement('button');
        b.className = `btn btn-sm ${cls}`;
        b.textContent = text;
        b.disabled = !!disabled;
        b.onclick = fn;
        opsBox.appendChild(b);
        return b;
      };
      mkBtn('详情/编辑', 'btn-primary', () => openDetail(ep.episode));
      // 失败/已计划/已合成未投稿：直达重新合成，不用先载入编排；
      // building/published（及投稿中）不显示
      if (['failed', 'planned', 'built'].includes(ep.status)) {
        const rebuildBtn = mkBtn('重新合成',
          ep.status === 'failed' ? 'btn-warning' : 'btn-outline-warning', async () => {
            const overwrite = ep.status === 'built' ? '现有成品会被覆盖。' : '';
            if (!confirm(`确认按原曲目重新合成第${ep.episode}集？${overwrite}`)) return;
            rebuildBtn.disabled = true;
            try {
              await api(`/compilation/api/episodes/${ep.episode}/build`,
                { method: 'POST', body: '{}' });
              showToast(`第${ep.episode}集开始重新合成，状态自动刷新`, 'success');
              loadEpisodes();
            } catch (e) { showToast(e.message); rebuildBtn.disabled = false; }
          });
      }
      const publishBtn = mkBtn(
        ep.status === 'uploading' || publishing.has(ep.episode) ? '投稿中…'
          : (ep.status === 'published' ? '已投稿' : '投稿'),
        ep.can_publish ? 'btn-success' : 'btn-outline-success',
        () => publishEpisode(ep.episode, publishBtn),
        !ep.can_publish || publishing.has(ep.episode));
      const dropdown = document.createElement('div');
      dropdown.className = 'dropdown';
      dropdown.innerHTML = `<button class="btn btn-sm btn-outline-secondary dropdown-toggle"
          type="button" data-bs-toggle="dropdown" aria-expanded="false">更多</button>
        <ul class="dropdown-menu dropdown-menu-end"></ul>`;
      const menu = dropdown.querySelector('.dropdown-menu');
      const mkItem = (text, fn, disabled) => {
        const li = document.createElement('li');
        const b = document.createElement('button');
        b.type = 'button';
        b.className = `dropdown-item${disabled ? ' disabled' : ''}`;
        b.textContent = text;
        b.disabled = !!disabled;
        b.onclick = fn;
        li.appendChild(b);
        menu.appendChild(li);
      };
      mkItem(ep.status === 'published' ? '曲目只读' : '载入编排',
        () => loadPlan(ep.episode), ep.status === 'published' || ep.status === 'building' || ep.status === 'uploading');
      mkItem('投稿信息', async () => {
        const info = await api(`/compilation/api/episodes/${ep.episode}/posting-info`);
        $('postingInfoText').textContent = info.posting_info;
        $('postingInfoBox').classList.remove('d-none');
        $('postingInfoBox').scrollIntoView({ behavior: 'smooth' });
      });
      mkItem('标已投稿', async () => {
        await api(`/compilation/api/episodes/${ep.episode}/mark-published`,
          { method: 'POST', body: JSON.stringify({ bvid: '' }) });
        loadEpisodes();
      }, ep.status === 'published' || ep.status === 'uploading');
      const divider = document.createElement('li');
      divider.innerHTML = '<hr class="dropdown-divider">';
      menu.appendChild(divider);
      ['horizontal', 'vertical'].forEach((orientation) => {
        const li = document.createElement('li');
        const label = document.createElement('label');
        label.className = 'dropdown-item';
        label.textContent = orientation === 'horizontal' ? '换横版封面' : '换竖版封面';
        const input = document.createElement('input');
        input.type = 'file';
        input.accept = 'image/*';
        input.className = 'd-none';
        input.onchange = async () => {
          const form = new FormData();
          form.append('cover', input.files[0]);
          const resp = await fetch(`/compilation/api/episodes/${ep.episode}/cover/${orientation}`,
            { method: 'POST', headers: { 'X-CSRF-Token': csrf }, body: form });
          const r = await resp.json().catch(() => ({}));
          if (!resp.ok || r.success === false) showToast(r.message || '封面替换失败');
          else { showToast('封面已替换', 'success'); loadEpisodes(); }
        };
        label.appendChild(input);
        li.appendChild(label);
        menu.appendChild(li);
      });
      opsBox.appendChild(dropdown);
      tr.appendChild(ops);
      tbody.appendChild(tr);
    });
    if (active && !pollTimer) {
      pollTimer = setInterval(async () => {
        await loadEpisodes();
      }, 3000);
    } else if (!active && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  async function loadPlan(epNo) {
    try {
      const data = await api(`/compilation/api/episodes/${epNo}/load-plan`,
        { method: 'POST', body: '{}' });
      plan = data.items;
      episodeNo = data.episode;
      renderPlan(); renderPool();
      showToast(`第${epNo}集已载入编排区，可拖放改顺序后保存/重新合成`, 'success');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (e) { showToast(e.message); }
  }

  async function openDetail(epNo) {
    try {
      const d = await api(`/compilation/api/episodes/${epNo}`);
      detailEpisode = epNo;
      const ep = d.episode; const meta = d.metadata;
      $('episodeDetailBox').classList.remove('d-none');
      $('detailTitle').textContent = `第${epNo}集详情/编辑（${ep.language}）`;
      $('detailStatus').textContent = epStatusMeta(ep).label + (ep.bvid ? ` · ${ep.bvid}` : '');
      renderDetailProgress(ep);
      $('detailReadonlyAlert').classList.toggle('d-none', ep.status !== 'published');
      $('metaTitle').value = meta.title || '';
      $('metaPartition').value = meta.partition_id ?? '';
      $('metaSource').value = meta.source || '';
      $('metaTags').value = (meta.tags || []).join(', ');
      $('metaDescription').value = meta.description || '';
      $('metaDouyin').value = meta.douyin_caption || '';
      $('metaWarnings').textContent = '';
      const bust = `?t=${Date.now()}`;
      $('coverHorizontal').src = d.covers.horizontal
        ? `/compilation/api/episodes/${epNo}/cover/horizontal${bust}` : '';
      $('coverVertical').src = d.covers.vertical
        ? `/compilation/api/episodes/${epNo}/cover/vertical${bust}` : '';
      const sub = d.subtitle;
      if (!sub.enabled) {
        // 中文字幕不处理，靠 B站 AI 字幕
        $('subtitleInfo').innerHTML = '<span class="text-muted">不处理（B站AI字幕）</span>';
        $('retranslateBtn').classList.add('d-none');
        $('subtitleTextBox').classList.add('d-none');
      } else {
        $('subtitleInfo').innerHTML =
          `状态：<strong>${sub.status || '-'}</strong>` +
          (sub.total_tracks != null ? ` · 有字幕 ${sub.with_subtitle}/${sub.total_tracks} 首` : '') +
          (sub.missing && sub.missing.length
            ? `<br><span class="text-warning">缺字幕歌曲：${sub.missing.join(', ')}</span>` : '');
        $('subtitleText').textContent = sub.zh_text || '（无中文字幕文件）';
        $('retranslateBtn').classList.remove('d-none');
        $('subtitleTextBox').classList.remove('d-none');
        $('retranslateBtn').disabled = ep.language !== '英文'
          || ep.status === 'published' || ep.status === 'building';
      }
      $('pubBvid').value = ep.bvid || '';
      $('detailPublishBtn').disabled = !ep.can_publish || publishing.has(epNo);
      $('detailPublishBtn').textContent = ep.status === 'uploading'
        || publishing.has(epNo) ? '投稿中…'
        : (ep.status === 'published' ? '已投稿' : '页面内投稿');
      $('loadPlanBtn').disabled = !d.can_load_plan;
      $('detailTracks').innerHTML = (ep.items || []).map((t) =>
        `<li>${esc(t.title)} <small class="text-muted">${fmtDur(t.duration || 0)}${esc(trimLabel(t))}</small> ${ytLink(t)}</li>`).join('');
      $('postingInfoText').textContent = d.posting_info;
      $('postingInfoBox').classList.remove('d-none');
      $('episodeDetailBox').scrollIntoView({ behavior: 'smooth' });
    } catch (e) { showToast(e.message); }
  }

  $('saveMetaBtn').onclick = async () => {
    try {
      const r = await api(`/compilation/api/episodes/${detailEpisode}/metadata`, {
        method: 'POST',
        body: JSON.stringify({
          title: $('metaTitle').value,
          partition_id: Number($('metaPartition').value),
          source: $('metaSource').value,
          tags: $('metaTags').value,
          description: $('metaDescription').value,
          douyin_caption: $('metaDouyin').value,
        }),
      });
      $('metaWarnings').textContent = (r.warnings || []).join('；');
      $('postingInfoText').textContent = r.posting_info;
      showToast('元数据已保存并同步成品文件', 'success');
      loadEpisodes();
    } catch (e) { showToast(e.message); }
  };
  $('loadPlanBtn').onclick = () => loadPlan(detailEpisode);
  $('retranslateBtn').onclick = async () => {
    if (!confirm('重新翻译/烧录会重跑合成管线，确认？')) return;
    try {
      await api(`/compilation/api/episodes/${detailEpisode}/retranslate`,
        { method: 'POST', body: '{}' });
      showToast('开始重新翻译/烧录，状态自动刷新', 'success');
      loadEpisodes();
    } catch (e) { showToast(e.message); }
  };
  $('detailPublishBtn').onclick = () =>
    publishEpisode(detailEpisode, $('detailPublishBtn'));
  $('markPubBtn').onclick = async () => {
    await api(`/compilation/api/episodes/${detailEpisode}/publication`, {
      method: 'POST',
      body: JSON.stringify({ mark_published: true, bvid: $('pubBvid').value }),
    });
    showToast('已标已投稿', 'success'); loadEpisodes(); openDetail(detailEpisode);
  };
  $('unmarkPubBtn').onclick = async () => {
    await api(`/compilation/api/episodes/${detailEpisode}/publication`, {
      method: 'POST',
      body: JSON.stringify({ unmark: true, bvid: $('pubBvid').value }),
    });
    showToast('已取消已投稿标记', 'success'); loadEpisodes(); openDetail(detailEpisode);
  };
  [['coverHorizontalFile', 'horizontal'], ['coverVerticalFile', 'vertical']]
    .forEach(([id, orientation]) => {
      $(id).onchange = async () => {
        const form = new FormData();
        form.append('cover', $(id).files[0]);
        const resp = await fetch(
          `/compilation/api/episodes/${detailEpisode}/cover/${orientation}`,
          { method: 'POST', headers: { 'X-CSRF-Token': csrf }, body: form });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || r.success === false) showToast(r.message || '封面替换失败');
        else { showToast('封面已替换', 'success'); openDetail(detailEpisode); }
      };
    });
  document.querySelectorAll('[data-restore]').forEach((b) => {
    b.onclick = async () => {
      try {
        await api(`/compilation/api/episodes/${detailEpisode}/cover/${b.dataset.restore}/restore`,
          { method: 'POST', body: '{}' });
        showToast('已恢复抽帧兜底封面', 'success'); openDetail(detailEpisode);
      } catch (e) { showToast(e.message); }
    };
  });

  $('filterLanguage').onchange = loadPool;
  $('filterAuthor').onchange = loadPool;
  $('filterQuery').oninput = loadPool;
  $('clearPlanBtn').onclick = () => { plan = []; renderPlan(); renderPool(); };
  $('syncPoolBtn').onclick = async () => {
    try {
      const data = await api('/compilation/api/pool/sync', { method: 'POST', body: '{}' });
      renderMonitorSync(data.monitor_sync);
      await loadPool();
      showToast('监控作者已同步到候选池', 'success');
    } catch (e) { showToast(e.message); }
  };
  $('autoPlanBtn').onclick = async () => {
    try {
      const data = await api('/compilation/api/auto-plan', { method: 'POST', body: '{}' });
      plan = data.items;
      episodeNo = data.episode;
      renderPlan(); renderPool();
      showToast(`已自动选第${data.episode}集（${data.language}），可拖放调整后保存`, 'success');
    } catch (e) { showToast(e.message); }
  };
  async function savePlan({ silent = false } = {}) {
    const data = await api('/compilation/api/plan', {
      method: 'POST',
      body: JSON.stringify({
        episode: episodeNo,
        video_ids: plan.map((i) => i.video_id),
        trims: Object.fromEntries(plan.map((i) => [i.video_id, {
          trim_start: i.trim_start ?? null,
          trim_end: i.trim_end ?? null,
        }])),
      }),
    });
    episodeNo = data.episode;
    if (!silent) showToast(`第${data.episode}集计划已保存：${data.title}`, 'success');
    return data;
  }
  $('savePlanBtn').onclick = async () => {
    try { await savePlan(); loadEpisodes(); } catch (e) { showToast(e.message); }
  };
  $('buildBtn').onclick = async () => {
    const btn = $('buildBtn');
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      await savePlan({ silent: true });
      const epNo = episodeNo;
      await api(`/compilation/api/episodes/${epNo}/build`, { method: 'POST', body: '{}' });
      // 合成任务已开：清空本集编排，避免误以为还没合成/重复点
      plan = [];
      episodeNo = null;
      renderPlan();
      showToast(`第${epNo}集开始合成，编排已清空，状态在往集列表自动刷新`, 'success');
      loadEpisodes();
      loadPool();
    } catch (e) { showToast(e.message); }
    finally { btn.disabled = false; }
  };
  $('copyPostingInfoBtn').onclick = async () => {
    await navigator.clipboard.writeText($('postingInfoText').textContent);
    showToast('投稿信息已复制', 'success');
  };

  // 编排区整体作为拖放目标：拖到空白处追加到末尾
  const planListEl = $('planList');
  planListEl.addEventListener('dragover', (e) => {
    if (!e.dataTransfer.types.includes(DRAG_TYPE)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    planListEl.classList.add('comp-drop-active');
  });
  planListEl.addEventListener('dragleave', (e) => {
    if (!planListEl.contains(e.relatedTarget)) planListEl.classList.remove('comp-drop-active');
  });
  planListEl.addEventListener('drop', (e) => {
    e.preventDefault();
    planListEl.classList.remove('comp-drop-active');
    const data = e.dataTransfer.getData(DRAG_TYPE);
    if (data.startsWith('pool:')) addToPlanById(data.slice(5));
    else if (data.startsWith('plan:')) {
      const from = Number(data.slice(5));
      if (Number.isNaN(from)) return;
      const [moved] = plan.splice(from, 1);
      plan.push(moved);
      renderPlan();
    }
  });

  loadPool().catch((e) => showToast(e.message));
  loadEpisodes().then(() => {
    // 任务列表跳转：/compilation/#episode-N 直接打开该集详情
    const m = location.hash.match(/^#episode-(\d+)$/);
    if (m) openDetail(Number(m[1]));
  }).catch((e) => showToast(e.message));
})();
