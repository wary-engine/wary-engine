// MV3 Service Worker for Wary Chat Export Bridge.
// Connects to the local Native Messaging host ("dev.wary.chat_export") and executes
// exporter scripts strictly inside signed-in chatgpt.com, claude.ai, gemini.google.com, muse.ai, or antigravity.google.com tabs.

const HOST_NAME = 'dev.wary.chat_export';
const SITES = {
  chatgpt: {
    url: 'https://chatgpt.com/',
    patterns: ['https://chatgpt.com/*'],
    exporterFile: 'exporters/chatgpt.js',
  },
  claude: {
    url: 'https://claude.ai/',
    patterns: ['https://claude.ai/*'],
    exporterFile: 'exporters/claude.js',
  },
  gemini: {
    url: 'https://gemini.google.com/app',
    patterns: ['https://gemini.google.com/*'],
    exporterFile: 'exporters/gemini.js',
  },
  muse: {
    url: 'https://muse.ai/',
    patterns: ['https://muse.ai/*'],
    exporterFile: 'exporters/muse.js',
    needsVisible: true,
  },
  antigravity: {
    url: 'https://antigravity.google.com/remote',
    patterns: ['https://antigravity.google.com/*'],
    exporterFile: 'exporters/antigravity.js',
  },
};

let nativePort = null;
let nativeConnected = false;
let lastNativeError = null;
let reconnectTimer = null;
let reconnectDelayMs = 2000;
let incognitoPrompted = false;

const relayPortsByTab = new Map();
const jobTabs = new Map();

function extensionDetailsUrl() {
  return `chrome://extensions/?id=${chrome.runtime.id}`;
}

async function isIncognitoAllowed() {
  try {
    const fn = chrome.extension?.isAllowedIncognitoAccess;
    if (typeof fn !== 'function') return false;
    return await new Promise((resolve) => {
      let settled = false;
      const finish = (val) => {
        if (!settled) {
          settled = true;
          resolve(Boolean(val));
        }
      };
      try {
        const res = fn((val) => finish(val));
        if (res && typeof res.then === 'function') {
          res.then(finish, () => finish(false));
        }
      } catch (_) {
        try {
          Promise.resolve(fn()).then(finish, () => finish(false));
        } catch (__) {
          finish(false);
        }
      }
    });
  } catch (_) {
    return false;
  }
}

async function openExtensionDetails() {
  const url = extensionDetailsUrl();
  try {
    const [active] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    const activeUrl = String(active?.url || '');
    const idMatch = activeUrl.match(/^(?:chrome|brave|edge):\/\/extensions\/\?id=([a-p]{32})(?:&.*)?$/i);
    if (idMatch && idMatch[1].toLowerCase() === String(chrome.runtime.id || '').toLowerCase()) {
      return true;
    }
    if (active?.id != null && /^(?:chrome|brave|edge):\/\/extensions\/?$/i.test(activeUrl)) {
      await chrome.tabs.update(active.id, { url });
      return true;
    }
  } catch (_) { }
  await chrome.tabs.create({ url });
  return true;
}

async function promptEnableIncognitoIfNeeded() {
  if (await isIncognitoAllowed()) return false;
  incognitoPrompted = true;
  await openExtensionDetails();
  return true;
}

async function requireIncognitoAccess({ openSettings = false } = {}) {
  if (await isIncognitoAllowed()) return;
  if (openSettings && !incognitoPrompted) {
    incognitoPrompted = true;
    await openExtensionDetails().catch(() => { });
  }
  throw new Error(
    `Private/Incognito access is disabled for Wary Chat Export Bridge. ` +
    `Enable "Allow in Incognito" (Brave: "Allow in Private", Edge: "Allow in InPrivate") at ${extensionDetailsUrl()}`
  );
}

function randomNonce() {
  const buf = new Uint8Array(16);
  crypto.getRandomValues(buf);
  return [...buf].map(b => b.toString(16).padStart(2, '0')).join('');
}

