# Frontend image (Next.js SSR) - multi-stage build with standalone output.
# Requirement 7.2: the image builds without errors and is runnable on port 3000.

# --- Stage 1: dependencies (cacheable and independent of the source code) ---
FROM node:22-alpine AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

# --- Stage 2: build (generates .next/standalone thanks to output: "standalone") ---
FROM node:22-alpine AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run build

# --- Stage 3: runtime (only the standalone server and the static assets) ---
FROM node:22-alpine AS runner
WORKDIR /app

# The per-Environment configuration (BACKEND_API_URL, COGNITO_*, AWS_REGION) is
# injected at runtime from the ECS task definition: it is not baked into the image.
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0

# Unprivileged user to run the server
RUN addgroup -g 1001 -S nodejs \
 && adduser -S -u 1001 -G nodejs nextjs

COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs
EXPOSE 3000

CMD ["node", "server.js"]
