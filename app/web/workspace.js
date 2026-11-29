'use strict';
/* Full Habitat workspace. Writes require a submitted form and explicit confirmation. */
(() => {
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
const TZ = 'Europe/Kyiv';
const present = v => v !== null && v !== undefined && Number.isFinite(Number(v));
const number = (v, digits = 0) => present(v) ? Number(v).toLocaleString('uk-UA', {maximumFractionDigits: digits, minimumFractionDigits: digits}) : '—';
const value = (v, unit = '', digits = 0) => `${number(v, digits)}${present(v) && unit ? ` <small>${esc(unit)}</small>` : ''}`;
const energy = v => present(v) ? Number(v) >= 1000 ? value(v / 1000, 'кВт·год', 2) : value(v, 'Вт·год') : '—';
const duration = hours => {
  if (!present(hours)) return '—';
  const m = Math.max(0, Math.round(Number(hours) * 60));
  return m >= 2880 ? value(m / 1440, 'діб', 1) : `${Math.floor(m / 60)} <small>год</small> ${m % 60} <small>хв</small>`;
};
const dateTime = ts => present(ts) && ts > 0 ? new Date(ts * 1000).toLocaleString('uk-UA', {timeZone: TZ}) : '—';
const hex = v => present(v) ? '0x' + (Number(v) & 0xffff).toString(16).padStart(4, '0') : '—';
const GROUPS = {all:'Усі', status:'Стан', grid:'Мережа', inverter:'Інвертор', output:'Вихід', battery:'Батарея', pv:'СЕС', temp:'Температури', settings:'Уставки', info:'Інформація', unknown:'Невідомі'};
const ORDER = ['Живлення', 'Акумулятор', 'Системні', 'Базові', 'Вихід', 'Заряд', 'Батарея', 'Захист і SOC', 'Вирівнювання', 'Не ідентифіковані'];
const VIEWS = {home:'Дім', monitor:'Моніторинг', settings:'Налаштування', other:'Регістри та міст'};
let view = 'home', latest = null, live = false, failed = false, lastReceived = 0;
let period = 1440, monitorSeq = 0, group = 'all', settingsQuery = '', registerQuery = '';
let configSeq = 0, writesSeq = 0, chartSeq = 0;
let config = null, allowUnknown = false, saving = false;
const drafts = new Map(), results = new Map();

async function getJSON(url) {
  const response = await fetch(url, {method:'GET', cache:'no-store', signal:AbortSignal.timeout(25000)});
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const result = await response.json();
  if (result.error) throw new Error(result.error);
  return result;
}
function message(id, text = '', error = false) {
  const el = $(id);
  el.textContent = text;
  el.classList.toggle('is-error', error);
}
function isCurrent() {
  const age = latest?.meta?.last_poll ? Date.now() / 1000 - lastReceived + latest.now - latest.meta.last_poll : Infinity;
  return live && !failed && age <= 90;
}
function cacheNote() {
  if (!latest) return 'Очікуємо дані інвертора…';
  if (isCurrent()) return 'Поточні значення з інвертора. Оновлюються кожні 5 с.';
  return `Останні збережені значення: ${dateTime(latest.meta?.last_poll)}. ${failed ? 'Міст недоступний.' : 'Інвертор не на зв’язку.'}`;
}

/* Tabs keep one URL and the original overview. Keyboard works like a tablist. */
function selectView(name, updateHash = true) {
  view = Object.hasOwn(VIEWS, name) ? name : 'home';
  $$('.main-nav [data-view]').forEach(b => {
    const selected = b.dataset.view === view;
    b.setAttribute('aria-selected', String(selected)); b.tabIndex = selected ? 0 : -1;
  });
  Object.keys(VIEWS).forEach(k => { $('#view-' + k).hidden = k !== view; });
  $('.page-identity strong').textContent = VIEWS[view];
  $('.page-identity > span').textContent = view === 'home' ? 'Просторовий огляд' : 'Мій енергопростір';
  document.title = `${VIEWS[view]} — Anenji`;
  document.body.dataset.view = view;
  if (updateHash) history.replaceState(null, '', '#' + view);
  window.dispatchEvent(new Event('resize'));
  if (view === 'monitor') loadMonitor();
  if (view === 'settings') { renderSettings(); loadConfig(); loadWrites(); }
  if (view === 'other') { renderRegisters(); renderBridge(); }
}
$('.main-nav').addEventListener('click', e => {
  const button = e.target.closest('button[data-view]');
  if (button) selectView(button.dataset.view);
});
$('.main-nav').addEventListener('keydown', e => {
  const tabs = $$('.main-nav [data-view]'), current = tabs.indexOf(document.activeElement);
  if (current < 0 || !['ArrowRight','ArrowLeft','Home','End'].includes(e.key)) return;
  e.preventDefault();
  const i = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 : (current + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
  tabs[i].focus(); selectView(tabs[i].dataset.view);
});
window.addEventListener('hashchange', () => selectView(location.hash.slice(1), false));
$('#monitor-period').addEventListener('click', e => {
  const button = e.target.closest('[data-period]');
  if (!button) return;
  period = Number(button.dataset.period);
  $$('[data-period]').forEach(b => b.setAttribute('aria-pressed', String(b === button)));
  loadMonitor();
});

/* Shared read-only metrics, disclosures and tables. API text is always escaped. */
const metric = (label, formatted, hint = '', tone = '') => `<div class="metric ${tone}"><dt>${esc(label)}</dt><dd>${formatted}</dd>${hint ? `<dd class="metric-hint">${esc(hint)}</dd>` : ''}</div>`;
const metrics = items => `<dl class="metric-grid">${items.join('')}</dl>`;
const section = (id, title, body, note = '') => `<details class="panel section-details" id="${id}" open><summary><span>${esc(title)}</span>${note ? `<span class="summary-meta">${esc(note)}</span>` : ''}</summary>${body}</details>`;
function bars(values, labels, unit, title) {
  if (!values?.length) return '<p class="empty-state">Даних для розподілу ще немає.</p>';
  const max = Math.max(1, ...values.filter(present));
  return `<figure class="bar-chart"><figcaption>${esc(title)}</figcaption><div class="bar-columns" data-chart-title="${esc(title)}" data-chart-unit="${esc(unit)}">${values.map((v,i) => `<div class="bar-column" data-chart-value="${present(v) ? Number(v) : ''}" data-chart-label="${esc(labels[i])}"><div class="bar-track"><i style="height:${present(v) ? Math.max(2, Number(v) / max * 100) : 0}%"></i></div><span>${esc(labels[i])}</span></div>`).join('')}</div><details class="chart-data"><summary>Значення розподілу</summary><dl>${values.map((v,i) => `<div><dt>${esc(labels[i])}</dt><dd>${value(v,unit,1)}</dd></div>`).join('')}</dl></details></figure>`;
}
function preserveDetails(root, html) {
  const closed = new Set([...root.querySelectorAll('details[id]:not([open])')].map(d => d.id));
  root.innerHTML = html;
  root.querySelectorAll('details[id]').forEach(d => { if (closed.has(d.id)) d.open = false; });
  focusScrollers(root);
}
function focusScrollers(root = document) {
  root.querySelectorAll('.table-scroll,.bridge-log').forEach(el => {
    el.tabIndex = 0;
    el.setAttribute('role','region');
    el.setAttribute('aria-label',el.querySelector('caption')?.textContent || 'Журнал мосту');
  });
}

/* Every panel and value from the classic monitoring view, plus unused API facts. */
async function loadMonitor() {
  const seq = ++monitorSeq, requested = period;
  $('#analytics').setAttribute('aria-busy', 'true');
  message('#monitor-message', 'Оновлюємо аналітику…');
  try {
    const d = await getJSON(`/api/analytics?minutes=${requested}`);
    if (seq !== monitorSeq) return;
    if (d.empty) {
      $('#analytics').innerHTML = '<p class="empty-state">За цей період даних ще немає. Виберіть інший період.</p>';
      message('#monitor-message'); return;
    }
    const a = d.autonomy || {}, e = d.efficiency || {}, h = d.health || {}, g = d.grid || {}, l = d.load || {}, w = d.energy_wh || {}, lw = a.life_wh || {};
    let html = section('ana-autonomy', 'Автономія', metrics([
      metric('Заряд за кулонометром', value(a.soc, '%'), a.calibrated ? 'Відкалібровано в точці повного заряду.' : 'Ще не відкалібровано: уточниться після повного заряду.', 'accent'),
      metric('Заряд за інвертором', value(a.soc_inverter, '%'), 'Оцінка за напругою; для LiFePO4 неточна.'),
      metric('Запас до відсічки', energy(a.reserve_wh), `Поріг ${number(a.cutoff_soc)} %`),
      metric('Зараз бере з АКБ', value(a.draw_now_w, 'Вт')),
      metric('За поточним навантаженням', duration(a.h_now)),
      metric('За середнім за 15 хв', duration(a.h_15m)),
      metric('За середнім за 60 хв', duration(a.h_60m)),
      metric('Глибина розряду', value(h.dod_pct, '%', 1), `Від повного заряду: ${number(a.ah_since_full,1)} А·год`)
    ]) + `<div class="table-scroll"><table class="data-table"><caption>На скільки вистачить батареї</caption><thead><tr><th>Навантаження</th><th>Із батареї</th><th>Час роботи</th></tr></thead><tbody>${(a.scenarios || []).map(s => `<tr><td>${value(s.load_w,'Вт')}</td><td>${value(s.battery_w,'Вт')}</td><td>${duration(s.hours)}</td></tr>`).join('') || '<tr><td colspan="3">Сценарії ще не розраховано.</td></tr>'}</tbody></table></div>`, a.calibrated ? 'Кулонометр' : 'Без калібрування');
    html += section('ana-energy', 'Енергія за період', metrics([
      metric('Спожив будинок', energy(w.load), '', 'accent'), metric('Взято з АКБ', energy(w.dis)),
      metric('Віддано в АКБ', energy(w.chg)), metric('З мережі', energy(w.grid)), metric('Від СЕС', energy(w.pv)),
      metric('ККД інвертора', value(e.inverter_pct,'%',1), 'За навантаження понад 50 Вт.'),
      metric('Власне споживання', value(e.idle_w,'Вт',1), `${number(e.idle_wh_day)} Вт·год на добу · ${number(e.idle_samples)} зразків`),
      metric('Накладні витрати', value(e.overhead_pct,'%',1), 'Частка енергії АКБ, що не дійшла до навантаження.'),
      metric('Ефективність циклу', value(e.roundtrip_pct,'%',1), 'Розряд / заряд. Потрібен повний цикл.')
    ]));
    html += section('ana-lifetime', 'Лічильники за весь час', metrics([
      ...[['Навантаження','load'],['Розряд АКБ','dis'],['Заряд АКБ','chg'],['З мережі','grid'],['Від СЕС','pv'],['Власні потреби','idle']].map(([label,k]) => metric(label,energy(lw[k]))),
      metric('Еквівалентні цикли',value(a.cycles,'',2),`Ємність ${number(d.capacity_ah)} А·год`)
    ]));
    html += section('ana-health', 'Здоров’я батареї', metrics([
      metric('Внутрішній опір',value(h.resistance_mohm,'мΩ',1),`${number(h.resistance_samples)} стрибків навантаження; оцінка, а не вимір BMS.`),
      metric('Просідання напруги',value(h.sag_v,'В',2),'Між навантаженням менш як 2 А і понад 8 А.'),
      metric('Напруга спокою',value(h.ocv_v,'В',2),present(h.ocv_v) ? '' : 'Батарея не в спокої через споживання інвертора.'),
      metric('Макс. C-rate розряду',value(h.c_rate_max,'C',2)), metric('Макс. C-rate заряду',value(h.charge_c_max,'C',2)),
      metric('Виміряна ємність',value(h.measured_ah,'А·год',1),'Потрібен повний цикл заряд → розряд → заряд.')
    ]));
    html += section('ana-grid', 'Мережа', metrics([
      metric('Доступність',value(g.availability_pct,'%',1),'', 'accent'), metric('Стан зараз',g.present == null ? '—' : g.present ? 'Є світло' : 'Немає світла'),
      metric('Відключень',value(g.outages)), metric('Середнє відключення',duration(g.mean_outage_h)),
      metric('Найдовше відключення',duration(g.max_outage_h)), metric('Поточне відключення',duration(g.ongoing_outage_h))
    ]) + bars(g.by_hour,Array.from({length:24},(_,i) => String(i).padStart(2,'0')), '%','Доступність мережі за годинами'));
    html += section('ana-load', 'Навантаження', metrics([
      metric('Середнє',value(l.mean,'Вт'),'', 'accent'), metric('Пік',value(l.max,'Вт')),
      metric('Робочий максимум (P95)',value(l.p95,'Вт')), metric('Базове (P5)',value(l.base,'Вт')),
      metric('Коефіцієнт потужності',value(l.pf,'',2),'Активна / повна потужність.'),
      metric('Запас до номіналу',value(l.headroom_w,'Вт'),`Номінал ${number(d.rated_w)} Вт`),
      metric('Час понад 80% номіналу',duration(l.over80_h))
    ]) + bars((l.hist || []).map(x => x.n),(l.hist || []).map(x => `${x.from}–${x.to ?? '…'} Вт`),'зразків','Розподіл навантаження'));
    if (d.faults) {
      const f = d.faults, modes = {0:'Очікування',1:'Ініціалізація',2:'Від мережі',3:'Автономний',4:'Байпас',5:'Заряд',6:'Аварія',nodata:'Немає даних'};
      html += section('ana-faults','Стани та попередження',metrics([
        metric('Час аварійного стану',duration(f.fault_h)),metric('Змін попереджень',value(f.warn_flips)),
        metric('Слово попереджень hi',esc(hex(f.warn_hi))),metric('Слово попереджень lo',esc(hex(f.warn_lo))),
        ...Object.entries(f.mode_share || {}).map(([k,v]) => metric(`Частка: ${modes[k] || k}`,value(v,'%',1)))
      ]));
    }
    if (d.money) html += section('ana-money','Оцінка вартості',metrics([
      metric('Енергія з мережі',value(d.money.grid_uah,'грн',2)),metric('Уникнені витрати',value(d.money.avoided_uah,'грн',2)),
      metric('Власні потреби за добу',value(d.money.idle_uah_day,'грн',2))
    ]) + '<p class="fine-print">Розрахунок за тарифом, налаштованим у мосту. Це оцінка.</p>');
    preserveDetails($('#analytics'),html);
    $$('#analytics .bar-columns').forEach(el => {
      const columns = [...el.children];
      AnenjiCharts.bind(el,{title:el.dataset.chartTitle,items:columns.map((c,i) => ({x:(i+.5)/columns.length,
        heading:c.dataset.chartLabel,label:el.dataset.chartTitle,value:c.dataset.chartValue === '' ? 'Немає даних' : `${number(c.dataset.chartValue,1)} ${el.dataset.chartUnit}`,
        note:`За вибраний період: ${requested === 60 ? '1 година' : requested === 1440 ? '24 години' : requested === 10080 ? '7 діб' : '30 діб'}`
      }))});
    });
    message('#monitor-message',`Період: ${requested === 60 ? '1 година' : requested === 1440 ? '24 години' : requested === 10080 ? '7 діб' : '30 діб'}. Оновлено о ${new Date().toLocaleTimeString('uk-UA',{timeZone:TZ})}.`);
  } catch(e) {
    if (seq !== monitorSeq) return;
    message('#monitor-message',`Аналітика недоступна: ${e.message}. Спробуйте вибрати період ще раз.`,true);
    if (!$('#analytics details')) $('#analytics').innerHTML = '<p class="empty-state">Не вдалося завантажити аналітику.</p>';
  } finally { if (seq === monitorSeq) $('#analytics').removeAttribute('aria-busy'); }
}

/* Drafts survive refreshes; a GET never submits a form or changes the device. */
function draft(key, fallback) { return drafts.has(key) ? drafts.get(key) : fallback ?? ''; }
function input(key, label, initial, min, max, step, unit = '') {
  return `<label class="edit-field"><span>${esc(label)}${unit ? `, ${esc(unit)}` : ''}</span><input data-draft="${esc(key)}" type="number" value="${esc(draft(key,initial))}"${min == null ? '' : ` min="${min}"`}${max == null ? '' : ` max="${max}"`} step="${step}" required${saving ? ' disabled' : ''}></label>`;
}
function feedback(key) {
  const result = results.get(key);
  return `<p class="save-result${result?.error ? ' is-error' : ''}" data-result="${esc(key)}" role="status">${esc(result?.text || '')}</p>`;
}
function renderConfig() {
  if (!config || $('#write-dialog').open || $('#bridge-config').contains(document.activeElement)) return;
  const c = config, limits = c.limits || {}, cl = c.charge_limit || {}, clLimits = c.charge_limit_limits || {};
  $('#bridge-config').innerHTML = `<section class="panel"><div class="panel-heading"><h2>Опитування</h2></div><p class="fine-print">Швидке: потужності, напруги та стан. Повільне: уставки й інформація про пристрій.</p><form data-config-form="poll" class="config-editor">${
    input('poll-fast','Швидке опитування',c.poll?.fast,...(limits.fast || [2,600]),1,'с') +
    input('poll-slow','Повільне опитування',c.poll?.slow,...(limits.slow || [30,86400]),1,'с')}
    <button class="action-button" type="submit"${saving ? ' disabled' : ''}>Зберегти опитування</button>${feedback('poll')}</form><p class="fine-print">Історія зберігається ${number(c.retention_days)} діб.</p></section>
    <section class="panel"><div class="panel-heading"><h2>Запобіжник заряду</h2></div><p class="fine-print">Обмежує струм у регістрі 333 після глибокого розряду для роботи від генератора. Нові параметри діють із наступного спрацювання.</p><form data-config-form="charge" class="config-editor">
    <label class="edit-field"><span>Обмеження струму від мережі</span><select data-draft="cl-enabled"${saving ? ' disabled' : ''}><option value="1"${String(draft('cl-enabled',cl.enabled)) === '1' ? ' selected' : ''}>Увімкнено</option><option value="0"${String(draft('cl-enabled',cl.enabled)) === '0' ? ' selected' : ''}>Вимкнено</option></select></label>${
    input('cl-soc','Поріг заряду АКБ',cl.soc,...(clLimits.soc || [5,95]),1,'%') +
    input('cl-amps','Струм під час обмеження',cl.amps,...(clLimits.amps || [1,50]),.1,'А')}
    <button class="action-button" type="submit"${saving ? ' disabled' : ''}>Зберегти запобіжник</button>${feedback('charge')}</form></section>`;
}
async function loadConfig() {
  const seq = ++configSeq;
  try {
    const c = await getJSON('/api/config');
    if (seq !== configSeq) return;
    config = c; renderConfig();
  } catch(e) {
    if (seq === configSeq) $('#bridge-config').innerHTML = `<p class="empty-state is-error">Конфігурація недоступна: ${esc(e.message)}. Перейдіть до розділу ще раз для повтору.</p>`;
  }
}
function settingValue(s) {
  if (s.raw == null) return '—';
  if (s.options && Object.hasOwn(s.options,String(s.raw))) return esc(s.options[s.raw]);
  return value(s.value,s.unit || '', s.scale === 1 ? 0 : s.scale === 0.01 ? 2 : 1);
}
function settingEditor(s) {
  const key = 'reg-' + s.reg, disabled = saving || (!s.confirmed && !allowUnknown);
  const raw = String(draft(key,s.options ? s.raw : s.value));
  const control = s.options
    ? `<label class="edit-field"><span>Нове значення</span><select data-draft="${key}" aria-label="${esc(s.label)}" required${disabled ? ' disabled' : ''}>${!Object.hasOwn(s.options,raw) ? `<option value="${esc(raw)}" selected>${s.raw == null ? 'Виберіть значення' : 'Поточне: ' + esc(raw)}</option>` : ''}${Object.entries(s.options).map(([v,label]) => `<option value="${esc(v)}"${v === raw ? ' selected' : ''}>${esc(label)}</option>`).join('')}</select></label>`
    : input(key,'Нове значення',s.value,s.min == null ? null : s.min*s.scale,s.max == null ? null : s.max*s.scale,s.scale,s.unit).replace('<input ',`<input aria-label="${esc(s.label)}"${disabled && !saving ? ' disabled' : ''} `);
  return `<form class="setting-editor" data-setting-form="${s.reg}">${control}<button class="action-button" type="submit"${disabled ? ' disabled' : ''}>Зберегти</button>${feedback(key)}</form>`;
}
function renderSettings() {
  if ($('#write-dialog').open) return;
  const settings = latest?.settings || [];
  const items = settings.filter(s => `${s.reg} ${s.label} ${s.group} ${s.hint}`.toLocaleLowerCase('uk').includes(settingsQuery));
  $('#settings-count').textContent = `${items.length} / ${settings.length}`;
  message('#settings-freshness',cacheNote(),!isCurrent());
  if (!settings.length) { $('#settings-groups').innerHTML = '<p class="empty-state">Дані уставок ще не отримано.</p>'; return; }
  const groups = [...new Set(items.map(s => s.group))].sort((a,b) => {
    const ai = ORDER.indexOf(a), bi = ORDER.indexOf(b);
    return (ai < 0 ? 999 : ai) - (bi < 0 ? 999 : bi) || a.localeCompare(b,'uk');
  });
  const html = groups.map(name => {
    const list = items.filter(s => s.group === name).sort((a,b) => (a.order ?? 999) - (b.order ?? 999) || a.reg - b.reg);
    return section('settings-' + ORDER.indexOf(name) + '-' + list[0].reg,name,
      (name === 'Не ідентифіковані' ? '<p class="section-note">Назви та безпечні межі не підтверджено. Для редагування потрібен окремий дозвіл вище.</p>' : '') +
      list.map(s => `<article class="setting-row" data-setting-reg="${s.reg}"><div class="setting-label"><h3>${esc(s.label)}</h3><span class="register-label">Рег. ${s.reg}${s.confirmed ? '' : ' · не підтверджено'}</span>${s.hint ? `<p>${esc(s.hint)}</p>` : ''}${s.options ? `<details class="setting-options"><summary>Можливі значення</summary><dl>${Object.entries(s.options).map(([v,label]) => `<div><dt>${esc(v)}</dt><dd>${esc(label)}</dd></div>`).join('')}</dl></details>` : ''}</div><div class="setting-reading"><strong>${settingValue(s)}</strong><span>raw ${s.raw == null ? '—' : esc(s.raw)} · ${hex(s.raw)}</span>${s.min != null && s.max != null ? `<small>Межі: ${value(s.min * s.scale,s.unit,s.scale === 1 ? 0 : 2)}–${value(s.max * s.scale,s.unit,s.scale === 1 ? 0 : 2)}</small>` : ''}${settingEditor(s)}</div></article>`).join(''),`${list.length} параметрів`);
  }).join('') || '<p class="empty-state">Нічого не знайдено. Спробуйте назву або номер регістра.</p>';
  // Do not rebuild a focused disclosure while someone reads its options.
  if (!$('#settings-groups').contains(document.activeElement)) preserveDetails($('#settings-groups'),html);
}
$('#settings-search').addEventListener('input',e => { settingsQuery = e.target.value.trim().toLocaleLowerCase('uk'); renderSettings(); });

/* Only these submitted/confirmed operations can issue POST. No automatic retries. */
let resolveConfirmation = null, confirmationTrigger = null;
const writeDialog = $('#write-dialog');
function confirmWrite(title, text) {
  if (writeDialog.open || saving) return Promise.resolve(false);
  $('#write-title').textContent = title; $('#write-summary').textContent = text;
  confirmationTrigger = document.activeElement;
  return new Promise(resolve => { resolveConfirmation = resolve; writeDialog.showModal(); $('#write-cancel').focus(); });
}
function closeConfirmation(accepted) {
  const resolve = resolveConfirmation; resolveConfirmation = null;
  writeDialog.close();
  if (confirmationTrigger?.isConnected) confirmationTrigger.focus();
  resolve?.(accepted);
}
$('#write-cancel').addEventListener('click',() => closeConfirmation(false));
$('#write-confirm').addEventListener('click',() => closeConfirmation(true));
writeDialog.addEventListener('cancel',e => { e.preventDefault(); closeConfirmation(false); });
writeDialog.addEventListener('click',e => {
  if (e.target !== writeDialog) return;
  const r = writeDialog.getBoundingClientRect();
  if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) closeConfirmation(false);
});
function showResult(key, text, error = false) {
  results.set(key,{text,error});
  const el = $(`[data-result="${CSS.escape(key)}"]`);
  if (el) { el.textContent = text; el.classList.toggle('is-error',error); }
}
async function postJSON(url, payload) {
  if (!['/api/write','/api/config'].includes(url)) throw new Error('Невідома операція');
  const response = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),signal:AbortSignal.timeout(60000)});
  const result = await response.json();
  if (!response.ok || result.error) throw new Error(result.error || `HTTP ${response.status}`);
  return result;
}
function setSaving(active) {
  saving = active;
  $$('#view-settings form input,#view-settings form select,#view-settings form button').forEach(el => {
    if (active) el.disabled = true;
  });
  $('#view-settings').setAttribute('aria-busy',String(active));
}
async function refreshAfterWrite() {
  try {
    const snapshot = await getJSON('/api/latest');
    document.dispatchEvent(new CustomEvent('anenji:latest',{detail:{latest:snapshot,live:!!snapshot.meta.last_poll && snapshot.now-snapshot.meta.last_poll<=90,failed:false}}));
  } catch { /* The result/readback stays visible even if the next GET fails. */ }
  await loadWrites();
}
document.addEventListener('input',e => {
  const key = e.target.dataset.draft;
  if (key) drafts.set(key,e.target.value);
});
document.addEventListener('change',e => {
  const key = e.target.dataset.draft;
  if (key) drafts.set(key,e.target.value);
});
$('#allow-unknown').addEventListener('change',e => { allowUnknown = e.target.checked; renderSettings(); });
$('#settings-groups').addEventListener('submit',async e => {
  const form = e.target.closest('[data-setting-form]');
  if (!form) return;
  e.preventDefault();
  if (saving || !form.reportValidity()) return;
  const reg = Number(form.dataset.settingForm), s = latest?.settings?.find(x => x.reg === reg), key = 'reg-' + reg;
  if (!s || (!s.confirmed && !allowUnknown)) return;
  const field = form.querySelector('[data-draft]'), entered = Number(field.value);
  const unrounded = s.options ? entered : entered / s.scale, raw = Math.round(unrounded);
  if (!field.value.trim() || !Number.isFinite(unrounded) || Math.abs(unrounded-raw) > .000001 || raw < 0 || raw > 65535 || (s.min != null && raw < s.min) || (s.max != null && raw > s.max) || (s.options && !Object.hasOwn(s.options,String(raw)))) {
    showResult(key,'Перевірте значення, крок і дозволені межі.',true); return;
  }
  const shown = s.options ? s.options[raw] : `${field.value} ${s.unit || ''}`;
  const old = s.options ? s.options[s.raw] ?? s.raw : `${s.value ?? '—'} ${s.unit || ''}`;
  const note = reg === 420 && raw === 0 ? '\nВихід інвертора знеструмиться. Заряд від мережі продовжиться.' : !s.confirmed ? '\nПризначення та безпечні межі цього регістра не підтверджені.' : '';
  if (!await confirmWrite('Записати в інвертор?',`${s.label}\n${old} → ${shown}\nРегістр ${reg}, raw ${raw}.${note}`)) return;
  document.activeElement?.blur(); setSaving(true); showResult(key,'Записуємо й перевіряємо читанням…');
  try {
    const result = await postJSON('/api/write',{reg,value:raw,force:!s.confirmed});
    const read = result.readback;
    const show = n => s.options ? s.options[n] ?? n : `${number(n == null ? null : n*s.scale,s.scale === 1 ? 0 : 2)} ${s.unit || ''}`;
    if (result.ok && read === raw) {
      drafts.delete(key);
      showResult(key,result.changed ? `Збережено: ${show(result.old)} → ${show(read)}. Перевірено читанням.` : `Без змін: уже ${show(read)}. Перевірено читанням.`);
    } else showResult(key,`Запис не підтверджено: ${result.result || 'інше значення'}. Прочитано ${show(read)}.`,true);
  } catch(error) { showResult(key,`Не вдалося підтвердити запис: ${error.message}. Перевірте поточне значення перед повтором.`,true); }
  finally { setSaving(false); await refreshAfterWrite(); renderSettings(); renderConfig(); }
});
$('#bridge-config').addEventListener('submit',async e => {
  const form = e.target.closest('[data-config-form]');
  if (!form) return;
  e.preventDefault();
  if (saving || !config || !form.reportValidity()) return;
  const kind = form.dataset.configForm, read = key => Number(form.querySelector(`[data-draft="${key}"]`).value);
  const payload = kind === 'poll' ? {fast:read('poll-fast'),slow:read('poll-slow')} : {charge_limit:{enabled:read('cl-enabled'),soc:read('cl-soc'),amps:read('cl-amps')}};
  const text = kind === 'poll' ? `Швидке опитування: ${config.poll.fast} → ${payload.fast} с.\nПовільне: ${config.poll.slow} → ${payload.slow} с.` : `Обмеження: ${payload.charge_limit.enabled ? 'увімкнено' : 'вимкнено'}.\nПоріг АКБ: ${config.charge_limit.soc} → ${payload.charge_limit.soc} %.\nСтрум: ${config.charge_limit.amps} → ${payload.charge_limit.amps} А.\nНові параметри діють із наступного спрацювання запобіжника.`;
  if (!await confirmWrite(kind === 'poll' ? 'Зберегти опитування?' : 'Зберегти запобіжник?',text)) return;
  document.activeElement?.blur(); setSaving(true); showResult(kind,'Зберігаємо…');
  try {
    const result = await postJSON('/api/config',payload);
    const stored = await getJSON('/api/config'), wanted = payload.charge_limit || payload, actual = kind === 'poll' ? stored.poll : stored.charge_limit;
    if (!Object.entries(wanted).every(([k,v]) => Number(actual?.[k]) === v)) throw new Error('Зворотне читання конфігурації не збігається');
    config = stored;
    for (const key of kind === 'poll' ? ['poll-fast','poll-slow'] : ['cl-enabled','cl-soc','cl-amps']) drafts.delete(key);
    showResult(kind,`${Object.keys(result.changed || {}).length ? 'Збережено' : 'Без змін'}. Перевірено читанням.`);
  } catch(error) { showResult(kind,`Не вдалося підтвердити збереження: ${error.message}. Перевірте поточні параметри перед повтором.`,true); }
  finally { setSaving(false); renderConfig(); renderSettings(); }
});

