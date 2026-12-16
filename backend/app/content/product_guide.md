# RoundMate AI — Official Product & Support Documentation

<!--
SINGLE SOURCE OF TRUTH for user-facing product help.
- The Support AI chatbot (backend/app/services/support_assistant.py) is grounded on this file.
- GET /api/v1/support/guide serves it to the web app (Help page fallback + How to Use reference).
Update this file whenever a user-facing feature, tab or flow changes.

Format rules (parsed by app/services/product_guide.py):
- One "## " heading per section. The heading text is shown to users.
- An optional HTML comment line "keywords: a, b, c" directly under a heading lists extra words people
  might type; the web app's offline fallback matches questions against them.
- User-facing content only: no internal endpoints, secrets, env vars or source details.
-->

## What is RoundMate AI?
<!-- keywords: about, overview, what is, how good, features, product -->
RoundMate AI is an AI-powered interview copilot and preparation platform for technical, coding, behavioral, and manager interviews. It combines real-time transcription, low-latency AI answer generation, resume personalization, mock interview practice, and session analytics.

The sidebar has three groups:
- **Core Application**: Dashboard, Mock Interview, Recent Sessions.
- **Intelligence & Knowledge**: Resumes, Knowledge.
- **Tools & Support**: How to use, Billing and Subscription, Suggestions, Download App, Support Desk, Help.

## Dashboard
<!-- keywords: dashboard, home, readiness, practice runs, overview page -->
- The Dashboard is your home screen. Start a new Live Session from here with **"+ Start Session"**.
- **Recent Practice Runs** lists your latest interview transcripts and scores.
- The plan card shows your current plan, remaining session tokens, or subscription expiry.

