const { contextBridge, ipcRenderer, webFrame } = require('electron');

contextBridge.exposeInMainWorld('electronAPI', {
  // ── Window Controls ──────────────────────────────────────────────
  setZoomFactor: (factor) => webFrame.setZoomFactor(factor),
  setIgnoreMouseEvents: (ignore, options) => {
    ipcRenderer.send('set-ignore-mouse-events', ignore, options);
  },
  resizeWindow: (width, height, position, reposition, x = null, y = null) => {
    ipcRenderer.send('resize-window', width, height, position, reposition, x, y);
  },
  closeApp: () => ipcRenderer.send('close-app'),
  minimizeApp: () => ipcRenderer.send('minimize-app'),
  quitApp: () => ipcRenderer.send('quit-app'),
  moveWindow: (x, y) => ipcRenderer.send('move-window', x, y),
  moveWindowDelta: (dx, dy) => ipcRenderer.send('move-window', dx, dy),
  moveWindowAbsolute: (x, y) => ipcRenderer.send('move-window-absolute', x, y),
  setWindowOpacity: (opacity) => ipcRenderer.send('set-window-opacity', opacity),
  setFocusable: (focusable) => ipcRenderer.send('set-focusable', focusable),
  // Route keyboard to the webContents WITHOUT making Electron the active OS window.
  // Use this instead of setFocusable(true) during live toolbar mode so background apps don't blur.
  focusWebContents: () => ipcRenderer.send('focus-webcontents'),
  setAlwaysOnTop: (level) => ipcRenderer.send('set-always-on-top', level),
  setStealthMode: (enabled) => ipcRenderer.send('set-stealth-mode', enabled),
  setContentProtection: (enable) => ipcRenderer.send('set-content-protection', enable),
  launchToolbar: (config) => ipcRenderer.send('launch-toolbar', config),
  registerGlobalShortcuts: (shortcuts) => ipcRenderer.send('register-global-shortcuts', shortcuts),
  onGlobalShortcutTriggered: (cb) => ipcRenderer.on('global-shortcut-triggered', (_, action) => cb(action)),
  setStealthTyping: (active, bounds) => ipcRenderer.send('set-stealth-typing', active, bounds),
  onStealthKeyInput: (cb) => ipcRenderer.on('stealth-key-input', (_, data) => cb(data)),
  onStealthTypingState: (cb) => ipcRenderer.on('stealth-typing-state', (_, data) => cb(data)),
  readClipboardText: () => ipcRenderer.invoke('read-clipboard-text'),
  writeClipboardText: (text) => ipcRenderer.send('write-clipboard-text', text),

  // ── Device / Media / Native Transcription ──────────────────────────
  getDesktopSources: () => ipcRenderer.invoke('get-desktop-sources'),
  startTranscription: (config) => ipcRenderer.send('start-transcription', config),
  sendAudioChunk: (buffer, captureTs) => ipcRenderer.send('send-audio-chunk', buffer, captureTs),
  stopTranscription: () => ipcRenderer.send('stop-transcription'),
  // Mic on its own socket (issue #69): mic = "You", speaker socket = interviewer(s)
  startMicTranscription: (config) => ipcRenderer.send('start-mic-transcription', config),
  sendMicAudioChunk: (buffer, captureTs) => ipcRenderer.send('send-mic-audio-chunk', buffer, captureTs),
  stopMicTranscription: () => ipcRenderer.send('stop-mic-transcription'),
  onMicTranscriptionStatus: (cb) => ipcRenderer.on('mic-transcription-status', (_, data) => cb(data)),
  onTranscriptChunk: (cb) => ipcRenderer.on('transcription-chunk', (_, data) => cb(data)),
  onTranscriptionStatus: (cb) => ipcRenderer.on('transcription-status', (_, data) => cb(data)),
  removeTranscriptionListeners: () => {
    ipcRenderer.removeAllListeners('transcription-chunk');
    ipcRenderer.removeAllListeners('transcription-status');
    ipcRenderer.removeAllListeners('mic-transcription-status');
  },

  // ── Offline mode (direct API calls — used when no backend URL set) ─
  queryGemini: (prompt, base64Image) => ipcRenderer.invoke('query-gemini', prompt, base64Image),
  takeScreenshot: () => ipcRenderer.invoke('take-screenshot'),

  // ── Backend mode (hosted SaaS) ─────────────────────────────────────
  getBackendUrl: () => ipcRenderer.invoke('get-backend-url'),
  warmBackendConnection: () => ipcRenderer.invoke('warm-backend-connection'),

  // Create a new session on the backend → returns { session_id, user_id, token }
  createBackendSession: (userId, config) => ipcRenderer.invoke('create-backend-session', userId, config),

  // Send the answer request to the backend (4-layer memory prompt built server-side)
  queryBackend: (payload) => ipcRenderer.invoke('query-backend', payload),
  //  payload: { full_transcript, manual_question?, last_offset, token }

  // Streaming version — chunks arrive via onAnswerChunk / onAnswerStreamEnd / onAnswerStreamError
  queryBackendStream: (payload) => ipcRenderer.invoke('query-backend-stream', payload),
  onAnswerStreamFirst: (cb) => ipcRenderer.on('answer-stream-first', (_, data) => cb(data)),
  onAnswerChunk: (cb) => ipcRenderer.on('answer-stream-chunk', (_, data) => cb(data)),
  onAnswerStreamEnd: (cb) => ipcRenderer.on('answer-stream-end', (_, data) => cb(data)),
  onAnswerStreamError: (cb) => ipcRenderer.on('answer-stream-error', (_, data) => cb(data)),
  removeAnswerStreamListeners: () => {
    ipcRenderer.removeAllListeners('answer-stream-first');
    ipcRenderer.removeAllListeners('answer-stream-chunk');
    ipcRenderer.removeAllListeners('answer-stream-end');
    ipcRenderer.removeAllListeners('answer-stream-error');
  },

  // L4 context management
  getL4Context: () => ipcRenderer.invoke('get-l4-context'),
  saveL4Context: (data) => ipcRenderer.invoke('save-l4-context', data),
  //  data: { resume?, job_description?, code_context? }

  getSavedBounds: () => ipcRenderer.invoke('get-saved-bounds'),
  restoreSavedBounds: () => ipcRenderer.invoke('restore-saved-bounds'),
  saveWindowBounds: (bounds) => ipcRenderer.invoke('save-window-bounds', bounds),
  onWindowMoved: (cb) => ipcRenderer.on('window-moved', (_, data) => cb(data)),

  // Update a session on the backend (e.g. save duration and complete status)
  updateBackendSession: (sessionId, data) => ipcRenderer.invoke('update-backend-session', sessionId, data),

  // Save a transcript block to the backend database
  saveTranscriptBlock: (sessionId, data) => ipcRenderer.invoke('save-transcript-block', sessionId, data),

  // Upload and solve screenshot on the backend
  solveScreenshotBackend: (payload) => ipcRenderer.invoke('solve-screenshot-backend', payload),

  // Reset session memory (new meeting)
  resetSessionMemory: (token) => ipcRenderer.invoke('reset-session-memory', token),

  // ── Web Authentication & Account Sync Handlers ───────────────────
  openExternalUrl: (url) => ipcRenderer.send('open-external-url', url),
  onSyncCredentials: (cb) => ipcRenderer.on('sync-credentials', (_, data) => cb(data)),
  getUserAccount: () => ipcRenderer.invoke('get-user-account'),
  updateUserTokens: (tokens) => ipcRenderer.invoke('update-user-tokens', tokens),
  onAccountSynced: (cb) => ipcRenderer.on('account-synced', (_, data) => cb(data)),
  onForceLogout: (cb) => ipcRenderer.on('force-logout', () => cb()),
  // Inactivity sign-out: system-wide idle seconds and whether a live-session socket is open.
  getIdleState: () => ipcRenderer.invoke('get-idle-state'),

  // ── Deep Link Session Handler ─────────────────────────────────────
  // Fires when the app is opened via roundmate://start-session?... or sutra://start-session?... deep link
  onDeepLinkSession: (cb) => ipcRenderer.on('deep-link-session', (_, config) => cb(config)),
  getPendingSessionConfig: () => ipcRenderer.invoke('get-pending-session-config'),

  // ── LLD v1.3 Unified WebSocket Gateway ────────────────────────────
  wsConnectSession: (sessionId, token) => ipcRenderer.invoke('ws-connect-session', { sessionId, token }),
  wsCancelGeneration: (sessionId, generationId, reason) => ipcRenderer.invoke('ws-cancel-generation', { sessionId, generationId, reason }),
  wsDisconnectSession: () => ipcRenderer.invoke('ws-disconnect-session'),
  onUnifiedWSEvent: (cb) => ipcRenderer.on('unified-ws-event', (_, msg) => cb(msg)),
});
