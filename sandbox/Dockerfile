# AgentOS session sandbox: the image each agent's shell commands run in.
# One throwaway container per session; AgentOS mounts the session's work
# folder at /workspace and deletes the container when the session ends.
FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       git ca-certificates curl build-essential \
       python3 python3-pip python3-venv \
       nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/bin/python3 /usr/local/bin/python

# AgentOS runs the container with --user <host uid>, a read-only root and a
# writable /tmp, so HOME (pip --user, npm cache, git config) lives in /tmp.
ENV HOME=/tmp/home \
    PATH=/tmp/home/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_USER=1 \
    npm_config_cache=/tmp/home/.npm \
    GIT_AUTHOR_NAME=AgentOS GIT_AUTHOR_EMAIL=agentos@local \
    GIT_COMMITTER_NAME=AgentOS GIT_COMMITTER_EMAIL=agentos@local

WORKDIR /workspace
CMD ["sleep", "infinity"]
