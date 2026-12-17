// Export chatgpt.com conversations to flat JSON. Run in a signed-in chatgpt.com tab.
// Paste this whole file, then on the last line call:
//   await exportChatGPT([{id: '<id from /c/...>', name: 'file-stem', relation: 'related'}])
// Each item triggers one download of <name>.json, plus one <name>__<file> download per
// generated binary file (xlsx, docx, pdf, images). Text files and Deep Research reports
// are embedded in the JSON. Returns a summary per item.
// Pass {dryRun: true} as a second argument to get titles and counts without downloading.
// Uses ChatGPT's undocumented backend API with the page's own session token; the token
// stays inside the page and is never returned.
// projectNames: {project/gizmo id -> project name}, from the sidebar; bulkList() fills window.__projectNames.
// {bundle: true} collects files in window.__bundle instead of downloading each (see bulk.js flushBundle).
// {gap: ms} is the starting pause between chats; 429s raise it (see get below). ChatGPT throttled a
// gapless run after ~200 chats, so the default is 3s.
window.exportChatGPT = async (items, { dryRun = false, bundle = false, gap = 3000, projectNames = window.__projectNames || {} } = {}) => {
  const TEXT_EXT = /\.(md|markdown|txt|csv|tsv|json|jsonl|ya?ml|xml|html?|css|m?js|ts|tsx|jsx|py|sh|ps1|bat|sql|r|toml|ini|cfg|svg|tex|mermaid|log)$/i;
  // A text mime is matched on its whole subtype: Office files (application/vnd.openxmlformats-...) contain
  // "xml" too, and a substring test decoded every docx/xlsx as text and lost its bytes (found 2026-11-06).
  const isText = (path, mime) => TEXT_EXT.test(path || '')
    || /^text\/|^image\/svg\+xml$|^application\/([\w.-]+\+)?(json|xml|javascript|x-javascript|toml|x-toml|yaml|x-yaml|x-sh|sql)$/i.test((mime || '').split(';')[0].trim());
  // Even then, only bytes that decode as UTF-8 go into `content`; anything else is saved beside the JSON as bytes.
  const utf8 = async blob => { try { return new TextDecoder('utf-8', { fatal: true }).decode(await blob.arrayBuffer()); } catch (e) { return null; } };
  const sha256 = async blob => [...new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer()))].map(b => b.toString(16).padStart(2, '0')).join('');
  // Binary side file: the JSON keeps name, mime, size, sha256 and the side-file name, never decoded text.
  const sideFile = async (rec, blob, filename) => { Object.assign(rec, { file: filename, mime: rec.mime ?? (blob.type || null), size: blob.size, sha256: await sha256(blob) }); return { blob, filename }; };
  // Rate limits: a 429 waits (Retry-After, else 60s doubling to 10 min, up to 8 tries) and doubles the
  // gap between chats (max 60s); 50 chats without one ease it back toward the starting gap.
  // window.__pace carries the learned gap across calls.
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const pace = (window.__pace ??= { gap, floor: gap, streak: 0, waits: 0 });
  const get = async (url, opts) => {
    for (let i = 0; ; i++) {
      const r = await fetch(url, opts);
      if (r.status !== 429 || i >= 8) return r;
      pace.waits++; pace.streak = 0;
      // cooldown: stepped backoff policy. A 429 pauses `cooldown` ms, then holds at the failing gap + `bump`.
      if (pace.cooldown) { pace.gap = pace.floor = Math.min(pace.gap + (pace.bump ?? 2000), 60000); pace.lastCooldown = new Date().toISOString(); await sleep(pace.cooldown); continue; }
      pace.gap = Math.min(Math.max(pace.gap, 1000) * 2, 60000);
      // slowOn429: the first 429 drops the run to a regular user's pace for good (1-2 min per chat).
      if (pace.slowOn429) Object.assign(pace, { gap: 60000, floor: 60000, jitter: 10000, slowOn429: false });
      const ra = Number(r.headers.get('retry-after'));
      await sleep(ra > 0 ? ra * 1000 : Math.min(60000 * 2 ** i, 600000));
    }
  };
  const save = async (blob, filename) => {
    if (typeof window.__exportSink === 'function') { await window.__exportSink(blob, filename); return; }
    if (bundle) { (window.__bundle ??= []).push({ filename, blob }); return; }
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    await new Promise(r => setTimeout(r, 800));
  };
  // Deep Research text carries private-use citation markers; swap each for its readable
  // markdown link (content_references[].alt), then drop any marker left over.
  const cleanCitations = (text, refs) => {
    let out = '', cursor = 0;
    for (const ref of [...(refs || [])].filter(r => r.matched_text).sort((a, b) => (a.start_idx ?? 0) - (b.start_idx ?? 0))) {
      const at = text.indexOf(ref.matched_text, cursor);
      if (at < 0) continue;
      out += text.slice(cursor, at) + (ref.alt ?? '');
      cursor = at + ref.matched_text.length;
    }
    // The citation markers are private-use characters U+E200/U+E201. Keep them as \u escapes: raw, they
    // vanish when the script is read and pasted, and the regex then deletes the whole report.
    return (out + text.slice(cursor)).replace(/\ue200[^\ue201]*\ue201/g, '');
  };

  const sessResp = await get('/api/auth/session');
  if (!sessResp.ok) return items.map(({ id }) => ({ id, error: `HTTP ${sessResp.status}` }));
  const sess = await sessResp.json().catch(() => ({}));
  const tok = sess.accessToken;
  if (!tok) return [{ error: 'not logged in to chatgpt.com' }];
  const userId = sess.user?.id ?? null;  // account id only, never the email
  const H = { headers: { Authorization: `Bearer ${tok}` } };
  const download = async url => {
    if (!url) return null;
    try {
      const origin = globalThis.location?.origin || 'https://chatgpt.com';
      const resolved = new URL(url, origin);
      const response = await fetch(resolved, resolved.origin === origin ? H : undefined);
      return response.ok ? await response.blob() : null;
    } catch {
      return null;
    }
  };
  const ts = t => (t ? new Date(t * 1000).toISOString() : null);
  const summary = [];
  for (const { id, name, relation } of items) {
    // Gap is measured from the previous chat, so one-chat-per-call loops (bulk.js) are paced too.
    // Easing: every `every` clean chats, drop the gap by `step` ms (or 20% without one), never below `floor`.
    if (++pace.streak >= (pace.every || 50)) { pace.gap = pace.step ? Math.max(pace.gap - pace.step, pace.floor) : Math.max(pace.gap * 0.8, pace.floor); pace.streak = 0; }
    // jitter: extra random pause per chat, so a long run reads like someone browsing, not a metronome.
    const wait = pace.gap + Math.random() * (pace.jitter || 0) - (Date.now() - (pace.last ?? 0));
    if (wait > 0) await sleep(wait);
    pace.last = Date.now();
    const r = await get(`/backend-api/conversation/${id}`, H);
    if (!r.ok) { summary.push({ id, error: `HTTP ${r.status}` }); continue; }
    // Retention: preserve the exact conversation response BEFORE applying presentation filters.
    // This includes every node/branch and tool record the server returns, not inaccessible data.
    const rawBlob = await r.blob();
    const rawRecord = { kind: 'raw_conversation', title: 'Full ChatGPT conversation response', conversation_id: id };
    if (!dryRun) {
      const rawSide = await sideFile(rawRecord, rawBlob, `${name}__conversation.raw.json`);
      await save(rawSide.blob, rawSide.filename);
    }
    const c = JSON.parse(await rawBlob.text());
    if (!c.mapping || !c.current_node) {
      summary.push({ id, error: 'missing messages or active node', raw_file: rawRecord.file ?? null }); continue;
    }

    // Active branch only: walk current node -> root.
    const chain = [];
    for (let n = c.mapping[c.current_node]; n; n = c.mapping[n.parent]) chain.unshift(n);
    if (!chain.length) { summary.push({ id, error: 'active branch is empty' }); continue; }

    // Visible user/assistant prose only: thoughts, reasoning_recap, code (tool calls) and tool output are dropped.
    // The same walk picks up generated output, tagged with the index of the latest kept message.
    const messages = [];
    const reports = new Map();
    const sandbox = new Map();
    const json_ = v => { if (typeof v !== 'string') return v ?? null; try { return JSON.parse(v); } catch (e) { return null; } };
    let agent = null;
    for (const n of chain) {
      const m = n.message;
      if (!m) continue;
      // A workspace-agent chat hands each user turn to the agent as an assistant message whose text is
      // {"agent_id","message": <the user's words>}. Keep the agent id and name; drop the hand-off, which
      // would otherwise put the user's words in the assistant's mouth.
      const sdk = json_(m.metadata?.chatgpt_sdk);
      if (sdk?.is_custom_agent) {
        const id_ = sdk.custom_agent?.agent_id ?? null;
        const w = Object.values(json_(m.metadata?.view_state)?.widgets || {}).find(x => x?.agent?.id === id_);
        agent ??= { id: id_, name: w?.agent?.name ?? null };
        continue;
      }
      const ws = sdk?.widget_state;
      if (ws) {
        let st = null;
        try { st = JSON.parse(ws); } catch (e) { }
        const rm = st?.report_message;
        const text = (rm?.content?.parts || []).filter(p => typeof p === 'string').join('');
        if (text) reports.set(rm.id, {
          kind: 'deep_research_report', title: text.match(/^#\s+(.+)$/m)?.[1]?.trim() ?? null,
          created_at: ts(rm.create_time), message_index: Math.max(messages.length - 1, 0), status: st.status ?? null,
          content: cleanCitations(text, rm.metadata?.content_references),
        });
      }
      if (!['user', 'assistant'].includes(m.author.role)
        || !['text', 'multimodal_text'].includes(m.content.content_type)
        || m.metadata?.is_visually_hidden_from_conversation) continue;
      const out = {
        id: n.id,                                     // native node ids, as the active-branch walk links them;
        parent: n.parent ?? null,                     // the parent may be a hidden or tool node not exported here
        role: m.author.role,
        created_at: ts(m.create_time),
        text: (m.content.parts || []).filter(p => typeof p === 'string').join('\n\n'),
      };
      const att = (m.metadata?.attachments || []).map(a => ({ id: a.id, name: a.name, type: a.mime_type }));  // id lets uploads be fetched later
      if (att.length) out.attachments = att;
      if (m.metadata?.model_slug) out.model = m.metadata.model_slug;
      if (!out.text.trim() && !out.attachments) continue;
      messages.push(out);
      if (m.author.role === 'assistant') {
        for (const x of out.text.matchAll(/sandbox:(\/mnt\/data\/[^\s)\]"']+)/g)) {
          sandbox.set(JSON.stringify([m.id, x[1]]), { path: x[1], message_id: m.id, message_index: messages.length - 1 });
        }
      }
    }
    if (!messages.length) { summary.push({ id, error: 'no visible messages on active branch' }); continue; }

    // Native ids only. Project chats carry a g-p- gizmo id; any other gizmo id is a custom GPT.
    // A "Branch ·" chat names its source in node metadata; its replayed opening keeps the source's node ids.
    const isProject = String(c.gizmo_id || '').startsWith('g-p-');
    const project_id = isProject ? c.gizmo_id : null;
    const branch_of = chain.map(n => n.message?.metadata?.branching_from_conversation_id).find(Boolean) ?? null;

    // Retention file inventory spans ALL returned nodes, including inactive branches/tool output.
    const allUploads = new Map();
    const canvasIds = new Set();
    const unresolvedPointers = new Set();
    const eachValue = (value, fn, key = '') => {
      fn(value, key);
      if (Array.isArray(value)) value.forEach(v => eachValue(v, fn));
      else if (value && typeof value === 'object') Object.entries(value).forEach(([k, v]) => eachValue(v, fn, k));
    };
    const indexById = new Map(messages.map((m, i) => [m.id, i]));
    for (const node of Object.values(c.mapping)) {
      const m = node?.message;
      if (!m) continue;
      for (const a of m.metadata?.attachments || []) {
        if (a.id) allUploads.set(a.id, { id: a.id, title: a.name || a.id, mime: a.mime_type ?? null, message_id: m.id, message_index: indexById.get(node.id) ?? null });
      }
      eachValue({ content: m.content, metadata: m.metadata }, (value, key) => {
        if (typeof value !== 'string') return;
        if (['textdoc_id', 'canvas_id'].includes(key)) canvasIds.add(value);
        for (const match of value.matchAll(/sandbox:(\/mnt\/data\/[^\s)\]"']+)/g)) {
          const k = JSON.stringify([m.id, match[1]]);
          if (!sandbox.has(k)) sandbox.set(k, { path: match[1], message_id: m.id, message_index: indexById.get(node.id) ?? null });
        }
        if (key === 'asset_pointer') {
          if (/^file-service:\/\/file-[A-Za-z0-9_-]+$/.test(value)) {
            const fid = value.slice('file-service://'.length);
            if (!allUploads.has(fid)) allUploads.set(fid, { id: fid, title: fid, mime: null, message_id: m.id, message_index: indexById.get(node.id) ?? null });
          } else unresolvedPointers.add(value);
        }
      });
    }

    const artifacts = [...(dryRun ? [] : [rawRecord]), ...reports.values()];
    const binaries = [];
    for (const f of sandbox.values()) {
      const path = f.path;
      const base = path.split('/').pop();
      const art = { kind: 'file', path, title: base, mime: null, message_id: f.message_id, message_index: f.message_index };
      if (!dryRun) {
        const meta = await get(`/backend-api/conversation/${id}/interpreter/download?message_id=${f.message_id}&sandbox_path=${encodeURIComponent(path)}`, H)
          .then(r => r.ok ? r.json() : null).catch(() => null);
        const blob = await download(meta?.download_url);
        art.mime = meta?.mime_type ?? null;
        if (!blob) art.error = 'not retrievable (sandbox file expired or link broken)';
        else {
          const text = isText(path, art.mime) ? await utf8(blob) : null;
          if (text != null) art.content = text;
          // Preserve exact original bytes even when a readable text copy is embedded.
          // Full source identity prevents same-named outputs from different messages colliding.
          const identity = (await sha256(new Blob([JSON.stringify([f.message_id, path])]))).slice(0, 20);
          binaries.push(await sideFile(art, blob, `${name}__${identity}-${base.replace(/[\\/:*?"<>|]/g, '_')}`));
        }
      }
      artifacts.push(art);
    }
    // Uploads (documents and images) are fetched by file id and saved beside the JSON as
    // <name>__upload-<id8>-<filename>; one the site no longer serves keeps its metadata plus `error`.
    for (const a of allUploads.values()) {
      a.kind = 'upload';
      if (dryRun) { artifacts.push(a); continue; }
      const meta = await get(`/backend-api/files/${a.id}/download`, H).then(r => r.ok ? r.json() : null).catch(() => null);
      const blob = await download(meta?.download_url);
      if (!blob) a.error = `upload not retrievable${meta?.error_code ? ` (${meta.error_code})` : ''}`;
      else {
        const identity = (await sha256(new Blob([a.id]))).slice(0, 20);
        binaries.push(await sideFile(a, blob, `${name}__upload-${identity}-${a.title.replace(/[\\/:*?"<>|]/g, '_')}`));
      }
      artifacts.push(a);
      for (const m of messages) for (const visible of m.attachments || []) {
        if (visible.id === a.id) Object.assign(visible, a);
      }
    }
    artifacts.sort((a, b) => a.message_index - b.message_index);

    const json = JSON.stringify({
      conversation: {
        title: c.title, id, url: `https://chatgpt.com/c/${id}`, source: 'ChatGPT',
        project: project_id ? (projectNames[project_id] ?? null) : null, project_id,
        user: { id: userId },
        gizmo_id: isProject ? null : (c.gizmo_id ?? null), agent_id: agent?.id ?? null, agent_name: agent?.name ?? null,
        branch_of, relation: relation ?? null,
        capture: { raw_response: rawRecord.file ?? null, returned_nodes: Object.keys(c.mapping).length, file_scope: 'all returned branches', canvas_ids: [...canvasIds], unresolved_asset_pointers: [...unresolvedPointers], project_context_requires_separate_capture: Boolean(project_id) },
        created_at: ts(c.create_time), updated_at: ts(c.update_time),
        message_count: messages.length, artifact_count: artifacts.length,
      },
      messages,
      artifacts,
    }, null, 2);

    const row = {
      file: `${name}.json`, id, title: c.title, messages: messages.length, chars: json.length,
      artifacts: artifacts.map(a => `${a.kind}: ${a.title}${a.error ? ' (' + a.error + ')' : ''}`),
      extra_files: [...(rawRecord.file ? [rawRecord.file] : []), ...binaries.map(b => b.filename)],
      upload_errors: messages.flatMap(m => (m.attachments || []).filter(a => a.error).map(a => `upload ${a.name}: ${a.error}`)),
    };
    if (!dryRun) {
      for (const b of binaries) await save(b.blob, b.filename);
      await save(new Blob([json], { type: 'application/json' }), `${name}.json`);
    }
    summary.push(row);
  }
  return summary;
};
