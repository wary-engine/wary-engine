// Isolated-world relay between MAIN-world exporter sink and background.js.
// Strict origin + per-job nonce check; never reads cookies, tokens, or unrelated page traffic.
(() => {
  if (typeof window.__waryRelayCleanup === 'function') {
    try { window.__waryRelayCleanup(); } catch (_) { }
  }

  let activeNonce = null;
  let port = null;
  let stopped = false;

  const ensurePort = () => {
    if (port || stopped) return port;
    port = chrome.runtime.connect({ name: 'wary-relay' });
    port.onMessage.addListener((msg) => {
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'init' && typeof msg.nonce === 'string') {
        activeNonce = msg.nonce;
        return;
      }
      if (msg.type === 'file_ack' && activeNonce) {
        window.postMessage({
          __waryChatExport: activeNonce,
          direction: 'to_page',
          type: 'file_ack',
          transfer_id: msg.transfer_id,
          chunk_index: msg.chunk_index,
          ok: Boolean(msg.ok),
          error: msg.error ?? null,
        }, location.origin);
      }
    });
    port.onDisconnect.addListener(() => {
      port = null;
    });
    return port;
  };

  const onWindowMessage = (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const data = event.data;
    if (!data || typeof data !== 'object') return;
    if (!activeNonce || data.__waryChatExport !== activeNonce || data.direction !== 'to_ext') return;
    if (!['file_chunk', 'progress', 'bulk_done'].includes(data.type)) return;
    const p = ensurePort();
    if (!p) return;
    try {
      p.postMessage({
        type: data.type,
        job_id: data.job_id,
        transfer_id: data.transfer_id,
        filename: data.filename,
        chunk_index: data.chunk_index,
        total_chunks: data.total_chunks,
        size: data.size,
        sha256: data.sha256,
        b64: data.b64,
        status: data.status,
        payload: data.payload,
      });
    } catch (e) {
      if (data.type === 'file_chunk') {
        window.postMessage({
          __waryChatExport: activeNonce,
          direction: 'to_page',
          type: 'file_ack',
          transfer_id: data.transfer_id,
          chunk_index: data.chunk_index,
          ok: false,
          error: String(e?.message || e),
        }, location.origin);
      }
    }
  };

  window.addEventListener('message', onWindowMessage);

  const onRuntimeMessage = (msg, _sender, sendResponse) => {
    if (msg && msg.type === 'set_nonce' && typeof msg.nonce === 'string') {
      activeNonce = msg.nonce;
      ensurePort();
      sendResponse({ ok: true });
      return true;
    }
    return false;
  };
  chrome.runtime.onMessage.addListener(onRuntimeMessage);

  window.__waryRelayCleanup = () => {
    stopped = true;
    window.removeEventListener('message', onWindowMessage);
    chrome.runtime.onMessage.removeListener(onRuntimeMessage);
    if (port) {
      try { port.disconnect(); } catch (_) { }
      port = null;
    }
  };
})();