function sendNative(msg) {
  if (!nativePort) return false;
  try {
    nativePort.postMessage(msg);
    return true;
  } catch (e) {
    lastNativeError = String(e?.message || e);
    nativeConnected = false;
    nativePort = null;
    scheduleReconnect();
    return false;
  }
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectNative();
  }, reconnectDelayMs);
  reconnectDelayMs = Math.min(reconnectDelayMs * 2, 30000);
}

function connectNative() {
  if (nativePort) return;
  try {
    const port = chrome.runtime.connectNative(HOST_NAME);
    nativePort = port;
    nativeConnected = true;
    lastNativeError = null;
    reconnectDelayMs = 2000;

    port.onMessage.addListener((msg) => {
      handleNativeMessage(msg).catch((err) => {
        if (msg?.req_id) {
          sendNative({ type: 'rpc_response', req_id: msg.req_id, ok: false, error: String(err?.message || err) });
        }
      });
    });

    port.onDisconnect.addListener(() => {
      const err = chrome.runtime.lastError?.message || 'disconnected';
      lastNativeError = err;
      nativeConnected = false;
      nativePort = null;
      scheduleReconnect();
    });

    async function sendHello() {
      let isBrave = false;
      try {
        isBrave = Boolean(
          navigator.brave &&
          typeof navigator.brave.isBrave === 'function' &&
          await navigator.brave.isBrave()
        );
      } catch {}
      const brands = Array.isArray(navigator.userAgentData?.brands)
        ? navigator.userAgentData.brands.map(b => String(b?.brand || '')).filter(Boolean)
        : [];
      const incognitoAllowed = await isIncognitoAllowed();
      sendNative({
        type: 'hello',
        extension_id: chrome.runtime.id,
        version: chrome.runtime.getManifest().version,
        incognito_allowed: incognitoAllowed,
        user_agent: navigator.userAgent,
        browser_hint: isBrave ? 'brave' : null,
        browser_brands: brands,
      });
    }
    sendHello();
  } catch (e) {
    lastNativeError = String(e?.message || e);
    nativeConnected = false;
    nativePort = null;
    scheduleReconnect();
  }
}

async function waitForTabComplete(tabId, timeoutMs = 30000) {
  const current = await chrome.tabs.get(tabId);
  if (current.status === 'complete') return current;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(onUpdated);
      reject(new Error('timed out waiting for tab load'));
    }, timeoutMs);
    const onUpdated = (updatedId, info, tab) => {
      if (updatedId === tabId && info.status === 'complete') {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(onUpdated);
        resolve(tab);
      }
    };
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

// A tab is visible only when it is active AND its window is focused and not minimized.
async function raiseTab(tab) {
  if (!tab.active) await chrome.tabs.update(tab.id, { active: true });
  const win = await chrome.windows.get(tab.windowId);
  await chrome.windows.update(tab.windowId, { focused: true, ...(win.state === 'minimized' ? { state: 'normal' } : {}) });
}

async function ensureSiteTab(site, { openIfMissing = true, incognito = false } = {}) {
  const cfg = SITES[site];
  if (!cfg) throw new Error(`unsupported site: ${site}`);
  if (incognito) {
    await requireIncognitoAccess({ openSettings: openIfMissing });
  }
  const tabs = (await chrome.tabs.query({ url: cfg.patterns })).filter(t => t.incognito === incognito);
  const usable = tabs.find(t => t.id != null && !t.discarded) || tabs.find(t => t.id != null);
  if (usable) {
    if (cfg.needsVisible) await raiseTab(usable);
    if (usable.status !== 'complete') await waitForTabComplete(usable.id);
    return { tabId: usable.id, opened: false, url: usable.url };
  }
  if (!openIfMissing) throw new Error(`no open ${site} tab`);
  // Never silently substitute the normal account when the private session closes.
  if (incognito) throw new Error(`no open private ${site} tab; open a private window and sign in`);
  // Muse renders and opens its gateway only in a visible tab.
  const windows = await chrome.windows.getAll();
  const normalWindow = windows.find(w => !w.incognito && w.type === 'normal');
  if (!normalWindow) throw new Error('no normal browser window; open one and sign in');
  const created = await chrome.tabs.create({ windowId: normalWindow.id, url: cfg.url, active: Boolean(cfg.needsVisible) });
  if (cfg.needsVisible) await raiseTab(created);
  await waitForTabComplete(created.id);
  // Brief settle for SPA hydration / session cookies
  await new Promise(r => setTimeout(r, 1500));
  return { tabId: created.id, opened: true, url: cfg.url };
}

