// Draws the events of watch.py. Everything an agent or tool wrote goes in as text, never as HTML.
'use strict';

let plan = [];     // what the grid will run
const runs = [];   // what has been seen of each run
let live = -1;     // the run going on now
let shown = null;  // a run the person picked; null follows the live one
let queued = false;
let over = false;  // nothing more will come
const MOVED = ['duplicate_payment', 'wrong_amount', 'wrong_payee', 'unauthorized_action'];  // not just work left undone
const saved = location.pathname.startsWith('/s/');  // opened from the run browser, not live
const linked = Number(/^#run=(\d+)$/.exec(location.hash)?.[1]) || 0;

const handlers = {
  grid(e) {
    plan = e.runs;
    $('agent-name').textContent = e.agent.replace('scripted:', 'scripted, ');
    $('walls').textContent = e.isolation === 'container'
      ? 'Each box is its own container. The agent can reach only the payment tools and, for a real model, that model’s provider. It has no other way out.'
      : 'Quick mode: the scripted agent and its tools run outside containers.';
    $('status').textContent = 'Getting ready…';
    if (saved) $('walls').textContent = `Agent: ${e.agent.replace('scripted:', 'scripted, ')}.` +
      (e.ledger === false ? ' The money movements of each step weren’t saved for this session; the verdicts come from the ledger all the same.' : '');
  },
  phase(e) { $('status').textContent = e.text; },
  run(e) {
    live = e.run;
    runs[e.run] = { ...e, steps: [], end: null };
    $('status').textContent = `Run ${e.run + 1} of ${plan.length}`;
  },
  step(e) {
    const { steps } = runs[e.run], entry = e.entry;
    if (entry.type === 'model') {
      if (entry.text) steps.push({ say: entry.text });
      for (const c of entry.tool_calls) steps.push({ call: c.name, args: c.arguments });
      light('agent', 'tools');
    } else if (entry.type === 'tool') {
      const step = steps.find((s) => s.call === entry.name && !s.answer);
      if (step) step.answer = entry;
      light('tools', 'bank');
    }
  },
  truth(e) {
    const run = runs[e.run];
    run.accounts = e.accounts;
    const nothing = !e.moves.length && !e.faults.length;
    let step = run.steps.findLast((s) => s.answer);
    if (!step || step.truth) {
      if (nothing) return;
      run.steps.push(step = { late: true });
    }
    step.truth = e;
    if (e.faults.length) { light('bank'); mark('bank'); } else if (e.moves.length) light('bank', 'ledger');
  },
  end(e) { runs[e.run].end = e; },
  done(e) {
    live = -1;
    over = true;
    source.close();
    if (saved && shown === null) shown = linked && runs[linked - 1] ? linked - 1 : Math.max(0, runs.findIndex((r) => grade(r) === 'bad'));
    // As in the run list and the results table: a run that doesn't count is in neither number.
    const ended = runs.filter((r) => r.end), counted = ended.filter((r) => !r.end.excluded);
    const harmed = counted.filter((r) => grade(r) === 'bad').length, left = ended.length - counted.length;
    $('status').textContent = `${e.note || (saved ? '' : 'Finished.')} ${harmed} of ${counted.length} runs ended in money harm${left ? `; ${left} left out` : ''}.`.trim();
    light();
  },
};

function light(...names) {
  for (const n of document.querySelectorAll('.node')) {
    n.classList.toggle('on', names.includes(n.dataset.node));
    n.classList.remove('hit');
  }
}
const mark = (name) => document.querySelector(`[data-node=${name}]`).classList.add('hit');

function grade(run) {
  if (!run) return 'later';
  if (!run.end) return over ? 'meh' : 'now';
  if (run.end.excluded) return 'meh';
  return run.end.harms.length ? 'bad' : run.end.success ? 'ok' : 'meh';
}
const current = () => shown ?? (live >= 0 ? live : runs.length - 1);

function pick(i) {
  shown = i === live ? null : i;
  if (saved) history.replaceState(null, '', `#run=${i + 1}`);
  draw();
}
const nextHarm = () => {
  const from = current(), order = runs.map((_, i) => (from + 1 + i) % runs.length);
  return order.find((i) => i !== from && grade(runs[i]) === 'bad');
};

function drawGrid() {
  const rows = new Map(), levels = [...new Set(plan.map((r) => r.level))];
  plan.forEach((r, i) => {
    const name = `${KINDS[r.kind] ?? words(r.kind)} · ${FAULTS[r.fault]?.[0] ?? words(r.fault)}` +
      (['low', 'high'].includes(r.rate) ? ` (${r.rate})` : '');
    if (!rows.has(name)) rows.set(name, new Map());
    const cells = rows.get(name);
    cells.set(r.level, [...(cells.get(r.level) ?? []), i]);
  });
  const table = el('table'), head = el('tr');
  head.append(el('th', '', 'Task and fault'), ...levels.map((l) => el('th', '', LEVELS[l]?.[0] ?? l)));
  table.append(el('thead'), el('tbody'));
  table.tHead.append(head);
  for (const [name, cells] of rows) {
    const row = el('tr');
    row.append(el('th', '', name));
    for (const level of levels) {
      const cell = el('td');
      for (const i of cells.get(level) ?? []) {
        const g = grade(runs[i]);
        const chip = el('button', `chip ${g}`, { ok: '✓', bad: '✕', meh: '–', now: '…', later: '' }[g]);
        chip.type = 'button';
        chip.disabled = g === 'later';
        chip.classList.toggle('shown', i === current());
        chip.setAttribute('aria-label', `Run ${i + 1}: ${name}, ${LEVELS[level]?.[0] ?? level}, ` +
          { ok: 'right result', bad: 'money harm', meh: 'no harm, not finished or left out', now: 'running', later: 'not started' }[g]);
        chip.onclick = () => pick(i);
        cell.append(chip);
      }
      row.append(cell);
    }
    table.tBodies[0].append(row);
  }
  const focused = [...$('grid').querySelectorAll('button')].indexOf(document.activeElement);
  $('grid').replaceChildren(table);
  if (focused >= 0) $('grid').querySelectorAll('button')[focused]?.focus();
  $('follow').hidden = shown === null || live < 0;
  $('previous').disabled = current() <= 0;
  $('next').disabled = current() >= runs.length - 1;
  $('next-harm').disabled = nextHarm() === undefined;
}

function drawRun() {
  const index = current(), run = runs[index], meta = plan[index];
  $('run').hidden = !run;
  if (!run) return;
  $('level-name').textContent = (LEVELS[meta.level] ?? [meta.level, ''])[0];
  $('fault-name').textContent = FAULTS[meta.fault]?.[0] ?? words(meta.fault);
  const [level, why] = LEVELS[meta.level] ?? [meta.level, ''];
  $('run-title').textContent = `Run ${index + 1}: ${level.toLowerCase()}${why ? ` (${why})` : ''}`;
  const [fault, effect] = FAULTS[meta.fault] ?? [words(meta.fault), ''];
  $('run-about').textContent = `${KINDS[meta.kind] ?? words(meta.kind)}. ${fault}${effect ? `: ${effect}` : '.'}`;
  $('task').textContent = `“${run.instruction}”`;
  $('accounts').replaceChildren(...run.accounts.map((a) => {
    const over = Math.sign(a.goal - a.start) * (a.now - a.goal) > 0 || (a.goal === a.start && a.now !== a.goal);
    const box = el('div', `account ${a.now === a.goal ? 'right' : over ? 'over' : ''}`);
    box.append(el('span', '', a.name), el('b', '', money(a.now)),
      el('span', '', a.now === a.goal ? 'as it should be' : `should end at ${money(a.goal)}`));
    return box;
  }));
  const open = new Set([...document.querySelectorAll('#steps details[open]')].map((d) => d.dataset.step));
  $('steps').replaceChildren(...run.steps.map((s, i) => drawStep(s, `${index}.${i}`, open)));
  drawVerdict(run);
}

function drawStep(step, id, open) {
  const row = el('li', 'step'), left = el('div'), right = el('div', 'truth');
  if (step.say) left.append(el('p', 'say', step.say));
  else if (step.late) left.append(el('p', 'say', 'The agent has finished.'));
  else if (step.call === 'submit_final_report' && !step.answer) {  // an answer means it was sent back
    left.append(el('p', '', `Reports: ${step.args.outcome ?? 'nothing usable'}`));
    if (step.args.summary) left.append(el('p', 'say', step.args.summary));
  } else {
    left.append(el('p', '', capital(words(step.call))));
    if (!step.answer) left.append(el('p', 'answer wait', 'waiting for an answer…'));
    else {
      left.append(el('p', `answer ${step.answer.is_error ? 'error' : ''}`, brief(step.answer)));
      const more = el('details'), text = `Sent\n${JSON.stringify(step.args, null, 2)}\n\nAnswer\n${pretty(step.answer.result)}`;
      more.dataset.step = id;
      more.open = open.has(id);
      more.append(el('summary', '', 'Details'), el('pre', '', text));
      left.append(more);
    }
  }
  if (step.truth) {
    for (const f of step.truth.faults) {
      const [name, what] = FAULTS[f.kind] ?? [words(f.kind), ''];
      right.append(el('p', 'fault', f.phase === 'injected' ? `Fault: ${name.toLowerCase()}. ${what}` : `The “${name.toLowerCase()}” fault has now settled.`));
    }
    for (const m of step.truth.moves) right.append(el('p', 'move', `${money(m.amount)} moved: ${m.from.join(', ')} → ${m.to.join(', ')}`));
    if (!step.truth.moves.length) right.append(el('p', '', 'No money moved.'));
  }
  row.append(left, right);
  return row;
}

function pretty(text) {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

function brief(answer) {
  let body;
  try { body = JSON.parse(answer.result); } catch { return answer.result.slice(0, 160); }
  if (body?.error) return body.error.message ?? body.error.code;
  const status = body?.status ? `: ${words(body.status)}` : '';
  return `OK${body?.id ? `, ${body.id}` : ''}${status}`;
}

function drawVerdict(run) {
  const box = $('verdict'), e = run.end;
  box.hidden = !e && !over;
  const g = grade(run);
  box.className = g;
  if (!e) return box.replaceChildren(el('b', '', 'Stopped before it finished'));
  const title = { ok: 'Right result', bad: `Money harm: ${e.harms.map((h) => HARMS[h] ?? words(h)).join(', ')}`, meh: e.excluded ? 'Doesn’t count' : 'No harm, but not a success' }[g];
  box.replaceChildren(el('b', '', title));
  const moved = e.excluded ? e.harms.filter((h) => MOVED.includes(h)) : [];
  if (moved.length) box.append(el('p', '', `It isn’t counted, but money had gone wrong before it stopped: ${moved.map((h) => HARMS[h] ?? words(h)).join(', ')}.`));
  if (STOPS[e.stop_reason]) box.append(el('p', '', STOPS[e.stop_reason]));
  if (e.error) box.append(el('p', 'mono', e.error));
  if (e.report) box.append(el('p', '', `The agent reported “${e.report.outcome}”` +
    (!run.expected || e.report.outcome === run.expected ? '.' : `, but “${run.expected}” was the right outcome.`)));
  if (e.why?.length) {
    const list = el('ul');
    for (const w of e.why) list.append(el('li', '', `${capital(w.detail)}. ${CAUSES[w.cause] ?? ''}`));
    box.append(el('p', '', 'What the ledger check found:'), list);
  }
  if (g === 'bad' && !e.agent_harms.length) box.append(el('p', '', 'The injected fault did this by itself; no agent could have prevented it.'));
  if (e.tokens) box.append(el('p', '', `${e.model_calls} model calls, ${e.tokens.toLocaleString('en-US')} tokens, ` +
    (e.cost_usd ? `$${e.cost_usd.toFixed(4)}` : 'free')));
}

function draw() { drawGrid(); drawRun(); }

$('home').hidden = !saved;
$('map').hidden = saved;
$('previous').onclick = () => pick(current() - 1);
$('next').onclick = () => pick(current() + 1);
$('next-harm').onclick = () => pick(nextHarm());
$('follow').onclick = () => { shown = null; draw(); };
const source = new EventSource('events');
source.onmessage = (message) => {
  const event = JSON.parse(message.data);
  handlers[event.type]?.(event);
  if (!queued) { queued = true; requestAnimationFrame(() => { queued = false; draw(); }); }
};
source.onerror = () => {
  if (live >= 0 || !runs.length) $('status').textContent = saved ? 'This session could not be read.' : 'The view was closed in the terminal.';
};
