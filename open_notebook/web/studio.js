'use strict';
(() => {
  const modal = $('studio-modal');
  const studio = {notebook: null, epoch: 0, notes: [], jobs: [], archived: false,
    note: null, mode: 'library', job: null, timer: null, drafts: new Map(), saving: false, viewVersion: 0};
  const active = job => ['queued', 'running', 'cancelling'].includes(job.status);
  const path = suffix => `/api/notebooks/${studio.notebook}${suffix}`;
  const json = body => ({headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const message = (text, error = false) => {
    $('studio-message').textContent = text;
    $('studio-message').classList.toggle('error', error);
  };
  const button = (text, action, cls = 'outline') => {
    const node = el('button', cls, text); node.type = 'button'; node.onclick = action; return node;
  };
  const current = (notebook, epoch) => studio.notebook === notebook && studio.epoch === epoch;
  const draftKey = () => studio.notebook + '/' + (studio.note?.id || 'new');
  function rememberDraft() {
    if (studio.mode !== 'note' || !$('note-title') || studio.saving) return;
    const title = $('note-title').value, body = $('note-body').value;
    if (title === (studio.note?.title || '') && body === (studio.note?.body || '')) studio.drafts.delete(draftKey());
    else studio.drafts.set(draftKey(), {title, body, version: studio.note?.version});
  }
  function open() {
    if (!studio.notebook) return;
    if (!modal.open) modal.showModal();
    $('studio-modal-notebook').textContent = $('notebook-title').textContent;
  }
  function item(note) {
    const node = button('', () => openNote(note.id), 'connection-item');
    node.append(el('strong', '', (note.kind === 'research' ? '✧ ' : '✎ ') + note.title),
      el('small', '', new Date(note.updated_at).toLocaleString('ru-RU', {dateStyle: 'short', timeStyle: 'short'})));
    return node;
  }
  function renderLibrary() {
    const list = $('studio-library-list'); list.replaceChildren();
    for (const note of studio.notes) list.append(item(note));
    if (!studio.notes.length) list.append(el('p', 'settings-note', studio.archived ? 'Архив пуст.' : 'Пока нет заметок.'));
    $('studio-archive-toggle').textContent = studio.archived ? 'Вернуться к заметкам' : 'Показать архив';
    const recent = $('studio-items'); recent.replaceChildren();
    if (!studio.archived) for (const note of studio.notes.slice(0, 3)) recent.append(item(note));
    if (!recent.childNodes.length) recent.append(el('p', 'settings-note', 'Сохраняйте свои мысли и отчёты исследований.'));
    const pending = studio.jobs.find(active);
    const status = $('studio-job-status'); status.replaceChildren();
    if (pending) status.append(button(`${pending.progress}% · ${pending.stage}`, () => showJob(pending), 'studio-job-link'));
    else {
      const last = studio.jobs[0];
      if (last && last.status !== 'completed') status.append(button(last.stage, () => showJob(last), 'studio-job-link'));
    }
  }
  async function load() {
    clearTimeout(studio.timer);
    if (!studio.notebook) return;
    const notebook = studio.notebook, epoch = studio.epoch;
    try {
      const [notes, jobs] = await Promise.all([
        api(path('/notes?archived=' + studio.archived)), api(path('/deep-research')),
      ]);
      if (!current(notebook, epoch)) return;
      studio.notes = notes; studio.jobs = jobs; renderLibrary();
      if (studio.mode === 'job' && studio.job) {
        const job = jobs.find(j => j.id === studio.job.id);
        if (job) {
          studio.job = job;
          if (job.status === 'completed' && job.note_id) {
            if (modal.open) await openNote(job.note_id);
            else { studio.mode = 'library'; studio.job = null; }
          }
          else renderJob(job);
        }
      }
      if (jobs.some(active)) studio.timer = setTimeout(load, 2000);
    } catch (error) {
      if (!current(notebook, epoch)) return;
      $('studio-job-status').textContent = error.message;
      studio.timer = setTimeout(load, 5000);
    }
  }
  function switchNotebook() {
    rememberDraft(); clearTimeout(studio.timer); studio.epoch++;
    studio.notebook = state.notebook; studio.notes = []; studio.jobs = [];
    studio.note = null; studio.job = null; studio.mode = 'library'; studio.archived = false;
    if (modal.open) modal.close();
    $('studio-view').replaceChildren(); renderLibrary();
    $('studio-note').disabled = $('studio-research').disabled = $('studio-all').disabled = !studio.notebook;
    if (studio.notebook) load();
  }
  function field(label, id, type, value, maxLength) {
    const wrapper = el('div'); const caption = el('label', '', label); caption.htmlFor = id;
    const input = el(type === 'textarea' ? 'textarea' : 'input'); input.id = id;
    if (type !== 'textarea') input.type = type;
    input.value = value || ''; input.maxLength = maxLength;
    wrapper.append(caption, input); return wrapper;
  }
  function editNote(note = null) {
    studio.viewVersion++;
    rememberDraft(); studio.note = note; studio.mode = 'note'; studio.job = null;
    const draft = studio.drafts.get(draftKey());
    if (draft && note) studio.note = {...note, version: draft.version};
    open(); message(draft ? 'Восстановлен несохранённый черновик.' : '');
    const view = $('studio-view'); view.replaceChildren(el('h3', '', note ? 'Заметка' : 'Новая заметка'));
    const form = el('form'); form.append(
      field('Название', 'note-title', 'text', draft?.title ?? note?.title, 300),
      field('Текст заметки', 'note-body', 'textarea', draft?.body ?? note?.body, 100000));
    const submit = el('button', 'primary', 'Сохранить заметку'); submit.id = 'save-note'; submit.type = 'submit';
    form.append(el('p', 'settings-note', 'Заметка хранится в этом блокноте. Текст не отправляется модели.'), submit);
    view.append(form); $('note-title').required = true;
    if (note) view.append(button(note.archived ? 'Восстановить из архива' : 'В архив', () => archive(note)));
    form.onsubmit = async event => {
      event.preventDefault(); if (studio.saving) return;
      const notebook = studio.notebook, epoch = studio.epoch, ident = studio.note?.id;
      const key = draftKey();
      const payload = {title: $('note-title').value.trim(), body: $('note-body').value};
      if (ident) payload.version = studio.note.version;
      if (!payload.title) { message('Введите название заметки.', true); return; }
      studio.saving = true; submit.disabled = true; message('Сохраняем…');
      for (const input of form.querySelectorAll('input,textarea')) input.disabled = true;
      try {
        const saved = await api(`/api/notebooks/${notebook}/notes${ident ? '/' + ident : ''}`, {method: ident ? 'PUT' : 'POST', ...json(payload)});
        studio.drafts.delete(key);
        if (!current(notebook, epoch)) return;
        if (form.isConnected) { studio.note = saved; $('note-title').value = saved.title; $('note-body').value = saved.body; message('Заметка сохранена.'); }
        await load();
      } catch (error) { if (current(notebook, epoch) && form.isConnected) message(error.message, true); }
      finally { studio.saving = false; if (submit.isConnected) { submit.disabled = false; for (const input of form.querySelectorAll('input,textarea')) input.disabled = false; } }
    };
    $('note-title').focus();
  }
  async function archive(note) {
    const notebook = studio.notebook, epoch = studio.epoch;
    try {
      await api(path(`/notes/${note.id}/archive?archived=${!note.archived}`), {method: 'POST'});
      if (!current(notebook, epoch)) return;
      studio.drafts.delete(draftKey()); studio.note = null; studio.mode = 'library';
      $('studio-view').replaceChildren(el('h3', '', note.archived ? 'Заметка восстановлена' : 'Перемещено в архив'));
      message(''); await load();
    } catch (error) { if (current(notebook, epoch)) message(error.message, true); }
  }
  async function openNote(id) {
    rememberDraft();
    const requestVersion = ++studio.viewVersion;
    const notebook = studio.notebook, epoch = studio.epoch;
    try {
      const note = await api(path('/notes/' + id));
      if (!current(notebook, epoch) || requestVersion !== studio.viewVersion) return;
      if (note.kind === 'note') editNote(note);
      else renderReport(note);
    } catch (error) { if (current(notebook, epoch)) message(error.message, true); }
  }
  function citedText(text, citations) {
    const paragraph = el('p', 'studio-report-text'); const evidence = new Map(citations.map(c => [String(c.marker), c]));
    let cursor = 0;
    for (const match of text.matchAll(/\[(\d+)\]/g)) {
      paragraph.append(document.createTextNode(text.slice(cursor, match.index)));
      const citation = evidence.get(match[1]);
      if (citation) {
        const link = button(match[0], () => { modal.close(); openCitation(citation, $('studio-research')); }, 'citation-button');
        link.setAttribute('aria-label', 'Открыть цитату ' + match[1]); paragraph.append(link);
      } else paragraph.append(document.createTextNode(match[0]));
      cursor = match.index + match[0].length;
    }
    paragraph.append(document.createTextNode(text.slice(cursor))); return paragraph;
  }
  function renderReport(note) {
    studio.viewVersion++;
    rememberDraft(); studio.note = note; studio.mode = 'report'; studio.job = null; open(); message('');
    const report = note.report, view = $('studio-view');
    view.replaceChildren(el('span', 'connection-kind', 'DEEP RESEARCH'), el('h3', '', note.title));
    if (!report) { view.append(el('p', '', note.body)); return; }
    view.append(el('p', 'settings-note', `Модель: ${report.model} · запросов: ${report.model_calls} · просмотрено фрагментов: ${report.reviewed_segments} из ${report.total_segments}`));
    view.append(el('p', 'settings-note', 'Источники: ' + report.sources.map(s => s.title).join(', ')));
    if (!report.sections.length) view.append(el('p', '', 'Недостаточно данных для подтверждённых выводов.'));
    for (const section of report.sections) view.append(el('h4', '', section.title), citedText(section.text, report.citations));
    view.append(el('h4', '', 'Границы исследования'));
    const limits = el('ul', 'research-limits'); for (const text of report.limitations) limits.append(el('li', '', text)); view.append(limits);
    if (report.followup_query) {
      const details = el('details'); details.append(el('summary', '', 'Дополнительный поисковый запрос'), el('p', 'settings-note', report.followup_query)); view.append(details);
    }
    view.append(button('Создать заметку по выводам', () => {
      studio.mode = 'report'; editNote(); $('note-title').value = ('Заметка: ' + note.title).slice(0, 300);
      $('note-body').value = note.body + '\n\n' + report.citations.map(c => `[${c.marker}] ${c.citation.title}, ${formatLocation(c.citation)}: «${c.quote}»`).join('\n');
    }), button(note.archived ? 'Восстановить из архива' : 'В архив', () => archive(note), 'text-button'));
  }
  function showJob(job) { studio.viewVersion++; rememberDraft(); studio.mode = 'job'; studio.job = job; studio.note = null; open(); message(''); renderJob(job); load(); }
  function renderJob(job) {
    const view = $('studio-view');
    view.replaceChildren(el('span', 'connection-kind', 'DEEP RESEARCH'), el('h3', '', job.topic), el('p', '', job.stage));
    if (active(job)) {
      const progress = el('progress'); progress.max = 100; progress.value = job.progress; progress.setAttribute('aria-label', 'Ход исследования');
      view.append(progress, el('p', 'settings-note', 'Можно закрыть окно. Исследование продолжится, отчёт появится в «Студии».'));
      const cancel = button('Остановить исследование', async () => {
        const notebook = studio.notebook, epoch = studio.epoch;
        cancel.disabled = true;
        try { const result = await api(path(`/deep-research/${job.id}/cancel`), {method: 'POST'}); if (current(notebook, epoch)) { studio.job = result; renderJob(result); } }
        catch (error) { if (current(notebook, epoch)) message(error.message, true); }
      });
      cancel.disabled = job.status === 'cancelling'; view.append(cancel);
    } else if (job.note_id) view.append(button('Открыть отчёт', () => openNote(job.note_id)));
    else {
      if (job.error) view.append(el('p', 'models-message error', job.error.message + ' (' + job.error.code + ')'));
      view.append(button('Новое исследование', setupResearch));
    }
  }
  async function setupResearch() {
    studio.viewVersion++;
    rememberDraft(); studio.mode = 'setup'; studio.note = null; studio.job = null; open(); message('');
    const notebook = studio.notebook, epoch = studio.epoch, view = $('studio-view');
    view.replaceChildren(el('h3', '', 'Исследование по источникам'), el('p', 'settings-note', 'Загружаем материалы…'));
    try {
      const sources = await api(path('/sources?limit=1000'));
      if (!current(notebook, epoch) || studio.mode !== 'setup') return;
      view.replaceChildren(el('h3', '', 'Исследование по источникам'));
      view.append(el('p', 'settings-note', 'Активная модель проанализирует материалы в несколько этапов, уточнит локальный поиск и сохранит отчёт с цитатами. Поиск в интернете не выполняется. До пяти запросов модели; используются лимиты вашей подписки или тариф API.'));
      const pending = studio.jobs.find(active);
      if (pending) { view.append(button('Открыть текущее исследование', () => showJob(pending))); return; }
      const form = el('form'); form.id = 'deep-research-form';
      form.append(field('Тема или исследовательский вопрос', 'research-topic', 'textarea', '', 500));
      const fieldset = el('fieldset', 'research-sources'); fieldset.append(el('legend', '', 'Источники — выберите до 8'));
      let ready = 0;
      for (const source of sources) {
        const label = el('label', 'check-label'); const check = el('input'); check.type = 'checkbox'; check.value = source.id;
        check.name = 'research-source'; check.disabled = source.processing_status !== 'ready';
        check.checked = !check.disabled && ready++ < 8;
        label.append(check, el('span', '', (source.metadata?.filename || source.title) + (check.disabled ? ' · ' + (statusLabels[source.processing_status] || source.processing_status) : ''))); fieldset.append(label);
      }
      if (!sources.length) fieldset.append(el('p', 'settings-note', 'Сначала добавьте и обработайте источники.'));
      const submit = el('button', 'primary', 'Начать исследование'); submit.type = 'submit'; submit.id = 'start-research'; submit.disabled = ready === 0;
      form.append(fieldset, submit); view.append(form); $('research-topic').required = true;
      form.onsubmit = async event => {
        event.preventDefault();
        const ids = Array.from(fieldset.querySelectorAll('input:checked'), input => input.value);
        const topic = $('research-topic').value.trim();
        if (!topic || ids.length < 1 || ids.length > 8) { message('Введите тему и выберите от 1 до 8 готовых источников.', true); return; }
        submit.disabled = true; message('Запускаем…');
        try {
          const job = await api(`/api/notebooks/${notebook}/deep-research`, {method: 'POST', ...json({topic, source_ids: ids})});
          if (current(notebook, epoch)) showJob(job);
        } catch (error) { if (current(notebook, epoch)) { message(error.message, true); submit.disabled = false; } }
      };
      $('research-topic').focus();
    } catch (error) { if (current(notebook, epoch)) message(error.message, true); }
  }
  $('studio-note').onclick = () => editNote();
  $('studio-research').onclick = setupResearch;
  $('studio-all').onclick = () => { open(); if (studio.mode === 'library') $('studio-view').replaceChildren(el('h3', '', 'Заметки и исследования'), el('p', 'settings-note', 'Выберите материал слева или создайте заметку.')); load(); };
  $('studio-modal-new').onclick = () => editNote(); $('studio-modal-research').onclick = setupResearch;
  $('close-studio').onclick = () => modal.close();
  modal.addEventListener('close', () => { rememberDraft(); $('studio-all').focus(); });
  $('studio-archive-toggle').onclick = () => { studio.archived = !studio.archived; load(); };
  window.addEventListener('notebook-selected', switchNotebook); switchNotebook();
})();
