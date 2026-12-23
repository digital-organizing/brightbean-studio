from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import Client

MAIN, MEDIA = "studio.example.org", "media.example.org"
CONTENT = bytes(range(256)) * 4


@pytest.fixture(autouse=True)
def _media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


def _store(name, content=CONTENT):
    path = Path(default_storage.path(name))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _get(path, host=MEDIA, **headers):
    return Client().get(path, headers={"Host": host, **headers})


def test_links_to_uploads_name_the_media_host_and_work_only_there():
    name = default_storage.save("media_library/a.jpg", ContentFile(CONTENT))

    url = default_storage.url(name)

    assert url == f"https://{MEDIA}/media/media_library/a.jpg"
    response = _get("/media/media_library/a.jpg")
    assert b"".join(response.streaming_content) == CONTENT
    assert response["Content-Type"] == "image/jpeg"
    assert not response.cookies
    assert _get("/media/media_library/a.jpg", host=MAIN).status_code == 404


@pytest.mark.parametrize("host", [MEDIA, MEDIA.upper(), f"{MEDIA}.", f"{MEDIA}:443"])
@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/health/",
        "/accounts/login/",
        "/admin/login/",
        "/api/v1/me/",
        "/static/css/dist/styles.css",
        "/static/js/ads-plan.js",
        "/media/",
        "/media/comment_attachments/a.png",
        "/media/media_library/../comment_attachments/a.png",
        "/media/media_library/%2e%2e/comment_attachments/a.png",
    ],
)
def test_the_media_host_has_nothing_else(host, path):
    _store("comment_attachments/a.png")

    response = _get(path, host=host)

    assert response.status_code == 404
    assert not response.cookies


def test_the_media_host_only_reads():
    _store("media_library/a.jpg")

    assert Client().post("/media/media_library/a.jpg", headers={"Host": MEDIA}).status_code == 405


def test_what_a_browser_may_do_with_an_upload():
    _store("media_library/a.html", b"<script>1</script>")
    _store("media_library/a.pdf", b"%PDF-1.4")

    page, pdf = _get("/media/media_library/a.html"), _get("/media/media_library/a.pdf")

    for response in (page, pdf):
        assert "default-src 'none'" in response["Content-Security-Policy"]
        assert "script-src" not in response["Content-Security-Policy"]
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Access-Control-Allow-Origin"] == f"https://{MAIN}"
    assert "sandbox" in page["Content-Security-Policy"]
    assert "sandbox" not in pdf["Content-Security-Policy"]


@pytest.mark.parametrize(
    ("asked", "status", "body", "content_range"),
    [
        ("bytes=0-1", 206, CONTENT[:2], "bytes 0-1/1024"),
        ("bytes=1000-", 206, CONTENT[1000:], "bytes 1000-1023/1024"),
        ("bytes=1000-9999", 206, CONTENT[1000:], "bytes 1000-1023/1024"),
        ("bytes=-4", 206, CONTENT[-4:], "bytes 1020-1023/1024"),
        ("bytes=1024-", 416, b"", "bytes */1024"),
        ("bytes=-0", 416, b"", "bytes */1024"),
        ("bytes=-", 200, CONTENT, None),
        ("bytes=0-1,4-5", 200, CONTENT, None),
        ("", 200, CONTENT, None),
    ],
)
def test_byte_ranges(asked, status, body, content_range):
    _store("media_library/a.mp4")

    response = _get("/media/media_library/a.mp4", Range=asked)

    assert response.status_code == status
    assert b"".join(response) == body
    assert response.get("Content-Range") == content_range
    if status != 416:
        assert response["Content-Length"] == str(len(body))
        assert response["Accept-Ranges"] == "bytes"


@pytest.mark.django_db
def test_pages_on_the_main_host_may_show_uploads():
    policy = dict(
        directive.strip().split(" ", 1)
        for directive in _get("/accounts/login/", host=MAIN)["Content-Security-Policy"].split(";")
    )

    for directive in ("img-src", "media-src", "connect-src"):
        assert f"https://{MEDIA}" in policy[directive].split()
    assert MEDIA not in policy["script-src"]
