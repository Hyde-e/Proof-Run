# ProofRun Web UI Audit

This audit covers the entire frontend in [`web/index.html`](web/index.html) (the only file currently in `web/`) and all FastAPI routes, request/response contracts, and SSE events in [`src/sandbox_mcp/web_app.py`](src/sandbox_mcp/web_app.py).

---

## (a) Map of UI Elements & Driving JavaScript

### Global State & Initialization (`web/index.html`)
- `taskId` (`web-${crypto.randomUUID().slice(0, 8)}`): generated once per page load (`#task-indicator`).
- `history`: in-memory array of `{ role, content }` chat turns sent on each `/api/chat/stream` request.
- `executionHistory`: in-memory array of `{ task_id, toolName, ...result }` used to compute diffs against prior runs.
- `problemsCache` / `selectedProblem`: loaded challenge catalog and currently selected `problem_id`.
- `activeAbortController` / `assistantBubble` / `assistantText` / `totalRuns`: streaming request and UI state.
- Startup calls (`L1772-L1774`): `loadProblems()`, `checkHealth()`, `syncSessionState()`.

### Top Bar (`header.topbar`)
| UI Element / Selector | Purpose | Driven By (JS Function / Handler) |
| :--- | :--- | :--- |
| `.brand` / `.brand-mark` | App title (`ProofRun · Live Code Sandbox`) | Static HTML (`L760-L763`) |
| `#model-pill` | Displays active LLM (`Model: <name>` / `unconfigured` / `unreachable`) | `checkHealth()` (`L1736-L1770`) |
| `#health-badge`, `#health-text` | Docker & sandbox image status pill (`Docker Ready`, `Image Missing`, `Docker Offline`) | `checkHealth()` (`L1736-L1770`) |

### Left Pane: Challenge Bar, Chat Feed, Live Indicator & Composer
| UI Element / Selector | Purpose | Driven By (JS Function / Handler) |
| :--- | :--- | :--- |
| `#problem-select` | Select `Freeform Sandbox` or a built-in challenge | Populated by `loadProblems()` (`L1404-L1422`); `change` listener -> `showProblem(event.target.value)` (`L1672-L1674`) |
| `#challenge-toggle` | Expands/collapses `#challenge-drawer` (`Challenge ▾` / `Challenge ▴`) | `click` listener -> `setDrawerOpen($("#challenge-drawer").hidden)` (`L1424-L1428`, `L1669-L1671`) |
| `#solve-button` | Sends a fixed-prompt solve message (`intent: null`) for `selectedProblem` | Enabled/disabled by `showProblem()` (`L1481`, `L1489`) and `setGenerating()` (`L1589`); `click` listener -> `sendMessage(...)` (`L1675-L1684`) |
| `#challenge-drawer` (`#challenge-empty`, `#challenge-details`) | Collapsible drawer showing challenge metadata | `setDrawerOpen()` (`L1424-L1428`) and `showProblem()` (`L1476-L1505`) |
| `#challenge-title`, `#challenge-difficulty`, `#challenge-description`, `#test-names`, `#starter-code` | Selected challenge title, difficulty badge, prompt description, locked test name tags, starter code | Populated by `showProblem(problemId)` (`L1485-L1503`); calls `seedProblemTarget(problemId)` (`L1460-L1474`) |
| `#use-starter` | Inserts starter code into `#message` composer and focuses it | `click` listener (`L1685-L1690`) |
| `#conversation` | Scrollable message feed (`.empty-state`, `.msg.user`, `.msg.assistant.md`, `.msg.system-note`) | `addUserBubble()` (`L1016-L1031`), `addSystemNote()` (`L1033-L1042`), `ensureAssistantBubble()` (`L1115-L1124`), `handleStreamEvent()` (`L1507-L1582`), `scrollConversation()` (`L1011-L1014`) |
| `.copy-btn` (inside `.code-block` in `#conversation`) | Copies fenced code block text to clipboard (`Copied!`) | Delegated `click` listener on `#conversation` (`L998-L1009`); rendered by `renderMarkdownBlock()` (`L918-L996`) |
| `#exec-indicator`, `#exec-indicator-text` | Animated status bar shown while sandbox tool is running | `setSandboxRunning(running, toolName)` (`L1126-L1136`), called from `handleStreamEvent()` and `sendMessage()` `finally` |
| `#target-indicator` | Shows active target (`Target: <entrypoint> @ <filename>` or `No target code loaded`) | `updateTargetIndicator(session)` (`L1430-L1447`), called by `syncSessionState()`, `seedProblemTarget()`, and `session_state` SSE event |
| `.intent-pill[data-intent]` (`edge_cases`, `debug_loop`, `network_block`, `timeout_guard`) | Quick intent launchers | `click` listener on `.intent-pill` (`L1692-L1703`) -> `sendMessage(...)`; disabled during streaming by `setGenerating()` (`L1588`) |
| `#chat-form`, `#message` | Multi-line prompt input (`Enter` submits, `Shift+Enter` newline) | `keydown` on `#message` (`L1711-L1716`) and `submit` on `#chat-form` (`L1718-L1721`) -> `sendMessage()` (`L1592-L1667`) |
| `#task-indicator` | Displays `task_id: web-...` | Set at startup (`L894`) |
| `#send-button` | Submits `#chat-form` | Hidden/disabled by `setGenerating(active)` (`L1584-L1590`) |
| `#stop-button` | Aborts active `/api/chat/stream` fetch | `click` listener -> `activeAbortController.abort()` (`L1705-L1709`); toggled by `setGenerating(active)` |

