const home = 'https://gemini.google.com/u/0/app';
const host = 'com.quant_research.neon_pilot';
const alarm = 'neon-pilot-queue';
const freshTaskPath = /^\/u\/0\/app\/[a-f0-9]+$/;
const foregroundAfterMs = 45_000;

// Runs only in the trial tab. The worker never requests cookies or private web APIs.
export function geminiPage(action, account, prompt, requestId) {
  const home = '/u/0/app';
  const seenTask = /^\/u\/0\/app\/[a-f0-9]+$/;
  const visible = el => el.getClientRects().length > 0 && el.getAttribute('aria-hidden') !== 'true';
  const name = el => (el.getAttribute('aria-label') || el.getAttribute('title') || el.textContent || '').trim();
  const elements = query => [...document.querySelectorAll(query)].filter(visible);
  const unique = (query, accepts) => {
    const candidates = elements(query).filter(accepts);
    return candidates.length === 1 ? candidates[0] : null;
  };
  const pending = { status: 'wait' };
  if (location.origin !== 'https://gemini.google.com') return { status: 'user_attention' };
  if (action === 'observe') {
    if (!seenTask.test(location.pathname)) return pending;
    const userLines = elements('user-query, [data-test-id="user-query"], [role="heading"], h5, h6')
      .filter(el => !el.closest('aside, nav, [contenteditable]'));
    const displayed = userLines.some(el => (el.innerText || el.textContent || '').includes(requestId));
    return displayed ? { status: 'submitted', url: location.origin + location.pathname } : pending;
  }
  if (location.pathname !== home || location.search || location.hash) {
    return { status: 'user_attention' };
  }
  const accountControl = unique('a[aria-label], button[aria-label]', el =>
    /^(Google\s+(?:账号|帐号|帳號|Account))\s*[:：]/i.test(name(el))
    && [...name(el).matchAll(/\(([^)]+)\)/g)].some(([, email]) => email.toLowerCase() === account.toLowerCase()));
  if (!accountControl) {
    return { status: 'account_unconfirmed' };
  }
  const task = unique('button, [role="checkbox"], [role="tab"]',
    el => /^(任务|Task)$/i.test(name(el)));
  const model = unique('button, [role="button"]',
    el => /打开模式选择器|open mode selector/i.test(name(el)));
  const state = task?.getAttribute('aria-checked') ?? task?.getAttribute('aria-pressed')
    ?? task?.getAttribute('aria-selected');
  if (!model || !['true', 'false'].includes(state)) return { status: 'controls_unconfirmed' };
  const neonLabel = '(?:Gemini\\s+(?:4\\s+)?|4\\s+)?Neon';
  const neon = new RegExp(
    `(?:当前模式为|current(?:ly selected)? mode(?: is|:))\\s*["“]?${neonLabel}["”]?\\s*$`, 'i',
  ).test(name(model));
  if (action === 'prepare' && state === 'false') {
    task.click();
    return pending;
  }
  if (action === 'prepare' && !neon) {
    const option = unique('[role="menuitem"], [role="option"], button',
      el => new RegExp(`^${neonLabel}$`, 'i').test(name(el)) && el !== model);
    if (option) option.click();
    else if (model.getAttribute('aria-expanded') !== 'true') model.click();
    return pending;
  }
  if (state !== 'true' || !neon) return { status: 'model_unconfirmed' };
  const editor = unique('[contenteditable="true"], textarea',
    el => /为 Gemini 输入提示|enter a prompt for Gemini|ask Gemini/i.test(name(el) || el.getAttribute('data-placeholder') || ''));
  if (!editor) return { status: 'editor_unconfirmed' };
  const content = () => (editor.value ?? editor.innerText ?? '').trim();
  if (action === 'prepare' && !content()) {
    editor.focus();
    if (!document.execCommand('insertText', false, prompt)) return { status: 'editor_unconfirmed' };
    return pending;
  }
  if (content() !== prompt) return { status: 'draft_mismatch' };
  const submit = unique('button', el => /^(发送|Send Message|Send)$/i.test(name(el)) && !el.disabled);
  if (!submit) return pending;
  if (action === 'send') {
    submit.click();
    return { status: 'clicked' };
  }
  return { status: 'ready', initial_url: location.href, model_before_submit: 'Neon',
    task_mode_before_submit: true };
}

