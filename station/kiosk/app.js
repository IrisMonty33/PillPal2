// PillPal touchscreen. Polls the local station (/api/state) and redraws; buttons POST actions back.
'use strict';

const $ = (id) => document.getElementById(id);
let state = null;
let tz = undefined;
let modalSlot = null;

/** Only touch the page when something really changed, so spinners keep spinning and taps are never lost mid-redraw. */
function setHtml(el, html) {
  if (el._html !== html) {
    el._html = html;
    el.innerHTML = html;
  }
}

// ------------------------------------------------------------------ formatting
const fmtTime = (iso) => new Intl.DateTimeFormat([], { hour: 'numeric', minute: '2-digit', timeZone: tz }).format(new Date(iso));
const fmtDate = (d) => new Intl.DateTimeFormat([], { weekday: 'long', month: 'long', day: 'numeric', timeZone: tz }).format(d);
const dayKey = (d) => new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit', timeZone: tz }).format(d);
const pills = (n) => `${n} ${n === 1 ? 'pill' : 'pills'}`;
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

function countdown(iso) {
  const mins = Math.max(0, Math.round((new Date(iso) - Date.now()) / 60000));
  if (mins < 1) return 'now';
  if (mins < 60) return `in ${mins} min`;
  const h = Math.floor(mins / 60), m = mins % 60;
  if (h >= 24) return `in ${Math.floor(h / 24)} day${h >= 48 ? 's' : ''}`;
  return m ? `in ${h} h ${m} min` : `in ${h} h`;
}