### Right Pane: Execution Telemetry
| UI Element / Selector | Purpose | Driven By (JS Function / Handler) |
| :--- | :--- | :--- |
| `#run-counter` | Displays `<N> run(s)` badge | Incremented inside `addExecutionCard()` (`L1234-L1235`) |
| `#reset-button` | Resets retry & integrity counters for `taskId` via `POST /api/reset` | `click` listener (`L1723-L1734`), posts system note via `addSystemNote()` |
| `#cards` | Feed of `.exec-card` items (prepended latest-first) | `addExecutionCard(result, toolName)` (`L1230-L1407`), triggered by `test_attempt` and `tool_result` (`run_python`) SSE events |
| `.exec-card` header (`.tool-name`, `.mode-badge`, `.status-badge`) | Tool name, `mode` / `problem_id` or `probe_type`, `Attempt #N`, and `PASS` / `FAIL` / `TIMEOUT` / `TIMEOUT · PASS` / `BLOCKED` badge | `addExecutionCard()` (`L1251-L1296`) |
| `.exec-metrics` (`.metric-chip`) | Duration (`ms`), `Exit <code>`, `Check: <verdict>`, `passed/total tests`, `Streak fail: N`, and `Δ +X/-Y` / `No code change` | `addExecutionCard()` (`L1299-L1345`) using `computeLineDiff()` (`L1138-L1175`) |
| `.test-badges` (`.test-badge.pass` / `.test-badge.fail`) | Individual `✓`, `✗`, `!` pytest test outcomes | `addExecutionCard()` (`L1348-L1373`) |
| `.callout.warn` / `.callout.alert` | `Loop Warning`, `Integrity Warning`, and `Execution Alert` boxes | `addExecutionCard()` (`L1376-L1393`) |
| `details.card-section` (`solution.py`, `test_solution.py`, `main.py`, `stdout`, `stderr`) | Collapsible code (with inline diff view) and output sections | `appendCollapsibleCode()` (`L1177-L1215`) and `appendCollapsibleOutput()` (`L1217-L1228`) |

---

## (b) Backend API Endpoints & SSE Events Used by the Frontend

### HTTP Endpoints (`src/sandbox_mcp/web_app.py`)
1. `GET /` (`L1374-L1376`)
   - Serves `web/index.html` via `FileResponse`.
2. `GET /api/health` (`L1378-L1423`) — called by `checkHealth()`
   - Response fields used: `sandbox_status` (`"ready" | "image_missing" | "docker_offline"`), `sandbox.healthy`, `sandbox.status`, `sandbox.message`, `docker_reachable`, `image_present`, `model_configured`, `model` (also returns `status`, `base_url`).
