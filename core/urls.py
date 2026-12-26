from django.urls import path

from . import api, views

urlpatterns = [
    path("", views.search, name="search"),
    path("download/", views.download, name="download"),
    path("ask/", views.ask_page, name="ask"),
    path("ask/<int:pk>/", views.ask_detail, name="ask_detail"),
    path("history/", views.history, name="history"),
    path("sync/", views.sync_now, name="sync_now"),
    # Target of the "your download is ready" email; behind the same login.
    path("files/<int:pk>/", views.file_download, name="file_download"),
    path("status/", views.status, name="status"),
    # The adult section: a separate URL space, gated by core.view_adult_content.
    path("adult/", views.adult_search, name="adult_search"),
    path("adult/download/", views.adult_download, name="adult_download"),
    path("api/download/", api.download, name="api_download"),
    # Called by the Plex server every few seconds, over the LAN.
    path("api/plex-sync/", api.plex_sync, name="api_plex_sync"),
    path("api/plex-sync/report/", api.plex_sync_report, name="api_plex_sync_report"),
]
