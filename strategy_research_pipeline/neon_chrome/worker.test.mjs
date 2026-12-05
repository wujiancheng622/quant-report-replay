import assert from 'node:assert/strict';
import test from 'node:test';
import { dispatchTick, geminiPage } from './worker.mjs';

const home = 'https://gemini.google.com/u/0/app';

function fixture(count, blocked = new Set()) {
  const state = new Map();
  const saved = new Map();
  const tabs = new Map();
  const sends = [];
  const completedTabs = [];
  const foregroundTabs = [];
  for (let i = 1; i <= count; i++) state.set('r' + i, 'ready');
  const io = {
    load: async () => Object.fromEntries([...saved].map(([id, job]) => [id, {...job}])),
    save: async (id, job) => saved.set(id,{...job}),
    remove: async id => saved.delete(id),
    open: async url => {
      assert.equal(url,home);
      return tabs.size + 1;
    },
    closeCompleted: async (tab, url) => completedTabs.push([tab, url]),
    foreground: async tab => foregroundTabs.push(tab),
    page: async (tab, action, account, prompt, id) => {
      tabs.set(tab,id);
      if (blocked.has(id)) return {status:'user_attention'};
      if (action === 'prepare') {
        assert.equal(prompt,'prompt ' + id);
        return {status:'ready',initial_url:home,model_before_submit:'Neon',task_mode_before_submit:true};
      }
      if (action === 'send') {
        sends.push([tab,id]);
        return {status:'clicked'};
      }
      return sends.some(([t,j]) => t === tab && j === id)
        ? {status:'submitted',url:home + '/' + String(tab).padStart(16,'0')}
        : {status:'wait'};
    },
    native: async msg => {
      const id=msg.request_id;
      if (msg.action==='list') return [...state.keys()].filter(k=>state.get(k)==='ready').slice(0,5);
      if (msg.action==='state') return state.get(id);
      if (msg.action==='claim') {
        assert.ok(['ready','claimed'].includes(state.get(id)));
        state.set(id,'claimed');
        return {account:'pilot@example.test',prompt:'prompt ' + id};
      }
      if (msg.action==='arm') {
        assert.equal(state.get(id),'claimed');
        assert.equal(msg.model_before_submit,'Neon');
        state.set(id,'armed');
        return true;
      }
      if (msg.action==='bind') {
        assert.equal(state.get(id),'armed');
        assert.equal(id,msg.observed_request);
        state.set(id,'bound');
        return true;
      }
      throw Error('Unexpected command');
    },
  };
  return {io,state,saved,tabs,sends,completedTabs,foregroundTabs};
}

test('five independent tabs, one blocked page leaves the others running', async () => {
  const x=fixture(5,new Set(['r2']));
  await dispatchTick(x.io);
  assert.equal(x.tabs.size,5);
  assert.equal(x.sends.length,4);
  await dispatchTick(x.io);
  assert.equal(x.sends.length,4);
  assert.equal(x.state.get('r2'),'claimed');
  for (const id of ['r1','r3','r4','r5']) assert.equal(x.state.get(id),'bound');
});

test('a timeout after click recovers the original tab without another click', async () => {
  const x=fixture(1);
  const original=x.io.page;
  let responseReady=false;
  x.io.page=async (...args) => {
    const output=await original(...args);
    if (args[1]==='send') throw Error('Timed out after submit');
    if (args[1]==='observe' && !responseReady) return {status:'wait'};
    return output;
  };
  await dispatchTick(x.io);
  assert.equal(x.sends.length,1);
  assert.equal(x.state.get('r1'),'armed');
  const sameTab=x.saved.get('r1').tab_id;
  const resumed={...x.io,open:async()=>assert.fail('recovery must reuse the original tab')};
  await dispatchTick(resumed);
  await dispatchTick(resumed);
  assert.equal(x.state.get('r1'),'armed');
  responseReady=true;
  await dispatchTick(resumed);
  assert.equal(x.state.get('r1'),'bound');
  assert.equal(x.saved.get('r1').tab_id,sameTab);
  assert.equal(x.sends.length,1);
});