async function loadWrites() {
  const seq = ++writesSeq;
  try {
    const d = await getJSON('/api/writes');
    if (seq !== writesSeq) return;
    const writes = d.writes || [], names = new Map((latest?.settings || []).map(s => [s.reg,s.label]));
    $('#writes-count').textContent = `${writes.length} записів`;
    $('#writes-table tbody').innerHTML = writes.map(w => `<tr><td>${esc(dateTime(w.ts))}</td><td>${esc(w.reg)}</td><td>${esc(names.get(w.reg) || 'Регістр ' + w.reg)}</td><td>${esc(w.old ?? '—')}</td><td>${esc(w.new ?? '—')}</td><td>${esc(w.result)}</td></tr>`).join('') || '<tr><td colspan="6" class="empty-state">Записів ще не було.</td></tr>';
    message('#writes-message');
  } catch(e) { if (seq === writesSeq) message('#writes-message',`Журнал недоступний: ${e.message}`,true); }
}

/* Registers retain every group including unknowns and raw values. */
function renderRegisters() {
  const registers = latest?.registers || [];
  const available = new Set(registers.map(r => r.group));
  const keys = ['all', ...new Set([...Object.keys(GROUPS).filter(k => k !== 'all' && available.has(k)),...available])];
  if (!keys.includes(group)) group = 'all';
  const filterHTML = keys.map(k => `<button type="button" data-register-group="${esc(k)}" aria-pressed="${k === group}">${esc(GROUPS[k] || k)}</button>`).join('');
  // Preserve the keyboard focus on periodic refresh.
  if ($('#register-groups').innerHTML !== filterHTML) $('#register-groups').innerHTML = filterHTML;
  const items = registers.filter(r => (group === 'all' || r.group === group) && `${r.reg} ${r.label}`.toLocaleLowerCase('uk').includes(registerQuery));
  $('#register-count').textContent = `${items.length} / ${registers.length}`;
  message('#register-freshness',cacheNote(),!isCurrent());
  $('#register-table tbody').innerHTML = items.map(r => `<tr data-register="${r.reg}"><td>${esc(r.reg)}</td><td>${esc(r.label)}</td><td>${esc(r.value ?? '—')}${r.value != null && r.unit ? ` <small>${esc(r.unit)}</small>` : ''}</td><td>${hex(r.raw)}</td></tr>`).join('') || `<tr><td colspan="4" class="empty-state">${registers.length ? 'За цим запитом регістрів немає.' : 'Очікуємо дані інвертора…'}</td></tr>`;
}
$('#register-search').addEventListener('input',e => { registerQuery = e.target.value.trim().toLocaleLowerCase('uk'); renderRegisters(); });
$('#register-groups').addEventListener('click',e => {
  const b = e.target.closest('[data-register-group]');
  if (b) { group = b.dataset.registerGroup; renderRegisters(); $(`[data-register-group="${CSS.escape(group)}"]`)?.focus(); }
});