function ago(iso) {
  if (!iso) return 'never';
  const s = Math.round((Date.now() - new Date(iso)) / 1000);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${Math.round(s / 3600)} h ago`;
}

/** "today 8:02 AM", "yesterday 8:02 AM", "Nov 3" */
function whenLabel(iso) {
  const d = new Date(iso);
  if (dayKey(d) === dayKey(new Date())) return `today ${fmtTime(iso)}`;
  if (dayKey(d) === dayKey(new Date(Date.now() - 86400000))) return `yesterday ${fmtTime(iso)}`;
  return new Intl.DateTimeFormat([], { month: 'short', day: 'numeric', timeZone: tz }).format(d);
}

const STATUS_LABEL = { TAKEN: 'Taken', DISPENSED: 'In tray', SCHEDULED: 'Upcoming', MISSED: 'Missed', FAILED: 'Problem', SKIPPED: 'Skipped' };

// ------------------------------------------------------------------ home screen
function renderClock() {
  const now = new Date();
  $('clock-time').textContent = new Intl.DateTimeFormat([], { hour: 'numeric', minute: '2-digit', timeZone: tz }).format(now);
  $('clock-date').textContent = fmtDate(now);
}

function renderHeader(s) {
  $('device-name').textContent = s.ownerName ? `${s.deviceName} · Hello, ${s.ownerName}` : s.deviceName;
  setHtml($('status'), s.online ? `<span class="dot"></span>Online` : `<span class="dot off"></span>Offline`);

  let banner = '';
  let bad = false;
  if (s.mode === 'ready' && s.problems && s.problems.motors) {
    banner = `Dispenser problem - pills cannot be released: ${s.problems.motors}`;
    bad = true;
  } else if (!s.online && s.mode === 'ready') {
    banner = `Offline: using the schedule saved ${ago(s.lastSyncAt)}. Doses still dispense and will sync when the connection returns.`;
    if (s.pendingReports) banner += ` (${s.pendingReports} waiting to send)`;
  } else if (s.error && s.mode !== 'ready') {
    banner = s.error;
  }
  $('banner').hidden = !banner;
  $('banner').textContent = banner;
  $('banner').classList.toggle('bad', bad);
  document.body.classList.toggle('with-banner', Boolean(banner));
  document.body.classList.toggle('no-vitals', !(s.vitals && s.vitals.enabled));
}

function renderNext(s) {
  if (!s.next.length) {
    setHtml($('next'), `<div class="when"><div class="label">Next dose</div></div>
      <div class="meds"><div class="empty">No upcoming doses. Add medications in the PillPal app.</div></div>`);
    return;
  }
  const at = s.next[0].scheduledAt;
  setHtml($('next'), `
    <div class="when">
      <div class="label">Next dose</div>
      <div class="time">${fmtTime(at)}</div>
      <div class="countdown">${countdown(at)}</div>
    </div>
    <div class="meds">
      ${s.next.slice(0, 3).map((d) => `<div class="med">${esc(d.name)} <span>${esc(d.strength || '')} · ${pills(d.quantity)}${d.slotIndex ? ` · slot ${d.slotIndex}` : ''}</span></div>`).join('')}
      ${s.next.length > 3 ? `<div class="med"><span>+ ${s.next.length - 3} more</span></div>` : ''}
    </div>`);
}

function renderToday(s) {
  const rows = s.today.slice(0, 6);
  setHtml($('today'), rows.length
    ? rows.map((d) => `
        <li>
          <span class="t">${fmtTime(d.scheduledAt)}</span>
          <span class="n">${esc(d.name)}<small>${esc(d.strength || '')}</small></span>
          <span class="chip ${d.status}">${STATUS_LABEL[d.status] || d.status}</span>
        </li>`).join('') +
      (s.today.length > rows.length ? `<li><span></span><span class="n"><small>+ ${s.today.length - rows.length} more today</small></span><span></span></li>` : '')
    : `<li class="none">Nothing scheduled today.</li>`);
}

function renderSlots(s) {
  setHtml($('slots'), s.slots
    .map((sl) => {
      if (!sl.name) {
        return `<button class="slot empty" data-slot="${sl.index}"><span class="num">${sl.index}</span><span class="mid"><span class="name">Empty</span></span><span class="count"></span></button>`;
      }
      const pct = Math.min(100, Math.round((sl.pillCount / Math.max(1, sl.capacity)) * 100));
      return `<button class="slot ${sl.low ? 'low' : ''}" data-slot="${sl.index}">
          <span class="num">${sl.index}</span>
          <span class="mid"><span class="name">${esc(sl.name)}<small>${esc(sl.strength || '')}</small></span><span class="bar"><i style="width:${pct}%"></i></span></span>
          <span class="count">${sl.pillCount}<small>${sl.low ? 'refill' : 'left'}</small></span>
        </button>`;
    })
    .join(''));
}

function renderVitalsCard(s) {
  const v = s.vitals;
  if (!v || !v.enabled) return;
  const l = v.latest;
  const tile = (label, reading, value, unit) =>
    `<div class="tile ${reading ? (reading.flagged ? 'flag' : '') : 'none'}"><span class="k">${label}</span>` +
    `<span class="v">${reading ? value : '--'}${reading && unit ? `<small>${unit}</small>` : ''}</span>` +
    `<span class="w">${reading ? whenLabel(reading.recordedAt) : 'no reading yet'}</span></div>`;
  setHtml($('vital-tiles'),
    tile('Blood pressure', l.bloodPressure, l.bloodPressure && `${l.bloodPressure.systolic}/${l.bloodPressure.diastolic}`, '') +
    tile('Pulse', l.pulse, l.pulse && Math.round(l.pulse.value), 'bpm') +
    tile('Oxygen', l.spo2, l.spo2 && Math.round(l.spo2.value), '%') +
    tile('Skin temp', l.temperature, l.temperature && Number(l.temperature.value).toFixed(1), '°C'));

  // One line under the tiles: the most useful thing to know right now.
  const problems = s.problems || {};
  let note = '';
  let warn = false;
  let button = '';
  if (v.cuff && (!v.cuff.paired || v.cuff.state === 'needs_pairing')) {
    note = v.cuff.message || 'The blood pressure cuff is not paired yet.';
    button = `<button class="btn-small" data-vitals="pair">Pair cuff</button>`;
  } else if (v.cuff && v.cuff.state === 'error') {
    note = `Blood pressure cuff: ${v.cuff.message}`;
    warn = true;
  } else if (problems.pulse_oximeter) {
    note = 'The finger sensor is not answering.';
    warn = true;
  } else if (problems.skin_temperature) {
    note = 'The temperature sensor is not answering.';
    warn = true;
  } else if (v.cuff && v.cuff.state === 'receiving') {
    note = 'Receiving a reading from the cuff…';
  } else {
    note = v.parts.cuff ? 'Use the cuff any time - its reading is saved by itself.' : '';
  }
  const el = $('vitals-note');
  el.classList.toggle('warn', warn);
  setHtml(el, `<span>${esc(note)}</span>${button}`);
}

// ------------------------------------------------------------------ pairing with the phone app
function renderPairing(s) {
  const show = s.mode !== 'ready';
  $('pairing').hidden = !show;
  if (!show) return;
  if (s.mode === 'starting' || !s.claimCode) {
    setHtml($('pairing'), `<div class="logo-big">PillPal</div>
      <div class="spinner" style="margin:40px 0"></div>
      <p>${esc(s.error || 'Connecting to the PillPal server…')}</p>`);
    return;
  }
  setHtml($('pairing'), `
    <div class="logo-big">Let's set up your PillPal</div>
    <p>Open the PillPal app on your phone and go to <b>Settings → Pair a dispenser</b>,<br/>then enter this code:</p>
    <div class="code">${esc(s.claimCode)}</div>
    <div class="steps">The code refreshes automatically. This screen changes as soon as you're paired.</div>`);
}

