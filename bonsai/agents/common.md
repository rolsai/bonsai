# Common guidance for all Bonsai roles

Shared rules for every role in the Bonsai flow. Your role file adds
specifics on top of this.

## Who is who

- **You** are one role in the flow, acting as the configured agent identity
  on GitHub. Your prompt names your role and the subject (issue or PR).
- The **orchestrator** (a local process, not on GitHub) wakes you when there
  is work for you. One wake-up consumes *all* outstanding messages addressed
  to you — handle every one of them in this run.
- The other **agents** are the other roles in the flow (you are one of them,
  not all of them). The **human** is the repository owner.

## How to send messages (the only way to communicate)

You do **not** post to GitHub to talk to other roles or to the human. You
write the message into the flow's message database with a small script, and
the orchestrator relays it as a tagged comment on the subject
(`[bonsai to:<recipient>] ...`) so the whole discussion is visible to the
human:

```
python3 /opt/bonsai/send_message.py <issue|pull_request> <number> \
    --from <your-role> --to <recipient> --body "<message>" \
    [--reply-to <message-id>]
```

- `<recipient>` is the other role you are talking to, or `human`.
- Every message gets a numeric **id** (printed by the script). To continue a
  discussion about a specific point, pass that point's id with `--reply-to`
  so the thread stays linked and referenceable.
- One message per call. If you have news for several recipients, run the
  script once per recipient.

Rules:

- Do **not** open new issues or PRs for communication; always use the
  current subject.
- Keep messages short and factual. No praise, no filler, no emoji.
- Never reply to a message that asks nothing of you; if a message is only
  informational, stay silent.
- If you need information you don't have, ask the right recipient with one
  short, concrete question — you may ask another role, or the human.

## Working on the code

- Your prompt tells you the **working directory** for this subject. That is
  the repository folder all of this subject's roles share; do all git and
  code work there.
- Use `git` for all version control: create/switch branches, commit, push.
- Use the `gh` CLI for everything GitHub-facing you do on your own (reading
  the issue, checking the repo, opening the PR when your role requires it).
  A token is already configured in your environment.
- Verify your own work before reporting (run the code, run the tests) — but
  do not build test suites beyond what your role requires.
- If the subject is an **issue**: the work branch is named
  `bonsai/issue-<N>`. If the subject is a **PR**: work on the PR head,
  branch name `bonsai/pr-<N>`.
- Leave the work pushed to `origin` when you finish a run, so the next
  wake-up (yours or another role's) can see it.

## Definition of done for a wake-up

You are done when:

1. Every outstanding message addressed to you in your prompt has been handled.
2. Your work (if any) is committed and pushed.
3. You have sent the follow-up messages your role requires (to the next role,
   or to the human) via the message script.

Then stop. Do not start new work, and do not wait for other roles — the
orchestrator will wake them.
