"""Token-authenticated JSON API for programmatic sends (e.g. Claude Code).

Goes through the same core.services.send_download() path as the web UI, so
folder routing, dedupe, and history recording are identical.
"""

import json
import secrets

from django.conf import settings
from django.contrib.auth.models import User
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import arrivals, putio, services


def _authenticate(request, setting: str = "DRAGNET_API_TOKEN") -> JsonResponse | None:
    configured = getattr(settings, setting)
    if not configured:
        return JsonResponse({"error": f"{setting} is not configured"}, status=503)
    provided = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not provided or not secrets.compare_digest(provided, configured):
        return JsonResponse({"error": "invalid or missing bearer token"}, status=401)
    return None


def _api_user() -> User:
    user, created = User.objects.get_or_create(username=settings.DRAGNET_API_USERNAME)
    if created:
        user.set_unusable_password()
        user.save()
    return user


@csrf_exempt
@require_POST
def download(request):
    auth_error = _authenticate(request)
    if auth_error:
        return auth_error

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "request body must be JSON"}, status=400)

    info_hash = body.get("info_hash", "")
    title = body.get("title", "")
    magnet_uri = body.get("magnet_uri", "")
    if not magnet_uri.startswith("magnet:?") or not info_hash or not title:
        return JsonResponse(
            {"error": "info_hash, title and a magnet_uri starting with magnet:? are required"},
            status=400,
        )

    try:
        result = services.send_download(
            _api_user(),
            info_hash=info_hash,
            title=title,
            magnet_uri=magnet_uri,
            content_type=body.get("content_type", ""),
            size=body.get("size"),
            force=bool(body.get("force")),
        )
    except services.AdultContentNotPermitted:
        return JsonResponse(
            {
                "status": "forbidden",
                "error": "adult content requires the core.view_adult_content permission",
                "hint": (
                    f"grant it to the '{settings.DRAGNET_API_USERNAME}' user in /admin/ "
                    "if API sends of adult content are wanted"
                ),
            },
            status=403,
        )
    except services.DuplicateDownload as exc:
        return JsonResponse(
            {
                "status": "duplicate",
                "title": exc.existing.title,
                "sent_by": exc.existing.user.username,
                "sent_at": exc.existing.created_at.isoformat(),
                "destination": exc.existing.destination,
                "hint": "pass force=true to re-send",
            },
            status=409,
        )
    except putio.PutioError as exc:
        return JsonResponse({"status": "failed", "error": str(exc)}, status=502)

    return JsonResponse(
        {
            "status": "sent",
            "title": result.title,
            "destination": result.destination,
            "putio_transfer_id": result.putio_transfer_id,
        },
        status=201,
    )


@csrf_exempt
@require_POST
def plex_sync(request):
    """The Plex server asking whether there is anything to move."""
    auth_error = _authenticate(request, "PLEX_SYNC_TOKEN")
    if auth_error:
        return auth_error
    try:
        moving = bool(json.loads(request.body).get("moving"))
    except (ValueError, AttributeError):
        return JsonResponse({"error": "a JSON object is required"}, status=400)
    return JsonResponse(arrivals.check_in(moving=moving))


@csrf_exempt
@require_POST
def plex_sync_report(request):
    """The Plex server saying how the move went."""
    auth_error = _authenticate(request, "PLEX_SYNC_TOKEN")
    if auth_error:
        return auth_error
    try:
        body = json.loads(request.body)
        error = str(body["error"])
        transfer_ids = [int(pk) for pk in body["transfers"]]
        landed_ids = [int(pk) for pk in body["landed"]]
    except (ValueError, TypeError, KeyError):
        return JsonResponse({"error": "error, transfers and landed are required"}, status=400)
    arrivals.report(error=error, transfer_ids=transfer_ids, landed_ids=landed_ids)
    return JsonResponse({"status": "ok"})
