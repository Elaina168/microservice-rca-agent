FROM public.ecr.aws/docker/library/node:24.13.0-bookworm-slim AS build
WORKDIR /srv/workbench
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
RUN npm run build

FROM public.ecr.aws/docker/library/nginx:1.28-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /srv/workbench/dist /usr/share/nginx/html
