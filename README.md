# Project Helix Operator

A build plan for an augmented agentic desktop assistant that combines LLM planning with deterministic automation on Windows.

## Folder map

- `00-Quickstart.md` - first 60 minutes setup path
- `01-Vision-and-Scope.md` - what this project is and is not
- `02-System-Architecture.md` - technical architecture and interfaces
- `03-Agent-Protocols.md` - operational protocols for agent behavior
- `04-Safety-and-Governance.md` - safety controls and policy boundaries
- `05-Execution-Roadmap.md` - phased implementation roadmap
- `06-Experiment-Backlog.md` - high-impact experiments to run
- `07-Daily-Workflow.md` - daily operator workflow
- `08-Metrics-and-Evaluation.md` - quality metrics and test strategy

## Project outcome target

Build a practical, semi-autonomous Windows operator that:

1. Plans and executes repetitive desktop tasks.
2. Uses safe approval gates for risky operations.
3. Tracks reliability and recovery performance over time.
4. Improves through measurable experiments.

## Plain-Language Terminal Interface

Run the assistant CLI to issue simple requests in non-technical language:

python -m src.terminal_assistant

To enable GitHub Copilot-assisted mapping for requests that local rules do not
understand, use:

python -m src.terminal_assistant --copilot

To enable broader agentic behavior for conversational replies and objective-
style desktop/browser tasks, use:

python -m src.terminal_assistant --agentic

Setup for Copilot mode (most affordable path if you already have Copilot):

1. Install GitHub CLI (`gh`)
2. Authenticate: `gh auth login`
3. Install Copilot extension: `gh extension install github/gh-copilot`

In Copilot mode, the assistant still only executes allowlisted Helix commands.

In agentic mode, the assistant can answer questions in plain English and try
planner-driven objectives using the existing browser and desktop drivers,
including safe keyboard shortcuts like Enter, Esc, and Ctrl+L plus window
switching, OCR-backed text clicks, scroll-to-text navigation, reading
what is visible on the screen, labeled button/field interactions, mouse
move/drag actions, safe terminal/powershell requests, and workspace-confined
file reads/writes/edits. It also automatically extracts interaction memory
(facts, cues, and vocabulary) from each request/response and appends records
to logs/memory/interactions.jsonl.

On top of auto-memory, the assistant now supports callable memory commands:
- remember that I prefer concise summaries
- what do you remember about summaries
- show memories
These persist to logs/memory/callable_memory.jsonl and can be recalled by keyword.

Set HELIX_INTERACTION_MEMORY_AUTO=false to disable automatic interaction
memory extraction.

Examples:

- start the orchestrator
- show queue status
- run objective check unread invoices
- show professional completion
- click button labeled "Settings"
- type "alice" into field labeled "Name"
- click button next to "Search"
- type "bob" into field below "Email"
- summarize screen
- run in powershell: show queue status
- write "hello" to file "notes/today.txt"
- read file "notes/today.txt"

## Guiding principles

- Safety before autonomy.
- Deterministic execution before broad intelligence.
- Local-first and auditable by default.
- Human-on-the-loop for sensitive actions.
