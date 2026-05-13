# Threat Model — Project Helix Operator

**Version:** 1.0  
**Date:** 2026-05-07  
**Methodology:** STRIDE (Spoofing, Tampering, Repudiation, Information Disclosure, Denial of Service, Elevation of Privilege)  
**Scope:** All modules in `src/`; Windows host running the operator; downstream web applications automated by the browser driver.

---

## System overview

```
Human Operator
     │  CLI / approve
     ▼
 src/runner.py  ─────────────── src/planner.py
                                      │  LLM call
                                      ▼
                               OpenAI API (external)
                                      │
                               src/policy_engine.py
                                      │
                     ┌────────────────┼──────────────────┐
                     ▼                ▼                   ▼
              browser_driver    desktop_driver       ocr_driver
              (Playwright)      (pyautogui)          (Tesseract)
                     │
             Target Web Apps
                     │
              src/telemetry.py  ──►  logs/actions.jsonl
              src/state_store.py ──► logs/jobs/<id>.json
              src/audit.py       ──► logs/audit/*.zip
```

**Trust boundary:** Everything inside the Windows host running the operator is within the trust boundary.  The OpenAI API and target web applications are outside it.

---

## Assets

| Asset | Sensitivity |
|-------|-------------|
| `OPENAI_API_KEY` | Critical — allows LLM calls billed to the key owner |
| `HELIX_AUDIT_SECRET` | High — compromise allows undetected log tampering |
| `.env` file | High — contains all secrets |
| `logs/actions.jsonl` | Medium — contains operator activity evidence |
| `logs/jobs/<id>.json` | Medium — contains objective and step details |
| Target application sessions | High — browser automation acts with operator privileges |
| Approved job state | High — forging approval unlocks high-risk execution |

---

## STRIDE Analysis

### S — Spoofing

| ID | Threat | Component | Mitigation |
|----|--------|-----------|------------|
| S-01 | Attacker forges an `actor="human-operator"` record in the action log to fake approvals | `telemetry.py` | HMAC-signed audit bundles (`audit.py`) detect post-hoc forgery. Log file access should be restricted to the operator account. |
| S-02 | LLM prompt injection causes the planner to generate malicious steps pretending to be low-risk | `planner.py` / OpenAI | Policy engine re-classifies every step independently; planner-assigned risk labels are overridden by `classify_risk()`. |
| S-03 | Attacker modifies a job checkpoint JSON to set `risk_level="low"` on a payment step | `state_store.py` | `classify_risk()` in the policy engine is authoritative; the stored risk label is advisory. Checkpoints should be write-protected outside the operator process. |

### T — Tampering

| ID | Threat | Component | Mitigation |
|----|--------|-----------|------------|
| T-01 | Attacker modifies `logs/actions.jsonl` to cover malicious activity | `telemetry.py` | `audit.py` export_bundle() captures SHA-256 hash and HMAC signature. Any post-export modification is detectable by `verify_bundle()`. |
| T-02 | Attacker replaces a skill YAML template with a malicious workflow | `skills.py` | Skill templates are loaded from `configs/skills/` — restrict write access to this directory. YAML files should be committed to source control and diffed in code review. |
| T-03 | LLM response is intercepted (MITM) and replaced with a malicious plan | `planner.py` | Use HTTPS for all OpenAI calls (enforced by the `openai` SDK). Pin the model to a known version via `HELIX_PLANNER_MODEL`. |

### R — Repudiation

| ID | Threat | Component | Mitigation |
|----|--------|-----------|------------|
| R-01 | Operator denies approving a high-risk step | `runner.py` | Every approval call writes a timestamped `ActionResult` with `actor="human-operator"` to the append-only log. Audit bundles provide non-repudiation evidence. |
| R-02 | Automated step execution is not attributable to a specific job | `telemetry.py` | Each `ActionResult` includes `actor`, `action`, `tool`, and `timestamp`. Job IDs are recorded in the step context. |

### I — Information Disclosure

| ID | Threat | Component | Mitigation |
|----|--------|-----------|------------|
| I-01 | `OPENAI_API_KEY` or other secrets leak into the action log | `telemetry.py` | `ActionResult.detail` should never include raw secrets. Objective text from the user is logged — operators must not include secrets in objectives. |
| I-02 | Screenshot evidence paths expose sensitive form data captured by OCR | `ocr_driver.py` | Evidence screenshots are stored locally in `logs/evidence/`. Restrict filesystem access to the operator account. |
| I-03 | LLM receives sensitive workflow objectives | `planner.py` | The objective string is sent to OpenAI; operators must not include PII or credentials in objectives. Consider a local model (`HELIX_PLANNER_MODEL`) for sensitive deployments. |
| I-04 | Job checkpoint JSON files are readable by other users on the same host | `state_store.py` | `logs/jobs/` should be created with restrictive ACLs (operator account only). |

### D — Denial of Service

| ID | Threat | Component | Mitigation |
|----|--------|-----------|------------|
| D-01 | Runaway retry loops consume API quota | `planner.py` | `HELIX_MAX_RETRIES` and `HELIX_MAX_REPLANS` cap total attempts. `HELIX_STEP_TIMEOUT` enforces per-step wall-clock limits. |
| D-02 | Large screenshot volume fills disk | `browser_driver.py` | Evidence screenshots are written per-step. Implement log rotation or a maximum evidence directory size for long-running deployments. |
| D-03 | Infinite replan loop if LLM always proposes failing steps | `replanner.py` | `replan_count()` is bounded by `HELIX_MAX_REPLANS`; exhaustion causes a hard `FAILED` status. |

### E — Elevation of Privilege

| ID | Threat | Component | Mitigation |
|----|--------|-----------|------------|
| E-01 | Shell injection via `validate_shell_command()` bypass | `policy_engine.py` | Only `python`, `pip`, `pytest`, `playwright` are allowlisted. Any other command raises `PolicyViolation` before execution. |
| E-02 | Prompt injection in a web page causes the LLM to plan privileged actions | `browser_driver.py` / `planner.py` | Dynamic replanning only triggers on execution failures, not on page content. Harvested text from `get_text()` must not be fed back to the planner as untrusted instructions. |
| E-03 | Attacker provides a crafted objective that bypasses HIGH-risk keyword detection | `policy_engine.py` | Keyword list (`_HIGH_RISK_KEYWORDS`) should be treated as defence-in-depth only; domain allowlisting (`ALLOWED_DOMAINS`) is the primary containment control. |
| E-04 | Two-step approval bypassed by setting `first_approval_step_N` in metadata manually | `planner.py` | Checkpoint files should be write-protected. Monitor `logs/jobs/` for unexpected modification timestamps. |

---

## Residual risks

| Risk | Likelihood | Impact | Treatment |
|------|-----------|--------|-----------|
| LLM hallucination produces a plausible but incorrect plan that passes policy | Medium | Medium | Human review of plan before execution; observable via `pytest` regression suite |
| HMAC key stored in `.env` is committed to source control | Low | High | `.gitignore` enforces `.env` exclusion; rotate key immediately if leaked |
| Screenshot evidence contains PII captured from target applications | Medium | Medium | Restrict `logs/evidence/` ACLs; purge evidence on a retention schedule |

---

## Prevention rules added after incidents

> Populate this table after each tabletop or real incident.

| Incident date | Root cause | Prevention rule | Rule location |
|---------------|-----------|-----------------|---------------|
| *(none yet)* | | | |

---

## Reviewer sign-off

This threat model was generated as part of Phase 4 governance hardening.  
It must be reviewed and updated whenever a new executor adapter, data store, or external service is added.