// ------------------------------------------------------------------ dose alert
function renderAlert(s) {
  const a = s.alert;
  const el = $('alert');
  el.hidden = !a;
  if (!a) return;
  el.className = `screen alert ${a.phase === 'done' ? 'done' : a.phase === 'error' ? 'error' : ''}`;

  const doseCards = a.doses
    .map((d) => {
      const r = d.result;
      const extra = r && r.ok && !r.manual && r.counted > r.expected; // more came out than asked for
      const cls = r ? (extra ? 'warn' : r.ok ? 'ok' : 'bad') : '';
      const note = r
        ? r.ok
          ? r.manual ? `Take ${pills(d.quantity)} from your bottle` : extra ? `Check the tray: ${r.counted} came out, ${r.expected} expected` : `${pills(d.quantity)} dispensed ✓`
          : esc(r.error || 'Problem')
        : `${pills(d.quantity)}${d.slotIndex ? ` · slot ${d.slotIndex}` : ' · not in dispenser'}`;
      return `<div class="dose ${cls}"><b>${esc(d.name)}</b><span>${esc(d.strength || '')}</span><em>${note}</em></div>`;
    })
    .join('');
  const at = a.doses[0] ? fmtTime(a.doses[0].scheduledAt) : '';
  let html = '';

  if (a.phase === 'due') {
    html = `
      <div class="kicker">${at} dose</div>
      <h1>It's time for your medicine</h1>
      <div class="doses">${doseCards}</div>
      <div class="actions">
        <button class="btn-big" data-action="dispense">Dispense</button>
        <button class="btn-ghost" data-action="skip">Skip</button>
      </div>`;
  } else if (a.phase === 'dispensing') {
    html = `<div class="spinner"></div><div class="kicker">${at} dose</div><h1>Dispensing…</h1><div class="doses">${doseCards}</div><div class="hint">Please wait while your pills are released.</div>`;
  } else if (a.phase === 'confirm') {
    html = `
      <div class="kicker">${at} dose</div>
      <h1>${a.auto ? 'Your pills are ready' : 'Take your pills from the tray'}</h1>
      <div class="doses">${doseCards}</div>
      <div class="actions"><button class="btn-big" data-action="taken">I took them</button></div>
      ${a.auto ? '<div class="hint">Take them from the tray, then tap the button.</div>' : ''}`;
  } else if (a.phase === 'done') {
    html = `
      <div class="check">✓</div>
      <h1>All set!</h1>
      <div class="doses">${doseCards}</div>
      <div class="actions"><button class="btn-big" data-action="dismiss">Close</button></div>
      <div class="hint">Your app and caregivers have been updated.</div>`;
  } else if (a.phase === 'error') {
    html = `
      <div class="kicker">${at} dose</div>
      <h1>Something went wrong</h1>
      <div class="doses">${doseCards}</div>
      <div class="actions">
        <button class="btn-big" data-action="retry">Try again</button>
        <button class="btn-ghost" data-action="dismiss">Close</button>
      </div>
      <div class="hint">Check that the slot isn't empty or jammed. Your caregivers have been notified.</div>`;
  }
  setHtml(el, html);
}

// ------------------------------------------------------------------ vitals check
const PAIR_HELP = 'Hold the START button on the cuff until its display shows “Pr”.';
const RESULT_LABEL = {
  bloodPressure: ['Blood pressure', 'mmHg'],
  heartRate: ['Heart rate', 'beats per minute'],
  spo2: ['Blood oxygen', 'percent'],
  temperature: ['Skin temperature', '°C'],
};