3. `GET /api/problems` (`L1425-L1437`) — called by `loadProblems()`
   - Returns array of problem objects: `id`, `title`, `difficulty`, `description`, `starter_code`, `test_names`, `locked_test_names`.
4. `GET /api/session/{task_id}` (`L1439-L1441`) — called by `syncSessionState()`
   - Returns `get_session_state(task_id)`: `task_id`, `active_code`, `active_filename`, `active_entrypoint`, `problem_id`, `has_target`, `loop_warning`.
5. `POST /api/session/{task_id}` (`L1443-L1459`) — called by `seedProblemTarget(problemId)`
   - Request body (`SessionTargetRequest`): `{ code?: string | null, filename?: string, problem_id?: string | null, clear?: bool }`.
   - Response: `get_session_state(task_id)` (HTTP `404` if `problem_id` is unknown).
6. `POST /api/reset` (`L1461-L1463`) — called by `#reset-button` click handler
   - Request body (`ResetRequest`): `{ task_id?: string | null }`.
   - Response: `{ status: "reset", scope: string }`.
7. `POST /api/chat/stream` (`L1486-L1520`) — called by `sendMessage()`
   - Request body (`ChatRequest`): `{ message: string, task_id: string, problem_id?: string | null, history: Array<{role, content}>, intent?: "edge_cases" | "debug_loop" | "network_block" | "timeout_guard" | null, target_code?: string | null }`.
   - Response: `text/event-stream` (`data: <JSON>\n\n`). May raise HTTP `503` if model env vars are unconfigured (except `network_block`, `timeout_guard`, and `target_required` short-circuits) or `404` if `problem_id` is unknown.
8. *(Backend-only / non-streaming)* `POST /api/chat` (`L1465-L1484`): Not called by `web/index.html`; used by tests/API consumers.

### SSE Events (`data: <json>\n\n` from `POST /api/chat/stream`)
1. `session_state` (`{ type: "session_state", task_id, active_code, active_filename, active_entrypoint, problem_id, has_target, loop_warning }`)
   - Handled in `handleStreamEvent()` -> calls `updateTargetIndicator(event)`.
2. `target_required` (`{ type: "target_required", intent, task_id, message }`)
   - Emitted when `edge_cases` or `debug_loop` has no active target, or `edge_cases` is invoked on an unimplemented stub. Currently **ignored** by `handleStreamEvent()` (relies on the subsequent `assistant_delta`/`assistant_message`).
3. `assistant_delta` (`{ type: "assistant_delta", content }`)
   - Appends to `assistantText`, hides raw/partial tool-call JSON via `isRawToolCallJson` / `isPartialToolCallPrefix` / `stripToolCallJsonBlocks`, renders Markdown into `#conversation`.
4. `assistant_message` (`{ type: "assistant_message", content }`)
   - Replaces `assistantText` with the final turn content, cleans tool-call JSON blocks, renders Markdown into `#conversation`.
5. `tool_call` (`{ type: "tool_call", name, arguments }`)
   - Flushes prior `assistantText` into `history`, resets current bubble, calls `setSandboxRunning(true, event.name)`.
6. `test_attempt` (`{ type: "test_attempt", result }`)
   - Emitted for `run_tests` executions (except pre-flight `internal_error` with `exit_code == null`). Calls `setSandboxRunning(false)` and `addExecutionCard(event.result, "run_tests")`.
   - `result` fields consumed: `mode`, `problem_id`, `status`, `passed`, `exit_code`, `duration_seconds`, `total_tests`, `passed_count`, `passed_tests`, `failed_tests`, `errored_tests`, `stdout`, `stderr`, `timed_out`, `attempt_number`, `consecutive_failures`, `integrity_warning`, `loop_warning`, `error_message`, `diff_summary`, `no_code_change`, `solution_code`, `test_code`. *(Also provided by backend but unused in UI: `failed_count`, `error_count`, `skipped_count`, `stdout_truncated`, `stderr_truncated`, `added_lines`, `removed_lines`.)*
