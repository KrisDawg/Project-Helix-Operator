# AGENTS.md — Helix Operator Architecture Reference

Phase 15 (Request Deduplicator) is complete. All fifteen phases implemented.

## Architecture overview

Twenty-two layers — every generated module must fit into exactly one:

| Layer # | Module | Purpose |
|---------|--------|---------|
| 1 | `src/schema.py` | Pydantic models for ActionResult, RiskLevel, ResultCode, Step, Job |
| 2 | `src/state_store.py` | Job state (PENDING, RUNNING, COMPLETED, FAILED), checkpoint/resume, JSONL persistence |
| 3 | `src/policy_engine.py` | Risk-based approval gates, per-tool allowlist/denylist, security validation |
| 4 | `src/planner.py` | LLM-driven task decomposition, dynamic replanning, skill matching |
| 5 | `src/executor.py` | Step execution, result marshalling, telemetry integration |
| 6 | `src/telemetry.py` | ActionResult logging to JSONL, console emit, structured audit trail |
| 7 | `src/browser_driver.py` | CDP/Playwright wrapper, page navigation, click/fill/submit, OCR integration |
| 8 | `src/desktop_driver.py` | Window management, keyboard/mouse I/O, OCR via pytesseract, accessibility hooks |
| 9 | `src/notifier.py` | Webhook dispatch, SMTP email alerts, event emitters (approval_required, job_failed) |
| 10 | `src/config_validator.py` | YAML config parsing, schema validation, environment variable fallbacks |
| 11 | `src/dashboard.py` | Uvicorn FastAPI web UI, job list, step details, live log streaming (SSE) |
| 12 | `src/scheduler.py` | Cron-like schedule management, recurring job queuing, timezone-aware execution |
| 13 | `src/watchdog.py` | Health monitoring, stale job detection, log rotation, alert dispatch |
| 14 | `src/operator.py` | Main entry point, scheduler loop, queue orchestration, signal handling |
| 15 | `src/job_queue.py` | Thread-safe job queue, concurrent execution pooling, priority scheduling |
| 16 | `src/rate_limiter.py` | Per-domain + global sliding-window rate limiting, configuration via YAML, configurable TTL |
| 17 | `src/circuit_breaker.py` | Three-state failure machine (CLOSED→OPEN→HALF_OPEN), persistent state, timeout-based recovery |
| 18 | `src/deduplicator.py` | Fingerprint-based request caching by (objective + priority), per-objective TTLs, JSONL persistence |
| 19 | `src/skill_runner.py` | Skill execution, sandbox isolation, result mapping to ActionResult |
| 20 | `src/ocr_driver.py` | Tesseract OCR wrapper, bounding box extraction, element matching |
| 21 | `src/runner.py` | Top-level orchestration (run, resume, approve_and_resume), dedup integration |
| 22 | `configs/` | YAML configuration trees (rate_limits, circuit_breaker, dedup, experiments, skills) |

## CLI commands

| Command | Purpose |
|---------|---------|
| `python -m src.schema` | Print schema (no-op; informational only) |
| `python -m src.state_store status` | Show job count by status |
| `python -m src.state_store load <job_id>` | Restore a job from disk and print it |
| `python -m src.policy_engine test-action <risk_level> <tool> [<domain>]` | Test approval logic |
| `python -m src.planner decompose "<objective>"` | Dry-run planner on an objective |
| `python -m src.executor run <step_json>` | Execute a single step (debug) |
| `python -m src.telemetry status` | Show action log file size and count |
| `python -m src.browser_driver screenshot` | Screenshot current page and save |
| `python -m src.desktop_driver ocr` | OCR the entire screen and print text |
| `python -m src.notifier test-webhook` | Send a test webhook to configured URL |
| `python -m src.config_validator validate <config_file>` | Validate YAML config syntax |
| `python -m src.dashboard start` | Start the dashboard on `HELIX_DASHBOARD_HOST:HELIX_DASHBOARD_PORT` |
| `python -m src.scheduler list` | Show all scheduled jobs and next run times |
| `python -m src.scheduler pause <schedule_id>` | Pause a schedule |
| `python -m src.scheduler resume <schedule_id>` | Resume a paused schedule |
| `python -m src.watchdog status` | Show health status and alert history |
| `python -m src.operator start` | Launch the operator (scheduler + queue + dashboard) |
| `python -m src.job_queue status` | Show queue length and concurrent job count |
| `python -m src.rate_limiter status` | Show per-domain and global request counts |
| `python -m src.rate_limiter clear` | Reset all rate limit counters |
| `python -m src.circuit_breaker status` | Show circuit states (CLOSED/OPEN/HALF_OPEN) per domain |
| `python -m src.circuit_breaker reset <domain>` | Force a circuit to CLOSED |
| `python -m src.deduplicator status` | Show cache size and age info |
| `python -m src.deduplicator clear` | Remove expired entries |
| `python -m src.deduplicator flush` | Remove all entries (hard reset) |
| `python -m src.skill_runner list` | Show available skills |
| `python -m src.ocr_driver extract-text` | Extract text from current screen |
| `python -m src.runner run "<objective>"` | Execute a single job end-to-end |