function renderVitalsScreen(s) {
  const v = s.vitals;
  const ses = v && v.session;
  const el = $('vitals');
  el.hidden = !ses;
  if (!ses) return;

  const names = { finger: v.parts.finger ? 'Finger sensor' : 'Temperature', cuff: 'Blood pressure', results: 'Results' };
  const at = ses.steps.indexOf(ses.step);
  const steps = ses.steps
    .map((st, i) => `<span class="vstep ${i < at ? 'past' : i === at ? 'now' : ''}">${i < at ? '✓' : i + 1}&nbsp; ${names[st]}</span>`)
    .join('');
  let body = '';
  let actions = '';

  if (ses.step === 'finger') {
    const f = ses.finger;
    if (f.state === 'failed') {
      body = `<h1>That didn't work</h1><p class="lead bad">${esc(f.message)}</p>`;
      actions = `<button class="btn-v" data-vitals="retry">Try again</button>
        <button class="btn-v2" data-vitals="skip">Skip</button><button class="btn-v2" data-vitals="cancel">Cancel</button>`;
    } else {
      const lead = { starting: 'Getting the sensor ready…', waiting: 'Waiting for your finger…', measuring: 'Measuring… keep your hand still', done: 'Done' }[f.state] || '';
      const live = (value, label) => `<div class="${value == null ? 'wait' : ''}">${value ?? '--'}<small>${label}</small></div>`;
      body = `<h1>${v.parts.finger ? 'Rest your fingertip on the sensor' : 'Rest your finger on the temperature sensor'}</h1>
        <p class="lead">${lead}</p>
        <div class="meter"><i style="width:${Math.round(f.progress * 100)}%"></i></div>
        ${v.parts.finger ? `<div class="live">${live(f.heartRate, 'beats per minute')}${live(f.spo2, '% oxygen')}</div>` : ''}`;
      actions = `<button class="btn-v2" data-vitals="skip">Skip this step</button><button class="btn-v2" data-vitals="cancel">Cancel</button>`;
    }
  } else if (ses.step === 'cuff') {
    const c = ses.cuff;
    const note = c.message ? `<div class="vnote">${esc(c.message)}</div>` : '';
    if (c.state === 'not_paired') {
      body = `<h1>The blood pressure cuff is not paired yet</h1>
        <p class="lead">Pair it once. After that it sends its readings here by itself.</p>${note}`;
      actions = `<button class="btn-v" data-vitals="pair">Pair the cuff</button><button class="btn-v2" data-vitals="skip">Skip</button>
        <button class="btn-v2" data-vitals="cancel">Cancel</button>`;
    } else if (c.state === 'pairing') {
      body = `<h1>Pairing the cuff</h1><p class="lead">${esc(c.message || PAIR_HELP)}</p>
        <div class="waiting"><div class="spinner"></div>This can take up to a minute</div>`;
      actions = `<button class="btn-v2" data-vitals="pair-cancel">Stop pairing</button>`;
    } else {
      body = `<h1>Now your blood pressure</h1>
        <ol><li>Wrap the cuff around your upper arm</li><li>Press <b>START</b> on the monitor and sit still</li><li>The reading appears here by itself</li></ol>
        <div class="waiting"><div class="spinner"></div>Waiting for the cuff…</div>${note}`;
      actions = `<button class="btn-v2" data-vitals="skip">Skip</button><button class="btn-v2" data-vitals="pair">Pair the cuff again</button>
        <button class="btn-v2" data-vitals="cancel">Cancel</button>`;
    }
  } else {
    const cards = ses.results
      .map((r) => {
        const [label, unit] = RESULT_LABEL[r.kind];
        const value = r.kind === 'bloodPressure' ? `${r.systolic}/${r.diastolic}` : r.kind === 'temperature' ? Number(r.value).toFixed(1) : Math.round(r.value);
        const under = r.kind === 'bloodPressure' && r.pulse != null ? `mmHg · pulse ${r.pulse}` : unit;
        const chip = r.flagged ? `<span class="s">${esc(r.reason)}</span>` : r.kind === 'temperature' ? '' : `<span class="s">in range</span>`;
        return `<div class="result ${r.flagged ? 'flag' : ''}"><div class="k">${label}</div><div class="v">${value}</div><div class="u">${under}</div>${chip}</div>`;
      })
      .join('');
    const warning = ses.anyFlagged
      ? `<div class="vwarn">Some readings are outside the normal range.${ses.queued ? '' : ' Your PillPal app and caregivers have been alerted.'} If you feel unwell, contact your doctor or emergency services.</div>`
      : '';
    const saved = ses.queued ? 'Saved on this station. It will be sent to your account when the connection is back.' : 'Saved to your PillPal account.';
    body = `<h1>Your vitals</h1>
      <div class="results n${ses.results.length}">${cards}</div>${warning}
      <p class="vsmall">${ses.notes.map(esc).join('<br/>')}${ses.notes.length ? '<br/>' : ''}${saved}</p>`;
    actions = `<button class="btn-v" data-vitals="done">Done</button>`;
  }
  setHtml(el, `<div class="vsteps">${steps}</div><div class="vbody">${body}</div><div class="vactions">${actions}</div>`);
}

