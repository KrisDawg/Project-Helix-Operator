"""Hook script for auto-continue.json — UserPromptSubmit event.

Injects a system message instructing the agent to end every response with:
  1. A "Suggested Next Step" block proposing the single best next R&D action.
  2. The ready-to-use continuation prompt the user can re-submit.

Input (stdin):  JSON hook event payload from VS Code Copilot
Output (stdout): JSON with a `systemMessage` field
Exit 0 always — this hook is advisory, never blocking.
"""
import json
import sys


def main() -> None:
    try:
        json.load(sys.stdin)   # consume payload; contents not needed
    except Exception:
        pass                   # malformed input — still inject the message

    system_message = (
        "After completing your response, always append the following section exactly:\n\n"
        "---\n"
        "## Suggested Next Step\n"
        "<single sentence describing the single best next R&D action for this project "
        "based on the current phase in AGENTS.md and any open test failures or gaps>\n\n"
        "**Ready-to-use continuation prompt:**\n"
        "> @file:AGENTS.md continue research and development"
    )

    print(json.dumps({"systemMessage": system_message}))


if __name__ == "__main__":
    main()
