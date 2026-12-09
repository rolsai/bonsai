#!/usr/bin/env python3
"""End-to-end simulation tests for the Bonsai v2 orchestrator.

No network and no real LLM needed: the agent runner, comment posting and
comment fetching are faked, while the real flow loop, message DB and
event routing under test are exercised for real.

Run:  python3 tests/test_orchestrator.py
"""

import os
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

AGENT_LOGIN = "agent-bot"
REPO = "rolsai/demo"


class FakeGitHub:
    """Stands in for the GitHub API + the agent runtime."""

    def __init__(self):
        self.posted_to_human = []   # (subject_number, body)
        self.comment_store = []     # (id, body) left by the agent
        self.comment_id = 0
        self.wakes = []            # (role, session_id_used)
        self.prompts = []          # one prompt per wake
        self.scripted_comments = []

    # -- orchestrator replacements ------------------------------------------

    def agent_token(self):
        return "fake-token"

    def get_agent_login(self, env):
        return AGENT_LOGIN

    def ensure_checkout(self, token, repo, work_branch, pr_number=None):
        path = os.path.join(os.environ["BONSAI_WORK"], "demo")
        os.makedirs(path, exist_ok=True)
        return path

    def post_comment(self, env, repo, number, body):
        self.posted_to_human.append((number, body))

    def fetch_new_comments(self, env, repo, number, since_id, agent_login):
        return [
            {"id": cid, "body": body, "user": {"login": AGENT_LOGIN}}
            for cid, body in self.comment_store if cid > since_id
        ]

    def run_agent(self, env, workdir, role, prompt, session_id=None):
        self.wakes.append((role, session_id))
        self.prompts.append(prompt)
        if self.scripted_comments:
            self.comment_id += 1
            self.comment_store.append((self.comment_id, self.scripted_comments.pop(0)))
        return "ses_test_123", 0


class OrchestratorFlowTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        # Patch every external boundary of the orchestrator.
        orchestrator.agent_token = self.gh.agent_token
        orchestrator.get_agent_login = self.gh.get_agent_login
        orchestrator.ensure_checkout = self.gh.ensure_checkout
        orchestrator.gh_post_comment = self.gh.post_comment
        orchestrator.fetch_new_comments = self.gh.fetch_new_comments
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

    # ------------------------------------------------------------------ tests

    def test_dev_flow_happy_path(self):
        """implementer -> tester -> reviewer -> PR -> human, with session resume."""
        self.gh.scripted_comments = [
            "[bonsai to:tester] implemented on bonsai/issue-7",
            "[bonsai to:reviewer] tests green",
            "[bonsai to:implementer] src/x.py:3 — fix off-by-one",
            "[bonsai to:reviewer] fixed",
            "All good — PR https://github.com/rolsai/demo/pull/8 is open.",
        ]
        orchestrator.handle_event(
            self.conn, "issues", "opened", self.event_row("issue", 7),
            self.issues_payload(7),
        )
        self.assertEqual(
            [w[0] for w in self.gh.wakes],
            ["implementer", "tester", "reviewer", "implementer", "reviewer"],
        )
        # Session resume: only the very first wake per role has no session id.
        self.assertEqual(self.gh.wakes[0][1], None)
        self.assertEqual(self.gh.wakes[3][1], "ses_test_123")
        self.assertEqual(self.gh.wakes[4][1], "ses_test_123")
        # Prompt carries role + the message text.
        self.assertIn("Your role: implementer", self.gh.prompts[0])
        self.assertIn("implemented on bonsai/issue-7", self.gh.prompts[1])
        # Last step: reviewer's untagged comment was posted to the human, flow paused.
        self.assertEqual(len(self.gh.posted_to_human), 1)
        self.assertIn("PR", self.gh.posted_to_human[0][1])
        row = self.get_state("issue", 7)
        self.assertEqual(row["state"], "waiting_human")
        self.assertEqual(row["work_branch"], "")  # fake checkout has no git branch

    def test_exchange_limit_and_resume_routes_to_blocked_role(self):
        """Back-and-forth is capped; human reply routes to the blocked role."""
        self.gh.scripted_comments = [
            "[bonsai to:tester] implemented",                    # forward hand-off, no count
            "[bonsai to:reviewer] tests green",                  # forward hand-off, no count
            "[bonsai to:implementer] diff line 3 wrong",         # exchange 1
            "[bonsai to:reviewer] fixed",                        # exchange 2
            "[bonsai to:implementer] still broken, line 7",      # exchange 3
            "[bonsai to:reviewer] truly fixed now",              # exchange 4 -> escalation
        ]
        orchestrator.handle_event(
            self.conn, "issues", "opened", self.event_row("issue", 11),
            self.issues_payload(11),
        )
        # The 6th message (exchange 4 > 3) escalates before the reviewer is
        # woken a second time.
        self.assertEqual(
            [w[0] for w in self.gh.wakes],
            ["implementer", "tester", "reviewer", "implementer", "reviewer", "implementer"],
        )
        self.assertEqual(len(self.gh.posted_to_human), 1)
        self.assertIn("take over", self.gh.posted_to_human[0][1])
        row = self.get_state("issue", 11)
        self.assertEqual(row["state"], "waiting_human")
        self.assertEqual(row["pending_role"], "reviewer")  # role that was blocked

        # Human replies; the reply must be routed to the blocked role (reviewer).
        self.gh.scripted_comments = ["Done — all green."]  # reviewer -> human (untagged)
        orchestrator.handle_event(
            self.conn, "issue_comment", "created", self.event_row("issue", 11),
            self.comment_payload(11, "Please relax that assertion and finish."),
        )
        self.assertEqual([w[0] for w in self.gh.wakes][6:], ["reviewer"])
        self.assertIn("Please relax that assertion", self.gh.prompts[6])
        # Reviewer's untagged message was posted to the human; flow paused again.
        self.assertEqual(len(self.gh.posted_to_human), 2)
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
        self.gh.scripted_comments = [
            "Reviewed: logic is correct, tests cover the edge case. lgtm.",
        ]
        orchestrator.handle_event(
            self.conn, "pull_request", "opened", self.event_row("pull_request", 21),
            payload,
        )
        self.assertEqual([w[0] for w in self.gh.wakes], ["reviewer"])
        self.assertEqual(len(self.gh.posted_to_human), 1)
        self.assertEqual(self.gh.posted_to_human[0][0], 21)
        self.assertIn("Reviewed", self.gh.posted_to_human[0][1])
        self.assertEqual(self.get_state("pull_request", 21)["state"], "waiting_human")
        self.assertEqual(self.get_state("pull_request", 21)["workflow"], "review")

    def test_unrouted_event_is_skipped(self):
        """Event types not part of v2 routing must not wake any agent."""
        payload = {
            "action": "edited",
            "repository": {"full_name": REPO},
            "sender": {"login": "human-user"},
            "issue": {"number": 33, "html_url": ""},
        }
        orchestrator.handle_event(
            self.conn, "issues", "edited", self.event_row("issue", 33), payload,
        )
        self.assertEqual(self.gh.wakes, [])
        self.assertEqual(self.gh.posted_to_human, [])


if __name__ == "__main__":
    unittest.main()
