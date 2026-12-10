ARG BASE_IMAGE
FROM ${BASE_IMAGE}
RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates git maven openjdk-17-jdk-headless socat tini \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir 'open-terminal==0.17.21' pytest ruff \
 && groupadd -g 10001 coder \
 && useradd -m -u 10001 -g 10001 -s /bin/bash coder \
 && install -d -o coder -g coder -m 0750 /home/coder/workspace
COPY start.sh /usr/local/bin/start-coding-terminal
ENV HOME=/home/coder PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /home/coder/workspace
ENTRYPOINT ["/usr/bin/tini","-g","--","/bin/bash","/usr/local/bin/start-coding-terminal"]