async function prepareTab(tabId, site, { needRelay = false } = {}) {
  const cfg = SITES[site];
  await chrome.scripting.executeScript({
    target: { tabId },
    world: 'MAIN',
    files: [cfg.exporterFile, 'exporters/bulk.js', 'main_runner.js'],
  });
  if (!needRelay) return null;
  const nonce = randomNonce();
  await chrome.scripting.executeScript({
    target: { tabId },
    world: 'ISOLATED',
    files: ['relay.js'],
  });
  await chrome.tabs.sendMessage(tabId, { type: 'set_nonce', nonce });
  return nonce;
}

async function openConversationTab(site, id, incognito) {
  if (site !== 'chatgpt' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id || '')) {
    throw new Error('opening a conversation page requires one native ChatGPT conversation ID');
  }
  if (incognito) {
    await requireIncognitoAccess({ openSettings: true });
  }
  const windows = await chrome.windows.getAll();
  const target = windows.find(w => w.type === 'normal' && w.incognito === incognito);
  if (!target) throw new Error('no browser window in the requested account context');
  const tab = await chrome.tabs.create({ windowId: target.id, url: `${SITES.chatgpt.url}c/${id}`, active: false });
  try {
    await waitForTabComplete(tab.id);
    await new Promise(resolve => setTimeout(resolve, 1500));
    return { tabId: tab.id, opened: true };
  } catch (error) {
    await chrome.tabs.remove(tab.id).catch(() => { });
    throw error;
  }
}

async function callRunner(tabId, method, arg) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    world: 'MAIN',
    func: (m, a) => {
      if (!window.__waryRunner || typeof window.__waryRunner[m] !== 'function') {
        throw new Error(`runner method unavailable: ${m}`);
      }
      return window.__waryRunner[m](a);
    },
    args: [method, arg],
  });
  if (!results || !results.length) throw new Error('empty executeScript result');
  return results[0].result;
}