function renderBridge() {
  const m = latest?.meta || {};
  $('#bridge-state').textContent = failed ? 'Міст недоступний' : m.peer ? 'Донгл підключений' : 'Донгл не підключений';
  $('#bridge-state').dataset.tone = failed || !m.peer ? 'warn' : 'live';
  $('#bridge-metrics').innerHTML = [
    metric('Донгл',esc(m.peer || 'Не підключений')),metric('Підключення з',esc(dateTime(m.connected_since))),
    metric('Останнє опитування',esc(dateTime(m.last_poll))),metric('Опитувань',value(m.poll_count)),metric('З помилкою',value(m.error_count))
  ].join('');
  const error = m.last_error;
  message('#bridge-last-error',failed ? 'Немає з’єднання з мостом. Нижче останній отриманий журнал.' : error ? `Остання помилка: ${typeof error === 'object' ? JSON.stringify(error) : error}` : '',!!error || failed);
  $('#bridge-log').textContent = (m.log || []).slice(-40).join('\n') || 'Журнал поки порожній.';
}
$('#scan-form').addEventListener('submit',async e => {
  e.preventDefault();
  const start = Number($('#scan-start').value), count = Number($('#scan-count').value);
  if (!Number.isInteger(start) || !Number.isInteger(count) || start < 0 || start > 65535 || count < 1 || count > 64 || start + count > 65536) {
    message('#scan-status','Адреса: 0–65535, кількість: 1–64. Блок має закінчуватися до 65536.',true); return;
  }
  $('#scan-submit').disabled = true; $('#scan-result').hidden = true;
  message('#scan-status',`Читаємо ${count} регістрів із адреси ${start}…`);
  try {
    const d = await getJSON(`/api/scan?start=${start}&count=${count}`);
    if (!Array.isArray(d.regs)) throw new Error('Міст не повернув регістри');
    $('#scan-body').innerHTML = d.regs.map((v,i) => `<tr><td>${esc(d.start + i)}</td><td>${esc(v)}</td><td>${hex(v)}</td><td>${esc(v > 32767 ? v - 65536 : v)}</td></tr>`).join('');
    $('#scan-result').hidden = false;
    message('#scan-status',`Прочитано ${d.regs.length} регістрів. ${new Date().toLocaleTimeString('uk-UA',{timeZone:TZ})}.`);
  } catch(e) { message('#scan-status',`Не вдалося прочитати: ${e.message}`,true); }
  finally { $('#scan-submit').disabled = false; }
});

