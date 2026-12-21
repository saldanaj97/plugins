# The image of the agent-factory CI runner on the Mac Mini (ci/runner/mini-runner.sh; docs/risk-review.md
# section 9): GitHub's actions-runner, plus what the risk-review workflows use (git, Python 3, curl, jq, unzip).
# Each container runs one job. Only the mac-mini-image pool shares a persistent /af-cache across jobs.
ARG RUNNER_VERSION=2.339.0
FROM ghcr.io/actions/actions-runner:${RUNNER_VERSION}
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends git python3 curl jq unzip ca-certificates \
 && rm -rf /var/lib/apt/lists/*
USER runner
WORKDIR /home/runner
