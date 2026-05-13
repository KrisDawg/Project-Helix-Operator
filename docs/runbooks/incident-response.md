# Runbook — Incident Response

**For:** Helix Operator on-call / security team  
**Trigger:** Suspected breach, runaway automation, unexpected high-risk execution, or any anomaly in `logs/actions.jsonl`.

---

## Quick reference

```powershell
# Immediately stop all active jobs and export evidence
python -m src.incident declare --reason "suspected breach"

# Check which jobs are currently active
python -m src.incident status

# Export audit bundle without stopping jobs
python -m src.incident export-only

# Verify a previously exported bundle
python -m src.audit verify logs/audit/<bundle>.zip
```

---

## Step-by-step protocol

### Step 1 — Stop all active jobs

Run the incident declare command.  This pauses every running/pending job and checkpoints state so it can be resumed after root-cause analysis.

```powershell
python -m src.incident declare --reason "<brief description>"
```

Expected output: JSON summary listing stopped job IDs and audit bundle path.

**If the process is unresponsive:** Kill it with `Stop-Process -Name python -Force` from an elevated PowerShell prompt.

---

### Step 2 — Revoke active tokens  *(manual)*

1. Rotate `OPENAI_API_KEY` in the secrets vault.
2. Update `.env` with the new key.
3. If the automation was acting on behalf of a web application, revoke session cookies / API tokens for that service.
4. Document revocation timestamp in the incident log (`logs/incidents.jsonl`).

---

### Step 3 — Export and secure the evidence

The `declare` command exports a HMAC-signed audit bundle automatically.  Copy the bundle to an immutable storage location (e.g., an S3 bucket with object lock, a read-only network share) immediately.

```powershell
# Verify the bundle is intact before moving it
python -m src.audit verify logs/audit/<bundle>.zip

# Copy to secure location
Copy-Item logs/audit/<bundle>.zip \\secure-share\helix-evidence\
```

---

### Step 4 — Root-cause analysis  *(manual)*

1. Open `logs/audit/<bundle>.zip` and read `actions.jsonl`.
2. Identify the first anomalous action (unexpected actor, tool, or result).
3. Correlate with `logs/jobs/<job_id>.json` to find the originating objective.
4. Determine whether the cause was: LLM hallucination, prompt injection, policy gap, or operator error.
5. Document findings in `docs/incident-<date>.md`.

---

### Step 5 — Add prevention rule before restart

Before resuming any job or accepting new objectives:

1. Update `src/policy_engine.py`:
   - Add new keywords to `_HIGH_RISK_KEYWORDS` if an action slipped through classification.
   - Add new domains to the deny-by-default list if an unexpected domain was accessed.
2. Add a test in `tests/test_policy_engine.py` that asserts the new rule blocks the attack vector.
3. Run `pytest tests/test_policy_engine.py` — must pass before restart.
4. Record the prevention rule in `docs/threat-model.md` → "Prevention rules added after incidents" table.

---

### Resuming after incident clearance

```powershell
# Resume a specific paused job (after root cause is resolved)
python -m src.runner resume <job_id>

# Or discard the job and start fresh
# (just don't call resume — the checkpoint remains in logs/jobs/ for audit)
```

---

## Escalation contacts

> Fill in before production deployment.

| Role | Contact |
|------|---------|
| Security lead | *(TBD)* |
| Platform owner | *(TBD)* |
| On-call engineer | *(TBD)* |
