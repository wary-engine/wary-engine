// MAIN-world runner harness for Wary Chat Export Bridge.
// Reuses exportChatGPT / exportClaude / bulkList / bulkStart verbatim and streams
// output files in 384 KiB chunks to the isolated-world relay (no <a download> prompts).
// Session cookies and ChatGPT bearer tokens never leave this page.
(() => {
  const CHUNK_BYTES = 384 * 1024;
  const ACK_TIMEOUT_MS = 60000;

  const sha256Hex = async (bytes) => {
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
  };

  const bytesToBase64 = (bytes) => {
    let bin = '';
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      bin += String.fromCharCode(...bytes.subarray(i, i + step));
    }
    return btoa(bin);
  };

  const createSink = (jobId, nonce) => {
    let seq = 0;
    const pending = new Map();

    const onAck = (event) => {
      if (event.source !== window || event.origin !== location.origin) return;
      const d = event.data;
      if (!d || d.__waryChatExport !== nonce || d.direction !== 'to_page' || d.type !== 'file_ack') return;
      const key = `${d.transfer_id}:${d.chunk_index}`;
      const waiter = pending.get(key);
      if (!waiter) return;
      pending.delete(key);
      clearTimeout(waiter.timer);
      if (d.ok) waiter.resolve();
      else waiter.reject(new Error(d.error || 'native bridge write failed'));
    };
    window.addEventListener('message', onAck);

    const sendChunk = (payload) => new Promise((resolve, reject) => {
      const key = `${payload.transfer_id}:${payload.chunk_index}`;
      const timer = setTimeout(() => {
        pending.delete(key);
        reject(new Error(`bridge ack timeout on ${payload.filename} chunk ${payload.chunk_index}`));
      }, ACK_TIMEOUT_MS);
      pending.set(key, { resolve, reject, timer });
      window.postMessage({
        __waryChatExport: nonce,
        direction: 'to_ext',
        type: 'file_chunk',
        job_id: jobId,
        ...payload,
      }, location.origin);
    });

    const sink = async (blob, filename) => {
      const ab = await blob.arrayBuffer();
      const bytes = new Uint8Array(ab);
      const digest = await sha256Hex(bytes);
      const transferId = `${jobId}-${++seq}`;
      const totalChunks = Math.max(1, Math.ceil(bytes.length / CHUNK_BYTES));
      for (let i = 0; i < totalChunks; i++) {
        const slice = bytes.subarray(i * CHUNK_BYTES, Math.min(bytes.length, (i + 1) * CHUNK_BYTES));
        await sendChunk({
          transfer_id: transferId,
          filename,
          chunk_index: i,
          total_chunks: totalChunks,
          size: bytes.length,
          sha256: digest,
          b64: bytesToBase64(slice),
        });
      }
    };

    const emit = (type, extra) => {
      window.postMessage({
        __waryChatExport: nonce,
        direction: 'to_ext',
        type,
        job_id: jobId,
        ...extra,
      }, location.origin);
    };

    const cleanup = () => {
      window.removeEventListener('message', onAck);
      for (const [, w] of pending) {
        clearTimeout(w.timer);
        w.reject(new Error('export sink closed'));
      }
      pending.clear();
    };

    return { sink, emit, cleanup };
  };

  let activeCleanup = null;

  const resetActiveSink = () => {
    window.__exportSink = null;
    window.__onExportProgress = null;
    if (typeof activeCleanup === 'function') {
      try { activeCleanup(); } catch (_) { }
      activeCleanup = null;
    }
  };

  const applyPace = (pace) => {
    if (!pace || typeof pace !== 'object') return;
    window.__pace = {
      gap: Number(pace.gap ?? 0),
      floor: Number(pace.floor ?? pace.gap ?? 0),
      jitter: Number(pace.jitter ?? 0),
      slowOn429: Boolean(pace.slowOn429 ?? false),
      streak: 0,
      waits: 0,
    };
  };

  window.__waryRunner = {
    async checkAuth(site) {
      if (site === 'chatgpt') {
        const r = await fetch('/api/auth/session');
        if (!r.ok) return { site, signed_in: false, status: r.status, user_id: null };
        const d = await r.json().catch(() => ({}));
        return {
          site,
          signed_in: Boolean(d?.accessToken),
          status: r.status,
          user_id: d?.user?.id ?? null,
        };
      }
      if (site === 'muse') {
        if (typeof window.museAuth !== 'function') throw new Error('muse.js not loaded');
        return { site: 'muse', ...(await window.museAuth()) };
      }
      if (site === 'antigravity') {
        if (typeof window.antigravityAuth !== 'function') throw new Error('antigravity.js not loaded');
        return { site: 'antigravity', ...(await window.antigravityAuth()) };
      }
      if (site === 'gemini') {
        const wiz = window.WIZ_global_data || {};
        const signedIn = Boolean(wiz.SNlM0e);
        return {
          site: 'gemini',
          signed_in: signedIn,
          status: signedIn ? 200 : 401,
          user_id: wiz.S06Grb ? String(wiz.S06Grb) : null,
        };
      }
      const r = await fetch('/api/organizations');
      if (!r.ok) return { site: 'claude', signed_in: false, status: r.status, user_id: null };
      const orgs = await r.json().catch(() => null);
      const signedIn = Array.isArray(orgs) && orgs.length > 0;
      let userId = null;
      if (signedIn) {
        const acc = await fetch('/api/account').then(x => (x.ok ? x.json() : null)).catch(() => null);
        userId = acc?.uuid ?? null;
      }
      return {
        site: 'claude',
        signed_in: signedIn,
        status: r.status,
        org_count: signedIn ? orgs.length : 0,
        user_id: userId,
      };
    },

    async listChats({ site, skip = [], updatedSince = null, jobId = null, nonce = null, saveListing = false, listingName = null } = {}) {
      if (typeof window.bulkList !== 'function') throw new Error('bulk.js not loaded');
      const result = await window.bulkList({ skip, updatedSince });
      if (saveListing && jobId && nonce && window.__bulkAll) {
        resetActiveSink();
        const { sink, cleanup } = createSink(jobId, nonce);
        try {
          const fname = listingName || `_listing-${window.__bulkAll.site}-${window.__bulkAll.listed_at.slice(0, 10)}.json`;
          await sink(new Blob([JSON.stringify(window.__bulkAll, null, 1)], { type: 'application/json' }), fname);
          result.listing_file = fname;
        } finally {
          cleanup();
        }
      }
      return {
        result,
        items_preview: (window.__bulk?.items || []).slice(0, 50),
        item_count: (window.__bulk?.items || []).length,
      };
    },

    async exportItems({ site, items = [], dryRun = false, pace = null, jobId = null, nonce = null } = {}) {
      const fn = site === 'chatgpt' ? window.exportChatGPT : site === 'gemini' ? window.exportGemini : site === 'muse' ? window.exportMuse : site === 'antigravity' ? window.exportAntigravity : window.exportClaude;
      if (typeof fn !== 'function') throw new Error(`${site}.js not loaded`);
      if (pace) applyPace(pace);
      resetActiveSink();
      if (!dryRun && jobId && nonce) {
        const { sink, cleanup } = createSink(jobId, nonce);
        window.__exportSink = sink;
        activeCleanup = cleanup;
      }
      try {
        const rows = await fn(items, { dryRun: Boolean(dryRun), bundle: false });
        return { rows };
      } finally {
        resetActiveSink();
      }
    },

    async startBulk({ site, skip = [], updatedSince = null, listing = null, pace = null, maxChats = null, jobId, nonce } = {}) {
      if (maxChats != null && (!Number.isInteger(maxChats) || maxChats < 0)) {
        return { error: 'maxChats must be a nonnegative integer' };
      }
      if (typeof window.bulkList !== 'function' || typeof window.bulkStart !== 'function') {
        throw new Error('bulk.js not loaded');
      }
      if (window.__bulk?.running) {
        return { error: 'export already running', status: window.bulkStatus() };
      }
      if (pace) applyPace(pace);
      const listResult = await window.bulkList({ skip, updatedSince });
      if (listResult?.error) return { error: listResult.error, list_result: listResult };
      if (maxChats != null && window.__bulk) {
        window.__bulk.items = window.__bulk.items.slice(0, maxChats);
      }

      resetActiveSink();
      const { sink, emit, cleanup } = createSink(jobId, nonce);
      window.__exportSink = sink;
      window.__onExportProgress = (st) => emit('progress', { status: st });
      activeCleanup = cleanup;

      const startOpts = { flushEvery: 0 };
      if (listing) startOpts.listing = listing;
      const started = window.bulkStart(startOpts);

      if (window.__bulkPromise && typeof window.__bulkPromise.then === 'function') {
        window.__bulkPromise.then(() => {
          const finalPayload = {
            status: window.bulkStatus(),
            errors: window.__bulk?.errors || [],
            warns: window.__bulk?.warns || [],
            listing_file: window.__bulk?.listingQueued ?? null,
            listed_at: window.__bulkAll?.listed_at ?? null,
            listing_complete: window.__bulkAll?.complete ?? null,
            listing_issues: window.__bulkAll?.issues ?? [],
            found: window.__bulkAll?.chats?.length ?? 0,
          };
          emit('bulk_done', { payload: finalPayload });
        }).finally(() => {
          resetActiveSink();
        });
      } else {
        resetActiveSink();
      }

      return {
        started,
        list_result: listResult,
        status: window.bulkStatus(),
      };
    },

    getBulkStatus() {
      if (typeof window.bulkStatus !== 'function') return { loaded: false };
      return {
        loaded: true,
        status: window.bulkStatus(),
        errors: window.__bulk?.errors || [],
        warns: window.__bulk?.warns || [],
        listing_file: window.__bulk?.listingQueued ?? null,
        listed_at: window.__bulkAll?.listed_at ?? null,
      };
    },

    stopBulk() {
      if (typeof window.bulkStop !== 'function') return { ok: false, error: 'bulk.js not loaded' };
      return { ok: true, status: window.bulkStop() };
    },
  };
})();
