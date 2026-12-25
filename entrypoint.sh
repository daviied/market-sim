#!/bin/sh
# CasaOS makes the /data folder as root. Give it to the app user, then drop root.
set -e
if [ "$(id -u)" = "0" ]; then
  chown -R sim:sim /data
  exec setpriv --reuid=sim --regid=sim --init-groups env HOME=/home/sim "$@"
fi
exec "$@"