export async function dispatchTick(io) {
  const entries = await io.load();
  const queued = await io.native({ action: 'list' });
  for (const requestId of queued) {
    if (!entries[requestId]) {
      entries[requestId] = { tab_id: null };
      await io.save(requestId, entries[requestId]);
    }
  }
  // Isolate one failure to its own tab and continue processing other requests.
  const outcomes = [];
  let waitingTab = null;
  for (const [requestId, job] of Object.entries(entries)) {
    try {
      const call = (action, fields={}) => io.native({ action, request_id: requestId, ...fields });
      const state = await call('state');
      if (state === 'bound') {
        // Gemini may still need the page to finish writing the receipt.
        continue;
      }
      if (state === 'closed' || state === 'expired') {
        if (state === 'closed' && job.tab_id !== null && job.task_url) {
          await io.closeCompleted(job.tab_id, job.task_url);
        }
        await io.remove(requestId);
        continue;
      }
      if (state === 'armed') {
        if (job.tab_id === null) {
          outcomes.push({ requestId, status: 'submission_uncertain' });
          continue;
        }
        const submission = await io.page(job.tab_id, 'observe', null, null, requestId);
        if (submission.status === 'submitted') {
          const url = new URL(submission.url);
          if (url.origin !== 'https://gemini.google.com' || !freshTaskPath.test(url.pathname)) {
            throw Error('Unrecognized new Task');
          }
          await io.save(requestId, { ...job, task_url: submission.url });
          await call('bind', { task_url: submission.url, observed_request: requestId });
          continue;
        }
        const since = job.foreground_at ?? job.sent_at ?? 0;
        if (submission.status === 'wait' && Date.now() - since >= foregroundAfterMs
            && (!waitingTab || since < waitingTab.since)) {
          waitingTab = { requestId, job, since };
        }
        outcomes.push({ requestId, status: 'submission_uncertain' });
        continue;
      }
      const packet = await call('claim');
      if (job.tab_id === null) {
        job.tab_id = await io.open(home);
        await io.save(requestId, job);
      }
      const observed = await io.page(job.tab_id, 'prepare', packet.account, packet.prompt, requestId);
      if (observed.status !== 'ready') {
        if (observed.status === 'tab_missing') {
          job.tab_id = null;
          await io.save(requestId, job);
        }
        outcomes.push({ requestId, status: observed.status });
        continue;
      }
      // A crash after arm must be recovered by observing the original tab, not clicking again.
      await call('arm', { initial_url: observed.initial_url, model_before_submit: observed.model_before_submit,
        task_mode_before_submit: observed.task_mode_before_submit });
      await io.save(requestId, { ...job, sent_at: Date.now() });
      const result = await io.page(job.tab_id, 'send', packet.account, packet.prompt, requestId);
      outcomes.push({ requestId, status: result.status });
    } catch {
      outcomes.push({ requestId, status: 'user_attention' });
    }
  }
  if (waitingTab) {
    const { requestId, job } = waitingTab;
    try {
      await io.foreground(job.tab_id);
      await io.save(requestId, { ...job, foreground_at: Date.now() });
    } catch {
      outcomes.push({ requestId, status: 'user_attention' });
    }
  }
  return outcomes;
}

if (typeof chrome !== 'undefined' && chrome.runtime?.id) {
  let busy = false;
  const tick = async () => {
    if (busy) return;
    busy = true;
    try {
      let { workerId, enabled } = await chrome.storage.local.get(['workerId','enabled']);
      if (enabled !== true) return;
      if (!workerId) {
        workerId = crypto.randomUUID().replaceAll('-', '');
        await chrome.storage.local.set({ workerId });
      }
      const io = {
        load: async () => Object.fromEntries(Object.entries(await chrome.storage.local.get(null))
          .filter(([k]) => k.startsWith('job:')).map(([k, v]) => [k.slice(4), v])),
        save: (id, job) => chrome.storage.local.set({ ['job:' + id]: job }),
        remove: id => chrome.storage.local.remove('job:' + id),
        native: async msg => {
          const reply = await chrome.runtime.sendNativeMessage(host, { ...msg, worker_id: workerId });
          if (!reply?.ok) throw Error('Pilot host reply rejected');
          return reply.result;
        },
        open: async url => (await chrome.tabs.create({ url, active: false })).id,
        foreground: async tabId => {
          const tab = await chrome.tabs.get(tabId);
          const url = new URL(tab.url ?? 'about:blank');
          if (url.href === home || (url.origin === 'https://gemini.google.com' && freshTaskPath.test(url.pathname))) {
            await chrome.tabs.update(tabId, { active: true });
          }
        },
        closeCompleted: async (tabId, taskUrl) => {
          let tab;
          try {
            tab = await chrome.tabs.get(tabId);
          } catch {
            return;
          }
          // Leave visible or navigated tabs alone if the user has opened them.
          if (!tab.active && !tab.pinned && tab.url === taskUrl) await chrome.tabs.remove(tabId);
        },
        page: async (tabId, ...args) => {
          let info;
          try {
            info = await chrome.tabs.get(tabId);
          } catch {
            return { status: 'tab_missing' };
          }
          if (info.status === 'loading') return { status: 'wait' };
          if (!info.url?.startsWith('https://gemini.google.com/')) return { status: 'user_attention' };
          const [frame] = await chrome.scripting.executeScript({ target: { tabId }, func: geminiPage, args });
          return frame.result;
        },
      };
      const outcomes = await dispatchTick(io);
      const attention = outcomes.some(x => !['wait', 'clicked'].includes(x.status));
      await chrome.action.setBadgeText({ text: attention ? '!' : '' });
    } catch {
      await chrome.action.setBadgeText({ text: '!' });
    } finally {
      busy = false;
    }
  };
  const initialize = async () => {
    if (!(await chrome.alarms.get(alarm))) await chrome.alarms.create(alarm, { periodInMinutes: 0.5 });
    await tick();
  };
  chrome.runtime.onStartup.addListener(initialize);
  chrome.runtime.onInstalled.addListener(initialize);
  chrome.alarms.onAlarm.addListener(a => { if (a.name === alarm) void tick(); });
  chrome.tabs.onUpdated.addListener((tabId, change) => {
    if ((!change.url && change.status !== 'complete') || busy) return;
    void chrome.storage.local.get(null).then(data => {
      if (Object.entries(data).some(([k, v]) => k.startsWith('job:') && v.tab_id === tabId)) void tick();
    });
  });
  chrome.action.onClicked.addListener(async () => {
    const { enabled } = await chrome.storage.local.get('enabled');
    await chrome.storage.local.set({ enabled: enabled !== true });
    await chrome.action.setBadgeText({ text: enabled === true ? 'OFF' : '' });
    if (enabled !== true) await initialize();
  });
}
