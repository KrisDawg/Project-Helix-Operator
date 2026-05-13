# 00 Quickstart

## Goal

Get a working local prototype with planning, browser actions, and desktop action stubs in under one day.

## First 60 minutes

1. Create a dedicated Windows user profile for automation testing.
2. Set up a clean project repo and Python or Node runtime.
3. Install one browser automation tool and one desktop automation tool.
4. Run one scripted browser task end to end.
5. Add one manual approval checkpoint before any external action.

## First day checklist

- [ ] Repo initialized with `src`, `tests`, `configs`, `logs`.
- [ ] Local config file with secrets isolated from source control.
- [ ] Browser control can open a page, click, type, and verify output.
- [ ] Desktop control can focus a window and perform a controlled click path.
- [ ] Command log with timestamp, action, and result is saved.

## Immediate pitfalls to avoid

- Running against your primary account profile.
- Skipping action logging.
- Allowing unrestricted shell execution.
- Mixing experimental and production credentials.

## Definition of done for quickstart

A repeatable script can complete one useful task with at least 80 percent success over 10 runs.
