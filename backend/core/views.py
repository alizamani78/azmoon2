"""
Health endpoint used by monitoring, the LMS link check and tests T-02 / T-03.

The database probe connects DIRECTLY to PostgreSQL (not through PgBouncer).
PgBouncer holds a waiting client for up to query_wait_timeout when its backend is
down, so a probe through PgBouncer can hang. A direct connection with a short
connect_timeout fails in seconds, and the endpoint answers 503 quickly.
"""
import psycopg
from django.conf import settings
from django.http import JsonResponse


def _check_database() -> str:
    cfg = settings.DATABASES["default"]
    try:
        with psycopg.connect(
            host=cfg["HOST"],
            port=settings.HEALTH_DB_PORT,
            dbname=cfg["NAME"],
            user=cfg["USER"],
            password=cfg["PASSWORD"],
            connect_timeout=3,
        ) as conn:
            conn.execute("SELECT 1")
        return "ok"
    except Exception:
        return "error"


def _check_redis() -> str:
    try:
        import redis

        client = redis.Redis.from_url(settings.REDIS_URL, socket_timeout=2)
        return "ok" if client.ping() else "error"
    except Exception:
        return "error"


def _check_celery() -> str:
    # Broker reachability is the dependency the workers need. Full worker ping is in T-04.
    return _check_redis()


def health(request):
    body = {
        "database": _check_database(),
        "redis": _check_redis(),
        "celery": _check_celery(),
    }
    healthy = body["database"] == "ok" and body["redis"] == "ok"
    return JsonResponse(body, status=200 if healthy else 503)
