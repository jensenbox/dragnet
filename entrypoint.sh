#!/bin/sh
set -e

python manage.py migrate --noinput

# Bootstrap the admin account on first run; harmless no-op error once it exists.
if [ -n "${DJANGO_SUPERUSER_USERNAME:-}" ]; then
    python manage.py createsuperuser --noinput 2>/dev/null || true
fi

# Threads, so a slow search does not hold a whole worker. --timeout must stay
# above REQUEST_TIMEOUT in core/bitmagnet.py and below Cloudflare's 125 s.
exec gunicorn dragnet.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers "${GUNICORN_WORKERS:-3}" \
    --threads "${GUNICORN_THREADS:-4}" \
    --timeout 120 \
    --access-logfile -
