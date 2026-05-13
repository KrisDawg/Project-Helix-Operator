# Runbook — Operator Daily Workflow

**For:** Helix Operator developer / daily driver  
**Cadence:** Before starting work each day and after completing each session.

---

## Morning checklist

```powershell
# 1. Pull latest code and install any new dependencies
git pull
pip install -r requirements.txt

# 2. Run the full test suite — zero failures required before any new work
pytest --tb=short -q

# 3. Check for active/stuck jobs from a previous session
python -m src.incident status

# 4. Review yesterday's action log
Get-Content logs\actions.jsonl | Select-Object -Last 20

# 5. Print weekly metrics report
python -m src.metrics
```

---

## Running a new job

```powershell
# With LLM planning (requires OPENAI_API_KEY in .env)
python -m src.runner run "Open example.com and read the page heading"

# Using a skill template (no LLM needed for decomposition)
python -c "
from src.skills import SkillRegistry
from src.planner import execute
from src.browser_driver import BrowserDriver

r = SkillRegistry()
job = r.instantiate('open-url-screenshot', {'url': 'https://example.com'})
print('Job ID:', job.job_id)
"
```

---

## Handling approval gates

When a job pauses at an approval gate, the CLI prints the job ID and blocked step.

```powershell
# Standard high-risk step (one approval required)
python -m src.runner approve <job_id>

# Payment / legal / account-deletion step (two approvals required)
# First approval — you
python -m src.runner approve <job_id>
# Second approval — a second operator must run:
python -m src.runner confirm <job_id>
```

---

## Reviewing and resuming failed jobs

```powershell
# List all job checkpoints
Get-ChildItem logs\jobs\

# Read a specific job's state
Get-Content logs\jobs\<job_id>.json

# Resume from last checkpoint (dynamic replanning will trigger if enabled)
python -m src.runner resume <job_id>
```

---

## End-of-day checklist

```powershell
# 1. Export a signed audit bundle for the day's activity
python -m src.audit export

# 2. Run tests one final time
pytest --tb=short -q

# 3. Verify no active jobs are still running
python -m src.incident status

# 4. Commit code changes (never commit .env or logs/)
git status
git add src/ tests/ configs/ docs/
git commit -m "chore: end-of-day commit"
```

---

## Quality gates (from 08-Metrics-and-Evaluation.md)

Run `python -m src.metrics` to see current metrics.  **Do not deploy** if:

- Weekly task success rate drops more than 5% compared to the prior week.
- Any `high_risk_false_negatives` are nonzero (a HIGH-risk action executed without approval).

---

## Key environment variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `OPENAI_API_KEY` | LLM planning | required for `runner run` |
| `HELIX_REQUIRE_APPROVAL` | Enable approval gates | `true` |
| `HELIX_MAX_RETRIES` | Protocol D retry limit | `2` |
| `HELIX_MAX_REPLANS` | Dynamic replan cycles | `2` |
| `HELIX_AUDIT_SECRET` | HMAC key for audit bundles | warn if unset |
| `TESSERACT_CMD` | Path to tesseract.exe | system PATH |
| `HELIX_LOG_DIR` | Log output directory | `logs/` |
