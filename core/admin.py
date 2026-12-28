from django.contrib import admin

from .models import AskItem, AskPick, AskRequest, DownloadRequest


@admin.register(DownloadRequest)
class DownloadRequestAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "user",
        "status",
        "size",
        "ready_at",
        "refused_at",
        "notified_at",
        "created_at",
    )
    list_filter = ("status", "user")
    search_fields = ("title", "info_hash")
    readonly_fields = ("created_at",)


@admin.register(AskRequest)
class AskRequestAdmin(admin.ModelAdmin):
    list_display = ("prompt", "user", "status", "created_at")
    list_filter = ("status", "user")


@admin.register(AskItem)
class AskItemAdmin(admin.ModelAdmin):
    list_display = ("title", "kind", "year", "seasons", "status", "request")
    list_filter = ("status", "kind")


@admin.register(AskPick)
class AskPickAdmin(admin.ModelAdmin):
    list_display = ("name", "label", "size", "status", "item")
    list_filter = ("status",)
