// Whole-account export. Paste after claude.js, chatgpt.js, gemini.js, muse.js, or antigravity.js, in the matching site's tab.
//   await bulkList()                 -> enumerates every chat, auto-names files, returns counts per source
//   await bulkList({skip: [...]})    -> same, minus chats already on disk (pass their 8-char id prefixes)
//   await bulkList({updatedSince})   -> incremental: only chats created or updated after that ISO time
//                                       (use the START of the previous run, so nothing updated mid-run is missed)
//   bulkStart()                      -> starts the export in the background and returns at once; the site's full
//                                       chat list (window.__bulkAll) rides in the first part as _listing-<site>-<date>.json
//   bulkStatus()                     -> progress, errors and the current pacing; poll this, never await bulkStart
//   await flushBundle('name.jsonl')  -> saves everything collected so far as ONE download, then empties it
// Files are bundled rather than downloaded one by one: the in-app browser asks where to save each
// download, which is unworkable at hundreds of chats. Split bundles locally with unbundle.py.
// File stems: <kebab-title, 60 chars>-<first 8 of id>, prefixed chatgpt- for ChatGPT, so titles never collide.
window.bulkList = async ({ skip = [], updatedSince = null } = {}) => {
  const site = location.hostname.includes('chatgpt') ? 'chatgpt' : location.hostname.includes('gemini') ? 'gemini' : location.hostname.includes('muse') ? 'muse' : location.hostname.includes('antigravity') ? 'antigravity' : 'claude';
  const kebab = s => (s || 'untitled').toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'untitled';
  const found = new Map();
  if (window.__bulk?.running) return { error: 'export already running' };
  window.__bulk = null;
  window.__bulkAll = null;
  let since = null;
  if (updatedSince != null) {
    since = typeof updatedSince === 'string' ? Date.parse(updatedSince) : NaN;
    if (!Number.isFinite(since)) return { error: 'updatedSince must be a valid ISO timestamp' };
  }
  const listedAt = new Date().toISOString();
  const sources = {};
  const issues = [];
  let rateLimited = false;

  const read = async (url, opts) => {
    const r = await fetch(url, opts);
    if (!r.ok) throw Object.assign(new Error(`HTTP ${r.status}`), { status: r.status });
    return r.json();
  };
  const rows = value => {
    if (!Array.isArray(value)) throw new Error('invalid listing page');
    return value;
  };
  const add = (label, id, title, updated) => {
    if (!id || typeof id !== 'string') throw new Error('missing conversation id');
    sources[label] ??= 0;
    if (!found.has(id)) {
      found.set(id, {title, updated});
      sources[label]++;
    }
  };
  // Walking a source ends only on its terminal page. Keep the stopping position with every partial list.
  const pages = async (source, first, cap, visit) => {
    const seen = new Set();
    let position = first;
    try {
      while (!rateLimited) {
        if (seen.has(position)) throw new Error('repeated pagination position');
        if (seen.size === cap) throw new Error(`page cap ${cap} reached with another page pending`);
        seen.add(position);
        position = await visit(position);
        if (position == null || position === '') break;
      }
    } catch (e) {
      issues.push({ source, position, reason: e.message, status: e.status ?? null });
      if (e.status === 429) rateLimited = true;
    }
  };
  const offsets = async (label, getPage, idOf, remember) => {
    const seenPages = new Set();
    sources[label] ??= 0;
    await pages(label, 0, Infinity, async offset => {
      const page = await getPage(offset);
      const items = rows(Array.isArray(page) ? page : page.items ?? page.data);
      for (const c of items) remember(c);
      const advertisedMore = page.has_more === true || (Number.isInteger(page.total) && offset + items.length < page.total);
      if (items.length < 100 && !advertisedMore) return null;
      if (!items.length) throw new Error('empty page before advertised end');
      const signature = JSON.stringify(items.map(idOf));
      if (seenPages.has(signature)) throw new Error('repeated results at a new offset');
      seenPages.add(signature);
      return offset + items.length;
    });
  };
  const nextCursor = page => {
    if (page.has_more === true && (page.cursor == null || page.cursor === '')) throw new Error('missing next cursor');
    return page.cursor;
  };

  try {
    if (site === 'claude') {
      for (const o of rows(await read('/api/organizations'))) {
        if (rateLimited) break;
        const label = o.name || o.uuid;
        await offsets(label, offset => read(`/api/organizations/${o.uuid}/chat_conversations?limit=100&offset=${offset}`),
                      c => c.uuid, c => add(label, c.uuid, c.name, c.updated_at));
      }
    } else if (site === 'muse') {
      // sessions.list returns every session (main + side chats) in one response; no pagination.
      if (typeof window.museSessions !== 'function') throw new Error('muse.js not loaded');
      for (const s of rows(await window.museSessions())) {
        add(s.is_primary ? 'main' : (s.archived ? 'archived' : 'threads'), s.session_id, s.title ?? null, s.updated_at ?? s.created_at ?? null);
      }
    } else if (site === 'antigravity') {
      if (typeof window.antigravityList !== 'function') throw new Error('antigravity.js not loaded');
      const listed = await window.antigravityList();
      for (const issue of listed.issues || []) issues.push(issue);
      if (listed.rateLimited) rateLimited = true;
      for (const c of rows(listed.chats || [])) {
        add(c.archived ? 'archived' : 'cloud', c.id, c.title ?? null, c.updated_at ?? c.created_at ?? null);
      }
    } else if (site === 'gemini') {
      const wiz = window.WIZ_global_data || {};
      const at = wiz.SNlM0e || null;
      if (!at) throw new Error('not logged in to gemini.google.com');
      const bl = wiz.cfb2h || '';
      const fsid = wiz.FdrFJe || '';
      const uMatch = location.pathname.match(/^(\/u\/\d+)/);
      const basePath = uMatch ? uMatch[1] : '';
      let reqSeq = Math.floor(Math.random() * 90000) + 10000;
      const postMaZiqc = async (cursor) => {
        reqSeq += 100000;
        const qs = new URLSearchParams({
          rpcids: 'MaZiqc',
          'source-path': location.pathname || '/app',
          ...(bl ? { bl } : {}),
          ...(fsid ? { 'f.sid': fsid } : {}),
          hl: 'en',
          _reqid: String(reqSeq),
          rt: 'c',
        });
        const body = new URLSearchParams({
          'f.req': JSON.stringify([[['MaZiqc', JSON.stringify([50, cursor || null, [0, null, 1]]), null, 'generic']]]),
          at,
        });
        const r = await fetch(`${basePath}/_/BardChatUi/data/batchexecute?${qs}`, {
          method: 'POST',
          credentials: 'include',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
          body: body.toString(),
        });
        if (!r.ok) throw Object.assign(new Error(`HTTP ${r.status}`), { status: r.status });
        const cleaned = (await r.text()).replace(/^\)\]\}'\s*\n?/, '');
        for (const line of cleaned.split('\n')) {
          const tr = line.trim();
          if (!tr || tr[0] !== '[') continue;
          let parsed = null;
          try { parsed = JSON.parse(tr); } catch (_) { continue; }
          if (!Array.isArray(parsed)) continue;
          for (const it of parsed) {
            if (Array.isArray(it) && it[0] === 'wrb.fr' && it[1] === 'MaZiqc' && typeof it[2] === 'string') {
              return JSON.parse(it[2]);
            }
          }
        }
        throw new Error('empty MaZiqc response');
      };
      const pickTs = (entry) => {
        if (Array.isArray(entry[5]) && typeof entry[5][0] === 'number' && entry[5][0] > 1_600_000_000) {
          return entry[5][0] + (typeof entry[5][1] === 'number' ? entry[5][1] / 1e9 : 0);
        }
        for (const el of entry) {
          if (Array.isArray(el) && typeof el[0] === 'number' && el[0] > 1_600_000_000 && el[0] < 4_000_000_000) {
            return el[0] + (typeof el[1] === 'number' ? el[1] / 1e9 : 0);
          }
        }
        return null;
      };
      await pages('main', null, 200, async cursor => {
        const frame = await postMaZiqc(cursor);
        // Live MaZiqc shape (verified 2026-11-24): [null, nextCursor, [[c_id, title, ..., [sec, nanos]], ...]]
        const list = Array.isArray(frame?.[2]) ? frame[2] : (Array.isArray(frame?.[0]) ? frame[0] : []);
        for (const entry of list) {
          if (!Array.isArray(entry) || typeof entry[0] !== 'string') continue;
          const cid = entry[0].replace(/^c_/, '');
          const title = typeof entry[1] === 'string' ? entry[1] : null;
          const updated = pickTs(entry);
          add('main', cid, title, updated);
          (window.__geminiTitles ??= {})[cid] = title;
          (window.__geminiMeta ??= {})[cid] = {
            title,
            updated_at: updated ? new Date(updated * 1000).toISOString() : null,
          };
        }
        const nextCur = typeof frame?.[1] === 'string' && frame[1] ? frame[1] : null;
        return nextCur;
      });
    } else {
      const tok = (await read('/api/auth/session')).accessToken;
      if (!tok) throw new Error('not logged in to chatgpt.com');
      const H = { headers: { Authorization: `Bearer ${tok}` } };
      for (const archived of [false, true]) {
        const label = archived ? 'archived' : 'main';
        await offsets(label, offset => read(`/backend-api/conversations?offset=${offset}&limit=100&order=updated&is_archived=${archived}`, H),
                      c => c.id, c => add(label, c.id, c.title, c.update_time));
      }
      // Project chats are not all in the main list. The sidebar and each project have independent cursors.
      const gizmos = new Set();
      await pages('project sidebar', null, 50, async cursor => {
        const page = await read(`/backend-api/gizmos/snorlax/sidebar?conversations_per_gizmo=0${cursor == null ? '' : '&cursor=' + encodeURIComponent(cursor)}`, H);
        for (const it of rows(page.items)) {
          const gz = it.gizmo?.gizmo ?? it.gizmo;
          if (gz?.id) {
            gizmos.add(gz.id);
            (window.__projectNames ??= {})[gz.id] = gz.display?.name ?? null;
          }
        }
        return nextCursor(page);
      });
      for (const g of gizmos) {
        if (rateLimited) break;
        await pages('project ' + g, 0, 100, async cursor => {
          const page = await read(`/backend-api/gizmos/${g}/conversations?cursor=${encodeURIComponent(cursor)}`, H);
          for (const c of rows(page.items)) add('projects', c.id, c.title, c.update_time);
          return nextCursor(page);
        });
      }
      sources.project_count = gizmos.size;
    }
  } catch (e) {
    issues.push({ source: site, reason: e.message, status: e.status ?? null });
    if (e.status === 429) rateLimited = true;
  }

  // Update times come as ISO strings (Claude) or epoch seconds or ISO strings (ChatGPT).
  const ms = t => (t == null ? null : typeof t === 'number' ? (t < 1e12 ? t * 1000 : t) : Date.parse(t));
  const skipSet = new Set(skip);
  const all = [...found].map(([id, c]) => ({
    id, name: `${site === 'chatgpt' ? 'chatgpt-' : site === 'gemini' ? 'gemini-' : site === 'muse' ? 'muse-' : site === 'antigravity' ? 'antigravity-' : ''}${kebab(c.title)}-${id.slice(0, 8)}`, relation: null, updated: ms(c.updated),
  }));
  const fresh = since == null ? all : all.filter(i => i.updated == null || i.updated > since);
  const items = fresh.filter(i => !skipSet.has(i.id.slice(0, 8))).map(({ updated, ...i }) => i);
  const complete = issues.length === 0;
  window.__bulkAll = { site, listed_at: listedAt, complete, issues, sources, chats: all.map(({ id, name, updated }) => ({ id, name, updated: Number.isFinite(updated) ? new Date(updated).toISOString() : null })) };
  window.__bulk = { site, items, next: 0, written: 0, messages: 0, errors: [], warns: [], running: false, done: false, listingRateLimited: rateLimited };
  return { site, listed_at: listedAt, complete, issues, found: all.length, unchanged: all.length - fresh.length, skipped: fresh.length - items.length, to_export: items.length, sources };
};

