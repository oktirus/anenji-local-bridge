'use strict';
/* Shared chart inspection. All values come from the already loaded GET data. */
(() => {
  const states = new WeakMap();
  const tip = document.createElement('div');
  tip.id = 'chart-tooltip'; tip.className = 'chart-tooltip'; tip.role = 'tooltip'; tip.hidden = true;
  const guide = document.createElement('div');
  guide.className = 'chart-inspector'; guide.hidden = true; guide.setAttribute('aria-hidden','true');
  guide.innerHTML = '<i class="chart-crosshair"></i><i class="chart-dot"></i>';
  document.body.append(guide, tip);
  let active = null;
  const date = ts => new Date(ts * 1000).toLocaleString('uk-UA', {timeZone:'Europe/Kyiv'});
  const number = (v, digits = 0) => Number(v).toLocaleString('uk-UA', {maximumFractionDigits:digits});
  function hide() {
    if (active) active.el.removeAttribute('aria-describedby');
    active = null; tip.hidden = guide.hidden = true;
  }
  function show(state, index, missingX = null) {
    if (active && active !== state) hide();
    active = state; state.index = index;
    const p = state.items[index], rect = state.el.getBoundingClientRect();
    const missing = missingX !== null;
    const x = missing ? missingX : p.x;
    tip.replaceChildren();
    const heading = document.createElement('strong'), reading = document.createElement('span');
    heading.textContent = missing ? date(state.start + x * (state.end-state.start)) : p.heading;
    reading.textContent = missing ? 'Немає вимірів у цей момент' : `${p.label}: ${p.value}`;
    tip.append(heading,reading);
    if (!missing && p.note) { const note = document.createElement('small'); note.textContent = p.note; tip.append(note); }
    tip.hidden = guide.hidden = false;
    state.el.setAttribute('aria-describedby',tip.id);
    guide.style.cssText = `left:${rect.left}px;top:${rect.top}px;width:${rect.width}px;height:${rect.height}px`;
    guide.firstElementChild.style.left = `${x*100}%`;
    const dot = guide.lastElementChild;
    dot.hidden = missing || p.y == null;
    dot.style.left = `${x*100}%`; dot.style.top = `${(p.y ?? .5)*100}%`;
    const box = tip.getBoundingClientRect(), anchor = rect.left+x*rect.width;
    const left = Math.max(8, Math.min(innerWidth-box.width-8, anchor+14));
    const above = rect.top-box.height-12;
    const top = Math.max(8,Math.min(innerHeight-box.height-8, above >= 8 ? above : rect.bottom+12));
    tip.style.left = `${left}px`; tip.style.top = `${top}px`;
  }
  function atPointer(state,e) {
    if (!state.items.length) return;
    state.keyboard = false;
    const r = state.el.getBoundingClientRect(), x = Math.max(0,Math.min(1,(e.clientX-r.left)/r.width));
    // Binary search keeps dense histories responsive without changing their samples.
    let lo = 0, hi = state.items.length-1;
    while (lo < hi) { const mid = (lo+hi)>>1; if ((state.intervals ? state.items[mid].end : state.items[mid].x) < x) lo = mid+1; else hi = mid; }
    const i = !state.intervals && lo && Math.abs(state.items[lo-1].x-x) < Math.abs(state.items[lo].x-x) ? lo-1 : lo;
    const missing = state.maxDistance != null && Math.abs(state.items[i].x-x) > state.maxDistance;
    show(state,i,missing ? x : null);
  }
  function bind(el, spec) {
    if (!el) return;
    let state = states.get(el);
    if (active?.el === el) hide();
    if (!state) {
      state = {el,index:0}; states.set(el,state);
      el.classList.add('inspectable-chart'); el.tabIndex = 0;
      el.addEventListener('pointermove',e => atPointer(state,e));
      el.addEventListener('pointerdown',e => atPointer(state,e));
      el.addEventListener('pointerleave',e => { if (e.pointerType !== 'touch' && active === state && !state.keyboard) hide(); });
      el.addEventListener('pointercancel',hide);
      el.addEventListener('focus',() => { state.keyboard = true; if (state.items.length) show(state,state.items.length-1); });
      el.addEventListener('blur',() => { if (active === state) hide(); });
      el.addEventListener('keydown',e => {
        if (!state.items.length || !['ArrowLeft','ArrowRight','Home','End'].includes(e.key)) return;
        e.preventDefault();
        state.keyboard = true;
        const i = e.key === 'Home' ? 0 : e.key === 'End' ? state.items.length-1 : Math.max(0,Math.min(state.items.length-1,state.index+(e.key==='ArrowRight'?1:-1)));
        show(state,i);
      });
    }
    Object.assign(state,spec);
    el.tabIndex = spec.items.length ? 0 : -1;
    el.removeAttribute('aria-hidden');
    el.setAttribute('role','img');
    el.setAttribute('aria-label',`${spec.title}. Наведіть або торкніться для деталей; з клавіатури — стрілки, Home, End.`);
  }
  document.addEventListener('keydown',e => { if (e.key === 'Escape') hide(); });
  document.addEventListener('pointerdown',e => { if (active && !active.el.contains(e.target)) hide(); });
  window.addEventListener('scroll',() => {
    const state = active;
    if (!state?.keyboard) { hide(); return; }
    // Keyboard focus can scroll a chart into view after the focus event fires.
    requestAnimationFrame(() => {
      if (active !== state) return;
      const r = state.el.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= innerHeight) { tip.hidden = guide.hidden = true; }
      else show(state,state.index);
    });
  },true);
  window.addEventListener('resize',hide);
  window.AnenjiCharts = {bind,date,number};
})();
