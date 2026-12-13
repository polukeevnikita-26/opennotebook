'use strict';
const $ = id => document.getElementById(id);
const state = { notebooks: [], sources: [], notebook: null, mode: 'ask', generation: 0, panelGeneration: 0, poll: null, panelTrigger: null, chatGeneration: 0, loadingChat: false, chatReady: false };
const statusLabels = {queued:'В очереди', processing:'Обрабатывается', ready:'Готов', failed:'Ошибка обработки'};
const el = (tag, cls, text) => { const node=document.createElement(tag); if(cls) node.className=cls; if(text!==undefined) node.textContent=text; return node; };
async function request(path, options = {}) {
    const response = await fetch(path, options);
    if (!response.ok) {
        let detail;
        try {
            const body = await response.json();
            detail = typeof body.detail === 'string' ? body.detail : body.detail?.message;
        } catch { /* The preview gateway can return an HTML error page. */ }
        const error = new Error(detail || `Ошибка сервера (${response.status})`);
        error.status = response.status;
        throw error;
    }
    return response;
}
async function api(path, options = {}) {
    const response = await request(path, options);
    return response.status === 204 ? null : response.json();
}
async function askFromSources(path, question, history) {
    const response = await request(path, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'Accept': 'text/event-stream'},
        body: JSON.stringify({question, history, persist: true}),
    });
    if (!response.headers.get('Content-Type')?.includes('text/event-stream')) return response.json();

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let remaining = '';
    try {
        while (true) {
            const chunk = await reader.read();
            if (chunk.done) throw new Error('Соединение прервалось до получения ответа. Повторите запрос.');
            remaining += decoder.decode(chunk.value, {stream: true});
            let newline;
            while ((newline = remaining.indexOf('\n')) !== -1) {
                const line = remaining.slice(0, newline);
                remaining = remaining.slice(newline + 1);
                if (!line.startsWith('data: ')) continue;
                const message = JSON.parse(line.slice(6));
                if (message.error) throw new Error(message.error.message);
                return message.result;
            }
        }
    } finally {
        await reader.cancel().catch(() => {});
    }
}
function setMessage(node,text){node.textContent=text||'';}
function showSide(show){$('sidebar').classList.toggle('open',show); syncScrim();}
function showDetail(show){$('detail').classList.toggle('open',show); syncScrim(); if(show) $('close-detail').focus(); else if(state.panelTrigger?.isConnected) state.panelTrigger.focus();}
function syncScrim(){ $('sidebar').inert=matchMedia('(max-width:700px)').matches&&!$('sidebar').classList.contains('open'); $('detail').inert=matchMedia('(max-width:1100px)').matches&&!$('detail').classList.contains('open'); $('scrim').hidden=!(($('sidebar').classList.contains('open')&&matchMedia('(max-width:700px)').matches)||($('detail').classList.contains('open')&&matchMedia('(max-width:1100px)').matches)); }
function formatLocation(c){let parts=[]; if(c.page_number!=null)parts.push(`Страница ${c.page_number}`); if(c.timestamp_start!=null){let n=Math.floor(c.timestamp_start),h=Math.floor(n/3600),m=Math.floor(n%3600/60),s=n%60;parts.push('Таймкод '+(h?`${h}:`:'')+`${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`);} if(c.sheet_name)parts.push(`Лист «${c.sheet_name}»`);if(c.cell_range)parts.push(`Ячейки ${c.cell_range}`);if(c.section_title)parts.push(c.section_title);return parts.join(' · ') || 'Фрагмент источника';}
function safeHref(href){ try {const u=new URL(href,locationOrigin());if(u.origin===locationOrigin()&&u.pathname.startsWith('/api/sources/'))return u.href;if(['http:','https:'].includes(u.protocol)&&!u.username&&!u.password)return u.href;}catch{}return null;}
function locationOrigin(){return window.location.origin;}
function sourceWarnings(source){const labels={ocr_disabled:'текст скана не распознан',ocr_failed:'распознавание скана не удалось',image_content_unchecked:'текст или схема на изображении могли быть пропущены',table_detection_uncertain:'структура таблицы может быть определена неверно',table_detection_failed:'таблицу не удалось распознать'};return (source.metadata?.warnings||[]).filter(w=>labels[w.code]).map(w=>`${w.page?`Страница ${w.page}: `:''}${labels[w.code]}.`);}
function openCitation(evidence, trigger){ state.panelGeneration++;state.panelTrigger=trigger;const raw=evidence.citation;const source=state.sources.find(s=>s.id===raw.source_id);const c={...raw,title:source?.metadata?.filename || raw.title};const content=$('detail-content');content.replaceChildren();content.append(el('div','eyebrow','ЦИТАТА ИЗ ИСТОЧНИКА'),el('h2','detail-title',c.title || 'Источник'),el('div','detail-location',formatLocation(c)),el('div','quote',evidence.quote));const href=safeHref(c.href);if(href){const a=el('a','detail-link','Открыть оригинал ↗');a.href=href;a.target='_blank';a.rel='noopener noreferrer';content.append(a);}showDetail(true);content.scrollIntoView({block:'start'});}
async function openSource(source,trigger){const generation=++state.panelGeneration;state.panelTrigger=trigger;const content=$('detail-content');content.replaceChildren(el('div','eyebrow','ИСТОЧНИК'),el('h2','detail-title',source.metadata?.filename || source.title),el('p','muted','Загружаем фрагменты…'));showDetail(true);content.scrollIntoView({block:'start'});try{const segments=await api(`/api/sources/${source.id}/segments?limit=100`);if(generation!==state.panelGeneration)return;content.replaceChildren(el('div','eyebrow','ИСТОЧНИК'),el('h2','detail-title',source.metadata?.filename || source.title),el('div','detail-location',statusLabels[source.processing_status]||source.processing_status));const warnings=sourceWarnings(source);if(warnings.length)content.append(el('p','message','Возможны пропуски при обработке:\n'+warnings.join('\n')));if(source.error_details)content.append(el('p','message',source.error_details.message));if(source.original_file_path||source.original_url){let href=safeHref(source.original_file_path?`/api/sources/${source.id}/original`:source.original_url);if(href){let a=el('a','detail-link','Открыть оригинал ↗');a.href=href;a.target='_blank';a.rel='noopener noreferrer';content.append(a);}}let list=el('div','detail-list');if(!segments.length)list.append(el('p','muted',source.processing_status==='ready'?'В источнике нет текстовых фрагментов.':'Фрагменты появятся после обработки.'));for(const seg of segments){let block=el('div','detail-segment');block.append(el('div','detail-location',formatLocation(seg)),el('div','',seg.text));list.append(block);}if(segments.length===100)list.append(el('p','muted','Показаны первые 100 фрагментов.'));content.append(list);}catch(error){if(generation===state.panelGeneration)content.append(el('p','message',error.message));}}
function renderSources(){const list=$('sources');list.replaceChildren();$('source-count').textContent=String(state.sources.length);$('upload-button').disabled=!state.notebook;$('url-button').disabled=!state.notebook;if(!state.notebook){list.append(el('p','muted','Выберите блокнот.'));return;}if(!state.sources.length){list.append(el('p','muted','Здесь появятся добавленные материалы.'));return;}for(const source of state.sources){const row=el('div','source-row');let b=el('button','source');b.type='button';b.append(el('span','source-icon',source.source_type==='pdf'?'▤':'▧'));let info=el('span','source-info');info.append(el('span','source-name',source.metadata?.filename || source.title),el('span','source-status '+source.processing_status,statusLabels[source.processing_status]||source.processing_status));b.append(info);b.addEventListener('click',()=>openSource(source,b));const remove=el('button','source-delete','Удалить');remove.type='button';remove.setAttribute('aria-label',`Удалить источник ${source.metadata?.filename || source.title}`);remove.addEventListener('click',async()=>{if(!confirm(`Удалить источник «${source.metadata?.filename || source.title}» из блокнота? Ссылки на него в истории могут перестать работать.`))return;const notebook=state.notebook;remove.disabled=true;try{await api(`/api/sources/${source.id}`,{method:'DELETE'});if(notebook===state.notebook){state.panelGeneration++;$('detail-content').replaceChildren(...Array.from(initialDetail.childNodes,node=>node.cloneNode(true)));showDetail(false);setMessage($('source-message'),'Источник удалён.');await loadSources(notebook,state.generation);}}catch(error){setMessage($('source-message'),error.message);remove.disabled=false;}});row.append(b,remove);list.append(row);}}
async function loadSources(notebook, generation){try{let sources=await api(`/api/notebooks/${notebook}/sources?limit=1000`);if(generation!==state.generation || notebook!==state.notebook)return;state.sources=sources;renderSources();for(const [index,source] of sources.entries()){if(sourceWarnings(source).length){const status=$('sources').children[index]?.querySelector('.source-status');if(status)status.textContent+=' · Есть предупреждения';}}clearTimeout(state.poll);if(sources.some(s=>['queued','processing'].includes(s.processing_status)))state.poll=setTimeout(()=>loadSources(notebook,generation),1500);}catch(error){if(generation===state.generation)setMessage($('source-message'),error.message);}}
function historyKey(id){return `open-notebook.chat.${id}`;}
const historyCache = new Map();
function readHistory(){if(historyCache.has(state.notebook))return historyCache.get(state.notebook);try{const value=JSON.parse(localStorage.getItem(historyKey(state.notebook))||'[]');const items=Array.isArray(value)?value:[];historyCache.set(state.notebook,items);return items;}catch{return [];}}
function saveHistory(items){historyCache.set(state.notebook,items);try{localStorage.setItem(historyKey(state.notebook),JSON.stringify(items));}catch{setMessage($('source-message'),'Не удалось сохранить историю чата в браузере.');}}
async function loadChat(notebook){
    const generation=++state.chatGeneration;
    state.loadingChat=true;state.chatReady=false;$('submit-query').disabled=true;
    try{
        let items=await api(`/api/notebooks/${notebook}/chat`);
        if(generation!==state.chatGeneration || notebook!==state.notebook)return;
        const old=readHistory();
        if(!items.length && old.length){
            try{
                await api(`/api/notebooks/${notebook}/chat/import`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({turns:old})});
            }catch(error){if(error.status!==409)throw error;}
            items=await api(`/api/notebooks/${notebook}/chat`);
        }
        if(generation!==state.chatGeneration || notebook!==state.notebook)return;
        historyCache.set(notebook,items);
        state.chatReady=true;
        if(state.mode==='ask')renderHistory();
    }catch(error){
        if(generation===state.chatGeneration && notebook===state.notebook)setMessage($('source-message'),'Не удалось загрузить или перенести историю. Обновите страницу: '+error.message);
    }finally{
        if(generation===state.chatGeneration && notebook===state.notebook){state.loadingChat=false;$('submit-query').disabled=state.mode==='ask'&&!state.chatReady;}
    }
}
function renderHistory(){const box=$('result');const items=state.notebook?readHistory():[];box.replaceChildren();if(!items.length){box.append(el('div','empty-icon','✧'),el('h2','','Начните с вопроса'),el('p','','Ответы появятся здесь вместе с цитатами из ваших источников.'));return;}for(const item of items){const entry=el('section','chat-entry');entry.append(el('div','chat-question',item.question));renderAnswer(item.data,entry);box.append(entry);}box.scrollTop=box.scrollHeight;}
function empty(){if(state.mode==='ask'){renderHistory();return;}let result=$('result');result.replaceChildren(el('div','empty-icon','✧'),el('h2','','Найдите нужный фрагмент'),el('p','','Введите слова или фразу для поиска по материалам.'));}
const initialDetail = $('detail-content').cloneNode(true);
function selectNotebook(id){try{if(id)localStorage.setItem('open-notebook.selected',id);else localStorage.removeItem('open-notebook.selected');}catch{}$('detail-content').replaceChildren(...Array.from(initialDetail.childNodes, node=>node.cloneNode(true)));state.generation++;state.panelGeneration++;state.chatGeneration++;state.loadingChat=false;clearTimeout(state.poll);state.notebook=id||null;state.sources=[];state.panelTrigger=null;$('detail').classList.remove('open');syncScrim();const notebook=state.notebooks.find(n=>n.id===id);$('notebook-title').textContent=notebook?.title||'Ваш блокнот';$('top-notebook').textContent=notebook?.title||'Ваше пространство для исследований';$('crumb').textContent=notebook?.title||'БЛОКНОТ';$('query').value='';$('submit-query').disabled=!id;setMessage($('source-message'),'');renderSources();empty();if(id){loadSources(id,state.generation);loadChat(id);}window.dispatchEvent(new CustomEvent('notebook-selected'));}
async function loadNotebooks(selected){if(!selected){try{selected=localStorage.getItem('open-notebook.selected');}catch{}}let notebooks=await api('/api/notebooks?limit=1000');state.notebooks=notebooks;const select=$('notebook-select');select.replaceChildren();if(!notebooks.length){select.append(el('option','','Нет блокнотов'));select.disabled=true;selectNotebook(null);return;}select.disabled=false;for(const n of notebooks){const duplicate=notebooks.filter(item=>item.title===n.title).length>1;const option=el('option','',duplicate?`${n.title} · ${n.id.slice(0,8)}`:n.title);option.value=n.id;select.append(option);}const choice=notebooks.some(n=>n.id===selected)?selected:notebooks[0].id;select.value=choice;selectNotebook(choice);}
function setMode(mode){state.mode=mode;state.generation++;$('submit-query').disabled=!state.notebook||(mode==='ask'&&!state.chatReady);clearTimeout(state.poll);if(state.notebook)loadSources(state.notebook,state.generation);for(const type of ['ask','search']){$(`tab-${type}`).classList.toggle('active',mode===type);$(`tab-${type}`).setAttribute('aria-selected',String(mode===type));} $('query-label').textContent=mode==='ask'?'ЗАДАЙТЕ ВОПРОС':'ПОИСК ПО МАТЕРИАЛАМ';$('query-hint').textContent=mode==='ask'?'Ответ на основе ваших источников':'Найдём совпадения в источниках';$('query-helper').textContent=mode==='ask'?'Ответ будет сопровождаться ссылками на источники':'Поиск работает по словам и фразам';$('submit-query').replaceChildren(document.createTextNode(mode==='ask'?'Получить ответ ':'Искать '),el('span','','↗'));$('query').placeholder=mode==='ask'?'О чём вы хотите узнать?':'Что найти в источниках?';$('query').maxLength=mode==='ask'?500:1000;empty();}
function renderAnswer(data, box) {
    if (data.status === 'insufficient_evidence') {
        box.append(el('h2', '', 'Недостаточно данных'),
            el('p', '', 'В источниках не нашлось достаточно сведений для ответа.'));
        return;
    }

    const heading = data.status === 'conflicting_evidence' ? 'ИСТОЧНИКИ РАСХОДЯТСЯ' : 'ОТВЕТ НА ОСНОВЕ ИСТОЧНИКОВ';
    box.append(el('div', 'result-heading', heading));
    const citations = new Map(data.citations.map(citation => [String(citation.marker), citation]));
    const response = el('article', 'answer');
    for (const paragraph of data.answer.split(/\n{2,}/)) {
        const line = el('p');
        let cursor = 0;
        for (const match of paragraph.matchAll(/\[(\d+)\]/g)) {
            line.append(document.createTextNode(paragraph.slice(cursor, match.index)));
            const evidence = citations.get(match[1]);
            if (evidence) {
                const button = el('button', 'citation-button', match[0]);
                button.type = 'button';
                button.setAttribute('aria-label', `Открыть цитату ${match[1]}`);
                button.addEventListener('click', () => openCitation(evidence, button));
                line.append(button);
            } else {
                line.append(document.createTextNode(match[0]));
            }
            cursor = match.index + match[0].length;
        }
        line.append(document.createTextNode(paragraph.slice(cursor)));
        response.append(line);
    }
    box.append(response);
}
function renderSearch(data){let box=$('result');box.replaceChildren();
    if(!data.hits.length){box.append(el('div','empty-icon','⌕'),el('h2','','Ничего не найдено'),el('p','','Попробуйте другие слова или добавьте источник.'));return;}box.append(el('div','result-heading',`НАЙДЕНО ФРАГМЕНТОВ: ${data.hits.length}`));for(const hit of data.hits){let c=hit.citation;let source=state.sources.find(s=>s.id===c.source_id);let button=el('button','hit');button.type='button';button.append(el('span','hit-title',source?.metadata?.filename || c.title),el('span','hit-location',formatLocation(c)),el('span','hit-excerpt',hit.excerpt));button.addEventListener('click',()=>openCitation({citation:{...c,title:source?.metadata?.filename||c.title},quote:hit.excerpt},button));box.append(button);}}
