// 视频合成页面：候选池勾选、本期编排拖放排序、期列表操作。原生 HTML5 drag，无新依赖。
(function () {
  'use strict';
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  let pool = [];
  let plan = []; // 已选歌曲（顺序即合成顺序）
  let episodeNo = null;
  let pollTimer = null;
  let detailEpisode = null;

  const $ = (id) => document.getElementById(id);
  const fmtDur = (s) => `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, '0')}`;

  function showAlert(message, type = 'danger') {
    const box = $('compilationAlert');
    box.className = `alert alert-${type}`;
    box.textContent = message;
    box.classList.remove('d-none');
    if (type === 'success') setTimeout(() => box.classList.add('d-none'), 4000);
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

  function planLanguage() {
    return plan.length ? plan[0].language : '';
  }

  function renderPlan() {
    const total = plan.reduce((sum, i) => sum + Number(i.duration || 0), 0);
    const lang = planLanguage();
    $('planEpisodeBadge').textContent = episodeNo ? `第${episodeNo}期` : '第-期';
    if (plan.length) {
      const minutes = Math.round(total / 60);
      let title = `${lang}儿歌合集｜wekiz 经典启蒙儿歌${minutes}分钟超长版 第${episodeNo || '-'}期`;
      if (lang === '英文') title += ' 中文字幕';
      $('planTitle').textContent = title;
      $('planSummary').textContent =
        `${plan.length}首 · ${fmtDur(total)}（目标约30分钟）`;
    } else {
      $('planTitle').textContent = '尚未选歌';
      $('planSummary').textContent = '';
    }
    $('subtitlePendingAlert').classList.toggle('d-none', lang !== '英文');

    const list = $('planList');
    list.innerHTML = '';
    plan.forEach((item, idx) => {
      const li = document.createElement('li');
      li.className = 'list-group-item d-flex justify-content-between align-items-center';
      li.draggable = true;
      li.dataset.index = idx;
      li.innerHTML = `<span><i class="bi bi-grip-vertical text-muted"></i> ${item.title}
        <small class="text-muted">${item.channel || ''} · ${fmtDur(item.duration || 0)}</small></span>`;
      const remove = document.createElement('button');
      remove.className = 'btn btn-sm btn-outline-danger';
      remove.textContent = '移出';
      remove.onclick = () => { plan.splice(idx, 1); renderPlan(); renderPool(); };
      li.appendChild(remove);
      li.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData('text/plain', String(idx));
        e.dataTransfer.effectAllowed = 'move';
      });
      li.addEventListener('dragover', (e) => e.preventDefault());
      li.addEventListener('drop', (e) => {
        e.preventDefault();
        const from = Number(e.dataTransfer.getData('text/plain'));
        const to = Number(li.dataset.index);
        if (Number.isNaN(from) || from === to) return;
        const [moved] = plan.splice(from, 1);
        plan.splice(to, 0, moved);
        renderPlan();
      });
      list.appendChild(li);
    });
  }

  function addToPlan(item) {
    if (plan.some((i) => i.video_id === item.video_id)) return;
    const lang = planLanguage();
    if (lang && item.language !== lang) {
      // 语言不混排：编排时即时拦截
      showAlert(`语言混排拦截：本期是${lang}期，不能加入${item.language}歌曲《${item.title}》`);
      return;
    }
    if (item.cc_by === false) {
      showAlert(`《${item.title}》非 CC BY，不能入期`);
      return;
    }
    plan.push(item);
    renderPlan();
    renderPool();
  }

  function renderPool() {
    const list = $('poolList');
    list.innerHTML = '';
    if (!pool.length) {
      list.innerHTML = '<div class="text-muted p-2">候选池为空：先在 YouTube 监控里配置作者频道。</div>';
      return;
    }
    pool.forEach((item) => {
      const row = document.createElement('label');
      row.className = 'list-group-item d-flex align-items-center gap-2';
      const checked = plan.some((i) => i.video_id === item.video_id);
      const cc = item.cc_by === true ? '<span class="badge bg-success">CC BY</span>'
        : item.cc_by === false ? '<span class="badge bg-danger">非 CC BY</span>'
        : '<span class="badge bg-warning text-dark">未核验</span>';
      const unclassified = !item.category;
      row.innerHTML = `<input type="checkbox" class="form-check-input" ${checked ? 'checked' : ''}
          ${(item.used || item.selectable === false) && !checked ? 'disabled' : ''}>
        <span class="flex-grow-1">${item.title}<br>
        <small class="text-muted">${item.channel || ''} · ${item.language || '未分类'} · ${fmtDur(item.duration || 0)}
        ${item.used ? '· 已用' : ''}${item.exclusion_reason
          ? `· <span class="text-danger">${item.exclusion_reason}，不可选</span>`
          : unclassified ? '· 非单曲/待确认，不可选' : ''}</small></span>${cc}`;
      if (item.cc_by === null || item.cc_by === undefined) {
        const vb = document.createElement('button');
        vb.type = 'button';
        vb.className = 'btn btn-sm btn-outline-warning';
        vb.textContent = '核验';
        vb.onclick = (e) => { e.preventDefault(); verifyItem(item); };
        row.appendChild(vb);
      }
      row.querySelector('input').onchange = (e) => {
        if (e.target.checked) addToPlan(item);
        else {
          plan = plan.filter((i) => i.video_id !== item.video_id);
          renderPlan(); renderPool();
        }
      };
      list.appendChild(row);
    });
  }

  function renderMonitorSync(report) {
    const box = $('monitorSyncInfo');
    if (!box) return;
    if (!report || !report.authors) { box.innerHTML = ''; return; }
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
      return `<div class="d-flex justify-content-between border-bottom py-1">
        <span><strong>${a.name || '未命名监控'}</strong>
        <small class="text-muted">${ids}</small>${extra}</span>${badge}</div>`;
    }).join('');
    box.innerHTML = `<div class="text-muted mb-1">监控作者同步 · 最近同步 ${report.last_sync_at || '-'}`
      + ` · 入池 ${report.totals?.pooled ?? 0} · 黑名单拦截 ${report.totals?.blocked_blacklist ?? 0}`
      + ` · 含韩语已排除 ${report.totals?.excluded_korean ?? 0}`
      + (report.totals?.excluded_other_language
        ? ` · 其他语言已排除 ${report.totals.excluded_other_language}` : '')
      + (report.totals?.corrected_stock
        ? ` · 存量误归已修正 ${report.totals.corrected_stock}` : '')
      + `</div>${rows}`;
  }

  async function verifyItem(item) {
    try {
      const data = await api(`/compilation/api/pool/${encodeURIComponent(item.video_id)}/verify`,
        { method: 'POST', body: '{}' });
      showAlert(data.item.cc_by ? `《${item.title}》CC BY 核验通过`
        : `《${item.title}》非 CC BY，已永久跳过不可选`,
        data.item.cc_by ? 'success' : 'warning');
      await loadPool();
    } catch (e) { showAlert(e.message); }
  }

  async function loadPool() {
    const params = new URLSearchParams({
      language: $('filterLanguage').value,
      author: $('filterAuthor').value,
      q: $('filterQuery').value,
    });
    const data = await api(`/compilation/api/pool?${params}`);
    pool = data.items;
    $('syncInfo').textContent = `已同步单条投稿 ${data.synced_single_count ?? 0} 首（自动排除）`;
    renderMonitorSync(data.monitor_sync);
    episodeNo = data.next_episode;
    const authorSel = $('filterAuthor');
    const current = authorSel.value;
    authorSel.innerHTML = '<option value="">全部作者</option>' +
      data.authors.map((a) => `<option ${a === current ? 'selected' : ''}>${a}</option>`).join('');
    renderPool();
    renderPlan();
  }

  async function loadEpisodes() {
    const data = await api('/compilation/api/episodes');
    const tbody = $('episodeRows');
    tbody.innerHTML = '';
    let building = false;
    data.episodes.forEach((ep) => {
      if (ep.status === 'building') building = true;
      const tr = document.createElement('tr');
      const pending = ep.language === '英文' && ep.subtitle_status === 'pending';
      tr.innerHTML = `<td>第${ep.episode}期</td><td>${ep.language}</td>
        <td>${ep.title || ''}${pending ? ' <span class="badge bg-warning text-dark">中文字幕 pending，禁止投稿</span>' : ''}
        ${ep.error_message ? `<br><small class="text-danger">${ep.error_message}</small>` : ''}</td>
        <td>${ep.status}${ep.bvid ? `<br><small>${ep.bvid}</small>` : ''}</td>
        <td>${ep.output_dir ? `<img src="/compilation/api/episodes/${ep.episode}/cover/horizontal"
              style="width:96px" alt="横版封面" onerror="this.remove()">` : ''}</td>`;
      const ops = document.createElement('td');
      const mkBtn = (text, cls, fn, disabled) => {
        const b = document.createElement('button');
        b.className = `btn btn-sm ${cls} me-1 mb-1`;
        b.textContent = text;
        b.disabled = !!disabled;
        b.onclick = fn;
        ops.appendChild(b);
      };
      mkBtn('详情/编辑', 'btn-primary', () => openDetail(ep.episode));
      mkBtn(ep.status === 'published' ? '曲目只读' : '载入编排', 'btn-outline-dark',
        () => loadPlan(ep.episode), ep.status === 'published' || ep.status === 'building');
      mkBtn('投稿信息', 'btn-outline-primary', async () => {
        const info = await api(`/compilation/api/episodes/${ep.episode}/posting-info`);
        $('postingInfoText').textContent = info.posting_info;
        $('postingInfoBox').classList.remove('d-none');
      });
      mkBtn('投稿', 'btn-success', async () => {
        if (!confirm(`确认投稿第${ep.episode}期？请先核对投稿信息。`)) return;
        try {
          const r = await api(`/compilation/api/episodes/${ep.episode}/publish`, { method: 'POST', body: '{}' });
          showAlert(`投稿成功 ${r.bvid || ''}`, 'success');
          loadEpisodes();
        } catch (e) { showAlert(e.message); }
      }, !ep.can_publish);
      mkBtn('标已投稿', 'btn-outline-secondary', async () => {
        await api(`/compilation/api/episodes/${ep.episode}/mark-published`,
          { method: 'POST', body: JSON.stringify({ bvid: '' }) });
        loadEpisodes();
      }, ep.status === 'published');
      ['horizontal', 'vertical'].forEach((orientation) => {
        const label = document.createElement('label');
        label.className = 'btn btn-sm btn-outline-info me-1 mb-1';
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
          if (!resp.ok || r.success === false) showAlert(r.message || '封面替换失败');
          else { showAlert('封面已替换', 'success'); loadEpisodes(); }
        };
        label.appendChild(input);
        ops.appendChild(label);
      });
      tr.appendChild(ops);
      tbody.appendChild(tr);
    });
    if (building && !pollTimer) {
      pollTimer = setInterval(async () => {
        await loadEpisodes();
      }, 5000);
    } else if (!building && pollTimer) {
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
      showAlert(`第${epNo}期已载入编排区，可拖放改顺序后保存/重新合成`, 'success');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (e) { showAlert(e.message); }
  }

  async function openDetail(epNo) {
    try {
      const d = await api(`/compilation/api/episodes/${epNo}`);
      detailEpisode = epNo;
      const ep = d.episode; const meta = d.metadata;
      $('episodeDetailBox').classList.remove('d-none');
      $('detailTitle').textContent = `第${epNo}期详情/编辑（${ep.language}）`;
      $('detailStatus').textContent = ep.status + (ep.bvid ? ` · ${ep.bvid}` : '');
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
      $('subtitleInfo').innerHTML =
        `状态：<strong>${sub.status || '-'}</strong>` +
        (sub.total_tracks != null ? ` · 有字幕 ${sub.with_subtitle}/${sub.total_tracks} 首` : '') +
        (sub.missing && sub.missing.length
          ? `<br><span class="text-warning">缺字幕歌曲：${sub.missing.join(', ')}</span>` : '');
      $('subtitleText').textContent = sub.zh_text || '（无中文字幕文件）';
      $('retranslateBtn').disabled = ep.language !== '英文'
        || ep.status === 'published' || ep.status === 'building';
      $('pubBvid').value = ep.bvid || '';
      $('detailPublishBtn').disabled = !ep.can_publish;
      $('loadPlanBtn').disabled = !d.can_load_plan;
      $('detailTracks').innerHTML = (ep.items || []).map((t) =>
        `<li>${t.title} <small class="text-muted">${fmtDur(t.duration || 0)}</small></li>`).join('');
      $('postingInfoText').textContent = d.posting_info;
      $('postingInfoBox').classList.remove('d-none');
      $('episodeDetailBox').scrollIntoView({ behavior: 'smooth' });
    } catch (e) { showAlert(e.message); }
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
      showAlert('元数据已保存并同步成品文件', 'success');
      loadEpisodes();
    } catch (e) { showAlert(e.message); }
  };
  $('loadPlanBtn').onclick = () => loadPlan(detailEpisode);
  $('retranslateBtn').onclick = async () => {
    if (!confirm('重新翻译/烧录会重跑合成管线，确认？')) return;
    try {
      await api(`/compilation/api/episodes/${detailEpisode}/retranslate`,
        { method: 'POST', body: '{}' });
      showAlert('开始重新翻译/烧录，状态自动刷新', 'success');
      loadEpisodes();
    } catch (e) { showAlert(e.message); }
  };
  $('detailPublishBtn').onclick = async () => {
    if (!confirm(`确认投稿第${detailEpisode}期？请先核对元数据。`)) return;
    try {
      const r = await api(`/compilation/api/episodes/${detailEpisode}/publish`,
        { method: 'POST', body: '{}' });
      showAlert(`投稿成功 ${r.bvid || ''}`, 'success');
      loadEpisodes(); openDetail(detailEpisode);
    } catch (e) { showAlert(e.message); }
  };
  $('markPubBtn').onclick = async () => {
    await api(`/compilation/api/episodes/${detailEpisode}/publication`, {
      method: 'POST',
      body: JSON.stringify({ mark_published: true, bvid: $('pubBvid').value }),
    });
    showAlert('已标已投稿', 'success'); loadEpisodes(); openDetail(detailEpisode);
  };
  $('unmarkPubBtn').onclick = async () => {
    await api(`/compilation/api/episodes/${detailEpisode}/publication`, {
      method: 'POST',
      body: JSON.stringify({ unmark: true, bvid: $('pubBvid').value }),
    });
    showAlert('已取消已投稿标记', 'success'); loadEpisodes(); openDetail(detailEpisode);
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
        if (!resp.ok || r.success === false) showAlert(r.message || '封面替换失败');
        else { showAlert('封面已替换', 'success'); openDetail(detailEpisode); }
      };
    });
  document.querySelectorAll('[data-restore]').forEach((b) => {
    b.onclick = async () => {
      try {
        await api(`/compilation/api/episodes/${detailEpisode}/cover/${b.dataset.restore}/restore`,
          { method: 'POST', body: '{}' });
        showAlert('已恢复抽帧兜底封面', 'success'); openDetail(detailEpisode);
      } catch (e) { showAlert(e.message); }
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
      showAlert('监控作者已同步到候选池', 'success');
    } catch (e) { showAlert(e.message); }
  };
  $('autoPlanBtn').onclick = async () => {
    try {
      const data = await api('/compilation/api/auto-plan', { method: 'POST', body: '{}' });
      plan = data.items;
      episodeNo = data.episode;
      renderPlan(); renderPool();
      showAlert(`已自动选第${data.episode}期（${data.language}），可拖放调整后保存`, 'success');
    } catch (e) { showAlert(e.message); }
  };
  $('savePlanBtn').onclick = async () => {
    try {
      const data = await api('/compilation/api/plan', {
        method: 'POST',
        body: JSON.stringify({ episode: episodeNo, video_ids: plan.map((i) => i.video_id) }),
      });
      episodeNo = data.episode;
      showAlert(`第${data.episode}期计划已保存：${data.title}`, 'success');
      loadEpisodes();
    } catch (e) { showAlert(e.message); }
  };
  $('buildBtn').onclick = async () => {
    try {
      await $('savePlanBtn').onclick();
      await api(`/compilation/api/episodes/${episodeNo}/build`, { method: 'POST', body: '{}' });
      showAlert(`第${episodeNo}期开始合成，状态自动刷新`, 'success');
      loadEpisodes();
    } catch (e) { showAlert(e.message); }
  };
  $('copyPostingInfoBtn').onclick = async () => {
    await navigator.clipboard.writeText($('postingInfoText').textContent);
    showAlert('投稿信息已复制', 'success');
  };

  loadPool().catch((e) => showAlert(e.message));
  loadEpisodes().catch((e) => showAlert(e.message));
})();