7. `tool_result` (`{ type: "tool_result", name, result }`)
   - Emitted after every tool call (`run_python`, `run_tests`, `get_problem`, `list_problems`, `reset_attempts`, `get_session_attempts`).
   - Frontend calls `setSandboxRunning(false)` and renders a card **only** when `event.name === "run_python"`.
   - `run_python` `result` fields consumed: `status`, `exit_code`, `duration_seconds`, `timed_out`, `stdout`, `stderr`, `error_message`, `code`, plus probe fields `probe_type`, `timeout_seconds`, `security_check`, `verdict`, `passed`.
8. `error` (`{ type: "error", message }`)
   - Calls `setSandboxRunning(false)` and `addSystemNote("Error: " + event.message, true)`.
9. `done` (`{ type: "done" }`)
   - Calls `setSandboxRunning(false)`, finalizes `assistantBubble`, pushes cleaned `assistantText` to `history`, resets bubble state.

---

## (c) Existing Bugs & Rough Edges

### Functional & State Bugs
1. **Switching back to "Freeform Sandbox" leaves stale target state (`showProblem("")`, `L1476-L1484`)**:
   - Selecting `value=""` clears `selectedProblem` and disables `#solve-button`, but never calls `POST /api/session/${taskId}` with `{ clear: true }` (or refreshes `updateTargetIndicator`). `#target-indicator` keeps displaying the previously selected challenge target, and subsequent chats still send to a backend session that holds the old `active_code` and `problem_id`.
2. **Failed or aborted requests corrupt `history` (`sendMessage`, `L1597`, `L1618-L1659`)**:
   - `history.push({ role: "user", content: prompt })` runs *before* `fetch("/api/chat/stream")`. On HTTP failure (e.g., `503` unconfigured model, network drop) or early `AbortError` before any assistant text arrives, the failed prompt stays in `history` permanently and causes consecutive `user` turns on future requests.
3. **Greedy set-based `computeLineDiff()` misaligns repeated lines (`L1138-L1175`)**:
   - Using `oldSet = new Set(oldLines)` / `newSet = new Set(newLines)` causes common lines (`return True`, `pass`, `""`, `else:`) to match anywhere in the file, producing inaccurate diff rows and wrong `+added/-removed` counts on cards when code changes around repeated lines.
4. **Cross-problem / unrelated-script diff comparison (`L1238-L1240`)**:
   - `prevSameTool` matches the most recent `run_tests` or `run_python` for `taskId` regardless of `problem_id` or script context—so switching challenges or running two unrelated `run_python` scripts diffs completely unrelated files against each other.
5. **`Copy` button error state never resets (`L1006-L1008`)**:
   - On clipboard failure, `btn.textContent = "Failed"` stays stuck permanently (unlike `"Copied!"` which resets after `1400ms`).
6. **Health & session status never refresh after initial load (`L1772-L1774`)**:
   - `checkHealth()` runs only once on page load. If Docker Desktop is started/restarted or the sandbox image is built while the page is open, the `Docker Offline` / `Image Missing` pill stays stale until manual reload.
7. **SSE parser ignores multi-line `data:` frames (`L1634-L1638`)**:
   - `frame.split("\n").find(item => item.startsWith("data:"))` only reads the first `data:` line per SSE frame instead of joining multiple `data:` lines per the SSE spec.
8. **Silent `assistant_delta` edge case (`L1521`)**:
   - If a streamed delta only contains a tool-call block (`cleaned === ""`), `assistant_delta` returns early without clearing a previously created `assistantBubble` (unlike `assistant_message` at `L1538`). Also `isPartialToolCallPrefix()` stops checking once `trimmed.length >= 240`, so raw JSON tool calls longer than 240 chars can flash in `#conversation` before the closing fence arrives.
