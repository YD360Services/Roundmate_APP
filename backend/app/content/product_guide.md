# RoundMate AI — Official Product & Support Documentation

<!--
SINGLE SOURCE OF TRUTH for user-facing product help.
- The Support AI chatbot (backend/app/services/support_assistant.py) is grounded on this file.
- GET /api/v1/support/guide serves it to the web app (Help page fallback + How to Use reference).
Update this file whenever a user-facing feature, tab, shortcut or flow changes, and only state
what the shipped app actually does (check the code: the bot repeats whatever is written here).

Format rules (parsed by app/services/product_guide.py):
- One "## " heading per section. The heading text is shown to users.
- An optional HTML comment line "keywords: a, b, c" directly under a heading lists extra words people
  might type; the web app's offline fallback matches questions against them.
- User-facing content only: no internal endpoints, secrets, env vars, admin tools or source details.
- No prices, discounts or refund terms: those live on the Billing page and with Support Desk.
-->

## What is RoundMate AI?
<!-- keywords: about, overview, what is, how good, features, product, what can it do -->
RoundMate AI is a live interview copilot. It listens to the interviewer, transcribes in real time, and streams suggested answers grounded in your resume and documents. It also offers mock interview practice, session history and summaries.

It comes as a **web app** (Chrome/Edge) and a **Windows desktop app**.

The web app's sidebar has three groups:
- **Core Application**: Dashboard, Mock Interview, Recent Sessions.
- **Intelligence & Knowledge**: Resumes, Knowledge.
- **Tools & Support**: How to use, Billing and Subscription, Suggestions, Download App, Support Desk, Help.

The top bar has **+ Start Session**, a search box (sessions, resumes, knowledge base, prompts), and a notification bell.