/* Warnings and charging safeguard from the original status page. */
function renderNotices() {
  const s = latest?.summary || {}, items = [];
  const cached = isCurrent() ? '' : '<span class="notice-context">Останній збережений стан</span>';
  if (s.fault) items.push(`<div class="system-notice is-error">${cached}<strong>Аварія інвертора</strong><span>Код 0x${Number(s.fault).toString(16)}</span></div>`);
  const cl = s.charge_limit;
  if (cl) {
    const text = cl.pending ? `Запобіжник ще не зміг обмежити струм після падіння заряду нижче ${number(cl.soc)} %. Зараз ${number(cl.amps,1)} А.`
      : cl.manual ? `Струм змінено вручну: ${number(cl.amps,1)} А. Після повного заряду запобіжник зніметься без зміни струму.`
      : `Струм від мережі обмежений до ${number(cl.amps,1)} А замість ${number(cl.restore,1)} А після падіння заряду нижче ${number(cl.soc)} %. Обмеження зніметься після повного заряду.`;
    items.push(`<div class="system-notice ${cl.pending ? 'is-error' : ''}">${cached}<strong>Запобіжник заряду · рег. 333</strong><span>${esc(text)}</span></div>`);
  }
  (s.warning_bits || []).filter(b => !b.silent).forEach(b => items.push(`<div class="system-notice ${b.info ? 'is-info' : ''}">${cached}<strong>${esc(b.name || 'Невідоме попередження')}</strong><span>Біт ${esc(b.bit)}${b.name ? '' : ': призначення не встановлено'}</span></div>`));
  $('#system-notices').innerHTML = items.join('');
}

