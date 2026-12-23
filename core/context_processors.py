from django.conf import settings


def ask_page(request):
    """Lets the nav hide the Ask page where no language model is configured."""
    return {"ask_enabled": bool(settings.ASK_LLM_URL)}
