"""
WSGI config for dragnet project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dragnet.settings")

application = get_wsgi_application()

from core import ask  # noqa: E402  (needs the app registry)

# Carry on with any request a restart interrupted.
ask.start()