$('query').addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!$('submit-query').disabled) $('query-form').requestSubmit();
});
$('query-form').addEventListener('submit', async event => {
    event.preventDefault();
    const question = $('query').value.trim();
    if (!state.notebook || !question || (state.mode==='ask' && !state.chatReady) || $('submit-query').disabled) return;

    const notebook = state.notebook;
    const mode = state.mode;
    const history = mode==='ask' ? readHistory().slice(-4).flatMap(item=>[
        {role:'user',content:item.question.slice(0,600)},
        ...(item.data.answer?[{role:'assistant',content:item.data.answer.slice(0,600)}]:[]),
    ]) : [];
    const generation = ++state.generation;
    const searchPath = `/api/notebooks/${notebook}/search?${new URLSearchParams({q: question})}`;
    const current = () => generation === state.generation && notebook === state.notebook;
    clearTimeout(state.poll);
    loadSources(notebook, generation);
    $('submit-query').disabled = true;
    const result = $('result');
    const pending = el('div', 'chat-pending');
    if (mode === 'ask') {
        if (!readHistory().length) result.replaceChildren();
        pending.append(el('div', 'chat-question', question));
        $('query').value = '';
    } else result.replaceChildren();
    pending.append(el('div', 'result-heading', mode === 'ask' ? 'ГОТОВИМ ОТВЕТ…' : 'ИЩЕМ В ИСТОЧНИКАХ…'),
        el('p', 'muted', mode === 'ask' ? 'Составляем ответ по материалам блокнота и проверяем ссылки.' : 'Проверяем материалы блокнота.'));
    result.append(pending);
    result.scrollTop = result.scrollHeight;
    try {
        const data = mode === 'ask'
            ? await askFromSources(`/api/notebooks/${notebook}/ask`, question, history)
            : await api(searchPath);
        if (!current()) return;
        if (mode === 'ask') {const items=readHistory();items.push({question,data});saveHistory(items);renderHistory();}
        else renderSearch(data);
    } catch (error) {
        if (!current()) return;
        pending.replaceChildren(el('div', 'result-heading', mode === 'ask' ? 'НЕ УДАЛОСЬ ПОДГОТОВИТЬ ОТВЕТ' : 'НЕ УДАЛОСЬ ВЫПОЛНИТЬ ПОИСК'), el('p', 'message', error.message));
        if(mode==='ask') $('query').value=question;
    } finally {
        if (current()) $('submit-query').disabled = false;
    }
});
$('tab-ask').onclick=()=>setMode('ask');$('tab-search').onclick=()=>setMode('search');$('notebook-select').onchange=e=>{selectNotebook(e.target.value);showSide(false);};$('new-notebook').onclick=()=>{$('create-form').hidden=false;$('new-title').focus();};$('cancel-create').onclick=()=>{$('create-form').hidden=true;$('new-notebook').focus();};$('create-form').onsubmit=async e=>{e.preventDefault();const title=$('new-title').value.trim();if(!title)return;try{let n=await api('/api/notebooks',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title})});$('create-form').hidden=true;$('new-title').value='';await loadNotebooks(n.id);}catch(error){setMessage($('source-message'),error.message);}};
$('upload-button').onclick=()=>$('file-input').click();$('file-input').onchange=async e=>{let file=e.target.files[0],notebook=state.notebook,generation=state.generation;if(!file||!notebook)return;setMessage($('source-message'),'Загружаем файл…');let form=new FormData();form.append('file',file);try{await api(`/api/notebooks/${notebook}/sources/file`,{method:'POST',body:form});if(generation===state.generation){setMessage($('source-message'),'Файл добавлен.');await loadSources(notebook,generation);}}catch(error){if(generation===state.generation)setMessage($('source-message'),error.message);}finally{e.target.value='';}};
$('url-button').onclick=()=>{$('url-form').hidden=false;$('source-url').focus();};$('cancel-url').onclick=()=>{$('url-form').hidden=true;$('url-button').focus();};$('url-form').onsubmit=async e=>{e.preventDefault();let notebook=state.notebook,generation=state.generation;setMessage($('source-message'),'Добавляем ссылку…');try{await api(`/api/notebooks/${notebook}/sources/url`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:$('source-url').value})});if(generation===state.generation){$('url-form').hidden=true;$('source-url').value='';setMessage($('source-message'),'Ссылка добавлена.');await loadSources(notebook,generation);}}catch(error){if(generation===state.generation)setMessage($('source-message'),error.message);}};
$('show-sidebar').onclick=()=>{showSide(true);$('notebook-select').focus();};document.querySelector('.close-side').onclick=()=>showSide(false);$('show-detail').onclick=()=>{state.panelTrigger=$('show-detail');showDetail(true);};$('close-detail').onclick=()=>showDetail(false);$('scrim').onclick=()=>{showSide(false);showDetail(false);};window.addEventListener('resize',syncScrim);document.addEventListener('keydown',e=>{if(e.key==='Escape'){showSide(false);if($('detail').classList.contains('open'))showDetail(false);}});
syncScrim();
loadNotebooks().catch(error=>{setMessage($('source-message'),error.message);$('notebook-select').disabled=true;$('submit-query').disabled=true;});

$('studio-ask').onclick=()=>{showDetail(false);setMode('ask');$('query').focus();};
$('studio-search').onclick=()=>{showDetail(false);setMode('search');$('query').focus();};
$('studio-source').onclick=()=>{if(state.sources.length)openSource(state.sources[0],$('studio-source'));else{showDetail(false);showSide(true);$('upload-button').focus();}};
$('studio-add').onclick=()=>{showDetail(false);$('file-input').click();};