## Layer reference

### Layer 1 — Schema (`src/schema.py`, `src/schema.yaml`)
Foundation types: `ActionResult` (succeeded, detail, timestamp), `RiskLevel` (enum: NONE, LOW, MEDIUM, HIGH), `ResultCode` (enum: SUCCESS, BLOCKED, FAILED), `Step` (action, args, expected_result), `Job` (job_id, objective, steps, checkpoints).

### Layer 2 — State Store (`src/state_store.py`, `logs/jobs.jsonl`)
Job persistence and recovery. Status enum: PENDING, RUNNING, COMPLETED, FAILED, PAUSED, PENDING_APPROVAL. Implements `save()` (atomic JSONL append), `load(job_id)` (JSONL scan), `resume(job_id)` (from checkpoint). Thread-safe via `threading.Lock()`. Updates JSONL checkpoint after every step completes. Supports resume from any checkpoint.

### Layer 3 — Policy Engine (`src/policy_engine.py`, `configs/policy.yaml`)
Authorization and safety validation. Pipeline (in order): Risk-based approval gates (NONE=auto, LOW=audit, MEDIUM/HIGH=approval), Rate limit check, Circuit breaker check. Returns `ResultCode.BLOCKED` if any layer rejects. Approval state persisted in `logs/approvals.jsonl`. Per-tool allowlist/denylist. Per-domain risk overrides. Second approval grant for MEDIUM+ risk actions.

### Layer 4 — Planner (`src/planner.py`, `configs/experiments/`)
LLM-driven task decomposition via OpenAI API. Input: objective string. Output: `Job` with ordered steps. Each step includes: action (e.g., "navigate", "click"), args, expected_result, and confidence_score. Dynamic replanning after failed steps (up to `HELIX_MAX_REPLANS` cycles). Skill templates loaded from `configs/skills/` directory. Replan triggers: ExecutionError, policy rejection, or manual request.

### Layer 5 — Executor (`src/executor.py`)
Sequential step execution and result marshalling. For each step: acquire executor type (browser / desktop / http), call execute_action(), record ActionResult, checkpoint. If step fails: replan (if count < max) or fail job. Implements backoff via exponential retry (base 2, up to `HELIX_MAX_RETRIES`). Timeout per step: `HELIX_STEP_TIMEOUT` seconds. Returns final `Job`.

### Layer 6 — Telemetry (`src/telemetry.py`, `logs/actions.jsonl`)
Immutable structured action log. Every `ActionResult` appended as JSONL. Console emit: "[timestamp] [level] action | tool=X risk=Y result=Z | detail". Rotation: auto-archive when `logs/actions.jsonl` exceeds size limit. No deletion; audit trail is permanent. Used for compliance and incident reconstruction.

### Layer 7 — Browser Driver (`src/browser_driver.py`)
CDP or Playwright wrapper for web automation. Methods: `navigate(url, timeout)`, `click(selector)`, `fill(selector, text)`, `submit(selector)`, `screenshot()`. Supports shadow DOM, iframes, and accessibility tree traversal. Integrates OCR for image-based element targeting. Page events (navigation, dialog) are monitored. Timeout: `HELIX_NAV_TIMEOUT_MS` for navigation, `HELIX_ACT_TIMEOUT_MS` for actions.

### Layer 8 — Desktop Driver (`src/desktop_driver.py`)
Window and input management via Win32/X11 APIs. Methods: `focus_window(title)`, `type_keys(sequence)`, `mouse_click(x, y)`, `mouse_drag(x1, y1, x2, y2)`, `screenshot()`. OCR via `pytesseract` (Tesseract 5.x): returns bounding boxes and raw text. Accessibility APIs: enumerate window hierarchy, extract alt text. Platform abstraction: Windows (ctypes/pyautogui) and Linux (xdotool).

