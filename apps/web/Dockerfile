FROM node:22-alpine AS dependencies
WORKDIR /app
# node:22-alpine already ships a UID/GID 1000 identity (named `node`), so the only
# ownership work needed here is a plain (non-recursive) chown of the empty WORKDIR
# before the dependency layer runs as that UID. Doing it after the dependency layer
# instead would walk the installed tree and force overlayfs to copy the whole
# subtree up into a second layer.
RUN chown 1000:1000 /app
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN npm install --global pnpm@11.22.0
# pnpm writes node_modules itself, so the layer that creates it runs as the runtime
# UID: the tree is owned by 1000 from creation rather than re-owned afterwards.
USER 1000:1000
RUN pnpm install --frozen-lockfile

FROM dependencies AS development
COPY --chown=1000:1000 . .
USER 1000:1000
CMD ["pnpm", "run", "dev", "--host", "0.0.0.0"]

FROM dependencies AS build
COPY --chown=1000:1000 . .
RUN pnpm build

FROM nginx:alpine AS production
COPY --chown=1000:1000 --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/nginx.conf
RUN addgroup -S -g 1000 openship \
    && adduser -S -D -H -u 1000 -G openship openship \
    && rm -f /etc/nginx/conf.d/default.conf \
    && mkdir -p /tmp/nginx/client_temp /tmp/nginx/proxy_temp \
        /tmp/nginx/fastcgi_temp /tmp/nginx/uwsgi_temp /tmp/nginx/scgi_temp \
    && mkdir -p /var/cache/nginx \
    && chown 1000:1000 /tmp/nginx /var/cache/nginx
USER 1000:1000