/* Three additional charts use the same one-hour window as the original. */
function spark(points, scale, title, unit, note = '', inspectors = []) {
  const pts = (points || []).filter(p => present(p[0]) && present(p[1])).map(([t,v]) => [t,v * scale]);
  const values = pts.map(p => p[1]), max = Math.max(0,...values), min = Math.min(0,...values);
  const pad = Math.max((max-min)*.15,Math.abs(max)*.02,1), lo = min-pad, span = max+pad-lo;
  const t1 = Date.now()/1000, t0 = t1-3600;
  let path = '';
  pts.forEach(([t,v],i) => { path += `${i && t-pts[i-1][0] <= 180 ? 'L' : 'M'}${((t-t0)/3600*600).toFixed(2)},${(108-(v-lo)/span*96).toFixed(2)} `; });
  const latestPoint = pts.at(-1), recent = latestPoint && t1-latestPoint[0] <= 90;
  if (pts.length > 1) inspectors.push({title,start:t0,end:t1,maxDistance:90/3600,items:pts.map(([t,v]) => ({x:(t-t0)/3600,
    y:(108-(v-lo)/span*96)/120,heading:AnenjiCharts.date(t),label:title,value:`${number(v,scale===.1?1:0)} ${unit}`,note
  }))});
  return `<article class="panel small-chart"><div class="panel-heading"><h3>${esc(title)}</h3><span class="chart-unit">${esc(unit)}</span></div><p class="chart-reading">${value(latestPoint?.[1],unit,scale === .1 ? 1 : 0)} <span>${latestPoint ? recent ? 'останнє значення' : 'останнє збережене' : 'немає даних'}</span></p>${pts.length > 1 ? `<svg viewBox="0 0 600 120" preserveAspectRatio="none" role="img" aria-label="${esc(title)}: мінімум ${number(Math.min(...values),1)}, максимум ${number(max,1)} ${esc(unit)}"><path class="spark-grid" d="M0 15H600M0 60H600M0 105H600"/><path class="spark-line" d="${path}"/></svg><div class="small-chart-axis"><span>−60 хв</span><span>Зараз</span></div>` : '<p class="empty-state">Недостатньо даних для графіка.</p>'}${note ? `<p class="fine-print">${esc(note)}</p>` : ''}</article>`;
}
async function loadExtraCharts() {
  const seq = ++chartSeq;
  try {
    const d = await getJSON('/api/history?minutes=60&regs=215,229,223');
    if (seq !== chartSeq) return;
    const s = d.series || {};
    const inspectors = [];
    $('#extra-charts').innerHTML = spark(s['215'],.1,'Напруга батареї','В','',inspectors) + spark(s['229'],1,'SOC інвертора','%','Оцінка інвертора за напругою. Кулонометр показано окремо.',inspectors) + spark(s['223'],1,'Сонячна генерація','Вт','Регістр 223: призначення ще не доведено.',inspectors);
    $$('#extra-charts svg').forEach((el,i) => AnenjiCharts.bind(el,inspectors[i]));
  } catch(e) { if (seq === chartSeq) $('#extra-charts').innerHTML = `<p class="empty-state is-error">Історія недоступна: ${esc(e.message)}</p>`; }
}

document.addEventListener('anenji:latest',e => {
  ({latest,live,failed} = e.detail); lastReceived = Date.now()/1000;
  if (latest) {
    $('#device-serial').textContent = `Серійний номер: ${latest.summary?.serial || '—'}`;
    $('#device-firmware').textContent = `Прошивка: ${latest.summary?.firmware || '—'}`;
  }
  renderNotices();
  if (view === 'settings') renderSettings();
  if (view === 'other') { renderRegisters(); renderBridge(); }
});
const visible = () => document.visibilityState === 'visible';
setInterval(() => { if (visible() && view === 'monitor') loadMonitor(); },30000);
setInterval(() => {
  if (!visible()) return;
  if (view === 'settings') { loadConfig(); loadWrites(); }
  if (view === 'home') loadExtraCharts();
},60000);
document.addEventListener('visibilitychange',() => {
  if (!visible()) return;
  if (view === 'monitor') loadMonitor();
  if (view === 'settings') { loadConfig(); loadWrites(); }
  if (view === 'home') loadExtraCharts();
});
selectView(location.hash.slice(1),false);
focusScrollers();
loadExtraCharts();
})();
