# Project Helix Operator — Agent Instructions

A build plan for a semi-autonomous Windows desktop operator that combines LLM planning with deterministic tool execution.

## Project state

Phase 15 (Request Deduplicator) is complete. All fifteen phases implemented. Language: **Python 3.11+**.

| Command | Purpose |
|---------|---------|
| `pip install -r requirements.txt` | Install dependencies |
| `playwright install chromium` | Install browser binaries |
| `pytest` | Run all unit tests |
| `python demo.py` | Run the demo workflow (opens example.com, logs result) |
| `python -m src.runner run "<objective>"` | Plan and run a new job via CLI |
| `python -m src.runner resume <job_id>` | Resume a checkpointed job |
| `python -m src.runner approve <job_id>` | Grant first approval for a high-risk gate |
| `python -m src.runner confirm <job_id>` | Grant second approval for a payment/legal/deletion gate |
| `python -m src.metrics` | Print weekly metrics report from logs/ |
| `python -m src.metrics --record-top10-regression true --record-source ci` | Persist top-10 regression gate result for readiness/report/dashboard |
| `python -m src.metrics --readiness` | Print release-readiness status (NO when top-10 regression state is unknown) |
| `python -m src.metrics --readiness --top10-regression-passed true --fail-on-not-ready` | CI-friendly readiness check (exit 1 when not ready) |
| `python -m src.audit export` | Export HMAC-signed audit bundle to logs/audit/ |
| `python -m src.audit verify <bundle.zip>` | Verify integrity of an audit bundle |
| `python -m src.incident declare` | Stop all active jobs and export evidence (incident protocol) |
| `python -m src.incident status` | Print currently active jobs |
| `python -m src.memory_store` | Print all task memory records |
| `python -m src.experiment_tracker report` | Print per-variant results for all experiments |
| `python -m src.experiment_tracker report --experiment <name>` | Report on a single experiment |
| `python -m src.reporter` | Generate weekly Markdown report to logs/reports/ |
| `python -m src.reporter --out <path>` | Generate weekly report to a custom path |
| `uvicorn src.dashboard:app --reload --port 8765` | Start the operator dashboard HTTP server |
| `python -m src.dashboard` | Start the dashboard without reload (production mode) |
| `python -m src.skill_runner <skill_name> [key=value ...]` | Run a named skill, recording memory and experiment outcomes |
| `python -c "from src.skills import SkillRegistry; r=SkillRegistry(); print(r.list())"` | List available skill templates |
| `python -m src.notifier test` | Send a TEST_PING to all configured notification channels |
| `python -m src.notifier status` | Show which notification channels are currently active |
| `python -m src.scheduler list` | List all schedules and their next-run times |
| `python -m src.scheduler start` | Start the scheduler daemon (blocking; Ctrl-C to stop) |
| `python -m src.scheduler run-now <name>` | Fire one schedule immediately, bypassing the timer |
| `python -m src.scheduler reset <name>` | Clear persisted state for a schedule |
| `python -m src.watchdog status` | Run all health checks once and print results |
| `python -m src.watchdog start` | Start the watchdog daemon (blocking; Ctrl-C to stop) |
| `python -m src.watchdog reset` | Clear persisted watchdog check state |
| `python -m src.operator start` | Start all background services (scheduler + watchdog + dashboard) |
| `python -m src.operator start --no-dashboard` | Start scheduler + watchdog without the HTTP dashboard |
| `python -m src.operator status` | Show running services, PID state, and watchdog health checks |
| `python -m src.operator validate` | Validate all YAML configs and exit (0 = ok, 1 = errors) |
| `python -m src.operator stop` | Send SIGTERM to a running operator instance |
| `python -m src.config_validator` | Validate all YAML configs (standalone) |
| `python -m src.job_queue list` | List all queue entries with priority and status |
| `python -m src.job_queue enqueue "<objective>"` | Add a job to the queue (default priority: medium) |
| `python -m src.job_queue enqueue "<objective>" --priority high` | Enqueue with explicit priority |
| `python -m src.job_queue cancel <entry_id>` | Cancel a queued (not yet started) entry |
| `python -m src.job_queue clear` | Remove all queued (not yet started) entries |
| `python -m src.job_queue stats` | Show queue counts by status |
| `python -m src.job_queue start` | Start the queue worker daemon (blocking; Ctrl-C to stop) |
| `python -m src.rate_limiter status` | Show current in-window request counts per domain |
| `python -m src.rate_limiter limits` | Show all configured per-domain and global limits |
| `python -m src.rate_limiter reset` | Clear all sliding-window counters |
| `python -m src.circuit_breaker status` | Show current circuit states (CLOSED/OPEN/HALF_OPEN) per domain |
| `python -m src.circuit_breaker limits` | Show configured failure thresholds and recovery timeouts |
| `python -m src.circuit_breaker reset` | Reset all circuits to CLOSED |
| `python -m src.circuit_breaker reset <domain>` | Reset one domain's circuit to CLOSED |
| `python -m src.deduplicator status` | Show dedup cache size and active TTL horizon |
| `python -m src.deduplicator clear` | Remove expired dedup cache entries |
| `python -m src.deduplicator flush` | Clear all dedup cache entries |
| `python -m src.completion_scorecard` | Compute weighted professional completion score from repository evidence |
| `python -m src.terminal_assistant` | Start plain-language terminal assistant that maps requests to safe Helix CLI commands |
| `python -m src.terminal_assistant --agentic` | Start agentic terminal assistant with conversational replies and planner-driven desktop/browser objectives |

