#!/usr/bin/env python3
"""Post a message for the Bonsai orchestrator to pick up.

Roles do **not** talk to each other (or to the human) by commenting on
GitHub directly. They write the message into the flow's message database
with this script, and the orchestrator relays it: it posts the message as a
tagged comment on the subject (so the whole discussion is visible to the
human) and hands it to the right actor.

Every message gets a numeric **id**. When you reply to or follow up on a
point in an ongoing discussion, pass that point's id with ``--reply-to``;
the id is stored as the message's ``thread_id`` so the thread stays
referenceable.

Usage:
    send_message.py SUBJECT_TYPE SUBJECT_NUMBER --from ROLE --to RECIPIENT \
        --body "text" [--reply-to MESSAGE_ID]

    SUBJECT_TYPE  issue | pull_request
    ROLE          implementer | tester | reviewer   (who you are)
    RECIPIENT     human | implementer | tester | reviewer
"""

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import schema  # noqa: E402

DB_PATH = os.environ.get("BONSAI_DB", "/opt/bonsai/db/bonsai.db")

SUBJECT_TYPES = ("issue", "pull_request")
ROLES = ("implementer", "tester", "reviewer")
RECIPIENTS = ("human",) + ROLES


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Write a message to the Bonsai agent flow database."
    )
    parser.add_argument("subject_type", choices=SUBJECT_TYPES,
                        help="the subject this message belongs to")
    parser.add_argument("subject_number", type=int, help="the subject number")
    parser.add_argument("-f", "--from", dest="sender", required=True,
                        choices=ROLES, help="your role (the sender)")
    parser.add_argument("-r", "--to", dest="recipient", required=True,
                        choices=RECIPIENTS, help="who the message is for")
    parser.add_argument("-b", "--body", required=True, help="message text")
    parser.add_argument("-t", "--reply-to", dest="reply_to", type=int,
                        default=0, metavar="ID",
                        help="id of the message this is a reply to (thread link)")
    args = parser.parse_args()

    if args.sender == args.recipient:
        print(f"ERROR: you cannot send a message to yourself "
              f"({args.sender} -> {args.recipient}).", file=sys.stderr)
        return 2
    if not args.body.strip():
        print("ERROR: message body is empty.", file=sys.stderr)
        return 2

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        schema.init(conn)
        cur = conn.execute(
            """INSERT INTO agent_messages
               (subject_type, subject_number, sender, recipient, body,
                thread_id, status, created_at)
               VALUES (?,?,?,?,?,?, 'pending', ?)""",
            (args.subject_type, args.subject_number, args.sender,
             args.recipient, args.body, args.reply_to, now_iso()),
        )
        conn.commit()
    finally:
        conn.close()

    thread = f" (thread {args.reply_to})" if args.reply_to else ""
    print(f"Message #{cur.lastrowid} recorded: {args.sender} -> {args.recipient} "
          f"on {args.subject_type} #{args.subject_number}{thread}")
    print("The orchestrator will relay it; stop here and wait to be woken again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
