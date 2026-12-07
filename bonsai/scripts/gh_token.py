#!/usr/bin/env python3
"""Mint a GitHub App installation token.

Reads the App's identity from environment variables (or a mounted PEM file)
and prints a fresh installation access token to stdout. The listener calls
this before each agent run and injects the result as GH_TOKEN/GITHUB_TOKEN.

Environment:
    BONSAI_APP_ID          the GitHub App ID (numeric)
    BONSAI_INSTALLATION_ID the installation ID on the target repository
    BONSAI_APP_PEM_FILE    path to the App PEM private key
                            (defaults to /opt/bonsai/app.pem)
"""

import base64
import json
import os
import sys
import time
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

PEM_FILE = os.environ.get("BONSAI_APP_PEM_FILE", "/opt/bonsai/app.pem")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_jwt(app_id: str, pem: str) -> str:
    """Build and sign a JWT (RS256) for GitHub App auth, no external deps."""
    key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"iss": app_id, "iat": now, "exp": now + 540}  # 9 min < 10 min max
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


def mint_token() -> str:
    app_id = os.environ.get("BONSAI_APP_ID", "")
    installation_id = os.environ.get("BONSAI_INSTALLATION_ID", "")
    if not app_id or not installation_id:
        raise RuntimeError("BONSAI_APP_ID and BONSAI_INSTALLATION_ID are required")

    with open(PEM_FILE, "r", encoding="utf-8") as fh:
        pem = fh.read()

    jwt_token = _make_jwt(app_id, pem)

    req = urllib.request.Request(
        f"https://api.github.com/app/installations/{installation_id}/access_tokens",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {jwt_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body["token"]


if __name__ == "__main__":
    try:
        print(mint_token())
    except Exception as exc:  # noqa: BLE001
        print(f"gh_token: failed to mint installation token: {exc}", file=sys.stderr)
        sys.exit(1)
