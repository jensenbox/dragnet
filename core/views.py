from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from . import ask, bitmagnet, putio, services
from .models import AskRequest, DownloadRequest, PlexSync

ADULT_PERMISSION = "core.view_adult_content"
ASK_PROMPT_LENGTH = AskRequest._meta.get_field("prompt").max_length


@login_required
def search(request):
    """Family-facing search. Adult content is excluded at the query level."""
    return _render_search(request, adult=False)


@login_required
@permission_required(ADULT_PERMISSION, raise_exception=True)
def adult_search(request):
    """The adult section: a separate URL that only ever returns xxx results."""
    return _render_search(request, adult=True)


def _render_search(request, *, adult: bool):
    query = request.GET.get("q", "").strip()
    content_type = request.GET.get("content_type", "")
    resolution = request.GET.get("resolution", "")
    video_source = request.GET.get("video_source", "")
    year = request.GET.get("year", "").strip()
    order = request.GET.get("order", "seeders")
    try:
        page = max(1, int(request.GET.get("page", "1")))
    except ValueError:
        page = 1
    if not year.isdigit():
        year = ""

    result = None
    error = None
    try:
        search_input = bitmagnet.build_search_input(
            query=query,
            content_type=content_type,
            resolution=resolution,
            video_source=video_source,
            year=year,
            order=order,
            page=page,
            adult=adult,
        )
        result = bitmagnet.search(search_input)
    except bitmagnet.BitmagnetError as exc:
        error = str(exc)

    if result:
        sent = {
            dr.info_hash: dr
            for dr in DownloadRequest.objects.filter(
                info_hash__in=[item["infoHash"] for item in result["items"]],
                status=DownloadRequest.Status.SENT,
            ).select_related("user")
        }
        for item in result["items"]:
            item["sentRequest"] = sent.get(item["infoHash"])

    context = {
        "adult": adult,
        "adult_folder": settings.PUTIO_ADULT_FOLDER,
        "query": query,
        "content_type": content_type,
        "resolution": resolution,
        "video_source": video_source,
        "year": year,
        "order": order,
        "page": page,
        "result": result,
        "error": error,
        "content_types": bitmagnet.CONTENT_TYPES,
        "video_resolutions": bitmagnet.VIDEO_RESOLUTIONS,
        "video_sources": bitmagnet.VIDEO_SOURCES,
        "order_options": [
            ("seeders", "Most seeders"),
            ("newest", "Newest"),
            ("size", "Largest"),
            ("relevance", "Relevance"),
            ("name", "Name"),
        ],
    }
    return render(request, "core/search.html", context)


def _send(request, *, adult: bool):
    """Shared POST handler for both sections; `adult` only picks the redirect target."""

    info_hash = request.POST.get("info_hash", "")
    title = request.POST.get("title", "")
    magnet_uri = request.POST.get("magnet_uri", "")
    content_type = request.POST.get("content_type", "")
    size = request.POST.get("size") or None
    next_url = request.POST.get("next", "")
    fallback = "adult_search" if adult else "search"
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = fallback

    if not magnet_uri.startswith("magnet:?") or not info_hash or not title:
        messages.error(request, "Invalid download request.")
        return redirect(next_url)

    try:
        result = services.send_download(
            request.user,
            info_hash=info_hash,
            title=title,
            magnet_uri=magnet_uri,
            content_type=content_type,
            size=size,
            force=bool(request.POST.get("force")),
        )
    except services.AdultContentNotPermitted:
        messages.error(request, "You do not have permission to send adult content.")
        return redirect(next_url)
    except services.DuplicateDownload as exc:
        messages.warning(
            request,
            f"“{exc.existing.title}” was {exc}. Use the re-send button to send it again.",
        )
        return redirect(next_url)
    except putio.PutioError as exc:
        messages.error(request, f"put.io rejected the transfer: {exc}")
        return redirect(next_url)

    messages.success(request, f"Sent “{title}” to put.io → {result.destination}/")
    return redirect(next_url)


@require_POST
@login_required
def download(request):
    return _send(request, adult=False)


@require_POST
@login_required
@permission_required(ADULT_PERMISSION, raise_exception=True)
def adult_download(request):
    return _send(request, adult=True)