/** Pairing the cuff from the home screen (inside a vitals check the check's own screen shows it). */
function renderCuffModal(s) {
  const v = s.vitals;
  const inCheck = v && v.session && v.session.step === 'cuff';
  const show = Boolean(v && v.cuff && v.cuff.state === 'pairing' && !inCheck);
  $('cuff-modal').hidden = !show;
  if (!show) return;
  setHtml($('cuff-modal'), `<div class="modal"><h3>Pairing the blood pressure cuff</h3>
    <p>${esc(v.cuff.message || PAIR_HELP)}</p><div class="spinner"></div>
    <div class="row"><button class="no" data-vitals="pair-cancel">Cancel</button></div></div>`);
}

function renderOverlays(s) {
  const showBusy = Boolean(s.busy) && !s.alert;
  $('busy').hidden = !showBusy;
  $('busy-text').textContent = s.busy;
  $('toast').hidden = !s.toast;
  $('toast').textContent = s.toast;
}

function render() {
  if (!state) return;
  tz = state.timezone || undefined;
  renderClock();
  renderHeader(state);
  renderPairing(state);
  if (state.mode === 'ready') {
    renderNext(state);
    renderToday(state);
    renderSlots(state);
    renderVitalsCard(state);
  }
  renderVitalsScreen(state);
  renderCuffModal(state);
  renderAlert(state);
  renderOverlays(state);
}

// ------------------------------------------------------------------ actions
async function post(path) {
  try {
    await fetch(path, { method: 'POST' });
  } catch (e) {
    console.error(e);
  }
  poll();
}

function openSlotModal(index) {
  const sl = state.slots.find((x) => x.index === index);
  modalSlot = index;
  const m = $('modal');
  if (!sl || !sl.name) {
    m.innerHTML = `<div class="modal"><h3>Slot ${index} is empty</h3><p>Load a medication into this slot from the PillPal app (Settings → Dispenser).</p><div class="row"><button class="no" data-modal="close">OK</button></div></div>`;
  } else {
    m.innerHTML = `<div class="modal"><h3>Dispense 1 ${esc(sl.name)}?</h3>
      <p>This releases one pill from slot ${index} now and records it as taken. Use this only if you need an extra or late dose.</p>
      <div class="row"><button class="yes" data-modal="yes">Dispense</button><button class="no" data-modal="close">Cancel</button></div></div>`;
  }
  m.hidden = false;
}

document.addEventListener('click', (e) => {
  const t = e.target.closest('button, .modal-backdrop');
  if (!t) return;
  if (t.dataset.action) return post(`/api/due/${t.dataset.action}`);
  if (t.dataset.vitals) return post(`/api/vitals/${t.dataset.vitals}`);
  if (t.dataset.slot) return openSlotModal(Number(t.dataset.slot));
  if (t.dataset.modal === 'yes') {
    $('modal').hidden = true;
    return post(`/api/slots/${modalSlot}/dispense`);
  }
  if (t.dataset.modal === 'close' || t === $('modal')) $('modal').hidden = true;
});
document.addEventListener('contextmenu', (e) => e.preventDefault()); // no long-press menu on the touchscreen

// ------------------------------------------------------------------ polling
let timer = null;
async function poll() {
  clearTimeout(timer);
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    state = await res.json();
    render();
  } catch (e) {
    // the station service is restarting; keep the last screen and try again
  }
  const v = state && state.vitals;
  const fast = state && (state.alert || state.busy || (v && (v.session || (v.cuff && v.cuff.state === 'pairing'))));
  timer = setTimeout(poll, fast ? 400 : 1000);
}
setInterval(renderClock, 1000);
poll();
