FROM openwebui-coding-terminal:0.17.21
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends dbus dbus-x11 gnome-keyring libsecret-tools bubblewrap curl \
 && rm -rf /var/lib/apt/lists/*
COPY agy /usr/local/bin/agy
COPY start-antigravity.sh /usr/local/bin/start-antigravity
COPY antigravity-signin /usr/local/bin/antigravity-signin
RUN chmod 0755 /usr/local/bin/agy /usr/local/bin/antigravity-signin
USER 10001:10001
ENV AGY_CLI_DISABLE_AUTO_UPDATE=true
ENTRYPOINT ["/usr/bin/tini","-g","--","/usr/bin/dbus-run-session","--","/bin/bash","/usr/local/bin/start-antigravity"]
