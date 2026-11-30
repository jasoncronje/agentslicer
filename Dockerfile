# AgentSlicer, headless: OrcaSlicer's Linux CLI (extracted AppImage) + the MCP server.
#   docker build -t agentslicer .
#   docker run -i --rm --network host \
#     -v ~/.config/OrcaSlicer:/root/.config/OrcaSlicer:ro -v agentslicer-cache:/root/.cache/agentslicer \
#     agentslicer
# Printers come from the mounted OrcaSlicer config (connect them in Orca's Device tab).
# --network host lets the bridge reach the printer on the LAN (Linux hosts).
FROM ubuntu:24.04

ARG ORCA_VERSION=2.5.3
ARG TARGETARCH
ENV DEBIAN_FRONTEND=noninteractive

# Libraries the Orca binary links against that the AppImage does not bundle.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl \
      libgtk-3-0t64 libwebkit2gtk-4.1-0 libgl1 libegl1 libglu1-mesa libosmesa6 \
      libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 libsecret-1-0 libsoup-3.0-0 \
      libsm6 libice6 libmspack0t64 libfuse2t64 file \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    case "$TARGETARCH" in arm64) SUF="_aarch64" ;; *) SUF="" ;; esac; \
    curl -fsSL -o /tmp/orca.AppImage \
      "https://github.com/OrcaSlicer/OrcaSlicer/releases/download/v${ORCA_VERSION}/OrcaSlicer_Linux_AppImage_Ubuntu2404${SUF}_V${ORCA_VERSION}.AppImage"; \
    chmod +x /tmp/orca.AppImage; \
    cd /opt && /tmp/orca.AppImage --appimage-extract >/dev/null && mv squashfs-root orca-slicer; \
    rm /tmp/orca.AppImage
ENV AGENTSLICER_ORCA=/opt/orca-slicer/AppRun

COPY --from=ghcr.io/astral-sh/uv:0.9.28 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY . .
RUN uv sync --frozen

CMD ["uv", "run", "--frozen", "agentslicer"]
