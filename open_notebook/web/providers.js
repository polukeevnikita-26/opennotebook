'use strict';
// Settings stay on the local server. Saved secrets are never loaded into the DOM.
(() => {
  const settings = {catalog: null, connections: [], active: null, selected: null, busy: false};
  const dialog = $('model-dialog');
  const message = (text, error = false) => {
    $('models-message').textContent = text;
    $('models-message').classList.toggle('error', error);
  };
  const selected = () => settings.connections.find(c => c.id === settings.selected);
  const provider = () => settings.catalog.providers.find(p => p.id === $('provider-select').value);
  const json = body => ({headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});

  function actions() {
    const connection = selected();
    const dirty = !connection?.builtin && dialog.dataset.dirty === 'true';
    $('activate-connection').disabled = settings.busy || !connection || dirty || connection.id === settings.active;
    $('activate-connection').textContent = connection?.id === settings.active ? 'Используется сейчас' : 'Использовать';
    $('test-connection').disabled = settings.busy || !connection || dirty;
    $('delete-connection').hidden = !connection || connection.builtin;
    $('delete-connection').disabled = settings.busy || connection?.id === settings.active;
    $('save-connection').disabled = settings.busy;
    $('add-connection').disabled = settings.busy;
    for (const button of $('connection-list').querySelectorAll('button')) button.disabled = settings.busy;
  }

  function renderConnections() {
    $('connection-list').replaceChildren();
    for (const connection of settings.connections) {
      const button = el('button', 'connection-item');
      button.type = 'button';
      button.classList.toggle('selected', connection.id === settings.selected);
      button.setAttribute('aria-pressed', String(connection.id === settings.selected));
      button.append(el('strong', '', connection.name));
      button.append(el('small', '', connection.id === settings.active ? '● Используется сейчас' :
        connection.id === 'chatgpt' ? 'Подписка · через Codex' : connection.id === 'ollama' ? 'На вашем Mac' : connection.model));
      button.onclick = () => edit(connection.id);
      $('connection-list').append(button);
    }
    const active = settings.connections.find(c => c.id === settings.active);
    $('model-settings').textContent = active?.name || 'Модели';
    $('model-settings').title = 'Модели и провайдеры: ' + (active?.name || 'выбрать подключение');
    actions();
  }

  async function refresh() {
    const data = await api('/api/model-connections');
    settings.connections = data.connections;
    settings.active = data.active_connection_id;
    renderConnections();
  }

  function options(preferred) {
    const query = $('provider-search').value.trim().toLocaleLowerCase();
    const providers = settings.catalog.providers.filter(p => `${p.name} ${p.id}`.toLocaleLowerCase().includes(query));
    const popular = ['deepseek', 'openai', 'anthropic', 'google', 'openrouter'];
    providers.sort((a, b) => {
      const rank = p => popular.includes(p.id) ? popular.indexOf(p.id) : 100;
      return rank(a) - rank(b) || a.name.localeCompare(b.name);
    });
    $('provider-select').replaceChildren();
    const custom = el('option', '', 'Свой провайдер / совместимый API');
    custom.value = 'custom';
    $('provider-select').append(custom);
    for (const p of providers) {
      const option = el('option', '', p.name + (p.supported ? '' : ' · через шлюз'));
      option.value = p.id;
      $('provider-select').append(option);
    }
    $('provider-count').textContent = `(${providers.length} из ${settings.catalog.providers.length})`;
    $('provider-select').value = preferred === 'custom' || providers.some(p => p.id === preferred) ? preferred : providers[0]?.id || 'custom';
  }

  function modelOptions() {
    const p = provider();
    $('provider-models').replaceChildren();
    for (const model of p?.models || []) {
      const option = el('option', '', model.name);
      option.value = model.id;
      $('provider-models').append(option);
    }
    $('provider-model-hint').textContent = p?.models.length ? `${p.models.length} моделей в каталоге. Можно ввести другой ID вручную.` : 'Укажите точный ID модели у вашего провайдера.';
    $('provider-note').textContent = p?.requires_endpoint ?
      'Для этого провайдера нужен персональный адрес API с вашим ID аккаунта или продукта. Укажите полный адрес ниже.' : p && !p.supported ?
      'Этот провайдер требует специальной авторизации. Для подключения здесь нужен шлюз с одним из поддерживаемых форматов API; укажите его адрес и ключ. Прямой вход AWS IAM, Azure или Vertex здесь не выполняется.' :
      'Адрес и формат API заполнены из каталога. При необходимости их можно изменить ниже.';
  }

  function changeProvider() {
    const p = provider();
    $('connection-name').value = p?.name || '';
    $('connection-model').value = '';
    $('connection-key').value = '';
    $('connection-url').value = p?.base_url || '';
    $('connection-protocol').value = p?.protocol || 'openai-chat';
    $('connection-json').checked = true;
    $('clear-connection-key').checked = false;
    $('clear-key-label').hidden = true;
    $('connection-advanced').open = !p?.supported || p?.requires_endpoint;
    modelOptions();
    dialog.dataset.dirty = 'true';
    actions();
  }

  function edit(id) {
    settings.selected = id;
    const c = selected();
    message('');
    dialog.dataset.dirty = 'false';
    $('connection-key').value = '';
    $('clear-connection-key').checked = false;
    $('connection-form').hidden = !!c?.builtin;
    $('builtin-connection').hidden = !c?.builtin;
    if (c?.builtin) {
      const subscription = c.id === 'chatgpt';
      const localServer = c.id === 'llamacpp' ? 'llama.cpp' : 'Ollama';
      $('builtin-kind').textContent = subscription ? 'ПОДПИСКА CHATGPT' : 'ЛОКАЛЬНАЯ МОДЕЛЬ';
      $('builtin-name').textContent = c.name;
      $('builtin-description').textContent = subscription ?
        'Используйте действующую подписку ChatGPT через установленный Codex CLI. API-ключ OpenAI не нужен. Существующая авторизация сохранена.' :
        'Ответы создаёт ' + localServer + ' на сервере Open Notebook. Вопросы и источники обрабатываются локально.';
      $('builtin-model').textContent = 'Модель: ' + c.model;
      $('builtin-help').textContent = subscription ? 'Если вход ещё не выполнен, запустите в терминале: codex login. Лимиты определяются вашей подпиской.' :
        localServer + ' должен быть запущен с загруженной моделью. Адрес: ' + c.base_url;
    } else {
      $('connection-form-title').textContent = c ? 'Настройки подключения' : 'Новое подключение';
      $('provider-search').value = '';
      options(c?.provider_id || 'deepseek');
      changeProvider();
      if (c) {
        $('connection-name').value = c.name;
        $('connection-model').value = c.model;
        $('connection-url').value = c.base_url;
        $('connection-protocol').value = c.protocol;
        $('connection-json').checked = c.json_mode;
      }
      $('clear-key-label').hidden = !c?.has_api_key;
      $('connection-key').placeholder = c?.has_api_key ? 'Сохранён. Оставьте пустым, чтобы не менять' : 'Ключ провайдера';
      dialog.dataset.dirty = c ? 'false' : 'true';
    }
    renderConnections();
  }

  async function run(operation, progress) {
    if (settings.busy) return;
    settings.busy = true;
    actions();
    message(progress);
    try { await operation(); }
    catch (error) { message(error.message, true); }
    finally { settings.busy = false; actions(); }
  }

  $('model-settings').onclick = async () => {
    dialog.showModal();
    message('Загружаем настройки…');
    try {
      const [catalog] = await Promise.all([settings.catalog || api('/api/model-providers'), refresh()]);
      settings.catalog = catalog;
      $('catalog-date').textContent = ' · ' + catalog.providers.length + ' провайдеров · ' + catalog.updated_at;
      edit(settings.active);
    } catch (error) { message(error.message, true); }
  };
  $('close-models').onclick = () => dialog.close();
  dialog.addEventListener('close', () => { $('connection-key').value = ''; $('model-settings').focus(); });
  $('add-connection').onclick = () => { if (settings.catalog) edit(null); };
  $('provider-search').oninput = () => { options($('provider-select').value); changeProvider(); };
  $('provider-select').onchange = changeProvider;
  $('connection-form').addEventListener('input', () => { dialog.dataset.dirty = 'true'; actions(); });
  $('connection-form').addEventListener('change', () => { dialog.dataset.dirty = 'true'; actions(); });
  $('connection-form').onsubmit = event => {
    event.preventDefault();
    const id = settings.selected;
    const payload = {
      name: $('connection-name').value.trim(), provider_id: $('provider-select').value,
      model: $('connection-model').value.trim(), protocol: $('connection-protocol').value,
      base_url: $('connection-url').value.trim(), json_mode: $('connection-json').checked,
    };
    if ($('clear-connection-key').checked) payload.api_key = '';
    else if ($('connection-key').value.trim()) payload.api_key = $('connection-key').value.trim();
    run(async () => {
      const saved = await api('/api/model-connections' + (id ? '/' + id : ''), {method: id ? 'PUT' : 'POST', ...json(payload)});
      $('connection-key').value = '';
      await refresh();
      edit(saved.id);
      message('Подключение сохранено. Проверьте его и нажмите «Использовать».');
    }, 'Сохраняем подключение…');
  };
  $('activate-connection').onclick = () => run(async () => {
    await api(`/api/model-connections/${settings.selected}/activate`, {method: 'POST'});
    await refresh();
    message('Подключение выбрано. Оно будет использоваться для следующих вопросов.');
  }, 'Выбираем подключение…');
  $('test-connection').onclick = () => run(async () => {
    const result = await api(`/api/model-connections/${settings.selected}/test`, {method: 'POST'});
    message('Подключение работает. Модель вернула проверяемую цитату. ' + result.model);
  }, 'Проверяем реальный ответ модели на тестовом фрагменте…');
  $('delete-connection').onclick = () => {
    if (!confirm('Удалить это подключение и сохранённый API-ключ?')) return;
    run(async () => {
      await api(`/api/model-connections/${settings.selected}`, {method: 'DELETE'});
      await refresh(); edit(settings.active); message('Подключение удалено.');
    }, 'Удаляем подключение…');
  };
  refresh().catch(() => { $('model-settings').textContent = 'Модели'; });
})();
