// Export Google Antigravity Remote (cloud Remote Agent) conversations from antigravity.google.com to flat JSON.
// Run in a signed-in antigravity.google.com/remote tab:
//   await exportAntigravity([{id: '<conversation uuid>', name: 'antigravity-file-stem', relation: null}])
//   await antigravityList()  -> { chats: [...], complete, issues, sources }
// Calls the page's own cloud proxy RPCs (JetskiRemoteAgentProxyService/{GetUserProfile,ListProjects,ListConversations,GetConversation})
// using the signed-in browser session and in-page SAPISIDHASH. Cookies, emails, and auth headers never leave the tab.
// Filters strictly to cloud Remote Agent runs (excluding local `rc~` Remote Control sessions whose transcripts live on disk).
// {bundle: true} collects files in window.__bundle; window.__exportSink streams directly to the local bridge.
(() => {
  const RPC_BASE = 'https://aicode.clients6.google.com/$rpc/google.gca.aicode.v1alpha.JetskiRemoteAgentProxyService';
  const API_KEY_RE = /\bAIza[0-9A-Za-z_-]{35}\b/g;

  // Idempotently observe X-Goog-Api-Key headers sent by the page's own XHR client (stays in-page only).
  if (typeof XMLHttpRequest === 'function' && XMLHttpRequest.prototype && !XMLHttpRequest.prototype.__waryAgHooked) {
    const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
    if (typeof origSetHeader === 'function') {
      XMLHttpRequest.prototype.setRequestHeader = function (name, value) {
        try {
          if (typeof name === 'string' && name.toLowerCase() === 'x-goog-api-key' && typeof value === 'string' && /^AIza[0-9A-Za-z_-]{35}$/.test(value.trim())) {
            window.__antigravityApiKey = value.trim();
          }
        } catch (_) { }
        return origSetHeader.apply(this, arguments);
      };
      XMLHttpRequest.prototype.__waryAgHooked = true;
    }
  }

  // jspb positional-array reader (1-based proto field number -> 0-based index, with sparse trailing-object overflow).
  const isPlainObject = (v) => Boolean(v) && typeof v === 'object' && !Array.isArray(v);
  const jspbGet = (msg, fieldNum) => {
    if (!Array.isArray(msg) || fieldNum < 1) return undefined;
    const len = msg.length;
    if (!len) return undefined;
    const last = msg[len - 1];
    const hasOverflow = isPlainObject(last);
    const denseLen = hasOverflow ? len - 1 : len;
    const idx = fieldNum - 1;
    if (idx < denseLen) return msg[idx];
    if (hasOverflow) return last[String(fieldNum)];
    return undefined;
  };

  const jspbStr = (v) => (typeof v === 'string' && v.length ? v : null);
  const jspbBool = (v) => v === true || v === 1;
  const jspbNum = (v) => {
    if (typeof v === 'number' && Number.isFinite(v)) return v;
    if (typeof v === 'string' && /^-?\d+$/.test(v.trim())) {
      const n = Number(v.trim());
      return Number.isFinite(n) ? n : null;
    }
    return null;
  };

  const tsIso = (val) => {
    if (val == null || val === '') return null;
    if (Array.isArray(val)) {
      const sec = jspbNum(val[0]);
      if (sec == null || sec < 1_500_000_000 || sec > 4_000_000_000) return null;
      const nanos = jspbNum(val[1]) || 0;
      const ms = sec * 1000 + Math.floor(nanos / 1e6);
      const d = new Date(ms);
      return Number.isFinite(d.getTime()) ? d.toISOString() : null;
    }
    if (isPlainObject(val) && val.seconds != null) {
      return tsIso([val.seconds, val.nanos ?? 0]);
    }
    if (typeof val === 'number') {
      if (val > 1_500_000_000 && val < 4_000_000_000) return new Date(val * 1000).toISOString();
      if (val > 1_500_000_000_000 && val < 4_000_000_000_000) return new Date(val).toISOString();
      return null;
    }
    if (typeof val === 'string') {
      const t = Date.parse(val);
      return Number.isFinite(t) ? new Date(t).toISOString() : null;
    }
    return null;
  };

  const isSafeUserId = (val) => typeof val === 'string' && /^[0-9A-Za-z_-]{4,64}$/.test(val) && !val.includes('@');

  const getUserId = () => {
    const root = typeof document !== 'undefined' ? document.querySelector('ga-root') : null;
    const primary = root?.getAttribute?.('data-user-id')?.trim();
    if (isSafeUserId(primary)) return primary;
    const fallback = root?.getAttribute?.('data-push-user-id')?.trim();
    return isSafeUserId(fallback) ? fallback : null;
  };

  const getAuthUser = () => {
    const path = typeof location !== 'undefined' ? (location.pathname || '') : '';
    const m = path.match(/^\/u\/(\d+)(?=\/|$)/);
    return m ? m[1] : '0';
  };

  // Email is used strictly in-page when computing Google's bound SAPISIDHASH and is never returned or written to disk.
  const getBoundEmail = () => {
    const wiz = typeof window !== 'undefined' ? (window.WIZ_global_data || {}) : {};
    if (typeof wiz.oPEP7c === 'string' && wiz.oPEP7c.trim()) return wiz.oPEP7c.trim();
    const meta = typeof document !== 'undefined' ? document.querySelector('meta[name="og-profile-acct"]') : null;
    const content = meta?.getAttribute?.('content')?.trim();
    return content || '';
  };

  const readCookies = () => {
    const out = Object.create(null);
    const raw = typeof document !== 'undefined' ? (document.cookie || '') : '';
    for (const part of raw.split(';')) {
      const eq = part.indexOf('=');
      if (eq <= 0) continue;
      const k = part.slice(0, eq).trim();
      const v = part.slice(eq + 1).trim();
      if (k && v && !(k in out)) out[k] = v;
    }
    return out;
  };

  const sha1Hex = async (text) => {
    const data = new TextEncoder().encode(text);
    const digest = await crypto.subtle.digest('SHA-1', data);
    return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
  };

  const buildSapisidAuth = async ({ includeEmail = true } = {}) => {
    const cookies = readCookies();
    const sapisid = (typeof window !== 'undefined' && (window.__SAPISID || window.__APISID || window.__OVERRIDE_SID))
      || cookies.SAPISID || cookies.APISID || '';
    const s1p = (typeof window !== 'undefined' && window.__1PSAPISID) || cookies['__Secure-1PAPISID'] || '';
    const s3p = (typeof window !== 'undefined' && window.__3PSAPISID) || cookies['__Secure-3PAPISID'] || '';
    const origin = (typeof location !== 'undefined' && location.origin) || 'https://antigravity.google.com';
    const ts = Math.floor(Date.now() / 1000);
    const email = includeEmail ? getBoundEmail() : '';
    const pairs = [];
    if (sapisid) pairs.push(['SAPISIDHASH', sapisid]);
    if (s1p) pairs.push(['SAPISID1PHASH', s1p]);
    if (s3p) pairs.push(['SAPISID3PHASH', s3p]);
    if (!pairs.length) return null;
    const tokens = [];
    for (const [scheme, secret] of pairs) {
      const input = email ? `e:${email} ${ts} ${secret} ${origin}` : `${ts} ${secret} ${origin}`;
      const hex = await sha1Hex(input);
      tokens.push(email ? `${scheme} ${ts}_${hex}_e` : `${scheme} ${ts}_${hex}`);
    }
    return tokens.join(' ');
  };

  const extractApiKeyFromText = (text) => {
    if (typeof text !== 'string' || !text.includes('AIza')) return null;
    const ctxMatch = text.match(/(?:API_KEY|apiKey|aicode\.clients6\.google\.com)[\s\S]{0,400}?(AIza[0-9A-Za-z_-]{35})/);
    if (ctxMatch) return ctxMatch[1];
    const revMatch = text.match(/(AIza[0-9A-Za-z_-]{35})[\s\S]{0,400}?(?:aicode\.clients6\.google\.com|JetskiRemoteAgentProxyService)/);
    if (revMatch) return revMatch[1];
    const all = text.match(API_KEY_RE);
    return all && all.length ? all[0] : null;
  };

  const discoverApiKey = async () => {
    if (window.__antigravityApiKey) return window.__antigravityApiKey;
    const wiz = window.WIZ_global_data || {};
    for (const v of Object.values(wiz)) {
      if (typeof v === 'string' && /^AIza[0-9A-Za-z_-]{35}$/.test(v)) {
        window.__antigravityApiKey = v;
        return v;
      }
    }
    if (typeof document !== 'undefined') {
      for (const sc of document.scripts) {
        if (!sc.src && sc.textContent) {
          const hit = extractApiKeyFromText(sc.textContent);
          if (hit) { window.__antigravityApiKey = hit; return hit; }
        }
      }
      const srcSet = new Set([...document.scripts].map(s => s.src).filter(Boolean));
      if (typeof performance !== 'undefined' && typeof performance.getEntriesByType === 'function') {
        try {
          for (const entry of performance.getEntriesByType('resource')) {
            if (typeof entry?.name === 'string' && (entry.initiatorType === 'script' || /\/m=_b\b|gstatic\.com/.test(entry.name))) {
              srcSet.add(entry.name);
            }
          }
        } catch (_) { }
      }
      const srcs = [...srcSet];
      // Prioritize the main _b bundle where API_KEY lives.
      srcs.sort((a, b) => {
        const score = (u) => (u.includes('/m=_b') ? 0 : u.includes('gstatic.com') ? 1 : 2);
        return score(a) - score(b);
      });
      for (const src of srcs.slice(0, 12)) {
        try {
          const r = await fetch(src, { mode: 'cors', credentials: 'omit' });
          if (!r.ok) continue;
          const hit = extractApiKeyFromText(await r.text());
          if (hit) { window.__antigravityApiKey = hit; return hit; }
        } catch (_) { }
      }
    }
    return null;
  };

  const sleep = (ms) => new Promise(r => setTimeout(r, ms));

  const sanitizeErrorDetail = (text) => String(text || '')
    .replace(/\bAIza[0-9A-Za-z_-]{35}\b/g, '<key>')
    .replace(/[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}/g, '<email>')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 140);

  const postRpc = async (method, payload, { pace = null } = {}) => {
    const apiKey = await discoverApiKey();
    const authUser = getAuthUser();
    const hasEmail = Boolean(getBoundEmail());
    // First-party Nza uses unbound SAPISIDHASH (_.xm([])); fall back to bound _e only on 401/403.
    const modes = hasEmail
      ? (window.__antigravityAuthMode === 'bound' ? [true, false] : [false, true])
      : [false];
    let lastResp = null;

    for (const includeEmail of modes) {
      let resp = null;
      for (let attempt = 0; ; attempt++) {
        // Rebuild SAPISIDHASH on every attempt so retries after 429 cooldown carry a fresh timestamp.
        const authHeader = await buildSapisidAuth({ includeEmail });
        if (!authHeader) {
          return { ok: false, status: 401, json: null, error: 'not logged in to antigravity.google.com (missing session cookies): HTTP 401' };
        }
        const headers = {
          'Content-Type': 'application/json+protobuf',
          'X-User-Agent': 'grpc-web-javascript/0.1',
          'X-Goog-AuthUser': authUser,
          'Authorization': authHeader,
        };
        if (apiKey) headers['X-Goog-Api-Key'] = apiKey;

        resp = await fetch(`${RPC_BASE}/${method}`, {
          method: 'POST',
          credentials: 'include',
          headers,
          body: JSON.stringify(payload),
        });
        if (resp.status !== 429 || attempt >= 8) break;
        if (pace) {
          pace.waits++;
          pace.streak = 0;
          pace.gap = Math.min(Math.max(pace.gap, 1000) * 2, 60000);
          if (pace.slowOn429) Object.assign(pace, { gap: 60000, floor: 60000, jitter: 10000, slowOn429: false });
        }
        const ra = Number(resp.headers.get('retry-after'));
        await sleep(ra > 0 ? ra * 1000 : Math.min(60000 * 2 ** attempt, 600000));
      }
      lastResp = resp;
      if (resp.ok) {
        window.__antigravityAuthMode = (includeEmail && hasEmail) ? 'bound' : 'unbound';
        let data = null;
        try { data = await resp.json(); } catch (_) { return { ok: false, status: resp.status, json: null, error: 'invalid JSON response' }; }
        return { ok: true, status: resp.status, json: data, error: null };
      }
      if (resp.status !== 401 && resp.status !== 403) {
        break;
      }
    }
    let detail = '';
    if (lastResp && typeof lastResp.text === 'function') {
      try { detail = sanitizeErrorDetail(await lastResp.text()); } catch (_) { }
    }
    const statusStr = lastResp ? `HTTP ${lastResp.status}` : 'network error';
    return {
      ok: false,
      status: lastResp ? lastResp.status : 0,
      json: null,
      error: detail ? `${detail} (key=${Boolean(apiKey)}): ${statusStr}` : statusStr,
    };
  };

  const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  const normalizeConvId = (rawId) => {
    const raw = typeof rawId === 'string' ? rawId.trim() : '';
    if (!raw) return { id: '', rawId: '', isLocalRc: false };
    const parts = raw.split('/').filter(Boolean);
    const tail = parts.length ? parts[parts.length - 1] : raw;
    if (raw.startsWith('rc~') || tail.startsWith('rc~') || raw.includes('/rc~')) {
      return { id: tail, rawId: raw, isLocalRc: true };
    }
    const id = UUID_RE.test(tail) ? tail.toLowerCase() : tail;
    return { id, rawId: raw, isLocalRc: false };
  };

  // Parse a CascadeTrajectorySummary item into normalized metadata. Returns null for local rc~ Remote Control entries.
  const parseSummary = (item, projectNames = {}) => {
    if (!Array.isArray(item)) return null;
    const norm = normalizeConvId(jspbStr(jspbGet(item, 4)));
    if (!norm.id || norm.isLocalRc) return null;
    const cloudVal = jspbGet(item, 27);
    if (cloudVal === false || cloudVal === 0) return null;
    const annotations = jspbGet(item, 15);
    const trajMeta = jspbGet(item, 17);
    const title = jspbStr(jspbGet(annotations, 1)) || jspbStr(jspbGet(item, 1)) || null;
    const projectId = jspbStr(jspbGet(annotations, 23)) || jspbStr(jspbGet(trajMeta, 18)) || null;
    const project = (projectId && projectNames[projectId]) || null;
    const createdAt = tsIso(jspbGet(item, 7)) || tsIso(jspbGet(trajMeta, 2)) || null;
    const updatedAt = tsIso(jspbGet(item, 3)) || tsIso(jspbGet(item, 10)) || createdAt;
    const archived = jspbBool(jspbGet(annotations, 4));
    const pinned = jspbBool(jspbGet(annotations, 12));
    const rawFork = jspbStr(jspbGet(item, 24));
    const forkParent = rawFork ? (normalizeConvId(rawFork).id || null) : null;
    const tagsRaw = jspbGet(annotations, 3);
    const tags = Array.isArray(tagsRaw) ? tagsRaw.filter(t => typeof t === 'string' && t) : [];
    return {
      id: norm.id, raw_id: norm.rawId, title, project, project_id: projectId, created_at: createdAt, updated_at: updatedAt,
      archived, pinned, fork_parent: forkParent, tags,
    };
  };

  // Collect readable strings from comment submessages (artifact_comments, file_diff_comments, file_comments) without inventing prose.
  const NON_PROSE_COMMENT_RE = /^(?:file:\/\/|https?:\/\/|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$|[0-9a-f]{16,}$|(?:\/|~\/|\.{1,2}\/|[a-zA-Z]:[\\/])\S+$|[\w.-]+(?:\/[\w.-]+)+$)/i;
  const collectCommentTexts = (entries) => {
    if (!Array.isArray(entries) || !entries.length) return [];
    const found = [];
    const walk = (node, depth) => {
      if (depth > 4 || node == null) return;
      if (typeof node === 'string') {
        const trimmed = node.trim();
        // Skip bare file URIs, UUIDs, hex hashes, and bare filesystem/relative paths; keep actual human comment prose.
        if (trimmed && !NON_PROSE_COMMENT_RE.test(trimmed)) {
          found.push(trimmed);
        }
        return;
      }
      if (Array.isArray(node)) {
        for (const child of node) walk(child, depth + 1);
      }
    };
    for (const entry of entries) walk(entry, 0);
    return [...new Set(found)];
  };

  const extractUserText = (ui) => {
    if (!Array.isArray(ui)) return '';
    const parts = [];
    const items = jspbGet(ui, 3);
    if (Array.isArray(items) && items.length) {
      const itemTexts = [];
      for (const it of items) {
        const t = jspbStr(jspbGet(it, 1));
        if (t) itemTexts.push(t);
      }
      const joined = itemTexts.join('');
      if (joined.trim()) parts.push(joined.trim());
    }
    if (!parts.length) {
      const fallback = jspbStr(jspbGet(ui, 2)) || jspbStr(jspbGet(ui, 1));
      if (fallback && fallback.trim()) parts.push(fallback.trim());
    }
    for (const commentField of [7, 10, 11]) {
      const comments = collectCommentTexts(jspbGet(ui, commentField));
      for (const c of comments) {
        if (!parts.some(p => p.includes(c))) parts.push(c);
      }
    }
    return parts.join('\n\n').trim();
  };

  const extractUserAttachments = (ui) => {
    const out = [];
    const mediaList = jspbGet(ui, 9);
    if (Array.isArray(mediaList)) {
      for (const m of mediaList) {
        if (!Array.isArray(m)) continue;
        const mime = jspbStr(jspbGet(m, 1));
        const desc = jspbStr(jspbGet(m, 4));
        const uri = jspbStr(jspbGet(m, 5)) || jspbStr(jspbGet(m, 25));
        const mediaId = jspbStr(jspbGet(m, 8));
        const displayName = jspbStr(jspbGet(m, 9));
        const name = displayName || (uri ? uri.split(/[\\/]/).pop() : null) || desc || mediaId || 'attachment';
        const rec = { name, type: mime || 'application/octet-stream' };
        if (mediaId) rec.id = mediaId;
        if (uri) rec.uri = uri;
        out.push(rec);
      }
    }
    const imagesList = jspbGet(ui, 5);
    if (Array.isArray(imagesList)) {
      for (const img of imagesList) {
        if (!Array.isArray(img)) continue;
        const mime = jspbStr(jspbGet(img, 2)) || 'image/png';
        const caption = jspbStr(jspbGet(img, 3));
        const uri = jspbStr(jspbGet(img, 4));
        const name = caption || (uri ? uri.split(/[\\/]/).pop() : null) || 'image';
        const rec = { name, type: mime };
        if (uri) rec.uri = uri;
        out.push(rec);
      }
    }
    return out;
  };

  const extractAskQuestionAnswer = (aq) => {
    if (!Array.isArray(aq)) return '';
    const qs = jspbGet(aq, 1);
    if (!Array.isArray(qs) || !qs.length) return '';
    const lines = [];
    for (const q of qs) {
      if (!Array.isArray(q)) continue;
      if (jspbBool(jspbGet(q, 6))) continue; // skipped
      const prompt = jspbStr(jspbGet(q, 1)) || '';
      const optsRaw = jspbGet(q, 2);
      const optMap = new Map();
      if (Array.isArray(optsRaw)) {
        for (const o of optsRaw) {
          if (Array.isArray(o) && o.length >= 2) {
            const oid = jspbStr(o[0]);
            const otext = jspbStr(o[1]);
            if (oid && otext) optMap.set(oid, otext);
          }
        }
      }
      const selectedIds = jspbGet(q, 4);
      const answers = [];
      if (Array.isArray(selectedIds)) {
        for (const sid of selectedIds) {
          if (typeof sid === 'string' && sid) answers.push(optMap.get(sid) || sid);
        }
      }
      const writeIn = jspbStr(jspbGet(q, 5));
      if (writeIn && writeIn.trim()) answers.push(writeIn.trim());
      if (answers.length) {
        lines.push(prompt ? `${prompt}: ${answers.join('; ')}` : answers.join('; '));
      }
    }
    return lines.join('\n').trim();
  };

  const parseConversationUpdates = (cid, responses) => {
    const stepByIndex = new Map();
    const turnHeaders = [];
    const artifactMap = new Map();
    let nextImplicitIndex = 0;
    let modelDisplayName = null;
    let parentConversationId = null;
    let rootConversationId = null;
    let metaProjectId = null;
    let metaCreatedAt = null;

    for (const resp of responses) {
      if (!Array.isArray(resp)) continue;
      modelDisplayName ||= jspbStr(jspbGet(resp, 6));
      const update = jspbGet(resp, 2);
      if (!Array.isArray(update)) continue;

      const mainTraj = jspbGet(update, 7);
      if (Array.isArray(mainTraj)) {
        const stepsUpdate = jspbGet(mainTraj, 1);
        if (Array.isArray(stepsUpdate)) {
          const indices = jspbGet(stepsUpdate, 1);
          const steps = jspbGet(stepsUpdate, 2);
          if (Array.isArray(steps)) {
            for (let i = 0; i < steps.length; i++) {
              const explicitIdx = Array.isArray(indices) ? jspbNum(indices[i]) : null;
              const sIdx = explicitIdx != null ? explicitIdx : nextImplicitIndex;
              if (sIdx >= nextImplicitIndex) nextImplicitIndex = sIdx + 1;
              if (steps[i]) stepByIndex.set(sIdx, steps[i]);
            }
          }
        }
        const trajMeta = jspbGet(mainTraj, 5);
        if (Array.isArray(trajMeta)) {
          metaCreatedAt ||= tsIso(jspbGet(trajMeta, 2));
          parentConversationId ||= jspbStr(jspbGet(trajMeta, 4));
          rootConversationId ||= jspbStr(jspbGet(trajMeta, 5));
          metaProjectId ||= jspbStr(jspbGet(trajMeta, 18));
        }
      }

      const turnsUpdate = jspbGet(update, 27);
      if (Array.isArray(turnsUpdate)) {
        const turns = jspbGet(turnsUpdate, 4);
        if (Array.isArray(turns)) {
          for (const th of turns) {
            if (!Array.isArray(th)) continue;
            const startStep = jspbNum(jspbGet(th, 2));
            const startTime = tsIso(jspbGet(th, 3));
            if (startStep != null && startTime) {
              turnHeaders.push({ startStep, startTime });
            }
          }
        }
      }

      const artUpdate = jspbGet(update, 10);
      if (Array.isArray(artUpdate)) {
        const snaps = jspbGet(artUpdate, 2);
        if (Array.isArray(snaps)) {
          for (const snap of snaps) {
            if (!Array.isArray(snap)) continue;
            const name = jspbStr(jspbGet(snap, 1));
            const content = jspbGet(snap, 2);
            const uri = jspbStr(jspbGet(snap, 3));
            const urlPayload = jspbGet(snap, 7);
            const url = Array.isArray(urlPayload) ? jspbStr(jspbGet(urlPayload, 1)) : null;
            const urlTitle = Array.isArray(urlPayload) ? jspbStr(jspbGet(urlPayload, 2)) : null;
            const key = uri || name || url;
            if (!key) continue;
            if (typeof content === 'string') {
              artifactMap.set(key, { kind: 'artifact', title: name || key, ...(uri ? { path: uri } : {}), content });
            } else if (url) {
              artifactMap.set(key, { kind: 'url_artifact', title: urlTitle || name || url, url });
            }
          }
        }
      }
    }

    turnHeaders.sort((a, b) => a.startStep - b.startStep);
    const turnTimeForStep = (stepIndex) => {
      let best = null;
      for (const th of turnHeaders) {
        if (th.startStep <= stepIndex) best = th.startTime;
        else break;
      }
      return best;
    };

    const sortedIndices = [...stepByIndex.keys()].sort((a, b) => a - b);
    const messages = [];
    const seenIds = new Set();
    let prevId = null;
    const uniqueId = (base, stepIndex) => {
      let cand = base || `${cid}:step-${stepIndex}`;
      if (seenIds.has(cand)) cand = `${cid}:step-${stepIndex}`;
      let suffix = 1;
      while (seenIds.has(cand)) cand = `${cid}:step-${stepIndex}-${++suffix}`;
      seenIds.add(cand);
      return cand;
    };

    for (const stepIndex of sortedIndices) {
      const step = stepByIndex.get(stepIndex);
      if (!Array.isArray(step)) continue;
      const stepType = jspbNum(jspbGet(step, 1));
      const meta = jspbGet(step, 5);
      const source = jspbNum(jspbGet(meta, 3)); // 2=MODEL, 3=USER_IMPLICIT, 4=USER_EXPLICIT, 5=SYSTEM, 6=SYSTEM_SDK

      if (stepType === 14) { // USER_INPUT
        if (source === 5 || source === 6) continue;
        const ui = jspbGet(step, 19);
        const text = extractUserText(ui);
        const attachments = extractUserAttachments(ui);
        if (!text && !attachments.length) continue;
        const ts = tsIso(jspbGet(meta, 1)) || tsIso(jspbGet(meta, 32)) || turnTimeForStep(stepIndex);
        const mid = uniqueId(jspbStr(jspbGet(ui, 19)), stepIndex);
        const msg = {
          id: mid,
          parent: prevId,
          role: 'user',
          created_at: ts,
          text,
        };
        if (attachments.length) msg.attachments = attachments;
        messages.push(msg);
        prevId = mid;
      } else if (stepType === 138) { // ASK_QUESTION (user answers)
        const aq = jspbGet(step, 154);
        const answerText = extractAskQuestionAnswer(aq);
        if (!answerText) continue;
        const ts = tsIso(jspbGet(meta, 8)) || tsIso(jspbGet(meta, 1)) || turnTimeForStep(stepIndex);
        const mid = uniqueId(`${cid}:step-${stepIndex}:answer`, stepIndex);
        messages.push({
          id: mid,
          parent: prevId,
          role: 'user',
          created_at: ts,
          text: answerText,
        });
        prevId = mid;
      } else if (stepType === 15) { // PLANNER_RESPONSE
        const pr = jspbGet(step, 20);
        const text = (jspbStr(jspbGet(pr, 8)) || jspbStr(jspbGet(pr, 1)) || '').trim();
        if (!text) continue;
        const ts = tsIso(jspbGet(meta, 7)) || tsIso(jspbGet(meta, 8)) || tsIso(jspbGet(meta, 1)) || turnTimeForStep(stepIndex);
        const mid = uniqueId(jspbStr(jspbGet(pr, 6)) || jspbStr(jspbGet(pr, 15)), stepIndex);
        const msg = {
          id: mid,
          parent: prevId,
          role: 'assistant',
          created_at: ts,
          text,
        };
        if (modelDisplayName) msg.model = modelDisplayName;
        messages.push(msg);
        prevId = mid;
      } else if (stepType === 82) { // NOTIFY_USER
        const nu = jspbGet(step, 94);
        const text = (jspbStr(jspbGet(nu, 2)) || '').trim();
        if (!text) continue;
        const ts = tsIso(jspbGet(meta, 8)) || tsIso(jspbGet(meta, 1)) || turnTimeForStep(stepIndex);
        const mid = uniqueId(`${cid}:step-${stepIndex}`, stepIndex);
        const msg = {
          id: mid,
          parent: prevId,
          role: 'assistant',
          created_at: ts,
          text,
        };
        if (modelDisplayName) msg.model = modelDisplayName;
        messages.push(msg);
        prevId = mid;
      }
    }

    const lastMsgIdx = Math.max(0, messages.length - 1);
    const artifacts = [...artifactMap.values()].map(a => ({ ...a, message_index: lastMsgIdx }));
    return {
      messages,
      artifacts,
      modelDisplayName,
      parentConversationId,
      rootConversationId,
      metaProjectId,
      metaCreatedAt,
      stepCount: sortedIndices.length,
    };
  };

  const fetchProjects = async ({ pace = null } = {}) => {
    const r = await postRpc('ListProjects', [], { pace });
    if (!r.ok) {
      return { ok: false, status: r.status || null, error: r.error || `HTTP ${r.status}`, projects: {} };
    }
    if (!Array.isArray(r.json)) {
      return { ok: false, status: r.status || null, error: 'invalid ListProjects payload', projects: {} };
    }
    const rows = jspbGet(r.json, 1);
    if (rows != null && !Array.isArray(rows)) {
      return { ok: false, status: r.status || null, error: 'invalid ListProjects rows', projects: {} };
    }
    const map = {};
    if (Array.isArray(rows)) {
      for (const p of rows) {
        const pid = jspbStr(jspbGet(p, 1));
        const title = jspbStr(jspbGet(p, 2));
        if (pid) map[pid] = title || pid;
      }
    }
    window.__antigravityProjects = map;
    return { ok: true, status: r.status || 200, error: null, projects: map };
  };

  window.antigravityProjects = async () => {
    const res = await fetchProjects({ pace: window.__pace || null });
    return res.projects;
  };

  window.antigravityList = async () => {
    const pace = window.__pace || null;
    const issues = [];
    let rateLimited = false;
    const projRes = await fetchProjects({ pace });
    const projects = projRes.projects;
    if (!projRes.ok) {
      issues.push({ source: 'projects', position: null, reason: projRes.error, status: projRes.status });
      if (projRes.status === 429) rateLimited = true;
    }
    const chats = [];
    const seenIds = new Set();
    const seenTokens = new Set();
    let pageToken = '';

    for (let page = 0; page < 200 && !rateLimited; page++) {
      if (seenTokens.has(pageToken)) {
        issues.push({ source: 'cloud', position: pageToken, reason: 'repeated pagination cursor', status: null });
        break;
      }
      seenTokens.add(pageToken);
      const r = await postRpc('ListConversations', [pageToken || null, 200], { pace });
      if (!r.ok) {
        issues.push({ source: 'cloud', position: pageToken, reason: r.error || `HTTP ${r.status}`, status: r.status || null });
        if (r.status === 429) rateLimited = true;
        break;
      }
      if (!Array.isArray(r.json)) {
        issues.push({ source: 'cloud', position: pageToken, reason: 'invalid ListConversations payload', status: r.status || null });
        break;
      }
      const rawConvs = jspbGet(r.json, 1);
      if (rawConvs != null && !Array.isArray(rawConvs)) {
        issues.push({ source: 'cloud', position: pageToken, reason: 'invalid ListConversations rows', status: r.status || null });
        break;
      }
      if (Array.isArray(rawConvs)) {
        for (const item of rawConvs) {
          const parsed = parseSummary(item, projects);
          if (!parsed || seenIds.has(parsed.id)) continue;
          seenIds.add(parsed.id);
          chats.push(parsed);
          (window.__antigravityMeta ??= {})[parsed.id] = parsed;
        }
      }
      const nextTok = jspbStr(jspbGet(r.json, 2));
      if (!nextTok) break;
      pageToken = nextTok;
      if (page === 199) {
        issues.push({ source: 'cloud', position: pageToken, reason: 'page cap 200 reached with another page pending', status: null });
      }
    }

    return { chats, complete: issues.length === 0, issues, rateLimited, sources: { cloud: chats.length } };
  };

  window.antigravityAuth = async () => {
    const uid = getUserId();
    const r = await postRpc('GetUserProfile', []);
    if (!r.ok) {
      return { signed_in: false, status: r.status || 401, user_id: null, error: r.error || null };
    }
    // Never include email from GetUserProfile; expose only the non-email numeric ID from <ga-root>.
    return { signed_in: true, status: r.status || 200, user_id: uid };
  };

  window.exportAntigravity = async (items, { dryRun = false, bundle = false, gap = 1500 } = {}) => {
    const pace = (window.__pace ??= { gap, floor: gap, streak: 0, waits: 0 });
    const save = async (blob, filename) => {
      if (typeof window.__exportSink === 'function') { await window.__exportSink(blob, filename); return; }
      if (bundle) { (window.__bundle ??= []).push({ filename, blob }); return; }
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = filename;
      document.body.appendChild(a); a.click(); a.remove();
      await sleep(800);
    };

    const userId = getUserId();
    const metaMap = (window.__antigravityMeta ??= {});
    const needsMeta = items.some(({ id }) => {
      const n = normalizeConvId(id);
      return n.id && !n.isLocalRc && !metaMap[n.id];
    });
    if (needsMeta && !window.__antigravityMetaLoaded) {
      try {
        await window.antigravityList();
        window.__antigravityMetaLoaded = true;
      } catch (_) { }
    }
    const projects = window.__antigravityProjects || (await window.antigravityProjects());
    const summary = [];

    for (const { id, name, relation } of items) {
      if (++pace.streak >= (pace.every || 50)) {
        pace.gap = pace.step ? Math.max(pace.gap - pace.step, pace.floor) : Math.max(pace.gap * 0.8, pace.floor);
        pace.streak = 0;
      }
      const wait = pace.gap + Math.random() * (pace.jitter || 0) - (Date.now() - (pace.last ?? 0));
      if (wait > 0) await sleep(wait);
      pace.last = Date.now();

      const norm = normalizeConvId(id);
      const cid = norm.id;
      if (!cid || norm.isLocalRc) {
        summary.push({ id: norm.rawId || cid, error: 'local Remote Control conversation (rc~); only cloud Remote Agent runs are exported' });
        continue;
      }
      const meta = metaMap[cid] || {};
      const rpcId = meta.raw_id || (norm.rawId !== cid ? norm.rawId : cid);

      const responses = [];
      let pageToken = '';
      let fetchError = null;
      let useShortPayload = false;
      const seenTokens = new Set();

      for (let page = 0; page < 100; page++) {
        if (seenTokens.has(pageToken)) {
          fetchError = 'repeated GetConversation pagination cursor';
          break;
        }
        seenTokens.add(pageToken);
        const makePayload = (shortForm) => (shortForm ? (pageToken ? [rpcId, pageToken] : [rpcId]) : [rpcId, pageToken || null, 500, null, 3]);
        // Request FULL verbosity (3); if server rejects with 400, persist compact payload across remaining pages.
        let r = await postRpc('GetConversation', makePayload(useShortPayload), { pace });
        if (!r.ok && r.status === 400 && !useShortPayload) {
          useShortPayload = true;
          r = await postRpc('GetConversation', makePayload(true), { pace });
        }
        if (r.status === 429) return [...summary, { id: cid, error: 'HTTP 429' }];
        if (!r.ok) { fetchError = r.error || `HTTP ${r.status}`; break; }
        responses.push(r.json);
        const nextTok = jspbStr(jspbGet(r.json, 3));
        if (!nextTok) break;
        if (page === 99) {
          fetchError = 'GetConversation page cap 100 reached with another page pending';
          break;
        }
        pageToken = nextTok;
      }

      if (fetchError) { summary.push({ id: cid, error: fetchError }); continue; }
      const parsed = parseConversationUpdates(cid, responses);
      if (parsed.parentConversationId) {
        summary.push({ id: cid, error: 'subagent conversation excluded' });
        continue;
      }
      const messages = parsed.messages;
      if (!messages.length) { summary.push({ id: cid, error: 'no visible messages parsed' }); continue; }
      if (!messages.some(m => m.role === 'user')) { summary.push({ id: cid, error: 'no human user messages parsed' }); continue; }

      const projectId = meta.project_id || parsed.metaProjectId || null;
      const project = meta.project || (projectId && projects[projectId]) || null;
      const createdAt = messages.find(m => m.created_at)?.created_at || meta.created_at || parsed.metaCreatedAt || null;
      const updatedAt = [...messages].reverse().find(m => m.created_at)?.created_at || meta.updated_at || createdAt;
      const title = meta.title || (messages.find(m => m.role === 'user')?.text || '').split('\n')[0].slice(0, 80) || 'Untitled';
      const artifacts = parsed.artifacts;

      const conversation = {
        title,
        id: cid,
        url: `https://antigravity.google.com/remote/${cid}`,
        source: 'Antigravity',
        project,
        project_id: projectId,
        user: { id: userId },
        branch_of: meta.fork_parent || null,
        relation: relation ?? null,
        created_at: createdAt,
        updated_at: updatedAt,
        message_count: messages.length,
        artifact_count: artifacts.length,
      };
      if (rpcId && rpcId !== cid) conversation.resource_name = rpcId;
      if (parsed.modelDisplayName) conversation.model = parsed.modelDisplayName;

      const json = JSON.stringify({ conversation, messages, artifacts }, null, 2);
      const row = {
        file: `${name}.json`,
        id: cid,
        title,
        messages: messages.length,
        chars: json.length,
        artifacts: artifacts.map(a => `${a.kind}:${a.title}`),
        extra_files: [],
        upload_errors: [],
      };
      if (!dryRun) {
        await save(new Blob([json], { type: 'application/json' }), `${name}.json`);
      }
      summary.push(row);
    }
    return summary;
  };

  // Read-only structural probe (returns redacted shape only: counts, IDs, timestamps, step types; never message text or secrets).
  window.inspectAntigravity = async (sampleId = null) => {
    const auth = await window.antigravityAuth();
    if (!auth.signed_in) return { ...auth, has_api_key: Boolean(window.__antigravityApiKey) };
    const listed = await window.antigravityList();
    const targetId = sampleId || listed.chats[0]?.id || null;
    let sample = null;
    if (targetId) {
      const r = await postRpc('GetConversation', [targetId, null, 500, null, 3], { pace: window.__pace || null });
      if (r.ok) {
        const parsed = parseConversationUpdates(targetId, [r.json]);
        const update = jspbGet(r.json, 2);
        const steps = jspbGet(jspbGet(jspbGet(update, 7), 1), 2) || [];
        const typeCounts = {};
        for (const s of steps) {
          const t = String(jspbNum(jspbGet(s, 1)));
          typeCounts[t] = (typeCounts[t] || 0) + 1;
        }
        sample = {
          id: targetId,
          status: r.status,
          step_count: parsed.stepCount,
          step_type_counts: typeCounts,
          parsed_messages: parsed.messages.length,
          missing_timestamps: parsed.messages.filter(m => !m.created_at).length,
          artifact_count: parsed.artifacts.length,
          has_next_page_token: Boolean(jspbStr(jspbGet(r.json, 3))),
          model: parsed.modelDisplayName,
        };
      } else {
        sample = { id: targetId, status: r.status, error: r.error };
      }
    }
    return {
      signed_in: true,
      user_id: auth.user_id,
      auth_mode: window.__antigravityAuthMode || null,
      has_api_key: Boolean(window.__antigravityApiKey),
      project_count: Object.keys(window.__antigravityProjects || {}).length,
      cloud_chat_count: listed.chats.length,
      listing_complete: listed.complete,
      listing_issues: listed.issues,
      sample,
    };
  };

  window.__antigravityExportHelpers = {
    jspbGet,
    jspbStr,
    jspbBool,
    jspbNum,
    tsIso,
    normalizeConvId,
    parseSummary,
    extractUserText,
    extractUserAttachments,
    extractAskQuestionAnswer,
    parseConversationUpdates,
  };
})();