Copy `.env.example` → `.env` and fill in `OPENAI_API_KEY` before using the planner with LLM decomposition.

## Key documents (read before coding)

| File | Purpose |
|------|---------|
| [00-Quickstart.md](00-Quickstart.md) | First-day setup checklist and pitfalls |
| [01-Vision-and-Scope.md](01-Vision-and-Scope.md) | In-scope / out-of-scope boundaries |
| [02-System-Architecture.md](02-System-Architecture.md) | Layered architecture and core modules |
| [03-Agent-Protocols.md](03-Agent-Protocols.md) | Task intake, planning, gating, recovery, completion protocols |
| [04-Safety-and-Governance.md](04-Safety-and-Governance.md) | Security baseline, policy guardrails, logging requirements |
| [05-Execution-Roadmap.md](05-Execution-Roadmap.md) | Phased milestones and exit criteria |
| [06-Experiment-Backlog.md](06-Experiment-Backlog.md) | Tracked experiments with hypothesis and metric |
| [07-Daily-Workflow.md](07-Daily-Workflow.md) | Operator build loop and review cadence |
| [08-Metrics-and-Evaluation.md](08-Metrics-and-Evaluation.md) | Quality gates, test strategy, reporting format |
| [docs/threat-model.md](../docs/threat-model.md) | STRIDE threat model — review before adding new executors |
| [docs/runbooks/incident-response.md](../docs/runbooks/incident-response.md) | 5-step incident protocol with CLI commands |
| [docs/runbooks/operator-daily.md](../docs/runbooks/operator-daily.md) | Daily workflow checklist and approval procedures |
| [configs/experiments/](../configs/experiments/) | YAML definitions for the four backlog experiments |

## Architecture at a glance

Twenty-two layers — every generated module must fit into exactly one:

