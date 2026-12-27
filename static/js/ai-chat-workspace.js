(() => {
  'use strict';

  const $ = (selector) => document.querySelector(selector);
  const form = $('#chat-form');
  if (!form) return;

  // The public shell can load without its optional CDN scripts.
  const loader = $('#page-loader');
  if (loader) loader.style.display = 'none';
  const messages = $('#chat-messages');
  const input = $('#chat-input');
  const reactMode = $('#react-mode');
  const send = $('#send-button');
  const cancel = $('#cancel-button');
  const status = $('#form-status');
  const filesList = $('#uploaded-files');
  const fileInput = $('#file-input');
  const historyDialog = $('#history-dialog');
  const historyList = $('#history-list');
  const exportButton = $('#export-button');
  const printButton = $('#print-report-button');
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';

  let chatId = null;
  let runs = [];
  let uploads = [];
  let activeRun = null;
  let polling = null;
  let generation = 0;
  let sending = false;
  let uploading = false;
  let pendingSubmission = null;

  const labels = {
    queued: '等待处理', running: '正在分析', completed: '分析完成',
    failed: '分析未完成', cancelled: '已停止', needs_input: '需要补充信息',
    no_data: '暂无数据'
  };
  const runningStatuses = new Set(['queued', 'running']);
  const node = (tag, className, value) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (value !== undefined && value !== null) element.textContent = String(value);
    return element;
  };
  const button = (text, action) => {
    const element = node('button', '', text);
    element.type = 'button';
    element.addEventListener('click', action);
    return element;
  };
  const displayValue = (value) => value === null || value === undefined ? '—' : String(value);
  const report = (text) => { status.textContent = text || ''; };

  function rememberChat() {
    try {
      if (chatId) sessionStorage.setItem('medicalman.active-chat', chatId);
      else sessionStorage.removeItem('medicalman.active-chat');
    } catch (_) { /* Browsers may disable storage. */ }
    exportButton.disabled = !chatId || Boolean(activeRun);
    printButton.disabled = !chatId || Boolean(activeRun);
  }

  async function request(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (csrf) headers.set('X-CSRFToken', csrf);
    if (options.json !== undefined) headers.set('Content-Type', 'application/json');
    const response = await fetch(path, {
      method: options.method || 'GET', credentials: 'same-origin', headers,
      body: options.json !== undefined ? JSON.stringify(options.json) : options.body
    });
    let result;
    try { result = await response.json(); }
    catch (_) { throw new Error(response.status === 401 ? '登录已失效，请重新登录。' : '服务返回异常，请稍后重试。'); }
    if (!response.ok || (result.success === false && !(result.run_id && result.status))) {
      throw new Error(result.message || result.error || '请求未完成，请稍后重试。');
    }
    return result;
  }

  function setBusy() {
    const busy = sending || Boolean(activeRun) || uploading;
    send.disabled = busy;
    input.disabled = busy;
    reactMode.disabled = busy;
    cancel.hidden = !activeRun;
    cancel.disabled = !activeRun;
    $('#knowledge-enabled').disabled = busy;
    fileInput.disabled = busy;
    filesList.querySelectorAll('button').forEach((item) => { item.disabled = busy; });
    messages.querySelectorAll('.analysis-clarification button').forEach((item) => { item.disabled = busy; });
    $('#new-chat').disabled = sending || uploading;
    $('#history-button').disabled = sending || uploading;
  }

  function updateRun(run) {
    if (!run || !run.run_id) return;
    const index = runs.findIndex((item) => item.run_id === run.run_id);
    if (index < 0) runs.push(run);
    else runs[index] = run;
    if (run.chat_id) chatId = run.chat_id;
    const running = [...runs].reverse().find((item) => runningStatuses.has(item.status));
    activeRun = running ? running.run_id : null;
    rememberChat();
    render();
    setBusy();
  }

  function addList(parent, className, values) {
    if (!Array.isArray(values) || !values.length) return;
    const list = node('ul', className);
    values.forEach((value) => list.appendChild(node('li', '', value)));
    parent.appendChild(list);
  }

  function addSynthesis(parent, synthesis, answer, warnings) {
    if (!synthesis || typeof synthesis !== 'object') return;
    const section = node('section', 'analysis-synthesis');
    const alreadyShown = new Set([...(Array.isArray(warnings) ? warnings : []), ...String(answer || '').split('\n')]);
    const sections = [
      ['counterevidence', '需要注意的反向依据'],
      ['hypotheses', '待核查的解释'],
      ['recommendations', '建议下一步'],
      ['limitations', '分析局限']
    ];
    sections.forEach(([key, title]) => {
      const rows = Array.isArray(synthesis[key]) ? synthesis[key] : [];
      const entries = rows.filter((item) => item && typeof item.text === 'string' && item.text.trim() && !alreadyShown.has(item.text));
      if (!entries.length) return;
      section.appendChild(node('h4', '', title));
      const list = node('ul');
      entries.forEach((item) => {
        if (alreadyShown.has(item.text)) return;
        alreadyShown.add(item.text);
        const entry = node('li', '', item.text);
        const ids = Array.isArray(item.evidence_ids) ? item.evidence_ids.filter((id) => typeof id === 'string' && /^E\d+$/.test(id)) : [];
        if (ids.length) entry.appendChild(node('span', 'analysis-evidence-ref', `（依据 ${ids.join('、')}）`));
        list.appendChild(entry);
      });
      section.appendChild(list);
    });
    if (section.childElementCount) parent.appendChild(section);
  }

  function addEvidenceIndex(parent, evidence) {
    const items = Array.isArray(evidence?.items) ? evidence.items.filter((item) => item && typeof item === 'object') : [];
    if (!items.length) return;
    const index = node('section', 'analysis-evidence-index');
    index.appendChild(node('h4', '', '指标与来源'));
    const list = node('ol');
    items.forEach((item) => {
      const row = node('li');
      const name = [item.id, item.role === 'check' ? '补查' : '', item.label].filter((part) => typeof part === 'string' && part).join(' · ');
      row.appendChild(node('strong', '', name || '指标'));
      const scope = Array.isArray(item.departments) && item.departments.length ? item.departments.join('、') : '全院';
      const period = item.period && typeof item.period === 'object' ? [item.period.start, item.period.end].filter(Boolean).join(' 至 ') : '';
      const value = item.value === null || item.value === undefined ? '未取得数值' : `${displayValue(item.value)}${item.unit || ''}`;
      row.appendChild(node('p', '', [scope, period, value].filter(Boolean).join(' · ')));
      if (item.comparison && typeof item.comparison === 'object') {
        const comparison = item.comparison;
        if (item.role === 'change_rank' && typeof comparison.current === 'number') {
          row.appendChild(node('p', '', `本期数值 · ${displayValue(comparison.current)}${item.unit || ''}`));
        }
        const baseline = comparison.period && typeof comparison.period === 'object'
          ? [comparison.period.start, comparison.period.end].filter(Boolean).join(' 至 ') : '';
        const prior = comparison.comparable && comparison.prior !== null && comparison.prior !== undefined
          ? `${displayValue(comparison.prior)}${item.unit || ''}` : '数据不足，未判断变化';
        row.appendChild(node('p', '', ['对照期', baseline, prior].filter(Boolean).join(' · ')));
        addList(row, 'analysis-citations', Array.isArray(comparison.citations) ? comparison.citations.filter((value) => typeof value === 'string') : []);
      }
      if (item.definition) row.appendChild(node('p', '', `口径：${item.definition}${item.metric_version ? `（版本 ${item.metric_version}）` : ''}`));
      else if (item.metric_version) row.appendChild(node('p', '', `口径版本：${item.metric_version}`));
      if (Array.isArray(item.components)) {
        const components = item.components.filter((part) => part && typeof part.label === 'string')
          .map((part) => `${part.label} ${displayValue(part.value)}${part.unit || ''}`);
        if (components.length) row.appendChild(node('p', '', components.join(' · ')));
      }
      if (typeof item.verification === 'string') row.appendChild(node('p', '', item.verification));
      addList(row, 'analysis-citations', Array.isArray(item.citations) ? item.citations.filter((value) => typeof value === 'string') : []);
      list.appendChild(row);
    });
    index.appendChild(list);
    parent.appendChild(index);
  }

  function addRuntime(parent, runtime) {
    if (!runtime || typeof runtime !== 'object') return;
    const events = Array.isArray(runtime.events) ? runtime.events.filter((item) => item && typeof item === 'object') : [];
    const number = (value) => typeof value === 'number' && Number.isFinite(value) && value >= 0;
    const parts = [];
    if (number(runtime.elapsed_ms)) parts.push(`耗时 ${(runtime.elapsed_ms / 1000).toFixed(1)} 秒`);
    if (number(runtime.model_calls)) parts.push(`模型调用 ${runtime.model_calls} 次`);
    if (number(runtime.input_tokens)) parts.push(`输入 ${runtime.input_tokens} token`);
    if (number(runtime.output_tokens)) parts.push(`输出 ${runtime.output_tokens} token`);
    if (!parts.length && !events.length) return;
    const section = node('section', 'analysis-runtime');
    section.appendChild(node('h4', '', '运行记录'));
    if (parts.length) section.appendChild(node('p', '', parts.join(' · ')));
    const states = {ok:'完成', unavailable:'不可用', invalid:'结果无效', timeout:'超时', cancelled:'已停止'};
    const lines = events.map((event) => {
      const detail = [typeof event.label === 'string' ? event.label : '处理步骤'];
      if (states[event.status]) detail.push(states[event.status]);
      if (number(event.elapsed_ms)) detail.push(`${(event.elapsed_ms / 1000).toFixed(1)} 秒`);
      if (number(event.input_tokens)) detail.push(`输入 ${event.input_tokens} token`);
      if (number(event.output_tokens)) detail.push(`输出 ${event.output_tokens} token`);
      return detail.join(' · ');
    });
    addList(section, 'analysis-runtime-events', lines);
    parent.appendChild(section);
  }

  function addTable(parent, data, defaultTitle) {
    const headers = Array.isArray(data?.headers) ? data.headers : [];
    const rows = Array.isArray(data?.rows) ? data.rows : [];
    if (!headers.length || !rows.length) return;
    const wrap = node('div', 'analysis-table-wrap');
    const table = node('table', 'analysis-table');
    table.setAttribute('aria-label', data.title || defaultTitle || '分析结果');
    if (data.title) table.appendChild(node('caption', '', data.title));
    const head = node('thead');
    const header = node('tr');
    headers.forEach((value) => header.appendChild(node('th', '', displayValue(value))));
    head.appendChild(header);
    const body = node('tbody');
    rows.forEach((row) => {
      const tr = node('tr');
      (Array.isArray(row) ? row : []).forEach((value) => tr.appendChild(node('td', '', displayValue(value))));
      body.appendChild(tr);
    });
    table.append(head, body);
    wrap.appendChild(table);
    parent.appendChild(wrap);
  }

  function addChart(parent, chart) {
    const points = Array.isArray(chart?.points) ? chart.points.filter((p) => p && typeof p === 'object') : [];
    const hasValue = (p) => p.value != null && Number.isFinite(Number(p.value));
    const measured = points.filter(hasValue);
    if (!measured.length) return;
    const section = node('section', 'analysis-chart');
    const title = chart.title || '指标变化';
    const unit = chart.unit || '';
    const heading = node('h4', '', title);
    if (unit) heading.appendChild(node('span', 'analysis-chart-unit', `（${unit}）`));
    section.appendChild(heading);
    const pointLabel = (p, suffix = '') => hasValue(p)
      ? displayValue(p.value) + suffix + (p.incomplete ? '（部分）' : '') : '缺失';
    // For negative values, a one-sided bar would misrepresent the baseline.
    if (measured.every((point) => Number(point.value) >= 0)) {
      const max = Math.max(...measured.map((point) => Number(point.value)), 0);
      const bars = node('div', 'analysis-chart-bars');
      points.forEach((point) => {
        const name = [point.period, point.department].filter(Boolean).join(' · ') || '合计';
        const row = node('div', 'analysis-chart-row');
        const track = node('div', 'analysis-chart-track');
        if (hasValue(point)) {
          const bar = node('div', 'analysis-chart-bar');
          bar.style.width = `${max ? (Number(point.value) / max) * 100 : 0}%`;
          track.appendChild(bar);
        } else {
          row.classList.add('is-missing');
        }
        row.append(node('span', '', name), track, node('span', '', pointLabel(point, unit)));
        bars.appendChild(row);
      });
      section.appendChild(bars);
    }
    const details = node('details', 'analysis-evidence');
    details.appendChild(node('summary', '', '查看图表数据'));
    addTable(details, {headers:['时间', '科室', `数值${unit ? `（${unit}）` : ''}`], rows:points.map((p) => [p.period || '合计', p.department || '全部', pointLabel(p)])}, title);
    section.appendChild(details);
    parent.appendChild(section);
  }

  async function action(run, suffix, payload, source) {
    source.disabled = true;
    report('');
    const expected = generation;
    try {
      const result = await request(`/chat/runs/${encodeURIComponent(run.run_id)}/${suffix}`, {method:'POST', json:payload || {}});
      if (expected !== generation) return;
      updateRun(result);
      if (runningStatuses.has(result.status)) startPolling(result.run_id);
      else if (suffix === 'feedback' || suffix === 'watch') {
        const actions = [...messages.querySelectorAll('.analysis-message.assistant')][runs.findIndex(r => r.run_id === result.run_id)];
        actions?.querySelectorAll('.analysis-result-actions button')[suffix === 'watch' ? 2 : payload.rating === 'incorrect' ? 1 : 0]?.focus();
      }
    } catch (error) { report(error.message); source.disabled = false; }
  }

  function renderRun(run) {
    const question = node('article', 'analysis-message user');
    const questionHeading = node('div', 'analysis-message-heading');
    questionHeading.appendChild(node('strong', '', '您'));
    question.append(questionHeading, node('p', 'analysis-message-content analysis-message-text', run.query || ''));
    messages.appendChild(question);

    const result = node('article', 'analysis-message assistant');
    const heading = node('div', 'analysis-message-heading');
    const label = run.status === 'no_data' && Object.keys(run.values || {}).length ? '部分结果' : labels[run.status];
    heading.append(node('strong', '', '分析助手'), node('span', `analysis-status ${run.status || ''}`, label || '状态未知'));
    if (run.react?.mode === 'model') {
      heading.appendChild(node('span', '', `本机调查 · ${run.react.rounds} 轮决策`));
    } else if (run.react?.mode === 'fallback') {
      heading.appendChild(node('span', '', '固定流程核算'));
    }
    const content = node('div', 'analysis-message-content');
    const mainText = run.answer || run.message || (run.status === 'queued' ? '任务已提交，正在等待处理。' : run.status === 'running' ? '正在分析，请稍候。' : '暂无结果。');
    content.appendChild(node('p', 'analysis-message-text', mainText));
    addList(content, 'analysis-steps', runningStatuses.has(run.status) ? run.steps : []);
    addList(content, 'analysis-warnings', run.warnings);
    addSynthesis(content, run.synthesis, mainText, run.warnings);
    if (run.status === 'needs_input' && Array.isArray(run.clarification_options)) {
      const options = run.clarification_options.filter((option) => typeof option === 'string' && option.trim());
      if (options.length) {
        const group = node('div', 'analysis-clarification');
        group.appendChild(node('p', '', '选择一项后可修改，再发送确认。'));
        options.forEach((option) => {
          const choice = button(option, () => {
            input.value = input.value.trim() ? `${input.value.trim()}，${option}` : option;
            input.focus();
          });
          choice.disabled = sending || Boolean(activeRun) || uploading;
          group.appendChild(choice);
        });
        content.appendChild(group);
      }
    }
    (Array.isArray(run.charts) ? run.charts : []).forEach((chart) => addChart(content, chart));
    const tables = Array.isArray(run.tables) ? run.tables : [];
    const citations = Array.isArray(run.citations) ? run.citations : [];
    const trace = Array.isArray(run.react?.trace) ? run.react.trace.filter(item => item && typeof item === 'object') : [];
    if (tables.length || citations.length || trace.length || run.react?.reason || run.evidence?.items?.length || run.runtime || (Array.isArray(run.steps) && run.steps.length && !runningStatuses.has(run.status))) {
      const details = node('details', 'analysis-evidence');
      details.appendChild(node('summary', '', '查看分析依据'));
      if (trace.length) {
        const list = node('ol', 'analysis-trace');
        trace.forEach((item) => {
          const entry = node('li');
          entry.appendChild(node('strong', '', item.label || '核查'));
          if (item.observation) entry.appendChild(node('p', '', item.observation));
          list.appendChild(entry);
        });
        details.appendChild(list);
      } else {
        addList(details, 'analysis-steps', run.steps);
      }
      if (run.react?.reason) details.appendChild(node('p', 'analysis-form-status', run.react.reason));
      addEvidenceIndex(details, run.evidence);
      addRuntime(details, run.runtime);
      addList(details, 'analysis-citations', citations);
      tables.forEach((table) => addTable(details, table));
      content.appendChild(details);
    }
    const actions = node('div', 'analysis-result-actions');
    if (['failed', 'cancelled'].includes(run.status)) {
      const retry = button('继续分析', () => action(run, 'resume', {}, retry));
      actions.appendChild(retry);
    }
    if (run.status === 'completed') {
      for (const [rating, text] of [['useful', '有帮助'], ['incorrect', '结果有误']]) {
        const feedback = button(text, () => action(run, 'feedback', {rating:run.feedback === rating ? null : rating}, feedback));
        feedback.setAttribute('aria-pressed', String(run.feedback === rating));
        actions.appendChild(feedback);
      }
      if (run.can_watch) {
        const watch = button(run.watching ? '停止跟踪' : '跟踪月度变化', () => action(run, 'watch', {enabled:!run.watching}, watch));
        watch.setAttribute('aria-pressed', String(Boolean(run.watching)));
        actions.appendChild(watch);
      }
    }
    if (actions.childElementCount) content.appendChild(actions);
    if (run.feedback === 'useful' && run.can_watch) {
      content.appendChild(node('p', 'analysis-form-status', '以后输入“按上次有帮助的口径”，可复用最近一次认可的指标和范围。'));
    }
    if (run.watching) {
      content.appendChild(node('p', 'analysis-form-status', '每月在本对话比较最近两个完整月，变化达到 20% 时会提示核对。'));
    }
    result.append(heading, content);
    messages.appendChild(result);
  }

  function render() {
    const nearBottom = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 100;
    const welcome = $('#chat-welcome');
    if (welcome) welcome.hidden = runs.length > 0;
    messages.querySelectorAll('.analysis-message').forEach((item) => item.remove());
    runs.forEach(renderRun);
    if (nearBottom || runs.length === 1) {
      // 长回答从摘要开始，避免自动滚过范围和可比性提示。
      const latest = messages.lastElementChild;
      if (latest?.classList.contains('assistant') && latest.offsetHeight > messages.clientHeight - 32) {
        messages.scrollTop += latest.getBoundingClientRect().top - messages.getBoundingClientRect().top - 12;
      } else {
        messages.scrollTop = messages.scrollHeight;
      }
    }
  }

  function startPolling(runId, returnToInput = false) {
    clearTimeout(polling);
    const expected = generation;
    const poll = async () => {
      if (expected !== generation) return;
      try {
        const result = await request(`/chat/runs/${encodeURIComponent(runId)}`);
        if (expected !== generation) return;
        updateRun(result);
        if (runningStatuses.has(result.status)) polling = setTimeout(poll, 1200);
        else {
          report('');
          if (returnToInput && document.activeElement === document.body && !historyDialog.open) {
            input.focus({preventScroll: true});
          }
        }
      } catch (error) {
        if (expected !== generation) return;
        report(`暂时无法获取进度：${error.message} 正在重试。`);
        polling = setTimeout(poll, 5000);
      }
    };
    polling = setTimeout(poll, 700);
  }

  function randomId() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('');
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const query = input.value.trim();
    if (!query || sending || uploading || activeRun) return;
    const payload = {message:query, background:true, attachments:uploads.map((file) => file.id), knowledge_settings:{enabled:$('#knowledge-enabled').checked}, react_mode:reactMode.value};
    if (chatId) payload.chat_id = chatId;
    const signature = JSON.stringify(payload);
    if (!pendingSubmission || pendingSubmission.signature !== signature) pendingSubmission = {signature, id:randomId()};
    payload.request_id = pendingSubmission.id;
    const expected = generation;
    sending = true;
    setBusy();
    report('正在提交分析…');
    try {
      const run = await request('/chat/query', {method:'POST', json:payload});
      if (expected !== generation) return;
      pendingSubmission = null;
      input.value = '';
      updateRun(run);
      report('');
      if (runningStatuses.has(run.status)) startPolling(run.run_id, true);
    } catch (error) {
      if (expected !== generation) return;
      report(`提交未确认：${error.message} 可以再次发送。`);
    } finally {
      sending = false;
      setBusy();
      if (!activeRun) input.focus();
    }
  });

  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  document.querySelectorAll('[data-suggestion]').forEach((suggestion) => suggestion.addEventListener('click', () => {
    input.value = suggestion.dataset.suggestion;
    input.focus();
  }));

  cancel.addEventListener('click', async () => {
    if (!activeRun) return;
    const expected = generation;
    cancel.disabled = true;
    try {
      const result = await request(`/chat/runs/${encodeURIComponent(activeRun)}/cancel`, {method:'POST', json:{}});
      if (expected !== generation) return;
      if (!runningStatuses.has(result.status)) generation += 1;
      updateRun(result);
      if (runningStatuses.has(result.status)) startPolling(result.run_id);
      else clearTimeout(polling);
      report('');
    } catch (error) { if (expected === generation) { report(`停止未确认：${error.message}`); cancel.disabled = false; } }
  });

  function renderFiles() {
    filesList.replaceChildren();
    uploads.forEach((file) => {
      const li = node('li');
      li.appendChild(node('span', '', file.name));
      const remove = button('移除', async () => {
        remove.disabled = true;
        try {
          await request(`/chat/uploads/${encodeURIComponent(file.id)}`, {method:'DELETE'});
          uploads = uploads.filter((item) => item.id !== file.id);
          renderFiles();
        } catch (error) { report(error.message); remove.disabled = false; }
      });
      remove.setAttribute('aria-label', `移除文件 ${file.name}`);
      remove.disabled = sending || Boolean(activeRun);
      li.appendChild(remove);
      filesList.appendChild(li);
    });
  }

  fileInput.addEventListener('change', async () => {
    const selected = Array.from(fileInput.files || []);
    const expected = generation;
    fileInput.value = '';
    if (!selected.length) return;
    if (uploads.length + selected.length > 10) { report('一次最多添加 10 个文件。'); return; }
    uploading = true;
    setBusy();
    for (const file of selected) {
      report(`正在添加 ${file.name}…`);
      const body = new FormData();
      body.append('file', file);
      try {
        const result = await request('/chat/upload', {method:'POST', body});
        if (expected !== generation) return;
        if (!result.id) throw new Error('服务器没有返回文件标识。');
        uploads.push({id:result.id, name:result.name || file.name});
        renderFiles();
        report('文件已添加。');
      } catch (error) { if (expected !== generation) return; report(`${file.name} 添加失败：${error.message}`); }
    }
    uploading = false;
    setBusy();
  });

  async function openHistory() {
    historyList.textContent = '正在加载历史记录…';
    if (typeof historyDialog.showModal === 'function') historyDialog.showModal();
    else historyDialog.setAttribute('open', '');
    try {
      const result = await request('/chat/history');
      historyList.replaceChildren();
      if (!Array.isArray(result.chats) || !result.chats.length) {
        historyList.textContent = '还没有历史记录。';
        return;
      }
      result.chats.forEach((chat) => {
        const row = node('div', 'analysis-history-row');
        const item = button('', async () => {
          item.disabled = true;
          try { await loadChat(chat.chat_id); historyDialog.close(); }
          catch (error) { historyList.prepend(node('p', '', error.message)); item.disabled = false; }
        });
        item.append(node('strong', '', chat.title || '未命名对话'), node('small', '', chat.updated_at || ''));
        const remove = button('删除', async () => {
          if (!window.confirm(`确定删除“${chat.title || '未命名对话'}”？删除后无法恢复。`)) return;
          remove.disabled = true;
          try {
            await request(`/chat/history/${encodeURIComponent(chat.chat_id)}`, {method:'DELETE'});
            row.remove();
            if (chat.chat_id === chatId) {
              generation += 1;
              clearTimeout(polling);
              chatId = null;
              runs = [];
              activeRun = null;
              pendingSubmission = null;
              rememberChat();
              render();
              setBusy();
            }
            if (!historyList.children.length) historyList.textContent = '还没有历史记录。';
          } catch (error) { historyList.prepend(node('p', '', `删除未完成：${error.message}`)); remove.disabled = false; }
        });
        remove.className = 'analysis-history-delete';
        remove.setAttribute('aria-label', `删除对话 ${chat.title || '未命名对话'}`);
        row.append(item, remove);
        historyList.appendChild(row);
      });
    } catch (error) { historyList.textContent = `加载失败：${error.message}`; }
  }

  async function loadChat(id) {
    const result = await request(`/chat/history/${encodeURIComponent(id)}`);
    generation += 1;
    clearTimeout(polling);
    chatId = id;
    runs = Array.isArray(result.runs) ? result.runs : [];
    activeRun = null;
    pendingSubmission = null;
    uploads = [];
    renderFiles();
    const running = [...runs].reverse().find((run) => runningStatuses.has(run.status));
    if (running) activeRun = running.run_id;
    rememberChat();
    render();
    setBusy();
    report('');
    if (running) startPolling(running.run_id);
  }

  $('#history-button').addEventListener('click', openHistory);
  $('#history-close').addEventListener('click', () => historyDialog.close());
  $('#new-chat').addEventListener('click', () => {
    generation += 1;
    clearTimeout(polling);
    chatId = null;
    runs = [];
    activeRun = null;
    sending = false;
    pendingSubmission = null;
    uploads = [];
    input.value = '';
    renderFiles();
    rememberChat();
    render();
    setBusy();
    report('已开始新对话。历史记录可在上方查看。');
    input.focus();
  });
  exportButton.addEventListener('click', () => {
    if (chatId) window.location.href = `/chat/export_chat_report?chat_id=${encodeURIComponent(chatId)}`;
  });
  printButton.addEventListener('click', () => {
    if (chatId) window.open(`/chat/export_chat_report?chat_id=${encodeURIComponent(chatId)}&format=html`, '_blank', 'noopener');
  });

  try {
    const saved = sessionStorage.getItem('medicalman.active-chat');
    if (saved) loadChat(saved).catch((error) => report(`无法恢复上次对话：${error.message}`));
  } catch (_) { /* Storage is optional. */ }
  setBusy();
})();
