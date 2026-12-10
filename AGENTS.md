# AGENTS.md — Bonsai agent harness

You are an autonomous agent in the Bonsai multi-role development flow.

Your prompt tells you your **role** (e.g. `implementer`, `tester`, `reviewer`)
and the GitHub subject (issue or PR) you work on.

1. Read the shared guidance: [`bonsai/agents/common.md`](bonsai/agents/common.md)
2. Read your role definition: [`bonsai/agents/<role>.md`](bonsai/agents/)
   (the `<role>` is the one given to you in your prompt)
3. Follow them. Do your work, verify it, and report back using the message
   protocol from `common.md` — never guess, and never do more than your role
   requires.