// One chat per exporter call, so progress is visible and a stuck chat holds up nothing else.
// A persistent 429 stops at the current chat. A later bulkStart() resumes from that chat.
// flushEvery: save a bundle part every N chats, so a closed tab loses at most N. Each part is one
// save prompt in the in-app browser, so keep N large enough to avoid excessive save prompts.
// The last part is saved when the run ends. bulkStop() ends the run after the current chat.
// listing: file name for the full chat list (default _listing-<site>-<UTC date of the list>.json). It is added
// once per bulkList, so a run with nothing to export still saves one small part holding the list.
window.bulkStart = ({ flushEvery = 100, prefix = `${window.__bulk?.site}-bundle`, listing } = {}) => {
  const b = window.__bulk;
  if (!b) return { error: 'run bulkList() first' };
  if (b.running) return { error: 'already running' };
  const all = window.__bulkAll;
  const sink = typeof window.__exportSink === 'function' ? window.__exportSink : null;
  let pendingListing = null;
  if (all && !b.listingQueued) {
    listing ??= `_listing-${all.site}-${all.listed_at.slice(0, 10)}.json`;
    const listingBlob = new Blob([JSON.stringify(all, null, 1)], { type: 'application/json' });
    if (sink) pendingListing = { filename: listing, blob: listingBlob };
    else (window.__bundle ??= []).push({ filename: listing, blob: listingBlob });
    b.listingQueued = listing;
  }
  const run = b.site === 'chatgpt' ? exportChatGPT : b.site === 'gemini' ? exportGemini : b.site === 'muse' ? exportMuse : b.site === 'antigravity' ? exportAntigravity : exportClaude;
  b.running = true; b.done = false; b.stop = b.listingRateLimited; b.rateLimited = b.listingRateLimited;
  b.part ??= 0; b.sinceFlush = 0;
  const flush = () => flushBundle(`${prefix}-part${++b.part}.jsonl`);
  window.__bulkPromise = (async () => {
    try {
      if (pendingListing) await sink(pendingListing.blob, pendingListing.filename);
      while (b.next < b.items.length && !b.stop) {
        const item = b.items[b.next];
        const [row] = await run([item], { bundle: !sink });
        if (row.error === 'HTTP 429') {
          b.rateLimited = true; b.stop = true;
          break;
        }
        if (row.error) b.errors.push(`${row.id}: ${row.error}`);
        else {
          b.written++; b.messages += row.messages;
          for (const a of row.artifacts) if (/\(.*\)$/.test(a)) b.warns.push(`${row.file}: ${a}`);
          for (const u of row.upload_errors || []) b.warns.push(`${row.file}: ${u}`);
          if (!sink && flushEvery && ++b.sinceFlush >= flushEvery) { await flush(); b.sinceFlush = 0; }
        }
        b.next++; b.lastAt = new Date().toISOString();
        if (typeof window.__onExportProgress === 'function') {
          try { window.__onExportProgress(bulkStatus()); } catch (e) { }
        }
      }
      b.done = !b.stop;
    } catch (e) { b.crash = e.message; }
    if (!sink && (window.__bundle || []).length) await flush();
    b.running = false;
    if (typeof window.__onExportProgress === 'function') {
      try { window.__onExportProgress(bulkStatus()); } catch (e) { }
    }
  })();
  return { started: b.items.length - b.next, flushEvery: sink ? 0 : flushEvery, streaming: !!sink, listing: b.listingQueued ?? null };
};

