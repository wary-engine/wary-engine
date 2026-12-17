// Export gemini.google.com conversations to flat JSON. Run in a signed-in gemini.google.com tab.
// Paste this whole file, then call:
//   await exportGemini([{id: '<hex id from /app/...>', name: 'gemini-file-stem', relation: null}])
// Uses Gemini's internal batchexecute RPCs (MaZiqc for listing, hNvQHb for conversation turns)
// with the page's own WIZ_global_data CSRF token; tokens and cookies never leave the page.
// {bundle: true} collects files in window.__bundle instead of downloading each (see bulk.js flushBundle).
// When window.__exportSink is set, streams files directly to the local bridge (no Save As prompt).
window.exportGemini = async (items, { dryRun = false, bundle = false, gap = 2500 } = {}) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const pace = (window.__pace ??= { gap, floor: gap, streak: 0, waits: 0 });
  const save = async (blob, filename) => {
    if (typeof window.__exportSink === 'function') { await window.__exportSink(blob, filename); return; }
    if (bundle) { (window.__bundle ??= []).push({ filename, blob }); return; }
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    await new Promise(r => setTimeout(r, 800));
  };

  const wiz = window.WIZ_global_data || {};
  const at = wiz.SNlM0e || null;
  if (!at) return items.map(({ id }) => ({ id, error: 'not logged in to gemini.google.com' }));
  const bl = wiz.cfb2h || '';
  const fsid = wiz.FdrFJe || '';
  const userId = wiz.S06Grb ? String(wiz.S06Grb) : null;  // obfuscated Google account id only, never email
  const uMatch = location.pathname.match(/^(\/u\/\d+)/);
  const basePath = uMatch ? uMatch[1] : '';
  let reqSeq = Math.floor(Math.random() * 90000) + 10000;

  const parseBatchExecute = (rawText, rpcid) => {
    const cleaned = String(rawText || '').replace(/^\)\]\}'\s*\n?/, '');
    const frames = [];
    for (const line of cleaned.split('\n')) {
      const trimmed = line.trim();
      if (!trimmed || trimmed[0] !== '[') continue;
      let parsed = null;
      try { parsed = JSON.parse(trimmed); } catch (_) { continue; }
      if (!Array.isArray(parsed)) continue;
      for (const item of parsed) {
        if (Array.isArray(item) && item[0] === 'wrb.fr' && item[1] === rpcid && typeof item[2] === 'string') {
          try { frames.push(JSON.parse(item[2])); } catch (_) { }
        }
      }
    }
    return frames;
  };

  const postRpc = async (rpcid, payload) => {
    reqSeq += 100000;
    const qs = new URLSearchParams({
      rpcids: rpcid,
      'source-path': location.pathname || '/app',
      ...(bl ? { bl } : {}),
      ...(fsid ? { 'f.sid': fsid } : {}),
      hl: 'en',
      _reqid: String(reqSeq),
      rt: 'c',
    });
    const body = new URLSearchParams({
      'f.req': JSON.stringify([[[rpcid, JSON.stringify(payload), null, 'generic']]]),
      at,
    });
    for (let i = 0; ; i++) {
      const r = await fetch(`${basePath}/_/BardChatUi/data/batchexecute?${qs}`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
        body: body.toString(),
      });
      if (r.status !== 429 || i >= 8) return r;
      pace.waits++; pace.streak = 0;
      pace.gap = Math.min(Math.max(pace.gap, 1000) * 2, 60000);
      if (pace.slowOn429) Object.assign(pace, { gap: 60000, floor: 60000, jitter: 10000, slowOn429: false });
      const ra = Number(r.headers.get('retry-after'));
      await sleep(ra > 0 ? ra * 1000 : Math.min(60000 * 2 ** i, 600000));
    }
  };

  // Expose helper for bulk.js & read-only inspector so RPC parsing lives in one place.
  window.__geminiRpc = {
    postRpc,
    parseBatchExecute,
    userId,
    basePath,
    hasAuth: Boolean(at),
  };

  const toIso = (val) => {
    if (Array.isArray(val) && typeof val[0] === 'number' && val[0] > 1_500_000_000 && val[0] < 4_000_000_000) {
      const ms = val[0] * 1000 + (typeof val[1] === 'number' ? Math.floor(val[1] / 1e6) : 0);
      return new Date(ms).toISOString();
    }
    if (typeof val === 'number' && val > 1_500_000_000 && val < 4_000_000_000) {
      return new Date(val * 1000).toISOString();
    }
    if (typeof val === 'number' && val > 1_500_000_000_000 && val < 4_000_000_000_000) {
      return new Date(val).toISOString();
    }
    return null;
  };

  // Locate server-supplied [epoch_seconds, nanos] tuple inside a turn node without fabricating time.
  const findNativeTimestamp = (node, depth = 0) => {
    if (!node || typeof node !== 'object' || depth > 5) return null;
    if (Array.isArray(node)) {
      if (node.length === 2 && typeof node[0] === 'number' && typeof node[1] === 'number'
          && node[0] > 1_600_000_000 && node[0] < 4_000_000_000 && node[1] >= 0 && node[1] < 1_000_000_000) {
        return toIso(node);
      }
      for (let i = node.length - 1; i >= 0; i--) {
        const hit = findNativeTimestamp(node[i], depth + 1);
        if (hit) return hit;
      }
    }
    return null;
  };

  const extractTurn = (turn) => {
    if (!Array.isArray(turn)) return null;
    // Standard Gemini hNvQHb turn layout:
    // turn[0] = [conversationId ("c_..."), responseId ("r_...")]
    // turn[2] = [ [userPromptParts...], ..., attachments? ]
    // turn[3] = [ [ [candidateId ("rc_..."), [responseTextParts...], ...], ... ], ... ]
    // turn[4] or trailing tuple = [epoch_seconds, nanos]
    const ids = Array.isArray(turn[0]) ? turn[0] : [];
    const responseId = typeof ids[1] === 'string' ? ids[1] : (typeof turn[0] === 'string' ? turn[0] : null);

    // User text
    let userText = '';
    const userBlock = turn[2];
    if (Array.isArray(userBlock)) {
      if (Array.isArray(userBlock[0])) {
        userText = userBlock[0].filter(p => typeof p === 'string').join('\n\n');
      } else if (typeof userBlock[0] === 'string') {
        userText = userBlock[0];
      }
    }

    // Active model candidate text + candidate id (turn[3][3] names the selected rc_ candidate when multiple exist)
    let candidateId = null;
    let modelText = '';
    const modelBlock = turn[3];
    if (Array.isArray(modelBlock) && Array.isArray(modelBlock[0]) && modelBlock[0].length) {
      const selectedId = typeof modelBlock[3] === 'string' ? modelBlock[3] : null;
      const cand = (selectedId && modelBlock[0].find(c => Array.isArray(c) && c[0] === selectedId)) || modelBlock[0][0];
      if (Array.isArray(cand)) {
        if (typeof cand[0] === 'string') candidateId = cand[0];
        if (Array.isArray(cand[1])) {
          modelText = cand[1].filter(p => typeof p === 'string').join('\n\n');
        } else if (typeof cand[1] === 'string') {
          modelText = cand[1];
        }
      }
    }

    const nativeTs = toIso(turn[4]) || findNativeTimestamp(turn);
    return { responseId, candidateId, userText, modelText, nativeTs };
  };

  const cleanConvId = (id) => String(id || '').replace(/^c_/, '');
  const titleMap = window.__geminiTitles || {};
  const metaMap = window.__geminiMeta || {};
  const summary = [];

  for (const { id, name, relation } of items) {
    if (++pace.streak >= (pace.every || 50)) {
      pace.gap = pace.step ? Math.max(pace.gap - pace.step, pace.floor) : Math.max(pace.gap * 0.8, pace.floor);
      pace.streak = 0;
    }
    const wait = pace.gap + Math.random() * (pace.jitter || 0) - (Date.now() - (pace.last ?? 0));
    if (wait > 0) await sleep(wait);
    pace.last = Date.now();

    const cid = cleanConvId(id);
    const rpcId = `c_${cid}`;
    const rawTurns = [];
    let cursor = null;
    let fetchError = null;
    const seenCursors = new Set();

    for (let pageIdx = 0; pageIdx < 100; pageIdx++) {
      const r = await postRpc('hNvQHb', [rpcId, 100, cursor, 1, [0], [4], null, 1]);
      if (r.status === 429) return [...summary, { id: cid, error: 'HTTP 429' }];
      if (!r.ok) { fetchError = `HTTP ${r.status}`; break; }
      const frames = parseBatchExecute(await r.text(), 'hNvQHb');
      if (!frames.length || !Array.isArray(frames[0])) {
        if (pageIdx === 0) fetchError = 'empty or unrecognized hNvQHb response';
        break;
      }
      const root = frames[0];
      const pageTurns = Array.isArray(root[0]) ? root[0] : [];
      for (const t of pageTurns) rawTurns.push(t);
      const nextCur = typeof root[1] === 'string' && root[1] ? root[1] : null;
      if (!nextCur || seenCursors.has(nextCur)) break;
      seenCursors.add(nextCur);
      cursor = nextCur;
    }

    if (fetchError) { summary.push({ id: cid, error: fetchError }); continue; }
    if (!rawTurns.length) { summary.push({ id: cid, error: 'no turns returned' }); continue; }

    // hNvQHb returns turns newest-first; sort chronologically by native timestamp when present, else reverse.
    const parsed = rawTurns.map(extractTurn).filter(Boolean);
    const hasTimes = parsed.some(t => t.nativeTs);
    if (hasTimes && parsed.length > 1) {
      const firstTs = parsed.find(t => t.nativeTs)?.nativeTs;
      const lastTs = [...parsed].reverse().find(t => t.nativeTs)?.nativeTs;
      if (firstTs && lastTs && firstTs > lastTs) parsed.reverse();
    } else {
      parsed.reverse();
    }

    const meta = metaMap[cid] || {};
    const messages = [];
    let prevId = null;
    for (let idx = 0; idx < parsed.length; idx++) {
      const t = parsed[idx];
      const baseTurnId = t.responseId || `${cid}:turn-${idx}`;
      const ts = t.nativeTs || null;
      if (t.userText && t.userText.trim()) {
        const uid = `${baseTurnId}:user`;
        messages.push({
          id: uid,
          parent: prevId,
          role: 'user',
          created_at: ts,
          text: t.userText,
        });
        prevId = uid;
      }
      if (t.modelText && t.modelText.trim()) {
        const aid = t.candidateId || `${baseTurnId}:assistant`;
        messages.push({
          id: aid,
          parent: prevId,
          role: 'assistant',
          created_at: ts,
          text: t.modelText,
        });
        prevId = aid;
      }
    }

    if (!messages.length) { summary.push({ id: cid, error: 'no visible messages parsed' }); continue; }
    const createdAt = messages.find(m => m.created_at)?.created_at ?? meta.created_at ?? null;
    const updatedAt = [...messages].reverse().find(m => m.created_at)?.created_at ?? meta.updated_at ?? createdAt;
    const title = titleMap[cid] || meta.title || (messages[0]?.text || '').split('\n')[0].slice(0, 80) || 'Untitled';
    const artifacts = [];

    const json = JSON.stringify({
      conversation: {
        title,
        id: cid,
        url: `https://gemini.google.com/app/${cid}`,
        source: 'Gemini',
        project: meta.gem_name ?? null,
        project_id: meta.gem_id ?? null,
        user: { id: userId },
        relation: relation ?? null,
        created_at: createdAt,
        updated_at: updatedAt,
        message_count: messages.length,
        artifact_count: artifacts.length,
      },
      messages,
      artifacts,
    }, null, 2);

    const row = {
      file: `${name}.json`,
      id: cid,
      title,
      messages: messages.length,
      chars: json.length,
      artifacts: [],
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

// Read-only structural probe (returns redacted shape only: types/lengths/timestamps, never message text).
window.inspectGemini = async () => {
  const wiz = window.WIZ_global_data || {};
  const at = wiz.SNlM0e || null;
  if (!at) return { signed_in: false, has_SNlM0e: false };
  const bl = wiz.cfb2h || '';
  const fsid = wiz.FdrFJe || '';
  const uMatch = location.pathname.match(/^(\/u\/\d+)/);
  const basePath = uMatch ? uMatch[1] : '';
  const redact = (v, depth = 0) => {
    if (v == null || typeof v === 'boolean') return v;
    if (typeof v === 'number') return v;
    if (typeof v === 'string') {
      if (/^(c_|r_|rc_)[0-9a-zA-Z_-]+$/.test(v)) return v;
      return `<str len=${v.length}>`;
    }
    if (Array.isArray(v)) {
      if (depth >= 5) return `<arr len=${v.length}>`;
      return v.slice(0, 12).map(x => redact(x, depth + 1));
    }
    return `<obj keys=${Object.keys(v).slice(0, 6).join(',')}>`;
  };
  const call = async (rpcid, payload) => {
    const qs = new URLSearchParams({
      rpcids: rpcid,
      'source-path': location.pathname || '/app',
      ...(bl ? { bl } : {}),
      ...(fsid ? { 'f.sid': fsid } : {}),
      hl: 'en',
      _reqid: String(Math.floor(Math.random() * 900000) + 100000),
      rt: 'c',
    });
    const body = new URLSearchParams({
      'f.req': JSON.stringify([[[rpcid, JSON.stringify(payload), null, 'generic']]]),
      at,
    });
    const r = await fetch(`${basePath}/_/BardChatUi/data/batchexecute?${qs}`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
      body: body.toString(),
    });
    const text = await r.text();
    const cleaned = text.replace(/^\)\]\}'\s*\n?/, '');
    const frames = [];
    for (const line of cleaned.split('\n')) {
      const tr = line.trim();
      if (!tr || tr[0] !== '[') continue;
      try {
        const arr = JSON.parse(tr);
        if (Array.isArray(arr)) {
          for (const it of arr) {
            if (Array.isArray(it) && it[0] === 'wrb.fr' && it[1] === rpcid && typeof it[2] === 'string') {
              frames.push(JSON.parse(it[2]));
            }
          }
        }
      } catch (_) { }
    }
    return { status: r.status, frame_count: frames.length, first_frame: frames[0] ?? null };
  };

  const listProbe = await call('MaZiqc', [5, null, [0, null, 1]]);
  // Find the first conversation array containing entries starting with "c_" anywhere in first_frame.
  const findConvRows = (node, depth = 0) => {
    if (!Array.isArray(node) || depth > 4) return null;
    if (node.length && Array.isArray(node[0]) && typeof node[0][0] === 'string' && node[0][0].startsWith('c_')) {
      return node;
    }
    for (const child of node) {
      const hit = findConvRows(child, depth + 1);
      if (hit) return hit;
    }
    return null;
  };
  const rows = findConvRows(listProbe.first_frame) || [];
  let sampleConvId = rows.length ? rows[0][0] : null;
  let detailProbe = null;
  if (sampleConvId) {
    const d = await call('hNvQHb', [sampleConvId, 3, null, 1, [0], [4], null, 1]);
    detailProbe = {
      status: d.status,
      frame_count: d.frame_count,
      sample_conv_id: sampleConvId,
      top_lengths: Array.isArray(d.first_frame) ? d.first_frame.map(x => (Array.isArray(x) ? `arr(${x.length})` : typeof x)) : typeof d.first_frame,
      first_frame_shape: redact(d.first_frame),
    };
  }
  return {
    signed_in: true,
    basePath,
    has_bl: Boolean(bl),
    has_fsid: Boolean(fsid),
    has_user_id: Boolean(wiz.S06Grb),
    list_status: listProbe.status,
    list_frame_count: listProbe.frame_count,
    list_top_shape: redact(listProbe.first_frame),
    list_row_count: rows.length,
    list_sample_shapes: rows.slice(0, 2).map(r => redact(r)),
    detail_probe: detailProbe,
  };
};
