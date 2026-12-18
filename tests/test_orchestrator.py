#!/usr/bin/env python3
"""End-to-end simulation tests for the Bonsai orchestrator.

No network and no real LLM needed: the agent runner, GitHub comment posting and
the git checkout are faked, while the real flow loop, message DB and event
routing under test are exercised for real.

The agent no longer posts to GitHub directly: instead the (faked) agent run
writes its messages into the flow's message database - exactly what the real
agent does through ``send_message.py``. The orchestrator then relays them.

Run:  python3 tests/test_orchestrator.py
"""

import os
import sqlite3
import sys
import tempfile
import unittest

# Point the orchestrator at a throwaway sandbox before importing it.
SANDBOX = tempfile.mkdtemp(prefix="bonsai-test-")
os.environ["BONSAI_DIR"] = SANDBOX
os.environ["BONSAI_DB"] = os.path.join(SANDBOX, "db", "bonsai.db")
os.environ["BONSAI_WORK"] = os.path.join(SANDBOX, "work")
os.environ["BONSAI_LOGS"] = os.path.join(SANDBOX, "logs")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bonsai", "scripts")))
import orchestrator  # noqa: E402
import schema        # noqa: E402
import gitutil       # noqa: E402

AGENT_LOGIN = "agent-bot"
REPO = "rolsai/demo"


class FakeAgent:
    """Stands in for the agent runtime and the GitHub API boundary."""

    def __init__(self):
        self.wakes = []            # (role, session_id_used)
        self.prompts = []          # one prompt per wake
        self.relayed = []          # (number, body) of every comment the orchestrator posted
        self.scripted = []         # [(sender, recipient, body)] the agent writes after each wake

    # -- orchestrator replacements -----------------------------------------

    def agent_token(self):
        return "fake-token"

    def get_agent_login(self, env):
        return AGENT_LOGIN

    def ensure_checkout(self, token, repo, st, number, work_branch="", pr_number=None):
        # Mirror the real per-subject layout without cloning over the network.
        path = os.path.join(os.environ["BONSAI_WORK"], "demo", f"{st}-{number}")
        os.makedirs(path, exist_ok=True)
        return path

    def gh_post_comment(self, env, repo, number, body):
        self.relayed.append((number, body))

    def run_agent(self, env, workdir, role, prompt, session_id=None):
        self.wakes.append((role, session_id))
        self.prompts.append(prompt)
        if self.scripted:
            sender, recipient, body = self.scripted.pop(0)
            st, number = _derive_subject(workdir)
            # The agent records its message in the DB (as send_message.py would).
            conn = sqlite3.connect(orchestrator.DB_PATH)
            schema.init(conn)
            orchestrator.add_message(conn, st, number, sender, recipient, body)
            conn.close()
        return "ses_test_123", 0


def _derive_subject(workdir):
    """Return (subject_type, number) from the fake per-subject workdir."""
    leaf = os.path.basename(workdir)
    if leaf.startswith("issue-"):
        return "issue", int(leaf.split("-")[1])
    if leaf.startswith("pull_request-") or leaf.startswith("pr-"):
        return "pull_request", int(leaf.split("-")[1])
    return None, None


class OrchestratorFlowTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeAgent()
        # Patch every external boundary of the orchestrator.
        orchestrator.agent_token = self.gh.agent_token
        orchestrator.get_agent_login = self.gh.get_agent_login
        gitutil.ensure_checkout = self.gh.ensure_checkout
        orchestrator.gh_post_comment = self.gh.gh_post_comment
        orchestrator.run_agent = self.gh.run_agent
        self.conn = orchestrator.connect()

    # ------------------------------------------------------------------ utils

    def event_row(self, subject_type, number):
        kind = "pull" if subject_type == "pull_request" else "issues"
        return {
            "repo_full_name": REPO,
            "subject_type": subject_type,
            "subject_number": number,
            "subject_url": f"https://github.com/{REPO}/{kind}/{number}",
            "sender_login": "human-user",
        }

    def issues_payload(self, number, body="Make the save button work"):
        return {
            "action": "opened",
            "repository": {"full_name": REPO},
            "sender": {"login": "human-user"},
            "issue": {
                "number": number,
                "title": "Save button does nothing",
                "body": body,
                "html_url": f"https://github.com/{REPO}/issues/{number}",
            },
        }

    def comment_payload(self, number, body, subject_type="issue"):
        issue = {
            "number": number,
            "html_url": f"https://github.com/{REPO}/issues/{number}",
        }
        payload = {
            "action": "created",
            "repository": {"full_name": REPO},
            "sender": {"login": "human-user"},
            "issue": issue,
            "comment": {"id": 900 + number, "body": body, "html_url": ""},
        }
        if subject_type == "pull_request":
            payload["pull_request"] = {
                "number": number,
                "html_url": f"https://github.com/{REPO}/pull/{number}",
            }
        return payload

    def get_state(self, subject_type, number):
        row = self.conn.execute(
            "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
            (subject_type, number),
        ).fetchone()
        self.assertIsNotNone(row, "expected an agent_issues row")
        return row

    def run_dev(self, number):
        self.assertTrue(
            orchestrator.enqueue_inbound(
                self.conn, "issues", "opened", self.event_row("issue", number),
                self.issues_payload(number),
            )
        )
        orchestrator.run_flow(self.conn, "issue", number, REPO, "fake-token")

    # ------------------------------------------------------------------ tests

    def test_dev_flow_happy_path(self):
        """implementer -> tester -> reviewer -> PR -> human, with session resume."""
        self.gh.scripted = [
            ("implementer", "tester", "implemented on bonsai/issue-7"),
            ("tester", "reviewer", "tests green"),
            ("reviewer", "implementer", "src/x.py:3 — fix off-by-one"),
            ("implementer", "reviewer", "fixed"),
            ("reviewer", "human", "All good — PR https://github.com/rolsai/demo/pull/8 is open."),
        ]
        self.run_dev(7)
        self.assertEqual(
            [w[0] for w in self.gh.wakes],
            ["implementer", "tester", "reviewer", "implementer", "reviewer"],
        )
        # Session resume: only the very first wake per role has no session id.
        self.assertEqual(self.gh.wakes[0][1], None)
        self.assertEqual(self.gh.wakes[3][1], "ses_test_123")
        self.assertEqual(self.gh.wakes[4][1], "ses_test_123")
        # Prompt carries role, the message text, and the working directory.
        self.assertIn("Your role: implementer", self.gh.prompts[0])
        self.assertIn("Working directory:", self.gh.prompts[0])
        self.assertIn("implemented on bonsai/issue-7", self.gh.prompts[1])
        # Only the reviewer->human message was relayed to the human.
        to_human = [b for (_, b) in self.gh.relayed if b.startswith("[bonsai to:human]")]
        self.assertEqual(len(to_human), 1)
        self.assertIn("PR", to_human[0])
        row = self.get_state("issue", 7)
        self.assertEqual(row["state"], "waiting_human")

    def test_workdir_is_per_subject_and_passed_to_prompt(self):
        """The agent must be told which (per-subject) repo folder to work in."""
        self.gh.scripted = [("implementer", "human", "done")]
        self.run_dev(42)
        self.assertIn(
            os.path.join(os.environ["BONSAI_WORK"], "demo", "issue-42"),
            self.gh.prompts[0],
        )

    def test_exchange_limit_and_resume_routes_to_blocked_role(self):
        """Back-and-forth is capped; human reply routes to the blocked role."""
        self.gh.scripted = [
            ("implementer", "tester", "implemented"),
            ("tester", "reviewer", "tests green"),
            ("reviewer", "implementer", "diff line 3 wrong"),        # exchange 1
            ("implementer", "reviewer", "fixed"),                      # exchange 2
            ("reviewer", "implementer", "still broken, line 7"),      # exchange 3
            ("implementer", "reviewer", "truly fixed now"),            # exchange 4 -> escalation
        ]
        self.run_dev(11)
        self.assertEqual(
            [w[0] for w in self.gh.wakes],
            ["implementer", "tester", "reviewer", "implementer", "reviewer", "implementer"],
        )
        intervention = [b for (_, b) in self.gh.relayed if "take over" in b]
        self.assertEqual(len(intervention), 1)
        row = self.get_state("issue", 11)
        self.assertEqual(row["state"], "waiting_human")
        self.assertEqual(row["pending_role"], "reviewer")  # role that was blocked

        # Human replies; the reply must be routed to the blocked role (reviewer).
        self.gh.scripted = [("reviewer", "human", "Done — all green.")]
        self.assertTrue(
            orchestrator.enqueue_inbound(
                self.conn, "issue_comment", "created", self.event_row("issue", 11),
                self.comment_payload(11, "Please relax that assertion and finish."),
            )
        )
        orchestrator.run_flow(self.conn, "issue", 11, REPO, "fake-token")
        self.assertEqual([w[0] for w in self.gh.wakes][6:], ["reviewer"])
        self.assertIn("Please relax that assertion", self.gh.prompts[6])
        to_human = [b for (_, b) in self.gh.relayed if b.startswith("[bonsai to:human]")]
        self.assertEqual(len(to_human), 1)
        self.assertEqual(self.get_state("issue", 11)["state"], "waiting_human")
        self.assertEqual(self.get_state("issue", 11)["exchange_count"], 0)
        self.assertEqual(self.get_state("issue", 11)["pending_role"], "")

    def test_pr_review_workflow(self):
        """PR events run the review-only workflow and comment back on the PR."""
        payload = {
            "action": "opened",
            "repository": {"full_name": REPO},
            "sender": {"login": "human-user"},
            "pull_request": {
                "number": 21,
                "title": "Fix the save bug",
                "body": "Fixes #7",
                "html_url": f"https://github.com/{REPO}/pull/21",
            },
        }
        self.gh.scripted = [
            ("reviewer", "human", "Reviewed: logic is correct, tests cover the edge case. lgtm."),
        ]
        self.assertTrue(
            orchestrator.enqueue_inbound(
                self.conn, "pull_request", "opened", self.event_row("pull_request", 21),
                payload,
            )
        )
        orchestrator.run_flow(self.conn, "pull_request", 21, REPO, "fake-token")
        self.assertEqual([w[0] for w in self.gh.wakes], ["reviewer"])
        to_human = [
            (num, b) for (num, b) in self.gh.relayed if b.startswith("[bonsai to:human]")
        ]
        self.assertEqual(len(to_human), 1)
        self.assertEqual(to_human[0][0], 21)
        self.assertIn("Reviewed", to_human[0][1])
        self.assertEqual(self.get_state("pull_request", 21)["state"], "waiting_human")
        self.assertEqual(self.get_state("pull_request", 21)["workflow"], "review")

    def test_unrouted_event_is_skipped(self):
        """Event types not part of routing must not create any message."""
        payload = {
            "action": "edited",
            "repository": {"full_name": REPO},
            "sender": {"login": "human-user"},
            "issue": {"number": 33, "html_url": ""},
        }
        self.assertFalse(
            orchestrator.enqueue_inbound(
                self.conn, "issues", "edited", self.event_row("issue", 33), payload,
            )
        )
        self.assertEqual(self.gh.wakes, [])
        self.assertEqual(self.gh.relayed, [])


if __name__ == "__main__":
    unittest.main()
