'use strict';
/* Anenji, «Дім»: живі дані з мосту. Лише читає /api/latest, /api/outages, /api/history. */
(() => {
const TZ = 'Europe/Kyiv';
const FRESH_S = 90;          // older than this the dongle is treated as not connected
const THRESH_W = 15;         // below this a flow is "no flow" (the inverter's own draw is ~37 W)
const KIND = {gpv: 'за графіком ГПВ', planned: 'планові роботи', emergency: 'аварійне відключення'};

const ICON = {
  grid: '<path d="m8 3-4 18m12-18 4 18M7 7h10M6 12h12M4 18h16M9 3h6M8 7l8 5-10 6m10-11-8 5 10 6"/>',
  solar: '<path d="m5 10-2 10h18l-2-10ZM8 10 7 20m9-10 1 10M4 15h16M12 2v3M5 4l2 2m12-2-2 2M9 7a4 4 0 0 1 6 0"/>',
  battery: '<rect x="3" y="6" width="17" height="12" rx="3"/><path d="M22 10v4M7 10v4m4-4v4m4-4v4"/>',
  home: '<path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/>',
  chevron: '<path d="m9 5 7 7-7 7"/>'
};
const icon = (n, c = '') => `<svg class="icon ${c}" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${ICON[n]}</svg>`;
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

const NODES = {
  grid: {name: 'Мережа', unit: 'W', icon: 'grid', note: 'Вхід AC'},
  solar: {name: 'СЕС', unit: 'W', icon: 'solar', note: 'Сонячна генерація'},
  battery: {name: 'АКБ', unit: '%', icon: 'battery', note: 'Заряд батареї'},
  load: {name: 'Навантаження', unit: 'W', icon: 'home', note: 'Споживання будинку'}
};
const TELEMETRY = [['Вихід AC', 'outputV', 'V'], ['Мережа', 'gridV', 'V'], ['Батарея', 'batteryV', 'V'], ['Струм АКБ', 'batteryA', 'A'],
  ['Частота', 'frequency', 'Hz'], ['Повна потужність', 'apparent', 'VA'], ['Навантаження', 'loadPercent', '%'], ['Температура', 'temperature', '°C']];

$('#nodes').innerHTML = Object.entries(NODES).map(([k, n]) =>
  `<button type="button" class="source source-${k}" data-node="${k}" aria-label="${n.name}: відкрити параметри"><span class="source-symbol">${icon(n.icon)}</span><span class="source-copy"><span class="source-title">${n.name}</span><span class="measurement"><b data-v="${k}">—</b><span class="unit">${n.unit}</span></span><span class="source-note">${n.note}</span></span>${icon('chevron', 'source-arrow')}</button>`).join('');
$('#telemetry-grid').innerHTML = TELEMETRY.map(([label, key, unit]) =>
  `<div class="telemetry-item ${key === 'gridV' ? 'voltage-metric' : ''}"><span>${label}</span><span class="measurement"><b data-v="${key}">—</b><span class="unit">${unit}</span></span></div>`).join('');

/* ---------- formatting ---------- */
const num = (v, d = 0) => {
  if (v == null || Number.isNaN(Number(v))) return '—';
  const f = 10 ** d, r = Math.round(Number(v) * f) / f;
  return (Object.is(r, -0) ? 0 : r).toFixed(d);
};
const dur = sec => {
  const m = Math.max(0, Math.round(sec / 60)), h = Math.floor(m / 60), r = m % 60;
  if (h >= 24) return `${Math.floor(h / 24)} д${h % 24 ? ` ${h % 24} год` : ''}`;
  return h ? `${h} год${r ? ` ${r} хв` : ''}` : `${r} хв`;
};
const ago = sec => sec < 60 ? `${Math.max(0, Math.round(sec))} с` : `${Math.round(sec / 60)} хв`;
const hhmm = ts => new Date(ts * 1000).toLocaleTimeString('uk-UA', {hour: '2-digit', minute: '2-digit', timeZone: TZ});
const dayLabel = ts => new Date(ts * 1000).toLocaleDateString('uk-UA', {day: 'numeric', month: 'long', timeZone: TZ});

/* ---------- state ---------- */
let latest = null, outages = null, hist = null, skew = 0, fails = 0, range = 60, dayIdx = 0;
let selectedNode = null, lastTrigger = null, schBusy = false, schFeedback = '';
const nowSec = () => (Date.now() + skew) / 1000;

function derive() {
  if (!latest || fails >= 2) return {live: false, bridge: fails >= 2};
  const {summary: s, meta: m, now} = latest;
  const age = m.last_poll ? now - m.last_poll : null;
  if (age === null || age > FRESH_S) return {live: false, lastPoll: m.last_poll};
  // input voltage first: the warning word can lag while the mode is already off-grid
  const gridOn = s.grid_v != null ? s.grid_v >= 100 : !(s.warning_bits || []).some(b => b.bit === 0);
  const pv = Math.max(s.pv_p || 0, 0), bp = s.batt_p || 0;
  const dir = bp > THRESH_W ? 'charge' : bp < -THRESH_W ? 'discharge' : 'idle';
  return {live: true, gridOn, mode: gridOn ? 'grid' : pv > THRESH_W ? 'solar' : 'battery', age,
    grid: gridOn ? Math.max(s.grid_p || 0, 0) : 0, solar: pv, load: Math.max(s.out_p || 0, 0),
    batteryPower: dir === 'idle' ? 0 : Math.abs(bp), dir, s};
}
const STATUS = {grid: 'Від мережі', battery: 'Від батареї', solar: 'Від СЕС'};
const batt = () => outages && outages.battery || null;   // coulomb SOC + runtime from the bridge

/* ---------- schedule logic ---------- */
function schedule(now) {
  const O = outages;
  if (!O || !O.present || O.error || !O.days || !O.days.length) return null;
  const up = (O.items || []).filter(x => x.end > now);
  const run = x => { let last = x; for (const y of up) if (y.start <= last.end && y.end > last.end) last = y; return last; };
  return {O, up, cur: up.find(x => x.start <= now), next: up.find(x => x.start > now), run};
}
function when(Sx, ts, hm, date) {
  const i = Math.floor((ts - Sx.O.days[0].start) / 86400), t = hm === '24:00' ? '00:00' : hm;
  return `${i === 0 ? 'сьогодні' : i === 1 ? 'завтра' : date} о ${t}`;
}

/* ---------- render: state ---------- */
function render() {
  const st = derive(), now = nowSec(), Sx = schedule(now), B = batt();
  document.body.dataset.state = st.live ? st.mode : 'unknown';

  // heading
  // no link to the inverter is normal (it is switched off at night): say so plainly, the schedule below still works
  let title = st.bridge ? 'Міст недоступний.' : !latest ? 'Очікуємо на дані.' : 'Немає зв’язку з інвертором.';
  if (st.live) title = st.gridOn ? 'Вдома є світло.' : Sx && Sx.cur && Sx.run(Sx.cur) ? `Світла немає до ${Sx.run(Sx.cur).end_hm}.` : 'Світла немає.';
  $('#home-title').textContent = title;
  $('#status-text').textContent = st.live ? STATUS[st.mode] : 'Немає даних';
  $('[data-hub-status]').textContent = st.live ? STATUS[st.mode] : 'Немає даних';

  // freshness line
  const fresh = $('#fresh'), ft = $('#fresh-text');
  if (st.bridge) { fresh.dataset.fresh = 'off'; ft.textContent = 'Міст недоступний'; }
  else if (!latest) { fresh.dataset.fresh = 'off'; ft.textContent = 'Підключаємось…'; }
  else if (st.live) { fresh.dataset.fresh = 'live'; ft.textContent = `Живі дані · оновлено ${ago(st.age)} тому`; }
  else { fresh.dataset.fresh = 'stale'; ft.textContent = st.lastPoll ? `Інвертор не на зв’язку · останні дані о ${hhmm(st.lastPoll)}` : 'Інвертор не на зв’язку'; }

  // values
  const V = {grid: '—', solar: '—', battery: '—', load: '—', soc: '—', outputV: '—', gridV: '—', batteryV: '—', batteryA: '—', frequency: '—', apparent: '—', loadPercent: '—', temperature: '—'};
  let socText = '—';
  if (st.live) {
    const s = st.s, soc = B ? B.soc : s.soc;
    socText = num(soc);
    Object.assign(V, {grid: num(st.grid), solar: num(st.solar), battery: socText, load: num(st.load), soc: socText,
      outputV: num(s.out_v, 1), gridV: num(s.grid_v, 1), batteryV: num(s.batt_v, 1), batteryA: num(s.batt_i, 1),
      frequency: num(s.out_f, 2), apparent: num(s.out_va), loadPercent: num(s.load_pct), temperature: num(s.temps && s.temps[1])});
  }
  $$('[data-v]').forEach(el => { el.textContent = V[el.dataset.v]; });

  // node notes
  const note = (k, text, warn = false) => { const el = $(`[data-node="${k}"] .source-note`); if (el) { el.textContent = text; el.classList.toggle('is-warn', warn); } };
  const endTs = Sx && Sx.cur && !st.gridOn ? Sx.run(Sx.cur).end : null;
  if (!st.live) {
    ['grid', 'solar', 'battery'].forEach(k => note(k, 'Потік невідомий'));
    note('load', NODES.load.note);
  } else {
    note('grid', st.grid > THRESH_W ? 'До інвертора' : 'Немає потоку');
    note('solar', st.solar > THRESH_W ? 'До інвертора' : 'Немає потоку');
    note('load', NODES.load.note);
    if (st.dir === 'charge') note('battery', `Заряд ${num(st.batteryPower)} W`);
    else if (st.dir === 'discharge') note('battery', B ? `Вистачить ≈ ${dur(B.hours * 3600)}` : `Розряд ${num(st.batteryPower)} W`, !!(B && endTs && now + B.hours * 3600 < endTs));
    else note('battery', '0 W · очікування');
  }

  // battery panel
  const track = $('#battery-track'), bn = $('#battery-note'), br = $('#battery-runtime');
  const pct = st.live ? Math.max(0, Math.min(100, Number(socText))) : 0;
  track.firstElementChild.style.width = `${pct}%`;
  if (st.live) { track.setAttribute('aria-valuenow', socText); track.removeAttribute('aria-valuetext'); }
  else { track.removeAttribute('aria-valuenow'); track.setAttribute('aria-valuetext', 'Даних немає'); }
  bn.textContent = !st.live ? 'Стан невідомий' : st.dir === 'charge' ? `Заряджається ${num(st.batteryPower)} W` : st.dir === 'discharge' ? 'Живить будинок' : 'Готова до резерву';
  br.hidden = !(st.live && B);
  if (!br.hidden) br.textContent = `${st.dir === 'discharge' ? 'Вистачить' : 'Резерв'} ≈ ${dur(B.hours * 3600)} при ${B.load_w} W`;

  // grid voltage warning (nominal 230 V, tolerance 207–253 V)
  const gv = st.live ? st.s.grid_v : null, bad = gv != null && gv >= 100 && (gv < 207 || gv > 253);
  $('#voltage-note').hidden = !bad;
  $('.voltage-metric').classList.toggle('is-bad', bad);
  if (bad) $('#voltage-text').textContent = `Напруга мережі ${gv < 207 ? 'знижена' : 'підвищена'}: ${num(gv, 1)} V (норма 207–253 V).`;

  renderSchedule(st, Sx, now);
  $('#chart-now').textContent = st.live ? num(st.load) : '—';
  flows.update(st);
  if ($('#node-dialog').open && selectedNode) renderNode(selectedNode, st);
}

/* ---------- render: schedule ---------- */
function renderSchedule(st, Sx, now) {
  const O = outages, box = $('#sch-next-box'), strong = $('#sch-next'), sub = $('#sch-next-sub');
  const ruler = $('#ruler'), list = $('#sch-list');
  syncQueueControls(O);
  $$('.day-switch button').forEach(b => b.setAttribute('aria-pressed', String(Number(b.dataset.day) === dayIdx)));
  if (!Sx) {
    box.dataset.tone = 'idle';
    strong.textContent = !O ? (fails >= 2 ? 'Графік недоступний' : 'Графік завантажується…') : O.error ? 'Графік не читається' : 'Графік не підключено';
    $('#sch-msg').hidden = true;
    sub.textContent = !O ? '' : O.error ? O.error : O.refresh_enabled ? 'Оберіть чергу й натисніть «Оновити».' : 'Розклад ще не записано (data/outages.json).';
    sub.classList.remove('is-warn');
    $('#sch-sub').textContent = '—'; $('#sch-count').textContent = ''; $('#sch-hours').textContent = '';
    $('#sch-total').hidden = true; $('#sch-state').hidden = true; $('#ruler-labels').textContent = '';
    ruler.innerHTML = ''; AnenjiCharts.bind(ruler,{title:'Розклад відключень',items:[]}); list.innerHTML = '';
    const nt0 = $('#sch-note'); nt0.textContent = schFeedback; nt0.classList.toggle('is-warn', !!schFeedback);
    $('#sch-alt').textContent = '';
    $('#legend-plan').hidden = true;
    return;
  }
  const {up, cur, next, run} = Sx, gridOn = st.live ? st.gridOn : null;

  // headline: why is the light off and until when
  let tone, text, small = '';
  if (cur && gridOn !== true) {
    const last = run(cur); tone = 'off';
    text = `${gridOn === false ? 'Увімкнуть' : 'За графіком увімкнуть'} ${when(Sx, last.end, last.end_hm, last.date)}`;
    small = `через ${dur(last.end - now)} · ${KIND[cur.type]}`;
  } else if (cur) {
    tone = 'warn'; text = `За графіком до ${run(cur).end_hm}, але світло є`; small = 'Можуть вимкнути будь-якої миті';
  } else if (gridOn === false) {
    tone = 'off'; text = 'Світла немає поза графіком';
    small = next ? `Наступне за графіком: ${when(Sx, next.start, next.start_hm, next.date)}` : '';
  } else if (next) {
    tone = gridOn === null ? 'idle' : 'ok'; text = `Вимкнуть ${when(Sx, next.start, next.start_hm, next.date)}`;
    small = `через ${dur(next.start - now)} · до ${run(next).end_hm} · ${KIND[next.type]}`;
  } else { tone = gridOn === null ? 'idle' : 'ok'; text = O.items.some(x => x.start < now && x.end <= now && x.end > O.days[0].start) ? 'Відключення на сьогодні завершились' : 'Відключень за графіком немає'; }
  if (gridOn === null) small += `${small ? ' · ' : ''}інвертор не на зв’язку, стан мережі невідомий`;
  if (O.stale) small += `${small ? ' · ' : ''}графік не оновлювався з ${O.updated}`;
  // the operator's own emergency notice, verbatim from the schedule file; it outranks the timetable
  const msg = $('#sch-msg');
  msg.hidden = !O.message; msg.textContent = O.message || '';
  box.dataset.tone = tone; strong.textContent = text; sub.textContent = small; sub.classList.toggle('is-warn', !!O.stale);

  // selected day
  const d0 = O.days[0].start + dayIdx * 86400, d1 = d0 + 86400;
  // shortcut: a day is 86400 s, so the grid is an hour off on the two DST-change days of the year
  const spans = O.items.filter(x => x.start < d1 && x.end > d0);
  const state = $('#sch-state'); state.hidden = false;
  state.textContent = dayIdx ? 'План на завтра' : gridOn === null ? 'Фактичний стан мережі невідомий' : gridOn ? 'Зараз світло є' : 'Зараз світла немає';
  state.dataset.tone = dayIdx || gridOn === null ? 'idle' : gridOn ? 'ok' : 'off';
  if (dayIdx) {
    strong.textContent = spans.length ? `За графіком вимкнуть о ${spans[0].start < d0 ? '00:00' : spans[0].start_hm}` : 'Доба без відключень';
    sub.textContent = `План на ${dayLabel(d0)}${O.stale ? ` · графік не оновлювався з ${O.updated}` : ''}`;
    box.dataset.tone = 'idle';
  }
  const hourTime = h => `${String(h).padStart(2,'0')}:00`;
  ruler.innerHTML = Array.from({length: 24}, (_, h) => {
    const a = d0+h*3600, b = a+3600;
    const fills = spans.filter(x => x.start < b && x.end > a).map(x => `<span class="outage-fill ${x.type === 'planned' ? 'planned' : 'off'}" style="left:${(Math.max(x.start,a)-a)/36}%;width:${(Math.min(x.end,b)-Math.max(x.start,a))/36}%"></span>`).join('');
    return `<span class="hour" data-hour="${h}">${fills}</span>`;
  }).join('')+(!dayIdx ? `<span class="schedule-now" style="left:${Math.max(0,Math.min(100,(now-d0)/864))}%"><b>${hhmm(now)}</b></span>` : '');
  $('#ruler-labels').innerHTML = Array.from({length:24},(_,h)=>`<span>${String(h).padStart(2,'0')}</span>`).join('');
  // Union of intervals: overlapping notices must not double-count time without light.
  const merged = [];
  spans.map(x=>[Math.max(x.start,d0),Math.min(x.end,d1)]).sort((a,b)=>a[0]-b[0]).forEach(([a,b])=>{
    const last = merged.at(-1); if (last && a <= last[1]) last[1] = Math.max(last[1],b); else merged.push([a,b]);
  });
  const off = merged.reduce((t,[a,b])=>t+b-a,0);
  ruler.removeAttribute('aria-hidden');
  AnenjiCharts.bind(ruler,{title:'Розклад відключень',intervals:true,items:Array.from({length:24},(_,h) => {
    const a=d0+h*3600,b=a+3600, items=spans.filter(x=>x.start<b&&x.end>a);
    const full = items.find(x=>x.start<=a&&x.end>=b);
    const detail = items.length && !full ? items.map(x=>`${x.start<=a?hourTime(h):hhmm(x.start)}–${x.end>=b?hourTime(h+1):hhmm(x.end)}: ${KIND[x.type] || 'відключення'}`).join('; ') : '';
    return {x:(h+.5)/24,end:(h+1)/24,heading:`${dayLabel(a)}, ${hourTime(h)}–${hourTime(h+1)}`,label:'За розкладом',
      value:full ? KIND[full.type] || 'відключення' : items.length ? 'Часткове відключення' : 'Світло є',
      note:`${detail ? detail+'. ' : ''}Плановий стан; фактична наявність світла може відрізнятися.`};
  })});
  const n = spans.length;
  // with the selector shown the queue is already visible there
  $('#sch-sub').textContent = `${dayLabel(d0)}${O.queue && !O.refresh_enabled ? ` · черга ${O.queue}` : ''}`;
  $('#sch-total').hidden = false;
  $('#sch-count').textContent = n;
  $('#sch-count-label').textContent = `${n && n<5 ? 'відключення' : 'відключень'} ${dayIdx ? 'завтра' : 'за день'}`;
  $('#sch-hours').textContent = dur(off);
  $('#sch-on').textContent = dur(86400-off);
  $('#legend-plan').hidden = !O.items.some(x => x.type === 'planned');
  const fmtSpan = x => `${x.start < d0 ? '00:00' : x.start_hm}–${x.end > d1 ? '24:00' : x.end_hm}`;
  list.innerHTML = n ? spans.map(x => `<div class="${x.type === 'planned' ? 'planned ' : ''}${dayIdx === 0 && x.end <= now ? 'past ' : ''}${dayIdx === 0 && x.start <= now && now < x.end ? 'cur' : ''}"${x.note ? ` title="${esc(x.note)}"` : ''}><span>${fmtSpan(x)}</span><small>${dayIdx===0&&x.end<=now ? '✓ було' : dayIdx===0&&x.start<=now&&now<x.end ? 'Зараз' : dur(Math.min(x.end, d1) - Math.max(x.start, d0))}${x.type === 'gpv' ? '' : ' · ' + KIND[x.type]}</small></div>`).join('')
    : '<p class="today-empty">Відключень за графіком немає.</p>';
  $('#sch-alt').textContent = n ? `${dayIdx === 0 ? 'Сьогодні' : 'Завтра'} без світла: ${spans.map(fmtSpan).join(', ')}.` : 'Відключень немає.';
  const notes = [...new Set(O.items.filter(x => x.note).map(x => x.note))];
  const nt = $('#sch-note');
  nt.classList.toggle('is-warn', !!schFeedback || !!O.stale);
  nt.textContent = schFeedback || (O.stale ? `Графік не оновлювався з ${O.updated}.` : `Оновлено ${O.updated}.${notes.length === 1 ? ' ' + notes[0] : ''}`);
}

/* ---------- render: history chart ---------- */
function renderChart() {
  const paths = $('#chart-paths'), none = $('#no-history');
  const pts = hist && hist.range === range ? hist.pts : null;
  const t1 = nowSec(), t0 = t1 - range * 60;
  const dm = ts => new Date(ts * 1000).toLocaleDateString('uk-UA', {day: '2-digit', month: '2-digit', timeZone: TZ});
  const fmt = ts => dm(ts) === dm(t1) ? hhmm(ts) : `${dm(ts)} ${hhmm(ts)}`;
  $('#axis-a').textContent = fmt(t0); $('#axis-b').textContent = hhmm((t0 + t1) / 2); $('#axis-c').textContent = hhmm(t1);
  const size = range * 60 / 200, acc = new Map();
  for (const [t, v] of pts || []) {
    if (t < t0) continue;
    const k = Math.floor((t - t0) / size), a = acc.get(k) || [0, 0];
    a[0] += Math.max(v, 0); a[1]++; acc.set(k, a);
  }
  const series = [...acc.entries()].sort((a, b) => a[0] - b[0]).map(([k, [s, c]]) => [t0 + (k + .5) * size, s / c]);
  if (series.length < 2) { paths.innerHTML = ''; AnenjiCharts.bind($('#chart-svg'), {title:'Споживання будинку',items:[]}); none.hidden = false; $('#chart-max').textContent = 'поточне навантаження'; return; }
  none.hidden = true;
  const maxV = Math.max(100, ...series.map(p => p[1])) * 1.15;
  const X = t => ((t - t0) / (t1 - t0) * 800).toFixed(1), Y = v => (130 - v / maxV * 110).toFixed(1);
  const gap = Math.max(180, size * 3);     // a hole in the data (inverter switched off) is not drawn as a line
  let line = '', area = '', seg = [];
  const flush = () => {
    if (seg.length > 1) {
      const l = seg.map(p => `${X(p[0])},${Y(p[1])}`).join(' L');
      line += `M${l} `; area += `M${l} L${X(seg[seg.length - 1][0])},150 L${X(seg[0][0])},150 Z `;
    }
    seg = [];
  };
  series.forEach((p, i) => { if (i && p[0] - series[i - 1][0] > gap) flush(); seg.push(p); });
  flush();
  paths.innerHTML = `<path d="${area}" fill="url(#chart-fill)"/><path d="${line}" fill="none" stroke="currentColor" stroke-width="2.5" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>`;
  AnenjiCharts.bind($('#chart-svg'), {title:'Споживання будинку',start:t0,end:t1,maxDistance:gap/2/(t1-t0),items:series.map(([t,v]) => ({
    x:(t-t0)/(t1-t0),y:(130-v/maxV*110)/150,heading:AnenjiCharts.date(t),label:'Навантаження',value:`${AnenjiCharts.number(v,1)} Вт`,
    note:`Середнє за ${Math.round(size)} с · ${hhmm(t-size/2)}–${hhmm(t+size/2)}`
  }))});
  $('#chart-max').textContent = `поточне навантаження · макс ${num(Math.max(...series.map(p => p[1])))} W`;
}

/* ---------- node dialog ---------- */
const dialog = $('#node-dialog');
function renderNode(key, st = derive()) {
  const B = batt(), live = st.live, s = live ? st.s : {};
  const dash = '—', D = {idle: 'Очікування', charge: 'Інвертор → АКБ', discharge: 'АКБ → інвертор'};
  const spec = {
    grid: [['Потужність', live ? num(st.grid) : dash, 'W'], ['Напруга', num(s.grid_v, 1), 'V'], ['Частота виходу', num(s.out_f, 2), 'Hz']],
    solar: [['Генерація', live ? num(st.solar) : dash, 'W'], ['Напруга PV', num(s.pv_v, 1), 'V'], ['Стан', !live ? 'Невідомий' : st.solar > THRESH_W ? 'Живить інвертор' : 'Немає генерації', '']],
    battery: [['Заряд', live ? num(B ? B.soc : s.soc) : dash, '%'], ['Потужність', live ? num(st.batteryPower) : dash, 'W'], ['Напрямок', live ? D[st.dir] : 'Невідомий', ''],
      ['Напруга', num(s.batt_v, 1), 'V'], ['Струм', num(s.batt_i, 1), 'A']].concat(live && B ? [['Вистачить ≈', dur(B.hours * 3600), ''], ['Середнє навантаження', num(B.load_w), 'W'], ['Поріг відрубу BMS', num(B.floor, 1), '%']] : []),
    load: [['Споживання', live ? num(st.load) : dash, 'W'], ['Вихідна напруга', num(s.out_v, 1), 'V'], ['Повна потужність', num(s.out_va), 'VA'], ['Частка потужності', num(s.load_pct), '%']]
  };
  const lead = !live ? 'Немає даних' : key === 'battery' ? $('#battery-note').textContent : STATUS[st.mode];
  const extra = key === 'battery' ? '<p class="fine-print">Заряд рахує міст за струмом батареї (кулонометр), а не за напругою, як інвертор. Вистачить — до рівня, на якому АКБ відключилась востаннє, за навантаженням за останню годину.</p>'
    : key === 'solar' ? '<p class="fine-print">Панелі на ілюстрації — частина візуального референсу. Нульова генерація й напруга без струму означають, що СЕС не підключена.</p>' : '';
  $('#node-details').innerHTML = `<div class="dialog-symbol">${icon(NODES[key].icon)}</div><h2 id="dialog-title">${NODES[key].name}</h2><p>${esc(lead)}</p><dl>${spec[key].map(([l, v, u]) => `<div><dt>${l}</dt><dd>${esc(v)} <small>${u}</small></dd></div>`).join('')}</dl>${extra}`;
}
document.addEventListener('click', e => {
  const b = e.target.closest('[data-node]');
  if (!b) return;
  selectedNode = b.dataset.node; lastTrigger = b; renderNode(selectedNode); dialog.showModal();
});
$('#close-dialog').addEventListener('click', () => dialog.close());
dialog.addEventListener('click', e => {
  if (e.target !== dialog) return;
  const r = dialog.getBoundingClientRect();
  if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dialog.close();
});
dialog.addEventListener('close', () => { lastTrigger && lastTrigger.focus(); });

/* ---------- energy flows (SVG over the scene) ---------- */
const flows = (() => {
  const NS = 'http://www.w3.org/2000/svg';
  const stage = $('.habitat-scene'), scene = $('.house-scene', stage);
  stage.classList.add('flow-stage');
  const hub = document.createElement('div');
  hub.className = 'flow-inverter';
  hub.innerHTML = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M2 12c3-8 7-8 10 0s7 8 10 0"/></svg><strong>Інвертор</strong><span data-hub-status></span>';
  const device = document.createElement('div');
  device.className = 'flow-device-anchor'; device.dataset.flowNode = 'inverter';
  device.setAttribute('aria-hidden','true');
  scene.append(device, hub);
  const targets = {inverter: device};
  ['grid', 'solar', 'battery', 'load'].forEach(k => { targets[k] = $(`[data-node="${k}"]`, stage); targets[k].dataset.flowNode = k; });
  const svg = document.createElementNS(NS, 'svg');
  svg.classList.add('energy-connections'); svg.setAttribute('role', 'img');
  const defs = document.createElementNS(NS, 'defs');
  defs.innerHTML = '<marker id="energy-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto"><path d="M1 1 8 5 1 9" fill="none" stroke="#6ee7b7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></marker>';
  svg.append(defs);
  const paths = new Map();
  for (const key of ['grid', 'solar', 'battery', 'load']) {
    const group = document.createElementNS(NS, 'g'), base = document.createElementNS(NS, 'path'), motion = document.createElementNS(NS, 'path');
    base.classList.add('energy-track'); motion.classList.add('energy-motion');
    group.dataset.edge = key; group.append(base, motion); svg.append(group); paths.set(key, {group, base, motion});
  }
  stage.prepend(svg);
  let state = null, frame = null;

  function placeHub() {
    const size = Math.min(scene.clientWidth, scene.clientHeight);
    const x = (scene.clientWidth - size) / 2, y = (scene.clientHeight - size) / 2;
    // Bounds of the ANJ unit in the contained square image; caption stays above it.
    Object.assign(device.style,{left:`${x+size*.545}px`,top:`${y+size*.714}px`,width:`${size*.079}px`,height:`${size*.134}px`});
    hub.style.left = `${x+size*.545}px`;
    hub.style.top = `${y+size*.647-10-hub.offsetHeight/2}px`;
  }
  function bounds(el) {
    const a = el.getBoundingClientRect(), p = stage.getBoundingClientRect();
    return {w: a.width, h: a.height, cx: a.left - p.left + a.width / 2, cy: a.top - p.top + a.height / 2};
  }
  function connection(from, to) {
    const a = bounds(from), b = bounds(to), dx = b.cx - a.cx, dy = b.cy - a.cy;
    const horizontal = Math.abs(dx) - (a.w + b.w) / 2 > Math.abs(dy) - (a.h + b.h) / 2;
    const sign = horizontal ? Math.sign(dx) : Math.sign(dy);
    const start = horizontal ? {x: a.cx + sign * (a.w / 2 + 6), y: a.cy} : {x: a.cx, y: a.cy + sign * (a.h / 2 + 6)};
    const end = horizontal ? {x: b.cx - sign * (b.w / 2 + 8), y: b.cy} : {x: b.cx, y: b.cy - sign * (b.h / 2 + 8)};
    const bend = horizontal ? (end.x - start.x) * .5 : (end.y - start.y) * .5;
    const c1 = horizontal ? {x: start.x + bend, y: start.y} : {x: start.x, y: start.y + bend};
    const c2 = horizontal ? {x: end.x - bend, y: end.y} : {x: end.x, y: end.y - bend};
    return `M${start.x},${start.y} C${c1.x},${c1.y} ${c2.x},${c2.y} ${end.x},${end.y}`;
  }
  function draw() {
    frame = null;
    if (!state) return;
    placeHub();
    svg.setAttribute('viewBox', `0 0 ${stage.clientWidth} ${stage.clientHeight}`);
    for (const [key, edge] of paths) {
      const reverse = key === 'load' || (key === 'battery' && state.dir === 'charge');
      const from = reverse ? device : targets[key], to = reverse ? targets[key] : device;
      const watts = key === 'battery' ? state.batteryPower : state[key];
      const active = state.live && Number(watts) > THRESH_W;
      const d = connection(from, to);
      edge.group.dataset.active = String(active);
      edge.base.setAttribute('d', d); edge.motion.setAttribute('d', d);
      if (active) edge.base.setAttribute('marker-end', 'url(#energy-arrow)'); else edge.base.removeAttribute('marker-end');
    }
  }
  const schedule = () => { if (!frame) frame = requestAnimationFrame(draw); };
  const observer = new ResizeObserver(schedule);
  [stage, hub, device, scene, ...['grid', 'solar', 'battery', 'load'].map(k => targets[k])].forEach(el => observer.observe(el));
  window.addEventListener('resize', schedule);
  document.fonts.ready.then(schedule);
  $('.house', stage).addEventListener('load', schedule);

  function describe(st) {
    if (!st.live) return 'Немає даних — напрямки потоків невідомі.';
    const src = [];
    if (st.grid > THRESH_W) src.push('Мережа');
    if (st.solar > THRESH_W) src.push('СЕС');
    if (st.dir === 'discharge') src.push('АКБ');
    return `${src.length ? src.join(' + ') : 'Джерел немає'} → інвертор → будинок.` + (st.dir === 'charge' ? ` Інвертор → АКБ: заряд ${num(st.batteryPower)} W.`
      : st.dir === 'discharge' ? ` Розряд батареї: ${num(st.batteryPower)} W.` : ' АКБ в очікуванні: 0 W.');
  }
  return {update(st) {
    state = st;
    const text = describe(st), el = $('#flow-text');
    if (el.textContent !== text) el.textContent = text;     // only on change, it is a live region
    svg.setAttribute('aria-label', `Потоки енергії. ${text}`);
    schedule();
  }};
})();

/* ---------- data loading ---------- */
async function getJSON(url) {
  const r = await fetch(url, {cache: 'no-store'});
  if (!r.ok) throw new Error(r.status);
  return r.json();
}
async function pollLatest() {
  try { latest = await getJSON('/api/latest'); skew = latest.now * 1000 - Date.now(); fails = 0; }
  catch (e) { fails++; }
  render();
  document.dispatchEvent(new CustomEvent('anenji:latest', {detail: {latest, live: derive().live, failed: fails > 0}}));
}
async function pollOutages() {
  try { outages = await getJSON('/api/outages'); if (outages.now) skew = outages.now * 1000 - Date.now(); } catch (e) { /* keep the previous one */ }
  render();
}
async function pollHistory() {
  const r = range;
  try { hist = {range: r, pts: (await getJSON(`/api/history?minutes=${r}&regs=213`)).series['213'] || []}; } catch (e) { hist = null; }
  renderChart();
}
$$('[data-range]').forEach(b => b.addEventListener('click', () => {
  range = Number(b.dataset.range);
  $$('[data-range]').forEach(x => x.setAttribute('aria-pressed', String(x === b)));
  pollHistory();
}));
$$('[data-day]').forEach(b => b.addEventListener('click', () => { dayIdx = Number(b.dataset.day); render(); }));

/* ---------- schedule: queue selector + live refresh (shown only when the bridge has GPV_URL) ---------- */
function syncQueueControls(O) {
  const box = $('#sch-actions'), sel = $('#sch-queue');
  if (!box || !sel) return;
  box.hidden = !(O && O.refresh_enabled);
  if (box.hidden || schBusy) return;
  const queues = O.available_queues || [], active = O.queue || O.configured_queue || '';
  const want = (active && !queues.includes(active) ? [active] : []).concat(queues);
  if ([...sel.options].filter(o => o.value).map(o => o.value).join() !== want.join()) {
    sel.replaceChildren(...want.map(q => new Option(`Черга ${q}`, q)));
  }
  if (!active && !sel.querySelector('option[value=""]')) sel.prepend(new Option('Оберіть чергу', '', true, true));
  if (active && sel.value !== active) sel.value = active;
}

async function refreshOutages(queue) {
  if (schBusy) return;
  const sel = $('#sch-queue'), btn = $('#sch-refresh'), lbl = btn && btn.querySelector('.sch-refresh-label');
  const prevQ = (outages && (outages.queue || outages.configured_queue)) || '';
  schBusy = true; schFeedback = '';
  if (sel) sel.disabled = true;
  if (btn) { btn.disabled = true; btn.classList.add('is-loading'); btn.setAttribute('aria-busy', 'true'); }
  if (lbl) lbl.textContent = 'Оновлюю…';
  try {
    const r = await fetch('/api/outages/refresh', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(queue ? {queue} : {}), cache: 'no-store',
    });
    const res = await r.json().catch(() => ({}));
    if (!r.ok || !res.ok) throw new Error(res.error || `HTTP ${r.status}`);
    outages = res.outages;
    if (outages && outages.now) skew = outages.now * 1000 - Date.now();
  } catch (e) {
    schFeedback = `Не вдалося оновити графік: ${e.message || e}`;
    if (sel) sel.value = prevQ;
  } finally {
    schBusy = false;
    if (sel) sel.disabled = false;
    if (btn) { btn.disabled = false; btn.classList.remove('is-loading'); btn.removeAttribute('aria-busy'); }
    if (lbl) lbl.textContent = 'Оновити';
    render();
  }
}
$('#sch-queue')?.addEventListener('change', e => { if (e.target.value) refreshOutages(e.target.value); });
$('#sch-refresh')?.addEventListener('click', () => refreshOutages($('#sch-queue')?.value || undefined));

const visible = () => document.visibilityState === 'visible';
setInterval(() => { if (visible()) pollLatest(); }, 5000);
setInterval(() => { if (visible()) { pollOutages(); pollHistory(); } }, 60000);
setInterval(() => { if (visible() && latest) render(); }, 15000);   // countdowns move between polls
document.addEventListener('visibilitychange', () => { if (visible()) { pollLatest(); pollOutages(); pollHistory(); } });
pollLatest(); pollOutages(); pollHistory();
})();
