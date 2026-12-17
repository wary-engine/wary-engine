// Export claude.ai conversations to flat JSON. Run in a signed-in claude.ai tab.
// Paste this whole file, then on the last line call:
//   await exportClaude([{id: '<uuid from /chat/...>', name: 'file-stem', relation: 'related'}])
// Each item triggers one download of <name>.json, plus one <name>__<file> download per
// generated binary file (docx, xlsx, pdf, images). Text files are embedded in the JSON.
// Returns a summary per item.
// Pass {dryRun: true} as a second argument to get titles and counts without downloading.
// Uses claude.ai's undocumented internal API; if a fetch 404s, the shape has changed.
// {bundle: true} collects files in window.__bundle instead of downloading each (see bulk.js flushBundle).
// {gap: ms} is the starting pause between chats; 429s raise it (see get below).
window.exportClaude = async (items, { dryRun = false, bundle = false, gap = 0 } = {}) => {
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

  const limited = id => ({ id, error: 'HTTP 429' });
  const orgResponse = await get('/api/organizations');
  if (orgResponse.status === 429) return [limited(items[0]?.id)];
  if (!orgResponse.ok) return items.map(({id}) => ({id, error: `HTTP ${orgResponse.status}`}));
  const orgs = await orgResponse.json();
  // Account id of the signed-in user: an id only, never the email. Endpoint not yet verified on a signed-in tab.
  const account = await get('/api/account').catch(() => null);
  if (account?.status === 429) return [limited(items[0]?.id)];
  const userId = account?.ok ? (await account.json().catch(() => null))?.uuid ?? null : null;
  const summary = [];
  for (const { id, name, relation } of items) {
    // Gap is measured from the previous chat, so one-chat-per-call loops (bulk.js) are paced too.
    // Easing: every `every` clean chats, drop the gap by `step` ms (or 20% without one), never below `floor`.
    if (++pace.streak >= (pace.every || 50)) { pace.gap = pace.step ? Math.max(pace.gap - pace.step, pace.floor) : Math.max(pace.gap * 0.8, pace.floor); pace.streak = 0; }
    // jitter: extra random pause per chat, so a long run reads like someone browsing, not a metronome.
    const wait = pace.gap + Math.random() * (pace.jitter || 0) - (Date.now() - (pace.last ?? 0));
    if (wait > 0) await sleep(wait);
    pace.last = Date.now();
    let conv, org, orgName;
    for (const o of orgs) {
      const r = await get(`/api/organizations/${o.uuid}/chat_conversations/${id}?tree=True&rendering_mode=messages&render_all_tools=true`);
      if (r.status === 429) return [...summary, limited(id)];
      if (r.ok) { conv = await r.json(); org = o.uuid; orgName = o.name; break; }
    }
    if (!conv) { summary.push({ id, error: 'not found in any org' }); continue; }
    if (!Array.isArray(conv.chat_messages) || !conv.current_leaf_message_uuid) {
      summary.push({ id, error: 'missing messages or active leaf' }); continue;
    }

    let project = null;
    if (conv.project_uuid) {
      const projectResponse = await get(`/api/organizations/${org}/projects/${conv.project_uuid}`);
      if (projectResponse.status === 429) return [...summary, limited(id)];
      const p = projectResponse.ok ? await projectResponse.json() : null;
      project = p?.name ?? null;
    }

    // Active branch only: walk current leaf -> root.
    const byId = Object.fromEntries(conv.chat_messages.map(m => [m.uuid, m]));
    const chain = [];
    for (let cur = byId[conv.current_leaf_message_uuid]; cur; cur = byId[cur.parent_message_uuid]) chain.unshift(cur);
    if (!chain.length) { summary.push({ id, error: 'active branch is empty' }); continue; }

    // Text blocks only: thinking, tool_use and tool_result are dropped.
    const messages = chain.map(m => {
      const out = {
        id: m.uuid,                                   // native ids: Wary Engine anchors identity and branches on them
        parent: m.parent_message_uuid ?? null,
        role: m.sender === 'human' ? 'user' : 'assistant',
        created_at: m.created_at,
        text: (m.content || []).filter(b => b.type === 'text').map(b => b.text).join('\n\n') || m.text || '',
      };
      const att = [
        ...(m.attachments || []).map(a => ({ name: a.file_name, type: a.file_type, content: a.extracted_content })),
        ...(m.files || []).map(f => ({ id: f.file_uuid, name: f.file_name, type: f.file_kind, path: f.path, preview: f.preview_asset?.url ?? f.preview_url })),
      ];
      if (att.length) out.attachments = att;
      return out;
    });
    if (!messages.length) { summary.push({ id, error: 'no messages on active branch' }); continue; }

    // Generated output. messages[] is 1:1 with chain, so message_index is the chain index.
    // Output files: final state of each path (later edits win), fetched after the walk.
    // Legacy artifacts: rebuilt from create/rewrite/update commands. Drafts and published links as-is.
    const files = new Map();
    const legacy = new Map();
    const artifacts = [];
    chain.forEach((m, i) => {
      for (const b of m.content || []) {
        if (b.type === 'tool_result' && b.name === 'present_files') {
          for (const x of b.content || []) if (x.type === 'local_resource') files.set(x.file_path, { message_index: i, title: x.name, mime: x.mime_type });
        }
        if (b.type !== 'tool_use') continue;
        const inp = b.input || {};
        if (b.name === 'create_file' && (inp.path || '').startsWith('/mnt/user-data/outputs/') && !files.has(inp.path)) {
          files.set(inp.path, { message_index: i, title: null, mime: null });
        } else if (b.name === 'artifacts' && inp.id) {
          const cur = legacy.get(inp.id) || { kind: 'artifact', id: inp.id, content: '' };
          if (inp.command === 'update' && inp.old_str != null) {
            const at = cur.content.indexOf(inp.old_str);
            if (at >= 0) cur.content = cur.content.slice(0, at) + (inp.new_str ?? '') + cur.content.slice(at + inp.old_str.length);
          } else if (inp.content != null) cur.content = inp.content;
          Object.assign(cur, { title: inp.title ?? cur.title ?? null, type: inp.type ?? cur.type ?? null, language: inp.language ?? cur.language ?? null, message_index: i });
          legacy.set(inp.id, cur);
        } else if (b.name === 'message_compose_v1') {
          artifacts.push({ kind: 'draft_message', title: inp.summary_title ?? null, draft_kind: inp.kind ?? null, message_index: i, content: inp.variants });
        } else if (b.name === 'Artifact' && inp.url) {
          artifacts.push({ kind: 'published_artifact', url: inp.url, action: inp.action ?? null, message_index: i });
        }
      }
    });
    artifacts.push(...legacy.values());

    const binaries = [];
    for (const [path, f] of files) {
      const base = path.split('/').pop();
      const art = { kind: 'file', path, title: f.title ?? base, mime: f.mime, message_index: f.message_index };
      if (!dryRun) {
        const r = await get(`/api/organizations/${org}/conversations/${conv.uuid}/wiggle/download-file?path=${encodeURIComponent(path)}`);
        if (r.status === 429) return [...summary, limited(id)];
        if (!r.ok) art.error = `not retrievable (HTTP ${r.status})`;
        else {
          const blob = await r.blob();
          const text = isText(path, f.mime) ? await utf8(blob) : null;
          if (text != null) art.content = text;
          else binaries.push(await sideFile(art, blob, `${name}__${base}`));
        }
      }
      artifacts.push(art);
    }
    // Uploads (files[], not text attachments, whose extracted text is already in `content`) are saved beside
    // the JSON as <name>__upload-<id8>-<filename>: by sandbox path when the record has one, else its preview
    // asset. One the site no longer serves keeps its metadata plus `error`.
    for (const m of messages) for (const a of m.attachments || []) {
      const { path, preview } = a;
      delete a.path; delete a.preview;
      if (dryRun || !a.id || a.content != null) continue;
      const url = path ? `/api/organizations/${org}/conversations/${conv.uuid}/wiggle/download-file?path=${encodeURIComponent(path)}` : preview;
      const r = url ? await get(url).catch(() => null) : null;
      if (r?.status === 429) return [...summary, limited(id)];
      if (!r?.ok) { a.error = `upload not retrievable${r ? ` (HTTP ${r.status})` : ''}`; continue; }
      binaries.push(await sideFile(a, await r.blob(), `${name}__upload-${a.id.slice(-8)}-${(a.name || 'file').replace(/[\\/:*?"<>|]/g, '_')}`));
    }
    artifacts.sort((a, b) => a.message_index - b.message_index);

    const json = JSON.stringify({
      conversation: {
        title: conv.name, id: conv.uuid, url: `https://claude.ai/chat/${conv.uuid}`, source: 'Claude',
        project, project_id: conv.project_uuid ?? null, org: { uuid: org, name: orgName ?? null },
        user: { id: userId },
        relation: relation ?? null,
        created_at: conv.created_at, updated_at: conv.updated_at,
        message_count: messages.length, artifact_count: artifacts.length,
      },
      messages,
      artifacts,
    }, null, 2);

    const row = {
      file: `${name}.json`, id: conv.uuid, title: conv.name, project, messages: messages.length, chars: json.length,
      artifacts: artifacts.map(a => `${a.kind}: ${a.title ?? a.url ?? a.id}${a.error ? ' (' + a.error + ')' : ''}`),
      extra_files: binaries.map(b => b.filename),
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
