#!/bin/sh
# serve: migrate a fresh database, then run the merchant API on 8000.
# control: run the test-control API and admin console on 8001 (the database is already migrated
#   by the merchant service it waits for).
# test: run pytest. Anything else: exec it.
set -eu
case "${1:-serve}" in
  serve)
    export SANDBOX_PLANE=merchant
    python manage.py migrate --noinput -v 0
    if [ "${SANDBOX_SEED_DEMO:-0}" = "1" ]; then python manage.py seed_demo; fi
    # One SECRET_KEY for every Gunicorn worker (each would otherwise draw its own in settings.py,
    # and an admin session signed by one worker would be rejected by the other).
    if [ -z "${SANDBOX_SECRET_KEY:-}" ]; then
      SANDBOX_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(50))')"
      export SANDBOX_SECRET_KEY
    fi
    exec gunicorn sandbox.wsgi --bind 0.0.0.0:8000 --workers 2 --threads 4 --access-logfile -
    ;;
  control)
    export SANDBOX_PLANE=control
    python manage.py ensure_admin
    exec gunicorn sandbox.wsgi --bind 0.0.0.0:8001 --workers 1 --threads 4 --access-logfile -
    ;;
  test)
    shift
    exec pytest -p no:cacheprovider "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
