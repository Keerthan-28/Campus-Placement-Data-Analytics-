#!/bin/sh
set -eu

limit=${MAX_UPLOAD_SIZE_MB:-25}
case "$limit" in
    ''|*[!0-9]*)
        echo "MAX_UPLOAD_SIZE_MB must be a positive integer" >&2
        exit 1
        ;;
esac
limit=$(printf '%s' "$limit" | sed 's/^0*//')
if [ -z "$limit" ]; then
    limit=0
fi
if [ "$limit" -lt 1 ] || [ "$limit" -gt 1024 ]; then
    echo "MAX_UPLOAD_SIZE_MB must be between 1 and 1024" >&2
    exit 1
fi

ollama_timeout=${OLLAMA_REQUEST_TIMEOUT_SECONDS:-600}
case "$ollama_timeout" in
    ''|*[!0-9]*)
        echo "OLLAMA_REQUEST_TIMEOUT_SECONDS must be a positive integer" >&2
        exit 1
        ;;
esac
ollama_timeout=$(printf '%s' "$ollama_timeout" | sed 's/^0*//')
if [ -z "$ollama_timeout" ]; then
    ollama_timeout=0
fi
if [ "$ollama_timeout" -lt 10 ] || [ "$ollama_timeout" -gt 1800 ]; then
    echo "OLLAMA_REQUEST_TIMEOUT_SECONDS must be between 10 and 1800" >&2
    exit 1
fi
api_proxy_timeout=$((ollama_timeout + 30))

request_limit=$((limit + 1))
sed \
    -e "s/@MAX_UPLOAD_SIZE_MB@/$limit/g" \
    -e "s/@MAX_UPLOAD_REQUEST_SIZE_MB@/$request_limit/g" \
    -e "s/@API_PROXY_TIMEOUT_SECONDS@/$api_proxy_timeout/g" \
    /etc/nginx/nginx.conf.template > /etc/nginx/conf.d/default.conf