@login_required
def ask_page(request):
    """Type what you want in plain words; ask.py finds it and sends it to put.io."""
    if not settings.ASK_LLM_URL:
        raise Http404("The Ask page is not configured.")
    mine = AskRequest.objects.filter(user=request.user)
    prompt = ""
    if request.method == "POST":
        prompt = request.POST.get("prompt", "").strip()
        today = mine.filter(created_at__gte=timezone.now() - timedelta(days=1)).count()
        if not prompt:
            messages.error(request, "Type what you would like to download.")
        elif len(prompt) > ASK_PROMPT_LENGTH:
            messages.error(request, f"Keep it under {ASK_PROMPT_LENGTH} characters.")
        elif today >= settings.ASK_REQUESTS_PER_DAY:
            messages.error(
                request, f"That is {today} requests in 24 hours, the most one person can make."
            )
        else:
            ask_request = AskRequest.objects.create(user=request.user, prompt=prompt)
            ask.start()
            return redirect("ask_detail", ask_request.pk)
    return render(
        request,
        "core/ask.html",
        {"prompt": prompt, "prompt_length": ASK_PROMPT_LENGTH, "ask_requests": mine[:20]},
    )


@login_required
def ask_detail(request, pk):
    """One request and its progress. The page fetches itself again until it is done."""
    ask_request = get_object_or_404(
        AskRequest.objects.prefetch_related("items__picks"), pk=pk, user=request.user
    )
    if ask_request.is_unfinished:
        # Picks the work back up if a restart interrupted it.
        ask.start()
    return render(request, "core/ask_detail.html", {"ask_request": ask_request})


@login_required
def file_download(request, pk):
    """Redirect to a short-lived put.io URL for a finished download.

    The link in the "ready" email points here rather than at put.io directly,
    so the file sits behind the same Cloudflare Access login as the rest of
    dragnet and no publicly-fetchable URL is ever created. The signed URL we
    redirect to expires on put.io's own schedule.

    Any signed-in family member may fetch any row, which matches History: the
    log is shared, so the titles are already visible to everyone who can see
    this page. Adult sends have no row at all, and the exclusion below covers
    legacy rows for anyone without the permission.
    """
    rows = DownloadRequest.objects.select_related("user")
    if not request.user.has_perm(ADULT_PERMISSION):
        rows = rows.exclude(destination=services.adult_destination())
    download_request = get_object_or_404(rows, pk=pk)

    if not download_request.putio_file_id:
        messages.error(request, "That download isn't ready yet.")
        return redirect("history")

    try:
        url = putio.download_url(download_request.putio_file_id)
    except putio.PutioError as exc:
        # Most likely the file has since been deleted from put.io.
        messages.error(request, f"put.io could not provide that file: {exc}")
        return redirect("history")
    return redirect(url)


@login_required
def status(request):
    crawler = None
    error = None
    try:
        crawler = bitmagnet.status(since=timezone.now() - timedelta(hours=24))
    except bitmagnet.BitmagnetError as exc:
        error = str(exc)
    # bitmagnet's dashboard has no auth and is LAN-only; deriving it from the
    # request host would render a dead http://dragnet.jensenbox.com:3333 link
    # for anyone arriving through the tunnel. Show it to staff only, and only
    # when an explicit LAN URL is configured.
    dashboard_url = settings.BITMAGNET_DASHBOARD_URL if request.user.is_staff else ""
    return render(
        request,
        "core/status.html",
        {"crawler": crawler, "error": error, "dashboard_url": dashboard_url},
    )


@login_required
def history(request):
    """The shared download log.

    Adult sends are not recorded at all (see services.send_download), so nothing
    routed to the adult folder should ever reach this page. The exclusion below
    stays as defence in depth: it covers rows written before adult sends stopped
    being logged, and any future regression that starts writing them again.

    Filterable by content type and by sender, which together answer the question
    the log exists for: who asked for which book.
    """
    visible = DownloadRequest.objects.select_related("user")
    if not request.user.has_perm(ADULT_PERMISSION):
        visible = visible.exclude(destination=services.adult_destination())

    # Built from everything this viewer may see, deliberately before the filters
    # below — otherwise choosing a sender would collapse the dropdown to that
    # one person and there'd be no way back.
    senders = sorted(set(visible.values_list("user__username", flat=True)))

    content_type = request.GET.get("content_type", "")
    sender = request.GET.get("sender", "")
    rows = visible
    if content_type:
        rows = rows.filter(content_type=content_type)
    if sender:
        rows = rows.filter(user__username=sender)

    return render(
        request,
        "core/history.html",
        {
            "download_requests": rows[:500],
            "content_types": bitmagnet.CONTENT_TYPES,
            "content_type": content_type,
            "senders": senders,
            "sender": sender,
            "plex_sync": PlexSync.current() if settings.PLEX_SYNC_TOKEN else None,
        },
    )


@require_POST
@login_required
def sync_now(request):
    """Have the Plex server move everything put.io has finished, now."""
    PlexSync.current()
    PlexSync.objects.update(requested_at=timezone.now())
    messages.success(request, "The Plex server has been asked to sync. It starts within seconds.")
    return redirect("history")