### Layer 9 — Notifier (`src/notifier.py`, `configs/notifier.yaml`)
Event-driven alerting. Webhook dispatch to `HELIX_WEBHOOK_URL` (HTTP POST, body=JSON, header X-Helix-Signature=HMAC-SHA256). SMTP email to `HELIX_SMTP_TO` via `HELIX_SMTP_HOST:HELIX_SMTP_PORT` with optional auth. Event emitters: `approval_required_event()` (HIGH-risk action pending), `approval_granted_event()`, `job_failed_event()` (job entered FAILED status), `job_completed_event()`. All events logged to telemetry.

### Layer 10 — Config Validator (`src/config_validator.py`)
YAML schema enforcement. Patterns: load from `configs/<feature>.yaml`; env var fallback `HELIX_<FEATURE>_<PARAM>`. Type checking: int, str, bool, list, dict. Validation rules per config: rate_limits (DomainLimit schema), circuit_breaker (CircuitConfig schema), policy (Tool/Domain schema). Raises `ConfigError` on schema mismatch. Re-read on demand via `reload()`.

### Layer 11 — Dashboard (`src/dashboard.py`, `logs/dashboard_events.jsonl`)
Web UI for job monitoring and manual intervention. FastAPI + Uvicorn on `HELIX_DASHBOARD_HOST:HELIX_DASHBOARD_PORT`. Endpoints: `GET /jobs` (list all jobs), `GET /jobs/<job_id>` (detail), `POST /jobs/<job_id>/approve` (grant approval), `GET /jobs/<job_id>/log` (Server-Sent Events stream). Live log streaming via SSE (no polling). CORS disabled (localhost-only). Responsive HTML5 UI with dark mode.

### Layer 12 — Scheduler (`src/scheduler.py`, `logs/schedules.jsonl`)
Recurring job orchestration. Cron-like expressions (daily, hourly, weekly, etc.). Data: `ScheduleEntry` (schedule_id, objective, cron_expr, next_run, timezone, enabled). Polling every `HELIX_SCHEDULER_POLL` seconds to identify due schedules. On due: creates new `Job` and enqueues to job queue. Skips if previous instance still running. Timezones: pytz, defaults to UTC. Pause/resume per schedule. Persisted to JSONL with atomic writes.

### Layer 13 — Watchdog (`src/watchdog.py`, `logs/watchdog_events.jsonl`)
Health monitoring and alerting. Polling every `HELIX_WATCHDOG_POLL` seconds. Checks: (1) Stale jobs (active for > `HELIX_WATCHDOG_JOB_STALE_SECONDS`), (2) Overdue schedules (past next_run by > `HELIX_WATCHDOG_SCHED_OVERDUE_SECONDS`), (3) Log directory size (warnings at `HELIX_WATCHDOG_LOG_MAX_MB`), (4) Executor/queue thread health. On issue: alert via notifier. Results persisted to JSONL. Dashboard exposes status endpoint.

### Layer 14 — Operator (`src/operator.py`)
Main orchestrator and entry point. Manages three concurrent subsystems: (1) Scheduler loop (check schedules, enqueue), (2) Queue loop (run jobs), (3) Watchdog loop (health checks). HTTP dashboard server (Uvicorn). Signal handlers for graceful shutdown (SIGTERM). Config reload on SIGHUP. Process ID lock (`logs/operator.pid`) prevents duplicate instances. Logs all events to telemetry.

### Layer 15 — Job Queue (`src/job_queue.py`, `logs/queue.jsonl`)
Thread-safe concurrent job execution. Data structure: `Queue[Job]` with max size = `HELIX_QUEUE_MAX_CONCURRENT`. Worker threads: one per slot, polling every `HELIX_QUEUE_POLL` seconds. FIFO + priority: high-priority jobs move to front. State transitions: PENDING → RUNNING → (COMPLETED or FAILED). Atomic checkpoint after each status change. No job loss on restart (all state in JSONL).

### Layer 16 — Rate Limiter (`src/rate_limiter.py`, `configs/rate_limits.yaml`, `logs/rate_limit_state.jsonl`)
Per-domain and global sliding-window rate limiting to prevent runaway execution. Per-domain config: `max_requests` (default 60), `window_seconds` (default 60). Global config: `max_requests` (default 300), `window_seconds` (default 60). Sliding window: deque of request timestamps, auto-evict old ones. Atomicity: both domain and global windows acquired under single lock; on global breach, domain increment rolled back. Integration: called from policy_engine before executor. On breach: raises `RateLimitExceeded` → `ResultCode.BLOCKED`. CLI: `status`, `clear`.

