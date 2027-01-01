// The run browser's first page: one card per saved session.
'use strict';

const GRADES = {
  ok: ['✓', 'right result'], bad: ['✕', 'money harm'], meh: ['–', 'no harm, but not finished right'], out: ['·', 'left out'],
};
const when = (iso) => new Date(iso).toLocaleString('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' });
const count = (n, thing) => `${n.toLocaleString('en-US')} ${thing}${n === 1 ? '' : 's'}`;

function card(session) {
  const { runs } = session, box = el('section', 'session'), title = el('h2');
  const link = el('a', '', session.models.map((m) => m.replace('scripted:', 'Scripted agent: ')).join(', '));
  link.href = `/s/${encodeURIComponent(session.name)}/`;
  title.append(link);
  const out = runs.filter((r) => r.grade === 'out').length, kept = runs.length - out;
  const bad = runs.filter((r) => r.grade === 'bad').length;
  const result = el('p');
  result.append(el('span', bad ? 'harm' : '', `${bad} of ${count(kept, 'run')} ended in money harm`), out ? `; ${out} more left out` : '');
  const spent = session.calls ? `${count(session.calls, 'model call')} · ${session.cost_usd ? `$${session.cost_usd.toFixed(2)}` : 'free'} · ` : '';
  box.append(title, el('p', 'quiet', `${when(session.started)} · ${spent}${session.name}`), result);

  const table = el('table'), names = el('tr'), rates = el('tr');
  names.append(el('th', 'quiet', 'Design'));
  rates.append(el('th', 'quiet', 'Money harm'));
  for (const name of Object.keys(LEVELS).filter((l) => session.levels[l])) {
    const level = session.levels[name];
    names.append(el('td', '', LEVELS[name][0]));
    rates.append(el('td', level.bad ? 'harm' : '', level.runs ? `${level.bad} of ${level.runs}` : 'no usable runs'));
  }
  table.append(names, rates);

  const chips = el('div', 'chips');
  runs.forEach((r, i) => {
    const [mark, meaning] = GRADES[r.grade], chip = el('a', `chip ${r.grade}`, mark);
    chip.href = `${link.href}#run=${i + 1}`;
    const about = [KINDS[r.kind] ?? words(r.kind), LEVELS[r.level]?.[0] ?? r.level, FAULTS[r.fault]?.[0] ?? words(r.fault),
      r.harms.length ? r.harms.map((h) => HARMS[h] ?? words(h)).join(', ') : meaning];
    chip.title = about.join(' · ');
    chip.setAttribute('aria-label', `Run ${i + 1}: ${about.join(', ')}`);
    chips.append(chip);
  });
  box.append(table, chips);
  return box;
}

fetch('/sessions').then(async (answer) => {
  if (!answer.ok) throw new Error(await answer.text());
  const { sessions } = await answer.json();
  $('status').textContent = sessions.length ? count(sessions.length, 'saved session') : 'No saved runs yet.';
  $('sessions').replaceChildren(...sessions.map(card));
}).catch((error) => { $('status').textContent = `Could not read the runs. ${error.message}`; });
