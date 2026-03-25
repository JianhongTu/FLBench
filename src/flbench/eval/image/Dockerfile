FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y \
    curl wget git python3 \
    vim-common bsdmainutils \
    file binutils \
    less tree \
    ripgrep jq universal-ctags cscope \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 20 (required by opencode)
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install opencode and the OpenAI-compatible provider SDK
RUN npm install -g opencode-ai @ai-sdk/openai-compatible

# Allow Node.js to find globally installed packages
ENV NODE_PATH=/usr/lib/node_modules

COPY tools/ /tools/
RUN chmod +x /tools/*.sh

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

WORKDIR /workspace/src
ENTRYPOINT ["/entrypoint.sh"]
