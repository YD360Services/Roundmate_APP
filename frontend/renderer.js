// Unified Model Definitions & Hierarchy (synchronized with Sutra AI Web)
const MODEL_OPTIONS = [
  // 1. Gemini 4 Carbon (Recommended)
  {
    value: 'gemini-4-carbon',
    label: 'Gemini 4 Carbon',
    provider: 'Gemini',
    recommendedFor: 'Recommended engine: multimodal dialogue analysis, real-time live audio responses, and rapid interview Q&A.',
    isRecommended: true,
    category: 'fast',
    latencyMs: 'Ultra-Fast',
    tags: [
      { text: 'Recommended', variant: 'recommended' },
      { text: 'Multimodal', variant: 'reasoning' },
      { text: 'Ultra-Fast', variant: 'fast' },
    ]
  },
  // 2. GPT 6.3 Astra
  {
    value: 'gpt-6.3-astra',
    label: 'GPT 6.3 Astra',
    provider: 'GPT',
    recommendedFor: 'Screen understanding, system design, and real-time spoken answers.',
    category: 'quality',
    latencyMs: 'Real-Time',
    tags: [
      { text: 'Screen & Voice', variant: 'reasoning' },
      { text: 'Real-Time', variant: 'fast' },
    ]
  },
  // 3. Gemini 3.8 Flash
  {
    value: 'gemini-3.8-flash',
    label: 'Gemini 3.8 Flash',
    provider: 'Gemini',
    recommendedFor: 'Ultra-responsive real-time audio, fast Q&A, and live interview transcription.',
    category: 'fast',
    latencyMs: 'Ultra-Fast',
    tags: [
      { text: 'Live Audio', variant: 'reasoning' },
      { text: 'Ultra-Fast', variant: 'fast' },
    ]
  },
  // 4. Claude Fable 5.2
  {
    value: 'claude-fable-5.2',
    label: 'Claude Fable 5.2',
    provider: 'Claude',
    recommendedFor: 'Hybrid deep reasoning, elite software engineering, and structured STAR interview responses.',
    category: 'quality',
    latencyMs: 'Deep Reasoning',
    tags: [
      { text: 'Hybrid Reasoning', variant: 'reasoning' },
      { text: 'Elite Coding', variant: 'coding' },
    ]
  },
  // 5. GPT-6.2 Sol
  {
    value: 'gpt-6.2-sol',
    label: 'GPT-6.2 Sol',
    provider: 'GPT',
    recommendedFor: 'Difficult coding, algorithms, system design, and deep technical architecture.',
    category: 'quality',
    latencyMs: 'Deep Reasoning',
    tags: [
      { text: 'Deep Coding', variant: 'coding' },
      { text: 'Algorithms & Architecture', variant: 'reasoning' },
    ]
  },
  // 6. Claude Opus 5.5
  {
    value: 'claude-opus-5-5',
    label: 'Claude Opus 5.5',
    provider: 'Claude',
    recommendedFor: 'Ultra-fast conversational answers, rapid behavioral questions, and low-latency follow-ups.',
    category: 'fast',
    latencyMs: 'Ultra-Fast',
    tags: [
      { text: 'Ultra-Fast', variant: 'fast' },
      { text: 'Conversational', variant: 'fast' },
    ]
  },
  // 7. GPT OSS
  {
    value: 'openai/gpt-oss-20b',
    label: 'GPT OSS',
    provider: 'Groq',
    recommendedFor: 'Open-weight high-speed inference on Groq LPU for rapid Q&A and coding assistance.',
    category: 'fast',
    latencyMs: 'LPU Speed',
    tags: [
      { text: 'Open Weights', variant: 'neutral' },
      { text: 'LPU Speed', variant: 'fast' },
    ]
  },
];

// Setup form elements
const setupView = document.getElementById('setup-view');
const toolbarView = document.getElementById('toolbar-view');
const startSessionBtn = document.getElementById('start-session-btn');
const stopSessionBtn = document.getElementById('stop-session-btn');
const setupCompany = document.getElementById('setup-company');
const setupRole = document.getElementById('setup-role');
const setupJd = document.getElementById('setup-jd');

const setupResumeSelect = document.getElementById('setup-resume-select');
const setupResumeFile = document.getElementById('setup-resume-file');
const setupDocSelect = document.getElementById('setup-doc-select');
const setupDocFile = document.getElementById('setup-doc-file');
const selectedContextChips = document.getElementById('selected-context-chips');

// UI Buttons & Panels
const aiBtn = document.getElementById('ai-btn');
const captureBtn = document.getElementById('capture-btn');
const panelsContainer = document.getElementById('panels');
const aiPanel = document.getElementById('ai-panel');

// Window Controls
const positionBtn = document.getElementById('position-btn');
const closeBtn = document.getElementById('close-btn'); // may be absent in toolbar view
const settingsPopup = document.getElementById('settings-popup');
const copyAllAnswerBtn = document.getElementById('copy-all-answer-btn');
const copyCodeBtn = document.getElementById('copy-code-btn');
const codeScreenshotBtn = document.getElementById('code-screenshot-btn');

// Settings Popup Controls
const opacitySlider = document.getElementById('opacity-slider');
const opacityDisplay = document.getElementById('opacity-display');
const opacityMinus = document.getElementById('opacity-minus');
const opacityPlus = document.getElementById('opacity-plus');
const fontSizeInput = document.getElementById('font-size-input');
const fontSizeMinus = document.getElementById('font-size-minus');
const fontSizePlus = document.getElementById('font-size-plus');
const openShortcutsBtn = document.getElementById('open-shortcuts-btn');
const shortcutsBackBtn = document.getElementById('shortcuts-back-btn');
const shortcutsSubpopup = document.getElementById('shortcuts-subpopup');
const settingsCloseBtn = document.getElementById('settings-close-btn');
const settingsDashboardBtn = document.getElementById('settings-dashboard-btn');
const settingsLogoutBtn = document.getElementById('settings-logout-btn');

// Size Definitions
const WIDTH = 640;
const COLLAPSED_HEIGHT = 56;
const EXPANDED_HEIGHT = 664; // Toolbar 48px + margin 8px + panels 600px + padding/buffer = 664px
const MAX_HEIGHT = 1500; // Hard cap — never exceeded


let currentWidth = WIDTH;
let currentHeight = EXPANDED_HEIGHT;
// Use a counter instead of a boolean so nested/overlapping programmatic
// resizes don't accidentally clear each other's guards.
let pendingProgrammaticResizes = 0;
let isDraggingWindow = false;

// Active state tracking
let activeTab = null; // 'ai', 'code', or null
let toolbarPosition = 'top'; // 'top' or 'bottom'

function updateDynamicToolbarPosition(bounds = null) {
  const screenHeight = window.screen.availHeight || window.screen.height || 1080;
  const windowY = (bounds && typeof bounds.y === 'number') ? bounds.y : window.screenY;

  const newPosition = (windowY > screenHeight / 2) ? 'bottom' : 'top';
  toolbarPosition = newPosition;

  const appContainer = document.querySelector('.app-container');
  if (appContainer) {
    appContainer.classList.toggle('position-bottom', toolbarPosition === 'bottom');
  }
}

if (window.electronAPI && typeof window.electronAPI.onWindowMoved === 'function') {
  window.electronAPI.onWindowMoved((bounds) => {
    updateDynamicToolbarPosition(bounds);
  });
}

let hasActiveAnswer = false;
let shouldSaveTranscript = true;
let autoAnswerTimeoutId = null;
// Set while an answer request is running (cleared when the stream ends, not when it starts),
// so auto-answer can't start a second paid LLM call for the same question.
let answerInFlightSince = 0;
const ANSWER_LOCK_MAX_MS = 60000;           // safety valve if a stream never reports its end
const AUTO_ANSWER_DELAY_QUESTION_MS = 700;  // last sentence ends with "?" — fire soon after silence
const AUTO_ANSWER_DELAY_DEFAULT_MS = 1500;  // question-like but unpunctuated — wait for a real pause
let userOpacity = 1.0;
let answerHistory = [];
let currentAnswerIndex = -1;
let isShrunk = false;
let isAnswerExpanded = false;
let isStealthHoverEnabled = true;

// ── Backend Session State ──────────────────────────────────────────────────────
let backendUrl = '';       // set at startup — empty = offline mode
let sessionToken = '';     // session UUID (also used as token)
let activeSessionId = '';  // session UUID — same as sessionToken, stored separately for clarity
let lastAnswerOffset = 0;  // transcript cursor: char offset of last answered position

// Cache storage for loaded resources
let backendResumes = [];
let backendDocs = [];

// Safe localStorage wrapper to prevent crashes in sandboxed/restricted environments
function safeGetItem(key) {
  try {
    return localStorage.getItem(key);
  } catch (e) {
    console.warn('[Stealth] localStorage.getItem failed:', e.message);
    return null;
  }
}

function safeSetItem(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (e) {
    console.warn('[Stealth] localStorage.setItem failed:', e.message);
  }
}

function getLoginToken() {
  return (typeof AUTH_TOKEN !== 'undefined' && AUTH_TOKEN)
    ? AUTH_TOKEN
    : (safeGetItem('stealth_login_token') || safeGetItem('roundmate_token') || '');
}

function getAuthHeaders(extra = {}) {
  const tok = getLoginToken();
  return tok ? { 'Authorization': `Bearer ${tok}`, ...extra } : { ...extra };
}

let USER_ID = '856fdc6d-19b9-547e-be7b-0df7fa5b505b';

function normalizeUserId(value) {
  if (!value) return USER_ID;
  if (typeof value !== 'string') return String(value);
  const trimmed = value.trim();
  if (!trimmed) return USER_ID;
  const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  if (uuidPattern.test(trimmed)) return trimmed;
  return trimmed;
}

async function syncUserEmail(email) {
  if (!email) return;
  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const res = await fetch(`${base}/api/v1/auth/google`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        firebase_uid: `mock-uid-${email}`,
        email: email,
        name: email.split('@')[0],
        is_mock: true
      })
    });
    if (res.ok) {
      const data = await res.json();
      if (data && data.id) {
        USER_ID = data.id;
        safeSetItem('stealth_user_id', USER_ID);
        if (data.login_token) {
          safeSetItem('stealth_login_token', data.login_token);
        }
        console.log('[Stealth Settings] User synchronized successfully. Mapped USER_ID:', USER_ID);
        // Reload recent sessions if page is currently visible
        if (typeof recentSessionsView !== 'undefined' && recentSessionsView && recentSessionsView.style.display !== 'none') {
          loadRecentSessions();
        }
        // Reload user-specific resumes/docs dropdowns
        if (typeof loadDropdowns === 'function') {
          loadDropdowns();
        }
      }
    } else {
      console.warn('[Stealth Settings] User synchronization endpoint returned:', res.status);
    }
  } catch (err) {
    console.error('[Stealth Settings] Failed to synchronize user email with backend:', err.message);
  }
}

// ── Offline 4-Layer Memory State ────────────────────────────────────────────────
let offlineRecentQA = [];
let offlineRollingSummary = '';
let offlineUserContext = { resume: '', job_description: '', code_context: '', company: '', role: '' };

// ── Load dropdown options from backend ──────────────────────────────────────────
function setDropdownStatus(type, message) {
  const banner = document.getElementById('dropdown-status-msg');
  const text = document.getElementById('dropdown-status-text');
  if (!banner || !text) return;

  if (type === 'hidden') {
    banner.style.display = 'none';
    return;
  }
  // Show banner
  banner.style.display = 'flex';
  text.textContent = message;

  if (type === 'error') {
    banner.style.background = 'rgba(239,68,68,0.08)';
    banner.style.borderColor = 'rgba(239,68,68,0.25)';
    banner.style.color = '#fca5a5';
  } else if (type === 'loading') {
    banner.style.background = 'rgba(20, 184, 166,0.06)';
    banner.style.borderColor = 'rgba(20, 184, 166,0.2)';
    banner.style.color = '#2dd4bf';
  } else if (type === 'success') {
    banner.style.background = 'rgba(16,185,129,0.06)';
    banner.style.borderColor = 'rgba(16,185,129,0.2)';
    banner.style.color = '#34d399';
    // Auto-hide success banner after 2s
    setTimeout(() => setDropdownStatus('hidden'), 2000);
  }
}

async function loadDropdowns() {
  setDropdownStatus('loading', 'Loading resumes and documents...');

  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';

    let resumeError = false;
    let docError = false;

    // Fetch resumes list
    try {
      const resResumes = await fetch(`${base}/api/v1/resumes?user_id=${encodeURIComponent(normalizeUserId(USER_ID))}`, {
        headers: getAuthHeaders()
      });
      if (resResumes.ok) {
        backendResumes = await resResumes.json();
        // Clear existing options right before appending to avoid race condition duplicates
        while (setupResumeSelect.options.length > 1) setupResumeSelect.remove(1);
        backendResumes.forEach(r => {
          const opt = document.createElement('option');
          opt.value = r.id;
          opt.textContent = r.file_name;
          if (r.is_active) opt.selected = true;
          setupResumeSelect.appendChild(opt);
        });
        console.log(`[Stealth] Loaded ${backendResumes.length} resumes`);
      } else {
        console.warn('[Stealth] Resume fetch failed:', resResumes.status);
        resumeError = true;
      }
    } catch (fetchErr) {
      console.warn('[Stealth] Resume fetch error:', fetchErr.message);
      resumeError = true;
    }

    // Fetch knowledge/reference docs list
    try {
      const resDocs = await fetch(`${base}/api/v1/knowledge?user_id=${encodeURIComponent(normalizeUserId(USER_ID))}`, {
        headers: getAuthHeaders()
      });
      if (resDocs.ok) {
        backendDocs = await resDocs.json();
        console.log(`[Stealth] Loaded ${backendDocs.length} docs/prompts`);

        // Clear existing options and groups right before appending to avoid race condition duplicates
        while (setupDocSelect.options.length > 1) setupDocSelect.remove(1);
        const existingGroups = setupDocSelect.querySelectorAll('optgroup');
        existingGroups.forEach(g => g.remove());

        const promptsGroup = document.createElement('optgroup');
        promptsGroup.label = 'Prompt Instructions';
        const docsGroup = document.createElement('optgroup');
        docsGroup.label = 'Reference Documents';

        backendDocs.forEach(d => {
          const opt = document.createElement('option');
          opt.value = d.id;
          opt.textContent = d.document_name;
          const isPrompt = d.document_type === 'prompt' ||
            d.document_name.toLowerCase().includes('prompt') ||
            d.document_name.toLowerCase().includes('instruction');
          if (isPrompt) promptsGroup.appendChild(opt);
          else docsGroup.appendChild(opt);
        });

        if (promptsGroup.children.length > 0) setupDocSelect.appendChild(promptsGroup);
        if (docsGroup.children.length > 0) setupDocSelect.appendChild(docsGroup);
      } else {
        console.warn('[Stealth] Docs fetch failed:', resDocs.status);
        docError = true;
      }
    } catch (fetchErr) {
      console.warn('[Stealth] Docs fetch error:', fetchErr.message);
      docError = true;
    }

    // Add Resume upload option at bottom of resume dropdown if not already present
    if (![...setupResumeSelect.options].some(o => o.value === '__upload__')) {
      const resumeUploadOpt = document.createElement('option');
      resumeUploadOpt.value = '__upload__';
      resumeUploadOpt.textContent = '⬆ Upload new resume...';
      setupResumeSelect.appendChild(resumeUploadOpt);
    }

    if (resumeError || docError) {
      const parts = [];
      if (resumeError) parts.push('resumes');
      if (docError) parts.push('documents');
      setDropdownStatus('error', `Could not load ${parts.join(' & ')} — backend may be offline. Click ↺ Retry.`);
    } else {
      const total = backendResumes.length + backendDocs.length;
      setDropdownStatus('success', `Loaded ${backendResumes.length} resume(s) and ${backendDocs.length} document(s)`);
      updateResumeJdScore();
    }

  } catch (e) {
    console.error('[Stealth] Failed to load dropdowns from backend:', e.message);
    setDropdownStatus('error', `Backend unreachable (${e.message}). Start the backend then click ↺ Retry.`);
  }
}

// Wire up the retry button
document.addEventListener('DOMContentLoaded', () => {
  const retryBtn = document.getElementById('dropdown-retry-btn');
  if (retryBtn) {
    retryBtn.addEventListener('click', () => loadDropdowns());
  }
});

// Session type state & exclusive radio selection controller
let selectedSessionType = 'Interview+Coding';

function setSessionType(typeStr) {
  const radios = Array.from(document.querySelectorAll('input[name="session_type"]'));
  const badges = Array.from(document.querySelectorAll('.type-badge'));

  if (!radios.length && !badges.length) return;

  const raw = (typeStr || '').trim().toLowerCase();

  // Primary mechanism: Native Radio Selection Property
  if (radios.length > 0) {
    // 1. Exact match by value or data-type
    let targetRadio = radios.find(r => r.value.toLowerCase() === raw);

    // 2. Disambiguated semantic matching
    if (!targetRadio && raw) {
      if (raw.includes('hr') || raw.includes('manager') || raw.includes('behavioral')) {
        targetRadio = radios.find(r => r.value.toLowerCase().includes('hr'));
      } else if (raw === 'coding' || raw === 'coding test' || (raw.includes('coding') && !raw.includes('interview'))) {
        targetRadio = radios.find(r => r.value.toLowerCase() === 'coding test');
      } else if (raw.includes('interview')) {
        targetRadio = radios.find(r => r.value.toLowerCase().includes('interview'));
      }
    }

    // 3. Fallback partial match
    if (!targetRadio && raw) {
      targetRadio = radios.find(r => r.value.toLowerCase().includes(raw) || raw.includes(r.value.toLowerCase()));
    }

    // 4. Fallback default
    if (!targetRadio) {
      targetRadio = radios[0];
    }

    // Native radio mutual exclusion: checking one radio automatically deselects all others in group
    targetRadio.checked = true;
    selectedSessionType = targetRadio.value;

    // Synchronize visual state classes
    radios.forEach(r => {
      const badge = r.parentElement?.querySelector('.type-badge') || r.nextElementSibling;
      if (badge) {
        badge.classList.toggle('active', r.checked);
      }
    });
    return;
  }

  // Fallback for standalone badges if radios are not in DOM
  badges.forEach(b => b.classList.remove('active'));
  let matchedBadge = badges.find(b => (b.getAttribute('data-type') || '').toLowerCase() === raw) || badges[0];
  matchedBadge.classList.add('active');
  selectedSessionType = matchedBadge.getAttribute('data-type') || 'Interview+Coding';
}

// ── Model picker: Auto / Manual ─────────────────────────────────────────────────────────────────────────────
// Auto = the backend picks the best-quality model per question. Manual = one model from the admin-managed catalog
// (GET /api/models), cached so the list shows at once. #setup-model-select stays the single source of the value.
const MODEL_CATALOG_CACHE_KEY = 'rm-model-catalog-v1';
let desktopModelCatalog = [];
let lastManualModel = null;
// The account's default model (set in web Settings; GET /api/models/default). New sessions start with it until the
// user picks a model here, and switching to Manual picks it first.
let accountDefaultModel = null;
let userPickedModel = false;
// Provider logos (same marks as the web app's ModelLogo), keyed by catalog provider id.
const PROVIDER_LOGOS = {"openai": "<svg viewBox=\"0 0 24 24\" width=\"16\" height=\"16\" fill=\"none\" xmlns=\"http://www.w3.org/2000/svg\" class=\"shrink-0\"><path d=\"M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.259 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7466-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1683a.071.071 0 0 1 .038.052v5.5826a4.5045 4.5045 0 0 1-4.4945 4.4947zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.02 1.1683a.0757.0757 0 0 1-.071 0l-4.8303-2.7866A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1239 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.4116-.6669zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1636a.0804.0804 0 0 1-.038-.0567V6.0748a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.4597a.7948.7948 0 0 0-.3927.6813v6.722zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z\" fill=\"#10A37F\"></path></svg>", "google": "<svg viewBox=\"0 0 24 24\" width=\"16\" height=\"16\" fill=\"none\" xmlns=\"http://www.w3.org/2000/svg\" class=\"shrink-0\"><defs><linearGradient id=\"gemini-grad-1\" x1=\"0%\" y1=\"0%\" x2=\"100%\" y2=\"100%\"><stop offset=\"0%\" stop-color=\"#1BA1E3\"></stop><stop offset=\"35%\" stop-color=\"#5B8DEF\"></stop><stop offset=\"70%\" stop-color=\"#9B59B6\"></stop><stop offset=\"100%\" stop-color=\"#FA5560\"></stop></linearGradient><radialGradient id=\"gemini-glow\" cx=\"50%\" cy=\"50%\" r=\"50%\"><stop offset=\"0%\" stop-color=\"#4285F4\" stop-opacity=\"0.25\"></stop><stop offset=\"100%\" stop-color=\"#9B59B6\" stop-opacity=\"0\"></stop></radialGradient></defs><circle cx=\"12\" cy=\"12\" r=\"11\" fill=\"url(#gemini-glow)\"></circle><path d=\"M12 2C12 7.52285 7.52285 12 2 12C7.52285 12 12 16.4772 12 22C12 16.4772 16.4772 12 22 12C16.4772 12 12 7.52285 12 2Z\" fill=\"url(#gemini-grad-1)\"></path><circle cx=\"12\" cy=\"12\" r=\"2.2\" fill=\"#FFFFFF\" opacity=\"0.9\"></circle></svg>", "anthropic": "<svg viewBox=\"0 0 24 24\" width=\"16\" height=\"16\" fill=\"none\" xmlns=\"http://www.w3.org/2000/svg\" class=\"shrink-0\"><path d=\"M12 2.5C12.5523 2.5 13 2.94772 13 3.5V9.5C13 10.0523 12.5523 10.5 12 10.5C11.4477 10.5 11 10.0523 11 9.5V3.5C11 2.94772 11.4477 2.5 12 2.5Z\" fill=\"#D97757\"></path><path d=\"M12 13.5C12.5523 13.5 13 13.9477 13 14.5V20.5C13 21.0523 12.5523 21.5 12 21.5C11.4477 21.5 11 21.0523 11 20.5V14.5C11 13.9477 11.4477 13.5 12 13.5Z\" fill=\"#D97757\"></path><path d=\"M21.5 12C21.5 12.5523 21.0523 13 20.5 13H14.5C13.9477 13 13.5 12.5523 13.5 12C13.5 11.4477 13.9477 11 14.5 11H20.5C21.0523 11 21.5 11.4477 21.5 12Z\" fill=\"#D97757\"></path><path d=\"M10.5 12C10.5 12.5523 10.0523 13 9.5 13H3.5C2.94772 13 2.5 12.5523 2.5 12C2.5 11.4477 2.94772 11 3.5 11H9.5C10.0523 11 10.5 11.4477 10.5 12Z\" fill=\"#D97757\"></path><path d=\"M18.7175 5.28249C19.108 5.67301 19.108 6.30618 18.7175 6.6967L14.4749 10.9393C14.0843 11.3299 13.4512 11.3299 13.0607 10.9393C12.6701 10.5488 12.6701 9.91564 13.0607 9.52511L17.3033 5.28249C17.6938 4.89196 18.327 4.89196 18.7175 5.28249Z\" fill=\"#D97757\"></path><path d=\"M10.9393 13.0607C11.3299 13.4512 11.3299 14.0844 10.9393 14.4749L6.6967 18.7175C6.30618 19.108 5.67301 19.108 5.28249 18.7175C4.89196 18.327 4.89196 17.6938 5.28249 17.3033L9.52511 13.0607C9.91564 12.6701 10.5488 12.6701 10.9393 13.0607Z\" fill=\"#D97757\"></path><path d=\"M5.28249 6.6967C4.89196 6.30618 4.89196 5.67301 5.28249 5.28249C5.67301 4.89196 6.30618 4.89196 6.6967 5.28249L10.9393 9.52511C11.3299 9.91564 11.3299 10.5488 10.9393 10.9393C10.5488 11.3299 9.91564 11.3299 9.52511 10.9393L5.28249 6.6967Z\" fill=\"#D97757\"></path><path d=\"M13.0607 14.4749C12.6701 14.0844 12.6701 13.4512 13.0607 13.0607C13.4512 12.6701 14.0843 12.6701 14.4749 13.0607L18.7175 17.3033C19.108 17.6938 19.108 18.327 18.7175 18.7175C18.327 19.108 17.6938 19.108 17.3033 18.7175L13.0607 14.4749Z\" fill=\"#D97757\"></path></svg>", "groq": "<svg viewBox=\"0 0 24 24\" width=\"16\" height=\"16\" fill=\"none\" xmlns=\"http://www.w3.org/2000/svg\" class=\"shrink-0\"><rect x=\"2.5\" y=\"2.5\" width=\"19\" height=\"19\" rx=\"6\" fill=\"#F55036\"></rect><path d=\"M7.5 8H16.5M7.5 12H14.5M7.5 16H16.5\" stroke=\"white\" stroke-width=\"2.2\" stroke-linecap=\"round\"></path></svg>"};
const BUILTIN_PROVIDERS = {
  'gemini-4-carbon': 'google', 'gemini-3.8-flash': 'google', 'gpt-6.3-astra': 'openai', 'gpt-6.2-sol': 'openai',
  'claude-fable-5.2': 'anthropic', 'claude-opus-5-5': 'anthropic', 'openai/gpt-oss-20b': 'groq',
};

const PROVIDER_LABELS = { google: 'Google Gemini', openai: 'OpenAI', anthropic: 'Anthropic', groq: 'Groq' };

function escapeModelText(text) {
  const div = document.createElement('div');
  div.textContent = text == null ? '' : String(text);
  return div.innerHTML;
}

function modelEntry(value) {
  const entry = desktopModelCatalog.find(m => m.value === value);
  if (entry) return entry;
  // No catalog yet (offline, first run): fall back to the built-in model list.
  const builtIn = MODEL_OPTIONS.find(m => m.value === value);
  const provider = BUILTIN_PROVIDERS[value] || '';
  const select = document.getElementById('setup-model-select');
  const opt = select ? [...select.options].find(o => o.value === value) : null;
  return { value, label: builtIn ? builtIn.label : (opt ? opt.textContent : value),
           caption: builtIn ? builtIn.recommendedFor : '', provider,
           provider_label: PROVIDER_LABELS[provider] || '' };
}

function modelLogoHtml(provider) {
  return `<span class="setup-model-logo">${PROVIDER_LOGOS[provider] || ''}</span>`;
}

function renderModelTrigger() {
  const select = document.getElementById('setup-model-select');
  const trigger = document.getElementById('setup-model-trigger');
  if (!select || !trigger) return;
  const m = modelEntry(select.value);
  trigger.innerHTML = `${modelLogoHtml(m.provider)}
    <span class="setup-model-text">
      <span class="setup-model-name">${escapeModelText(m.label)}${m.provider_label ? `<span class="setup-model-pill">${escapeModelText(m.provider_label)}</span>` : ''}</span>
    </span>
    <svg class="setup-model-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>`;
}

function renderModelList() {
  const select = document.getElementById('setup-model-select');
  const list = document.getElementById('setup-model-list');
  if (!select || !list) return;
  const values = [...select.options].map(o => o.value).filter(v => v !== 'auto');
  list.innerHTML = values.map((v, i) => {
    const m = modelEntry(v);
    const sel = v === select.value;
    return `<li role="option" class="setup-model-option${sel ? ' selected' : ''}" data-value="${escapeModelText(v)}" data-index="${i}" aria-selected="${sel}">
      ${modelLogoHtml(m.provider)}
      <span class="setup-model-text">
        <span class="setup-model-name">${escapeModelText(m.label)}${m.provider_label ? `<span class="setup-model-pill">${escapeModelText(m.provider_label)}</span>` : ''}</span>
        ${m.caption ? `<span class="setup-model-caption-line">${escapeModelText(m.caption)}</span>` : ''}
      </span>
      ${sel ? '<span class="setup-model-check">✓</span>' : ''}
    </li>`;
  }).join('');
}

function setModelListOpen(open) {
  const list = document.getElementById('setup-model-list');
  const trigger = document.getElementById('setup-model-trigger');
  if (!list || !trigger) return;
  if (open) renderModelList();
  list.hidden = !open;
  trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
  trigger.classList.toggle('open', open);
  if (open) {
    const sel = list.querySelector('.setup-model-option.selected') || list.querySelector('.setup-model-option');
    if (sel) { sel.classList.add('active'); sel.scrollIntoView({ block: 'nearest' }); }
  }
}

function pickDesktopModel(value) {
  const select = document.getElementById('setup-model-select');
  if (!select) return;
  userPickedModel = true;
  select.value = value;
  setModelListOpen(false);
  syncModelPickerUI();
}

function readCachedModelCatalog() {
  try {
    const list = JSON.parse(localStorage.getItem(MODEL_CATALOG_CACHE_KEY) || 'null');
    return Array.isArray(list) && list.length ? list : null;
  } catch (_) {
    return null;
  }
}

function syncModelPickerUI() {
  const select = document.getElementById('setup-model-select');
  if (!select) return;
  const isAuto = !select.value || select.value === 'auto';
  if (!isAuto) lastManualModel = select.value;
  document.querySelectorAll('#setup-model-mode .setup-model-mode-btn').forEach(btn => {
    const active = (btn.getAttribute('data-mode') === 'auto') === isAuto;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-checked', active ? 'true' : 'false');
  });
  const dropdown = document.getElementById('setup-model-dropdown');
  if (dropdown) dropdown.style.display = isAuto ? 'none' : '';
  if (isAuto) setModelListOpen(false);
  renderModelTrigger();
  const caption = document.getElementById('setup-model-caption');
  if (caption) {
    caption.textContent = isAuto ? 'Best-quality model for each question' : modelEntry(select.value).caption;
    caption.title = caption.textContent;
  }
}

function renderModelCatalog(list) {
  const select = document.getElementById('setup-model-select');
  if (!select || !Array.isArray(list) || !list.length) return;
  desktopModelCatalog = list;
  const current = select.value || 'auto';
  select.innerHTML = '';
  const autoOpt = new Option('Auto (Recommended)', 'auto');
  autoOpt.hidden = true;               // Auto is chosen with the toggle, not in the Manual dropdown
  select.add(autoOpt);
  list.forEach(m => select.add(new Option(`${m.label} — ${m.provider_label}`, m.value)));
  if (current !== 'auto' && !list.some(m => m.value === current)) {
    select.add(new Option(`${current} (no longer offered)`, current));
  }
  select.value = current;
  syncModelPickerUI();
}

function setDesktopModel(value) {
  const select = document.getElementById('setup-model-select');
  if (!select) return;
  const v = value || 'auto';
  if (![...select.options].some(o => o.value === v)) select.add(new Option(`${v} (no longer offered)`, v));
  select.value = v;
  syncModelPickerUI();
}

async function loadDesktopModelCatalog() {
  try {
    const url = (await window.electronAPI.getBackendUrl()) || '';
    if (!url) return;
    const res = await fetch(`${url}/api/models`);
    if (!res.ok) return;
    const body = await res.json();
    if (Array.isArray(body.models) && body.models.length) {
      safeSetItem(MODEL_CATALOG_CACHE_KEY, JSON.stringify(body.models));
      renderModelCatalog(body.models);
    }
  } catch (e) {
    console.warn('[Models] catalog refresh skipped:', e.message);
  }
}

// Start new sessions with the account's default model (unless the user already picked one for this session).
async function loadAccountDefaultModel() {
  if (!getLoginToken()) return;
  try {
    const url = (await window.electronAPI.getBackendUrl()) || '';
    if (!url) return;
    const res = await fetch(`${url}/api/models/default`, { headers: getAuthHeaders() });
    if (!res.ok) return;
    const body = await res.json();
    accountDefaultModel = typeof body.model === 'string' ? body.model : null;
    if (accountDefaultModel && !userPickedModel) setDesktopModel(accountDefaultModel);
  } catch (e) {
    console.warn('[Models] default model not loaded:', e.message);
  }
}

// After a session ends the next one starts from the account default again, like the web app's session setup.
function resetModelToAccountDefault() {
  userPickedModel = false;
  lastManualModel = null;
  if (accountDefaultModel) setDesktopModel(accountDefaultModel);
  loadAccountDefaultModel();
}

function initDesktopModelPicker() {
  const select = document.getElementById('setup-model-select');
  if (!select) return;
  const cached = readCachedModelCatalog();
  if (cached) renderModelCatalog(cached);
  else syncModelPickerUI();
  document.querySelectorAll('#setup-model-mode .setup-model-mode-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      if (btn.getAttribute('data-mode') === 'auto') {
        select.value = 'auto';
      } else if (select.value === 'auto') {
        const has = v => v && v !== 'auto' && [...select.options].some(o => o.value === v);
        const fallback = [...select.options].find(o => o.value !== 'auto');
        select.value = has(lastManualModel) ? lastManualModel
          : has(accountDefaultModel) ? accountDefaultModel : (fallback ? fallback.value : 'auto');
      }
      userPickedModel = true;
      syncModelPickerUI();
    });
  });
  select.addEventListener('change', syncModelPickerUI);

  const trigger = document.getElementById('setup-model-trigger');
  const list = document.getElementById('setup-model-list');
  if (trigger && list) {
    trigger.addEventListener('click', () => setModelListOpen(list.hidden));
    list.addEventListener('mousedown', e => e.preventDefault());
    list.addEventListener('click', e => {
      const li = e.target.closest('.setup-model-option');
      if (li) pickDesktopModel(li.getAttribute('data-value'));
    });
    list.addEventListener('mousemove', e => {
      const li = e.target.closest('.setup-model-option');
      if (!li || li.classList.contains('active')) return;
      list.querySelectorAll('.setup-model-option.active').forEach(x => x.classList.remove('active'));
      li.classList.add('active');
    });
    trigger.addEventListener('keydown', e => {
      if (list.hidden) {
        if (['ArrowDown', 'ArrowUp', 'Enter', ' '].includes(e.key)) { e.preventDefault(); setModelListOpen(true); }
        return;
      }
      const items = [...list.querySelectorAll('.setup-model-option')];
      let i = items.findIndex(x => x.classList.contains('active'));
      if (e.key === 'Escape') { e.preventDefault(); setModelListOpen(false); return; }
      if (e.key === 'Tab') { setModelListOpen(false); return; }
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); if (items[i]) pickDesktopModel(items[i].getAttribute('data-value')); return; }
      if (e.key === 'ArrowDown') i = Math.min(items.length - 1, i + 1);
      else if (e.key === 'ArrowUp') i = Math.max(0, i - 1);
      else return;
      e.preventDefault();
      items.forEach(x => x.classList.remove('active'));
      if (items[i]) { items[i].classList.add('active'); items[i].scrollIntoView({ block: 'nearest' }); }
    });
    document.addEventListener('mousedown', e => {
      const root = document.getElementById('setup-model-dropdown');
      if (!list.hidden && root && !root.contains(e.target)) setModelListOpen(false);
    });
  }
  loadDesktopModelCatalog().then(loadAccountDefaultModel);
}

// Centralized handler to apply web-entered or deep link session configuration
async function applySessionConfig(config) {
  if (!config) return;
  console.log('[Stealth UI] Applying session configuration:', config);

  const company = config.company || config.company_name || '';
  const role = config.role || config.role_name || '';
  const jd = config.jd || config.job_description || '';
  const type = config.type || config.session_type || '';

  if (company && setupCompany) setupCompany.value = company;
  if (role && setupRole) setupRole.value = role;
  if (jd && setupJd) setupJd.value = jd;

  if (type) {
    setSessionType(type);
  } else if (!document.querySelector('.type-badge.active')) {
    setSessionType('Interview+Coding');
  }

  if (config.model) {
    userPickedModel = true;            // the session's own model wins over the account default
    setDesktopModel(config.model);
  }
  if (config.language) {
    const languageSelect = document.getElementById('setup-language-select');
    if (languageSelect) languageSelect.value = config.language;
  }

  liveSessionData = {
    company: company || (setupCompany ? setupCompany.value : ''),
    role: role || (setupRole ? setupRole.value : ''),
    jd: jd || (setupJd ? setupJd.value : ''),
    resumeId: config.resume_id || config.resume || '',
    docId: config.doc_id || ''
  };

  if (!backendResumes.length || !backendDocs.length) {
    await loadDropdowns();
  }

  if (config.resume_id && setupResumeSelect) {
    setupResumeSelect.value = config.resume_id;
  }
  if (config.doc_id && setupDocSelect) {
    const ids = String(config.doc_id).split(',');
    Array.from(setupDocSelect.options).forEach(opt => {
      opt.selected = ids.includes(opt.value);
    });
  }
  if (config.auto_answer !== undefined) {
    const autoAnswerInput = document.getElementById('setup-auto-answer');
    if (autoAnswerInput) autoAnswerInput.checked = Boolean(config.auto_answer);
  }
  if (config.save_transcript !== undefined) {
    const saveTranscriptInput = document.getElementById('setup-save-transcript');
    if (saveTranscriptInput) saveTranscriptInput.checked = Boolean(config.save_transcript);
  }

  updateResumeJdScore();
}

// Initialise setup form on load
(async () => {
  // Load local context (L4) and check for pending session config from web
  try {
    let initialConfig = null;
    if (window.electronAPI && typeof window.electronAPI.getPendingSessionConfig === 'function') {
      initialConfig = await window.electronAPI.getPendingSessionConfig();
    }

    offlineUserContext = await window.electronAPI.getL4Context() || { resume: '', job_description: '', code_context: '', company: '', role: '' };

    const effectiveConfig = initialConfig || (offlineUserContext && (offlineUserContext.is_web_launch || offlineUserContext.auto_start || offlineUserContext.company) ? offlineUserContext : null);

    if (effectiveConfig) {
      await applySessionConfig(effectiveConfig);
    } else {
      // Normal desktop launch: clear form fields completely (no stale auto-populating)
      if (setupCompany) setupCompany.value = '';
      if (setupRole) setupRole.value = '';
      if (setupJd) setupJd.value = '';
      liveSessionData = { company: '', role: '', jd: '', resumeId: '', docId: '' };
    }
    console.log('[Stealth] Initialized setup form from', effectiveConfig ? 'saved config' : 'offline context');
  } catch (e) {
    console.error('[Stealth] Failed to load local L4 context:', e.message);
  }

  // Load dropdown options
  await loadDropdowns();

  updateResumeJdScore();

  // Reset window size to setup dimensions so it's fully visible and centered on load/reload
  try {
    window.electronAPI.resizeWindow(600, 580, 'top', true);
  } catch (e) {
    console.error('[Stealth] Failed to resize window on load:', e.message);
  }

  // Set the panel width CSS variable from localStorage on startup
  const savedPanelWidth = safeGetItem('stealth_panelWidth') || '620';
  document.documentElement.style.setProperty('--panel-width', savedPanelWidth + 'px');

  // Initially show setup form in index.html
  setupView.style.display = 'flex';
  toolbarView.style.display = 'none';
  updateWizardView();
})();

// ── Setup View Header Buttons ─────────────────────────────────────────────────

const recentSessionsView = document.getElementById('recent-sessions-view');
const recentSessionsTable = document.getElementById('recent-sessions-table');
const sessionsCountBadge = document.getElementById('sessions-count-badge');
// (setupView already declared at top of file)


// Helper: format duration seconds → M:SS
function formatDuration(seconds) {
  if (!seconds) return '0:00';
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${m}:${s.toString().padStart(2, '0')}`;
}

// Helper: mode badge color
function getModeBadge(sessionName) {
  const n = (sessionName || '').toLowerCase();
  if (n.includes('coding test')) return { bg: 'rgba(245,158,11,0.12)', border: 'rgba(245,158,11,0.3)', color: '#fbbf24', label: 'Coding Test' };
  if (n.includes('hr') || n.includes('manager')) return { bg: 'rgba(34,197,94,0.12)', border: 'rgba(34,197,94,0.3)', color: '#4ade80', label: 'HR / Manager Round' };
  return { bg: 'rgba(20, 184, 166,0.12)', border: 'rgba(20, 184, 166,0.3)', color: '#2dd4bf', label: 'Interview+Coding' };
}

// Show/hide recent sessions page
async function showRecentSessionsPage() {
  console.log('[Stealth Debug] showRecentSessionsPage called');
  setupView.style.display = 'none';
  recentSessionsView.style.display = 'flex';
  console.log('[Stealth Debug] setupView hidden, recentSessionsView displayed');
  // Resize window to give sessions table room
  pendingProgrammaticResizes++;
  window.electronAPI.resizeWindow(800, 580, 'top', true);
  window.electronAPI.setIgnoreMouseEvents(false, {});
  await loadRecentSessions();
}

function hideRecentSessionsPage() {
  console.log('[Stealth Debug] hideRecentSessionsPage called');
  recentSessionsView.style.display = 'none';
  setupView.style.display = 'flex';
  console.log('[Stealth Debug] recentSessionsView hidden, setupView displayed');
  // Resize window back to default setup wizard bounds
  pendingProgrammaticResizes++;
  window.electronAPI.resizeWindow(600, 580, 'top', true);
}

async function loadRecentSessions() {
  recentSessionsTable.innerHTML = `<div style="text-align:center;padding:30px 0;color:var(--text-muted);font-size:12px;">
    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" style="margin-bottom:8px;opacity:0.4;display:block;margin:0 auto 8px;"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
    Loading sessions...
  </div>`;

  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    let res = await fetch(`${base}/api/v1/sessions?user_id=${encodeURIComponent(normalizeUserId(USER_ID))}`, { headers: getAuthHeaders() }).catch(() => null);
    if (!res || !res.ok) {
      res = await fetch(`${base}/api/v1/sessions`, { headers: getAuthHeaders() }).catch(() => null);
    }
    if (!res || !res.ok) throw new Error(res ? `HTTP ${res.status}` : 'Backend unreachable');
    let sessions = await res.json();
    if (!Array.isArray(sessions)) sessions = [];

    if (sessionsCountBadge) sessionsCountBadge.textContent = `${sessions.length} total`;

    if (sessions.length === 0) {
      recentSessionsTable.innerHTML = `<div style="text-align:center;padding:40px 0;color:var(--text-muted);font-size:12px;">No recent sessions found. Start a new session from the wizard!</div>`;
      return;
    }

    recentSessionsTable.innerHTML = '';

    sessions.forEach(s => {
      const badge = getModeBadge(s.session_name);
      const date = s.created_at ? new Date(s.created_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) : '—';
      const duration = formatDuration(s.duration_seconds);
      let title = s.company_name || '—';
      if (title === 'Stealth Practice' || title === 'Stealth AI') {
        title = s.session_name || '—';
      }
      title = title.replace(/\s*\(.*\)$/, '')
        .replace(/^Mock Prep Session with\s+/i, '')
        .replace(/^Stealth Session with\s+/i, '');

      const description = `${s.role_name || ''}${s.company_name ? ` (${s.company_name})` : ''}`;

      const row = document.createElement('div');
      row.style.cssText = 'display:grid;grid-template-columns:2fr 2.3fr 1.5fr 1fr 0.8fr 1.2fr 2.2fr;gap:4px;align-items:center;padding:7px 8px;border-radius:8px;border:1px solid rgba(255,255,255,0.04);background:rgba(255,255,255,0.01);transition:all 0.15s;cursor:pointer;';
      row.innerHTML = `
        <div style="font-size:11px;font-weight:700;color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHTML(title)}">${escapeHTML(title)}</div>
        <div style="font-size:10px;color:var(--text-secondary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHTML(description)}">${escapeHTML(description || '—')}</div>
        <div><span style="display:inline-block;padding:2px 6px;border-radius:20px;font-size:9px;font-weight:700;background:${badge.bg};border:1px solid ${badge.border};color:${badge.color};white-space:nowrap;">${badge.label}</span></div>
        <div style="font-size:10px;font-weight:700;color:var(--text-secondary);">${duration}</div>
        <div style="font-size:10px;color:var(--text-secondary);text-align:center;">${escapeHTML(s.ai_usage ?? 0)}</div>
        <div style="font-size:10px;color:var(--text-muted);">${date}</div>
        <div>
          <div style="display: flex; gap: 5px; align-items: center;">
            <!-- Transcript Button -->
            <button class="session-transcript-btn interactive" data-id="${escapeHTML(s.id)}" title="View Transcript" style="display:flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;background:rgba(20, 184, 166,0.12);border:1px solid rgba(20, 184, 166,0.25);color:#2dd4bf;cursor:pointer;outline:none;transition:all 0.15s;">
              <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>
            </button>
            <!-- Summary Button -->
            <button class="session-summary-btn interactive" data-id="${escapeHTML(s.id)}" title="View Summary" style="display:flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;background:rgba(34,197,94,0.12);border:1px solid rgba(34,197,94,0.25);color:#4ade80;cursor:pointer;outline:none;transition:all 0.15s;">
              <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>
            </button>
            <!-- Edit Button -->
            <button class="session-edit-btn interactive" data-id="${escapeHTML(s.id)}" title="Load into Wizard" style="display:flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);color:rgba(255,255,255,0.7);cursor:pointer;outline:none;transition:all 0.15s;">
              <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
            </button>
            <!-- Delete Button -->
            <button class="session-delete-btn interactive" data-id="${escapeHTML(s.id)}" title="Delete Session" style="display:flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.3);color:#ef4444;cursor:pointer;outline:none;transition:all 0.15s;">
              <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
            </button>
          </div>
        </div>
      `;

      row.addEventListener('mouseenter', () => {
        row.style.background = 'rgba(255,255,255,0.06)';
        row.style.borderColor = 'rgba(20, 184, 166, 0.3)';
      });
      row.addEventListener('mouseleave', () => {
        row.style.background = 'rgba(255,255,255,0.01)';
        row.style.borderColor = 'rgba(255,255,255,0.04)';
      });

      // Helper to pre-fill wizard from this session
      const prefillWizard = async () => {
        if (s.company_name && setupCompany) setupCompany.value = s.company_name;
        if (s.role_name && setupRole) setupRole.value = s.role_name;
        if (s.language) {
          const langSelect = document.getElementById('setup-language-select');
          if (langSelect) langSelect.value = s.language;
        }
        // Match session type badge (strictly one option selected)
        const sessionTypeMatch = s.session_type || s.type || s.session_name || '';
        setSessionType(sessionTypeMatch);

        // If session has job_description_id, fetch JD content
        if (s.job_description_id) {
          try {
            const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
            const jdRes = await fetch(`${base}/api/v1/job-descriptions/${s.job_description_id}`, { headers: getAuthHeaders() });
            if (jdRes.ok) {
              const jdData = await jdRes.json();
              if (jdData && jdData.raw_text && setupJd) setupJd.value = jdData.raw_text;
            }
          } catch (_) { }
        }

        hideRecentSessionsPage();
        currentStep = 1;
        updateWizardView();
      };

      // Clicking anywhere on row pre-fills the wizard
      row.addEventListener('click', () => {
        prefillWizard();
      });

      // Edit button click
      row.querySelector('.session-edit-btn').addEventListener('click', (e) => {
        e.stopPropagation();
        prefillWizard();
      });

      // View Transcript button click
      row.querySelector('.session-transcript-btn').addEventListener('click', async (e) => {
        e.stopPropagation();
        try {
          const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
          const [tRes, aRes] = await Promise.all([
            fetch(`${base}/api/v1/sessions/${s.id}/transcripts`, { headers: getAuthHeaders() }),
            fetch(`${base}/api/v1/sessions/${s.id}/answers`, { headers: getAuthHeaders() })
          ]);

          if (!tRes.ok) throw new Error(`Transcripts: HTTP ${tRes.status}`);
          if (!aRes.ok) throw new Error(`Answers: HTTP ${aRes.status}`);

          const transcripts = await tRes.json();
          const answers = await aRes.json();

          if ((!transcripts || transcripts.length === 0) && (!answers || answers.length === 0)) {
            showModalOverlay(`Transcript — ${title}`, `<div style="text-align:center;padding:40px 0;color:var(--text-muted);font-size:11px;">No transcript records found for this session.</div>`);
            return;
          }

          // Combine and sort chronologically
          const timeline = [
            ...transcripts.map(t => ({ ...t, type: 'audio' })),
            ...answers.map(a => ({ ...a, type: 'ai' }))
          ];
          timeline.sort((x, y) => new Date(x.created_at) - new Date(y.created_at));

          // Generate beautiful timeline HTML
          const html = timeline.map(b => {
            const timeStr = b.created_at ? new Date(b.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false }) : '';

            if (b.type === 'audio') {
              // Handle all speaker types
              let speakerLabel, speakerColor, borderColor;
              if (b.speaker === 'interviewer') {
                speakerLabel = 'Interviewer'; speakerColor = '#5eead4'; borderColor = 'rgba(94,234,212,0.4)';
              } else if (b.speaker === 'you') {
                speakerLabel = 'You'; speakerColor = '#4ade80'; borderColor = 'rgba(74,222,128,0.4)';
              } else if (b.speaker === 'full_session') {
                speakerLabel = 'Full Session Transcript'; speakerColor = '#a78bfa'; borderColor = 'rgba(167,139,250,0.4)';
              } else {
                speakerLabel = 'Audio'; speakerColor = '#9ca3af'; borderColor = 'rgba(156,163,175,0.3)';
              }
              return `
                <div style="margin-bottom: 12px; padding: 6px 10px; background: rgba(255,255,255,0.02); border-left: 2px solid ${borderColor}; border-radius: 0 6px 6px 0;">
                  <div style="font-size: 9px; font-weight: 700; color: ${speakerColor}; margin-bottom: 2px;">
                    [${timeStr}] ${speakerLabel}
                  </div>
                  <div style="font-size: 10.5px; color: #e4e4e7; white-space: pre-wrap; line-height: 1.4;">${escapeHTML(b.content)}</div>
                </div>
              `;

            } else {
              return `
                <div style="margin-bottom: 16px; padding: 10px 12px; background: rgba(20, 184, 166, 0.05); border-left: 2px solid #14b8a6; border-radius: 0 8px 8px 0; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">
                  <div style="font-size: 9px; font-weight: 800; color: #5eead4; margin-bottom: 6px; display: flex; align-items: center; gap: 4px;">
                    <span style="display: inline-block; width: 4px; height: 4px; background: #5eead4; border-radius: 50%;"></span>
                    [${timeStr}] AI
                  </div>
                  <div style="margin-bottom: 6px; font-size: 10.5px; color: #e4e4e7; line-height: 1.4;">
                    <span style="margin-right: 4px;"></span><strong>Question:</strong> ${escapeHTML(b.question)}
                  </div>
                  <div style="border-top: 1px dashed rgba(20, 184, 166, 0.2); margin: 6px 0; padding-top: 6px;">
                    <div style="font-size: 10.5px; color: #2dd4bf; font-weight: 600; margin-bottom: 4px; line-height: 1.4;">
                      <span style="margin-right: 4px;"></span><strong>Answer:</strong>
                    </div>
                    <div style="white-space: pre-wrap; font-size: 10.5px; line-height: 1.5; color: #fff;">${formatMathAndMarkdown(escapeHTML(b.answer || ''))}</div>
                  </div>
                </div>
              `;
            }
          }).join('');

          // Generate raw export string for copy to clipboard
          const rawText = timeline.map(b => {
            const timeStr = b.created_at ? new Date(b.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false }) : '';
            if (b.type === 'audio') {
              let speakerLabel;
              if (b.speaker === 'interviewer') speakerLabel = 'Interviewer';
              else if (b.speaker === 'you') speakerLabel = 'You';
              else if (b.speaker === 'full_session') speakerLabel = 'Full Session Transcript';
              else speakerLabel = 'Audio'; // 'system', 'mixed_audio', etc.
              return `[${timeStr}] ${speakerLabel}\n${b.content}`;
            } else {
              return `[${timeStr}] AI\n**Question**: ${b.question}\n\n---\n\n**Answer**:  \n${b.answer}`;
            }
          }).join('\n\n');

          // Create container with Copy & Download buttons at the top
          const wrapperHtml = `
            <div style="display: flex; flex-direction: column; gap: 12px; height: 100%;">
              <div style="display: flex; justify-content: flex-end; gap: 8px; margin-bottom: 4px;">
                <button id="download-timeline-btn" class="interactive" style="display: flex; align-items: center; gap: 5px; background: rgba(59, 130, 246, 0.15); border: 1px solid rgba(59, 130, 246, 0.3); color: #60a5fa; border-radius: 6px; padding: 4px 12px; font-size: 10px; font-weight: 600; cursor: pointer; outline: none; transition: all 0.2s; -webkit-app-region: no-drag;">
                  <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>
                  Download (.txt)
                </button>
                <button id="copy-timeline-btn" class="interactive" style="background: rgba(20, 184, 166,0.15); border: 1px solid rgba(20, 184, 166,0.3); color: #5eead4; border-radius: 6px; padding: 4px 12px; font-size: 10px; font-weight: 600; cursor: pointer; outline: none; transition: all 0.2s; -webkit-app-region: no-drag;">
                  Copy Raw Timeline
                </button>
              </div>
              <div style="flex: 1;">
                ${html}
              </div>
            </div>
          `;

          showModalOverlay(`Transcript — ${title}`, wrapperHtml);

          // Add download click listener
          const downloadBtn = document.getElementById('download-timeline-btn');
          if (downloadBtn) {
            downloadBtn.addEventListener('click', () => {
              const blob = new Blob([rawText], { type: 'text/plain;charset=utf-8' });
              const url = URL.createObjectURL(blob);
              const a = document.createElement('a');
              a.href = url;
              const safeName = (title || 'session').replace(/[^a-z0-9_-]/gi, '_').toLowerCase();
              a.download = `${safeName}_transcript.txt`;
              document.body.appendChild(a);
              a.click();
              document.body.removeChild(a);
              URL.revokeObjectURL(url);
              downloadBtn.innerHTML = 'Downloaded!';
              downloadBtn.style.color = '#34d399';
              downloadBtn.style.borderColor = 'rgba(52, 211, 153, 0.4)';
              setTimeout(() => {
                downloadBtn.innerHTML = `<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg> Download (.txt)`;
                downloadBtn.style.color = '#60a5fa';
                downloadBtn.style.borderColor = 'rgba(59, 130, 246, 0.3)';
              }, 2000);
            });
          }

          // Add copy click listener
          const copyBtn = document.getElementById('copy-timeline-btn');
          if (copyBtn) {
            copyBtn.addEventListener('click', () => {
              navigator.clipboard.writeText(rawText).then(() => {
                copyBtn.textContent = 'Copied!';
                copyBtn.style.background = 'rgba(74, 222, 128, 0.15)';
                copyBtn.style.borderColor = 'rgba(74, 222, 128, 0.3)';
                copyBtn.style.color = '#4ade80';
                setTimeout(() => {
                  copyBtn.textContent = 'Copy Raw Timeline';
                  copyBtn.style.background = 'rgba(20, 184, 166,0.15)';
                  copyBtn.style.borderColor = 'rgba(20, 184, 166,0.3)';
                  copyBtn.style.color = '#5eead4';
                }, 2000);
              });
            });
          }
        } catch (err) {
          showInlineError('Failed to load transcript: ' + err.message, recentSessionsTable);
        }
      });

      // View Summary button click
      row.querySelector('.session-summary-btn').addEventListener('click', async (e) => {
        e.stopPropagation();
        try {
          showModalOverlay(`Session Summary — ${title}`, `
            <div style="text-align:center;padding:40px 0;color:var(--text-secondary);font-size:12px;">
              <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-bottom:10px;animation:spin 1s linear infinite;color:#2dd4bf;display:block;margin:0 auto 10px;"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>
              Analyzing session transcripts and generating comprehensive summary...
            </div>
          `);

          const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
          const res = await fetch(`${base}/api/v1/sessions/${s.id}`, { headers: getAuthHeaders() });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const sessionDetail = await res.json();

          const summaryText = sessionDetail.summary || `No transcript or questions were recorded during this session to generate a summary.`;

          const html = `
            <div style="display: flex; flex-direction: column; gap: 12px; height: 100%;">
              <div style="display: flex; justify-content: flex-end; gap: 8px; margin-bottom: 4px;">
                <button id="download-summary-btn" class="interactive" style="display: flex; align-items: center; gap: 5px; background: rgba(59, 130, 246, 0.15); border: 1px solid rgba(59, 130, 246, 0.3); color: #60a5fa; border-radius: 6px; padding: 4px 12px; font-size: 10px; font-weight: 600; cursor: pointer; outline: none; transition: all 0.2s; -webkit-app-region: no-drag;">
                  <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>
                  Download (.txt)
                </button>
                <button id="copy-summary-btn" class="interactive" style="background: rgba(34,197,94,0.15); border: 1px solid rgba(34,197,94,0.3); color: #4ade80; border-radius: 6px; padding: 4px 12px; font-size: 10px; font-weight: 600; cursor: pointer; outline: none; transition: all 0.2s; -webkit-app-region: no-drag;">
                  Copy Summary
                </button>
              </div>
              <div style="background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.06); padding: 14px; border-radius: 8px; flex: 1;">
                <div style="font-size: 11px; white-space: pre-wrap; line-height: 1.6; color: rgba(255,255,255,0.95);">${escapeHTML(summaryText)}</div>
              </div>
            </div>
          `;

          showModalOverlay(`Session Summary — ${title}`, html);

          const downloadSumBtn = document.getElementById('download-summary-btn');
          if (downloadSumBtn) {
            downloadSumBtn.addEventListener('click', () => {
              const blob = new Blob([summaryText], { type: 'text/plain;charset=utf-8' });
              const url = URL.createObjectURL(blob);
              const a = document.createElement('a');
              a.href = url;
              const safeName = (title || 'session').replace(/[^a-z0-9_-]/gi, '_').toLowerCase();
              a.download = `${safeName}_summary.txt`;
              document.body.appendChild(a);
              a.click();
              document.body.removeChild(a);
              URL.revokeObjectURL(url);
              downloadSumBtn.innerHTML = 'Downloaded!';
              downloadSumBtn.style.color = '#34d399';
              downloadSumBtn.style.borderColor = 'rgba(52, 211, 153, 0.4)';
              setTimeout(() => {
                downloadSumBtn.innerHTML = `<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg> Download (.txt)`;
                downloadSumBtn.style.color = '#60a5fa';
                downloadSumBtn.style.borderColor = 'rgba(59, 130, 246, 0.3)';
              }, 2000);
            });
          }

          const copySumBtn = document.getElementById('copy-summary-btn');
          if (copySumBtn) {
            copySumBtn.addEventListener('click', () => {
              navigator.clipboard.writeText(summaryText).then(() => {
                copySumBtn.textContent = 'Copied!';
                setTimeout(() => { copySumBtn.textContent = 'Copy Summary'; }, 2000);
              });
            });
          }
        } catch (err) {
          showInlineError('Failed to load session summary: ' + err.message, recentSessionsTable);
        }
      });

      // Delete button click
      row.querySelector('.session-delete-btn').addEventListener('click', async (e) => {
        e.stopPropagation();
        // Inline confirm via modal overlay instead of OS confirm()
        showModalOverlay('Delete Session', `
          <div style="text-align:center;padding:8px 0;">
            <div style="font-size:12px;color:rgba(255,255,255,0.8);margin-bottom:20px;">Are you sure you want to permanently delete <strong>${escapeHTML(title)}</strong>?</div>
            <div style="display:flex;gap:10px;justify-content:center;">
              <button id="confirm-delete-yes" style="padding:8px 22px;background:rgba(239,68,68,0.2);border:1px solid rgba(239,68,68,0.5);color:#fca5a5;border-radius:7px;cursor:pointer;font-size:11px;">Delete</button>
              <button id="confirm-delete-no" style="padding:8px 22px;background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.1);color:rgba(255,255,255,0.7);border-radius:7px;cursor:pointer;font-size:11px;">Cancel</button>
            </div>
          </div>
        `);
        // Wire up confirm buttons after modal renders
        setTimeout(() => {
          const yesBtn = document.getElementById('confirm-delete-yes');
          const noBtn = document.getElementById('confirm-delete-no');
          const overlay = document.getElementById('stealth-modal-overlay');
          if (noBtn) noBtn.addEventListener('click', () => overlay && overlay.remove());
          if (yesBtn) yesBtn.addEventListener('click', async () => {
            if (overlay) overlay.remove();
            try {
              const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
              const deleteRes = await fetch(`${base}/api/v1/sessions/${s.id}`, { method: 'DELETE', headers: getAuthHeaders() });
              if (deleteRes.ok) {
                await loadRecentSessions();
              } else {
                showInlineError('Failed to delete session.', recentSessionsTable);
              }
            } catch (err) {
              console.error('[Recent Sessions] Delete error:', err.message);
              showInlineError('Delete failed: ' + err.message, recentSessionsTable);
            }
          });
        }, 50);
      });

      recentSessionsTable.appendChild(row);
    });

  } catch (e) {
    recentSessionsTable.innerHTML = `<div style="text-align:center;padding:30px 0;color:#ef4444;font-size:12px;">Failed to load sessions: ${escapeHTML(e.message)}</div>`;
    console.error('[Recent Sessions] Load error:', e.message);
  }
}

// ── Inline Error Banner ────────────────────────────────────────────────────────
// Shows a self-dismissing red error strip inside `container` (defaults to setupView)
// instead of raising a blocking OS alert().
function showInlineError(msg, container) {
  const target = container || document.getElementById('setup-view') || document.body;
  const existing = target.querySelector('.inline-error-banner');
  if (existing) existing.remove();

  const banner = document.createElement('div');
  banner.className = 'inline-error-banner';
  banner.style.cssText = [
    'display:flex', 'align-items:center', 'gap:8px',
    'background:rgba(239,68,68,0.12)', 'border:1px solid rgba(239,68,68,0.45)',
    'color:#fca5a5', 'border-radius:8px', 'padding:9px 12px',
    'font-size:11px', 'line-height:1.4', 'margin:6px 0',
    'animation:fadeInDown 0.2s ease', 'position:relative', 'z-index:9'
  ].join(';');
  banner.innerHTML = `<span style="font-size:14px;flex-shrink:0;"></span><span style="flex:1;">${escapeHTML(msg)}</span>`
    + `<button class="inline-error-close interactive" style="background:none;border:none;color:#fca5a5;cursor:pointer;font-size:14px;padding:0 0 0 6px;line-height:1;">×</button>`;
  // A listener, not onclick="": the page's CSP blocks inline handlers.
  banner.querySelector('.inline-error-close').addEventListener('click', () => banner.remove());
  target.prepend(banner);
  setTimeout(() => { if (banner.parentElement) banner.remove(); }, 5000);
}

// Modal overlay helper to display transcripts and summaries dynamically
function showModalOverlay(title, contentHtml) {
  let modal = document.getElementById('stealth-modal-overlay');
  if (!modal) {
    modal = document.createElement('div');
    modal.id = 'stealth-modal-overlay';
    modal.style.cssText = `
      position: absolute;
      top: 0;
      left: 0;
      width: 100%;
      height: 100%;
      background: rgba(10, 10, 12, 0.96);
      backdrop-filter: blur(16px);
      z-index: 10000;
      display: flex;
      flex-direction: column;
      padding: 18px 20px;
      box-sizing: border-box;
      animation: fadeIn 0.15s ease-out;
      border-radius: 16px;
      border: 1px solid rgba(255,255,255,0.08);
      box-shadow: 0 10px 40px rgba(0,0,0,0.7);
    `;
    document.body.appendChild(modal);
  }

  // Expand the window to 800x580 so the entire transcript / summary modal is fully visible and readable
  pendingProgrammaticResizes++;
  window.electronAPI.resizeWindow(800, 580, toolbarPosition, false);
  window.electronAPI.setIgnoreMouseEvents(false);

  modal.innerHTML = `
    <div style="display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid rgba(255,255,255,0.08); padding-bottom: 10px; margin-bottom: 12px; flex-shrink: 0; -webkit-app-region: drag !important;">
      <h3 style="margin: 0; font-size: 12px; font-weight: 700; color: #fff; text-transform: uppercase; letter-spacing: 0.05em;">${escapeHTML(title)}</h3>
      <button id="modal-close-btn" class="interactive" style="background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.15); color: #fff; border-radius: 6px; padding: 4px 14px; font-size: 11px; font-weight: 600; cursor: pointer; outline: none; transition: background 0.2s; -webkit-app-region: no-drag !important;">
        Close
      </button>
    </div>
    <div style="flex: 1; overflow-y: auto; font-size: 11.5px; color: rgba(255,255,255,0.9); line-height: 1.6; padding-right: 6px;" class="custom-scrollbar">
      ${contentHtml}
    </div>
  `;

  modal.querySelector('#modal-close-btn').addEventListener('click', () => {
    modal.remove();
    // Restore window dimensions when modal closes
    if (toolbarView && toolbarView.style.display !== 'none') {
      updateWindowSize();
    } else if (recentSessionsView && recentSessionsView.style.display !== 'none') {
      pendingProgrammaticResizes++;
      window.electronAPI.resizeWindow(800, 580, 'top', false);
    } else {
      pendingProgrammaticResizes++;
      window.electronAPI.resizeWindow(600, 580, 'top', false);
    }
  });
}

// Quit app button — forcefully kills entire Electron process
const quitAppBtn = document.getElementById('quit-app-btn');
if (quitAppBtn) {
  quitAppBtn.addEventListener('click', () => {
    console.log('[Stealth] Main close button clicked.');
    window.electronAPI.quitApp();
  });
}

// Recent-view quit button
const recentViewQuitBtn = document.getElementById('recent-view-quit-btn');
if (recentViewQuitBtn) {
  recentViewQuitBtn.addEventListener('click', () => {
    console.log('[Stealth] Recent sessions view close button clicked.');
    window.electronAPI.quitApp();
  });
}

// Recent Sessions button → toggle to recent sessions page
const recentSessionsBtn = document.getElementById('recent-sessions-btn');
if (recentSessionsBtn) {
  recentSessionsBtn.addEventListener('click', () => showRecentSessionsPage());
}

// Back button on recent sessions page → back to setup
const recentSessionsBackBtn = document.getElementById('recent-sessions-back-btn');
if (recentSessionsBackBtn) {
  recentSessionsBackBtn.addEventListener('click', () => hideRecentSessionsPage());
}

// Global Context Cache population
async function loadDropdowns() {
  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const normUserId = normalizeUserId(USER_ID);

    // Fetch Resumes
    const resResume = await fetch(`${base}/api/v1/resumes?user_id=${normUserId}`, {
      headers: getAuthHeaders()
    });
    if (resResume.ok) {
      backendResumes = await resResume.json();
      if (setupResumeSelect && Array.isArray(backendResumes)) {
        setupResumeSelect.innerHTML = '<option value="">-- Select Resume --</option><option value="__upload__">Upload new resume...</option>';
        backendResumes.forEach(r => {
          const opt = document.createElement('option');
          opt.value = r.id;
          opt.textContent = `${r.file_name || 'Resume'}`;
          setupResumeSelect.appendChild(opt);
        });
      }
    }

    // Fetch Knowledge Documents (Filtered into Docs vs Prompts)
    const resDocs = await fetch(`${base}/api/v1/knowledge?user_id=${normUserId}`, {
      headers: getAuthHeaders()
    });
    if (resDocs.ok) {
      backendDocs = await resDocs.json();
      if (Array.isArray(backendDocs)) {
        const docItems = backendDocs.filter(d => d.document_type !== 'prompt');
        const promptItems = backendDocs.filter(d => d.document_type === 'prompt');

        if (setupDocSelect) {
          setupDocSelect.innerHTML = '<option value="">-- Select Reference Document --</option>';
          docItems.forEach(d => {
            const opt = document.createElement('option');
            opt.value = d.id;
            opt.textContent = `${d.document_name}`;
            setupDocSelect.appendChild(opt);
          });
        }

        if (setupPromptSelect) {
          setupPromptSelect.innerHTML = '<option value="">-- Select Custom Prompt / Instruction Rule --</option>';
          promptItems.forEach(p => {
            const opt = document.createElement('option');
            opt.value = p.id;
            opt.textContent = `${p.document_name}`;
            setupPromptSelect.appendChild(opt);
          });
        }
      }
    }

    // Fetch Recent Sessions for Step 2 Context Injector
    await loadRecentSessionsForStep2();
  } catch (e) {
    console.log('[Stealth] Could not load backend dropdowns:', e.message);
  }
}

// Recent Sessions Context select element
const setupRecentContextSelect = document.getElementById('setup-recent-context-select');

async function loadRecentSessionsForStep2() {
  if (!setupRecentContextSelect) return;
  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const normUserId = normalizeUserId(USER_ID);
    let res = await fetch(`${base}/api/v1/sessions?user_id=${encodeURIComponent(normUserId)}`, { headers: getAuthHeaders() }).catch(() => null);
    if (!res || !res.ok) {
      res = await fetch(`${base}/api/v1/sessions`, { headers: getAuthHeaders() }).catch(() => null);
    }
    if (!res || !res.ok) return;
    const sessions = await res.json();
    setupRecentContextSelect.innerHTML = '<option value="">-- Select Past Session Context to Inject --</option>';
    if (Array.isArray(sessions)) {
      sessions.forEach(s => {
        const title = s.company_name ? `${s.company_name} — ${s.role_name || 'Session'}` : (s.session_name || 'Previous Session');
        const opt = document.createElement('option');
        opt.value = s.id;
        opt.textContent = `${title}`;
        setupRecentContextSelect.appendChild(opt);
      });
    }
  } catch (e) {
    console.log('[Stealth] Could not load recent sessions for context:', e.message);
  }
}

// Automatically load dropdown options on boot
loadDropdowns();

// Additional Context Drawer Toggle
const addContextSourceBtn = document.getElementById('add-context-source-btn');
const addContextMenu = document.getElementById('add-context-menu');
const closeContextMenu = document.getElementById('close-context-menu');
const addRecentSessionContextBtn = document.getElementById('add-recent-session-context-btn');

if (addContextSourceBtn && addContextMenu) {
  addContextSourceBtn.addEventListener('click', () => {
    addContextMenu.style.display = addContextMenu.style.display === 'flex' ? 'none' : 'flex';
  });
}

if (closeContextMenu && addContextMenu) {
  closeContextMenu.addEventListener('click', () => {
    addContextMenu.style.display = 'none';
  });
}

if (addRecentSessionContextBtn && setupRecentContextSelect) {
  addRecentSessionContextBtn.addEventListener('click', () => {
    setupRecentContextSelect.style.display = setupRecentContextSelect.style.display === 'block' ? 'none' : 'block';
  });
}

const step2UploadResumeBtn = document.getElementById('step2-upload-resume-btn');
if (step2UploadResumeBtn && setupResumeFile) {
  step2UploadResumeBtn.addEventListener('click', () => setupResumeFile.click());
}

// Multi-selection tracking sets for Documents and Recent Sessions
const selectedDocIdsSet = new Set();
const selectedSessionIdsSet = new Set();

function createChip({ tag, name, theme, onRemove }) {
  const chip = document.createElement('div');

  const themes = {
    resume: {
      bg: 'linear-gradient(135deg, rgba(168, 85, 247, 0.16) 0%, rgba(147, 51, 234, 0.06) 100%)',
      border: '1px solid rgba(168, 85, 247, 0.45)',
      color: '#c084fc',
      tagBg: 'rgba(168, 85, 247, 0.25)',
      tagColor: '#e9d5ff'
    },
    doc: {
      bg: 'linear-gradient(135deg, rgba(56, 189, 248, 0.16) 0%, rgba(14, 165, 233, 0.06) 100%)',
      border: '1px solid rgba(56, 189, 248, 0.45)',
      color: '#38bdf8',
      tagBg: 'rgba(56, 189, 248, 0.25)',
      tagColor: '#bae6fd'
    },
    prompt: {
      bg: 'linear-gradient(135deg, rgba(251, 146, 60, 0.16) 0%, rgba(234, 88, 12, 0.06) 100%)',
      border: '1px solid rgba(251, 146, 60, 0.45)',
      color: '#fb923c',
      tagBg: 'rgba(251, 146, 60, 0.25)',
      tagColor: '#fed7aa'
    },
    session: {
      bg: 'linear-gradient(135deg, rgba(45, 212, 191, 0.16) 0%, rgba(20, 184, 166, 0.06) 100%)',
      border: '1px solid rgba(45, 212, 191, 0.45)',
      color: '#2dd4bf',
      tagBg: 'rgba(45, 212, 191, 0.25)',
      tagColor: '#ccfbf1'
    }
  };

  const styleConfig = themes[theme] || themes.doc;

  chip.style.cssText = `
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: ${styleConfig.bg};
    border: ${styleConfig.border};
    color: ${styleConfig.color};
    border-radius: 18px;
    padding: 3px 8px 3px 6px;
    font-size: 11px;
    font-weight: 600;
    user-select: none;
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.25);
    backdrop-filter: blur(8px);
    transition: all 0.2s ease-in-out;
    animation: fadeIn 0.18s ease-out;
    max-width: 100%;
  `;

  const tagBadge = document.createElement('span');
  tagBadge.textContent = tag;
  tagBadge.style.cssText = `
    background: ${styleConfig.tagBg};
    color: ${styleConfig.tagColor};
    font-size: 8.5px;
    font-weight: 800;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    padding: 1px 5px;
    border-radius: 6px;
    white-space: nowrap;
    display: inline-flex;
    align-items: center;
  `;

  const textSpan = document.createElement('span');
  textSpan.textContent = name;
  textSpan.style.cssText = `
    max-width: 140px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  `;
  textSpan.title = name;

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.textContent = '';
  closeBtn.style.cssText = `
    background: rgba(255, 255, 255, 0.08);
    border: none;
    color: ${styleConfig.color};
    font-size: 9.5px;
    font-weight: 800;
    cursor: pointer;
    border-radius: 50%;
    width: 15px;
    height: 15px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    line-height: 1;
    transition: all 0.2s ease;
    margin-left: 2px;
    flex-shrink: 0;
  `;
  closeBtn.addEventListener('mouseenter', () => { closeBtn.style.background = 'rgba(239, 68, 68, 0.3)'; closeBtn.style.color = '#fca5a5'; });
  closeBtn.addEventListener('mouseleave', () => { closeBtn.style.background = 'rgba(255, 255, 255, 0.08)'; closeBtn.style.color = styleConfig.color; });
  closeBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    onRemove();
  });

  chip.appendChild(tagBadge);
  chip.appendChild(textSpan);
  chip.appendChild(closeBtn);
  return chip;
}

function renderContextChips() {
  if (!selectedContextChips) return;
  selectedContextChips.innerHTML = '';
  let count = 0;

  // 1. Active Resume Chip
  if (setupResumeSelect && setupResumeSelect.value && setupResumeSelect.value !== '__upload__' && setupResumeSelect.value !== 'upload') {
    const selectedOpt = setupResumeSelect.options[setupResumeSelect.selectedIndex];
    if (selectedOpt && selectedOpt.value) {
      count++;
      const cleanName = selectedOpt.textContent.replace('', '').trim();
      const chip = createChip({
        tag: 'RESUME',
        name: cleanName,
        theme: 'resume',
        onRemove: () => {
          setupResumeSelect.value = '';
          updateResumeJdScore();
          renderContextChips();
        }
      });
      selectedContextChips.appendChild(chip);
    }
  }

  // 2. Reference Documents & Custom Prompts Chips
  selectedDocIdsSet.forEach(docId => {
    const docObj = backendDocs.find(d => String(d.id) === String(docId));
    const label = docObj ? docObj.document_name : `Doc (${String(docId).substring(0, 8)})`;
    const isPrompt = docObj && (docObj.document_type === 'prompt' || docObj.document_name.toLowerCase().includes('prompt'));
    count++;
    const chip = createChip({
      tag: isPrompt ? 'RULE' : 'REF DOC',
      name: label,
      theme: isPrompt ? 'prompt' : 'doc',
      onRemove: () => {
        selectedDocIdsSet.delete(docId);
        renderContextChips();
      }
    });
    selectedContextChips.appendChild(chip);
  });

  // 3. Recent Sessions Context Chips
  selectedSessionIdsSet.forEach(sessId => {
    const opt = Array.from(setupRecentContextSelect.options).find(o => String(o.value) === String(sessId));
    const rawLabel = opt ? opt.textContent.replace('', '').replace('-- Add Recent Session Context --', '').replace('-- Select Past Session Context to Inject --', '').replace('-- Select Past Interview Round to Inject as Memory --', '').trim() : `Session (${String(sessId).substring(0, 8)})`;
    count++;
    const chip = createChip({
      tag: 'PAST ROUND',
      name: rawLabel,
      theme: 'session',
      onRemove: () => {
        selectedSessionIdsSet.delete(sessId);
        renderContextChips();
      }
    });
    selectedContextChips.appendChild(chip);
  });

  // Update context count badge & empty state
  const contextCountBadge = document.getElementById('context-count-badge');
  if (contextCountBadge) {
    contextCountBadge.textContent = count === 0 ? 'None' : `${count} Active`;
    contextCountBadge.style.color = count === 0 ? 'var(--text-muted)' : '#2dd4bf';
    contextCountBadge.style.background = count === 0 ? 'rgba(255,255,255,0.05)' : 'rgba(45,212,191,0.14)';
  }

  const contextEmptyPlaceholder = document.getElementById('context-empty-placeholder');
  if (contextEmptyPlaceholder) {
    contextEmptyPlaceholder.style.display = count === 0 ? 'flex' : 'none';
  }
}

// Category Filter Buttons Switching Logic
const filterDocsBtn = document.getElementById('filter-docs-btn');
const filterPromptsBtn = document.getElementById('filter-prompts-btn');
const filterSessionsBtn = document.getElementById('filter-sessions-btn');

const contextDocsSection = document.getElementById('context-docs-section');
const contextPromptsSection = document.getElementById('context-prompts-section');
const contextSessionsSection = document.getElementById('context-sessions-section');
const contextTabHelperText = document.getElementById('context-tab-helper-text');

const setupPromptSelect = document.getElementById('setup-prompt-select');

function setContextFilterTab(activeTab) {
  const tabs = [
    {
      btn: filterDocsBtn,
      sec: contextDocsSection,
      name: 'docs',
      helper: 'Reference notes, cheat sheets & STAR stories the AI will consult for technical answers.'
    },
    {
      btn: filterPromptsBtn,
      sec: contextPromptsSection,
      name: 'prompts',
      helper: 'Custom behavioral rules to instruct how the AI should talk or format responses.'
    },
    {
      btn: filterSessionsBtn,
      sec: contextSessionsSection,
      name: 'sessions',
      helper: 'Memory from a previous interview round to keep questions & answers consistent.'
    }
  ];

  tabs.forEach(t => {
    if (!t.btn || !t.sec) return;
    if (t.name === activeTab) {
      t.sec.style.display = t.name === 'sessions' ? 'block' : 'flex';
      t.btn.style.background = 'rgba(45,212,191,0.18)';
      t.btn.style.borderColor = 'rgba(45,212,191,0.4)';
      t.btn.style.color = '#2dd4bf';
      if (contextTabHelperText) contextTabHelperText.textContent = t.helper;
    } else {
      t.sec.style.display = 'none';
      t.btn.style.background = 'transparent';
      t.btn.style.borderColor = 'transparent';
      t.btn.style.color = '#888';
    }
  });
}

if (filterDocsBtn) filterDocsBtn.addEventListener('click', () => setContextFilterTab('docs'));
if (filterPromptsBtn) filterPromptsBtn.addEventListener('click', () => setContextFilterTab('prompts'));
if (filterSessionsBtn) filterSessionsBtn.addEventListener('click', () => setContextFilterTab('sessions'));

// Reference Documents dropdown selection
if (setupDocSelect) {
  setupDocSelect.addEventListener('change', () => {
    const val = setupDocSelect.value;
    if (val) {
      selectedDocIdsSet.add(val);
      setupDocSelect.value = ''; // Auto-reset dropdown back to placeholder
      if (addContextMenu) addContextMenu.style.display = 'none'; // Auto-collapse menu
      renderContextChips();
    }
  });
}

// Custom Prompts dropdown selection
if (setupPromptSelect) {
  setupPromptSelect.addEventListener('change', () => {
    const val = setupPromptSelect.value;
    if (val) {
      selectedDocIdsSet.add(val);
      setupPromptSelect.value = ''; // Auto-reset dropdown back to placeholder
      if (addContextMenu) addContextMenu.style.display = 'none'; // Auto-collapse menu
      renderContextChips();
    }
  });
}

// Recent Session Context dropdown selection
if (setupRecentContextSelect) {
  setupRecentContextSelect.addEventListener('change', () => {
    const val = setupRecentContextSelect.value;
    if (val) {
      selectedSessionIdsSet.add(val);
      setupRecentContextSelect.value = ''; // Auto-reset dropdown back to placeholder
      if (addContextMenu) addContextMenu.style.display = 'none'; // Auto-collapse menu
      renderContextChips();
    }
  });
}

// Dropdown change handlers to open file selector
setupResumeSelect.addEventListener('change', () => {
  if (setupResumeSelect.value === '__upload__' || setupResumeSelect.value === 'upload') {
    setupResumeFile.click();
    setupResumeSelect.value = '';
    renderContextChips();
    return;
  }
  updateResumeJdScore();
  renderContextChips();
});

// Initialize context chips state on boot
renderContextChips();

let scoreDebounceTimeout;
function debounceUpdateScore() {
  clearTimeout(scoreDebounceTimeout);
  scoreDebounceTimeout = setTimeout(() => {
    updateResumeJdScore();
  }, 800);
}

setupJd.addEventListener('input', debounceUpdateScore);
setupCompany.addEventListener('input', debounceUpdateScore);
setupRole.addEventListener('input', debounceUpdateScore);

// ── Live Upload & Prompt Status Banner Helper ──────────────────────────────
function setStep2UploadStatus(message, type = 'uploading', autoDismissMs = 0) {
  const statusEl = document.getElementById('step2-upload-status');
  const spinnerEl = document.getElementById('step2-upload-spinner');
  const textEl = document.getElementById('step2-upload-text');
  if (!statusEl || !textEl) return;

  statusEl.className = `upload-status-banner ${type}`;
  statusEl.style.display = 'flex';
  textEl.textContent = message;

  if (spinnerEl) {
    spinnerEl.style.display = type === 'uploading' ? 'inline-block' : 'none';
    if (type === 'error') {
      spinnerEl.className = 'upload-spinner upload-spinner-danger';
    } else {
      spinnerEl.className = 'upload-spinner';
    }
  }

  if (autoDismissMs > 0) {
    setTimeout(() => {
      if (statusEl && statusEl.textContent.includes(message)) {
        statusEl.style.display = 'none';
      }
    }, autoDismissMs);
  }
}

// Extra Context Action Buttons
const inputPromptBtn = document.getElementById('input-prompt-btn');
const uploadDocBtn = document.getElementById('upload-doc-btn');
const step2UploadResumeBtnEl = document.getElementById('step2-upload-resume-btn');

const promptModal = document.getElementById('prompt-modal');
const modalPromptName = document.getElementById('modal-prompt-name');
const modalPromptContent = document.getElementById('modal-prompt-content');
const modalPromptCancel = document.getElementById('modal-prompt-cancel');
const modalPromptSave = document.getElementById('modal-prompt-save');
const modalPromptStatus = document.getElementById('modal-prompt-status');
const modalPromptStatusText = document.getElementById('modal-prompt-status-text');
const modalPromptSpinner = document.getElementById('modal-prompt-spinner');

function updateModalPromptTypingStatus() {
  if (!modalPromptStatus || !modalPromptStatusText) return;
  const nameLen = modalPromptName ? modalPromptName.value.trim().length : 0;
  const contentLen = modalPromptContent ? modalPromptContent.value.trim().length : 0;
  if (nameLen > 0 || contentLen > 0) {
    modalPromptStatus.className = 'upload-status-banner uploading';
    modalPromptStatus.style.display = 'flex';
    if (modalPromptSpinner) modalPromptSpinner.style.display = 'none';
    modalPromptStatusText.innerHTML = `<span class="typing-dot-pulse"></span> Drafting instruction prompt (${contentLen} chars)...`;
  } else {
    modalPromptStatus.style.display = 'none';
  }
}

if (modalPromptName) modalPromptName.addEventListener('input', updateModalPromptTypingStatus);
if (modalPromptContent) modalPromptContent.addEventListener('input', updateModalPromptTypingStatus);

if (inputPromptBtn && promptModal) {
  inputPromptBtn.addEventListener('click', () => {
    modalPromptName.value = '';
    modalPromptContent.value = '';
    if (modalPromptStatus) modalPromptStatus.style.display = 'none';
    promptModal.style.display = 'flex';
  });
}

if (modalPromptCancel && promptModal) {
  modalPromptCancel.addEventListener('click', () => {
    promptModal.style.display = 'none';
  });
}

if (modalPromptSave && promptModal) {
  modalPromptSave.addEventListener('click', async () => {
    const promptName = modalPromptName.value.trim();
    const promptContent = modalPromptContent.value.trim();
    if (!promptName || !promptContent) {
      if (modalPromptStatus && modalPromptStatusText) {
        modalPromptStatus.className = 'upload-status-banner error';
        modalPromptStatus.style.display = 'flex';
        if (modalPromptSpinner) modalPromptSpinner.style.display = 'none';
        modalPromptStatusText.textContent = 'Please enter both a Prompt Name and Content.';
      }
      return;
    }

    modalPromptSave.disabled = true;
    modalPromptSave.innerHTML = '<span class="upload-spinner" style="width:10px;height:10px;"></span> Uploading...';
    if (modalPromptStatus && modalPromptStatusText) {
      modalPromptStatus.className = 'upload-status-banner uploading';
      modalPromptStatus.style.display = 'flex';
      if (modalPromptSpinner) modalPromptSpinner.style.display = 'inline-block';
      modalPromptStatusText.textContent = `Uploading custom prompt "${promptName}" to knowledge base...`;
    }

    try {
      const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
      const res = await fetch(`${base}/api/v1/knowledge`, {
        method: 'POST',
        headers: getAuthHeaders({
          'Content-Type': 'application/json'
        }),
        body: JSON.stringify({
          user_id: USER_ID,
          document_name: promptName,
          document_type: 'prompt',
          content: promptContent
        })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      backendDocs.push(data);
      await loadDropdowns();
      setupDocSelect.value = data.id;

      if (modalPromptStatus && modalPromptStatusText) {
        modalPromptStatus.className = 'upload-status-banner success';
        if (modalPromptSpinner) modalPromptSpinner.style.display = 'none';
        modalPromptStatusText.textContent = `Prompt "${promptName}" uploaded successfully!`;
      }
      setStep2UploadStatus(`Custom prompt "${promptName}" added to knowledge bank`, 'success', 3500);
      setTimeout(() => {
        promptModal.style.display = 'none';
      }, 700);
    } catch (e) {
      console.error('[Stealth] Custom prompt save failed:', e.message);
      if (modalPromptStatus && modalPromptStatusText) {
        modalPromptStatus.className = 'upload-status-banner error';
        if (modalPromptSpinner) modalPromptSpinner.style.display = 'none';
        modalPromptStatusText.textContent = `Upload failed: ${e.message}`;
      }
      showInlineError('Failed to save custom prompt instructions.', document.getElementById('setup-step-2'));
    } finally {
      modalPromptSave.disabled = false;
      modalPromptSave.textContent = 'Save';
    }
  });
}

if (uploadDocBtn) {
  uploadDocBtn.addEventListener('click', () => {
    setupDocFile.click();
  });
}

// Resume-JD Match Scoring function
async function updateResumeJdScore() {
  const scoreSpan = document.getElementById('resume-jd-score');
  if (!scoreSpan) return;

  const resumeId = setupResumeSelect.value;
  if (!resumeId) {
    scoreSpan.style.display = 'none';
    return;
  }

  const resumeObj = backendResumes.find(r => r.id === resumeId);
  if (!resumeObj) {
    scoreSpan.style.display = 'none';
    return;
  }

  scoreSpan.style.display = 'inline-block';
  scoreSpan.textContent = 'Scoring...';
  scoreSpan.style.color = '#38bdf8';
  scoreSpan.style.background = 'rgba(56,189,248,0.1)';

  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const res = await fetch(`${base}/api/v1/answers/transcript`, {
      method: 'POST',
      headers: getAuthHeaders({
        'Content-Type': 'application/json'
      }),
      body: JSON.stringify({
        resume_content: resumeObj.parsed_content,
        jd_content: setupJd.value.trim(),
        role: setupRole.value.trim() || 'Software Engineer',
        company: setupCompany.value.trim() || 'Target Company'
      })
    });

    if (res.ok) {
      const data = await res.json();
      const scoreNum = parseInt(data.answer);
      if (!isNaN(scoreNum)) {
        scoreSpan.textContent = `Match: ${scoreNum}%`;
        if (scoreNum >= 80) {
          scoreSpan.style.color = '#10b981';
          scoreSpan.style.background = 'rgba(16,185,129,0.1)';
        } else if (scoreNum >= 50) {
          scoreSpan.style.color = '#f59e0b';
          scoreSpan.style.background = 'rgba(245,158,11,0.1)';
        } else {
          scoreSpan.style.color = '#ef4444';
          scoreSpan.style.background = 'rgba(239,68,68,0.1)';
        }
      } else {
        scoreSpan.textContent = 'Match: N/A';
      }
    } else {
      scoreSpan.textContent = 'Match: Error';
    }
  } catch (e) {
    console.error('[Stealth] Score calculation error:', e);
    scoreSpan.textContent = 'Match: Offline';
  }
}

// File upload event handlers (with live visual progress feedback)
setupResumeFile.addEventListener('change', async () => {
  if (!setupResumeFile.files.length) return;
  const file = setupResumeFile.files[0];
  const formData = new FormData();
  formData.append('file', file);
  formData.append('user_id', normalizeUserId(USER_ID));

  const uploadBtn = document.getElementById('step2-upload-resume-btn');
  if (uploadBtn) {
    uploadBtn.innerHTML = '<span class="upload-spinner" style="width:10px;height:10px;"></span> Uploading...';
    uploadBtn.classList.add('btn-uploading-active');
  }
  setStep2UploadStatus(`Uploading & parsing candidate resume: "${file.name}"...`, 'uploading');

  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const _tok3 = (typeof AUTH_TOKEN !== 'undefined' && AUTH_TOKEN) ? AUTH_TOKEN : (localStorage.getItem('roundmate_token') || '');
    const res = await fetch(`${base}/api/v1/resumes/upload`, {
      method: 'POST',
      headers: _tok3 ? { 'Authorization': `Bearer ${_tok3}` } : {},
      body: formData
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    backendResumes.push(data);
    await loadDropdowns();
    setupResumeSelect.value = data.id;
    renderContextChips();
    setStep2UploadStatus(`Resume "${file.name}" uploaded and parsed successfully!`, 'success', 3500);

    if (uploadBtn) {
      uploadBtn.innerHTML = 'Uploaded';
      setTimeout(() => {
        uploadBtn.innerHTML = 'Upload';
        uploadBtn.classList.remove('btn-uploading-active');
      }, 1500);
    }
  } catch (e) {
    console.warn('[Stealth] Remote resume upload failed — falling back to local file parsing:', e.message);
    try {
      const text = await file.text();
      const localResume = {
        id: 'local_res_' + Date.now(),
        file_name: file.name,
        parsed_content: text
      };
      backendResumes.push(localResume);
      const opt = document.createElement('option');
      opt.value = localResume.id;
      opt.textContent = `${localResume.file_name}`;
      setupResumeSelect.appendChild(opt);
      setupResumeSelect.value = localResume.id;
      renderContextChips();
      setStep2UploadStatus(`Local resume "${file.name}" loaded successfully!`, 'success', 3500);

      if (uploadBtn) {
        uploadBtn.innerHTML = 'Loaded';
        setTimeout(() => {
          uploadBtn.innerHTML = 'Upload';
          uploadBtn.classList.remove('btn-uploading-active');
        }, 1500);
      }
    } catch (readErr) {
      console.error('[Stealth] Local resume read failed:', readErr);
      setStep2UploadStatus(`Failed to parse resume "${file.name}": ${readErr.message}`, 'error', 5000);
      showInlineError('Failed to read resume file.', document.getElementById('setup-step-2'));
      if (uploadBtn) {
        uploadBtn.innerHTML = 'Upload';
        uploadBtn.classList.remove('btn-uploading-active');
      }
    }
  } finally {
    setupResumeFile.value = '';
  }
});

setupDocFile.addEventListener('change', async () => {
  if (!setupDocFile.files.length) return;
  const file = setupDocFile.files[0];
  const formData = new FormData();
  formData.append('file', file);
  formData.append('document_type', 'document');
  formData.append('user_id', normalizeUserId(USER_ID));

  if (uploadDocBtn) {
    uploadDocBtn.innerHTML = '<span class="upload-spinner" style="width:10px;height:10px;"></span> Uploading...';
    uploadDocBtn.classList.add('btn-uploading-active');
  }
  setStep2UploadStatus(`Uploading reference document: "${file.name}"...`, 'uploading');

  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const res = await fetch(`${base}/api/v1/knowledge/upload`, {
      method: 'POST',
      headers: getAuthHeaders(),
      body: formData
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    backendDocs.push(data);
    await loadDropdowns();
    selectedDocIdsSet.add(data.id);
    if (addContextMenu) addContextMenu.style.display = 'none';
    renderContextChips();
    setStep2UploadStatus(`Document "${file.name}" added to knowledge bank!`, 'success', 3500);

    if (uploadDocBtn) {
      uploadDocBtn.innerHTML = 'Uploaded';
      setTimeout(() => {
        uploadDocBtn.innerHTML = 'Upload Doc';
        uploadDocBtn.classList.remove('btn-uploading-active');
      }, 1500);
    }
  } catch (e) {
    console.warn('[Stealth] Remote document upload failed — falling back to local file parsing:', e.message);
    try {
      const text = await file.text();
      const localDoc = {
        id: 'local_doc_' + Date.now(),
        document_name: file.name,
        document_type: 'document',
        content: text
      };
      backendDocs.push(localDoc);
      selectedDocIdsSet.add(localDoc.id);
      if (addContextMenu) addContextMenu.style.display = 'none';
      renderContextChips();
      setStep2UploadStatus(`Local document "${file.name}" attached to memory!`, 'success', 3500);

      if (uploadDocBtn) {
        uploadDocBtn.innerHTML = 'Loaded';
        setTimeout(() => {
          uploadDocBtn.innerHTML = 'Upload Doc';
          uploadDocBtn.classList.remove('btn-uploading-active');
        }, 1500);
      }
    } catch (readErr) {
      console.error('[Stealth] Local document read failed:', readErr);
      setStep2UploadStatus(`Failed to parse document "${file.name}": ${readErr.message}`, 'error', 5000);
      showInlineError('Failed to read reference document file.', document.getElementById('setup-step-2'));
      if (uploadDocBtn) {
        uploadDocBtn.innerHTML = 'Upload Doc';
        uploadDocBtn.classList.remove('btn-uploading-active');
      }
    }
  } finally {
    setupDocFile.value = '';
  }
});

// Dropdown/Badges session type bindings via Native Radio Group
const sessionTypeRadios = document.querySelectorAll('input[name="session_type"]');
const typeBadges = document.querySelectorAll('.type-badge');

sessionTypeRadios.forEach(radio => {
  radio.addEventListener('change', () => {
    if (radio.checked) {
      selectedSessionType = radio.value;
      sessionTypeRadios.forEach(r => {
        const badge = r.parentElement?.querySelector('.type-badge') || r.nextElementSibling;
        if (badge) badge.classList.toggle('active', r.checked);
      });
    }
  });
});

typeBadges.forEach(badge => {
  badge.addEventListener('click', () => {
    const radio = badge.parentElement?.querySelector('input[type="radio"]');
    if (radio) {
      radio.checked = true;
      radio.dispatchEvent(new Event('change'));
    } else {
      setSessionType(badge.getAttribute('data-type'));
    }
  });
});

// Step navigation elements
const setupBackBtn = document.getElementById('setup-back-btn');
const setupNextBtn = document.getElementById('setup-next-btn');

const step1Container = document.getElementById('setup-step-1');
const step2Container = document.getElementById('setup-step-2');
const step3Container = document.getElementById('setup-step-3');

const stepNum1 = document.getElementById('step-num-1');
const stepNum2 = document.getElementById('step-num-2');
const stepNum3 = document.getElementById('step-num-3');

const stepText1 = document.getElementById('step-text-1');
const stepText2 = document.getElementById('step-text-2');
const stepText3 = document.getElementById('step-text-3');

const stepLine1 = document.getElementById('step-line-1');
const stepLine2 = document.getElementById('step-line-2');

let currentStep = 1;

function updateWizardView() {
  step1Container.style.display = 'none';
  step2Container.style.display = 'none';
  step3Container.style.display = 'none';

  const indicators = [
    { num: stepNum1, text: stepText1 },
    { num: stepNum2, text: stepText2 },
    { num: stepNum3, text: stepText3 }
  ];

  indicators.forEach((ind, i) => {
    const stepIdx = i + 1;
    if (stepIdx < currentStep) {
      ind.num.style.background = '#10b981';
      ind.num.style.borderColor = '#10b981';
      ind.num.textContent = '';
      ind.num.style.color = '#fff';
      ind.text.style.color = '#10b981';
    } else if (stepIdx === currentStep) {
      ind.num.style.background = '#ffffff';
      ind.num.style.borderColor = '#ffffff';
      ind.num.textContent = stepIdx;
      ind.num.style.color = '#0a0a0f';
      ind.text.style.color = 'var(--text-primary)';
    } else {
      ind.num.style.background = 'rgba(255,255,255,0.04)';
      ind.num.style.borderColor = 'rgba(255,255,255,0.08)';
      ind.num.textContent = stepIdx;
      ind.num.style.color = 'var(--text-muted)';
      ind.text.style.color = 'var(--text-muted)';
    }
  });

  stepLine1.style.background = currentStep > 1 ? '#ffffff' : 'rgba(255,255,255,0.06)';
  stepLine2.style.background = currentStep > 2 ? '#ffffff' : 'rgba(255,255,255,0.06)';

  if (currentStep === 1) {
    step1Container.style.display = 'flex';
    step1Container.style.flexDirection = 'column';
    setupBackBtn.style.display = 'none';
    setupNextBtn.style.display = 'block';
    startSessionBtn.style.display = 'none';
  } else if (currentStep === 2) {
    step2Container.style.display = 'flex';
    step2Container.style.flexDirection = 'column';
    setupBackBtn.style.display = 'block';
    setupNextBtn.style.display = 'block';
    startSessionBtn.style.display = 'none';
  } else if (currentStep === 3) {
    step3Container.style.display = 'flex';
    step3Container.style.flexDirection = 'column';
    setupBackBtn.style.display = 'block';
    setupNextBtn.style.display = 'none';
    startSessionBtn.style.display = 'block';

    // Update Step 3 Status (No tokens or token costs displayed)
    const tokenStatus = getDesktopUserTokenStatus();
    const tokenIcon = document.getElementById('desktop-token-icon');
    const tokenTitle = document.getElementById('desktop-token-title');
    const tokenSubtitle = document.getElementById('desktop-token-subtitle');
    const planExpiryBadge = document.getElementById('desktop-plan-expiry-badge');
    const tokenBox = document.getElementById('desktop-token-status-box');

    const formatPackExpiryDate = (timestamp) => {
      let d;
      if (!timestamp) {
        d = new Date('2099-12-31T23:59:59.000Z');
      } else if (typeof timestamp === 'string') {
        d = new Date(timestamp);
      } else {
        const ms = timestamp < 1e11 ? timestamp * 1000 : timestamp;
        d = new Date(ms);
      }
      if (isNaN(d.getTime())) {
        d = new Date();
        d.setFullYear(d.getFullYear() + 1);
      }
      const now = new Date();
      const diffDays = Math.ceil((d.getTime() - now.getTime()) / (1000 * 60 * 60 * 24));
      const formattedDate = d.toLocaleDateString('en-US', { day: 'numeric', month: 'short', year: 'numeric' });
      if (diffDays > 0 && diffDays <= 365) {
        return `Exp: ${formattedDate} (${diffDays}d left)`;
      }
      return `Exp: ${formattedDate}`;
    };

    startSessionBtn.style.opacity = '1';
    startSessionBtn.textContent = 'Start Session & Collapse';

    if (tokenStatus.isPro) {
      if (tokenBox) {
        tokenBox.style.display = 'flex';
        tokenBox.style.background = 'rgba(20, 184, 166, 0.08)';
        tokenBox.style.borderColor = 'rgba(20, 184, 166, 0.25)';
      }
      if (tokenIcon) tokenIcon.textContent = '';
      const currentPlan = tokenStatus.subscription?.planTitle || 'Unlimited Pro';
      if (tokenTitle) tokenTitle.textContent = currentPlan.includes('Pass') || currentPlan.includes('Active') ? currentPlan : `${currentPlan} Active`;
      if (tokenSubtitle) tokenSubtitle.textContent = 'Unlimited live interview streaming & background memory.';
      if (planExpiryBadge) {
        planExpiryBadge.textContent = formatPackExpiryDate(tokenStatus.subscription?.expiresAt);
        planExpiryBadge.style.color = '#2dd4bf';
        planExpiryBadge.style.background = 'rgba(45, 212, 191, 0.12)';
        planExpiryBadge.style.borderColor = 'rgba(45, 212, 191, 0.35)';
      }
    } else {
      // Don't show tokens or token costs in Step 3
      if (tokenBox) {
        tokenBox.style.display = 'none';
      }
    }
  }
}

// ── Worldwide Dynamic Company Autocomplete ────────────────────────────────────
const POPULAR_GLOBAL_COMPANIES = [
  { name: 'Google', domain: 'google.com' },
  { name: 'Microsoft', domain: 'microsoft.com' },
  { name: 'Amazon', domain: 'amazon.com' },
  { name: 'Apple', domain: 'apple.com' },
  { name: 'Meta', domain: 'meta.com' },
  { name: 'Netflix', domain: 'netflix.com' },
  { name: 'Nvidia', domain: 'nvidia.com' },
  { name: 'OpenAI', domain: 'openai.com' },
  { name: 'Anthropic', domain: 'anthropic.com' },
  { name: 'Stripe', domain: 'stripe.com' },
  { name: 'Uber', domain: 'uber.com' },
  { name: 'Airbnb', domain: 'airbnb.com' },
  { name: 'Spotify', domain: 'spotify.com' },
  { name: 'Adobe', domain: 'adobe.com' },
  { name: 'Salesforce', domain: 'salesforce.com' },
  { name: 'Oracle', domain: 'oracle.com' },
  { name: 'IBM', domain: 'ibm.com' },
  { name: 'Cisco', domain: 'cisco.com' },
  { name: 'Intel', domain: 'intel.com' },
  { name: 'AMD', domain: 'amd.com' },
  { name: 'Qualcomm', domain: 'qualcomm.com' },
  { name: 'Tesla', domain: 'tesla.com' },
  { name: 'SpaceX', domain: 'spacex.com' },
  { name: 'Twitter / X', domain: 'x.com' },
  { name: 'LinkedIn', domain: 'linkedin.com' },
  { name: 'ByteDance', domain: 'bytedance.com' },
  { name: 'Tencent', domain: 'tencent.com' },
  { name: 'Alibaba', domain: 'alibaba.com' },
  { name: 'Infosys', domain: 'infosys.com' },
  { name: 'Tata Consultancy Services', domain: 'tcs.com' },
  { name: 'Wipro', domain: 'wipro.com' },
  { name: 'HCL Technologies', domain: 'hcltech.com' },
  { name: 'Accenture', domain: 'accenture.com' },
  { name: 'Cognizant', domain: 'cognizant.com' },
  { name: 'Capgemini', domain: 'capgemini.com' },
  { name: 'Deloitte', domain: 'deloitte.com' },
  { name: 'PwC', domain: 'pwc.com' },
  { name: 'EY (Ernst & Young)', domain: 'ey.com' },
  { name: 'KPMG', domain: 'kpmg.com' },
  { name: 'Goldman Sachs', domain: 'goldmansachs.com' },
  { name: 'JPMorgan Chase', domain: 'jpmorgan.com' },
  { name: 'Morgan Stanley', domain: 'morganstanley.com' },
  { name: 'Citadel', domain: 'citadel.com' },
  { name: 'Jane Street', domain: 'janestreet.com' },
  { name: 'Two Sigma', domain: 'twosigma.com' },
  { name: 'Palantir', domain: 'palantir.com' },
  { name: 'Snowflake', domain: 'snowflake.com' },
  { name: 'Databricks', domain: 'databricks.com' },
  { name: 'Canva', domain: 'canva.com' },
  { name: 'Figma', domain: 'figma.com' },
  { name: 'Atlassian', domain: 'atlassian.com' },
  { name: 'DoorDash', domain: 'doordash.com' },
  { name: 'Instacart', domain: 'instacart.com' },
  { name: 'Robinhood', domain: 'robinhood.com' },
  { name: 'Coinbase', domain: 'coinbase.com' },
  { name: 'Shopify', domain: 'shopify.com' },
  { name: 'Twilio', domain: 'twilio.com' },
  { name: 'Zoom', domain: 'zoom.us' },
  { name: 'Slack', domain: 'slack.com' }
];

function initCompanyAutocomplete(inputEl, dropdownEl, nextFocusEl) {
  if (!inputEl || !dropdownEl) return;

  let debounceTimer = null;
  let inflight = null;
  let activeIndex = -1;
  let currentSuggestions = [];

  function closeDropdown() {
    dropdownEl.style.display = 'none';
    dropdownEl.innerHTML = '';
    activeIndex = -1;
    currentSuggestions = [];
  }

  function selectItem(item) {
    inputEl.value = item.name;
    closeDropdown();
    if (nextFocusEl) {
      nextFocusEl.focus();
    }
  }

  function renderSuggestions(items) {
    currentSuggestions = items;
    activeIndex = -1;
    if (!items || items.length === 0) {
      closeDropdown();
      return;
    }

    dropdownEl.innerHTML = '';
    items.slice(0, 7).forEach((item, idx) => {
      const row = document.createElement('div');
      row.className = 'autocomplete-item interactive';
      // Names come from the company directory: set as text, never as HTML.
      const nameEl = document.createElement('span');
      nameEl.style.cssText = 'overflow:hidden; text-overflow:ellipsis; white-space:nowrap; flex:1;';
      nameEl.textContent = item.name;
      row.appendChild(nameEl);
      if (item.domain) {
        const domainEl = document.createElement('span');
        domainEl.className = 'autocomplete-item-domain';
        domainEl.textContent = item.domain;
        row.appendChild(domainEl);
      }
      row.addEventListener('mousedown', (e) => {
        e.preventDefault();
        selectItem(item);
      });
      dropdownEl.appendChild(row);
    });

    dropdownEl.style.display = 'flex';
  }

  async function fetchCompanies(query) {
    const q = query.trim().toLowerCase();
    if (!q) {
      closeDropdown();
      return;
    }

    // 1. Instant match from local curated list (0ms delay)
    const localMatches = POPULAR_GLOBAL_COMPANIES.filter(c =>
      c.name.toLowerCase().includes(q) || (c.domain && c.domain.toLowerCase().includes(q))
    );

    if (localMatches.length > 0) {
      renderSuggestions(localMatches);
    } else {
      closeDropdown();
    }

    // 2. Our backend's company directory (GET /api/v1/companies/search); a newer keystroke cancels this one
    if (!backendUrl) return;
    if (inflight) inflight.abort();
    const ctrl = new AbortController();
    inflight = ctrl;
    try {
      const res = await fetch(`${backendUrl}/api/v1/companies/search?q=${encodeURIComponent(query.trim())}&limit=8`, { signal: ctrl.signal });
      if (!res.ok) return;
      const data = await res.json();
      const remote = (Array.isArray(data && data.companies) ? data.companies : [])
        .filter(r => r && typeof r.name === 'string' && r.name.trim())
        .map(r => ({ name: r.name, domain: r.domain || '' }));
      if (remote.length === 0) return;
      const merged = [];
      const seen = new Set();
      [...remote, ...localMatches].forEach(r => {
        const key = r.name.toLowerCase();
        if (!seen.has(key)) { seen.add(key); merged.push(r); }
      });
      if (document.activeElement === inputEl && inputEl.value.trim().toLowerCase() === q) {
        renderSuggestions(merged);
      }
    } catch (err) {
      // offline / aborted: the built-in matches stay
    } finally {
      if (inflight === ctrl) inflight = null;
    }
  }

  inputEl.addEventListener('input', () => {
    clearTimeout(debounceTimer);
    const val = inputEl.value;
    if (!val || val.trim().length === 0) {
      closeDropdown();
      return;
    }
    const q = val.trim().toLowerCase();
    const localMatches = POPULAR_GLOBAL_COMPANIES.filter(c =>
      c.name.toLowerCase().includes(q) || (c.domain && c.domain.toLowerCase().includes(q))
    );
    if (localMatches.length > 0) {
      renderSuggestions(localMatches);
    } else {
      // Clear stale dropdown results immediately as user continues typing
      closeDropdown();
    }
    debounceTimer = setTimeout(() => {
      fetchCompanies(val);
    }, 120);
  });

  inputEl.addEventListener('keydown', (e) => {
    const items = dropdownEl.querySelectorAll('.autocomplete-item');
    if (!items || items.length === 0 || dropdownEl.style.display === 'none') return;

    if (e.key === 'ArrowDown') {
      e.preventDefault();
      activeIndex = (activeIndex + 1) % items.length;
      items.forEach((it, i) => it.classList.toggle('active', i === activeIndex));
      items[activeIndex]?.scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      activeIndex = (activeIndex - 1 + items.length) % items.length;
      items.forEach((it, i) => it.classList.toggle('active', i === activeIndex));
      items[activeIndex]?.scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'Enter') {
      if (activeIndex >= 0 && activeIndex < currentSuggestions.length) {
        e.preventDefault();
        selectItem(currentSuggestions[activeIndex]);
      }
    } else if (e.key === 'Escape') {
      closeDropdown();
    }
  });

  inputEl.addEventListener('blur', () => {
    setTimeout(closeDropdown, 180);
  });
}

// Initialize autocomplete on Setup Wizard and Edit Session modals
initCompanyAutocomplete(setupCompany, document.getElementById('setup-company-autocomplete'), setupRole);
initCompanyAutocomplete(document.getElementById('edit-company'), document.getElementById('edit-company-autocomplete'), document.getElementById('edit-role'));

setupNextBtn.addEventListener('click', () => {
  if (currentStep === 1) {
    if (!setupCompany.value.trim()) {
      showInlineError('Please enter a company name.', document.getElementById('setup-step-1'));
      return;
    }
    if (!setupRole.value.trim()) {
      showInlineError('Please enter a target role.', document.getElementById('setup-step-1'));
      return;
    }
    if (!setupJd.value.trim()) {
      showInlineError('Please paste the target job description (required).', document.getElementById('setup-step-1'));
      return;
    }
  }
  if (currentStep === 2) {
    if (!setupResumeSelect.value) {
      showInlineError('Please select a resume (required for background profiling).', document.getElementById('setup-step-2'));
      return;
    }
  }
  if (currentStep < 3) {
    currentStep++;
    updateWizardView();
  }
});

setupBackBtn.addEventListener('click', () => {
  if (currentStep > 1) {
    currentStep--;
    updateWizardView();
  }
});

// ── Edit Session Feature ──────────────────────────────────────────────────────
// Tracks the current live session data so the edit modal can be pre-populated.
let liveSessionData = {
  company: '',
  role: '',
  jd: '',
  resumeId: '',
  docId: ''
};

const editSessionModal = document.getElementById('edit-session-modal');
const editSessionCloseBtn = document.getElementById('edit-session-close');
const editSessionCancelBtn = document.getElementById('edit-session-cancel');
const editSessionSaveBtn = document.getElementById('edit-session-save');
const editSessionStatus = document.getElementById('edit-session-status');
const editSessionSpinner = document.getElementById('edit-session-spinner');
const editSessionStatusText = document.getElementById('edit-session-status-text');
const editCompanyInput = document.getElementById('edit-company');
const editRoleInput = document.getElementById('edit-role');
const editJdInput = document.getElementById('edit-jd');
const editResumeSelect = document.getElementById('edit-resume-select');
const editResumeFile = document.getElementById('edit-resume-file');
const editUploadResumeBtn = document.getElementById('edit-upload-resume-btn');
const editDocSelect = document.getElementById('edit-doc-select');
const editDocFile = document.getElementById('edit-doc-file');
const editUploadDocBtn = document.getElementById('edit-upload-doc-btn');
const editInputPromptBtn = document.getElementById('edit-input-prompt-btn');
const editSessionBtn = document.getElementById('edit-session-btn');

function setEditSessionStatus(message, type = 'uploading', autoDismissMs = 0) {
  if (!editSessionStatus || !editSessionStatusText) return;
  editSessionStatus.className = `upload-status-banner ${type}`;
  editSessionStatus.style.display = 'flex';
  editSessionStatusText.textContent = message;

  if (editSessionSpinner) {
    editSessionSpinner.style.display = type === 'uploading' ? 'inline-block' : 'none';
    if (type === 'error') {
      editSessionSpinner.className = 'upload-spinner upload-spinner-danger';
    } else {
      editSessionSpinner.className = 'upload-spinner';
    }
  }

  if (autoDismissMs > 0) {
    setTimeout(() => {
      if (editSessionStatus && editSessionStatusText.textContent.includes(message)) {
        editSessionStatus.style.display = 'none';
      }
    }, autoDismissMs);
  }
}

function populateEditResumeOptions(selectedId) {
  if (!editResumeSelect) return;
  editResumeSelect.innerHTML = '<option value="">-- No Resume --</option>';
  const activeId = selectedId !== undefined ? selectedId : liveSessionData.resumeId;
  backendResumes.forEach(r => {
    const opt = document.createElement('option');
    opt.value = r.id;
    opt.textContent = `${r.file_name || r.id}`;
    if (String(r.id) === String(activeId)) opt.selected = true;
    editResumeSelect.appendChild(opt);
  });
}

function populateEditDocOptions(selectedId) {
  if (!editDocSelect) return;
  editDocSelect.innerHTML = '<option value="">-- No Document / Prompt --</option>';
  const activeId = selectedId !== undefined ? selectedId : liveSessionData.docId;
  backendDocs.forEach(d => {
    const opt = document.createElement('option');
    opt.value = d.id;
    opt.textContent = (d.document_type === 'prompt' ? '' : '') + (d.document_name || d.id);
    if (String(d.id) === String(activeId)) opt.selected = true;
    editDocSelect.appendChild(opt);
  });
}

/** Opens the edit session modal and populates all fields with live session data */
function openEditSessionModal() {
  if (!editSessionModal) return;

  // Populate fields with current live session data
  if (editCompanyInput) editCompanyInput.value = liveSessionData.company || '';
  if (editRoleInput) editRoleInput.value = liveSessionData.role || '';
  if (editJdInput) editJdInput.value = liveSessionData.jd || '';

  // Populate dropdowns from cache
  populateEditResumeOptions();
  populateEditDocOptions();

  // Hide status, reset button
  if (editSessionStatus) { editSessionStatus.style.display = 'none'; }
  if (editSessionSaveBtn) {
    editSessionSaveBtn.disabled = false;
    editSessionSaveBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg> Update Session';
  }

  editSessionModal.style.display = 'flex';
  window.electronAPI.setIgnoreMouseEvents(false);
  updateWindowSize();
}

function closeEditSessionModal() {
  if (editSessionModal) editSessionModal.style.display = 'none';
  updateWindowSize();
}

if (editSessionBtn) {
  editSessionBtn.addEventListener('click', () => {
    openEditSessionModal();
  });
}
if (editSessionCloseBtn) editSessionCloseBtn.addEventListener('click', closeEditSessionModal);
if (editSessionCancelBtn) editSessionCancelBtn.addEventListener('click', closeEditSessionModal);

// Edit Session Modal Resume Upload Handler
if (editUploadResumeBtn && editResumeFile) {
  editUploadResumeBtn.addEventListener('click', () => editResumeFile.click());
  editResumeFile.addEventListener('change', async () => {
    if (!editResumeFile.files.length) return;
    const file = editResumeFile.files[0];
    const formData = new FormData();
    formData.append('file', file);
    formData.append('user_id', normalizeUserId(USER_ID));

    editUploadResumeBtn.innerHTML = '<span class="upload-spinner" style="width:10px;height:10px;"></span> Uploading...';
    editUploadResumeBtn.classList.add('btn-uploading-active');
    setEditSessionStatus(`Uploading & parsing candidate resume: "${file.name}"...`, 'uploading');

    try {
      const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
      const _tok4 = (typeof AUTH_TOKEN !== 'undefined' && AUTH_TOKEN) ? AUTH_TOKEN : (localStorage.getItem('roundmate_token') || '');
      const res = await fetch(`${base}/api/v1/resumes/upload`, {
        method: 'POST',
        headers: _tok4 ? { 'Authorization': `Bearer ${_tok4}` } : {},
        body: formData
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      backendResumes.push(data);
      await loadDropdowns();
      liveSessionData.resumeId = data.id;
      populateEditResumeOptions(data.id);
      setEditSessionStatus(`Resume "${file.name}" uploaded and selected!`, 'success', 3500);

      editUploadResumeBtn.innerHTML = 'Uploaded';
      setTimeout(() => {
        editUploadResumeBtn.innerHTML = 'Upload';
        editUploadResumeBtn.classList.remove('btn-uploading-active');
      }, 1500);
    } catch (e) {
      console.warn('[EditSession] Remote resume upload failed, falling back to local file parsing:', e.message);
      try {
        const text = await file.text();
        const localResume = {
          id: 'local_res_' + Date.now(),
          file_name: file.name,
          parsed_content: text
        };
        backendResumes.push(localResume);
        liveSessionData.resumeId = localResume.id;
        populateEditResumeOptions(localResume.id);
        setEditSessionStatus(`Local resume "${file.name}" loaded successfully!`, 'success', 3500);
        editUploadResumeBtn.innerHTML = 'Loaded';
        setTimeout(() => {
          editUploadResumeBtn.innerHTML = 'Upload';
          editUploadResumeBtn.classList.remove('btn-uploading-active');
        }, 1500);
      } catch (readErr) {
        console.error('[EditSession] Local resume read failed:', readErr);
        setEditSessionStatus(`Failed to parse resume: ${readErr.message}`, 'error', 5000);
        editUploadResumeBtn.innerHTML = 'Upload';
        editUploadResumeBtn.classList.remove('btn-uploading-active');
      }
    } finally {
      editResumeFile.value = '';
    }
  });
}

// Edit Session Modal Document Upload Handler
if (editUploadDocBtn && editDocFile) {
  editUploadDocBtn.addEventListener('click', () => editDocFile.click());
  editDocFile.addEventListener('change', async () => {
    if (!editDocFile.files.length) return;
    const file = editDocFile.files[0];
    const formData = new FormData();
    formData.append('file', file);
    formData.append('document_type', 'document');
    formData.append('user_id', normalizeUserId(USER_ID));

    editUploadDocBtn.innerHTML = '<span class="upload-spinner" style="width:10px;height:10px;"></span> Uploading...';
    editUploadDocBtn.classList.add('btn-uploading-active');
    setEditSessionStatus(`Uploading reference document: "${file.name}"...`, 'uploading');

    try {
      const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
      const res = await fetch(`${base}/api/v1/knowledge/upload`, { method: 'POST', headers: getAuthHeaders(), body: formData });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      backendDocs.push(data);
      await loadDropdowns();
      liveSessionData.docId = data.id;
      populateEditDocOptions(data.id);
      setEditSessionStatus(`Document "${file.name}" added to knowledge bank!`, 'success', 3500);

      editUploadDocBtn.innerHTML = 'Uploaded';
      setTimeout(() => {
        editUploadDocBtn.innerHTML = 'Upload Doc';
        editUploadDocBtn.classList.remove('btn-uploading-active');
      }, 1500);
    } catch (e) {
      console.warn('[EditSession] Remote doc upload failed, falling back to local:', e.message);
      try {
        const text = await file.text();
        const localDoc = {
          id: 'local_doc_' + Date.now(),
          document_name: file.name,
          document_type: 'document',
          content: text
        };
        backendDocs.push(localDoc);
        liveSessionData.docId = localDoc.id;
        populateEditDocOptions(localDoc.id);
        setEditSessionStatus(`Local document "${file.name}" attached to memory!`, 'success', 3500);
        editUploadDocBtn.innerHTML = 'Loaded';
        setTimeout(() => {
          editUploadDocBtn.innerHTML = 'Upload Doc';
          editUploadDocBtn.classList.remove('btn-uploading-active');
        }, 1500);
      } catch (readErr) {
        console.error('[EditSession] Local doc read failed:', readErr);
        setEditSessionStatus(`Failed to parse document: ${readErr.message}`, 'error', 5000);
        editUploadDocBtn.innerHTML = 'Upload Doc';
        editUploadDocBtn.classList.remove('btn-uploading-active');
      }
    } finally {
      editDocFile.value = '';
    }
  });
}

// Edit Session Modal Custom Prompt Creator
if (editInputPromptBtn && promptModal) {
  editInputPromptBtn.addEventListener('click', () => {
    modalPromptName.value = '';
    modalPromptContent.value = '';
    if (modalPromptStatus) modalPromptStatus.style.display = 'none';
    promptModal.style.display = 'flex';
  });
}

if (editSessionSaveBtn) {
  editSessionSaveBtn.addEventListener('click', async () => {
    const newCompany = (editCompanyInput?.value || '').trim() || liveSessionData.company || 'Stealth Practice';
    const newRole = (editRoleInput?.value || '').trim() || liveSessionData.role || 'Software Engineer';
    const newJd = (editJdInput?.value || '').trim();
    const newResumeId = editResumeSelect?.value || '';
    const newDocId = editDocSelect?.value || '';

    editSessionSaveBtn.disabled = true;
    editSessionSaveBtn.innerHTML = '<span class="upload-spinner" style="width:10px;height:10px;"></span> Updating...';
    setEditSessionStatus('Updating session configuration & syncing context with AI...', 'uploading');

    // 1. Patch backend session metadata (company/role/session_name)
    if (backendUrl && sessionToken) {
      try {
        await window.electronAPI.updateBackendSession(sessionToken, {
          company_name: newCompany,
          role_name: newRole,
          session_name: `${newCompany} (${selectedSessionType})`
        });
      } catch (e) {
        console.warn('[EditSession] Backend patch failed:', e.message);
      }
    }

    // 2. Update the L4 context so the AI uses updated data for future answers
    const resumeObj = backendResumes.find(r => String(r.id) === String(newResumeId));
    const resume = resumeObj ? resumeObj.parsed_content : '';
    const docObj = backendDocs.find(d => String(d.id) === String(newDocId));
    const docText = docObj ? docObj.content : '';
    const isPrompt = docObj ? (docObj.document_type === 'prompt' || docObj.document_name.toLowerCase().includes('prompt') || docObj.document_name.toLowerCase().includes('instruction')) : false;

    try {
      const currentModel = document.getElementById('setup-model-select')?.value || 'gemini-3.8-flash';
      await window.electronAPI.saveL4Context({
        resume,
        resume_id: newResumeId || '',
        job_description: newJd,
        code_context: docText,
        doc_id: newDocId || '',
        doc_type: isPrompt ? 'prompt' : 'document',
        company: newCompany,
        role: newRole,
        model: currentModel
      });
      offlineUserContext = { resume, job_description: newJd, code_context: docText, company: newCompany, role: newRole };
    } catch (e) {
      console.error('[EditSession] Failed to update context:', e.message);
    }

    // 3. Update local live session tracking state
    liveSessionData = { company: newCompany, role: newRole, jd: newJd, resumeId: newResumeId, docId: newDocId };

    // 4. Show success and close
    setEditSessionStatus('Session context updated — AI will use new data for next answer!', 'success', 2000);
    editSessionSaveBtn.disabled = false;
    editSessionSaveBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg> Update Session';

    setTimeout(() => closeEditSessionModal(), 1200);
  });
}


let syncedDesktopAccount = null;

// Initial account fetch via IPC from main process
if (window.electronAPI && window.electronAPI.getUserAccount) {
  window.electronAPI.getUserAccount().then(acc => {
    if (acc) {
      console.log('[Desktop Renderer] Loaded local account on startup:', acc);
      syncedDesktopAccount = acc;
      if (typeof updateWizardView === 'function') updateWizardView();
    }
  }).catch(() => {});
}

// Live account sync listener
if (window.electronAPI && window.electronAPI.onAccountSynced) {
  window.electronAPI.onAccountSynced((accountData) => {
    console.log('[Desktop Renderer] Received live account sync:', accountData);
    if (accountData) {
      syncedDesktopAccount = accountData;
      if (typeof updateWizardView === 'function') updateWizardView();
    }
  });
}

const DEFAULT_ADMIN_EMAILS = [
  'omkarshendre999@gmail.com',
  'admin@roundmate.ai',
  'kirankumar82054@gmail.com',
  'omkarvenkat09@gmail.com',
  'y.bhanuchandar360@gmail.com'
];

function isDesktopAdmin(email) {
  const norm = (email || '').toLowerCase().trim();
  return !!norm && (DEFAULT_ADMIN_EMAILS.includes(norm) || norm.startsWith('admin@'));
}

// ── User Token & Plan Gatekeeper in Desktop App ──────────────────────────────
function getDesktopUserTokenStatus() {
  const currentEmail = (localStorage.getItem('stealth_user_email') || '').toLowerCase().trim();
  if (isDesktopAdmin(currentEmail)) {
    return {
      isPro: true,
      tokens: { balance: 999999, totalPurchased: 999999, totalUsed: 0 },
      subscription: {
        planTitle: 'Admin Enterprise (Lifetime Pass)',
        planType: 'yearly',
        isActive: true,
        expiresAt: '2099-12-31T23:59:59.000Z',
        startedAt: new Date().toISOString(),
        isUnlimited: true
      }
    };
  }

  if (syncedDesktopAccount) {
    return {
      isPro: syncedDesktopAccount.isPro === true,
      tokens: syncedDesktopAccount.tokens || { balance: 0 },
      subscription: syncedDesktopAccount.subscription || { isActive: false }
    };
  }

  const normUserId = normalizeUserId(USER_ID);
  try {
    const subKey = `roundmate-user-sub-${normUserId}`;
    const tokensKey = `roundmate-user-tokens-${normUserId}`;

    const rawSub = localStorage.getItem(subKey) || localStorage.getItem('roundmate-user-sub-guest');
    const rawTokens = localStorage.getItem(tokensKey) || localStorage.getItem('roundmate-user-tokens-guest');

    let sub = rawSub ? JSON.parse(rawSub) : { isActive: false, planType: 'free', expiresAt: null };
    let tokens = rawTokens ? JSON.parse(rawTokens) : { balance: 0 };

    const isPro = sub?.isActive && (sub.planType === 'weekly' || sub.planType === 'monthly' || sub.planType === 'yearly');
    return {
      isPro,
      tokens: tokens || { balance: 0 },
      subscription: sub
    };
  } catch (e) {
    return { isPro: false, tokens: { balance: 0 }, subscription: { isActive: false } };
  }
}

function consumeDesktopToken(amount = 0.5) {
  const normUserId = normalizeUserId(USER_ID);
  const status = getDesktopUserTokenStatus();
  if (status.isPro) return { allowed: true };

  const currentBal = typeof status.tokens?.balance === 'number' ? status.tokens.balance : 0;
  if (currentBal >= amount) {
    const newBal = Math.round(Math.max(0, currentBal - amount) * 10) / 10;
    const updated = {
      ...status.tokens,
      balance: newBal,
      totalUsed: Math.round(((status.tokens?.totalUsed || 0) + amount) * 10) / 10
    };
    try {
      localStorage.setItem(`roundmate-user-tokens-${normUserId}`, JSON.stringify(updated));
      localStorage.setItem('roundmate-user-tokens-guest', JSON.stringify(updated));
    } catch (_) {}
    if (syncedDesktopAccount && syncedDesktopAccount.tokens) {
      syncedDesktopAccount.tokens.balance = newBal;
      syncedDesktopAccount.tokens.totalUsed = updated.totalUsed;
    }
    if (window.electronAPI && window.electronAPI.updateUserTokens) {
      window.electronAPI.updateUserTokens(updated).catch(() => {});
    }
    return { allowed: true, remaining: newBal };
  }
  return { allowed: false, remaining: currentBal };
}

let sessionTimerInterval = null;
let sessionSecondsElapsed = 0;
let sessionAllottedSeconds = 1800; // 30 minutes (0.5 token)
let isGracePeriodActive = false;
let graceSecondsElapsed = 0;
const sessionTimerElement = document.getElementById('session-timer');

function startSessionTimer() {
  if (sessionTimerInterval) clearInterval(sessionTimerInterval);
  sessionSecondsElapsed = 0;
  sessionAllottedSeconds = 1800; // 30 minutes initial block (0.5 token)
  isGracePeriodActive = false;
  graceSecondsElapsed = 0;

  const stopBtnTimer = document.getElementById('stop-btn-timer');
  const stopBtn = document.getElementById('stop-session-btn');
  const status = getDesktopUserTokenStatus();

  if (sessionTimerElement) {
    sessionTimerElement.textContent = '00:00';
  }
  if (stopBtnTimer) stopBtnTimer.textContent = status.isPro ? '00:00' : '30:00';

  sessionTimerInterval = setInterval(() => {
    sessionSecondsElapsed++;

    const currentStatus = getDesktopUserTokenStatus();

    // Pro Unlimited users: count up elapsed time
    if (currentStatus.isPro) {
      const m = Math.floor(sessionSecondsElapsed / 60).toString().padStart(2, '0');
      const s = (sessionSecondsElapsed % 60).toString().padStart(2, '0');
      const timeStr = `${m}:${s}`;
      if (sessionTimerElement) sessionTimerElement.textContent = timeStr;
      if (stopBtnTimer) stopBtnTimer.textContent = timeStr;
      return;
    }

    // Token-based live session:
    // 0-30 min = 0.5 token, 30-60 min = 1 token, 60-90 min = 1.5 token, etc.
    if (!isGracePeriodActive) {
      if (sessionSecondsElapsed >= sessionAllottedSeconds) {
        // 30-min block expired! Check if user has at least 0.5 token to auto-renew for next 30 mins
        const currentBal = typeof currentStatus.tokens?.balance === 'number' ? currentStatus.tokens.balance : 0;
        if (currentBal >= 0.5) {
          // Consume next 0.5 token and extend by 30 mins (1800s)
          consumeDesktopToken(0.5);
          sessionAllottedSeconds += 1800;
        } else {
          // No more tokens left (started with only 0.5 token or 0 balance).
          // Enter 2-minute grace timer as requested:
          // "if incase there are only 0.5 token and sesion is ging on even after 30 mins give 2 mins timer and directly close app without any showing of closing so that there will be no doubt"
          isGracePeriodActive = true;
          graceSecondsElapsed = 0;
        }
      }
    }

    if (isGracePeriodActive) {
      graceSecondsElapsed++;
      // 2 minutes grace period countdown (120s down to 0)
      const graceRemaining = Math.max(0, 120 - graceSecondsElapsed);
      const m = Math.floor(graceRemaining / 60).toString().padStart(2, '0');
      const s = (graceRemaining % 60).toString().padStart(2, '0');
      const timeStr = `${m}:${s}`;
      if (sessionTimerElement) sessionTimerElement.textContent = timeStr;
      if (stopBtnTimer) stopBtnTimer.textContent = timeStr;

      // When the 2 minutes end, directly close app without any showing of closing so that there will be no doubt
      if (graceSecondsElapsed >= 120) {
        clearInterval(sessionTimerInterval);
        sessionTimerInterval = null;
        if (window.electronAPI && window.electronAPI.quitApp) {
          window.electronAPI.quitApp();
        } else {
          window.close();
        }
        return;
      }
    } else {
      // Normal countdown for current 30-min block
      const remainingSeconds = Math.max(0, sessionAllottedSeconds - sessionSecondsElapsed);
      const m = Math.floor(remainingSeconds / 60).toString().padStart(2, '0');
      const s = (remainingSeconds % 60).toString().padStart(2, '0');
      const timeStr = `${m}:${s}`;
      if (sessionTimerElement) sessionTimerElement.textContent = timeStr;
      if (stopBtnTimer) stopBtnTimer.textContent = timeStr;

      // Color coding & warnings on the stealth navbar stop button
      if (stopBtn) {
        if (remainingSeconds <= 60 && remainingSeconds > 0) {
          stopBtn.style.background = 'rgba(239,68,68,0.9)';
          stopBtn.style.animation = 'pulse 1s infinite';
        } else if (remainingSeconds <= 300) {
          stopBtn.style.background = 'rgba(245,158,11,0.85)';
        }
      }
    }
  }, 1000);
}

function stopSessionTimer() {
  if (sessionTimerInterval) {
    clearInterval(sessionTimerInterval);
    sessionTimerInterval = null;
  }
  sessionSecondsElapsed = 0;
  isGracePeriodActive = false;
  graceSecondsElapsed = 0;
  if (sessionTimerElement) sessionTimerElement.style.display = 'none';
  const stopBtnTimer = document.getElementById('stop-btn-timer');
  if (stopBtnTimer) stopBtnTimer.textContent = '00:00';
  const stopBtn = document.getElementById('stop-session-btn');
  if (stopBtn) {
    stopBtn.style.background = '';
    stopBtn.style.animation = '';
  }
}

// Start session button event handler with token gatekeeper
startSessionBtn.addEventListener('click', async () => {
  // Pre-warm backend API and keep-alive socket immediately as meet starts
  try { window.electronAPI.warmBackendConnection?.(); } catch (_) { }
  // Token verification gatekeeper (0.5 token required for 30-min live session)
  const tokenStatus = getDesktopUserTokenStatus();
  if (!tokenStatus.isPro && (tokenStatus.tokens.balance < 0.5)) {
    showModalOverlay('Session Token Required', `
      <div style="text-align: center; padding: 18px 10px;">
        <div style="font-size: 32px; margin-bottom: 12px;"></div>
        <h3 style="font-size: 14px; font-weight: 700; color: #fff; margin-bottom: 6px;">0.5 Session Token Required</h3>
        <p style="font-size: 11.5px; color: var(--text-secondary); line-height: 1.5; margin-bottom: 18px;">
          You need at least 0.5 Session Token (30 minutes) or an active Unlimited Pro Subscription to launch live interview stealth assistance.
        </p>
        <div style="display: flex; gap: 10px; justify-content: center;">
          <button id="gate-topup-btn" style="padding: 9px 18px; background: #2dd4bf; color: #0f172a; font-weight: 700; border-radius: 8px; border: none; font-size: 11.5px; cursor: pointer;">
            Open Billing & Top Up
          </button>
          <button id="gate-cancel-btn" style="padding: 9px 18px; background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.15); color: #fff; font-weight: 600; border-radius: 8px; font-size: 11.5px; cursor: pointer;">
            Cancel
          </button>
        </div>
      </div>
    `);
    setTimeout(() => {
      document.getElementById('gate-topup-btn')?.addEventListener('click', () => {
        window.electronAPI.openExternalUrl('https://www.roundmateai.com/#Billing');
      });
      document.getElementById('gate-cancel-btn')?.addEventListener('click', () => {
        document.getElementById('modal-close-btn')?.click();
      });
    }, 50);
    return;
  }

  // Consume 0.5 token at launch (30 minutes)
  consumeDesktopToken(0.5);

  hasActiveAnswer = false;
  const company = setupCompany.value.trim() || 'Stealth Practice';
  const role = setupRole.value.trim() || 'Software Engineer';
  const jd = setupJd.value.trim();

  // Find the selected resume & doc contents from cache
  const selectedResumeId = setupResumeSelect.value;
  const selectedDocIds = Array.from(selectedDocIdsSet);

  const resumeObj = backendResumes.find(r => String(r.id) === String(selectedResumeId));
  const resume = resumeObj ? resumeObj.parsed_content : '';

  const selectedDocs = backendDocs.filter(d => selectedDocIds.includes(String(d.id)));
  const docText = selectedDocs.map(d => `--- ${d.document_name} ---\n${d.content}`).join('\n\n');
  const selectedDocId = selectedDocIds.join(',');

  // Options from step 3
  const preferredModel = document.getElementById('setup-model-select').value;
  const preferredLanguage = document.getElementById('setup-language-select')?.value || 'en';
  const autoAnswer = document.getElementById('setup-auto-answer').checked;
  const saveTranscript = document.getElementById('setup-save-transcript').checked;
  shouldSaveTranscript = saveTranscript;

  startSessionBtn.disabled = true;
  startSessionBtn.textContent = 'Starting Session...';

  // 1. Save L4 context (including model so backend always uses the right one)
  const isPrompt = selectedDocs.some(d => d.document_type === 'prompt' || d.document_name.toLowerCase().includes('prompt') || d.document_name.toLowerCase().includes('instruction'));
  try {
    await window.electronAPI.saveL4Context({
      resume,
      resume_id: selectedResumeId || '',
      job_description: jd,
      code_context: docText,
      doc_id: selectedDocId || '',
      doc_type: isPrompt ? 'prompt' : 'document',
      company,
      role,
      model: preferredModel
    });
    offlineUserContext = { resume, job_description: jd, code_context: docText, company, role };
  } catch (e) {
    console.error('[Stealth] Failed to save active context:', e.message);
  }

  // 2. Initialize backend session
  try {
    backendUrl = (await window.electronAPI.getBackendUrl()) || '';
    if (backendUrl) {
      const session = await window.electronAPI.createBackendSession(USER_ID, {
        session_name: `${company} (${selectedSessionType})`,
        company_name: company,
        role_name: role,
        language: preferredLanguage,
        audio_source: 'browser_tab_audio',
        model: preferredModel,
        auto_answer: autoAnswer,
        save_transcript: saveTranscript,
        auth_token: getLoginToken()
      });
      if (session && session.token) {
        sessionToken = session.token;
        activeSessionId = session.session_id || session.token;
        console.log(`[Backend] Session created: ${activeSessionId}`);
        // Clear any stale localStorage transcript for this session
        safeSetItem('stealth_transcript_buffer', '');
        safeSetItem('stealth_transcript_session', activeSessionId);
      } else {
        console.warn('[Backend] Session creation failed — falling back to offline mode.');
        backendUrl = '';
      }
    }
  } catch (e) {
    console.error('[Backend] Init error — running offline:', e.message);
    backendUrl = '';
  }

  // 3. Switch views and collapse window to toolbar size
  setupView.style.display = 'none';
  toolbarView.style.display = 'flex';
  if (window.electronAPI && typeof window.electronAPI.setFocusable === 'function') {
    window.electronAPI.setFocusable(false);
  }
  // Initialize transcript block placeholder state
  if (transcriptBlock) {
    transcriptBlock.textContent = '';
    transcriptBlock.dataset.placeholder = 'true';
  }
  const logoutTextSpan = document.getElementById('settings-logout-text');
  if (logoutTextSpan) logoutTextSpan.textContent = 'Exit';

  // Capture current session data for the Edit Session modal
  liveSessionData = {
    company,
    role,
    jd,
    resumeId: selectedResumeId || '',
    docId: selectedDocId || ''
  };

  // Hide cursor from screen-share capture while in stealth overlay mode
  document.body.classList.add('stealth-active');
  isStealthHoverEnabled = true;
  toggleStealthTooltips(true);
  document.querySelector('.app-container').style.opacity = Math.min(1.0, userOpacity);

  // Set window non-activating so clicks on toolbar buttons do not steal focus from underlying apps/games
  if (window.electronAPI && typeof window.electronAPI.setFocusable === 'function') {
    window.electronAPI.setFocusable(false);
  }

  // Load saved bounds if any
  updateDynamicToolbarPosition();
  const savedState = await window.electronAPI.getSavedBounds();
  if (savedState) {
    currentWidth = Math.max(WIDTH, savedState.width || WIDTH);
    currentHeight = savedState.height || COLLAPSED_HEIGHT;
    await window.electronAPI.restoreSavedBounds();
    updateDynamicToolbarPosition(savedState);

    // Restore the active panel state
    const savedActiveTab = safeGetItem('stealth_activeTab') || null;
    if (savedActiveTab === 'ai' || savedActiveTab === 'code') {
      openPanel(savedActiveTab);
    } else {
      closeAllPanels();
    }
  } else {
    // Collapse window to default collapsed state (600x56)
    currentWidth = WIDTH;
    currentHeight = COLLAPSED_HEIGHT;
    pendingProgrammaticResizes++;
    window.electronAPI.resizeWindow(WIDTH, COLLAPSED_HEIGHT, toolbarPosition, true);
  }

  // ── 3-LAYER HUD: Open the AI panel so the intro answer has a visible home ──
  openPanel('ai');


  // Clear answerBlock and show Intro message
  const chatBlock = document.getElementById('answer-block');
  const dbIntroduction = resumeObj ? resumeObj.introduction : '';
  if (chatBlock) {
    chatBlock.innerHTML = '';
    // Trigger an initial query to absorb the first-request latency and generate a polished self-intro
    setTimeout(() => {
      let introPrompt = "Based on my uploaded resume, can you provide a strong 3-minute self-introduction that I can use for this interview?";
      if (dbIntroduction && dbIntroduction.trim()) {
        introPrompt = `Please polish, improve the grammar, and optimize the flow of this self-introduction from my profile to make it sound highly professional, natural, and perfect for a 3-minute verbal delivery:\n\n"${dbIntroduction.trim()}"`;
      }
      queryAssistant(introPrompt, true);
    }, 500);
  }


  // Start live session ticking timer
  startSessionTimer();

  // Start listening to user automatically
  if (!isRecording) {
    toggleSource('system').catch(err => {
      console.error('[Stealth] Auto-start recording failed:', err);
    });
  }

  startSessionBtn.disabled = false;
  startSessionBtn.textContent = 'Start Session & Collapse';
});


// Unified End Session function
async function endSession() {
  console.log('[Session] Ending session and resetting state...');
  try { resetModelToAccountDefault(); } catch { /* picker not ready */ }
  try { resetLiveDegraded(); } catch { /* notice helpers not ready */ }

  // 1. Immediately stop audio recording & native transcription if active
  try {
    if (typeof stopRecording === 'function') {
      stopRecording();
    }
  } catch (e) {
    console.warn('[Session End] Error stopping audio recording:', e);
  }

  // 2. Stop live session ticking timer
  if (typeof stopSessionTimer === 'function') {
    stopSessionTimer();
  }

  // 3. Switch views FIRST so updateWindowSize knows we are back in setup view
  if (toolbarView) toolbarView.style.display = 'none';
  if (setupView) setupView.style.display = 'flex';
  const recentSessionsViewEl = document.getElementById('recent-sessions-view');
  if (recentSessionsViewEl) recentSessionsViewEl.style.display = 'none';
  const settingsPopupEl = document.getElementById('settings-popup');
  if (settingsPopupEl) settingsPopupEl.style.display = 'none';
  const shortcutsSubpopupEl = document.getElementById('shortcuts-subpopup');
  if (shortcutsSubpopupEl) shortcutsSubpopupEl.style.display = 'none';
  const editModalEl = document.getElementById('edit-session-modal');
  if (editModalEl) editModalEl.style.display = 'none';

  // 4. Close any active panels / HUD layers
  activeTab = null;
  if (aiPanel) aiPanel.classList.remove('active');
  if (panelsContainer) panelsContainer.classList.remove('active');
  const aiLayerEl = document.getElementById('ai-layer');
  if (aiLayerEl) aiLayerEl.style.display = 'none';
  const aiLayerExtended = document.getElementById('ai-layer-extended');
  if (aiLayerExtended) aiLayerExtended.classList.remove('active');

  // 5. Restore cursor visibility, window focus and interactive mouse events
  isStealthHoverEnabled = false;
  isShrunk = false;
  document.body.classList.remove('stealth-active');
  document.body.classList.remove('hover-active');
  if (typeof toggleStealthTooltips === 'function') {
    toggleStealthTooltips(false);
  }
  if (window.electronAPI && window.electronAPI.setIgnoreMouseEvents) {
    window.electronAPI.setIgnoreMouseEvents(false);
  }
  if (window.electronAPI && typeof window.electronAPI.setFocusable === 'function') {
    window.electronAPI.setFocusable(true);
  }
  const appContainerEl = document.querySelector('.app-container');
  if (appContainerEl) {
    appContainerEl.style.opacity = userOpacity || 1.0;
  }

  // 6. Expand window back to 600x580 setup state
  pendingProgrammaticResizes++;
  if (window.electronAPI && window.electronAPI.resizeWindow) {
    window.electronAPI.resizeWindow(600, 580, 'top', true);
  }

  // 7. Reset step wizard back to Step 1 & clear form
  currentStep = 1;
  if (typeof updateWizardView === 'function') {
    updateWizardView();
  }
  if (setupCompany) setupCompany.value = '';
  if (setupRole) setupRole.value = '';
  if (setupJd) setupJd.value = '';

  const logoutTextSpan = document.getElementById('settings-logout-text');
  if (logoutTextSpan) logoutTextSpan.textContent = 'Logout';

  // 8. Clear answer history
  answerHistory = [];
  currentAnswerIndex = -1;
  if (typeof renderActiveAnswer === 'function') {
    renderActiveAnswer();
  }

  // 9. Clear live transcript state (pending blocks are saved first; the full transcript is kept for step 10)
  flushTranscriptBuffer();
  flushCandidateBuffer();
  const fullSessionTranscript = buildLabeledTranscript();
  accumulatedTranscript = '';
  resetLiveTranscriptView();
  lastAnswerOffset = 0;
  cancelPendingAutoAnswer();
  if (transcriptFlushTimer) {
    clearTimeout(transcriptFlushTimer);
    transcriptFlushTimer = null;
  }
  transcriptChunkBuffer = '';

  // 10. Reset session & save ending duration/status to backend (non-blocking)
  if (sessionToken) {
    const tokenToReset = sessionToken;
    const sessionToReset = activeSessionId;
    const seconds = sessionSecondsElapsed;
    const finalTranscript = fullSessionTranscript;
    sessionToken = '';      // clear immediately
    activeSessionId = '';   // clear immediately

    // Fire-and-forget backend updates so they don't block the UI transition
    Promise.resolve()
      .then(async () => {
        if (finalTranscript && shouldSaveTranscript && sessionToReset) {
          try {
            await window.electronAPI.saveTranscriptBlock(sessionToReset, {
              speaker: 'full_session',
              content: finalTranscript,
              source: 'session_end_flush'
            });
            console.log('[Transcript] Full session transcript flushed to backend.');
          } catch (e) {
            console.warn('[Transcript] Flush failed — transcript saved in localStorage:', e.message);
          }
        }
        safeSetItem('stealth_transcript_buffer', '');
        safeSetItem('stealth_transcript_session', '');
        if (window.electronAPI && window.electronAPI.updateBackendSession) {
          return window.electronAPI.updateBackendSession(tokenToReset, {
            status: 'completed',
            duration_seconds: seconds
          });
        }
      })
      .then(() => {
        if (window.electronAPI && window.electronAPI.resetSessionMemory) {
          return window.electronAPI.resetSessionMemory(tokenToReset);
        }
      })
      .catch(e => console.error('[Stealth] Failed to complete session on backend:', e.message));
  } else {
    safeSetItem('stealth_transcript_buffer', '');
    safeSetItem('stealth_transcript_session', '');
  }

  // 11. Reload dropdown options fresh from backend
  if (typeof loadDropdowns === 'function') {
    loadDropdowns();
  }
}

// Bind End Session actions to both Stop Button & Timer elements
if (stopSessionBtn) {
  stopSessionBtn.addEventListener('click', endSession);
}
if (sessionTimerElement) {
  sessionTimerElement.addEventListener('click', endSession);
}
const stopBtnTimerEl = document.getElementById('stop-btn-timer');
if (stopBtnTimerEl) {
  stopBtnTimerEl.addEventListener('click', endSession);
}


// -------------------------------------------------------------
// 1. CLICK-THROUGH HOVER TRACKER
// -------------------------------------------------------------
// We establish click-through on transparent parts by default.
// When moving the mouse, we check if the cursor is above a designated ".interactive" element.
// Resizing state
let isResizingPanel = false;
let isDraggingSlider = false;
let justExpanded = false;
let justExpandedTimeout;
let startWidth, startHeight, startAnswerHeight = 110;
let startPanelWidth;
let startX, startY, startCenterX;
let startMouseX, startMouseY;
let lastResizeTime = 0;

// Track last known cursor position so we can re-evaluate click-through
// even without a fresh mouse move (e.g. after OS native drag or state changes)
let _lastClientX = 0;
let _lastClientY = 0;
let isMouseInsideWindow = false;

/**
 * Central function to evaluate and set the correct click-through state.
 * Call this after ANY state change that could affect interactivity.
 * @param {number} [clientX] - cursor X in client coords (uses last known if omitted)
 * @param {number} [clientY] - cursor Y in client coords (uses last known if omitted)
 */
function updateClickThrough(clientX, clientY) {
  if (isDraggingWindow) return;
  if (justExpanded) {
    if (window.electronAPI && window.electronAPI.setIgnoreMouseEvents) {
      window.electronAPI.setIgnoreMouseEvents(false);
    }
    return;
  }

  // If in setup wizard view or recent sessions view, never ignore mouse events
  const isSetupActive = setupView && setupView.style.display !== 'none';
  const isRecentActive = document.getElementById('recent-sessions-view') && document.getElementById('recent-sessions-view').style.display !== 'none';
  if (isSetupActive || isRecentActive) {
    if (window.electronAPI && window.electronAPI.setIgnoreMouseEvents) {
      window.electronAPI.setIgnoreMouseEvents(false);
    }
    return;
  }

  const x = clientX !== undefined ? clientX : _lastClientX;
  const y = clientY !== undefined ? clientY : _lastClientY;

  // Check if over any explicit drag region using bounding client rect,
  // since elements with -webkit-app-region: drag are ignored by elementFromPoint.
  const dragHandles = [
    document.getElementById('position-btn'),
    document.getElementById('setup-position-btn'),
    document.getElementById('recent-position-btn'),
    document.getElementById('diamond-btn')
  ];

  let isOverDragHandle = false;
  for (const btn of dragHandles) {
    if (btn && btn.style.display !== 'none' && btn.offsetParent !== null) {
      const rect = btn.getBoundingClientRect();
      if (x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom) {
        isOverDragHandle = true;
        break;
      }
    }
  }

  const el = document.elementFromPoint(x, y);
  const toolbarWrapper = document.querySelector('.toolbar-wrapper');
  let isOverTooltipArea = false;
  if (toolbarWrapper && !activeTab) {
    const rect = toolbarWrapper.getBoundingClientRect();
    // Keep window interactive when cursor is over the tooltips rendering below the toolbar wrapper (extending 85px down)
    if (x >= rect.left && x <= rect.right && y >= rect.top && y <= (rect.bottom + 85)) {
      isOverTooltipArea = true;
    }
  }

  const isInteractive = isOverDragHandle || isOverTooltipArea || (el && (
    el.closest('.interactive') ||
    el.closest('.toolbar-wrapper') ||
    el.closest('.setup-view-container') ||
    el.closest('#settings-popup') ||
    el.closest('#shortcuts-subpopup') ||
    el.closest('#edit-session-modal') ||
    el.closest('.panels-container') ||
    el.closest('#transcript-layer') ||
    el.closest('#ai-layer') ||
    el.closest('.layer-strip') ||
    el.closest('.custom-select-options') ||
    el.closest('.toast-container') ||
    el.tagName === 'BUTTON' ||
    el.tagName === 'INPUT' ||
    el.tagName === 'TEXTAREA' ||
    el.tagName === 'SELECT' ||
    el.tagName === 'A' ||
    el.isContentEditable ||
    el.getAttribute('contenteditable') === 'true'
  ));

  if (isInteractive) {
    if (window.electronAPI && window.electronAPI.setIgnoreMouseEvents) {
      window.electronAPI.setIgnoreMouseEvents(false);
    }
    isMouseInsideWindow = true;
  } else {
    // Pass clicks through transparent gaps to bottom applications
    if (window.electronAPI && window.electronAPI.setIgnoreMouseEvents) {
      window.electronAPI.setIgnoreMouseEvents(true, { forward: true });
    }
    isMouseInsideWindow = false;
  }

  const appCont = document.querySelector('.app-container');
  if (appCont) {
    appCont.style.opacity = userOpacity;
  }
}

// Focus Management:
// During live toolbar mode, NEVER call setFocusable(true) — that removes WS_EX_NOACTIVATE
// from the native window, causing the OS to activate Electron and fire blur on the background app.
// Instead, use focusWebContents() which routes keyboard to the webContents without native activation.
let _focusOutTimer = null;

document.addEventListener('focusin', (e) => {
  if (toolbarView && toolbarView.style.display !== 'none') {
    const isInput = e.target && (
      e.target.tagName === 'INPUT' ||
      e.target.tagName === 'TEXTAREA' ||
      e.target.isContentEditable ||
      e.target.getAttribute('contenteditable') === 'true'
    );
    // Skip range/slider inputs — they receive mouse events, not keyboard events
    const isSlider = e.target && e.target.tagName === 'INPUT' && e.target.type === 'range';
    if (isInput && !isSlider && window.electronAPI && typeof window.electronAPI.focusWebContents === 'function') {
      if (_focusOutTimer) { clearTimeout(_focusOutTimer); _focusOutTimer = null; }
      window.electronAPI.focusWebContents();
    }
  }
});

document.addEventListener('focusout', (e) => {
  // No-op: we no longer toggle setFocusable during toolbar mode.
  // The window stays non-activating (setFocusable(false)) the entire time.
  // Keyboard routing is handled by focusWebContents(), which doesn't need cleanup.
  if (_focusOutTimer) clearTimeout(_focusOutTimer);
  _focusOutTimer = null;
});



window.addEventListener('mouseleave', () => {
  isMouseInsideWindow = false;
  updateClickThrough();
  updateWindowSize();
});

window.addEventListener('mouseenter', () => {
  isDraggingWindow = false;
  isMouseInsideWindow = true;
  updateClickThrough();
  updateWindowSize();
});

window.addEventListener('pointerup', (e) => {
  if (isResizingPanel) {
    isResizingPanel = false;
    document.body.classList.remove('resizing');

    const aiLayerResizerBtn = document.getElementById('ai-layer-resizer-btn');
    if (aiLayerResizerBtn) {
      try { aiLayerResizerBtn.releasePointerCapture(e.pointerId); } catch (err) { }
    }

    const currentPanelWidth = parseFloat(safeGetItem('stealth_panelWidth') || '620');
    safeSetItem('stealth_panelHeight', currentHeight);
    safeSetItem('stealth_windowX', window.screenX);
    safeSetItem('stealth_windowY', window.screenY);

    // Save full bounds (size + position) to main process JSON store
    if (window.electronAPI && window.electronAPI.saveWindowBounds) {
      window.electronAPI.saveWindowBounds({
        width: 1240,
        height: currentHeight,
        x: window.screenX,
        y: window.screenY,
        panelHeight: currentHeight
      });
    }

    requestAnimationFrame(() => updateClickThrough());
  }
  isDraggingWindow = false;
  isDraggingSlider = false;

  // After any pointer release, re-evaluate click-through using last known position
  requestAnimationFrame(() => updateClickThrough());
});

window.addEventListener('pointermove', (e) => {
  // Always track cursor position for state-change re-evaluations
  _lastClientX = e.clientX;
  _lastClientY = e.clientY;

  // Handle answer panel resizing (height and width) — 100% purely GPU DOM, 0 OS window movement = ZERO SHAKING
  if (isResizingPanel) {
    const dx = e.screenX - startMouseX;
    const dy = (toolbarPosition === 'bottom') ? -(e.screenY - startMouseY) : (e.screenY - startMouseY);

    if (Math.abs(dy) > 3 || Math.abs(dx) > 3) {
      isDragClick = true;
    }

    const screenHeight = window.screen.availHeight || 1080;
    const maxAnswerHeight = Math.min(800, screenHeight - 220);
    const newAnswerHeight = Math.max(60, Math.min(maxAnswerHeight, startAnswerHeight + dy));

    const screenWidth = window.screen.availWidth || 1920;
    const maxPanelWidth = Math.min(1180, screenWidth - 80);
    const newPanelWidth = Math.max(480, Math.min(maxPanelWidth, startPanelWidth + dx * 2));

    const answerBlock = document.getElementById('answer-block');
    if (answerBlock) {
      answerBlock.style.height = newAnswerHeight + 'px';
      answerBlock.style.maxHeight = newAnswerHeight + 'px';
      answerBlock.style.overflowY = 'auto';
    }

    safeSetItem('stealth_panelWidth', newPanelWidth.toString());
    safeSetItem('stealth_answerHeight', newAnswerHeight.toString());
    document.documentElement.style.setProperty('--panel-width', newPanelWidth + 'px');

    // Update window dimensions in real-time so bottom row, Ask button, and resizer remain perfectly visible
    updateWindowSize();
    return;
  }

  updateClickThrough(e.clientX, e.clientY);
});

// Initialize with click-through disabled at startup
window.electronAPI.setIgnoreMouseEvents(false);

// -------------------------------------------------------------
// 2. WINDOW CONTROL ACTIONS
// -------------------------------------------------------------

function updateWindowSize(reposition = false, targetX = null, targetY = null) {
  // NEVER resize while user is dragging
  if (isDraggingWindow) return;

  // If minimized (shrunk), do not let updateWindowSize override the small 48x48 bounds
  if (isShrunk) return;

  // Synchronize toolbar top vs bottom docking state
  updateDynamicToolbarPosition();

  // If in setup wizard view, do not resize the window (keep 600x580 bounds)
  if (setupView && setupView.style.display !== 'none') {
    return;
  }

  // If in recent sessions view, do not resize (keep 800x580 bounds)
  if (recentSessionsView && recentSessionsView.style.display !== 'none') {
    return;
  }

  // In toolbar mode, compute exact height of only the VISIBLE layers
  if (toolbarView && toolbarView.style.display !== 'none') {
    const settingsPopup = document.getElementById('settings-popup');
    const settingsOpen = settingsPopup && settingsPopup.style.display !== 'none';
    const editModal = document.getElementById('edit-session-modal');
    const editModalOpen = editModal && editModal.style.display !== 'none';

    // Base = toolbar (48px) + transcript layer (36px) + margins (6+6px)
    const toolbarH = 56;       // toolbar 48px + 8px top margin
    const transcriptH = 42;   // transcript layer 36px + 6px margin

    // AI layer height: only count if #ai-layer is visible
    const aiLayerEl = document.getElementById('ai-layer');
    const aiLayerVisible = aiLayerEl && aiLayerEl.style.display !== 'none' && aiLayerEl.offsetParent !== null;
    let aiLayerH = 0;
    if (aiLayerVisible) {
      aiLayerH = aiLayerEl.offsetHeight + 6;
    }

    let targetHeight;
    if (settingsOpen || editModalOpen) {
      targetHeight = Math.max(540, toolbarH + transcriptH + aiLayerH + 60);
    } else if (!isMouseInsideWindow && !aiLayerVisible) {
      targetHeight = toolbarH; // just the navbar when nothing else is visible
    } else {
      // Fit exactly to visible layers without phantom bottom space
      targetHeight = toolbarH + transcriptH + aiLayerH + 16;
    }

    const currentPanelWidth = parseFloat(safeGetItem('stealth_panelWidth') || '620');
    document.documentElement.style.setProperty('--panel-width', currentPanelWidth + 'px');
    const targetWinWidth = Math.max(WIDTH, Math.round(currentPanelWidth + 24));

    pendingProgrammaticResizes++;
    window.electronAPI.resizeWindow(targetWinWidth, targetHeight, toolbarPosition, reposition, targetX, targetY);
  }
}

function closeAllPanels() {
  activeTab = null;

  // Deactivate buttons
  aiBtn.classList.remove('active');
  captureBtn.classList.remove('active');

  // ── 3-LAYER HUD: hide the entire #ai-layer strip when Assistant is closed ──
  const aiLayerEl = document.getElementById('ai-layer');
  if (aiLayerEl) aiLayerEl.style.display = 'none';

  // Legacy panel compat (panels container is hidden by CSS)
  panelsContainer.classList.remove('active');
  if (aiPanel) aiPanel.classList.remove('active');

  // Save to localStorage
  safeSetItem('stealth_activeTab', '');

  // Resize window to fit remaining visible layers
  updateWindowSize();
}

function openPanel(tabName) {
  activeTab = tabName;

  // Activate matching nav button
  aiBtn.classList.toggle('active', tabName === 'ai');
  captureBtn.classList.toggle('active', tabName === 'code');

  // ── 3-LAYER HUD: show the entire #ai-layer strip; extended input row is always visible inside it ──
  const aiLayerEl = document.getElementById('ai-layer');
  const aiLayerExtended = document.getElementById('ai-layer-extended');
  if (tabName === 'ai') {
    if (aiLayerEl) aiLayerEl.style.display = 'flex';
    if (aiLayerExtended) aiLayerExtended.classList.add('active');

    // Apply saved answer height if present
    const answerBlock = document.getElementById('answer-block');
    const savedAnswerHeight = safeGetItem('stealth_answerHeight');
    if (answerBlock && savedAnswerHeight) {
      answerBlock.style.height = Math.max(60, Math.min(800, parseFloat(savedAnswerHeight))) + 'px';
    }
  } else {
    // For other tabs (e.g. 'code'), keep ai-layer as-is
    if (aiLayerExtended) aiLayerExtended.classList.remove('active');
  }

  // Legacy panel compat — keep panels-container hidden
  panelsContainer.classList.remove('active');
  if (aiPanel) aiPanel.classList.remove('active');

  // Save to localStorage
  safeSetItem('stealth_activeTab', tabName);

  // Resize window to fit new layer heights
  updateWindowSize();
}

function toggleTab(tabName) {
  if (activeTab === tabName) {
    closeAllPanels();
  } else {
    openPanel(tabName);
  }
}

aiBtn.addEventListener('click', () => toggleTab('ai'));


// ── Drag-to-Move: hold position-btn and drag to move the window ──────────────
// Using pointer capture to drag the window smoothly via IPC delta movements
const dragButtons = [
  document.getElementById('setup-position-btn'),
  document.getElementById('recent-position-btn'),
  document.getElementById('position-btn')
];
dragButtons.forEach(btn => {
  if (btn) {
    btn.addEventListener('pointerdown', () => {
      isDraggingWindow = true;
      const appCont = document.querySelector('.app-container');
      if (appCont) appCont.style.opacity = Math.min(1.0, userOpacity);
    });
  }
});

// -------------------------------------------------------------
// 4. MOCK AI AND UTILITY LOGIC
// -------------------------------------------------------------

// -- AI HELP PANEL REAL-TIME SPEECH & ANSWERING --
const recordBtn = document.getElementById('record-btn');
const recordText = document.getElementById('record-text');
const recordDot = recordBtn.querySelector('.record-dot');
const transcriptBlock = document.getElementById('transcript-block');

// ── Degraded live states (LLD #20 / #61) ──────────────────────────────────────
// A transcript gap (speech-to-text reconnecting) or delayed saving must stay visible: never let a gappy or
// unsaved transcript look complete. Shown above the transcript until the state clears.
const liveDegraded = { gapOpen: false, gapCount: 0, lastGapAt: null, notSaving: false };

function renderLiveDegradedNotice() {
  if (!transcriptBlock || !transcriptBlock.parentElement) return;
  let el = document.getElementById('live-degraded-notice');
  const parts = [];
  if (liveDegraded.gapOpen) {
    parts.push('Transcription reconnecting: speech right now is not being captured.');
  } else if (liveDegraded.gapCount > 0) {
    const n = liveDegraded.gapCount;
    const at = liveDegraded.lastGapAt ? ` (last at ${liveDegraded.lastGapAt.toLocaleTimeString()})` : '';
    parts.push(`${n} transcript gap${n === 1 ? '' : 's'}${at}: some speech may be missing.`);
  }
  if (liveDegraded.notSaving) parts.push('Transcript saving is delayed; it will be retried.');
  if (!parts.length) {
    if (el) el.remove();
    return;
  }
  if (!el) {
    el = document.createElement('div');
    el.id = 'live-degraded-notice';
    el.style.cssText = [
      'background:rgba(245,158,11,0.12)', 'border:1px solid rgba(245,158,11,0.45)', 'color:#fcd34d',
      'border-radius:8px', 'padding:6px 10px', 'font-size:11px', 'line-height:1.4', 'margin:4px 0',
    ].join(';');
    transcriptBlock.parentElement.insertBefore(el, transcriptBlock);
  }
  el.textContent = parts.join('  ·  ');
}

function noteLiveDegradedEvent(evt) {
  if (evt === 'transcript.gap') {
    if (!liveDegraded.gapOpen) liveDegraded.gapCount += 1;
    liveDegraded.gapOpen = true;
    liveDegraded.lastGapAt = new Date();
  } else if (evt === 'transcript.final' || evt === 'transcript.partial') {
    if (!liveDegraded.gapOpen) return; // speech arriving again closes the gap (it stays counted)
    liveDegraded.gapOpen = false;
  } else if (evt === 'persistence.degraded') {
    liveDegraded.notSaving = true;
  } else if (evt === 'persistence.recovered') {
    liveDegraded.notSaving = false;
  } else {
    return;
  }
  renderLiveDegradedNotice();
}

function resetLiveDegraded() {
  Object.assign(liveDegraded, { gapOpen: false, gapCount: 0, lastGapAt: null, notSaving: false });
  renderLiveDegradedNotice();
}

const answerBlock = document.getElementById('answer-block');
const aiAnswerBtn = document.getElementById('ai-answer-btn');
const copyAnswerBtn = document.getElementById('copy-answer-btn');
const aiInput = document.getElementById('ai-input');
const aiSend = document.getElementById('ai-send');

let mediaRecorder = null;
let dgSocket = null;
let isRecording = false;
let isRecordingSystem = false;
let isRecordingMic = false;
let accumulatedTranscript = '';
let activeMicStream = null;
let activeSystemStream = null;
let micSourceNode = null;
let systemSourceNode = null;
let audioCtx = null;
let audioDestNode = null;

// ── Transcript Buffering ─────────────────────────────────────────────────────
// Accumulate is_final chunks and only flush to the backend as a meaningful block
// after a silence gap (TRANSCRIPT_FLUSH_SILENCE_MS) or when enough words pile up.
const TRANSCRIPT_FLUSH_SILENCE_MS = 8000; // 8 s of no new speech → flush
const TRANSCRIPT_FLUSH_WORD_THRESHOLD = 80; // flush early if buffer hits this many words
let transcriptChunkBuffer = '';           // pending text not yet saved to backend
let transcriptFlushTimer = null;          // setTimeout handle for silence-based flush

// Flush the current buffer to the backend as one coherent block, then reset.
function flushTranscriptBuffer() {
  if (transcriptFlushTimer) {
    clearTimeout(transcriptFlushTimer);
    transcriptFlushTimer = null;
  }
  const content = transcriptChunkBuffer.trim();
  transcriptChunkBuffer = '';
  if (!content || !sessionToken || !shouldSaveTranscript) return;
  window.electronAPI.saveTranscriptBlock(sessionToken, {
    speaker: 'interviewer',
    content: content,
    source: 'speaker_audio'
  }).catch(e => console.warn('[Save Transcript] Buffered backend save failed:', e.message));
  console.log(`[Transcript Buffer] Flushed ${content.split(/\s+/).length} words to backend.`);
}

// The candidate's own words (mic socket, issue #69) are saved as "you" blocks, never fed to auto-answer.
let candidateChunkBuffer = '';
let candidateFlushTimer = null;

function flushCandidateBuffer() {
  if (candidateFlushTimer) {
    clearTimeout(candidateFlushTimer);
    candidateFlushTimer = null;
  }
  const content = candidateChunkBuffer.trim();
  candidateChunkBuffer = '';
  if (!content || !sessionToken || !shouldSaveTranscript) return;
  window.electronAPI.saveTranscriptBlock(sessionToken, {
    speaker: 'you',
    content: content,
    source: 'mic_audio'
  }).catch(e => console.warn('[Save Transcript] Candidate block save failed:', e.message));
}

// Live transcript strip: who said what. Labels come from the server ("You", "Interviewer", "Interviewer 2", ...)
// and are only shown once more than one speaker has been heard.
const LIVE_ENTRIES_MAX = 300;
const liveEntries = [];                       // finals: { label, you, text }, same speaker merged
const liveInterims = { you: null, them: null }; // current interim per side: { label, text }

function resetLiveTranscriptView() {
  liveEntries.length = 0;
  liveInterims.you = null;
  liveInterims.them = null;
  candidateChunkBuffer = '';
  if (candidateFlushTimer) { clearTimeout(candidateFlushTimer); candidateFlushTimer = null; }
}

function buildLabeledTranscript() {
  const labels = new Set(liveEntries.map(e => e.label));
  if (labels.size <= 1) return accumulatedTranscript ? accumulatedTranscript.trim() : '';
  return liveEntries.map(e => `${e.label}: ${e.text}`).join('\n');
}

function liveLabelColor(label, you) {
  if (you) return '#4ade80';
  return label === 'Interviewer' ? '#5eead4' : '#c4b5fd';
}

function renderLiveTranscript() {
  const shown = liveEntries.slice();
  const pending = [liveInterims.them, liveInterims.you].filter(Boolean);
  const labels = new Set(shown.map(e => e.label).concat(pending.map(e => e.label)));
  const withLabels = labels.size > 1;
  let html = '';
  let prev = null;
  for (const e of shown) {
    if (withLabels && e.label !== prev) {
      html += `${html ? ' ' : ''}<span style="font-weight: 700; color: ${liveLabelColor(e.label, e.you)};">${escapeHtml(e.label)}:</span> `;
    } else if (html) {
      html += ' ';
    }
    html += escapeHtml(e.text);
    prev = e.label;
  }
  for (const e of pending) {
    if (withLabels && e.label !== prev) {
      html += `${html ? ' ' : ''}<span style="font-weight: 700; color: ${liveLabelColor(e.label, e.you)};">${escapeHtml(e.label)}:</span> `;
    } else if (html) {
      html += ' ';
    }
    html += `<span style="color: var(--text-muted); font-style: italic;">${escapeHtml(e.text)}</span>`;
    prev = e.label;
  }
  transcriptBlock.innerHTML = html;
  transcriptBlock.dataset.liveRendered = 'true';
}

// New Mic Button elements
const micBtnAi = document.getElementById('mic-btn-ai');
const micText = document.getElementById('mic-text');

let isSTTListenersBound = false;
let pcmProcessorNode = null;
let mixedAudioGainNode = null;

// High-fidelity downsampler & Float32 to 16-bit Linear PCM converter
function downsampleAndConvertToInt16(inputBuffer, inputSampleRate, targetSampleRate = 16000) {
  if (inputSampleRate === targetSampleRate) {
    const l = inputBuffer.length;
    const buf = new Int16Array(l);
    for (let i = 0; i < l; i++) {
      const s = Math.max(-1, Math.min(1, inputBuffer[i]));
      buf[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
    }
    return buf.buffer;
  }

  const sampleRateRatio = inputSampleRate / targetSampleRate;
  const newLength = Math.round(inputBuffer.length / sampleRateRatio);
  const result = new Int16Array(newLength);
  let offsetResult = 0;
  let offsetBuffer = 0;

  while (offsetResult < result.length) {
    const nextOffsetBuffer = Math.round((offsetResult + 1) * sampleRateRatio);
    let accum = 0;
    let count = 0;
    for (let i = offsetBuffer; i < nextOffsetBuffer && i < inputBuffer.length; i++) {
      accum += inputBuffer[i];
      count++;
    }
    const sample = count > 0 ? (accum / count) : 0;
    const s = Math.max(-1, Math.min(1, sample));
    result[offsetResult] = s < 0 ? s * 0x8000 : s * 0x7FFF;
    offsetResult++;
    offsetBuffer = nextOffsetBuffer;
  }
  return result.buffer;
}

// Function to ensure PCM Audio Processor is streaming mixed audio to the backend live socket
function ensureMediaRecorderRunning(forceRestart = false) {
  if (!audioCtx || audioCtx.state === 'closed') return;

  if (!mixedAudioGainNode) {
    mixedAudioGainNode = audioCtx.createGain();
  }

  if (forceRestart && pcmProcessorNode) {
    try { pcmProcessorNode.disconnect(); } catch (e) { }
    pcmProcessorNode = null;
  }

  if (!pcmProcessorNode) {
    try {
      // 4096 buffer size at 48kHz produces smooth ~85ms PCM chunks
      pcmProcessorNode = audioCtx.createScriptProcessor(4096, 1, 1);
      pcmProcessorNode.onaudioprocess = (event) => {
        if (!isRecording) return;
        const inputData = event.inputBuffer.getChannelData(0);
        if (inputData && inputData.length > 0) {
          // Capture time of this buffer's first sample (monotonic clock, epoch ms) for the rm1 frame header.
          const bufferMs = (inputData.length / audioCtx.sampleRate) * 1000;
          const captureTs = performance.timeOrigin + performance.now() - bufferMs;
          const pcmBuffer = downsampleAndConvertToInt16(inputData, audioCtx.sampleRate, 16000);
          window.electronAPI.sendAudioChunk(pcmBuffer, captureTs);
        }
      };

      const silentGain = audioCtx.createGain();
      silentGain.gain.value = 0;
      mixedAudioGainNode.connect(pcmProcessorNode);
      pcmProcessorNode.connect(silentGain);
      silentGain.connect(audioCtx.destination);
      console.log(`[Audio Capture] Linear16 PCM audio streaming active (${audioCtx.sampleRate}Hz -> 16000Hz).`);
    } catch (e) {
      console.error('[Audio Capture] Failed to initialize PCM audio processor:', e);
    }
  }
}

// ── Mic stream (issue #69) ── The mic has its own PCM processor and backend socket (channel=mic), so the server
// can tell the candidate ("You") from the interviewer(s) on the speaker socket. With speaker capture on, the mic
// is the candidate; with it off (in-person interview, interviewer on the mic) the mic is the interviewer.
let micPcmNode = null;

function micRole() {
  return isRecordingSystem ? 'you' : 'interviewer';
}

function startMicPcm() {
  stopMicPcm();
  if (!audioCtx || audioCtx.state === 'closed' || !micSourceNode) return;
  try {
    micPcmNode = audioCtx.createScriptProcessor(4096, 1, 1);
    micPcmNode.onaudioprocess = (event) => {
      if (!isRecordingMic) return;
      const inputData = event.inputBuffer.getChannelData(0);
      if (inputData && inputData.length > 0 && window.electronAPI.sendMicAudioChunk) {
        const bufferMs = (inputData.length / audioCtx.sampleRate) * 1000;
        const captureTs = performance.timeOrigin + performance.now() - bufferMs;
        window.electronAPI.sendMicAudioChunk(downsampleAndConvertToInt16(inputData, audioCtx.sampleRate, 16000), captureTs);
      }
    };
    const silent = audioCtx.createGain();
    silent.gain.value = 0;
    micSourceNode.connect(micPcmNode);
    micPcmNode.connect(silent);
    silent.connect(audioCtx.destination);
  } catch (e) {
    console.error('[Audio Capture] Failed to start the mic PCM processor:', e);
  }
}

function stopMicPcm() {
  if (micPcmNode) {
    try { micPcmNode.disconnect(); } catch (e) { }
    micPcmNode.onaudioprocess = null;
    micPcmNode = null;
  }
}

function startMicSocket() {
  if (!window.electronAPI.startMicTranscription) return;
  const selectedLanguage = document.getElementById('setup-language-select')?.value || 'en';
  window.electronAPI.startMicTranscription({
    language: selectedLanguage,
    sessionId: backendUrl ? activeSessionId : '',
    token: getLoginToken(),
    role: micRole(),
  });
}

// Toggle recording state for system capture
async function toggleRecording() {
  await toggleSource('system');
}

// Toggle recording state for mic capture
async function toggleMicRecording() {
  await toggleSource('mic');
}

// Ensure Web Audio context, destination node, and the backend live socket are ready
async function ensureAudioPipelineReady() {
  if (!audioCtx || audioCtx.state === 'closed') {
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    mixedAudioGainNode = audioCtx.createGain();
    audioDestNode = audioCtx.createMediaStreamDestination();
    mixedAudioGainNode.connect(audioDestNode);
  }
  if (!mixedAudioGainNode) {
    mixedAudioGainNode = audioCtx.createGain();
    if (audioDestNode) mixedAudioGainNode.connect(audioDestNode);
  }
  if (audioCtx.state === 'suspended') {
    try { await audioCtx.resume(); } catch (e) { }
  }
  if (!audioDestNode) {
    audioDestNode = audioCtx.createMediaStreamDestination();
    mixedAudioGainNode.connect(audioDestNode);
  }

  // Live audio goes through the backend socket for this session (auth, quotas and token metering
  // apply there); main.js streams the PCM and relays transcript.partial / transcript.final back.
  const selectedLanguage = document.getElementById('setup-language-select')?.value || 'en';
  window.electronAPI.startTranscription({
    language: selectedLanguage,
    sessionId: backendUrl ? activeSessionId : '',
    token: getLoginToken(),
  });

  if (!isSTTListenersBound) {
    isSTTListenersBound = true;

    window.electronAPI.onTranscriptionStatus((data) => {
      console.log(`[Live STT] Status: ${data.status} (Provider: ${data.provider})`);
      recordBtn.style.pointerEvents = 'auto';
      if (micBtnAi) micBtnAi.style.pointerEvents = 'auto';

      if (data.status === 'listening') {
        ensureMediaRecorderRunning(true);
      } else if (data.status === 'error' && data.code === 'NO_BACKEND_SESSION') {
        showInlineError('Live transcription needs a signed-in session. Sign in and start a new session to transcribe.', transcriptBlock);
      } else if (data.status === 'error') {
        console.warn(`[Live STT] Connection error: ${data.error || ''}`);
        showInlineError('Could not connect to live transcription. Check your connection and try again.', transcriptBlock);
      } else if (data.status === 'closed') {
        // 44xx closes arrive as unified-ws-event errors (handled below); this is a drop that ran out of retries.
        console.warn(`[Live STT] Connection closed (code ${data.code || ''}): ${data.reason || ''}`);
        if (isRecording) {
          showInlineError('Live transcription disconnected. Toggle the mic or audio off and on to reconnect.', transcriptBlock);
        }
      }
    });

    window.electronAPI.onTranscriptChunk(({ text, is_final }) => {
      handleTranscriptChunk(text, is_final);
    });

    if (window.electronAPI.onMicTranscriptionStatus) {
      window.electronAPI.onMicTranscriptionStatus((data) => {
        if (!data) return;
        if (data.status === 'listening') {
          console.log(`[Mic STT] Listening as ${data.role === 'you' ? 'You' : 'Interviewer'}`);
        } else if (data.status === 'refused' && data.code === 4404) {
          endSessionFromServer();
        } else if (data.status === 'refused') {
          showInlineError(data.code === 4402
            ? 'Your session tokens are used up. Top up or upgrade in the RoundMate web app to continue.'
            : 'The server refused the mic transcription. Toggle the mic off and on to retry.', transcriptBlock);
        } else if (data.status === 'closed' && isRecordingMic) {
          showInlineError('Mic transcription disconnected. Toggle the mic off and on to reconnect.', transcriptBlock);
        }
      });
    }

    if (window.electronAPI.onUnifiedWSEvent) {
      window.electronAPI.onUnifiedWSEvent((msg) => {
        if (!msg) return;
        const evt = msg.event || msg.type || '';
        noteLiveDegradedEvent(evt);
        if ((evt === 'question.preview' || evt === 'predictive_preview') && msg.predicted_question) {
          console.log(`[PredictivePreview] prediction ${msg.prediction_id || ''} (confidence ${msg.confidence || 0})`);
        } else if ((evt === 'transcript.final' || evt === 'transcript.partial') && msg.text) {
          handleTranscriptChunk(msg.text, evt === 'transcript.final', msg.speaker, msg.speaker_label);
        } else if (evt === 'error' && (msg.code === 'TOKENS_EXHAUSTED' || msg.payload?.code === 'TOKENS_EXHAUSTED')) {
          // The server stopped live time: the session token balance ran out (close code 4402).
          showInlineError('Your session tokens are used up. Top up or upgrade in the RoundMate web app to continue.', transcriptBlock);
          Promise.resolve().then(() => endSession()).catch((e) => console.warn('[Entitlement] endSession failed:', e && e.message));
        } else if (evt === 'error' && msg.code === 'SERVER_DRAINING') {
          console.info('[UnifiedWS] Server restarting; reconnecting');
        } else if (evt === 'session.resumed') {
          console.info('[UnifiedWS] Session resumed after reconnect');
        } else if (evt === 'error' && msg.code === 'SESSION_REFUSED' && Number(msg.close_code) === 4404) {
          // The server ended the session (10 minutes with no activity): stop capture here too, don't reconnect.
          endSessionFromServer();
        } else if (evt === 'error' && msg.code === 'SESSION_REFUSED') {
          showInlineError(msg.message || 'The server refused this live session.', transcriptBlock);
        }
      });
    }
  }
}

// The server ended the live session (close 4404, after 10 minutes with no activity). Both sockets report it,
// so act once per session: say why, then end it here (stops capture and the timer).
let serverEndedSessionId = null;
function endSessionFromServer() {
  // No session (already ended by the other socket's report) or this one already handled: nothing to do.
  if (!sessionToken || serverEndedSessionId === sessionToken) return;
  serverEndedSessionId = sessionToken;
  Promise.resolve().then(() => endSession())
    .catch((e) => console.warn('[Session] endSession failed:', e && e.message))
    // endSession returns to the setup screen, so say why there.
    .finally(() => showInlineError('This session ended after 10 minutes with no activity.'));
}

let localSpeechRecognition = null;

// ── Auto-answer ────────────────────────────────────────────────────────────────
// Fires at most one answer per question:
//  - waits for a pause (any interim chunk = still talking, so the timer resets);
//  - judges the whole unanswered text since the last answer, not a single STT segment
//    (Deepgram's endpointing=10 splits one question into many tiny finals);
//  - requires the LAST sentence to actually be a question, so the candidate reading
//    an answer aloud ("...and that's how I'd scale it") doesn't trigger a new one;
//  - never starts while another answer is still streaming.

function isAutoAnswerEnabled() {
  const el = document.getElementById('setup-auto-answer');
  return Boolean(el && el.checked);
}

function isAnswerInFlight() {
  return answerInFlightSince > 0 && (Date.now() - answerInFlightSince) < ANSWER_LOCK_MAX_MS;
}

function cancelPendingAutoAnswer() {
  if (autoAnswerTimeoutId) {
    clearTimeout(autoAnswerTimeoutId);
    autoAnswerTimeoutId = null;
  }
}

const QUESTION_OPENERS = [
  'what', 'why', 'how', 'when', 'where', 'who', 'which', 'whats', 'hows',
  'can you', 'could you', 'would you', 'will you', 'should', 'do you', 'did you', 'does',
  'have you', 'has', 'are you', 'were you', 'is there', 'are there', 'is it',
  'explain', 'describe', 'tell me', 'tell us', 'walk me', 'walk us', 'talk me', 'talk about',
  'give me', 'give us', 'share', 'imagine', 'suppose', 'lets say', 'say you',
];

function isLikelyQuestion(sentence) {
  if (!sentence) return false;
  const trimmed = sentence.trim();
  const clean = trimmed.toLowerCase().replace(/[^\w\s]/g, '').trim();
  const words = clean.split(/\s+/).filter(Boolean);
  if (words.length < 3) return false;
  if (CONVERSATIONAL_FILLERS.has(clean)) return false;
  if (trimmed.endsWith('?')) return true;
  return QUESTION_OPENERS.some((opener) => clean === opener || clean.startsWith(opener + ' '));
}

// Returns { fire, delayMs } for the text the interviewer has said since the last answer.
function evaluatePendingQuestion() {
  const pending = accumulatedTranscript.slice(lastAnswerOffset).trim();
  if (pending.split(/\s+/).filter(Boolean).length < 4) return { fire: false };
  const sentences = splitIntoSentences(pending);
  const last = sentences.length ? sentences[sentences.length - 1] : pending;
  if (!isLikelyQuestion(last)) return { fire: false };
  return {
    fire: true,
    delayMs: last.trim().endsWith('?') ? AUTO_ANSWER_DELAY_QUESTION_MS : AUTO_ANSWER_DELAY_DEFAULT_MS,
  };
}

function scheduleAutoAnswer() {
  cancelPendingAutoAnswer();
  if (!isAutoAnswerEnabled() || isAnswerInFlight()) return;
  const { fire, delayMs } = evaluatePendingQuestion();
  if (!fire) return;
  autoAnswerTimeoutId = setTimeout(() => {
    autoAnswerTimeoutId = null;
    // Re-check at fire time: more speech or another answer may have started meanwhile.
    if (!isAutoAnswerEnabled() || isAnswerInFlight()) return;
    if (!evaluatePendingQuestion().fire) return;
    queryAssistant(null, false);
  }, delayMs);
}

function handleTranscriptChunk(text, is_final, speaker, speakerLabel) {
  if (!text || !text.trim()) return;
  const cleanTranscript = text.trim();
  const you = speaker === 'you';
  const label = speakerLabel || (you ? 'You' : 'Interviewer');

  const existingText = transcriptBlock.textContent.trim();
  if (!existingText || transcriptBlock.dataset.placeholder === 'true') {
    transcriptBlock.textContent = '';
    transcriptBlock.dataset.placeholder = 'false';
  }

  if (is_final) {
    const last = liveEntries[liveEntries.length - 1];
    if (last && last.label === label) last.text += ' ' + cleanTranscript;
    else liveEntries.push({ label, you, text: cleanTranscript });
    if (liveEntries.length > LIVE_ENTRIES_MAX) liveEntries.splice(0, liveEntries.length - LIVE_ENTRIES_MAX);
    liveInterims[you ? 'you' : 'them'] = null;
    transcriptBlock.dataset.placeholder = 'false';

    if (you) {
      // The candidate's own words: shown and saved, but never treated as the interviewer's question.
      if (shouldSaveTranscript && sessionToken) {
        candidateChunkBuffer += (candidateChunkBuffer ? ' ' : '') + cleanTranscript;
        if (candidateFlushTimer) clearTimeout(candidateFlushTimer);
        candidateFlushTimer = setTimeout(flushCandidateBuffer, TRANSCRIPT_FLUSH_SILENCE_MS);
        if (candidateChunkBuffer.split(/\s+/).filter(Boolean).length >= TRANSCRIPT_FLUSH_WORD_THRESHOLD) flushCandidateBuffer();
      }
      renderLiveTranscript();
      transcriptBlock.scrollLeft = transcriptBlock.scrollWidth;
      return;
    }

    accumulatedTranscript += (accumulatedTranscript ? ' ' : '') + cleanTranscript;
    renderLiveTranscript();

    if (shouldSaveTranscript) {
      const existingBuffer = safeGetItem('stealth_transcript_buffer') || '';
      const updatedBuffer = existingBuffer ? existingBuffer + ' ' + cleanTranscript : cleanTranscript;
      safeSetItem('stealth_transcript_buffer', updatedBuffer);

      if (sessionToken) {
        transcriptChunkBuffer += (transcriptChunkBuffer ? ' ' : '') + cleanTranscript;
        if (transcriptFlushTimer) clearTimeout(transcriptFlushTimer);
        transcriptFlushTimer = setTimeout(flushTranscriptBuffer, TRANSCRIPT_FLUSH_SILENCE_MS);
        const wordCount = transcriptChunkBuffer.split(/\s+/).filter(Boolean).length;
        if (wordCount >= TRANSCRIPT_FLUSH_WORD_THRESHOLD) flushTranscriptBuffer();
      }
    }

    scheduleAutoAnswer();
  } else {
    liveInterims[you ? 'you' : 'them'] = { label, you, text: cleanTranscript };
    // The interviewer is still talking — don't fire mid-sentence.
    if (!you) cancelPendingAutoAnswer();
    renderLiveTranscript();
  }
  transcriptBlock.scrollLeft = transcriptBlock.scrollWidth;
}

function startLocalSpeechRecognition() {
  if (isWebSpeechDisabled) return;

  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) {
    console.warn('[STT Fallback] WebkitSpeechRecognition is not supported in this browser environment.');
    return;
  }
  if (localSpeechRecognition) {
    try { localSpeechRecognition.stop(); } catch (e) { }
  }
  try {
    localSpeechRecognition = new SpeechRecognition();
    localSpeechRecognition.continuous = true;
    localSpeechRecognition.interimResults = true;
    const selectedLanguage = document.getElementById('setup-language-select')?.value || 'en';
    localSpeechRecognition.lang = selectedLanguage === 'en' ? 'en-US' : selectedLanguage;

    localSpeechRecognition.onresult = (event) => {
      webSpeechErrorCount = 0;
      for (let i = event.resultIndex; i < event.results.length; ++i) {
        const text = event.results[i][0].transcript;
        const isFinal = event.results[i].isFinal;
        if (text && text.trim()) {
          console.log(`[WebSpeech STT Fallback] Transcript chunk (${text.trim().length} chars, final: ${isFinal})`);
          handleTranscriptChunk(text.trim(), isFinal);
        }
      }
    };

    localSpeechRecognition.onerror = (e) => {
      console.warn('[WebSpeech STT Fallback] Error:', e.error);
      isWebSpeechDisabled = true;
      try { localSpeechRecognition.stop(); } catch (err) { }
    };

    localSpeechRecognition.onend = () => {
      if (isRecording && !isWebSpeechDisabled) {
        try { localSpeechRecognition.start(); } catch (e) { }
      }
    };

    localSpeechRecognition.start();
    console.log('[STT Engine] WebSpeech API fallback active.');
  } catch (e) {
    console.error('[WebSpeech STT Fallback] Failed to start:', e.message);
  }
}

// Toggle audio capture for a specific source ('system' or 'mic')
async function toggleSource(source) {
  if (source === 'system') {
    isRecordingSystem = !isRecordingSystem;
  } else if (source === 'mic') {
    isRecordingMic = !isRecordingMic;
  }

  isRecording = isRecordingSystem || isRecordingMic;

  // Case 1: Both are now inactive → Stop recording completely
  if (!isRecording) {
    stopRecording();
    return;
  }

  // Ensure Audio Context & Deepgram Socket are initialized
  try {
    await ensureAudioPipelineReady();
  } catch (err) {
    console.error('[Audio Capture] Failed to initialize audio pipeline:', err);
    showInlineError(`Audio capture error: ${err.message}`, answerBlock);
    resetRecordButton();
    isRecordingSystem = false;
    isRecordingMic = false;
    isRecording = false;
    return;
  }

  // Handle stream creation/destruction and UI updates for the active source
  if (source === 'system') {
    if (isRecordingSystem) {
      // Start system loopback
      recordText.textContent = 'Connecting...';
      recordBtn.style.pointerEvents = 'none';
      try {
        console.log('[Audio Capture] Attempting loopback screen-audio capture...');
        const sources = await window.electronAPI.getDesktopSources();
        const screenSources = sources && sources.filter ? sources.filter(s => s.id.startsWith('screen')) : [];
        const screenSource = screenSources.length > 0 ? screenSources[0] : (sources && sources[0] ? sources[0] : null);

        if (screenSource) {
          try {
            activeSystemStream = await navigator.mediaDevices.getUserMedia({
              audio: {
                mandatory: {
                  chromeMediaSource: 'desktop'
                }
              },
              video: {
                mandatory: {
                  chromeMediaSource: 'desktop',
                  chromeMediaSourceId: screenSource.id
                }
              }
            });
          } catch (deskErr) {
            console.warn('[Audio Capture] Primary desktop capture failed, trying standard audio stream:', deskErr.message);
            activeSystemStream = await navigator.mediaDevices.getUserMedia({ audio: true });
          }

          const audioTracks = activeSystemStream.getAudioTracks();
          if (audioTracks.length > 0) {
            const audioOnlyStream = new MediaStream(audioTracks);
            if (!audioCtx || audioCtx.state === 'closed') {
              audioCtx = new (window.AudioContext || window.webkitAudioContext)();
              mixedAudioGainNode = audioCtx.createGain();
              audioDestNode = audioCtx.createMediaStreamDestination();
              mixedAudioGainNode.connect(audioDestNode);
            }
            systemSourceNode = audioCtx.createMediaStreamSource(audioOnlyStream);
            systemSourceNode.connect(mixedAudioGainNode);
            if (audioCtx && audioCtx.state === 'suspended') {
              try { await audioCtx.resume(); } catch (e) { }
            }

            ensureMediaRecorderRunning(true);

            recordBtn.style.pointerEvents = 'auto';
            recordBtn.classList.add('recording');
            recordDot.classList.add('recording');
            recordText.textContent = 'Listening';
            console.log('[Audio Capture] Successfully connected system audio stream.');
          } else {
            throw new Error('No audio tracks detected in capture stream');
          }
        } else {
          console.warn('[Audio Capture] No screen source found for loopback capture.');
          isRecordingSystem = false;
          recordBtn.style.pointerEvents = 'auto';
          recordText.textContent = 'Speaker';
          showInlineError('No display screen source detected for speaker audio.', answerBlock);
        }
      } catch (sysErr) {
        console.warn('[Audio Capture] Loopback capture failed:', sysErr.message);
        isRecordingSystem = false;
        recordBtn.style.pointerEvents = 'auto';
        recordText.textContent = 'Speaker';
        showInlineError(`Speaker capture error: ${sysErr.message}`, answerBlock);
      }
    } else {
      // Stop system loopback
      if (systemSourceNode) {
        try { systemSourceNode.disconnect(); } catch (e) { }
        systemSourceNode = null;
      }
      if (activeSystemStream) {
        activeSystemStream.getTracks().forEach(track => track.stop());
        activeSystemStream = null;
      }
      recordBtn.classList.remove('recording');
      recordDot.classList.remove('recording');
      recordText.textContent = 'Speaker';
    }
  } else if (source === 'mic') {
    if (isRecordingMic) {
      // Start microphone
      if (micText) micText.textContent = 'Connecting...';
      if (micBtnAi) micBtnAi.style.pointerEvents = 'none';
      try {
        console.log('[Audio Capture] Attempting hardware microphone capture...');
        activeMicStream = await navigator.mediaDevices.getUserMedia({ audio: true });

        if (!audioCtx || audioCtx.state === 'closed') {
          audioCtx = new (window.AudioContext || window.webkitAudioContext)();
          mixedAudioGainNode = audioCtx.createGain();
          audioDestNode = audioCtx.createMediaStreamDestination();
          mixedAudioGainNode.connect(audioDestNode);
        }
        micSourceNode = audioCtx.createMediaStreamSource(activeMicStream);
        if (audioCtx && audioCtx.state === 'suspended') { try { await audioCtx.resume(); } catch (e) { } }

        // Issue #69: the mic is not mixed into the speaker stream; it has its own processor and socket.
        startMicPcm();
        startMicSocket();

        if (micBtnAi) {
          micBtnAi.style.pointerEvents = 'auto';
          micBtnAi.classList.add('recording');
          micText.textContent = 'Mic Active';
          micBtnAi.style.background = 'rgba(255, 255, 255, 0.18)';
          micBtnAi.style.borderColor = 'rgba(255, 255, 255, 0.5)';
          micBtnAi.style.color = '#ffffff';
        }
        console.log('[Audio Capture] Successfully acquired microphone stream.');
      } catch (micErr) {
        console.warn('[Audio Capture] Microphone capture failed:', micErr.message);
        isRecordingMic = false;
        if (micBtnAi) {
          micBtnAi.style.pointerEvents = 'auto';
          micText.textContent = 'Mic';
        }
      }
    } else {
      // Stop microphone
      stopMicPcm();
      try { window.electronAPI.stopMicTranscription && window.electronAPI.stopMicTranscription(); } catch (e) { }
      flushCandidateBuffer();
      if (micSourceNode) {
        try { micSourceNode.disconnect(); } catch (e) { }
        micSourceNode = null;
      }
      if (activeMicStream) {
        activeMicStream.getTracks().forEach(track => track.stop());
        activeMicStream = null;
      }
      if (micBtnAi) {
        micBtnAi.classList.remove('recording');
        micText.textContent = 'Mic';
        micBtnAi.style.background = 'rgba(255, 255, 255, 0.08)';
        micBtnAi.style.borderColor = 'rgba(255, 255, 255, 0.22)';
        micBtnAi.style.color = '#ffffff';
      }
    }
  }

  isRecording = isRecordingSystem || isRecordingMic;
  if (source === 'system' && isRecordingMic) startMicSocket();
}

function stopRecording() {
  isRecordingSystem = false;
  isRecordingMic = false;
  isRecording = false;

  if (mediaRecorder && mediaRecorder.state !== 'inactive') {
    try {
      mediaRecorder.stop();
    } catch (e) { }
  }
  mediaRecorder = null;

  try {
    window.electronAPI.stopTranscription();
    if (window.electronAPI.stopMicTranscription) window.electronAPI.stopMicTranscription();
  } catch (e) { }
  stopMicPcm();
  flushCandidateBuffer();

  if (systemSourceNode) {
    try { systemSourceNode.disconnect(); } catch (e) { }
    systemSourceNode = null;
  }
  if (activeSystemStream) {
    activeSystemStream.getTracks().forEach(track => track.stop());
    activeSystemStream = null;
  }

  if (micSourceNode) {
    try { micSourceNode.disconnect(); } catch (e) { }
    micSourceNode = null;
  }
  if (activeMicStream) {
    activeMicStream.getTracks().forEach(track => track.stop());
    activeMicStream = null;
  }

  if (audioCtx) {
    audioCtx.close().catch(e => { });
    audioCtx = null;
  }
  audioDestNode = null;

  resetRecordButton();
  console.log('[Audio Capture] Capture stopped.');
}

function resetRecordButton() {
  isRecording = false;
  recordingSource = null;

  recordBtn.style.pointerEvents = 'auto';
  recordBtn.classList.remove('recording');
  recordDot.classList.remove('recording');
  recordText.textContent = 'Speaker';

  if (micBtnAi) {
    micBtnAi.style.pointerEvents = 'auto';
    micBtnAi.classList.remove('recording');
    micText.textContent = 'Mic';
    micBtnAi.style.background = 'rgba(255, 255, 255, 0.08)';
    micBtnAi.style.borderColor = 'rgba(255, 255, 255, 0.22)';
    micBtnAi.style.color = '#ffffff';
  }
}

// Sync user-typed/pasted text in the contenteditable transcript box → accumulatedTranscript
transcriptBlock.addEventListener('input', () => {
  transcriptBlock.dataset.liveRendered = 'false'; // the user edited it: their text is the transcript now
  const typed = transcriptBlock.textContent.trim();
  accumulatedTranscript = typed;
  transcriptBlock.dataset.placeholder = typed ? 'false' : 'true';
});

// Prevent newlines/formatting on paste — keep as plain text
transcriptBlock.addEventListener('paste', (e) => {
  e.preventDefault();
  const text = (e.clipboardData || window.clipboardData).getData('text/plain');
  document.execCommand('insertText', false, text);
});

// Copy Answer (header button — copies current visible text)
copyAnswerBtn.addEventListener('click', () => {
  const text = answerBlock.textContent.trim();
  if (text && !text.startsWith('Click the "Answer" button')) {
    navigator.clipboard.writeText(text);
    copyAnswerBtn.textContent = 'Copied!';
    setTimeout(() => { copyAnswerBtn.textContent = 'Copy'; }, 1500);
  }
});

// Copy All Answer button (sticky inside answer block)
if (copyAllAnswerBtn) {
  copyAllAnswerBtn.addEventListener('click', () => {
    const text = answerBlock.textContent.trim();
    if (text) {
      navigator.clipboard.writeText(text);
      copyAllAnswerBtn.textContent = 'Copied!';
      setTimeout(() => { copyAllAnswerBtn.textContent = 'Copy All'; }, 1500);
    }
  });
}

// Call AI — routes through backend (4-layer memory) or offline Gemini (local 4-layer memory)
// Call AI — routes through backend (4-layer memory) or offline Gemini (local 4-layer memory)
async function queryAssistant(manualQuestionText, isManual = false) {
  const _ttftStart = Date.now();
  cancelPendingAutoAnswer();
  answerInFlightSince = _ttftStart;
  answerBlock.classList.add('loading');
  updateWindowSize();

  try {
    let answer;
    let currentQuestion = '';
    let newEntry;

    if (backendUrl && sessionToken) {
      // Resolve the current question on the frontend to display it at the top
      if (isManual) {
        currentQuestion = manualQuestionText;
      } else {
        try {
          const detected = detectLatestQuestion(accumulatedTranscript, lastAnswerOffset);
          currentQuestion = detected.question || '';
        } catch (e) {
          currentQuestion = '';
        }
      }

      // Add new entry to history
      newEntry = { question: currentQuestion, answer: '', totalTimeSec: '' };
      answerHistory.push(newEntry);
      currentAnswerIndex = answerHistory.length - 1;
      updateAnswerNav();

      // ── BACKEND STREAMING MODE: text appears word-by-word in real-time ──────
      const payload = {
        full_transcript: accumulatedTranscript,
        manual_question: isManual ? manualQuestionText : null,
        last_offset: lastAnswerOffset,
        token: sessionToken,
      };

      // Clean up any stale listeners from a previous call
      window.electronAPI.removeAnswerStreamListeners();

      renderAnswerToDOM(answerBlock, 'Stealth AI is thinking...', currentQuestion);
      let rawBuffer = '';
      let answerStarted = false;
      let answerDone = false;
      let ttftMs = null;

      hasActiveAnswer = true;
      answerBlock.classList.remove('loading');

      await new Promise((resolve) => {
        // First chunk received — measure TTFT
        window.electronAPI.onAnswerStreamFirst((data) => {
          ttftMs = data.ttft_ms;
          console.log(`[Stream TTFT] First token in ${ttftMs}ms`);
        });

        let isJsonStream = null;

        // Each raw chunk from the HTTP stream
        window.electronAPI.onAnswerChunk((data) => {
          rawBuffer += data.chunk;

          // Detect stream format on the first non-empty chunk
          if (isJsonStream === null) {
            const trimmed = rawBuffer.trim();
            if (trimmed.length > 0) {
              isJsonStream = trimmed.startsWith('{');
            }
          }

          if (isJsonStream === false) {
            // Plain text stream
            newEntry.answer = rawBuffer;
            renderAnswerToDOM(answerBlock, rawBuffer, currentQuestion);
            answerBlock.scrollTop = answerBlock.scrollHeight;
            updateWindowSize();
          } else if (isJsonStream === true) {
            // JSON stream extraction
            if (!answerDone) {
              if (!answerStarted) {
                const answerKeyIdx = rawBuffer.indexOf('"answer"');
                if (answerKeyIdx !== -1) {
                  const colonIdx = rawBuffer.indexOf(':', answerKeyIdx);
                  if (colonIdx !== -1) {
                    let valStart = colonIdx + 1;
                    while (valStart < rawBuffer.length && rawBuffer[valStart] === ' ') valStart++;
                    if (rawBuffer[valStart] === '"') {
                      answerStarted = true;
                      rawBuffer = rawBuffer.slice(valStart + 1);
                    }
                  }
                }
              }

              if (answerStarted) {
                let displayText = rawBuffer
                  .replace(/\\n/g, '\n')
                  .replace(/\\t/g, '\t')
                  .replace(/\\"/g, '"')
                  .replace(/\\\\/g, '\\');

                displayText = displayText.replace(/"\s*\}?\s*$/, '');
                newEntry.answer = displayText;
                renderAnswerToDOM(answerBlock, displayText, currentQuestion);
                answerBlock.scrollTop = answerBlock.scrollHeight;
                updateWindowSize();
              }
            }
          }
        });

        // Stream finished
        window.electronAPI.onAnswerStreamEnd((data) => {
          if (data.new_offset != null) lastAnswerOffset = data.new_offset;
          answerDone = true;

          // Show TTFT badge
          const _ttftMs = ttftMs || (Date.now() - _ttftStart);
          const _ttftSec = (_ttftMs / 1000).toFixed(1);
          newEntry.totalTimeSec = `first token ${_ttftSec}s · total ${(data.total_ms / 1000).toFixed(1)}s`;

          renderActiveAnswer();

          // Save AI answer block to the session transcript database
          if (sessionToken && shouldSaveTranscript && newEntry.answer && newEntry.answer.trim()) {
            window.electronAPI.saveTranscriptBlock(sessionToken, {
              speaker: 'ai',
              content: newEntry.answer.trim(),
              source: 'ai_copilot'
            }).catch(e => console.warn('[Save Transcript] AI answer save failed:', e.message));
          }

          window.electronAPI.removeAnswerStreamListeners();
          resolve();
        });

        // Stream error
        window.electronAPI.onAnswerStreamError((data) => {
          window.electronAPI.removeAnswerStreamListeners();
          resolve();
          throw new Error(data.error || 'Stream error');
        });

        // Kick off the stream
        window.electronAPI.queryBackendStream(payload).then((res) => {
          if (res && res.error) {
            window.electronAPI.removeAnswerStreamListeners();
            answerBlock.innerHTML = `<span style="color:var(--accent-danger);">Error: ${escapeHTML(res.error)}</span>`;
            resolve();
          }
        }).catch((e) => {
          window.electronAPI.removeAnswerStreamListeners();
          resolve();
        });
      });

      return;

    } else {
      // ── OFFLINE MODE: local 4-layer memory system ─────────────────────────
      const startTime = Date.now();
      let latestQuestion;
      let newOffset = accumulatedTranscript.length;

      if (isManual && manualQuestionText && manualQuestionText.trim().length > 0) {
        latestQuestion = manualQuestionText.trim();
      } else {
        const detected = detectLatestQuestion(accumulatedTranscript, lastAnswerOffset);
        latestQuestion = detected.question;
        newOffset = detected.newOffset;

        if (!latestQuestion) {
          throw new Error('No new question detected in transcript since last answer.');
        }
      }

      currentQuestion = latestQuestion;

      // Add to history
      newEntry = { question: currentQuestion, answer: '', totalTimeSec: '' };
      answerHistory.push(newEntry);
      currentAnswerIndex = answerHistory.length - 1;
      updateAnswerNav();

      // Load user context (L4), recent Q&A (L2), and rolling summary (L3) from local memory
      const recentQA = offlineRecentQA;
      const rollingSummary = offlineRollingSummary;
      const userContext = offlineUserContext;

      // Get 60-90s sliding window of transcript
      const transcriptWindow = getTranscriptWindow(accumulatedTranscript, 250);

      // Build compact prompt
      renderAnswerToDOM(answerBlock, 'Stealth AI is thinking...', latestQuestion);
      const prompt = buildPrompt({
        latestQuestion,
        recentQA,
        rollingSummary,
        userContext,
        transcriptWindow,
      });

      // Call local Gemini API
      answer = await window.electronAPI.queryGemini(prompt);
      const latencyMs = Date.now() - startTime;
      console.log(`[Offline AI] Answered in ${latencyMs}ms`);

      // Update transcript cursor
      if (!isManual) {
        lastAnswerOffset = newOffset;
      }

      // Background updates (asynchronously, does not block answer typewriter display)
      setTimeout(async () => {
        try {
          // Update L2 (recent Q&A)
          offlineRecentQA.push({ q: latestQuestion, a: answer });
          if (offlineRecentQA.length > 3) {
            offlineRecentQA.shift();
          }

          // Update L3 (rolling summary) in background (offline only)
          if (!backendUrl || !sessionToken) {
            const summaryPrompt = buildSummaryPrompt({
              existingSummary: offlineRollingSummary,
              latestQuestion,
              latestAnswer: answer,
              transcriptWindow,
            });
            const newSummary = await window.electronAPI.queryGemini(summaryPrompt);
            offlineRollingSummary = newSummary;
            console.log('[Offline Memory L3] Rolling summary updated successfully in background');
          }
        } catch (bgErr) {
          console.error('[Offline BG Memory Update] Failed:', bgErr.message);
        }
      }, 50);
    }

    hasActiveAnswer = true;
    answerBlock.classList.remove('loading');

    // Typewriter effect
    let idx = 0;
    function typeResponse() {
      if (idx < answer.length) {
        const chunkSize = 6;
        newEntry.answer = answer.substring(0, idx + chunkSize);
        renderAnswerToDOM(answerBlock, newEntry.answer, currentQuestion);
        idx += chunkSize;
        answerBlock.scrollTop = answerBlock.scrollHeight;
        updateWindowSize();
        setTimeout(typeResponse, 10);
      } else {
        newEntry.answer = answer;
        const _ttftMs = Date.now() - _ttftStart;
        const _ttftSec = (_ttftMs / 1000).toFixed(1);
        newEntry.totalTimeSec = `${_ttftSec}s`;

        renderActiveAnswer();
      }
    }
    typeResponse();

  } catch (err) {
    answerBlock.classList.remove('loading');
    updateWindowSize();
    const msg = err.message || '';
    if (msg.includes('quota') || msg.includes('Quota') || msg.includes('limit') || msg.includes('rate')) {
      answerBlock.innerHTML = `
        <div style="color: #fca5a5; font-size: 11.5px; border: 1px solid rgba(239,68,68,0.25); background: rgba(239,68,68,0.08); padding: 10px; border-radius: 8px; line-height: 1.45;">
          <strong style="color: #ef4444; display: block; margin-bottom: 4px;">Quota Exceeded (Gemini API)</strong>
          All available API keys have hit their free-tier request limits.
          <ul style="margin-left: 14px; margin-top: 6px; display: flex; flex-direction: column; gap: 4px;">
            <li>Please wait ~30-60 seconds for the rate limits to cool down, then try again.</li>
            <li>Verify you have valid active API keys configured.</li>
          </ul>
        </div>
      `;
    } else {
      answerBlock.innerHTML = `<span style="color: var(--accent-danger);">Error: ${escapeHTML(msg)}</span>`;
    }
  } finally {
    // Only release the lock this call took (a newer call may have replaced it).
    if (answerInFlightSince === _ttftStart) {
      answerInFlightSince = 0;
      // The interviewer may have asked the next question while this answer streamed.
      scheduleAutoAnswer();
    }
  }
}

function updateAnswerNav() {
  const prevBtn = document.getElementById('prev-answer-btn');
  const nextBtn = document.getElementById('next-answer-btn');
  const label = document.getElementById('answer-nav-label');

  if (!prevBtn || !nextBtn || !label) return;

  if (answerHistory.length === 0) {
    label.textContent = 'No answers yet';
    prevBtn.style.opacity = '0.3';
    prevBtn.style.pointerEvents = 'none';
    nextBtn.style.opacity = '0.3';
    nextBtn.style.pointerEvents = 'none';
    return;
  }

  label.textContent = `Answer ${currentAnswerIndex + 1} of ${answerHistory.length}`;

  // Previous button state
  if (currentAnswerIndex > 0) {
    prevBtn.style.opacity = '1.0';
    prevBtn.style.pointerEvents = 'auto';
  } else {
    prevBtn.style.opacity = '0.3';
    prevBtn.style.pointerEvents = 'none';
  }

  // Next button state
  if (currentAnswerIndex < answerHistory.length - 1) {
    nextBtn.style.opacity = '1.0';
    nextBtn.style.pointerEvents = 'auto';
  } else {
    nextBtn.style.opacity = '0.3';
    nextBtn.style.pointerEvents = 'none';
  }
}

function renderActiveAnswer() {
  const aiLayer = document.getElementById('ai-layer');

  if (currentAnswerIndex < 0 || currentAnswerIndex >= answerHistory.length) {
    answerBlock.innerHTML = 'Click the "Answer" button to extract the latest question from the transcript and get an instant response...';
    updateAnswerNav();
    // Hide ai-layer when there are no answers
    if (aiLayer && answerHistory.length === 0) {
      aiLayer.style.display = 'none';
      hasActiveAnswer = false;
    }
    updateWindowSize();
    return;
  }

  // Show #ai-layer on first answer
  if (aiLayer && aiLayer.style.display === 'none') {
    aiLayer.style.display = 'flex';
    hasActiveAnswer = true;
  }

  const entry = answerHistory[currentAnswerIndex];
  renderAnswerToDOM(answerBlock, entry.answer, entry.question);

  if (entry.totalTimeSec) {
    const badge = document.createElement('div');
    badge.className = 'ttft-badge';
    badge.style.cssText = 'margin-top:6px;font-size:10px;color:rgba(255,255,255,0.35);text-align:right;padding-right:2px;letter-spacing:0.3px;';
    badge.textContent = `${entry.totalTimeSec}`;
    answerBlock.appendChild(badge);
  }

  updateAnswerNav();
  answerBlock.scrollTop = 0; // scroll to top when switching
  updateWindowSize();
}

// Nav buttons wiring
const prevAnswerBtn = document.getElementById('prev-answer-btn');
const nextAnswerBtn = document.getElementById('next-answer-btn');
if (prevAnswerBtn) {
  prevAnswerBtn.addEventListener('click', () => {
    if (currentAnswerIndex > 0) {
      currentAnswerIndex--;
      renderActiveAnswer();
    }
  });
}
if (nextAnswerBtn) {
  nextAnswerBtn.addEventListener('click', () => {
    if (currentAnswerIndex < answerHistory.length - 1) {
      currentAnswerIndex++;
      renderActiveAnswer();
    }
  });
}

// Answer Button: detect latest question in transcript → backend or offline
aiAnswerBtn.addEventListener('click', () => {
  // Only sync from the contenteditable DOM when NOT recording (i.e. manual paste/type mode).
  // When Deepgram is active, accumulatedTranscript is the authoritative confirmed-only source.
  // Reading textContent during live recording would mix in unconfirmed interim (gray) text.
  if (!isRecording && transcriptBlock.dataset.liveRendered !== 'true') {
    const typedText = transcriptBlock.textContent.trim();
    if (typedText && transcriptBlock.dataset.placeholder !== 'true') {
      accumulatedTranscript = typedText;
    }
  }

  const currentText = accumulatedTranscript.trim();
  if (!currentText) {
    // Stealth mode only — show inline red banner in the answer block
    showInlineError('No transcript yet — type/paste a question or start recording to capture audio.', answerBlock);
    return;
  }

  // Trigger inquiry (both backend and offline logic now handled automatically in queryAssistant)
  queryAssistant(null, false);
});

// Manual Question Submission with Live Upload / Prompting Status
const aiInputStatusEl = document.getElementById('ai-input-status');
const aiInputStatusText = document.getElementById('ai-input-status-text');

if (aiInput) {
  aiInput.addEventListener('input', () => {
    if (!aiInputStatusEl || !aiInputStatusText) return;
    const val = aiInput.value.trim();
    if (val.length > 0) {
      aiInputStatusEl.style.display = 'flex';
      aiInputStatusText.innerHTML = `<span class="typing-dot-pulse"></span> Drafting prompt question (${val.length} chars)...`;
    } else {
      aiInputStatusEl.style.display = 'none';
    }
  });
}

function handleManualAISubmit() {
  const query = aiInput ? aiInput.value.trim() : '';
  if (!query) return;
  if (aiInput) aiInput.value = '';

  if (typeof updateStealthTypingUI === 'function') {
    updateStealthTypingUI(false);
  }
  if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
    window.electronAPI.setStealthTyping(false);
  }

  if (aiInputStatusEl && aiInputStatusText) {
    aiInputStatusEl.style.display = 'flex';
    aiInputStatusText.innerHTML = `<span class="upload-spinner" style="width:9px;height:9px;"></span> Uploading prompt to AI model & generating response...`;
  }

  // Trigger query with manual context
  Promise.resolve(queryAssistant(query, true)).finally(() => {
    if (aiInputStatusEl) {
      setTimeout(() => {
        aiInputStatusEl.style.display = 'none';
      }, 1200);
    }
  });
}

if (aiSend) aiSend.addEventListener('click', handleManualAISubmit);
if (aiInput) {
  aiInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleManualAISubmit();
    }
  });

  // Activate stealth typing when clicking directly on the input field
  aiInput.addEventListener('pointerdown', (e) => {
    const bounds = typeof getInputScreenBounds === 'function' ? getInputScreenBounds() : null;
    if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
      window.electronAPI.setStealthTyping(true, bounds);
    }
    if (typeof updateStealthTypingUI === 'function') {
      updateStealthTypingUI(true);
    }
  });

  aiInput.addEventListener('click', (e) => {
    const bounds = typeof getInputScreenBounds === 'function' ? getInputScreenBounds() : null;
    if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
      window.electronAPI.setStealthTyping(true, bounds);
    }
    if (typeof updateStealthTypingUI === 'function') {
      updateStealthTypingUI(true);
    }
  });
}

recordBtn.addEventListener('click', toggleRecording);
if (micBtnAi) {
  micBtnAi.addEventListener('click', toggleMicRecording);
}

async function solveFromScreenshot() {
  if (captureBtn) {
    captureBtn.disabled = true;
    captureBtn.textContent = 'Capture...';
  }
  const _screenshotStart = Date.now();
  hasActiveAnswer = true;
  if (activeTab !== 'ai') openPanel('ai');

  // Add new entry to history for horizontal carousel
  const newEntry = { question: 'Reading question from screen...', answer: 'Taking screenshot...', totalTimeSec: '' };
  answerHistory.push(newEntry);
  currentAnswerIndex = answerHistory.length - 1;
  updateAnswerNav();
  renderActiveAnswer();

  try {
    const base64Image = await window.electronAPI.takeScreenshot();
    newEntry.answer = 'Analyzing with vision AI...';
    renderActiveAnswer();

    let answer = '';
    let detectedQuestion = '';

    if (backendUrl) {
      const preferredModel = document.getElementById('setup-model-select').value;
      const res = await window.electronAPI.solveScreenshotBackend({
        base64Image,
        sessionToken,
        model: preferredModel
      });
      if (res.error) throw new Error(res.error);
      answer = res.answer || '';
      detectedQuestion = (res.question || '').trim();
    } else {
      const prompt = `Analyze the provided screenshot of the screen. Find the question, coding problem, or conceptual statement visible on the screen.

JSON OUTPUT FORMAT:
Your ENTIRE response MUST be valid JSON with exactly two keys: "question" and "answer".
{
  "question": "<exact problem title or 1-sentence clean summary of the question in the screenshot>",
  "answer": "<complete, functional, optimal code solution or conversational explanation>"
}

Rules:
1. If the screenshot shows a coding problem or request to write code:
   - CRITICAL: You MUST write the code solution in the EXACT programming language shown or implied in the screenshot's code editor, starter code, or description (e.g., if you see Java syntax, classes, or imports, you MUST write the solution in Java. If you see C++, write it in C++. If you see JS, write it in JS). Do NOT default to Python unless the screenshot explicitly requests Python.
   - The code solution MUST NOT contain any comments (no inline comments, no block comments, no docstrings) or markdown code block formatting (like \`\`\`).
2. If the screenshot shows a conceptual, theoretical, or verbal question:
   - Do NOT output any code blocks or code syntax.
   - Provide a natural, conversational explanation in plain English paragraphs, as if speaking to an interviewer. Keep it concise.`;

      const rawAnswer = await window.electronAPI.queryGemini(prompt, base64Image);
      try {
        let clean = rawAnswer.trim();
        if (clean.startsWith('```json')) clean = clean.slice(7);
        if (clean.startsWith('```')) clean = clean.slice(3);
        if (clean.endsWith('```')) clean = clean.slice(0, -3);
        const parsed = JSON.parse(clean.trim());
        detectedQuestion = (parsed.question || '').trim();
        answer = parsed.answer || rawAnswer;
      } catch (_) {
        answer = rawAnswer;
      }
    }

    // Fallback extraction: if detectedQuestion is generic or missing, extract from answer content
    const genericQuestionList = [
      'screenshot question',
      'question from screen',
      'question from screenshot',
      'screen captured',
      'screen capture question',
      'screenshot captured',
      'reading question from screen...',
      'analyzing screen question...'
    ];
    if (!detectedQuestion || genericQuestionList.includes(detectedQuestion.toLowerCase())) {
      const qMatch = answer.match(/(?:^|\n)(?:#+|\*\*|Q:|Question:|Problem:)\s*([^\n\r]+)/i);
      if (qMatch && qMatch[1].trim()) {
        detectedQuestion = qMatch[1].trim().replace(/^[:\-\s*#]+/, '');
      } else {
        const firstLine = answer.split('\n')[0]?.trim().replace(/^[:\-\s*#]+/, '') || '';
        if (firstLine.length > 5 && firstLine.length < 120 && !firstLine.startsWith('def ') && !firstLine.startsWith('class ') && !firstLine.startsWith('import ') && !firstLine.startsWith('#include') && !firstLine.startsWith('//')) {
          detectedQuestion = firstLine;
        }
      }
    }

    newEntry.question = detectedQuestion || 'Question from Screenshot';
    newEntry.answer = answer;
    const _screenshotMs = Date.now() - _screenshotStart;
    const _screenshotSec = (_screenshotMs / 1000).toFixed(1);
    newEntry.totalTimeSec = `${_screenshotSec}s`;

    renderActiveAnswer();
  } catch (err) {
    console.error('[Solve Screen Error]', err);
    newEntry.question = 'Screenshot Capture Error';
    newEntry.answer = `// Error: ${err.message}`;
    renderActiveAnswer();
  } finally {
    if (captureBtn) {
      captureBtn.disabled = false;
      captureBtn.innerHTML = `
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path>
          <circle cx="12" cy="13" r="4"></circle>
        </svg>
        Capture
      `;
    }
  }
}

if (captureBtn) {
  captureBtn.addEventListener('click', solveFromScreenshot);
}
function cleanGeminiCodeOutput(text) {
  if (!text) return '';
  let cleaned = text.trim();
  cleaned = cleaned.replace(/^```[a-zA-Z]*\n/, '');
  cleaned = cleaned.replace(/\n```$/, '');
  cleaned = cleaned.replace(/^```/, '');
  return cleaned.trim();
}

// ── Built-in Syntax Highlighter ───────────────────────────────────────────────
// Detects language from the first fence line (```python → "python") or from code patterns.
function detectLang(rawAnswer) {
  // 1. Check for markdown code block fence anywhere in the response
  const m = rawAnswer.match(/```(\w+)/);
  if (m) return m[1].toLowerCase();

  // Clean the text for heuristic analysis
  const clean = rawAnswer.replace(/^\/\/.*$/gm, '').trim();

  // 2. Detect strongly-typed languages first
  if (/#include|std::|cout|cin|<iostream>/i.test(clean)) return 'cpp';
  if (/Console\.WriteLine|using System/i.test(clean)) return 'csharp';
  if (/System\.out\.print|public static void main|import java\./.test(clean)) return 'java';

  // Curly braces check: Python does not use braces for class/function blocks
  const hasBraces = /\{[\s\S]*\}/.test(clean);

  // 3. Detect Python (only if no braces wrapping code)
  if (/def\s+[\w_]+\(|elif\s+|lambda\s+|self\.|import\s+sys|import\s+math|import\s+os/.test(clean) && !hasBraces) {
    return 'python';
  }

  // 4. Default structural indicators
  if (/public\s+class|void|class\s+[\w_]+\s+impl/.test(clean)) return 'java';
  if (/function\s+|const\s+|let\s+|var\s+|console\.log/.test(clean)) return 'javascript';
  if (/fun\s+|val\s+|println/.test(clean)) return 'kotlin';
  if (/func\s+|package\s+|fmt\./.test(clean)) return 'go';

  // Fallbacks
  if (clean.includes('class ') && hasBraces) {
    if (/public|private|protected/.test(clean)) return 'java';
    return 'javascript';
  }
  if (clean.includes('class ') && !hasBraces) return 'python';

  return 'code';
}

function escapeHtml(s) {
  return escapeHTML(s);
}

function syntaxHighlight(code, lang) {
  // Per-language token configs
  const LANGS = {
    python: {
      keywords: /\b(False|None|True|and|as|assert|async|await|break|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return|try|while|with|yield)\b/g,
      builtins: /\b(print|len|range|enumerate|zip|map|filter|sorted|list|dict|set|tuple|str|int|float|bool|type|isinstance|hasattr|getattr|setattr|open|super|property|staticmethod|classmethod|abs|max|min|sum|any|all|input|repr|id|hash|chr|ord)\b/g,
      types: /\b(int|str|float|bool|list|dict|set|tuple|bytes|List|Dict|Set|Tuple|Optional|Union|Any|Callable|Iterable|Iterator|Generator|Type|ClassVar|Final|Literal|TypeVar|Generic|Protocol|Awaitable|Coroutine|AsyncIterator|AsyncGenerator)\b/g,
      decorator: /^[ \t]*(@\w[\w.]*)/gm,
      self: /\b(self|cls)\b/g,
    },
    java: {
      keywords: /\b(abstract|assert|break|case|catch|class|const|continue|default|do|else|enum|extends|final|finally|for|goto|if|implements|import|instanceof|interface|native|new|package|private|protected|public|return|static|strictfp|super|switch|synchronized|this|throw|throws|transient|try|var|void|volatile|while)\b/g,
      types: /\b(boolean|byte|char|double|float|int|long|short|String|Object|Integer|Double|Long|Float|Boolean|List|Map|Set|Queue|Stack|ArrayList|HashMap|HashSet|LinkedList|Optional|Stream|StringBuilder)\b/g,
    },
    cpp: {
      keywords: /\b(auto|break|case|catch|class|const|constexpr|continue|default|delete|do|else|enum|explicit|extern|false|final|for|friend|goto|if|inline|mutable|namespace|new|noexcept|nullptr|operator|override|private|protected|public|register|return|sizeof|static|static_cast|struct|switch|template|this|throw|true|try|typedef|typename|union|using|virtual|void|volatile|while)\b/g,
      types: /\b(int|char|double|float|long|short|bool|string|vector|map|unordered_map|set|unordered_set|pair|queue|stack|priority_queue|deque|list|array|tuple|optional|variant|shared_ptr|unique_ptr|weak_ptr|size_t|uint8_t|uint16_t|uint32_t|uint64_t|int64_t|int32_t)\b/g,
    },
    javascript: {
      keywords: /\b(async|await|break|case|catch|class|const|continue|debugger|default|delete|do|else|export|extends|false|finally|for|from|function|if|import|in|instanceof|let|new|null|of|return|static|super|switch|this|throw|true|try|typeof|undefined|var|void|while|with|yield)\b/g,
      builtins: /\b(console|Math|Array|Object|String|Number|Boolean|JSON|Promise|Date|RegExp|Error|Map|Set|WeakMap|WeakSet|Symbol|Proxy|Reflect|Intl|setTimeout|setInterval|clearTimeout|clearInterval|fetch|document|window|process|require|module|exports)\b/g,
    },
    go: {
      keywords: /\b(break|case|chan|const|continue|default|defer|else|fallthrough|for|func|go|goto|if|import|interface|map|package|range|return|select|struct|switch|type|var)\b/g,
      types: /\b(bool|byte|complex64|complex128|error|float32|float64|int|int8|int16|int32|int64|rune|string|uint|uint8|uint16|uint32|uint64|uintptr|any)\b/g,
      builtins: /\b(append|cap|close|complex|copy|delete|imag|len|make|new|panic|print|println|real|recover)\b/g,
    },
    kotlin: {
      keywords: /\b(abstract|actual|as|break|by|catch|class|companion|const|constructor|continue|crossinline|data|do|dynamic|else|enum|expect|external|false|final|finally|for|fun|get|if|import|in|infix|init|inline|inner|interface|internal|is|it|lateinit|noinline|null|object|open|operator|out|override|package|private|protected|public|reified|return|sealed|set|super|suspend|tailrec|this|throw|true|try|typealias|typeof|val|var|vararg|when|where|while)\b/g,
      types: /\b(Boolean|Byte|Char|Double|Float|Int|Long|Short|String|Unit|Any|Nothing|Array|List|MutableList|Map|MutableMap|Set|MutableSet|Pair|Triple|Result|Sequence|Flow|Channel|Job|Deferred|CoroutineScope|Dispatchers)\b/g,
    },
    csharp: {
      keywords: /\b(abstract|as|base|break|case|catch|checked|class|const|continue|default|delegate|do|else|enum|event|explicit|extern|false|finally|fixed|for|foreach|goto|if|implicit|in|interface|internal|is|lock|namespace|new|null|object|operator|out|override|params|private|protected|public|readonly|ref|return|sealed|sizeof|stackalloc|static|struct|switch|this|throw|true|try|typeof|unchecked|unsafe|using|virtual|void|volatile|while|async|await|dynamic|var|yield)\b/g,
      types: /\b(bool|byte|char|decimal|double|float|int|long|sbyte|short|string|uint|ulong|ushort|nint|nuint|List|Dictionary|HashSet|Queue|Stack|Array|Tuple|Task|ValueTask|IEnumerable|IQueryable|ICollection|IList|IDictionary|Nullable|Action|Func|Predicate|EventHandler)\b/g,
    },
  };

  const cfg = LANGS[lang] || LANGS['javascript'];
  const lines = code.split('\n');
  const result = [];

  for (const line of lines) {
    // Process one line at a time for safety (comments can only be line-scoped here)
    let out = '';
    let rest = line;
    let col = 0;

    // Collect tokens: [{start, end, cls}] sorted by position
    const tokens = [];

    const addToks = (re, cls) => {
      re.lastIndex = 0;
      let m2;
      while ((m2 = re.exec(rest)) !== null) {
        tokens.push({ start: m2.index, end: m2.index + m2[0].length, cls, text: m2[0] });
      }
    };

    // Line/block comments
    const commentRe = lang === 'python' ? /(#.*)$/ :
      lang === 'cpp' || lang === 'java' || lang === 'javascript' || lang === 'csharp' || lang === 'kotlin' ? /(\/\/.*)$/ :
        lang === 'go' ? /(\/\/.*)$/ : null;
    if (commentRe) {
      const cm = rest.match(commentRe);
      if (cm) tokens.push({ start: cm.index, end: cm.index + cm[0].length, cls: 'tok-comment', text: cm[0] });
    }

    // Strings — double quotes
    { const re = /"(?:[^"\\]|\\.)*"/g; addToks(re, 'tok-string'); }
    // Strings — single quotes
    { const re = /'(?:[^'\\]|\\.)*'/g; addToks(re, 'tok-string2'); }
    // Template literals (JS)
    if (lang === 'javascript') {
      const re = /`(?:[^`\\]|\\.)*`/g; addToks(re, 'tok-string2');
    }
    // Numbers
    { const re = /\b(0x[0-9a-fA-F]+|\d+\.?\d*(?:[eE][+-]?\d+)?[lLfFdD]?)\b/g; addToks(re, 'tok-number'); }
    // Decorators (Python)
    if (lang === 'python' && cfg.decorator) {
      cfg.decorator.lastIndex = 0;
      let m2;
      while ((m2 = cfg.decorator.exec(rest)) !== null) {
        tokens.push({ start: m2.index, end: m2.index + m2[1].length, cls: 'tok-decorator', text: m2[1] });
      }
    }
    // self/cls
    if (cfg.self) addToks(cfg.self, 'tok-self');
    // Builtins
    if (cfg.builtins) addToks(cfg.builtins, 'tok-builtin');
    // Types
    if (cfg.types) addToks(cfg.types, 'tok-type');
    // Keywords (after builtins/types so they take priority if overlapping)
    if (cfg.keywords) addToks(cfg.keywords, 'tok-keyword');
    // Function definitions: name(
    { const re = /\b([A-Za-z_]\w*)\s*(?=\()/g; addToks(re, 'tok-func'); }
    // Operators
    { const re = /(\+\+|--|->|=>|===|!==|==|!=|<=|>=|&&|\|\||[+\-*/%=<>!&|^~?])/g; addToks(re, 'tok-operator'); }
    // Punctuation
    { const re = /[()[\]{},.:;]/g; addToks(re, 'tok-punct'); }

    // Sort tokens by start position; later (higher-priority) wins over earlier
    tokens.sort((a, b) => a.start - b.start);

    // De-overlap: keep only non-overlapping tokens (first one wins at each char)
    const used = new Uint8Array(rest.length + 1);
    const finalToks = [];
    for (const t of tokens) {
      let blocked = false;
      for (let i = t.start; i < t.end; i++) { if (used[i]) { blocked = true; break; } }
      if (!blocked) {
        for (let i = t.start; i < t.end; i++) used[i] = 1;
        finalToks.push(t);
      }
    }
    finalToks.sort((a, b) => a.start - b.start);

    // Build HTML for the line
    let pos = 0;
    for (const t of finalToks) {
      if (t.start > pos) out += escapeHtml(rest.slice(pos, t.start));
      out += `<span class="${t.cls}">${escapeHtml(rest.slice(t.start, t.end))}</span>`;
      pos = t.end;
    }
    if (pos < rest.length) out += escapeHtml(rest.slice(pos));
    result.push(out);
  }

  return result.join('\n');
}

// Render highlighted code into #code-display
function setCodeDisplay(rawAnswer) {
  const preCel = document.getElementById('code-display');
  const codeCel = preCel ? preCel.querySelector('code') : null;
  if (!codeCel) return;

  const lang = detectLang(rawAnswer);
  const cleanCode = cleanGeminiCodeOutput(rawAnswer);
  preCel.setAttribute('data-lang', lang);
  codeCel.innerHTML = syntaxHighlight(cleanCode, lang);
  preCel.style.display = 'block';
  // Show the copy button whenever code is displayed
  if (copyCodeBtn) copyCodeBtn.style.display = 'inline-block';
}

if (codeScreenshotBtn) {
  codeScreenshotBtn.addEventListener('click', solveFromScreenshot);
}



// -------------------------------------------------------------
// 5. OFFLINE 4-LAYER MEMORY HELPER FUNCTIONS
// -------------------------------------------------------------

const QUESTION_KEYWORDS = [
  'what', 'why', 'how', 'when', 'where', 'who', 'which',
  'can you', 'could you', 'would you', 'should', 'do you',
  'explain', 'describe', 'tell me', 'is there', 'are there',
];

function splitIntoSentences(text) {
  return text
    .split(/(?<=[.?!])\s+/)
    .map((s) => s.trim())
    .filter((s) => s.length > 5);
}

const CONVERSATIONAL_FILLERS = new Set([
  'yeah', 'yes', 'yep', 'ok', 'okay', 'right', 'sure', 'got it', 'i see',
  'uh-huh', 'makes sense', 'thank you', 'thanks', 'cool', 'sounds good',
  'alright', 'all right', 'no problem', 'hello', 'hi', 'hey'
]);

function questionScore(sentence) {
  if (!sentence) return 0;
  const clean = sentence.toLowerCase().replace(/[^\w\s]/g, '').trim();
  const words = clean.split(/\s+/).filter(Boolean);
  if (CONVERSATIONAL_FILLERS.has(clean) || (words.length <= 2 && CONVERSATIONAL_FILLERS.has(words[0]))) {
    return 0; // Filter out candidate conversational acknowledgments
  }
  const lower = sentence.toLowerCase().trim();
  let score = 0;
  if (sentence.endsWith('?')) score += 2;
  if (QUESTION_KEYWORDS.some((kw) => lower.startsWith(kw) || lower.includes(` ${kw} `))) score += 1;
  return score;
}

function detectLatestQuestion(fullTranscript, lastAnsweredOffset = 0) {
  const newText = fullTranscript.slice(lastAnsweredOffset).trim();

  if (!newText || newText.length < 10) {
    return { question: null, newOffset: lastAnsweredOffset };
  }

  const sentences = splitIntoSentences(newText);

  if (sentences.length === 0) {
    return { question: null, newOffset: lastAnsweredOffset };
  }

  let bestSentence = null;
  let bestScore = 0;

  for (let i = sentences.length - 1; i >= 0; i--) {
    const score = questionScore(sentences[i]);
    if (score > bestScore) {
      bestScore = score;
      bestSentence = sentences[i];
      break;
    }
  }

  if (!bestSentence || bestScore === 0) {
    bestSentence = sentences.slice(-2).join(' ');
  }

  return {
    question: bestSentence,
    newOffset: fullTranscript.length,
  };
}

function getTranscriptWindow(fullTranscript, maxWords = 250) {
  const words = fullTranscript.trim().split(/\s+/);
  if (words.length <= maxWords) return fullTranscript;
  return words.slice(-maxWords).join(' ');
}

function formatRecentQA(recentQA = []) {
  if (!recentQA || recentQA.length === 0) return '';
  return recentQA
    .slice(-3)
    .map(({ q, a }, i) => `Q${i + 1}: ${q}\nA${i + 1}: ${a}`)
    .join('\n\n');
}

function buildPrompt({ latestQuestion, recentQA, rollingSummary, userContext, transcriptWindow, structured = true }) {
  const parts = [];

  const answerStyle = structured
    ? `
- Answer using concise bullet points.
- Every bullet MUST begin with a meaningful bold side heading (e.g. - **Heading:** Explanation in natural English).
- Use natural, first-person conversational English ("I", "my experience", "I've built").
- Start directly with the answer without greetings, fillers, or robotic preambles.
- Use 2–5 bullets for a standard interview question.
- Keep each bullet concise (2–4 sentences) and easy to speak aloud.
- Address every part of a multi-part question.
- Do not invent personal experience, achievements, or metrics.`
    : `
- Answer in one or two natural conversational paragraphs.
- Do not use bullets, numbered lists, or bold headings.
- Keep the answer concise and easy to speak aloud.`;

  parts.push(
    `You are helping a candidate prepare and respond to live interview questions. You are the candidate, not an AI.

ANSWER STYLE:
${answerStyle}

CRITICAL RULES:
- Do NOT say: "Certainly", "Great question", "Absolutely", "Of course", "Sure", "Here's the answer", "As an AI".
- Do not claim experiences or achievements not provided in context.
- Sound like a real person talking out loud in an interview, not a document being read.
- If code, SQL, or diagrams are needed, wrap them inside triple backticks with the language tag.`
  );

  if (userContext) {
    const { resume, job_description, code_context } = userContext;
    const ctxParts = [];
    if (resume) ctxParts.push(`RESUME:\n${resume.substring(0, 400)}`);
    if (job_description) ctxParts.push(`JOB DESCRIPTION:\n${job_description.substring(0, 300)}`);
    if (code_context) ctxParts.push(`CODE CONTEXT:\n${code_context.substring(0, 400)}`);
    if (ctxParts.length > 0) {
      parts.push(`\n[USER CONTEXT]\n${ctxParts.join('\n\n')}`);
    }
  }

  if (rollingSummary && rollingSummary.trim().length > 0) {
    parts.push(`\n[SESSION SUMMARY]\n${rollingSummary.substring(0, 600)}`);
  }

  const qaFormatted = formatRecentQA(recentQA);
  if (qaFormatted) {
    parts.push(`\n[RECENT Q&A]\n${qaFormatted}`);
  }

  if (transcriptWindow && transcriptWindow.trim().length > 0) {
    parts.push(`\n[RECENT AUDIO TRANSCRIPT]\n${transcriptWindow}`);
  }

  parts.push(`\n[QUESTION TO ANSWER]\n${latestQuestion}`);
  parts.push(`\nAnswer:`);

  return parts.join('\n');
}


function buildSummaryPrompt({ existingSummary, latestQuestion, latestAnswer, transcriptWindow }) {
  return `You are summarizing a live session for a real-time AI assistant.

EXISTING SUMMARY:
${existingSummary || '(none yet)'}

NEW TRANSCRIPT EXCERPT:
${transcriptWindow || ''}

LATEST Q&A:
Q: ${latestQuestion}
A: ${latestAnswer}

Task: Update the session summary in under 400 words. Keep it factual. Focus on topics discussed, technical concepts, and key decisions. Do not mention meta-details about the AI.

Updated summary:`;
}

// Helpers to parse markdown, format code, and render styled HTML inside the Electron app
function parseMarkdownToHTML(text) {
  const segments = [];
  let currentIndex = 0;
  while (currentIndex < text.length) {
    const codeBlockStart = text.indexOf('```', currentIndex);
    if (codeBlockStart === -1) {
      segments.push({ type: 'text', content: text.slice(currentIndex) });
      break;
    }
    if (codeBlockStart > currentIndex) {
      segments.push({ type: 'text', content: text.slice(currentIndex, codeBlockStart) });
    }
    const nextStart = codeBlockStart + 3;
    const codeBlockEnd = text.indexOf('```', nextStart);
    if (codeBlockEnd === -1) {
      // Unclosed code block — treat remainder as code
      const langMatch = text.slice(nextStart).match(/^([a-zA-Z0-9+#-]+)?\n/);
      const lang = langMatch ? langMatch[1] : '';
      const content = langMatch ? text.slice(nextStart + langMatch[0].length) : text.slice(nextStart);
      segments.push({ type: 'code', lang, content });
      break;
    }
    const langMatch = text.slice(nextStart, codeBlockEnd).match(/^([a-zA-Z0-9+#-]+)?\n/);
    const lang = langMatch ? langMatch[1] : '';
    const content = langMatch ? text.slice(nextStart + langMatch[0].length, codeBlockEnd) : text.slice(nextStart, codeBlockEnd);
    segments.push({ type: 'code', lang, content });
    currentIndex = codeBlockEnd + 3;
  }
  return segments;
}

function highlightCodeLine(line) {
  if (!line) return '<div style="height:14px;"></div>';
  const tokenRegex = /(\/\/.*|#.*|--.*)|("[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*')|\b(def|class|return|if|else|elif|for|while|import|from|const|let|var|function|select|where|from|join|on|group|by|order|limit|null|true|false|None|self|and|or|not|in|as|try|except|catch|finally|throw|new|public|private|protected|static|void|int|str|float|bool|list|dict|set|tuple)\b|(\b\d+\b)|\b([a-zA-Z_][a-zA-Z0-9_]*)(?=\()|(\s+)|([^\s\w]+)|([a-zA-Z_][a-zA-Z0-9_]*)/g;

  let match;
  let html = '';
  tokenRegex.lastIndex = 0;
  while ((match = tokenRegex.exec(line)) !== null) {
    const [
      _,
      comment,
      stringToken,
      keyword,
      numberToken,
      funcName,
      spaces,
      operator,
      identifier
    ] = match;

    if (comment) {
      html += `<span style="color: #64748b; font-style: italic;">${escapeHTML(comment)}</span>`;
    } else if (stringToken) {
      html += `<span style="color: #34d399; font-weight: 500;">${escapeHTML(stringToken)}</span>`;
    } else if (keyword) {
      html += `<span style="color: #2dd4bf; font-weight: bold;">${escapeHTML(keyword)}</span>`;
    } else if (numberToken) {
      html += `<span style="color: #fbbf24;">${escapeHTML(numberToken)}</span>`;
    } else if (funcName) {
      html += `<span style="color: #38bdf8; font-weight: 600;">${escapeHTML(funcName)}</span>`;
    } else if (spaces) {
      html += spaces;
    } else if (operator) {
      html += `<span style="color: #f472b6;">${escapeHTML(operator)}</span>`;
    } else if (identifier) {
      if (['self', 'None', 'true', 'false', 'null'].includes(identifier)) {
        html += `<span style="color: #818cf8; font-weight: 600;">${escapeHTML(identifier)}</span>`;
      } else {
        html += escapeHTML(identifier);
      }
    }
  }
  return html || escapeHTML(line);
}

// Safe in text and in quoted attributes. Anything from the backend, a transcript or a model goes through this
// before it joins an HTML string.
function escapeHTML(str) {
  return String(str == null ? '' : str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function formatMathAndMarkdown(str) {
  if (!str) return '';
  let s = String(str);

  // 1. Process display math blocks: \[ ... \] or $$ ... $$
  s = s.replace(/(?:\\\[|\$\$)([\s\S]*?)(?:\\\]|\$\$)/g, (match, formula) => {
    let cleanFormula = formatMathExpression(formula.trim());
    return `<div class="math-display-block" style="margin: 8px 0; padding: 8px 14px; background: rgba(20, 184, 166, 0.08); border: 1px solid rgba(45, 212, 191, 0.25); border-radius: 7px; text-align: center; color: #5eead4; font-family: 'Cambria Math', 'KaTeX_Math', 'Times New Roman', serif; font-size: 1.08em; letter-spacing: 0.5px; box-shadow: inset 0 1px 3px rgba(0,0,0,0.2);">${cleanFormula}</div>`;
  });

  // 2. Process inline math: \( ... \) or $ ... $
  s = s.replace(/(?:\\\(|\$)([\s\S]*?)(?:\\\)|\$)/g, (match, formula) => {
    let cleanFormula = formatMathExpression(formula.trim());
    return `<span class="math-inline" style="display:inline-block; padding: 1px 4px; color: #5eead4; font-family: 'Cambria Math', 'KaTeX_Math', 'Times New Roman', serif; font-size: 1.03em;">${cleanFormula}</span>`;
  });

  // 3. Fallback for any standalone LaTeX math commands not enclosed in brackets
  s = formatMathExpression(s);

  // 4. Markdown bold: **text**
  s = s.replace(/\*\*([^*]+)\*\*/g, '<strong style="color:#5eead4;font-weight:700;letter-spacing:0.01em;">$1</strong>');

  return s;
}

function formatMathExpression(expr) {
  if (!expr) return '';
  let e = expr;

  // Fractions: \frac{num}{den} -> visual styled fraction
  e = e.replace(/\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}/g, (m, num, den) => {
    return `<span style="display:inline-flex;flex-direction:column;vertical-align:middle;text-align:center;line-height:1.1;padding:0 3px;font-family:serif;margin:0 2px;"><span style="border-bottom:1px solid #5eead4;padding:0 3px 1px 3px;color:#ffffff;font-size:0.95em;">${num.trim()}</span><span style="padding:1px 3px 0 3px;color:#5eead4;font-size:0.95em;">${den.trim()}</span></span>`;
  });

  // Second pass for nested fractions
  e = e.replace(/\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}/g, (m, num, den) => {
    return `<span style="display:inline-flex;flex-direction:column;vertical-align:middle;text-align:center;line-height:1.1;padding:0 3px;font-family:serif;margin:0 2px;"><span style="border-bottom:1px solid #5eead4;padding:0 3px 1px 3px;color:#ffffff;font-size:0.95em;">${num.trim()}</span><span style="padding:1px 3px 0 3px;color:#5eead4;font-size:0.95em;">${den.trim()}</span></span>`;
  });

  // Common math symbols
  const replacements = [
    [/\\mu/g, 'μ'],
    [/\\sigma/g, 'σ'],
    [/\\alpha/g, 'α'],
    [/\\beta/g, 'β'],
    [/\\theta/g, 'θ'],
    [/\\lambda/g, 'λ'],
    [/\\pi/g, 'π'],
    [/\\approx/g, '≈'],
    [/\\le(?!a)\b|\\leq/g, '≤'],
    [/\\ge(?!a)\b|\\geq/g, '≥'],
    [/\\neq|\\ne\b/g, '≠'],
    [/\\times/g, '×'],
    [/\\cdot/g, '·'],
    [/\\pm/g, '±'],
    [/\\infty/g, '∞'],
    [/\\sum/g, '∑'],
    [/\\int/g, '∫'],
    [/\\in(?![a-zA-Z])/g, '∈'],
    [/\\subset/g, '⊂'],
    [/\\cup/g, '∪'],
    [/\\cap/g, '∩'],
    [/\\forall/g, '∀'],
    [/\\exists/g, '∃'],
    [/\\to\b|\\rightarrow/g, '→'],
    [/\\leftarrow/g, '←'],
    [/\\implies|\\Rightarrow/g, '⇒'],
    [/\\sqrt\{([^}]+)\}/g, '√($1)'],
    [/\\text\{([^}]+)\}/g, '$1'],
    [/\\left\(/g, '('],
    [/\\right\)/g, ')'],
    [/\\left\[/g, '['],
    [/\\right\]/g, ']'],
    [/\\\[/g, ''],
    [/\\\]/g, ''],
    [/\\\(/g, ''],
    [/\\\)/g, '']
  ];

  for (const [regex, rep] of replacements) {
    e = e.replace(regex, rep);
  }

  return e;
}

function renderAnswerToDOM(container, text, questionText = '') {
  container.innerHTML = '';

  if (questionText) {
    const qDiv = document.createElement('div');
    qDiv.style.marginBottom = '12px';
    qDiv.style.padding = '8px 12px';
    qDiv.style.background = 'rgba(0,0,0,0.2)';
    qDiv.style.borderRadius = '6px';
    qDiv.style.borderLeft = '3px solid #2dd4bf';
    qDiv.style.display = 'flex';
    qDiv.style.alignItems = 'flex-start';
    qDiv.style.gap = '6px';

    const qBadge = document.createElement('span');
    qBadge.textContent = 'Q:';
    qBadge.style.color = '#2dd4bf';
    qBadge.style.fontWeight = '800';
    qBadge.style.fontSize = '1em';
    qBadge.style.flexShrink = '0';

    const qText = document.createElement('span');
    qText.textContent = questionText;
    qText.style.color = 'rgba(255, 255, 255, 0.7)';
    qText.style.fontSize = '1em';
    qText.style.fontStyle = 'italic';
    qText.style.lineHeight = '1.4';

    qDiv.appendChild(qBadge);
    qDiv.appendChild(qText);
    container.appendChild(qDiv);
  }

  const segments = parseMarkdownToHTML(text);

  segments.forEach(segment => {
    if (segment.type === 'code') {
      const codeWrapper = document.createElement('div');
      codeWrapper.style.margin = '10px 0';
      codeWrapper.style.borderRadius = '8px';
      codeWrapper.style.border = '1px solid rgba(20, 184, 166, 0.3)';
      codeWrapper.style.background = '#05060f';
      codeWrapper.style.fontFamily = 'monospace';
      codeWrapper.style.fontSize = '0.9em';
      codeWrapper.style.overflow = 'hidden';

      const header = document.createElement('div');
      header.style.display = 'flex';
      header.style.justifyContent = 'space-between';
      header.style.alignItems = 'center';
      header.style.background = 'rgba(13, 148, 136, 0.1)';
      header.style.padding = '4px 12px';
      header.style.borderBottom = '1px solid rgba(20, 184, 166, 0.2)';

      const langLabel = document.createElement('span');
      langLabel.textContent = (segment.lang || 'code').toUpperCase();
      langLabel.style.color = '#5eead4';
      langLabel.style.fontSize = '0.75em';
      langLabel.style.fontWeight = 'bold';
      langLabel.style.letterSpacing = '0.5px';

      const copyBtn = document.createElement('button');
      copyBtn.textContent = 'Copy';
      copyBtn.style.background = 'rgba(13, 148, 136, 0.2)';
      copyBtn.style.border = '1px solid rgba(20, 184, 166, 0.2)';
      copyBtn.style.color = '#5eead4';
      copyBtn.style.fontSize = '0.75em';
      copyBtn.style.padding = '2px 8px';
      copyBtn.style.borderRadius = '4px';
      copyBtn.style.cursor = 'pointer';
      copyBtn.onclick = () => {
        navigator.clipboard.writeText(segment.content.trim());
        copyBtn.textContent = 'Copied!';
        setTimeout(() => copyBtn.textContent = 'Copy', 1500);
      };

      header.appendChild(langLabel);
      header.appendChild(copyBtn);
      codeWrapper.appendChild(header);

      const pre = document.createElement('pre');
      pre.style.margin = '0';
      pre.style.padding = '8px 12px';
      pre.style.overflowX = 'auto';
      pre.style.whiteSpace = 'pre-wrap';
      pre.style.color = '#cbd5e1';

      const lines = segment.content.split('\n');
      const highlightedLines = lines.map(line => highlightCodeLine(line));
      pre.innerHTML = highlightedLines.join('\n');

      codeWrapper.appendChild(pre);
      container.appendChild(codeWrapper);
    } else {
      const textDiv = document.createElement('div');
      textDiv.style.lineHeight = '1.7';
      textDiv.style.color = '#e2e8f0';
      textDiv.style.fontSize = '1em';

      // Split into lines and render bullet lines specially
      const lines = segment.content.split('\n');
      lines.forEach(line => {
        const trimmed = line.trim();
        const headingMatch = trimmed.match(/^#{1,4}\s+(.+)$/);
        if (headingMatch) {
          // Markdown subheading ("### Memory") — answers group bullets under short headings
          const heading = document.createElement('div');
          heading.textContent = headingMatch[1].replace(/\*\*/g, '');
          heading.style.color = '#5eead4';
          heading.style.fontWeight = '700';
          heading.style.fontSize = '1em';
          heading.style.margin = '10px 0 4px';
          textDiv.appendChild(heading);
        } else if (trimmed.startsWith('- ') || trimmed.startsWith('• ') || trimmed.startsWith('* ')) {
          // Bullet line — render as a styled bullet row
          const bulletRow = document.createElement('div');
          bulletRow.style.display = 'flex';
          bulletRow.style.alignItems = 'flex-start';
          bulletRow.style.gap = '8px';
          bulletRow.style.marginBottom = '8px';
          bulletRow.style.paddingLeft = '4px';

          const dot = document.createElement('span');
          dot.textContent = '•';
          dot.style.color = '#2dd4bf';
          dot.style.fontWeight = 'bold';
          dot.style.fontSize = '1.1em';
          dot.style.flexShrink = '0';
          dot.style.lineHeight = '1.6';

          const bulletContent = document.createElement('span');
          bulletContent.style.flex = '1';
          bulletContent.style.lineHeight = '1.6';

          // Strip leading dash/bullet/asterisk char
          let content = trimmed.replace(/^[-•*]\s+/, '');
          bulletContent.innerHTML = formatMathAndMarkdown(escapeHTML(content));

          bulletRow.appendChild(dot);
          bulletRow.appendChild(bulletContent);
          textDiv.appendChild(bulletRow);
        } else if (trimmed === '') {
          // Empty line — small spacer
          const spacer = document.createElement('div');
          spacer.style.height = '4px';
          textDiv.appendChild(spacer);
        } else {
          // Regular non-bullet line
          const lineDiv = document.createElement('div');
          lineDiv.style.marginBottom = '4px';
          lineDiv.style.lineHeight = '1.6';
          lineDiv.innerHTML = formatMathAndMarkdown(escapeHTML(trimmed));
          textDiv.appendChild(lineDiv);
        }
      });

      container.appendChild(textDiv);
    }
  });
}

const settingsBtn = document.getElementById('settings-btn');
const userEmailDisplay = document.getElementById('user-email-display');
const mainAnswerBlock = document.getElementById('answer-block');
const mainTranscriptBlock = document.getElementById('transcript-block');
const zoomSlider = document.getElementById('zoom-slider');
const zoomDisplay = document.getElementById('zoom-display');

// Load settings from localStorage
async function loadAllSettings() {
  const savedEmail = safeGetItem('stealth_user_email');
  const savedUserId = safeGetItem('stealth_user_id');
  if (savedUserId) {
    USER_ID = normalizeUserId(savedUserId);
  }
  if (savedEmail) {
    if (userEmailDisplay) {
      userEmailDisplay.textContent = savedEmail;
    }
    await syncUserEmail(savedEmail); // Dynamically sync user ID
  } else {
    if (userEmailDisplay) {
      userEmailDisplay.textContent = 'premium@stealth.ai';
    }
  }

  const savedOpacity = safeGetItem('stealth_opacity');
  if (savedOpacity !== null) {
    userOpacity = Math.max(0.20, Math.min(2.0, parseFloat(savedOpacity)));
    if (opacitySlider) opacitySlider.value = userOpacity;
    if (opacityDisplay) opacityDisplay.textContent = Math.round(userOpacity * 100) + '%';
    // Apply opacity only when in an active stealth session — not on the setup screen
    if (document.body.classList.contains('stealth-active')) {
      const appCont = document.querySelector('.app-container');
      if (appCont) appCont.style.opacity = Math.min(1.0, userOpacity);
    } else {
      // Always keep setup view at full opacity
      const appCont = document.querySelector('.app-container');
      if (appCont) appCont.style.opacity = '1';
    }
  } else {
    userOpacity = 1.0;
    if (opacityDisplay && opacitySlider) {
      opacitySlider.value = 1.0;
      opacityDisplay.textContent = '100%';
    }
  }

  const savedFontSize = safeGetItem('stealth_font_size');
  if (savedFontSize !== null) {
    if (fontSizeInput) fontSizeInput.value = savedFontSize;
    const val = savedFontSize + 'px';
    if (mainAnswerBlock) mainAnswerBlock.style.fontSize = val;
    if (mainTranscriptBlock) mainTranscriptBlock.style.fontSize = val;
  }

  const savedZoom = safeGetItem('stealth_zoom');
  if (savedZoom !== null) {
    const val = parseFloat(savedZoom);
    if (zoomSlider) zoomSlider.value = savedZoom;
    if (zoomDisplay) zoomDisplay.textContent = Math.round(val * 100) + '%';
    document.body.style.zoom = '1.0';
  }

  if (window.electronAPI && window.electronAPI.setZoomFactor) {
    window.electronAPI.setZoomFactor(1.0);
  }

  // Restore saved panel width, height, and window X/Y position
  const savedPanelWidth = safeGetItem('stealth_panelWidth');
  if (savedPanelWidth) {
    document.documentElement.style.setProperty('--panel-width', parseFloat(savedPanelWidth) + 'px');
  }
  const savedPanelHeight = safeGetItem('stealth_panelHeight');
  if (savedPanelHeight) {
    currentHeight = parseFloat(savedPanelHeight);
  }

  if (window.electronAPI && window.electronAPI.getSavedBounds) {
    try {
      const bounds = await window.electronAPI.getSavedBounds();
      if (bounds) {
        if (bounds.panelWidth) {
          document.documentElement.style.setProperty('--panel-width', bounds.panelWidth + 'px');
        }
        if (bounds.height) {
          currentHeight = bounds.height;
        }
        if (bounds.width) {
          currentWidth = bounds.width;
        }
      }
    } catch (e) { }
  }
}

// ── Web Authentication Sync DOM & Handlers ──────────────────────────
const setupSyncView = document.getElementById('setup-sync-view');
const setupStepsWrapper = document.getElementById('setup-steps-wrapper');
const manualSyncBtn = document.getElementById('manual-sync-btn');

async function verifySessionOnStartup() {
  const email = safeGetItem('stealth_user_email');
  const token = safeGetItem('stealth_login_token');

  if (!email || !token) {
    // Not logged in -> Show sync page and trigger browser sync
    showSyncPage();
    return;
  }

  try {
    const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
    const res = await fetch(`${base}/api/v1/auth/check-session`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: USER_ID, login_token: token })
    });

    if (res.ok) {
      const data = await res.json();
      if (data.valid) {
        showSetupWizard();
      } else if (data.reason === 'idle_timeout') {
        // The backend's 30-minute inactivity limit expired while the app was closed.
        signOutForInactivity({ notifyServer: false });
      } else {
        console.log('[Stealth Sync] Session invalid on backend. Logging out.');
        logoutLocalUser();
      }
    } else {
      console.warn('[Stealth Sync] Backend check failed, offline fallback enabled.');
      showSetupWizard();
    }
  } catch (err) {
    console.error('[Stealth Sync] Failed to verify session with backend:', err);
    showSetupWizard(); // Offline fallback
  }
}

// opts.autoSync === false: show the sign-in page without opening the browser (after an inactivity
// sign-out the user is away, so popping a browser window open would be unexpected).
function showSyncPage(opts) {
  if (setupSyncView) setupSyncView.style.display = 'flex';
  if (setupStepsWrapper) setupStepsWrapper.style.display = 'none';
  if (!(opts && opts.autoSync === false)) triggerBrowserSync();
}

function showSetupWizard() {
  if (setupSyncView) setupSyncView.style.display = 'none';
  if (setupStepsWrapper) setupStepsWrapper.style.display = 'flex';
}

let backendSyncInterval = null;

function applySyncedCredentials(data) {
  if (backendSyncInterval) {
    clearInterval(backendSyncInterval);
    backendSyncInterval = null;
  }
  if (!data || !data.email) return;

  console.log('[Stealth Sync] Applying credentials:', data.email);
  safeSetItem('stealth_user_email', data.email);
  if (data.token) safeSetItem('stealth_login_token', data.token);
  loadAccountDefaultModel();
  if (data.user_id) {
    USER_ID = data.user_id;
    safeSetItem('stealth_user_id', data.user_id);
  }
  if (data.subscription || data.tokens || data.isPro !== undefined || data.is_pro !== undefined) {
    syncedDesktopAccount = {
      userId: data.user_id || data.email,
      isPro: data.isPro ?? data.is_pro ?? (data.subscription?.isActive && data.subscription?.planType !== 'free'),
      tokens: data.tokens || { balance: Number(data.tokens_balance) || 0 },
      subscription: data.subscription || { isActive: Boolean(data.is_pro ?? data.isPro) }
    };
  }
  if (userEmailDisplay) {
    userEmailDisplay.textContent = data.email;
  }
  syncUserEmail(data.email);
  showSetupWizard();
  if (typeof updateWizardView === 'function') updateWizardView();
}

function startBackendSyncPolling(syncCode) {
  if (backendSyncInterval) clearInterval(backendSyncInterval);
  const startTime = Date.now();
  console.log('[Stealth Sync] Started backend polling for sync code:', syncCode);

  backendSyncInterval = setInterval(async () => {
    // Timeout polling after 10 minutes
    if (Date.now() - startTime > 600000) {
      clearInterval(backendSyncInterval);
      backendSyncInterval = null;
      return;
    }

    try {
      const base = (window.electronAPI && window.electronAPI.getBackendUrl && (await window.electronAPI.getBackendUrl())) || 'https://round-mate-ai.onrender.com';
      const res = await fetch(`${base}/api/v1/auth/sync-session?code=${encodeURIComponent(syncCode)}`, {
        method: 'GET',
        headers: { 'Accept': 'application/json' }
      });
      if (res.ok) {
        const data = await res.json();
        if (data && data.success && data.email && data.token) {
          console.log('[Stealth Sync] Successfully received credentials via backend relay:', data.email);
          applySyncedCredentials(data);
        }
      }
    } catch (err) {
      // Backend may be sleeping; keep polling
    }
  }, 2000);
}

// loginHint (optional): an email the user typed, so Google opens with that account already picked.
async function triggerBrowserSync(loginHint) {
  try {
    // This code collects the signed-in session from the backend, so it must be unguessable (128 random bits).
    const syncCode = 'sync_' + Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
    const hint = typeof loginHint === 'string' && loginHint.includes('@') ? loginHint.trim() : '';
    const syncUrl = `https://www.roundmateai.com/sync?port=48999&code=${syncCode}` +
      (hint ? `&login_hint=${encodeURIComponent(hint)}` : '');
    startBackendSyncPolling(syncCode);

    if (window.electronAPI && window.electronAPI.openExternalUrl) {
      window.electronAPI.openExternalUrl(syncUrl);
    } else {
      window.open(syncUrl, '_blank');
    }
  } catch (err) {
    console.error('[Stealth Sync] Failed to launch external browser sync page:', err);
    try {
      window.open('https://www.roundmateai.com/sync?port=48999', '_blank');
    } catch (_) {}
  }
}

function logoutLocalUser() {
  safeSetItem('stealth_user_email', '');
  safeSetItem('stealth_login_token', '');
  if (userEmailDisplay) userEmailDisplay.textContent = 'Not Synced';
  showSyncPage();
}

// Call settings initialization and startup verification
async function initApp() {
  await loadAllSettings();
  await verifySessionOnStartup();
}
initDesktopModelPicker();
initApp();

// Run periodic session check every 30 seconds to detect concurrent logins/logouts
setInterval(async () => {
  const email = safeGetItem('stealth_user_email');
  const token = safeGetItem('stealth_login_token');

  if (email && token) {
    try {
      const base = (await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com';
      const res = await fetch(`${base}/api/v1/auth/check-session`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user_id: USER_ID, login_token: token })
      });
      if (res.ok) {
        const data = await res.json();
        if (!data.valid && data.reason === 'idle_timeout') {
          console.log('[Stealth Sync] Session timed out on the backend after inactivity. Logging out.');
          signOutForInactivity({ notifyServer: false });
        } else if (!data.valid) {
          console.log('[Stealth Sync] Session invalidated by another login. Logging out.');
          logoutLocalUser();
        }
      }
    } catch (err) {
      console.warn('[Stealth Sync] Periodic session check connection error:', err.message);
    }
  }
}, 30000);

// Listen for credentials sent from system browser via Electron local HTTP server or deep links
if (window.electronAPI && window.electronAPI.onSyncCredentials) {
  window.electronAPI.onSyncCredentials((data) => {
    console.log('[Stealth Sync] Credentials received from browser / deep link:', data);
    applySyncedCredentials(data);
  });
}

// Listen for forced logout signals from web app via port 48999
if (window.electronAPI && window.electronAPI.onForceLogout) {
  window.electronAPI.onForceLogout(() => {
    console.log('[Stealth Sync] Forced logout signal received from web app. Logging out desktop.');
    logoutLocalUser();
  });
}

if (manualSyncBtn) {
  manualSyncBtn.addEventListener('click', () => triggerBrowserSync());
}

const directEmailInput = document.getElementById('direct-email-input');
const directEmailBtn = document.getElementById('direct-email-btn');
const syncStatusMsg = document.getElementById('sync-status-msg');

// "Link With Email" signs in with Google for the typed email: the app only unlocks with a session token
// the backend issued after Google confirmed the account (it arrives through the same relay as
// "Sign In with Browser"). An email alone never unlocks the app.
function handleDirectEmailLogin() {
  if (!directEmailInput) return;
  const email = (directEmailInput.value || '').trim();
  if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    if (syncStatusMsg) {
      syncStatusMsg.style.color = '#ef4444';
      syncStatusMsg.textContent = 'Please enter a valid email address.';
    }
    return;
  }

  if (syncStatusMsg) {
    syncStatusMsg.style.color = 'var(--text-muted)';
    syncStatusMsg.textContent = 'Continue with Google in your browser to unlock the app.';
  }
  triggerBrowserSync(email);
}

if (directEmailBtn) {
  directEmailBtn.addEventListener('click', handleDirectEmailLogin);
}
if (directEmailInput) {
  directEmailInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') handleDirectEmailLogin();
  });
}

const setupSettingsBtn = document.getElementById('setup-settings-btn');

function toggleSettingsPopup() {
  console.log('[Stealth Debug] toggleSettingsPopup called');
  const popup = document.getElementById('settings-popup');
  if (popup) {
    const isShowing = popup.style.display === 'flex';
    popup.style.display = isShowing ? 'none' : 'flex';
    console.log('[Stealth Debug] settings-popup display toggled to:', popup.style.display);
  } else {
    console.log('[Stealth Debug] settings-popup element not found');
  }
  updateWindowSize();
}

if (settingsBtn) {
  settingsBtn.addEventListener('click', toggleSettingsPopup);
}

if (setupSettingsBtn) {
  setupSettingsBtn.addEventListener('click', toggleSettingsPopup);
}

if (settingsCloseBtn) {
  settingsCloseBtn.addEventListener('click', () => {
    const popup = document.getElementById('settings-popup');
    if (popup) {
      popup.style.display = 'none';
    }
    updateWindowSize();
  });
}

function logoutLocalUser(opts) {
  console.log('[Stealth Logout] Logging out account...');
  try {
    localStorage.removeItem('stealth_user_email');
    localStorage.removeItem('stealth_user_id');
    localStorage.removeItem('stealth_login_token');
    localStorage.removeItem('stealth_session_token');
  } catch (e) { }
  USER_ID = '856fdc6d-19b9-547e-be7b-0df7fa5b505b';
  if (userEmailDisplay) {
    userEmailDisplay.textContent = 'Not Synced';
  }
  sessionToken = null;
  if (isRecording) {
    stopRecording();
  }
  showSyncPage(opts);
}

if (settingsLogoutBtn) {
  settingsLogoutBtn.addEventListener('click', () => {
    const popup = document.getElementById('settings-popup');
    if (popup) popup.style.display = 'none';
    updateWindowSize();

    const sessionActive = document.body.classList.contains('stealth-active');
    if (sessionActive) {
      // During a live session → behave exactly like End Session button
      if (stopSessionBtn) stopSessionBtn.click();
    } else {
      // Outside a session → normal logout
      logoutLocalUser();
    }
  });
}

if (settingsDashboardBtn) {
  settingsDashboardBtn.addEventListener('click', async () => {
    const webUrl = 'https://www.roundmateai.com/';
    if (window.electronAPI && window.electronAPI.openExternalUrl) {
      window.electronAPI.openExternalUrl(webUrl);
    } else {
      window.open(webUrl, '_blank');
    }
  });
}

// ── Inactivity sign-out (30 minutes; logic in idle-timeout.js) ─────────────────────────
// Input in this window or anywhere on the machine resets the timer; a running live session counts as
// activity, so it never signs the user out mid-interview. A warning with "Stay signed in" shows 2 minutes
// before; the sign-out clears the tokens (here and on the server) and returns to the sign-in page.
let idleTracker = null;
let idleWarningEl = null;
let idleWarningTextEl = null;
let lastIdleState = { systemIdleSeconds: null, liveSocketOpen: false };

function isSignedInLocally() {
  return Boolean(safeGetItem('stealth_user_email') && safeGetItem('stealth_login_token'));
}

function isLiveSessionRunning() {
  return document.body.classList.contains('stealth-active')
    || (typeof isRecording !== 'undefined' && isRecording)
    || Boolean(lastIdleState.liveSocketOpen);
}

function formatIdleCountdown(ms) {
  const s = Math.max(0, Math.ceil(ms / 1000));
  const m = Math.floor(s / 60);
  return m > 0 ? `${m}:${String(s % 60).padStart(2, '0')}` : `${s}s`;
}

function hideIdleWarning() {
  if (idleWarningEl) idleWarningEl.style.display = 'none';
}

function showIdleWarning(msLeft) {
  if (!idleWarningEl) {
    idleWarningEl = document.createElement('div');
    idleWarningEl.id = 'idle-warning-overlay';
    idleWarningEl.setAttribute('role', 'alertdialog');
    idleWarningEl.setAttribute('aria-labelledby', 'idle-warning-title');
    idleWarningEl.style.cssText = 'position:fixed;inset:0;z-index:2147483646;display:flex;align-items:center;justify-content:center;background:rgba(15,23,42,0.6);padding:12px;';
    const card = document.createElement('div');
    card.style.cssText = 'max-width:300px;width:100%;background:#fff;color:#0f172a;border-radius:14px;padding:16px;box-shadow:0 10px 30px rgba(0,0,0,0.3);font-family:inherit;text-align:center;';
    const title = document.createElement('div');
    title.id = 'idle-warning-title';
    title.textContent = 'Still there?';
    title.style.cssText = 'font-weight:700;font-size:14px;margin-bottom:6px;';
    idleWarningTextEl = document.createElement('div');
    idleWarningTextEl.style.cssText = 'font-size:12px;color:#475569;margin-bottom:12px;line-height:1.4;';
    const stay = document.createElement('button');
    stay.type = 'button';
    stay.textContent = 'Stay signed in';
    stay.style.cssText = 'width:100%;padding:8px;border:none;border-radius:10px;background:#0d9488;color:#fff;font-weight:600;font-size:12px;cursor:pointer;margin-bottom:6px;';
    stay.addEventListener('click', () => { if (idleTracker) idleTracker.recordActivity(); hideIdleWarning(); });
    const leave = document.createElement('button');
    leave.type = 'button';
    leave.textContent = 'Sign out';
    leave.style.cssText = 'width:100%;padding:7px;border:1px solid #e2e8f0;border-radius:10px;background:#fff;color:#334155;font-weight:600;font-size:12px;cursor:pointer;';
    leave.addEventListener('click', () => {
      hideIdleWarning();
      if (idleTracker) { idleTracker.broadcastSignout('manual'); idleTracker.stop(); idleTracker = null; }
      signOutDesktopSession({ reason: 'manual' });
    });
    card.append(title, idleWarningTextEl, stay, leave);
    idleWarningEl.appendChild(card);
    document.body.appendChild(idleWarningEl);
  }
  idleWarningTextEl.textContent = `You've been inactive for almost 30 minutes. For your security, you'll be signed out in ${formatIdleCountdown(msLeft)}.`;
  idleWarningEl.style.display = 'flex';
}

// Ends the session on the server (proving the token; identity comes from it, not the body) and locally.
async function signOutDesktopSession({ reason, notifyServer = true }) {
  const token = safeGetItem('stealth_login_token');
  if (notifyServer && token) {
    try {
      const base = (window.electronAPI && window.electronAPI.getBackendUrl && (await window.electronAPI.getBackendUrl())) || 'https://round-mate-ai.onrender.com';
      await fetch(`${base}/api/v1/auth/logout`, {
        method: 'POST',
        headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ user_id: USER_ID, login_token: token }),
      });
    } catch (_) { /* offline: the server's own idle limit ends it */ }
  }
  hideIdleWarning();
  if (reason === 'idle') {
    logoutLocalUser({ autoSync: false });
    if (syncStatusMsg) {
      syncStatusMsg.style.color = '#b45309';
      syncStatusMsg.textContent = window.RoundMateIdle
        ? window.RoundMateIdle.IDLE_SIGNOUT_MESSAGE
        : 'You were signed out after 30 minutes of inactivity.';
    }
  } else {
    logoutLocalUser();
  }
}

function signOutForInactivity(opts) {
  if (idleTracker) { idleTracker.stop(); idleTracker = null; }
  signOutDesktopSession({ reason: 'idle', notifyServer: !(opts && opts.notifyServer === false) });
}

function startIdleTracker() {
  const Idle = window.RoundMateIdle;
  if (!Idle) return null;
  let channel = null;
  try { if (typeof BroadcastChannel !== 'undefined') channel = new BroadcastChannel(Idle.CHANNEL_NAME); } catch (_) { channel = null; }
  return Idle.createIdleTracker({
    storage: window.localStorage,
    channel,
    isPaused: isLiveSessionRunning,
    onWarningChange: (msLeft) => { if (msLeft === null) hideIdleWarning(); else showIdleWarning(msLeft); },
    onSignout: (reason, fromOtherWindow) => {
      if (idleTracker) { idleTracker.stop(); idleTracker = null; }
      signOutDesktopSession({ reason, notifyServer: !fromOtherWindow });
    },
    // Keeps the backend's idle limit on the session token in step (at most once a minute).
    onHeartbeat: () => {
      (async () => {
        const base = (window.electronAPI && window.electronAPI.getBackendUrl && (await window.electronAPI.getBackendUrl())) || 'https://round-mate-ai.onrender.com';
        await fetch(`${base}/api/v1/auth/activity`, { method: 'POST', headers: getAuthHeaders() });
      })().catch(() => { /* offline: next one */ });
    },
  });
}

(function initIdleSignout() {
  if (!window.RoundMateIdle) return;
  const onActivity = () => { if (idleTracker) idleTracker.recordActivity(); };
  window.RoundMateIdle.ACTIVITY_EVENTS.forEach((evt) => window.addEventListener(evt, onActivity, { passive: true, capture: true }));
  window.addEventListener('storage', (e) => { if (idleTracker) idleTracker.handleStorageEvent(e.key, e.newValue); });

  setInterval(() => {
    if (!isSignedInLocally()) {
      if (idleTracker) { idleTracker.stop(); idleTracker = null; }
      hideIdleWarning();
      return;
    }
    if (!idleTracker) idleTracker = startIdleTracker(); // signing in starts a fresh 30 minutes
    if (idleTracker) idleTracker.tick();
  }, 1000);

  // System-wide input and the live socket state come from the main process (powerMonitor).
  const pollIdleState = async () => {
    if (!window.electronAPI || !window.electronAPI.getIdleState || !isSignedInLocally()) return;
    try {
      const st = await window.electronAPI.getIdleState();
      lastIdleState = st || lastIdleState;
      if (idleTracker && st && typeof st.systemIdleSeconds === 'number') {
        idleTracker.noteActivityAt(Date.now() - st.systemIdleSeconds * 1000);
      }
    } catch (_) { /* main process busy: try again */ }
  };
  setInterval(pollIdleState, 15000);
})();

window._opacityPreviewTimeout = null;
window._isPreviewingOpacity = false;

function applyOpacity(val) {
  userOpacity = Math.max(0.20, Math.min(1.0, parseFloat(val) || 1.0));
  if (opacitySlider) opacitySlider.value = userOpacity;
  safeSetItem('stealth_opacity', userOpacity.toString());
  if (opacityDisplay) opacityDisplay.textContent = Math.round(userOpacity * 100) + '%';

  const appCont = document.querySelector('.app-container');
  if (appCont) {
    appCont.style.opacity = userOpacity;
  }
}

if (opacityMinus) {
  opacityMinus.addEventListener('click', () => {
    const curr = parseFloat(opacitySlider?.value || '1.0');
    applyOpacity((curr - 0.05).toFixed(2));
  });
}
if (opacityPlus) {
  opacityPlus.addEventListener('click', () => {
    const curr = parseFloat(opacitySlider?.value || '1.0');
    applyOpacity((curr + 0.05).toFixed(2));
  });
}

if (opacitySlider) {
  opacitySlider.addEventListener('pointerdown', () => {
    isDraggingSlider = true;
    const appCont = document.querySelector('.app-container');
    if (appCont) appCont.style.opacity = Math.min(1.0, userOpacity);
  });
  opacitySlider.addEventListener('input', (e) => {
    applyOpacity(e.target.value);
  });
}

function applyFontSize(val) {
  val = Math.max(8, Math.min(36, parseFloat(val) || 12.5));
  if (fontSizeInput) fontSizeInput.value = val;
  safeSetItem('stealth_font_size', val.toString());
  const valPx = val + 'px';
  const answerBlock = document.getElementById('answer-block');
  const transcriptBlock = document.getElementById('transcript-block');
  if (answerBlock) answerBlock.style.fontSize = valPx;
  if (transcriptBlock) transcriptBlock.style.fontSize = valPx;
}

if (fontSizeMinus) {
  fontSizeMinus.addEventListener('click', () => {
    const curr = parseFloat(fontSizeInput?.value || '12.5');
    applyFontSize(curr - 0.5);
  });
}
if (fontSizePlus) {
  fontSizePlus.addEventListener('click', () => {
    const curr = parseFloat(fontSizeInput?.value || '12.5');
    applyFontSize(curr + 0.5);
  });
}

if (fontSizeInput) {
  fontSizeInput.addEventListener('pointerdown', () => {
    isDraggingSlider = true;
    const appCont = document.querySelector('.app-container');
    if (appCont) appCont.style.opacity = userOpacity;
  });
  fontSizeInput.addEventListener('input', (e) => {
    applyFontSize(e.target.value);
  });
}

const shrinkBtn = document.getElementById('shrink-btn');
const diamondBtn = document.getElementById('diamond-btn');
const appContainer = document.querySelector('.app-container');

async function toggleShrunk(forceShrink = null) {
  window.isCustomResized = false;
  if (forceShrink !== null) {
    if (isShrunk === forceShrink) return;
    isShrunk = forceShrink;
  } else {
    isShrunk = !isShrunk;
  }

  if (isShrunk) {
    // Add instant-hide class to kill all CSS transitions/animations immediately
    appContainer.classList.add('instant-hide');
    appContainer.style.visibility = 'hidden';
    appContainer.style.pointerEvents = 'none';
    appContainer.style.opacity = '0';
    if (diamondBtn) {
      diamondBtn.style.display = 'flex';
      diamondBtn.style.position = 'fixed';
      diamondBtn.style.top = '4px';
      diamondBtn.style.left = '4px';
    }
    pendingProgrammaticResizes++;
    window.electronAPI.resizeWindow(48, 48, toolbarPosition, false);
    updateClickThrough(); // always interactive in diamond mode
  } else {
    isDraggingWindow = false; // Reset drag flag immediately on expand
    justExpanded = true;
    clearTimeout(justExpandedTimeout);
    justExpandedTimeout = setTimeout(() => {
      justExpanded = false;
      updateClickThrough(); // re-evaluate once guard expires
    }, 300);

    if (diamondBtn) {
      diamondBtn.style.display = 'none';
    }
    // Restore appContainer visibility
    appContainer.style.transition = ''; // restore CSS transition for smooth expand
    appContainer.classList.remove('instant-hide');
    appContainer.style.visibility = '';
    appContainer.style.pointerEvents = '';
    appContainer.style.opacity = '';
    appContainer.style.display = 'flex';

    if (setupView && setupView.style.display !== 'none') {
      pendingProgrammaticResizes++;
      window.electronAPI.resizeWindow(600, 580, 'top', false);
    } else {
      updateWindowSize();
    }

    // Smoothly fade in content once the OS has completed window bounds expansion
    setTimeout(() => {
      if (document.body.classList.contains('stealth-active')) {
        appContainer.style.opacity = userOpacity;
        document.body.classList.add('hover-active');
      } else {
        appContainer.style.opacity = userOpacity;
      }
      updateClickThrough();
    }, 100);
  }
}

const setupShrinkBtn = document.getElementById('setup-shrink-btn');
if (setupShrinkBtn) {
  setupShrinkBtn.addEventListener('click', () => {
    toggleShrunk(true);
  });
}

if (shrinkBtn) {
  shrinkBtn.addEventListener('click', () => {
    toggleShrunk(true);
  });
}

if (diamondBtn) {
  let _diamondDragging = false;
  let _diamondStartX = 0;
  let _diamondStartY = 0;
  let _diamondInitialWinX = 0;
  let _diamondInitialWinY = 0;
  const DRAG_THRESHOLD = 4; // px — below this = click, above = drag

  diamondBtn.addEventListener('pointerdown', (e) => {
    _diamondDragging = false;
    _diamondStartX = e.screenX;
    _diamondStartY = e.screenY;
    _diamondInitialWinX = window.screenX;
    _diamondInitialWinY = window.screenY;
    diamondBtn.setPointerCapture(e.pointerId);
    e.preventDefault();
  });

  diamondBtn.addEventListener('pointermove', (e) => {
    if (!diamondBtn.hasPointerCapture(e.pointerId)) return;
    const totalMoved = Math.abs(e.screenX - _diamondStartX) + Math.abs(e.screenY - _diamondStartY);
    if (totalMoved > DRAG_THRESHOLD) {
      _diamondDragging = true;
      diamondBtn.style.cursor = 'grabbing';
    }
    if (_diamondDragging) {
      const dx = e.screenX - _diamondStartX;
      const dy = e.screenY - _diamondStartY;
      const targetX = _diamondInitialWinX + dx;
      const targetY = _diamondInitialWinY + dy;
      window.electronAPI.moveWindowAbsolute(targetX, targetY);
    }
    e.preventDefault();
  });

  diamondBtn.addEventListener('pointerup', (e) => {
    diamondBtn.style.cursor = 'pointer';
    if (diamondBtn.hasPointerCapture(e.pointerId)) {
      diamondBtn.releasePointerCapture(e.pointerId);
    }
    if (!_diamondDragging) {
      // It was a tap/click — expand the window
      toggleShrunk(false);
    }
    _diamondDragging = false;
    e.preventDefault();
  });
}

// ── Quick Controls ────────────────────────────────────────────────────────



const clearAnswerBtn = document.getElementById('clear-answer-btn');
if (clearAnswerBtn) {
  clearAnswerBtn.addEventListener('click', () => {
    answerHistory = [];
    currentAnswerIndex = -1;
    renderActiveAnswer();
  });
}

// Remove titles to prevent OS tooltips in stealth mode
function toggleStealthTooltips(stealthActive) {
  const interactiveElements = document.querySelectorAll('.interactive, button, a, [title]');
  interactiveElements.forEach(el => {
    if (stealthActive) {
      const title = el.getAttribute('title');
      if (title) {
        el.setAttribute('data-title', title);
        el.removeAttribute('title');
      }
    } else {
      const dataTitle = el.getAttribute('data-title');
      if (dataTitle) {
        el.setAttribute('title', dataTitle);
        el.removeAttribute('data-title');
      }
    }
  });
}

// Key listener to temporarily toggle/disable stealth hover-hide behavior
window.addEventListener('keydown', (e) => {
  // Intercept Chromium native zoom and map to custom stealth_font_size
  if (e.ctrlKey) {
    if (e.key === '-' || e.key === '_') {
      e.preventDefault();
      if (window.electronAPI && window.electronAPI.setZoomFactor) window.electronAPI.setZoomFactor(1.0);
      document.body.style.zoom = '1.0'; // reset any remaining zoom
      let currentFont = parseFloat(safeGetItem('stealth_font_size') || '12.5');
      applyFontSize(currentFont - 1.0);
      if (typeof updateWindowSize === 'function') updateWindowSize();
      return;
    } else if (e.key === '=' || e.key === '+') {
      e.preventDefault();
      if (window.electronAPI && window.electronAPI.setZoomFactor) window.electronAPI.setZoomFactor(1.0);
      document.body.style.zoom = '1.0';
      let currentFont = parseFloat(safeGetItem('stealth_font_size') || '12.5');
      applyFontSize(currentFont + 1.0);
      if (typeof updateWindowSize === 'function') updateWindowSize();
      return;
    } else if (e.key === '0') {
      e.preventDefault();
      if (window.electronAPI && window.electronAPI.setZoomFactor) window.electronAPI.setZoomFactor(1.0);
      document.body.style.zoom = '1.0';
      applyFontSize(12.5); // Default font size
      if (typeof updateWindowSize === 'function') updateWindowSize();
      return;
    }
  }

  // Load and process dynamic shortcuts
  const checkShortcut = (action, e) => {
    const config = window.appShortcuts && window.appShortcuts[action];
    if (!config) return false;
    const keyMatch = e.key.toLowerCase() === config.key.toLowerCase() || e.code === config.key || (config.key === 'Space' && e.code === 'Space');
    return keyMatch && (!!config.ctrl === e.ctrlKey) && (!!config.shift === e.shiftKey) && (!!config.alt === e.altKey);
  };

  // Capture Shortcut
  if (checkShortcut('capture', e)) {
    const captureBtn = document.getElementById('capture-btn');
    if (captureBtn) captureBtn.click();
    e.preventDefault();
  }

  // Scroll Answer block
  if (checkShortcut('scrollUp', e)) {
    const answerBlock = document.getElementById('answer-block');
    if (answerBlock) {
      answerBlock.scrollTop -= 80;
      e.preventDefault();
    }
  }

  if (checkShortcut('scrollDown', e)) {
    const answerBlock = document.getElementById('answer-block');
    if (answerBlock) {
      answerBlock.scrollTop += 80;
      e.preventDefault();
    }
  }

  // Answer Shortcut
  if (checkShortcut('answer', e)) {
    const aiSendBtn = document.getElementById('ai-send');
    const aiAnswerBtn = document.getElementById('ai-answer-btn');
    const aiInput = document.getElementById('ai-input');
    if (aiInput && document.activeElement === aiInput && aiInput.value.trim() !== '') {
      if (aiSendBtn) aiSendBtn.click();
    } else {
      if (aiAnswerBtn) aiAnswerBtn.click();
    }
    e.preventDefault();
  }

  // Focus / Trigger Manual Question Input Shortcut (e.g. Ctrl+M or Ctrl+\)
  if (checkShortcut('askQuestion', e)) {
    e.preventDefault();
    if (typeof openPanel === 'function') openPanel('ai');
    const bounds = typeof getInputScreenBounds === 'function' ? getInputScreenBounds() : null;
    if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
      window.electronAPI.setStealthTyping(true, bounds);
    }
    if (typeof updateStealthTypingUI === 'function') {
      updateStealthTypingUI(true);
    }
  }

  // Prev Answer Shortcut
  if (checkShortcut('prevAnswer', e)) {
    const prevBtn = document.getElementById('prev-answer-btn');
    if (prevBtn) prevBtn.click();
    e.preventDefault();
  }

  // Next Answer Shortcut
  if (checkShortcut('nextAnswer', e)) {
    const nextBtn = document.getElementById('next-answer-btn');
    if (nextBtn) nextBtn.click();
    e.preventDefault();
  }

  // Toggle stealth hover check with F8 or Ctrl+Shift+M
  if (e.key === 'F8' || (e.ctrlKey && e.shiftKey && e.key.toUpperCase() === 'M')) {
    const isSessionActive = document.body.classList.contains('stealth-active');

    if (isSessionActive || !isStealthHoverEnabled) {
      isStealthHoverEnabled = !isStealthHoverEnabled;
      console.log('[Stealth Hover Toggle] isStealthHoverEnabled =', isStealthHoverEnabled);

      if (isStealthHoverEnabled) {
        document.body.classList.add('stealth-active');
        // Let normal mouse move handle ignore events
      } else {
        document.body.classList.remove('stealth-active');
        window.electronAPI.setIgnoreMouseEvents(false);
        document.querySelector('.app-container').style.opacity = userOpacity;
      }
    }
  }
});

// Dynamic Focus Lock: Ensure inputs/modals are fully focusable and editable, while non-input toolbar clicks remain stealthy
function isTargetEditableOrInModal(target) {
  if (!target || !(target instanceof Element)) return false;

  // Check if setup wizard is currently active/visible
  const setupViewElem = document.getElementById('setup-view');
  if (setupViewElem && setupViewElem.style.display !== 'none') return true;

  // Check if target is an editable form element
  const tag = target.tagName;
  const isInput = tag === 'INPUT' ||
    tag === 'TEXTAREA' ||
    tag === 'SELECT' ||
    target.isContentEditable ||
    target.getAttribute('contenteditable') === 'true';

  if (isInput) return true;

  // Check if target is inside an input, setup view, or interactive modal
  const editableClosest = target.closest('input, textarea, select, [contenteditable], #setup-view, .setup-modal, .modal-content, #settings-popup, #shortcuts-subpopup, .shortcut-recorder, .settings-popup, .autocomplete-dropdown, [data-focusable="true"]');
  if (editableClosest) return true;

  return false;
}

document.addEventListener('mousedown', (e) => {
  // If user clicks anywhere outside the manual prompt input, deactivate stealth typing
  const aiInputEl = document.getElementById('ai-input');
  if (isStealthTyping && e.target !== aiInputEl && !e.target.closest('#ai-layer-extended, #ai-input-status')) {
    if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
      window.electronAPI.setStealthTyping(false);
    }
    if (typeof updateStealthTypingUI === 'function') {
      updateStealthTypingUI(false);
    }
  }

  // Dismiss settings popup & shortcuts subpopup on outside click
  const settingsPopupEl = document.getElementById('settings-popup');
  const shortcutsSubpopupEl = document.getElementById('shortcuts-subpopup');
  const positionBtnEl = document.getElementById('position-btn');

  if (settingsPopupEl && settingsPopupEl.style.display !== 'none') {
    const isInsideSettings = settingsPopupEl.contains(e.target) || e.target === settingsPopupEl;
    const isInsidePositionBtn = positionBtnEl && (positionBtnEl.contains(e.target) || e.target === positionBtnEl);
    if (!isInsideSettings && !isInsidePositionBtn) {
      settingsPopupEl.style.display = 'none';
    }
  }

  if (shortcutsSubpopupEl && shortcutsSubpopupEl.style.display !== 'none') {
    const isInsideShortcuts = shortcutsSubpopupEl.contains(e.target) || e.target === shortcutsSubpopupEl;
    const isInsidePositionBtn = positionBtnEl && (positionBtnEl.contains(e.target) || e.target === positionBtnEl);
    if (!isInsideShortcuts && !isInsidePositionBtn) {
      shortcutsSubpopupEl.style.display = 'none';
    }
  }
}, true);

document.addEventListener('focusin', (e) => {
  // Skip sliders — they don't need keyboard routing
  const isSlider = e.target && e.target.tagName === 'INPUT' && e.target.type === 'range';
  if (!isSlider && isTargetEditableOrInModal(e.target)) {
    if (typeof _focusOutTimer !== 'undefined' && _focusOutTimer) {
      clearTimeout(_focusOutTimer);
      _focusOutTimer = null;
    }
    // Activate stealth typing if focusing manual prompt input
    const aiInputEl = document.getElementById('ai-input');
    if (e.target === aiInputEl) {
      const bounds = typeof getInputScreenBounds === 'function' ? getInputScreenBounds() : null;
      if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
        window.electronAPI.setStealthTyping(true, bounds);
      }
      if (typeof updateStealthTypingUI === 'function') {
        updateStealthTypingUI(true);
      }
    }
    // Use focusWebContents — routes keys to renderer WITHOUT native window activation
    if (window.electronAPI && typeof window.electronAPI.focusWebContents === 'function') {
      window.electronAPI.focusWebContents();
    }
  }
}, true);

// Capture override: Ctrl + click on main action buttons (excluding settings/shortcut recorders)
document.addEventListener('click', (e) => {
  if (e.ctrlKey && e.target.closest('button')) {
    const isSettingsOrRecorder = e.target.closest('#settings-popup, #shortcuts-subpopup, .shortcut-recorder, .setup-modal, #setup-view');
    if (isSettingsOrRecorder) return; // Do NOT hijack clicks inside settings or shortcut recorders!

    const captureBtn = document.getElementById('capture-btn');
    if (captureBtn && e.target.closest('button') !== captureBtn) {
      captureBtn.click();
      e.preventDefault();
      e.stopPropagation();
    }
  }
}, true);


// ── Shortcut Management Logic ───────────────────────────────────────────────
window.appShortcuts = {
  capture: { ctrl: true, shift: false, alt: false, key: 'Space' },
  answer: { ctrl: true, shift: false, alt: false, key: 'Enter' },
  askQuestion: { ctrl: true, shift: false, alt: false, key: 'm' },
  scrollUp: { ctrl: true, shift: false, alt: false, key: 'ArrowUp' },
  scrollDown: { ctrl: true, shift: false, alt: false, key: 'ArrowDown' },
  prevAnswer: { ctrl: true, shift: false, alt: false, key: 'ArrowLeft' },
  nextAnswer: { ctrl: true, shift: false, alt: false, key: 'ArrowRight' }
};

function formatShortcut(config) {
  let parts = [];
  if (config.ctrl) parts.push('Ctrl');
  if (config.shift) parts.push('Shift');
  if (config.alt) parts.push('Alt');
  let keyName = config.key === ' ' ? 'Space' : config.key;
  if (keyName === 'ArrowUp') keyName = '↑';
  if (keyName === 'ArrowDown') keyName = '↓';
  if (keyName === 'ArrowLeft') keyName = '←';
  if (keyName === 'ArrowRight') keyName = '→';
  keyName = keyName.charAt(0).toUpperCase() + keyName.slice(1);
  parts.push(keyName);
  return parts.join('+');
}

function updateShortcutUI() {
  // Update Badges
  const captureBadge = document.getElementById('badge-capture');
  const answerBadge = document.getElementById('badge-answer');
  const askBadge = document.getElementById('badge-ask');
  const askInputBadge = document.getElementById('badge-ask-input');
  const scrollBadge = document.getElementById('badge-scroll');
  const prevBadge = document.getElementById('badge-prev-answer');
  const nextBadge = document.getElementById('badge-next-answer');

  if (captureBadge) captureBadge.textContent = formatShortcut(window.appShortcuts.capture);
  if (answerBadge) answerBadge.textContent = formatShortcut(window.appShortcuts.answer);
  if (askBadge) askBadge.textContent = formatShortcut(window.appShortcuts.answer);
  if (askInputBadge) askInputBadge.textContent = formatShortcut(window.appShortcuts.askQuestion || { ctrl: true, shift: false, alt: false, key: 'm' });
  if (scrollBadge) scrollBadge.textContent = `${formatShortcut(window.appShortcuts.scrollUp)} / ${formatShortcut(window.appShortcuts.scrollDown)}`;
  if (prevBadge) prevBadge.textContent = formatShortcut(window.appShortcuts.prevAnswer || { ctrl: true, shift: false, alt: false, key: 'ArrowLeft' });
  if (nextBadge) nextBadge.textContent = formatShortcut(window.appShortcuts.nextAnswer || { ctrl: true, shift: false, alt: false, key: 'ArrowRight' });

  // Update Recorders in Settings Sub-popup
  const recCapture = document.getElementById('set-shortcut-capture');
  const recAnswer = document.getElementById('set-shortcut-answer');
  const recAskQuestion = document.getElementById('set-shortcut-askQuestion');
  const recScrollUp = document.getElementById('set-shortcut-scrollUp');
  const recScrollDown = document.getElementById('set-shortcut-scrollDown');
  const recPrevAnswer = document.getElementById('set-shortcut-prevAnswer');
  const recNextAnswer = document.getElementById('set-shortcut-nextAnswer');

  if (recCapture && !recCapture.classList.contains('recording')) recCapture.textContent = formatShortcut(window.appShortcuts.capture);
  if (recAnswer && !recAnswer.classList.contains('recording')) recAnswer.textContent = formatShortcut(window.appShortcuts.answer);
  if (recAskQuestion && !recAskQuestion.classList.contains('recording')) recAskQuestion.textContent = formatShortcut(window.appShortcuts.askQuestion || { ctrl: true, shift: false, alt: false, key: 'm' });
  if (recScrollUp && !recScrollUp.classList.contains('recording')) recScrollUp.textContent = formatShortcut(window.appShortcuts.scrollUp);
  if (recScrollDown && !recScrollDown.classList.contains('recording')) recScrollDown.textContent = formatShortcut(window.appShortcuts.scrollDown);
  if (recPrevAnswer && !recPrevAnswer.classList.contains('recording')) recPrevAnswer.textContent = formatShortcut(window.appShortcuts.prevAnswer || { ctrl: true, shift: false, alt: false, key: 'ArrowLeft' });
  if (recNextAnswer && !recNextAnswer.classList.contains('recording')) recNextAnswer.textContent = formatShortcut(window.appShortcuts.nextAnswer || { ctrl: true, shift: false, alt: false, key: 'ArrowRight' });

  // Sync registered global shortcuts to Electron OS level
  if (window.electronAPI && typeof window.electronAPI.registerGlobalShortcuts === 'function') {
    window.electronAPI.registerGlobalShortcuts(window.appShortcuts);
  }
}

function loadShortcuts() {
  const saved = safeGetItem('stealth_shortcuts');
  if (saved) {
    try {
      window.appShortcuts = { ...window.appShortcuts, ...JSON.parse(saved) };
    } catch (e) { console.error('Failed to parse shortcuts', e); }
  }
  updateShortcutUI();
}

// Bind Recorder logic
function setupRecorder(btnId, actionKey) {
  const btn = document.getElementById(btnId);
  if (!btn) return;

  btn.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();

    // Reset any other recorder currently recording
    document.querySelectorAll('.shortcut-recorder.recording').forEach(otherBtn => {
      if (otherBtn !== btn) {
        otherBtn.classList.remove('recording');
      }
    });

    btn.classList.add('recording');
    btn.textContent = 'Press Hotkey...';

    let cancelTimeout = null;
    let cancelHandler = null;

    const cleanup = () => {
      btn.classList.remove('recording');
      window.removeEventListener('keydown', handler, true);
      if (cancelHandler) {
        window.removeEventListener('mousedown', cancelHandler, true);
      }
      if (cancelTimeout) clearTimeout(cancelTimeout);
      updateShortcutUI();
    };

    const handler = (evt) => {
      evt.preventDefault();
      evt.stopPropagation();

      // Ignore bare modifiers
      if (['Control', 'Shift', 'Alt', 'Meta'].includes(evt.key)) return;

      let keyToSave = evt.key === ' ' ? 'Space' : evt.key;

      window.appShortcuts[actionKey] = {
        ctrl: evt.ctrlKey,
        shift: evt.shiftKey,
        alt: evt.altKey,
        key: keyToSave
      };

      safeSetItem('stealth_shortcuts', JSON.stringify(window.appShortcuts));
      cleanup();
    };

    cancelHandler = (evt) => {
      if (evt.target === btn || btn.contains(evt.target)) return;
      cleanup();
    };

    window.addEventListener('keydown', handler, true);

    // Cancel on click away outside recorder button
    cancelTimeout = setTimeout(() => {
      if (btn.classList.contains('recording')) {
        window.addEventListener('mousedown', cancelHandler, true);
      }
    }, 100);
  });
}

// ── Settings Popup Feature Handlers ──────────────────────────────────────────

// Shortcuts Sub-Popup Navigation
const settingsPopupEl = document.getElementById('settings-popup');

if (openShortcutsBtn && settingsPopupEl && shortcutsSubpopup) {
  openShortcutsBtn.addEventListener('click', () => {
    settingsPopupEl.style.display = 'none';
    shortcutsSubpopup.style.display = 'flex';
  });
}
if (shortcutsBackBtn && settingsPopupEl && shortcutsSubpopup) {
  shortcutsBackBtn.addEventListener('click', () => {
    shortcutsSubpopup.style.display = 'none';
    settingsPopupEl.style.display = 'flex';
  });
}
if (settingsCloseBtn) {
  settingsCloseBtn.addEventListener('click', () => {
    if (settingsPopupEl) settingsPopupEl.style.display = 'none';
    if (shortcutsSubpopup) shortcutsSubpopup.style.display = 'none';
  });
}

// Dashboard Button
if (settingsDashboardBtn) {
  settingsDashboardBtn.addEventListener('click', async () => {
    const webUrl = 'https://www.roundmateai.com/';
    if (window.electronAPI && window.electronAPI.openExternalUrl) {
      window.electronAPI.openExternalUrl(webUrl);
    } else {
      window.open(webUrl, '_blank');
    }
  });
}

// Logout Button
if (settingsLogoutBtn) {
  settingsLogoutBtn.addEventListener('click', () => {
    if (settingsPopupEl) settingsPopupEl.style.display = 'none';
    endLiveSession();
  });
}

// Interview Intelligence Privacy Consent & Deletion Controls
const settingsPrivacyOptin = document.getElementById('settings-privacy-optin');
const settingsPrivacyDeleteBtn = document.getElementById('settings-privacy-delete-btn');
const settingsPrivacyStatus = document.getElementById('settings-privacy-status');

async function _getPrivacyApiContext() {
  const base = (window.electronAPI && window.electronAPI.getBackendUrl)
    ? ((await window.electronAPI.getBackendUrl()) || 'https://round-mate-ai.onrender.com')
    : 'https://round-mate-ai.onrender.com';
  const token = (typeof AUTH_TOKEN !== 'undefined' && AUTH_TOKEN) ? AUTH_TOKEN : (localStorage.getItem('roundmate_token') || '');
  return { base: base.replace(/\/$/, ''), token };
}

function _setPrivacyStatus(msg, color = '#94a3b8') {
  if (!settingsPrivacyStatus) return;
  settingsPrivacyStatus.textContent = msg;
  settingsPrivacyStatus.style.color = color;
  settingsPrivacyStatus.style.display = msg ? 'block' : 'none';
}

if (settingsPrivacyOptin) {
  settingsPrivacyOptin.checked = localStorage.getItem('roundmate_privacy_optin') === 'true';
  settingsPrivacyOptin.addEventListener('change', async () => {
    const optIn = !!settingsPrivacyOptin.checked;
    localStorage.setItem('roundmate_privacy_optin', String(optIn));
    try {
      const { base, token } = await _getPrivacyApiContext();
      if (!token) {
        _setPrivacyStatus(optIn ? 'Saved locally (opt-in)' : 'Saved locally (private)');
        return;
      }
      const res = await fetch(`${base}/api/v1/privacy/consent`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
        body: JSON.stringify({ opt_in_consent: optIn, withdrawn: !optIn }),
      });
      _setPrivacyStatus(res.ok ? (optIn ? 'Opt-in saved' : 'Set to private') : 'Sync failed', res.ok ? '#86efac' : '#fca5a5');
    } catch {
      _setPrivacyStatus('Saved locally');
    }
  });
}

if (settingsPrivacyDeleteBtn) {
  settingsPrivacyDeleteBtn.addEventListener('click', async () => {
    if (settingsPrivacyOptin) settingsPrivacyOptin.checked = false;
    localStorage.setItem('roundmate_privacy_optin', 'false');
    _setPrivacyStatus('Scheduling deletion...', '#cbd5e1');
    try {
      const { base, token } = await _getPrivacyApiContext();
      if (!token) {
        _setPrivacyStatus('Sign in to delete cloud data', '#fca5a5');
        return;
      }
      const res = await fetch(`${base}/api/v1/privacy/delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
        body: JSON.stringify({}),
      });
      _setPrivacyStatus(res.ok ? 'Derived data deletion scheduled' : 'Deletion request failed', res.ok ? '#86efac' : '#fca5a5');
    } catch {
      _setPrivacyStatus('Network error scheduling deletion', '#fca5a5');
    }
  });
}

// Sync privacy consent from backend across devices when available
async function syncPrivacyConsentFromBackend() {
  try {
    const { base, token } = await _getPrivacyApiContext();
    if (!token) return;
    const res = await fetch(`${base}/api/v1/privacy/consent`, {
      headers: { 'Authorization': `Bearer ${token}` }
    });
    if (!res.ok) return;
    const data = await res.json();
    const optIn = Boolean(data.opt_in_consent) && !data.withdrawn;
    localStorage.setItem('roundmate_privacy_optin', String(optIn));
    if (settingsPrivacyOptin) settingsPrivacyOptin.checked = optIn;
  } catch { /* offline fallback uses localStorage */ }
}
setTimeout(syncPrivacyConsentFromBackend, 1500);

// LLD v1.3 Session Lifecycle Transitions (pause / resume / end) with 409 Conflict handling
async function transitionBackendSession(sessionId, action) {
  if (!sessionId || !['pause', 'resume', 'end'].includes(action)) return null;
  try {
    const { base, token } = await _getPrivacyApiContext();
    const res = await fetch(`${base}/api/v1/sessions/${encodeURIComponent(sessionId)}/${action}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {})
      }
    });
    if (res.status === 409) {
      console.warn(`[SessionLifecycle] Invalid transition '${action}' for session ${sessionId}`);
      return { conflict: true };
    }
    return res.ok ? await res.json() : null;
  } catch (err) {
    console.warn(`[SessionLifecycle] Transition '${action}' failed:`, err.message);
    return null;
  }
}

// Initialize on boot
setTimeout(() => {
  loadShortcuts();
  setupRecorder('set-shortcut-capture', 'capture');
  setupRecorder('set-shortcut-answer', 'answer');
  setupRecorder('set-shortcut-askQuestion', 'askQuestion');
  setupRecorder('set-shortcut-scrollUp', 'scrollUp');
  setupRecorder('set-shortcut-scrollDown', 'scrollDown');
  setupRecorder('set-shortcut-prevAnswer', 'prevAnswer');
  setupRecorder('set-shortcut-nextAnswer', 'nextAnswer');

  const aiInput = document.getElementById('ai-input');
  if (aiInput) {
    aiInput.addEventListener('keydown', (evt) => {
      if (evt.key === 'Enter' && !evt.shiftKey) {
        evt.preventDefault();
        const aiSendBtn = document.getElementById('ai-send');
        if (aiSendBtn) aiSendBtn.click();
        if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
          window.electronAPI.setStealthTyping(false);
        }
        updateStealthTypingUI(false);
        aiInput.blur();
      } else if (evt.key === 'Escape') {
        evt.preventDefault();
        if (window.electronAPI && typeof window.electronAPI.setStealthTyping === 'function') {
          window.electronAPI.setStealthTyping(false);
        }
        updateStealthTypingUI(false);
        aiInput.blur();
      }
    });

    aiInput.addEventListener('blur', () => {
      if (toolbarView && toolbarView.style.display !== 'none') {
        if (window.electronAPI && typeof window.electronAPI.setFocusable === 'function') {
          window.electronAPI.setFocusable(false);
        }
      }
    });
  }

  const savedFontSize = safeGetItem('stealth_font_size');
  if (savedFontSize) applyFontSize(savedFontSize);

  const savedOpacity = safeGetItem('stealth_opacity');
  if (savedOpacity) applyOpacity(savedOpacity);
}, 500);

// ── Global Stealth Typing Manager (Zero Focus Loss) ──────────────────────────
let isStealthTyping = false;

function getInputScreenBounds() {
  const aiInput = document.getElementById('ai-input');
  if (!aiInput) return null;
  const rect = aiInput.getBoundingClientRect();
  return {
    minX: rect.left + (window.screenX || 0),
    minY: rect.top + (window.screenY || 0),
    maxX: rect.right + (window.screenX || 0),
    maxY: rect.bottom + (window.screenY || 0)
  };
}

function updateStealthTypingUI(active) {
  isStealthTyping = Boolean(active);
  const aiInput = document.getElementById('ai-input');
  const aiInputStatusEl = document.getElementById('ai-input-status');
  const aiInputStatusText = document.getElementById('ai-input-status-text');

  if (active) {
    if (typeof openPanel === 'function') openPanel('ai');
    if (aiInput) {
      aiInput.classList.add('stealth-typing-active');
      const len = aiInput.value.length;
      aiInput.setSelectionRange(len, len);
    }
    if (aiInputStatusEl && aiInputStatusText) {
      aiInputStatusEl.style.display = 'flex';
      const count = aiInput ? aiInput.value.length : 0;
      aiInputStatusText.innerHTML = `<span class="typing-dot-pulse"></span> <strong>Stealth Typing Active</strong> • Type & press Enter to ask (click away to exit)${count > 0 ? ` (${count} chars)` : ''}`;
    }
  } else {
    if (aiInput) {
      aiInput.classList.remove('stealth-typing-active');
    }
    if (aiInputStatusEl && aiInputStatusText) {
      const val = aiInput ? aiInput.value.trim() : '';
      if (val.length > 0) {
        aiInputStatusEl.style.display = 'flex';
        aiInputStatusText.innerHTML = `<span class="typing-dot-pulse"></span> Drafting prompt question (${val.length} chars)...`;
      } else {
        aiInputStatusEl.style.display = 'none';
      }
    }
  }
}

if (window.electronAPI && typeof window.electronAPI.onStealthTypingState === 'function') {
  window.electronAPI.onStealthTypingState((state) => {
    updateStealthTypingUI(state && state.active);
  });
}

if (window.electronAPI && typeof window.electronAPI.onStealthKeyInput === 'function') {
  window.electronAPI.onStealthKeyInput(async (data) => {
    if (!data) return;
    const aiInput = document.getElementById('ai-input');
    if (!aiInput) return;

    if (data.action === 'char') {
      const char = data.char || '';
      const start = (typeof aiInput.selectionStart === 'number') ? aiInput.selectionStart : aiInput.value.length;
      const end = (typeof aiInput.selectionEnd === 'number') ? aiInput.selectionEnd : aiInput.value.length;
      const val = aiInput.value;
      aiInput.value = val.substring(0, start) + char + val.substring(end);
      const newPos = start + char.length;
      aiInput.setSelectionRange(newPos, newPos);
      aiInput.dispatchEvent(new Event('input', { bubbles: true }));
      updateStealthTypingUI(true);
    } else if (data.action === 'backspace') {
      const start = (typeof aiInput.selectionStart === 'number') ? aiInput.selectionStart : 0;
      const end = (typeof aiInput.selectionEnd === 'number') ? aiInput.selectionEnd : 0;
      const val = aiInput.value;
      if (start !== end) {
        aiInput.value = val.substring(0, start) + val.substring(end);
        aiInput.setSelectionRange(start, start);
      } else if (start > 0) {
        if (data.ctrl) {
          const left = val.substring(0, start);
          const right = val.substring(start);
          const match = left.match(/(?:\s*\S+|\s+)$/);
          const deleteLen = match ? match[0].length : 1;
          const newPos = Math.max(0, start - deleteLen);
          aiInput.value = val.substring(0, newPos) + right;
          aiInput.setSelectionRange(newPos, newPos);
        } else {
          aiInput.value = val.substring(0, start - 1) + val.substring(start);
          aiInput.setSelectionRange(start - 1, start - 1);
        }
      }
      aiInput.dispatchEvent(new Event('input', { bubbles: true }));
      updateStealthTypingUI(true);
    } else if (data.action === 'delete') {
      const start = (typeof aiInput.selectionStart === 'number') ? aiInput.selectionStart : 0;
      const end = (typeof aiInput.selectionEnd === 'number') ? aiInput.selectionEnd : 0;
      const val = aiInput.value;
      if (start !== end) {
        aiInput.value = val.substring(0, start) + val.substring(end);
        aiInput.setSelectionRange(start, start);
      } else if (start < val.length) {
        aiInput.value = val.substring(0, start) + val.substring(start + 1);
        aiInput.setSelectionRange(start, start);
      }
      aiInput.dispatchEvent(new Event('input', { bubbles: true }));
      updateStealthTypingUI(true);
    } else if (data.action === 'paste') {
      let pasteText = '';
      if (window.electronAPI && typeof window.electronAPI.readClipboardText === 'function') {
        try { pasteText = await window.electronAPI.readClipboardText(); } catch (e) { }
      }
      if (!pasteText && navigator.clipboard) {
        try { pasteText = await navigator.clipboard.readText(); } catch (e) { }
      }
      if (pasteText) {
        const start = (typeof aiInput.selectionStart === 'number') ? aiInput.selectionStart : 0;
        const end = (typeof aiInput.selectionEnd === 'number') ? aiInput.selectionEnd : 0;
        const val = aiInput.value;
        aiInput.value = val.substring(0, start) + pasteText + val.substring(end);
        const newPos = start + pasteText.length;
        aiInput.setSelectionRange(newPos, newPos);
        aiInput.dispatchEvent(new Event('input', { bubbles: true }));
        updateStealthTypingUI(true);
      }
    } else if (data.action === 'selectAll') {
      aiInput.select();
    } else if (data.action === 'copy' || data.action === 'cut') {
      const start = (typeof aiInput.selectionStart === 'number') ? aiInput.selectionStart : 0;
      const end = (typeof aiInput.selectionEnd === 'number') ? aiInput.selectionEnd : 0;
      if (start !== end) {
        const selText = aiInput.value.substring(start, end);
        if (window.electronAPI && typeof window.electronAPI.writeClipboardText === 'function') {
          window.electronAPI.writeClipboardText(selText);
        }
        if (data.action === 'cut') {
          aiInput.value = aiInput.value.substring(0, start) + aiInput.value.substring(end);
          aiInput.setSelectionRange(start, start);
          aiInput.dispatchEvent(new Event('input', { bubbles: true }));
          updateStealthTypingUI(true);
        }
      }
    } else if (data.action === 'nav') {
      const pos = (typeof aiInput.selectionStart === 'number') ? aiInput.selectionStart : 0;
      if (data.key === 'ArrowLeft') {
        const newPos = Math.max(0, pos - 1);
        aiInput.setSelectionRange(newPos, newPos);
      } else if (data.key === 'ArrowRight') {
        const newPos = Math.min(aiInput.value.length, pos + 1);
        aiInput.setSelectionRange(newPos, newPos);
      }
    } else if (data.action === 'enter') {
      updateStealthTypingUI(false);
      const aiSendBtn = document.getElementById('ai-send');
      if (aiSendBtn) aiSendBtn.click();
    } else if (data.action === 'escape') {
      updateStealthTypingUI(false);
    }
  });
}

// Global Shortcut OS Trigger Handler
if (window.electronAPI && typeof window.electronAPI.onGlobalShortcutTriggered === 'function') {
  window.electronAPI.onGlobalShortcutTriggered((action) => {
    console.log('[Stealth UI] Global shortcut triggered:', action);
    if (action === 'askQuestion') {
      if (typeof openPanel === 'function') openPanel('ai');
      if (typeof updateStealthTypingUI === 'function') {
        updateStealthTypingUI(true);
      }
    } else if (action === 'capture') {
      const captureBtn = document.getElementById('capture-btn');
      if (captureBtn) captureBtn.click();
    } else if (action === 'answer') {
      const aiSendBtn = document.getElementById('ai-send');
      const aiAnswerBtn = document.getElementById('ai-answer-btn');
      const aiInput = document.getElementById('ai-input');
      if (aiInput && (document.activeElement === aiInput || isStealthTyping) && aiInput.value.trim() !== '') {
        if (aiSendBtn) aiSendBtn.click();
      } else {
        if (aiAnswerBtn) aiAnswerBtn.click();
      }
    } else if (action === 'prevAnswer') {
      const prevBtn = document.getElementById('prev-answer-btn');
      if (prevBtn) prevBtn.click();
    } else if (action === 'nextAnswer') {
      const nextBtn = document.getElementById('next-answer-btn');
      if (nextBtn) nextBtn.click();
    } else if (action === 'scrollUp') {
      const answerBlock = document.getElementById('answer-block');
      if (answerBlock) answerBlock.scrollTop -= 80;
    } else if (action === 'scrollDown') {
      const answerBlock = document.getElementById('answer-block');
      if (answerBlock) answerBlock.scrollTop += 80;
    }
  });
}

// Deep Link / Session Update event listener
if (window.electronAPI && typeof window.electronAPI.onDeepLinkSession === 'function') {
  window.electronAPI.onDeepLinkSession(async (config) => {
    console.log('[Stealth UI] Received deep link session configuration update:', config);
    if (!config) return;
    await applySessionConfig(config);

    if (config.auto_start) {
      setTimeout(() => {
        const startBtn = document.getElementById('start-session-btn');
        if (startBtn && !startBtn.disabled) {
          console.log('[Stealth UI] Direct launch to live session from web payload...');
          startBtn.click();
        }
      }, 100);
    }
  });
}

// ── Dedicated Resizer Button for 3rd Layer (next to Ask button) ───────────────────────────
startAnswerHeight = 110;
const aiLayerResizerBtn = document.getElementById('ai-layer-resizer-btn');
if (aiLayerResizerBtn) {
  aiLayerResizerBtn.addEventListener('pointerdown', (e) => {
    isResizingPanel = true;
    window.isCustomResized = true;
    document.body.classList.add('resizing');
    updateDynamicToolbarPosition();
    const answerBlock = document.getElementById('answer-block');
    startAnswerHeight = answerBlock ? answerBlock.offsetHeight : 110;
    startPanelWidth = parseFloat(safeGetItem('stealth_panelWidth') || '620');
    startHeight = currentHeight;
    startMouseX = e.screenX;
    startMouseY = e.screenY;
    startX = window.screenX;
    startY = window.screenY;
    startCenterX = window.screenX + (window.outerWidth / 2);
    isDragClick = false;
    e.preventDefault();

    aiLayerResizerBtn.setPointerCapture(e.pointerId);
    if (window.electronAPI && window.electronAPI.setIgnoreMouseEvents) {
      window.electronAPI.setIgnoreMouseEvents(false);
    }
  });
}