1. **Planner** (`src/planner.py`) — LLM decomposes intent into risk-labelled steps; dynamic replan on failure
2. **Policy Engine** (`src/policy_engine.py`) — allowlist/denylist, single and two-step approval enforcement
3. **Executor** (`src/executor.py`, `src/browser_driver.py`, `src/desktop_driver.py`, `src/ocr_driver.py`) — centralized step execution (retry/timeout) plus stateless tool adapters
4. **Observer** (`src/telemetry.py`) — logs, screenshots, action result schema
5. **Memory** (`src/state_store.py`, `src/metrics.py`) — job state, checkpoints, metrics
6. **Runner** (`src/runner.py`) — orchestrator: run, resume, approve, confirm; integrates request dedup before planning
7. **Autonomy** (`src/replanner.py`, `src/skills.py`, `configs/skills/`) — dynamic replan; parameterised skill templates
8. **Governance** (`src/audit.py`, `src/incident.py`) — HMAC-signed audit export; incident response protocol
9. **Experiment Engine** (`src/experiment_tracker.py`, `configs/experiments/`) — A/B variant tracking; per-experiment outcome stats
10. **Persistent Memory** (`src/memory_store.py`) — task outcome store; keyword-similarity lookup for informed replanning
11. **Reporter** (`src/reporter.py`) — weekly Markdown report: metrics + top failures + corrective actions + next experiments
12. **Dashboard** (`src/dashboard.py`) — FastAPI read-only HTTP API: jobs, metrics, memory, experiments, and latest report; `GET /health` for liveness
13. **Skill Runner** (`src/skill_runner.py`) — single entry point for skill execution: injects memory hints, auto-tags experiments, records outcomes to memory store and experiment tracker; closes the skill → experiment → memory feedback loop
14. **Notifier** (`src/notifier.py`) — pluggable event dispatch: file sink (always active), webhook (`HELIX_WEBHOOK_URL`), SMTP email (`HELIX_SMTP_HOST`); fires on quality gate violations, incidents, approval gates, and job failures; HMAC-SHA256 signed webhook payloads via `HELIX_WEBHOOK_SECRET`
15. **Scheduler** (`src/scheduler.py`, `configs/schedules/`) — cron-style recurring skill execution; YAML schedule definitions support `interval_seconds` or `time_of_day` (UTC); persists per-schedule run state in `logs/schedule_state/`; fires notifier alerts on job failure; background daemon via `Scheduler.start(block=False)`
16. **Watchdog** (`src/watchdog.py`) — health monitor daemon; four named checks: `stale_jobs`, `missed_schedules`, `log_disk_usage`, `notification_sink`; fires notifier alerts only on status *transitions* (OK→degraded or recovered) to prevent alert storms; persists check state in `logs/watchdog_state.json`; background daemon via `Watchdog.start(block=False)`
17. **Config Validator** (`src/config_validator.py`) — startup guard that validates every YAML file under `configs/skills/`, `configs/experiments/`, and `configs/schedules/` against their Pydantic schemas; `assert_valid()` prints a grouped error report and raises `SystemExit(1)` on any failure; standalone CLI via `python -m src.config_validator`
18. **Operator Launcher** (`src/operator.py`) — single production entry point; calls `assert_valid()` first, then checks a PID lock (`logs/operator.pid`) to prevent duplicate instances, starts Scheduler + Watchdog + Job Queue Worker as co-daemons, optionally starts the Dashboard via uvicorn; handles graceful shutdown on SIGINT/SIGTERM; cross-platform process-liveness check via `OpenProcess` on Windows and `os.kill(0)` on POSIX; CLI: `start`, `stop`, `status`, `validate`
19. **Job Queue** (`src/job_queue.py`, `logs/queue.jsonl`) — priority-ordered, persisted submission queue decoupling job submission from execution; three priority levels (HIGH=1, MEDIUM=2, LOW=3); FIFO within same priority; `JobQueueWorker` background thread with configurable concurrency cap (`HELIX_QUEUE_MAX_CONCURRENT`, default 2); queue survives process restarts via `logs/queue.jsonl` JSONL persistence; CLI: `enqueue`, `cancel`, `clear`, `list`, `stats`, `start`
20. **Rate Limiter** (`src/rate_limiter.py`, `configs/rate_limits.yaml`) — thread-safe sliding-window throttle engine; per-domain caps with subdomain suffix-matching plus a global cross-domain cap; all limits configurable via `configs/rate_limits.yaml` overrides or env vars (`HELIX_RATE_DEFAULT_REQUESTS`, `HELIX_RATE_GLOBAL_REQUESTS`, etc.); integrated into `policy_engine.validate_with_rate_limit()` — rate-limit breaches map to `ResultCode.BLOCKED` before the action reaches any executor; domain and global window counters roll back atomically to prevent double-counting on global-cap breach; CLI: `status`, `limits`, `reset`
21. **Circuit Breaker** (`src/circuit_breaker.py`, `configs/circuit_breaker.yaml`) — per-domain three-state failure machine (CLOSED → OPEN → HALF_OPEN → CLOSED); trips after `HELIX_CB_FAILURE_THRESHOLD` consecutive failures; stays OPEN for `HELIX_CB_RECOVERY_TIMEOUT`s then allows one probe; heals on success, re-opens on probe failure; integrated into `policy_engine.validate_with_circuit_breaker()` — checked after rate limiter, breaches map to `ResultCode.BLOCKED`; optional JSON state persistence across restarts (`HELIX_CB_PERSIST`); subdomain suffix-matching; thread-safe; CLI: `status`, `limits`, `reset [domain]`
22. **Request Deduplicator** (`src/deduplicator.py`, `configs/dedup.yaml`, `logs/dedup_cache.jsonl`) — fingerprint-based idempotency cache keyed by `(objective + priority)` with per-objective TTL overrides; integrated in `runner.run()` to return cached results for duplicate recent requests; thread-safe JSONL persistence; CLI: `status`, `clear`, `flush`

## Guiding principles (enforce in all code)

- **Safety before autonomy** — policy check must precede every executor call
- **Deterministic execution before broad intelligence** — prefer scripted paths over open-ended agent loops
- **Local-first and auditable** — every action must be logged with timestamp, actor, tool, result, and evidence path
- **Human-on-the-loop** — high-risk actions require explicit approval; never auto-execute payment, legal, or account-deletion flows

## Risk classification (from [03-Agent-Protocols.md](03-Agent-Protocols.md))

| Risk level | Execution rule |
|-----------|----------------|
| Low | Execute automatically |
| Medium | Execute, write checkpoint log |
| High | Block, request explicit human approval |

Payments, legal submissions, account deletion, and unknown domains are **always high-risk**.

## Coding conventions

- Repo structure: `src/`, `tests/`, `configs/`, `logs/`
- Secrets live in a vault or `.env` file — never committed to source control
- Tool adapters must be **stateless** — no side effects beyond the action result
- All tool outputs normalized to a shared action result schema (see [02-System-Architecture.md](02-System-Architecture.md))
- Use strict timeout and retry policies per tool (see Protocol D in [03-Agent-Protocols.md](03-Agent-Protocols.md))
- Primary language: **Python 3.11+**

## Testing requirements (from [08-Metrics-and-Evaluation.md](08-Metrics-and-Evaluation.md))

1. Unit tests for policy and planning transforms
2. Integration tests per executor adapter
3. End-to-end replay tests with recorded fixtures
4. Chaos tests for delayed UI load and modal interruptions

Do not deploy if weekly task success rate drops more than 5% or if high-risk gating false negatives are nonzero.

## Out-of-scope — never implement

- Credential harvesting or stealth operation
- Bypassing platform terms of service, training, or attestation systems
- Unsupervised financial, legal, or account-deletion actions
- Direct unrestricted shell execution (use an allowlisted command set only)
