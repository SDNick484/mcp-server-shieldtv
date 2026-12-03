#!/bin/sh
# Smoke test for the image built from deploy/docker/Dockerfile (CI's docker job):
#   sh deploy/docker/smoke-test.sh <image> <port> <expected version>
# Checks that it runs as a non-root user, prints the expected version, and that `serve --http` comes up
# and answers /healthz inside the container. Any HTTP status counts as an answer: with nothing configured,
# /healthz may report unhealthy, and that is still a server that started.
set -eu
image=$1 port=$2 version=$3

user=$(docker inspect -f '{{.Config.User}}' "$image")
case $user in "" | 0 | root) echo "image runs as root" >&2; exit 1 ;; esac

got=$(docker run --rm "$image" --version)
case $got in *" $version") ;; *) echo "version: got '$got', want $version" >&2; exit 1 ;; esac

cid=$(docker run -d "$image")
trap 'docker rm -f "$cid" >/dev/null' EXIT
i=0
while [ $i -lt 30 ]; do
    status=$(docker exec "$cid" python -c "
import urllib.error, urllib.request
try:
    print(urllib.request.urlopen('http://127.0.0.1:$port/healthz', timeout=2).status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception:
    print(0)
" 2>/dev/null || echo 0)
    if [ "$status" != 0 ]; then
        echo "ok: $got, user $user, /healthz answered $status"
        exit 0
    fi
    i=$((i + 1))
    sleep 1
done
echo "the server did not answer /healthz within 30 s" >&2
docker logs "$cid" >&2
exit 1
