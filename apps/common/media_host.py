"""Uploaded files on a host of their own (``MEDIA_HOST``).

The same process answers for both hosts. This middleware runs before static
files, sessions and routing, so the media host has nothing but the public
uploads: no pages, no login, no cookies. The main host has no ``/media/`` route
then, because ``MEDIA_URL`` names another host (config/urls.py).
"""

import mimetypes

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.http import Http404, HttpResponse, HttpResponseNotAllowed, HttpResponseNotFound, StreamingHttpResponse
from django.http.request import split_domain_port

# A document opened directly gets an origin of its own and no scripts. Browsers
# do not show a PDF in a sandbox, so that one goes without it.
CONTENT_SECURITY_POLICY = "default-src 'none'; style-src 'unsafe-inline'; media-src 'self'; img-src 'self'"


class MediaHostMiddleware:
    def __init__(self, get_response):
        if not settings.MEDIA_HOST:
            raise MiddlewareNotUsed
        self.get_response = get_response

    def __call__(self, request):
        # Not a plain comparison: "Media.example.org." and "media.example.org:443"
        # are the same host, and must not get the app.
        if split_domain_port(request.get_host().lower())[0] != settings.MEDIA_HOST:
            return self.get_response(request)
        if request.method not in ("GET", "HEAD"):
            return HttpResponseNotAllowed(["GET", "HEAD"])
        try:
            return self._serve(request)
        except Http404:
            return HttpResponseNotFound("Not found", content_type="text/plain")

    @staticmethod
    def _serve(request):
        from config.urls import PUBLIC_MEDIA_PREFIXES, serve_public_media

        path = request.path_info.removeprefix("/media/")
        if (
            not settings.SERVE_MEDIA
            or path == request.path_info
            or not path.startswith(PUBLIC_MEDIA_PREFIXES)
            or ".." in path.split("/")
        ):
            raise Http404
        response = _one_range(request, serve_public_media(request, path, document_root=settings.MEDIA_ROOT))
        is_pdf = mimetypes.guess_type(path)[0] == "application/pdf"
        response["Content-Security-Policy"] = CONTENT_SECURITY_POLICY + ("" if is_pdf else "; sandbox")
        # The image editor reads the picture from a script on the main host.
        response["Access-Control-Allow-Origin"] = settings.APP_URL.rstrip("/")
        return response


def _one_range(request, response):
    """Answer a byte range with that part: videos cannot be seeked otherwise, and Safari does not play them."""
    from apps.composer.views import _RANGE_HEADER_RE, _RangeFileIterator

    if response.status_code != 200:
        return response
    response["Accept-Ranges"] = "bytes"
    match = _RANGE_HEADER_RE.match(request.headers.get("Range", ""))
    if not match or not any(match.groups()):
        return response

    size = int(response["Content-Length"])
    first, last = match.groups()
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    else:
        start, end = max(size - int(last), 0), size - 1
    handle = response.file_to_stream
    if start > end:
        handle.close()
        return HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})

    handle.seek(start)
    part = StreamingHttpResponse(_RangeFileIterator(handle, end - start + 1), status=206)
    for name, value in response.items():
        part[name] = value
    part["Content-Length"] = str(end - start + 1)
    part["Content-Range"] = f"bytes {start}-{end}/{size}"
    return part
