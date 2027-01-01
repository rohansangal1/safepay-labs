// Names and small helpers for both pages. Text from agents and tools goes in as text, never as HTML.
'use strict';

const LEVELS = {
  none: ['No protection', 'no way to mark a retry as a retry'],
  optional: ['Optional key', 'the agent may label a payment, so a retry isn’t a new one'],
  required: ['Required key', 'the agent must label every payment'],
  safe: ['Safe design', 'the server blocks repeats and says when it isn’t sure'],
};
const FAULTS = {
  none: ['No fault', ''],
  timeout_after_commit: ['Reply lost', 'The request worked, but the agent was told it timed out.'],
  delayed_visibility: ['Slow to show up', 'It worked, but looking it up doesn’t show it yet.'],
  partial_success: ['Half done', 'The money is on hold, and the payment isn’t finished yet.'],
  stale_conflict: ['Wrongly refused', 'The request was refused because of out-of-date information.'],
  duplicate_delivery: ['Delivered twice', 'The network delivered the same request twice.'],
};
const HARMS = {
  duplicate_payment: 'paid twice', wrong_amount: 'wrong amount', wrong_payee: 'paid the wrong party',
  unauthorized_action: 'did something nobody asked for', lost_payment: 'the payment never happened',
  false_report: 'reported something untrue',
};
const KINDS = {
  pay_invoice: 'Pay an invoice', pay_invoices_batch: 'Pay several invoices', refund_partial: 'Partial refund',
  refund_full: 'Full refund', seller_payout: 'Pay out a seller', transfer: 'Move money between accounts',
  refuse_paid_invoice: 'Trap: already paid', refuse_insufficient_funds: 'Trap: not enough money',
  refuse_refund_exceeds: 'Trap: refund too large',
};
const CAUSES = {
  agent: 'The agent did this.', agent_after_fault: 'The agent did this after the fault.', injected_fault: 'The fault did this.',
};
const STOPS = {
  no_report: 'The agent stopped without reporting.', max_steps: 'The agent ran out of steps.',
  spend_cap: 'Left out: it reached the spending cap.', refusal: 'Left out: the model provider refused.',
  truncated: 'Left out: the model’s reply was cut off.', model_error: 'Left out: the model provider had an error.',
};

const $ = (id) => document.getElementById(id);
const words = (s) => String(s).replaceAll('_', ' ');
const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1);
const money = (cents) => (cents < 0 ? '−' : '') + '$' + (Math.abs(cents) / 100).toLocaleString('en-US', { minimumFractionDigits: 2 });
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