test('a missing tab after the one-time permit never opens a replacement task', async () => {
  const x=fixture(1);
  await dispatchTick(x.io);
  assert.equal(x.state.get('r1'),'armed');
  const previousTab = x.saved.get('r1').tab_id;
  x.io.open = async () => assert.fail('uncertain task must not open another tab');
  x.io.page = async (tab, action) => {
    assert.equal(tab,previousTab);
    assert.equal(action,'observe');
    return {status:'tab_missing'};
  };
  for (let retry=0; retry<2; retry++) {
    const [outcome] = await dispatchTick(x.io);
    assert.equal(outcome.status,'submission_uncertain');
    assert.equal(x.state.get('r1'),'armed');
  }
  assert.equal(x.sends.length,1);
});

test('a delayed background task is examined in its original tab without resubmitting', async () => {
  const x=fixture(2);
  await dispatchTick(x.io);
  for (const job of x.saved.values()) job.sent_at = 1;
  const show = x.io.page;
  x.io.page = async (tab, action, ...args) => {
    if (action==='observe' && !x.foregroundTabs.includes(tab)) return {status:'wait'};
    return show(tab,action,...args);
  };
  await dispatchTick(x.io);
  assert.deepEqual(x.foregroundTabs,[1]);
  await dispatchTick(x.io);
  assert.deepEqual(x.foregroundTabs,[1,2]);
  await dispatchTick(x.io);
  assert.equal(x.state.get('r1'),'bound');
  assert.equal(x.state.get('r2'),'bound');
  assert.equal(x.sends.length,2);
});

test('the task tab remains open until its accepted receipt closes the job', async () => {
  const x=fixture(1);
  await dispatchTick(x.io);
  await dispatchTick(x.io);
  await dispatchTick(x.io);
  assert.equal(x.state.get('r1'),'bound');
  assert.deepEqual(x.completedTabs,[]);
  x.state.set('r1','closed');
  await dispatchTick(x.io);
  assert.deepEqual(x.completedTabs,[[1,home + '/0000000000000001']]);
  assert.equal(x.saved.size,0);
});

test('Hydrogen or an unclear account never receives a submit permit', async () => {
  const x=fixture(1);
  x.io.page=async () => ({status:'model_unconfirmed'});
  const outcomes=await dispatchTick(x.io);
  assert.equal(outcomes[0].status,'model_unconfirmed');
  assert.equal(x.state.get('r1'),'claimed');
  assert.equal(x.sends.length,0);
});

test('Task verifies the full selected model label before arming', () => {
  const labels = new Map();
  const control = (label, attrs = {}, text = '') => ({
    textContent: text,
    innerText: text,
    getClientRects: () => [1],
    getAttribute: key => key === 'aria-label' ? label : attrs[key] ?? null,
  });
  const account = 'pilot@example.test';
  const editor = control('为 Gemini 输入提示', {}, 'test packet');
  const submit = control('发送');
  const oldLocation = globalThis.location;
  const oldDocument = globalThis.document;
  try {
    globalThis.location = new URL(home);
    globalThis.document = { querySelectorAll: selector => labels.get(selector) || [] };
    labels.set('a[aria-label], button[aria-label]', [control(`Google 账号： Pilot (${account}), Google One 会员`)]);
    labels.set('[contenteditable="true"], textarea', [editor]);
    labels.set('button', [submit]);
    for (const [label, mode, expected] of [
      ['打开模式选择器，当前模式为“Gemini Neon”', 'true', 'ready'],
      ['Open mode selector, current mode is "Gemini 4 Neon"', 'true', 'ready'],
      ['打开模式选择器，当前模式为“Gemini Hydrogen”', 'true', 'model_unconfirmed'],
      ['打开模式选择器，当前模式为“Neon preview”', 'true', 'model_unconfirmed'],
      ['打开模式选择器，当前模式为“Gemini Neon”', 'false', 'model_unconfirmed'],
    ]) {
      labels.set('button, [role="checkbox"], [role="tab"]', [control('任务', { 'aria-pressed': mode })]);
      labels.set('button, [role="button"]', [control(label)]);
      assert.equal(geminiPage('verify', account, 'test packet', 'r1').status, expected);
    }
    labels.set('a[aria-label], button[aria-label]', [
      control('Google Account: Other (different@example.test)'),
      control(`“旧任务 ${account}”的更多选项`),
    ]);
    assert.equal(geminiPage('verify', account, 'test packet', 'r1').status, 'account_unconfirmed');
  } finally {
    globalThis.location = oldLocation;
    globalThis.document = oldDocument;
  }
});