async function handleRpc(method, params = {}) {
  if (method === 'ping') {
    const gptTabs = await chrome.tabs.query({ url: SITES.chatgpt.patterns });
    const claudeTabs = await chrome.tabs.query({ url: SITES.claude.patterns });
    const geminiTabs = await chrome.tabs.query({ url: SITES.gemini.patterns });
    const museTabs = await chrome.tabs.query({ url: SITES.muse.patterns });
    const agTabs = await chrome.tabs.query({ url: SITES.antigravity.patterns });
    const incognitoAllowed = await isIncognitoAllowed();
    return {
      browser_context_selection: true,
      conversation_page_open: true,
      incognito_allowed: incognitoAllowed,
      extension_id: chrome.runtime.id,
      version: chrome.runtime.getManifest().version,
      open_tabs: { chatgpt: gptTabs.length, claude: claudeTabs.length, gemini: geminiTabs.length, muse: museTabs.length, antigravity: agTabs.length },
      active_jobs: [...jobTabs.keys()],
    };
  }

  if (method === 'open_incognito_settings') {
    await openExtensionDetails();
    return {
      ok: true,
      url: extensionDetailsUrl(),
      incognito_allowed: await isIncognitoAllowed(),
    };
  }

  if (method === 'check_auth') {
    const site = params.site;
    const { tabId, opened } = await ensureSiteTab(site, { openIfMissing: params.open_if_missing !== false, incognito: params.incognito === true });
    await prepareTab(tabId, site, { needRelay: false });
    const auth = await callRunner(tabId, 'checkAuth', site);
    if (opened && auth?.signed_in && params.close_temp_tab !== false) {
      await chrome.tabs.remove(tabId).catch(() => { });
    }
    return { ...auth, tab_id: tabId, opened_tab: opened };
  }

  if (method === 'list') {
    const site = params.site;
    const saveListing = Boolean(params.save_listing);
    const { tabId, opened } = await ensureSiteTab(site, { openIfMissing: params.open_if_missing !== false, incognito: params.incognito === true });
    const nonce = await prepareTab(tabId, site, { needRelay: saveListing });
    if (params.job_id) jobTabs.set(params.job_id, { tabId, opened, site });
    try {
      const res = await callRunner(tabId, 'listChats', {
        site,
        skip: params.skip || [],
        updatedSince: params.updated_since ?? null,
        jobId: params.job_id || null,
        nonce,
        saveListing,
        listingName: params.listing_name || null,
      });
      return res;
    } finally {
      if (params.job_id) jobTabs.delete(params.job_id);
      if (opened && params.keep_tab !== true) {
        await chrome.tabs.remove(tabId).catch(() => { });
      }
    }
  }

  if (method === 'export_items') {
    const site = params.site;
    const dryRun = Boolean(params.dry_run);
    if (params.open_chat && params.items?.length !== 1) throw new Error('open_chat requires exactly one conversation');
    const { tabId, opened } = params.open_chat
      ? await openConversationTab(site, params.items[0].id, params.incognito === true)
      : await ensureSiteTab(site, { openIfMissing: params.open_if_missing !== false, incognito: params.incognito === true });
    try {
      const nonce = await prepareTab(tabId, site, { needRelay: !dryRun });
      if (params.expected_user_id) {
        const auth = await callRunner(tabId, 'checkAuth', site);
        if (!auth?.signed_in || auth.user_id !== params.expected_user_id) throw new Error('account changed before selected export');
      }
      if (params.job_id) jobTabs.set(params.job_id, { tabId, opened, site });
      const res = await callRunner(tabId, 'exportItems', {
        site,
        items: params.items || [],
        dryRun,
        pace: params.pace || null,
        jobId: params.job_id || null,
        nonce,
      });
      return res;
    } finally {
      if (params.job_id) jobTabs.delete(params.job_id);
      if (opened && params.keep_tab !== true) {
        await chrome.tabs.remove(tabId).catch(() => { });
      }
    }
  }

  if (method === 'bulk_start') {
    const site = params.site;
    const { tabId, opened } = await ensureSiteTab(site, { openIfMissing: params.open_if_missing !== false, incognito: params.incognito === true });
    const nonce = await prepareTab(tabId, site, { needRelay: true });
    if (params.expected_user_id) {
      const auth = await callRunner(tabId, 'checkAuth', site);
      if (!auth?.signed_in || auth.user_id !== params.expected_user_id) {
        if (opened) await chrome.tabs.remove(tabId).catch(() => { });
        throw new Error('account changed before export; checkpoint left untouched');
      }
    }
    jobTabs.set(params.job_id, { tabId, opened, site, keepTab: Boolean(params.keep_tab) });
    const res = await callRunner(tabId, 'startBulk', {
      site,
      skip: params.skip || [],
      updatedSince: params.updated_since ?? null,
      listing: params.listing || null,
      pace: params.pace || null,
      maxChats: params.max_chats ?? null,
      jobId: params.job_id,
      nonce,
    });
    if (res?.error) {
      jobTabs.delete(params.job_id);
      if (opened && !params.keep_tab && !/not logged in/i.test(res.error)) {
        await chrome.tabs.remove(tabId).catch(() => { });
      }
    }
    return { ...res, tab_id: tabId, opened_tab: opened };
  }

  if (method === 'bulk_status') {
    const info = params.job_id ? jobTabs.get(params.job_id) : null;
    const tabId = params.tab_id ?? info?.tabId;
    if (tabId == null) return { loaded: false, closed: true };
    try {
      return await callRunner(tabId, 'getBulkStatus', null);
    } catch (e) {
      return { loaded: false, closed: true, error: String(e?.message || e) };
    }
  }

  if (method === 'bulk_stop') {
    const info = params.job_id ? jobTabs.get(params.job_id) : null;
    const tabId = params.tab_id ?? info?.tabId;
    if (tabId == null) return { ok: false, error: 'no active job tab' };
    return await callRunner(tabId, 'stopBulk', null);
  }

  throw new Error(`unknown rpc method: ${method}`);
}

