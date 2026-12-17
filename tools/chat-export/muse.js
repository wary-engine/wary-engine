// Export muse.ai sessions (main chat + side chats) to flat JSON. Run in a signed-in, VISIBLE muse.ai tab:
// Muse renders nothing and opens no gateway in a hidden tab.
//   await exportMuse([{id: '<session uuid>', name: 'muse-file-stem', relation: null}])
//   await museSessions()   -> [{session_id, title, is_primary, is_thread, archived, created_at, updated_at, ...}]
// Muse runs the account's agent in an attested VM reached over an encrypted gateway socket, so there is no
// HTTP API to replay. This uses the page's own gateway client (React context value with sendRequest) and
// its read methods: sessions.list {include_peer_sidechats} and chat.history {limit, transcript_mode,
// session_id, before_seq}. Nothing is sent that the app does not send itself when you scroll a chat back.
// {bundle: true} collects files in window.__bundle; window.__exportSink streams to the local bridge;
// {collect: true} keeps them in window.__museFiles for a harness to read out (no downloads).
(() => {
  const findGateway = () => {
    const k = Object.keys(document).find(x => x.startsWith('__reactContainer$'));
    if (!k) return null;
    let s = document[k]; if (s?.stateNode?.current) s = s.stateNode.current;
    const st = [s]; let n = 0; let fallback = null;
    while (st.length && n++ < 300000) {
      const f = st.pop(); if (!f) continue;
      const v = f.memoizedProps?.value;
      if (v && typeof v === 'object' && typeof v.sendRequest === 'function' && 'isReady' in v && 'gatewayUrl' in v) {
        if (v.isReady) return v;
        fallback ??= v;
      }
      if (f.sibling) st.push(f.sibling); if (f.child) st.push(f.child);
    }
    return fallback;
  };

  const gateway = async (timeoutMs = 20000) => {
    const t0 = Date.now();
    for (;;) {
      // An open gateway keeps working when the tab is later hidden; only the first connect needs it visible.
      const g = findGateway();
      if (g?.isReady) return g;
      if (Date.now() - t0 > timeoutMs) {
        const hidden = document.visibilityState !== 'visible' ? '; the tab is hidden and Muse only connects in a visible tab' : '';
        throw new Error((g ? `gateway not ready (${g.connectionState})` : 'not logged in to muse.ai (no gateway)') + hidden);
      }
      await new Promise(r => setTimeout(r, 500));
    }
  };

  const unwrap = r => (r && typeof r === 'object' && 'ok' in r && 'data' in r) ? (r.ok === false ? Promise.reject(new Error(r.error?.message || 'gateway error')) : r.data) : r;
  const iso = v => {
    if (v == null || v === '') return null;
    if (typeof v === 'number') return new Date(v < 1e12 ? v * 1000 : v).toISOString();
    const t = Date.parse(v); return Number.isFinite(t) ? new Date(t).toISOString() : null;
  };

  window.museOwnerId = () => window.__HATCH_GATEWAY_INIT__?.credentialSession?.ownerId ?? null;  // account id only

  window.museSessions = async () => {
    const g = await gateway();
    const r = await unwrap(await g.sendRequest('sessions.list', { include_peer_sidechats: true }));
    const list = Array.isArray(r) ? r : (r?.sessions ?? r?.items ?? []);
    if (!Array.isArray(list)) throw new Error('unexpected sessions.list shape');
    return list;
  };

  // Page one session back to its first event. The app reads older history with before_seq = oldest seq;
  // when the gateway refuses a page as too large it retries with smaller pages, as the app does.
  const readHistory = async (g, sessionId, pace) => {
    const byId = new Map(); let before = null; let revision = null; let channel = null; let pages = 0;
    const LIMITS = [40, 10, 1];
    for (;;) {
      let page = null, lastErr = null;
      for (const limit of LIMITS) {
        const params = { limit, transcript_mode: 'messages', session_id: sessionId, ...(before == null ? {} : { before_seq: before }) };
        try { page = await unwrap(await g.sendRequest('chat.history', params, { callerReportsResponseTooLarge: true })); break; }
        catch (e) { lastErr = e; if (!/too large|size/i.test(String(e?.message || e))) break; }
      }
      if (!page) throw lastErr || new Error('chat.history failed');
      pages++;
      revision ??= page.transcript_revision ?? null; channel ??= page.channel ?? null;
      const ev = page.chat_events || [];
      for (const e of ev) if (e?.message_id && !byId.has(e.message_id)) byId.set(e.message_id, e);
      const oldest = ev.reduce((m, e) => (typeof e.seq === 'number' && (m == null || e.seq < m) ? e.seq : m), null);
      if (!page.has_more || oldest == null || oldest === before) break;
      before = oldest;
      if (pace?.pageGap) await new Promise(r => setTimeout(r, pace.pageGap));
    }
    const events = [...byId.values()].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
    return { events, revision, channel, pages };
  };

  const toMessage = e => {
    const content = e.payload?.content;
    const text = e.display_text ?? content ?? '';
    const m = {
      id: e.message_id, parent: e.parent_message_id || null, role: e.role,
      created_at: iso(e.occurred_at_ms), text,
      seq: e.seq ?? null, event_name: e.event_name ?? null,
    };
    if (typeof content === 'string' && content !== text) m.content = content;
    if (e.reply_to_message_id) m.reply_to = e.reply_to_message_id;
    if (e.reaction_emoji) m.reaction_emoji = e.reaction_emoji;
    if (e.visibility) m.visibility = e.visibility;
    if (e.transcript_surface) m.transcript_surface = e.transcript_surface;
    if (e.agent_id) m.agent_id = e.agent_id;
    if (e.parent_agent_id) m.parent_agent_id = e.parent_agent_id;
    if (e.display_text_updated_at_ms) m.edited_at = iso(e.display_text_updated_at_ms);
    if (Array.isArray(e.resources) && e.resources.length) m.resources = e.resources;
    return m;
  };

  window.exportMuse = async (items, { dryRun = false, bundle = false, collect = false, gap = 1500 } = {}) => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const pace = (window.__pace ??= { gap, floor: gap, streak: 0, waits: 0 });
    const save = async (blob, filename) => {
      if (typeof window.__exportSink === 'function') { await window.__exportSink(blob, filename); return; }
      if (collect) { (window.__museFiles ??= {})[filename] = await blob.text(); return; }
      if (bundle) { (window.__bundle ??= []).push({ filename, blob }); return; }
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob); a.download = filename;
      document.body.appendChild(a); a.click(); a.remove();
      await sleep(800);
    };

    let g, sessions;
    try { g = await gateway(); sessions = await window.museSessions(); }
    catch (e) { return items.map(({ id }) => ({ id, error: String(e?.message || e) })); }
    const meta = new Map(sessions.map(s => [s.session_id, s]));
    const owner = window.museOwnerId();
    const rows = [];

    for (const { id, name, relation } of items) {
      const wait = pace.gap + Math.random() * (pace.jitter || 0) - (Date.now() - (pace.last ?? 0));
      if (wait > 0) await sleep(wait);
      pace.last = Date.now();
      const s = meta.get(id);
      if (!s) { rows.push({ id, error: 'session not in sessions.list' }); continue; }
      try {
        const { events, revision, channel, pages } = await readHistory(g, id, pace);
        const messages = events.map(toMessage);
        if (!messages.length) { rows.push({ id, error: 'missing messages', title: s.title ?? null }); continue; }
        const conversation = {
          title: s.title ?? null, id, url: s.is_primary ? 'https://muse.ai/' : `https://muse.ai/thread/${id}`,
          source: 'Muse', project: null, project_id: null, relation: relation ?? null,
          created_at: iso(s.created_at), updated_at: iso(s.updated_at),
          message_count: messages.length, artifact_count: 0,
          user: { id: owner },
          is_primary: Boolean(s.is_primary), is_thread: Boolean(s.is_thread), archived: Boolean(s.archived),
          pinned: Boolean(s.pinned), status: s.status ?? null, channel, transcript_revision: revision,
          history_pages: pages,
        };
        const file = `${name}.json`;
        if (!dryRun) {
          const json = JSON.stringify({ conversation, messages, artifacts: [] }, null, 1);
          await save(new Blob([json], { type: 'application/json' }), file);
        }
        rows.push({ id, file, title: s.title ?? null, messages: messages.length, artifacts: [] });
      } catch (e) {
        rows.push({ id, error: String(e?.message || e).slice(0, 300) });
      }
    }
    return rows;
  };

  // Read-only sign-in check used by the bridge runner.
  window.museAuth = async () => {
    try { const g = await gateway(25000); return { signed_in: true, status: 200, user_id: window.museOwnerId(), connection: g.connectionState }; }
    catch (e) { return { signed_in: false, status: 401, user_id: null, error: String(e?.message || e) }; }
  };
})();
