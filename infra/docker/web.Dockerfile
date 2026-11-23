# syntax=docker/dockerfile:1
# The web app (chat widget, demo storefronts, console; DESIGN.md §21, ADR-013), built from the
# repository root for linux/amd64 and linux/arm64 (make images, make images-multiarch):
#   docker build -f infra/docker/web.Dockerfile .
# Next.js's standalone server on Node, as a non-root user, laid out as in the repository: the
# demo storefronts read the stores' widget keys from config/tenants, and /try shows the tour
# from docs/TRY_SOLVESTAR.md. The api's address
# (SOLVESTAR_API_URL) and the console's settings (CONSOLE_*) come from the environment at run
# time, so one image runs behind any address. No secrets in the image.

ARG NODE_IMAGE=node:24.22.2-bookworm-slim

FROM ${NODE_IMAGE} AS build
RUN corepack enable
WORKDIR /app/apps/web
COPY apps/web/package.json apps/web/pnpm-lock.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store pnpm install --frozen-lockfile
COPY apps/web ./
COPY config/tenants /app/config/tenants
ENV NEXT_TELEMETRY_DISABLED=1
RUN pnpm build

FROM ${NODE_IMAGE} AS web
WORKDIR /app/apps/web
ARG VERSION=dev
ENV NODE_ENV=production PORT=3000 HOSTNAME=0.0.0.0 NEXT_TELEMETRY_DISABLED=1 SOLVESTAR_VERSION=${VERSION}
LABEL org.opencontainers.image.source="solvestar" org.opencontainers.image.version=${VERSION}
COPY --from=build --chown=node /app/apps/web/.next/standalone ./
COPY --from=build --chown=node /app/apps/web/.next/static ./.next/static
COPY --from=build --chown=node /app/apps/web/public ./public
COPY config/tenants /app/config/tenants
COPY docs/TRY_SOLVESTAR.md /app/docs/TRY_SOLVESTAR.md
USER node
EXPOSE 3000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["node", "-e", "fetch('http://localhost:3000/').then((r) => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
CMD ["node", "server.js"]
