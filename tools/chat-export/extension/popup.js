const statusEl = document.getElementById('status');
const errEl = document.getElementById('errorRow');
const incognitoStatusEl = document.getElementById('incognitoStatus');
const incognitoActionEl = document.getElementById('incognitoAction');
const incognitoBtn = document.getElementById('incognitoBtn');
const extIdEl = document.getElementById('extId');
const copyBtn = document.getElementById('copyBtn');
const reconnectBtn = document.getElementById('reconnectBtn');

function render(info) {
  if (!info) return;
  extIdEl.textContent = info.extension_id || '-';
  if (info.connected) {
    statusEl.textContent = 'Connected';
    statusEl.className = 'badge ok';
    errEl.style.display = 'none';
  } else {
    statusEl.textContent = 'Disconnected';
    statusEl.className = 'badge err';
    errEl.textContent = info.last_error ? `Host: ${info.last_error}` : 'Run install_bridge.py to register host.';
    errEl.style.display = 'block';
  }
  if (info.incognito_allowed === true) {
    incognitoStatusEl.textContent = 'Allowed';
    incognitoStatusEl.className = 'badge ok';
    incognitoActionEl.style.display = 'none';
  } else if (info.incognito_allowed === false) {
    incognitoStatusEl.textContent = 'Disabled';
    incognitoStatusEl.className = 'badge warn';
    incognitoActionEl.style.display = 'block';
  }
}

chrome.runtime.sendMessage({ type: 'popup_status' }, render);

incognitoBtn.addEventListener('click', () => {
  chrome.runtime.sendMessage({ type: 'popup_open_incognito' }, () => {
    window.close();
  });
});

copyBtn.addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(extIdEl.textContent);
    copyBtn.textContent = 'Copied';
    setTimeout(() => { copyBtn.textContent = 'Copy ID'; }, 1200);
  } catch (_) { }
});

reconnectBtn.addEventListener('click', () => {
  statusEl.textContent = 'Connecting...';
  chrome.runtime.sendMessage({ type: 'popup_reconnect' }, render);
});