## Web App vs. Windows Desktop App
<!-- keywords: desktop, windows, web, exe, hotkey, shortcut, stealth, overlay, hud, loopback -->
- **Web App (Dashboard & Live Session OS)**: Runs directly in Chrome/Edge. Best for quick browser-based sessions using tab audio sharing, mock interviews, resume/knowledge management, and reviewing past sessions.
- **Windows Desktop App (`Roundmate-AI-Setup.exe`)**: Native Windows 10/11 (64-bit) desktop client featuring:
  - **Stealth HUD Overlay**: Floating overlay designed to stay out of screen shares (Zoom, Google Meet, Microsoft Teams, Webex) and Task Manager visibility.
  - **System Audio Loopback**: Captures interviewer audio directly from system output with zero microphone echo.
  - **Global Hotkeys**:
    - `Ctrl + Space`: Capture / trigger voice question
    - `Ctrl + Enter`: Generate AI answer immediately
    - `Ctrl + \`: Manual input prompt
    - `Ctrl + Up / Down`: Navigate previous / next answers
  - **Auto-Updates**: Automatically checks for the latest stable installer.

## Download App
<!-- keywords: download, download app, desktop app, install, installer, setup, exe, laptop, pc -->
1. Click **Download App** in the sidebar.
2. On a Windows 10/11 PC or laptop, click **Download .exe** to get `Roundmate-AI-Setup.exe`, then run the setup wizard and launch the app.
3. On a phone or Mac, the installer can't run: use **Copy Link** / **Share Link to PC** (or email the link to yourself) and open it on your Windows computer.

## Live Session OS (Real-Time Interview Copilot)
<!-- keywords: live session, interview os, start session, streaming, real-time, wizard, step, auto-answer, model -->
1. Click **"+ Start Session"** in the header or sidebar to open the Setup Wizard.
2. **Session Details**: Choose target company, role, and interview type (`Interview+Coding`, `Coding Test`, or `HR / Manager Round`).
3. **Context Stack**: Attach an active Resume (for automatic JD match scoring), Reference Documents, STAR stories, or Custom Prompt Templates.
4. **AI Model & Style**:
   - **Models**: Gemini 3.8 Flash (recommended ultra-fast live audio), GPT 6.3 Astra, Gemini 4 Carbon, Claude Fable 5.2, Llama 3.1 8B (Groq LPU), GPT-6.2 Sol (deep coding/architecture), Claude Opus 5.5, GPT OSS.
   - **Style & Speed**: Choose Concise, Standard, or Detailed responses, and Fast or Quality mode.
   - **Auto-Answer Engine**: Hands-free automatic question detection and answer streaming (can also be toggled with `Alt + A` on web).
5. **Screen & Audio Connection (Web)**: Click "Accept & Connect", pick the browser tab where your meeting is running, and **check "Share tab audio"** at the bottom-left of the browser picker.
6. **Exit**: Click **Exit** to save the full transcript and auto-generate an AI Session Summary.

## Mock Interview
<!-- keywords: mock interview, practice, webcam, camera, debrief, score -->
- Practice with an AI interviewer tailored to your target company, role, and job description.
- Uses your webcam and microphone to record responses.
- Provides a post-round debrief with performance scoring, fluency insights, and actionable improvement suggestions.

## Resumes (Resume Intelligence)
<!-- keywords: resume, cv, parser, parse, jd match, active resume -->
- Upload PDF, DOCX, or text resumes. RoundMate extracts key strengths, career progression, and first-person conversational introductions, and calculates a JD match score.
- Mark a resume as **Active** to inject it into live and mock sessions (the sidebar shows an "Active" dot when one is set).

## Knowledge (Reference Docs & Custom Prompts)
<!-- keywords: knowledge, reference, document, docs, cheat sheet, prompt, template, star, inject, token counter -->
- **Reference Docs**: Upload cheat sheets, system design notes, or STAR stories. Mark them active to add them to the live session context.
- **Prompt Templates**: Create custom prompt templates (e.g., STAR format) and toggle **Inject** to apply them to generated answers.
- **Token Counter**: Shows the combined size of the active docs and prompts.

## Recent Sessions & Replay
<!-- keywords: recent sessions, history, past, transcript, replay, summary, ask ai -->
- View word-for-word transcripts, Q&A history, and AI-generated session summaries.
- Use **Ask AI** inside a past session to request revisions or follow-up explanations.

## Screenshot Capture (Coding Tests & IDEs)
<!-- keywords: screenshot, image, capture, vision, coding test, ide -->
- Share your IDE window or coding test tab, then click **Screenshot** in the right panel footer.
- Vision-capable models analyze the problem or code on screen and provide step-by-step guidance.

## Billing and Subscription
<!-- keywords: billing, subscription, plan, price, pricing, pay, payment, token, tokens, receipt, invoice, upgrade, gst, lifetime -->
- Open **Billing and Subscription** from the sidebar (free accounts see an "Upgrade" badge there).
- Two ways to pay:
  - **Session Tokens**: buy 1, 2, or 3 tokens. Each token covers about one hour of live interview time.
  - **Unlimited subscription**: Weekly, Monthly, Yearly, or a one-time Lifetime plan.
- Current prices are shown on the Billing page. All prices are subject to 18% GST.
- **Purchase History & Receipts** lists your past payments with receipt IDs.
- If a payment failed or was charged incorrectly, open a ticket in **Support Desk**.

## Suggestions (Feedback & Feature Requests)
<!-- keywords: suggestion, suggestions, feedback, feature request, idea, improve, request a feature -->
- Open **Suggestions** in the sidebar to share ideas, feature requests, or improvement feedback.
1. Click **Submit Feedback** (or **Submit Your First Suggestion**), write your idea, and click **Submit**.
2. RoundMate may also ask "How can we improve…?" after a Live Session or Mock Interview; you can answer or click **Skip**.
- **Suggestion History** lists everything you've submitted, labelled with where it came from (e.g., Dashboard, Live Session).
- The product team reviews every suggestion. Their replies appear under **Team Responses** on that suggestion; click **Refresh** to check for updates.
- Suggestions are for ideas. For bugs, payment problems, or anything that needs a reply from an engineer, use **Support Desk** instead.

## Support Desk (Support Tickets)
<!-- keywords: support desk, ticket, tickets, support ticket, contact, engineer, bug, report, problem, issue, complaint, human -->
- **Support Desk** lets you talk directly with RoundMate AI engineers.
1. Click **Raise New Support Ticket**, describe the problem, and submit.
2. Open a ticket to chat in its conversation thread; you can attach screenshots to help troubleshooting.
3. Filter your tickets by **All**, **Open**, or **Resolved**. Each ticket shows its category and status (Open, Pending, Resolved, Closed).
- You'll get a notification when the team replies.

## Help Page & Support AI
<!-- keywords: help, support ai, chatbot, bot, faq -->
- The **Help** page has quick guides, an FAQ, and **RoundMate Support AI**, a chat assistant that answers questions about RoundMate features and troubleshooting.
- Support AI can't see your account. For account-specific issues it will point you to **Support Desk**.
- **How to use** in the sidebar has illustrated step-by-step walkthroughs for the web and desktop apps.

## Settings & Privacy
<!-- keywords: settings, preferences, privacy, delete data, sign out, logout, account -->
- **Settings** shows AI model recommendations, answer style, response speed, and live session preferences.
- Use **Withdraw & Delete Derived Data** in Settings to remove data derived from your sessions.
- User resumes, documents, transcripts, and sessions are scoped strictly to your own account.

## Supported Platforms
<!-- keywords: zoom, meet, teams, webex, hackerrank, leetcode, codesignal, coderpad, platform, compatible -->
Works alongside Zoom, Google Meet, Microsoft Teams, Webex, HackerRank, LeetCode, CodeSignal, and CoderPad.

## Troubleshooting
<!-- keywords: mic, microphone, audio, no transcript, not working, slow, delay, lag, latency, websocket, speak, error -->
- **No Transcript / Mic Not Working**:
  1. Click the lock/site-settings icon in the browser URL bar and allow **Microphone** access.
  2. When sharing a browser tab for a call, make sure **"Share tab audio"** is checked.
  3. Chrome does not capture audio when sharing an individual application window: share a **Chrome Tab** (with audio checked) or **Entire Screen**, or use the **Windows Desktop App** for system audio loopback.
- **Slow Responses / Lag**:
  1. Choose **Gemini 3.8 Flash** or **Llama 3.1 8B** in the Setup Wizard for lowest latency.
  2. Set Response Style to **Concise**.
  3. Check network stability.
- **Billing, Tokens, or Account Issues**: open a ticket in **Support Desk** so an engineer can look at your account.