9. **Mixed prose + bare JSON tool calls not stripped (`L1108-L1113`)**:
   - `stripToolCallJsonBlocks()` strips fenced ```` ```json ```` tool blocks, whereas `isRawToolCallJson()` only hides an entire bare-JSON message. If a model emits prose followed by a bare `{ "name": "run_tests", ... }` JSON object, the raw JSON stays visible.
10. **Truncation flags & non-timeout failure statuses hidden (`addExecutionCard`, `L1281-L1393`)**:
    - `stdout_truncated` and `stderr_truncated` are never indicated in the card UI.
    - Statuses such as `syntax_error`, `memory_limit`, `output_limit`, and `docker_unavailable` all collapse into a generic `FAIL` badge (while `TIMEOUT` and `BLOCKED` get specific labels).
11. **`#reset-button` lacks error handling, busy state, and session re-sync (`L1723-L1734`)**:
    - `fetch("/api/reset")` has no `try/catch` (network errors cause an unhandled rejection), no busy/disabled state while pending, and doesn't call `syncSessionState()` afterward.
12. **`#solve-button` ignores or leaves composer draft (`L1675-L1684`)**:
    - Clicking `Solve` leaves any existing text sitting in `#message` untouched (`clearComposer = false`), while `Debug Loop` / `Edge Cases` consume `#message` if non-empty.

### Markdown & Rendering Rough Edges
13. **Inline italic regex corrupts multiplication expressions (`L913`)**:
    - `/(^|[^*])\*([^*\n]+)\*/g` turns `a * b + c * d` outside backticks into italicized text (`a <em> b + c </em> d`).
14. **Streaming fenced code blocks jump on completion & missing basic Markdown features (`L918-L996`)**:
    - Unclosed ```` ``` ```` blocks during streaming render as plain paragraphs until the closing fence arrives.
    - Blockquotes, horizontal rules, links, and nested lists are unsupported.

### Layout, Visual & Accessibility Rough Edges
15. **Fixed `.topbar` height (`52px`) clips wrapped `.topbar-meta` pills on narrower screens (`L72`, `L108`)**:
    - `.topbar-meta` has `flex-wrap: wrap`, so long model names or narrow viewports cause the pills to wrap onto two lines and clip/overflow the fixed `52px` `.topbar`.
16. **Mobile (`<= 960px`) double-scroll trap (`L748-L755`)**:
    - Switching `body` to `overflow: auto` while keeping `.pane { min-height: 62vh; }` with internally scrolling `.conversation` and `.cards-feed` creates awkward nested scroll containers on mobile/tablet widths.
17. **Excessive vertical height for large `.test-badges` lists (`L645-L670`)**:
    - When `Edge Cases` runs 15–25+ tests, `.test-badges` expands into many rows, pushing the `Execution Alert`, `solution.py` / `test_solution.py` diffs, and `stdout` / `stderr` below the fold.
18. **Missing `:focus-visible` outlines and low contrast on muted text**:
    - `#problem-select:focus` and `#message:focus` set `outline: none` without a `:focus-visible` ring; buttons and `<summary>` elements rely solely on browser defaults or subtle border shifts.
    - `--text-muted: #6B7280` on `--bg: #0B0F17` / `--card: #111827` (~3.8–4.0:1) falls under WCAG AA 4.5:1 contrast for 11px–13px UI labels (`.empty-state`, `.task-meta`, `.intent-label`, `.target-pill.is-empty`).
19. **Missing ARIA / live-region semantics**:
    - `#cards`, `#health-badge`, `#target-indicator`, and `.copy-btn` status changes lack `aria-live` / `role="status"` announcements; `#challenge-toggle` doesn't set `aria-controls="challenge-drawer"`.
    - `target_required` SSE event isn't visually differentiated (e.g., as a focused guidance notice with clear action hint instead of a generic assistant bubble).
20. **External Google Fonts dependency (`L7-L9`)**:
    - `<link href="https://fonts.googleapis.com/...">` fails/blocks in offline/sandboxed environments (per Constraint 4, verify whether to keep with non-blocking fallback or remove if unnecessary; `font-sans`/`font-mono` already have strong system stacks).
21. **New execution cards prepend out of view when scrolled down (`L1406`)**:
    - `#cards` prepends new cards at the top, so if the user scrolled down inspecting an earlier card, new live runs appear off-screen above the scroll viewport.
