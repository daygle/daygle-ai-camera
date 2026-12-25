"""HTTP requests that must reach the configured address and no other."""
from __future__ import annotations

import urllib.request
from typing import Any


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Report a redirect as the HTTP error it is instead of following it.

    urllib repeats a redirected POST as a GET without its body, so any page
    answering 200 would pass for a successful request. It also sends the
    Authorization header on to whichever host the answer names.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(NoRedirectHandler)

# Shown with the HTTP status when a configured server answers with a redirect.
REDIRECT_HINT = 'The server redirects to another address; enter that address as the server URL.'


def urlopen_no_redirect(request: urllib.request.Request, timeout: float) -> Any:
    """``urllib.request.urlopen`` that raises ``HTTPError`` for a redirect."""
    return _opener.open(request, timeout=timeout)


def is_redirect(status: int) -> bool:
    return 300 <= status < 400
