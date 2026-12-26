#!/bin/sh
# Hourly on the deploy host: record finished downloads and send the emails that
# are due. The Plex server's check-ins already do this about once a minute; this
# covers books while that server is down.
#
# Install with:
#   15 * * * * /opt/stacks/dragnet/deploy/notify-ready.sh 2>&1 | logger -t dragnet-notify
set -eu

cd /opt/stacks/dragnet
exec flock -n /tmp/dragnet-notify.lock \
    docker compose exec -T web python manage.py notify_ready