## Signing In & Your Account
<!-- keywords: sign in, login, log in, logout, sign out, google, account, another device, single session, conflict, logged out -->
- Sign in with your **Google account** on the Login page.
- Your account can be active on **one device at a time**. If you sign in while another device is active, choose **Log out other device & Sign in here**, or **Sign in with another Google account**.
- Sign out from **Settings** (or the sidebar's sign-out button).
- Your saved transcripts and credits stay with your account when you switch devices.

## Notifications & Search
<!-- keywords: notification, notifications, bell, alert, search, find -->
- The **bell** in the top bar shows notifications, such as replies to your support tickets. A badge shows how many are unread.
- The top-bar **search** finds your sessions, resumes, knowledge base documents and prompts.

## Dashboard
<!-- keywords: dashboard, home, readiness, practice runs, overview page -->
- The Dashboard is your home screen. Start a new Live Session from here with **"+ Start Session"**.
- **Recent Practice Runs** lists your latest interview transcripts and scores.
- The plan card shows your current plan, remaining session tokens, or subscription expiry.

## Live Session: Setup Wizard
<!-- keywords: live session, start session, new session, wizard, setup, configure, company, role, job description, jd match, auto-answer, model, models, language -->
1. Click **"+ Start Session"** in the top bar or on the Dashboard to open the Setup Wizard.
2. **Job details**: Choose the session type (`Interview+Coding`, `Coding Test`, or `HR / Manager Round`), then enter the target company (with autocomplete), role, and job description.
3. **Context**:
   - A **resume is required**. Select or upload one so answers are grounded in your real background.
   - Click **Calculate Match vs Job Description** to get a JD Match Score.
   - Optionally attach a reference document, a custom prompt, or a past session as memory.
4. **Options**:
   - Choose the **AI model**:
     - **Auto (Recommended)** picks the best model that can answer in time, for each question, and fails over automatically.
     - Other choices: Gemini 4 Carbon, GPT 6.3 Astra, Gemini 3.8 Flash (fastest), Claude Fable 5.2, GPT-6.2 Sol, Claude Opus 5.5, GPT OSS 20B.
   - Turn the **Auto-Answer** engine on for hands-free question detection and answering.
   - Choose whether to **save the transcript** (on by default).
5. Click **Launch Live Session**.

## Live Session: During the Interview
<!-- keywords: during session, screen share, share tab audio, accept connect, microphone, direct launch, copy answer, font size, text size, clear transcript, custom question, manual question, edit session, end session, exit, shortcut, shortcuts, hotkey, hotkeys, keyboard, speaker, attribution -->
- **Connect audio**: click **Accept & Connect**, pick the browser tab where your meeting runs, and **tick "Share tab audio"** at the bottom-left of the picker. Or use **Direct Launch with Microphone** to start with your microphone only.
- Answers stream into the right panel as the interviewer speaks (or when you ask).
- **Mic: You / Mic: Interviewer** switches whose voice the microphone is treated as.
- **Type custom question** lets you ask something manually.
- Answer tools:
  - **Copy answer**, or **Copy question & answer**.
  - Make the answer text bigger or smaller.
  - **Clear transcript** and **Clear Q&A**.
- **Time to first word** shows how quickly the latest answer started.
- **Take screenshot** captures your shared screen for coding questions (see Screenshot Capture).
- **Add more session tokens** if you're running low mid-session.
- Click **End Session** (Exit) to save the transcript and generate the Session Summary.

**Web keyboard shortcuts** (during a Live Session):
- `Ctrl + /`: show the shortcut list
- `Ctrl + Space`: capture and ask the AI
- `Ctrl + Enter`: generate an answer now / send the typed question
- `Ctrl + M` or `Ctrl + \`: jump to the manual question box
- `Ctrl + E`: edit session details (company, role, context)
- `Ctrl + Left / Right`: previous / next question
- `Ctrl + Up / Down`: scroll the answers
- `Esc`: close the open dialog

## Session Summary
<!-- keywords: session summary, summary, after session, executive summary, token consumption, report, results -->
- When you end a session, RoundMate opens the **Interview Session Summary**.
- It shows an **AI Executive Summary** of the round and the session's **Token Consumption**.
- From there, go back to the Dashboard or open the full replay.

## Recent Sessions & Replay
<!-- keywords: recent sessions, history, past, transcript, replay, edit session, rename, delete session, search sessions, session type, sort, ai score, tokens used -->
- **Recent Sessions** lists all your past sessions with date, duration, mode, AI score and tokens used.
- Search sessions, filter by session type, and sort by newest, oldest, longest or shortest.
- Open a session's **Replay Detail** to see its timeline, full transcript, Q&A, and feedback.
- **Edit details** to rename a session or fix its company/role/description, or **Delete** it.

## Mock Interview
<!-- keywords: mock interview, practice, webcam, camera, debrief, score, replay voice, daily limit, free mock -->
- Practice with an AI interviewer tailored to your target company, role, and job description, using your webcam and microphone.
- Click **Replay Voice** to hear the interviewer's question again.
- After the round you get a debrief with a performance score, fluency insights, and improvement tips.
- Free accounts get **1 mock interview per day**. Unlimited plans have no daily limit.
- You can delete a mock interview session from its list.

## Resumes (Resume Intelligence)
<!-- keywords: resume, cv, parser, parse, jd match, active resume, upload resume, delete resume -->
- Upload PDF, DOCX, or text resumes. RoundMate analyzes them with AI, extracting key strengths, career progression, and a first-person introduction you can use.
- Mark a resume as **Active** to use it in live and mock sessions (the sidebar shows an "Active" dot when one is set).
- Delete resumes you no longer need.

## Knowledge (Reference Docs & Custom Prompts)
<!-- keywords: knowledge, knowledge base, reference, document, docs, cheat sheet, prompt, template, star, inject, token counter, rag -->
- **Reference Docs**: Upload cheat sheets, system design notes, or STAR stories. Mark them active to add them to the live session context.
- **Prompt Templates**: Create custom instructions for the AI (e.g., "answer in STAR format") and toggle **Inject** to apply them to generated answers. You can copy or delete templates.
- **Token Counter**: Shows the combined size of the active docs and prompts.

## Screenshot Capture (Coding Tests & IDEs)
<!-- keywords: screenshot, image, capture, capture screen, vision, coding test, ide, code question -->
- **Web**: share your IDE window or coding-test tab, then click **Take screenshot** in the right panel footer.
- **Desktop app**: click **Capture Screen** or press `Ctrl + Space`.
- Vision-capable models read the problem or code on screen and give step-by-step guidance.

## Windows Desktop App
<!-- keywords: desktop, desktop app, windows, exe, stealth, overlay, hud, toolbar, loopback, listen, click-through, opacity, transparency, desktop shortcut, desktop hotkey, edit shortcuts, f8, preferences, languages -->
The desktop app is a native Windows 10/11 (64-bit) client for live interviews.

**What it adds**
- **Stealth overlay & toolbar**: a floating window built to stay out of screen shares (Zoom, Google Meet, Microsoft Teams, Webex). Use **Launch Stealth Toolbar** for the compact bar.
- **System audio loopback**: click **Listen** to capture the interviewer's audio straight from your PC, with no microphone echo.
- **Click-through mode**: press `F8` (or `Ctrl + Shift + M`) to let mouse clicks pass through the overlay to the window behind it. Press again to turn it off.
- **Auto-updates**: the app checks for new versions, downloads a verified installer, and relaunches on the new version.

**Starting a session**: enter the session type, company, role and job description. Pick a resume, a knowledge document or prompt, and optionally a past interview round as memory. Choose a model (**Auto (Recommended)** or a specific one) and the interview language: more than 30 languages, or **Auto / Multilingual**.

**Default desktop shortcuts** (these work even when the app isn't focused):
- `Ctrl + Space`: capture the screen
- `Ctrl + Enter`: get an AI answer
- `Ctrl + M`: type a manual question
- `Ctrl + Left / Right`: previous / next answer
- `Ctrl + Up / Down`: scroll the answer

Change any of them under **Edit Shortcuts**.

**Preferences**:
- Font size and window opacity (minimum 20%).
- Whether to save transcription logs to your session history.
- An optional setting to share anonymized question topics (never transcripts or personal data).

## Download App
<!-- keywords: download, download app, desktop app, install, installer, setup, exe, laptop, pc -->
1. Click **Download App** in the sidebar.
2. On a Windows 10/11 PC or laptop, click **Download .exe** to get `Roundmate-AI-Setup.exe`, then run the setup wizard and launch the app.
3. On a phone or Mac, the installer can't run: use **Copy Link** / **Share Link to PC** (or email the link to yourself) and open it on your Windows computer.

## Signing In to the Desktop App
<!-- keywords: desktop login, desktop sign in, link desktop, sync, unlock app, logged out desktop, browser sign in -->
1. Open the desktop app. If it says **"You're logged out"**, click to **sign in via browser**.
2. Your browser opens RoundMate: choose your Google account.
3. The web app links your account to the desktop app ("Syncing with desktop app…") and the desktop app unlocks.
- Your plan, resumes, documents and sessions are shared between the web and desktop apps.

## Billing and Subscription
<!-- keywords: billing, subscription, plan, price, pricing, pay, payment, token, tokens, receipt, invoice, upgrade, gst, lifetime, pro, unlimited -->
- Open **Billing and Subscription** from the sidebar (free accounts see an "Upgrade" badge there).
- Two ways to pay:
  - **Session Tokens**: buy 1, 2, or 3 tokens. Each token covers about one hour of live interview time.
  - **Unlimited subscription**: Weekly, Monthly, Yearly, or a one-time Lifetime plan.
- Current prices are shown on the Billing page. All prices are subject to 18% GST.
- **Purchase History & Receipts** lists your past payments with receipt IDs.
- If a payment failed, was cancelled, or was charged incorrectly, open a ticket in **Support Desk**. Support AI can't see payments or issue refunds.

## Suggestions (Feedback & Feature Requests)
<!-- keywords: suggestion, suggestions, feedback, feature request, idea, improve, request a feature -->
- Open **Suggestions** in the sidebar to share ideas, feature requests, or improvement feedback.
1. Click **Submit Feedback** (or **Submit Your First Suggestion**), write your idea, and click **Submit**.
2. RoundMate may also ask "How can we improve…?" after a Live Session or Mock Interview; you can answer or click **Skip**.
- **Suggestion History** lists everything you've submitted, labelled with where it came from (e.g., Dashboard, Live Session).
- The product team reviews every suggestion. Their replies appear under **Team Responses** on that suggestion; click **Refresh** to check for updates.
- Suggestions are for ideas. For bugs, payment problems, or anything that needs a reply from an engineer, use **Support Desk** instead.

## Support Desk (Support Tickets)
<!-- keywords: support desk, ticket, tickets, support ticket, contact, engineer, bug, report, problem, issue, complaint, human, refund -->
- **Support Desk** lets you talk directly with RoundMate AI engineers.
1. Click **Raise New Support Ticket**, describe the problem, and submit.
2. Open a ticket to chat in its conversation thread; you can attach screenshots to help troubleshooting.
3. Filter your tickets by **All**, **Open**, or **Resolved**. Each ticket shows its category and status (Open, Pending, Resolved, Closed).
- You'll get a notification when the team replies.

## Help Page & Support AI
<!-- keywords: help, support ai, chatbot, bot, faq, how to use, guide, tutorial -->
- The **Help** page has quick guides, an FAQ, and **RoundMate Support AI**, a chat assistant that answers questions about RoundMate features and troubleshooting.
- Support AI only knows this product guide. It can't see your account, payments or sessions, and it can't make changes. For anything account-specific it points you to **Support Desk**.
- **How to use** in the sidebar has illustrated step-by-step walkthroughs for the web and desktop apps, plus a full feature reference.

## Settings & Privacy
<!-- keywords: settings, preferences, privacy, delete data, withdraw, data deletion, sign out, logout, account -->
- **Settings** shows the recommended AI models and your live session preferences, and has **Sign Out**.
- Use **Withdraw & Delete Derived Data** in Settings to remove data derived from your sessions.
- Your resumes, documents, transcripts, and sessions are visible only to your own account.
- In the Setup Wizard you can turn off saving the transcript for a session.
- The **Privacy Policy** and **Terms of Service** are linked in the footer of the RoundMate website.

## Supported Platforms
<!-- keywords: zoom, meet, google meet, teams, webex, hackerrank, leetcode, codesignal, coderpad, platform, compatible, browser, chrome, edge, mac -->
- Meetings: Zoom, Google Meet, Microsoft Teams, Webex. Coding platforms: HackerRank, LeetCode, CodeSignal, CoderPad.
- Web app: Chrome or Edge on desktop.
- Desktop app: Windows 10/11 (64-bit) only.

## What's New (Changelog)
<!-- keywords: changelog, what's new, release, update, version, new features -->
- The **Changelog** page (linked from the RoundMate home page) lists releases and new features.

## Troubleshooting
<!-- keywords: mic, microphone, audio, no transcript, not working, slow, delay, lag, latency, websocket, speak, error, no sound, not hearing -->
- **No Transcript / Mic Not Working**:
  1. Click the lock/site-settings icon in the browser URL bar and allow **Microphone** access.
  2. When sharing a browser tab for a call, make sure **"Share tab audio"** is checked.
  3. Chrome does not capture audio when sharing an individual application window: share a **Chrome Tab** (with audio checked) or **Entire Screen**, or use the **Windows Desktop App** (click **Listen**) for system audio loopback.
  4. Check that **Mic: You / Mic: Interviewer** is set correctly.
- **Slow Responses / Lag**:
  1. Use **Auto (Recommended)**, which picks a model that answers in time, or choose **Gemini 3.8 Flash**.
  2. Keep the context small: attach only the documents you need.
  3. Check your network connection.
- **Signed out unexpectedly**: your account was probably signed in on another device. Sign in again and choose **Log out other device & Sign in here**.
- **Billing, Tokens, or Account Issues**: open a ticket in **Support Desk** so an engineer can look at your account.