window.bulkStop = () => { if (window.__bulk) window.__bulk.stop = true; return bulkStatus(); };

window.bulkStatus = () => {
  const b = window.__bulk || {};
  return {
    next: b.next, total: b.items?.length, written: b.written, messages: b.messages,
    errors: b.errors?.length, warns: b.warns?.length, bundled: (window.__bundle || []).length,
    gap_ms: window.__pace?.gap, waits_429: window.__pace?.waits, last: b.lastAt ?? null,
    running: b.running, done: b.done, crash: b.crash ?? null, parts_saved: b.part ?? 0,
    listing_complete: window.__bulkAll?.complete, listing_issues: window.__bulkAll?.issues,
    rate_limited: b.rateLimited ?? b.listingRateLimited,
  };
};

// Bundle format: JSON Lines of {filename, text} or {filename, b64}; unbundle.py writes them back out.
window.flushBundle = async (fname) => {
  const lines = [];
  for (const { filename, blob } of window.__bundle || []) {
    // Text only when the bytes are UTF-8; a side file with a text-looking type but other bytes travels as b64.
    let text = null;
    if (/\.json$/i.test(filename) || /^text\/|json/.test(blob.type)) {
      try { text = new TextDecoder('utf-8', { fatal: true }).decode(await blob.arrayBuffer()); } catch (e) { }
    }
    if (text != null) lines.push(JSON.stringify({ filename, text }));
    else {
      const b64 = await new Promise(r => { const fr = new FileReader(); fr.onload = () => r(fr.result.split(',')[1]); fr.readAsDataURL(blob); });
      lines.push(JSON.stringify({ filename, b64 }));
    }
  }
  // Each part stays in window.__parts until it is confirmed on disk: an unanswered or dismissed save
  // prompt otherwise loses it silently. saveAgain(fname) re-offers it; forgetPart(fname) frees it.
  const part = new Blob([lines.join('\n')], { type: 'application/x-ndjson' });
  (window.__parts ??= {})[fname] = part;
  saveAgain(fname);
  window.__bundle = [];
  return { files: lines.length, bytes: part.size };
};

window.saveAgain = (fname) => {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(window.__parts[fname]);
  a.download = fname; document.body.appendChild(a); a.click(); a.remove();
  return fname;
};

window.forgetPart = (fname) => { delete window.__parts?.[fname]; return Object.keys(window.__parts || {}); };