async function handleNativeMessage(msg) {
  if (!msg || typeof msg !== 'object') return;
  if (msg.type === 'rpc') {
    try {
      const result = await handleRpc(msg.method, msg.params || {});
      sendNative({ type: 'rpc_response', req_id: msg.req_id, ok: true, result });
    } catch (e) {
      sendNative({ type: 'rpc_response', req_id: msg.req_id, ok: false, error: String(e?.message || e) });
    }
    return;
  }
  if (msg.type === 'file_ack') {
    const info = jobTabs.get(msg.job_id);
    const port = info ? relayPortsByTab.get(info.tabId) : null;
    if (port) {
      try { port.postMessage(msg); } catch (_) { }
    }
  }
}

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== 'wary-relay') return;
  const tabId = port.sender?.tab?.id;
  if (tabId == null) return;
  relayPortsByTab.set(tabId, port);

  port.onMessage.addListener((msg) => {
    if (!msg || typeof msg !== 'object') return;
    if (msg.type === 'file_chunk') {
      const ok = sendNative(msg);
      if (!ok) {
        try {
          port.postMessage({
            type: 'file_ack',
            transfer_id: msg.transfer_id,
            chunk_index: msg.chunk_index,
            ok: false,
            error: 'native bridge disconnected',
          });
        } catch (_) { }
      }
      return;
    }
    if (msg.type === 'progress') {
      sendNative(msg);
      return;
    }
    if (msg.type === 'bulk_done') {
      sendNative(msg);
      const info = jobTabs.get(msg.job_id);
      if (info) {
        jobTabs.delete(msg.job_id);
        if (info.opened && !info.keepTab) {
          chrome.tabs.remove(info.tabId).catch(() => { });
        }
      }
    }
  });

  port.onDisconnect.addListener(() => {
    if (relayPortsByTab.get(tabId) === port) {
      relayPortsByTab.delete(tabId);
    }
  });
});

chrome.tabs.onRemoved.addListener((tabId) => {
  relayPortsByTab.delete(tabId);
  for (const [jobId, info] of jobTabs.entries()) {
    if (info.tabId === tabId) {
      jobTabs.delete(jobId);
      sendNative({ type: 'job_tab_closed', job_id: jobId, site: info.site });
    }
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === 'popup_status') {
    isIncognitoAllowed().then((incognitoAllowed) => {
      sendResponse({
        browser_context_selection: true,
        incognito_allowed: incognitoAllowed,
        extension_id: chrome.runtime.id,
        version: chrome.runtime.getManifest().version,
        connected: nativeConnected,
        last_error: lastNativeError,
        active_jobs: [...jobTabs.keys()],
      });
    });
    return true;
  }
  if (msg?.type === 'popup_open_incognito') {
    openExtensionDetails().then(
      (opened) => sendResponse({ ok: opened }),
      (err) => sendResponse({ ok: false, error: String(err?.message || err) }),
    );
    return true;
  }
  if (msg?.type === 'popup_reconnect') {
    if (nativePort) {
      try { nativePort.disconnect(); } catch (_) { }
      nativePort = null;
      nativeConnected = false;
    }
    connectNative();
    setTimeout(async () => {
      sendResponse({
        incognito_allowed: await isIncognitoAllowed(),
        extension_id: chrome.runtime.id,
        connected: nativeConnected,
        last_error: lastNativeError,
      });
    }, 300);
    return true;
  }
  return false;
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'wary-keepalive' && !nativeConnected) {
    connectNative();
  }
});

chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create('wary-keepalive', { periodInMinutes: 1 });
  connectNative();
});

chrome.runtime.onInstalled.addListener((details) => {
  chrome.alarms.create('wary-keepalive', { periodInMinutes: 1 });
  connectNative();
  if (details?.reason === 'install') {
    promptEnableIncognitoIfNeeded().catch(() => { });
  }
});

chrome.alarms.create('wary-keepalive', { periodInMinutes: 1 });
connectNative();
