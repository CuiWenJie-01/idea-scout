#!/bin/sh
set -eu

responds() {
    /usr/bin/curl --noproxy '*' --fail --silent --max-time 2 "$1" >/dev/null
}

case "$1" in
    chrome)
        if responds 'http://127.0.0.1:9222/json/version'; then
            exit 0
        fi
        exec /usr/bin/open -g -n -a 'Google Chrome' --args \
            --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 \
            "--user-data-dir=$2"
        ;;
    gateway)
        if responds "http://127.0.0.1:$3/healthz"; then
            exit 0
        fi
        exec "$2" run --locked uvicorn gateway.main:app --host 127.0.0.1 --port "$3"
        ;;
    *)
        exit 2
        ;;
esac
