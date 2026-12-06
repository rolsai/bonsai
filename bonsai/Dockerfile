# Bonsai harness image

# An Ubuntu container containing everything the agent needs:
#   - GitHub Actions self-hosted runner (configured on first container start)
#   - OpenCode (the agent runtime)
#   - GitHub CLI (the agent's GitHub tool)
#   - Python 3 (event queue + listener; stdlib + cryptography for App auth)
FROM ubuntu:24.04

ARG RUNNER_VERSION=2.338.2
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl wget gnupg git python3 \
      python3-cryptography \
   && rm -rf /var/lib/apt/lists/*

# GitHub CLI (agent's GitHub tool)
RUN mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
         -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
         > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# OpenCode (agent runtime) - standalone binary via the official installer,
# symlinked onto the system PATH so the listener can call `opencode` directly.
# SHELL is unset in Docker builds, but the installer (set -u) reads it.
RUN export SHELL=/bin/bash && curl -fsSL https://opencode.ai/v2/install | bash \
    && ln -sf /root/.opencode/bin/opencode /usr/local/bin/opencode \
    && opencode --version

# GitHub Actions self-hosted runner (pinned release, arch-aware).
# The release assets use "x64" while dpkg reports "amd64", so map it.
RUN ARCH=$(dpkg --print-architecture); \
    if [ "$ARCH" = "amd64" ]; then ARCH=x64; fi; \
    mkdir -p /opt/gh-runner && \
    wget -q "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-${ARCH}-${RUNNER_VERSION}.tar.gz" && \
    tar -xzf "actions-runner-linux-${ARCH}-${RUNNER_VERSION}.tar.gz" -C /opt/gh-runner && \
    rm -f "actions-runner-linux-${ARCH}-${RUNNER_VERSION}.tar.gz"

# Bonsai scripts
COPY scripts/enqueue.py  /opt/bonsai/enqueue.py
COPY scripts/listener.py /opt/bonsai/listener.py
COPY scripts/gh_token.py /opt/bonsai/gh_token.py
COPY entrypoint.sh       /opt/bonsai/entrypoint.sh
RUN chmod +x /opt/bonsai/enqueue.py /opt/bonsai/listener.py /opt/bonsai/gh_token.py /opt/bonsai/entrypoint.sh \
    && mkdir -p /opt/bonsai/db /opt/bonsai/work /opt/bonsai/logs

ENTRYPOINT ["/opt/bonsai/entrypoint.sh"]
