FROM node:22-alpine AS dependencies
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

FROM dependencies AS development
COPY . .
EXPOSE 5173
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]

FROM dependencies AS build
ARG VITE_INSTITUTION_NAME="College Placement Office"
ENV VITE_INSTITUTION_NAME=$VITE_INSTITUTION_NAME
COPY index.html vite.config.js ./
COPY src ./src
RUN npm run build

FROM nginx:alpine AS runtime
COPY nginx.conf /etc/nginx/nginx.conf.template
COPY --chmod=755 upload-limit-entrypoint.sh /docker-entrypoint.d/15-upload-limit.sh
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1/api/ready || exit 1