### Layer 17 — Circuit Breaker (`src/circuit_breaker.py`, `configs/circuit_breaker.yaml`, `logs/circuit_breaker_state.json`)
Three-state failure machine (CLOSED → OPEN → HALF_OPEN) to fail-fast repeated failures to a domain. Per-domain config: failure threshold (default 5), recovery timeout (default 60s), half-open probe limit (default 1). State machine: CLOSED (normal), OPEN (rejecting), HALF_OPEN (probing). Transitions: CLOSED → OPEN on threshold exceeded; OPEN → HALF_OPEN on timeout; HALF_OPEN → CLOSED on success or back to OPEN on failure. Persistence: state saved to JSON; auto-loaded on reload(). Integration: called from policy_engine after rate limiter. On breach: raises `CircuitBreakerOpen` → `ResultCode.BLOCKED`. CLI: `status`, `reset`.

### Layer 18 — Request Deduplicator (`src/deduplicator.py`, `configs/dedup.yaml`, `logs/dedup_cache.jsonl`)
Fingerprint-based caching for idempotency. Fingerprint: `sha256(objective.lower() | priority.lower())`. Cache entry: fingerprint, objective, result (dict), cached_at (unix timestamp), ttl_seconds. Per-objective-pattern TTL overrides via YAML (default 3600s). On check_and_cache(objective, priority, result): if fingerprint exists and not expired, raise `DuplicateRequest`; otherwise cache result. Persistence: JSONL format (one entry per line), auto-loaded on init. Thread-safe: single lock guards both memory and file I/O. Integration: called from runner.run() before plan() to detect duplicate submissions. CLI: `status`, `clear`, `flush`.

### Layer 19 — Skill Runner (`src/skill_runner.py`, `configs/skills/`)
Templated workflow execution for recurring jobs. Each skill: `.yaml` file with name, description, parameters (schema), steps (LLM-generated or hardcoded). Execution: parameter validation, step sequence execution, result aggregation to ActionResult. Sandbox isolation: each skill run in own process (optional). Used by planner for skill matching (fuzzy search on description). Results: success/failure, detail message, evidence (logs/screenshots).

### Layer 20 — OCR Driver (`src/ocr_driver.py`)
Tesseract wrapper for text extraction and element localization. Input: screenshot or window region. Output: extracted text, bounding boxes (x, y, w, h, confidence). Preprocessing: grayscale, contrast boost (optional). Multi-language support via Tesseract training data. Used by browser driver for image-based element targeting (match text in screenshot to on-page element). Returns results as `OCRResult` (text, boxes).

### Layer 21 — Runner (`src/runner.py`)
Top-level orchestration entry point. Three functions: (1) `run(objective, executor_fn, priority)` — plan + execute end-to-end, dedup check before planning; (2) `resume(job_id, executor_fn)` — continue FAILED or PAUSED job from last checkpoint; (3) `approve_and_resume(job_id, executor_fn)` — grant approval for PENDING_APPROVAL step, then resume. All return final `Job`. Dedup integration: check_and_cache(objective, priority) called before plan(); if DuplicateRequest raised, return cached job. After execute(), cache result for future duplicates.

### Layer 22 — Configurations (`configs/`)
YAML configuration trees: `rate_limits.yaml` (per-domain + global request caps), `circuit_breaker.yaml` (per-domain thresholds and timeouts), `dedup.yaml` (default TTL and objective patterns), `policy.yaml` (approval gates), `experiments/` (feature flags), `skills/` (workflow templates). Pattern: global defaults + per-domain overrides. Env var fallback: `HELIX_<FEATURE>_<PARAM>`. Validation on load via ConfigValidator. Reloadable at runtime (SIGHUP).

## Integration constraints

1. **Atomicity**: All shared state operations must acquire lock before reading and writing (Layers 2, 15, 16, 17, 18).
2. **Immutability**: Telemetry (Layer 6), audit trail (Layer 4 approvals) are append-only; never delete.
3. **Checkpointing**: After every state change (job status, step completion, schedule execution), persist to JSONL (Layers 2, 12, 15, 18).
4. **Error handling**: Exceptions in any executor layer (5, 7, 8, 19, 20) must be caught, logged to telemetry, and converted to `ActionResult` with `succeeded=False` and appropriate `ResultCode`.
5. **Graceful shutdown**: All loops (scheduler, queue, watchdog) must check `_shutdown_event` and exit cleanly on signal.
6. **Configuration precedence**: YAML file (highest) → environment variable → hard-coded default (lowest).
7. **Timeouts**: Every I/O operation (network, file, subprocess) must have a timeout; no indefinite waits.
