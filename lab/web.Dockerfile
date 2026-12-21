# Flux lab web image (docs/DEV-LAB.md): the Vite dev server with HMR. Not a release artifact.
# The dev server proxies /api to 127.0.0.1:8765, the API container in the same pod.
FROM node:22-bookworm-slim

WORKDIR /app/frontend
RUN chown node:node /app /app/frontend
USER node
COPY --chown=node:node frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY --chown=node:node frontend/ ./

EXPOSE 18765
# Same port inside and outside (Tilt forwards localhost:18765) so the HMR websocket needs no override.
CMD ["./node_modules/.bin/vite", "--host", "0.0.0.0", "--port", "18765", "--strictPort"]
