"""Blog publish target: pushes only to a local bare fixture remote, never a real repo."""
from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import publish as publish_core
from pipeline import publishing_config
from pipeline.nodes.wordpress_draft import node_wordpress_draft
from pipeline.publish import blog, package

pytestmark = pytest.mark.integration
_real_page_title = blog._page_title  # the autouse `pages` fixture replaces it


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path) -> Path:
    bare = tmp_path / "site.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(bare), str(seed))
    (seed / "README.md").write_text("site\n")
    _git(seed, "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "seed")
    _git(seed, "push", "origin", "HEAD:main")
    return bare


@pytest.fixture
def config(tmp_path, monkeypatch, remote):
    def setup(**blog_over) -> dict:
        cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
        cfg["blog"].update({"mode": "manual", "repo_url": str(remote),
                            "url_template": "https://blog.test/{yyyy}/{mm}/{dd}/{slug}/", **blog_over})
        cfg["wordpress"]["mode"] = "off"
        path = tmp_path / "publishing.json"
        path.write_text(json.dumps(cfg))
        monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
        monkeypatch.setenv("PIPELINE_PROFILE", "prod")
        key = tmp_path / "deploy_key"
        key.write_text("k")
        monkeypatch.setenv("BLOG_DEPLOY_KEY", str(key))  # a file-path remote never runs ssh
        return cfg
    return setup


_HOME, _URL = "https://blog.test/", "https://blog.test/2026/10/30/heat-the-teacher/"
_LIVE = (200, "Heat: the Teacher! · Pain for Wisdom")  # the post page as the site renders its <title>


@pytest.fixture(autouse=True)
def pages(monkeypatch) -> dict:
    """(status, title) the site answers per url; a url's answers pop in order, the last one repeats."""
    answers = {_HOME: [(200, "Pain for Wisdom")], _URL: [_LIVE]}
    monkeypatch.setattr(blog, "_page_title", lambda url, *_: answers[url].pop(0) if len(answers[url]) > 1 else answers[url][0])
    monkeypatch.setattr(blog, "LIVE_INTERVAL_S", 0)
    return answers


@pytest.fixture
def notion(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr("pipeline.notion_client.update_blog_page_url", lambda *a, **kw: calls.append((a, kw)))
    return calls


def _run(tmp_path: Path, **fields) -> Path:
    rd = tmp_path / "run" / "langgraph"
    image = rd / "wordpress-draft" / "featured.JPG"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"jpg")
    pkg = blog.new_package("manual", title="Heat: the Teacher!", body="Body **text**.\n", excerpt="Ex", tags=["heat"],
                           youtube_url="https://youtu.be/abc", date="2026-10-30", notion_blog_page_id="page-1", image=image)
    package.write(rd, {**pkg, "fields": {**pkg["fields"], **fields}})
    return rd


def test_publish_pushes_post_and_image_and_writes_back(tmp_path, config, remote, notion):
    config()
    rd = _run(tmp_path)
    done = publish_core.run_target(rd, "blog")
    assert done["status"] == "published", done["error"]
    assert done["result"]["url"] == "https://blog.test/2026/10/30/heat-the-teacher/"
    assert done["result"]["id"] == _git(remote, "rev-parse", "main")
    post = _git(remote, "show", "main:src/content/posts/heat-the-teacher.md")
    assert post.startswith('---\ntitle: "Heat: the Teacher!"\ndate: "2026-10-30"\nslug: "heat-the-teacher"\n')
    assert 'image: "heat-the-teacher.jpg"' in post and post.endswith("---\n\nBody **text**.")
    assert _git(remote, "show", "main:public/images/heat-the-teacher.jpg") == "jpg"
    assert notion == [(("page-1", "https://blog.test/2026/10/30/heat-the-teacher/"),
                       {"url_property": "Blog URL", "status": "Published", "excerpt": "Ex"})]


def test_republish_of_same_post_adds_no_commit(tmp_path, config, remote, notion):
    config()
    rd = _run(tmp_path)
    first = blog.publish(rd, package.read(rd, "blog"))
    assert blog.publish(rd, package.read(rd, "blog")) == first
    assert _git(remote, "rev-list", "--count", "main") == "2"


@pytest.mark.parametrize("over,fields,error", [
    ({"repo_url": ""}, {}, "the site is not set up"),
    ({"url_template": ""}, {}, "the site is not set up"),
    ({}, {"slug": "../escape"}, "slug:"),
    ({}, {"date": "30/10/26"}, "date:"),
    ({"content_dir": "../outside"}, {}, "leaves the site repo"),
])
def test_refused_before_anything_is_pushed(tmp_path, config, remote, notion, over, fields, error):
    config(**over)
    rd = _run(tmp_path, **fields)
    done = publish_core.run_target(rd, "blog")
    assert done["status"] == "failed" and error in done["error"]
    assert _git(remote, "rev-list", "--count", "main") == "1" and notion == []


def test_publish_waits_until_the_page_shows_the_post(tmp_path, config, notion, pages):
    config()
    pages[_URL] = [(0, ""), (404, ""), (200, "Pain for Wisdom"), _LIVE]
    assert publish_core.run_target(_run(tmp_path), "blog")["status"] == "published"
    assert pages[_URL] == [_LIVE] and len(notion) == 1


def test_page_never_live_fails_after_push_without_notion(tmp_path, config, remote, notion, pages, monkeypatch):
    config()
    pages[_URL] = [(404, "")]
    monkeypatch.setattr(blog, "LIVE_TIMEOUT_S", 0)
    done = publish_core.run_target(_run(tmp_path), "blog")
    sha = _git(remote, "rev-parse", "main")
    assert done["status"] == "failed" and notion == []
    assert done["error"] == (f"RuntimeError: pushed {sha} but https://blog.test/2026/10/30/heat-the-teacher/"
                             " not live after 0s (last status 404, title '')")


@pytest.mark.parametrize("key", ["", "missing"])
def test_deploy_key_preflight_refuses_before_clone(tmp_path, config, remote, notion, monkeypatch, key):
    config()
    monkeypatch.setenv("BLOG_DEPLOY_KEY", str(tmp_path / key) if key else "")
    done = publish_core.run_target(_run(tmp_path), "blog")
    assert done["status"] == "failed" and "BLOG_DEPLOY_KEY" in done["error"] and "OPERATIONS.md §9" in done["error"]
    assert _git(remote, "rev-list", "--count", "main") == "1" and notion == []


def test_failed_write_back_does_not_fail_a_pushed_post(tmp_path, config, monkeypatch):
    config()
    def boom(*a, **kw):
        raise RuntimeError("notion down")

    monkeypatch.setattr("pipeline.notion_client.update_blog_page_url", boom)
    rd = _run(tmp_path)
    assert publish_core.run_target(rd, "blog")["status"] == "published"
    assert "notion down" in (rd / "blog-publish" / "NOTION_UPDATE_FAILED.md").read_text()


@pytest.fixture
def cleared(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr("pipeline.notion_client.clear_blog_page_url", lambda *a, **kw: calls.append((a, kw)))
    return calls


def _published(tmp_path: Path, pages: dict) -> Path:
    """A published post; from then on its page answers the home page (Pages' old fallback for a gone path)."""
    rd = _run(tmp_path)
    assert publish_core.run_target(rd, "blog")["status"] == "published"
    pages[_URL] = [(200, "Pain for Wisdom")]
    return rd


def _files(remote: Path) -> str:
    return _git(remote, "ls-tree", "-r", "--name-only", "main")


def test_unpublish_removes_post_and_image_clears_notion_and_can_publish_again(tmp_path, config, remote, notion, cleared, pages):
    config()
    rd = _published(tmp_path, pages)
    url = "https://blog.test/2026/10/30/heat-the-teacher/"
    pages[url] = [(200, "Heat: the Teacher! · Pain for Wisdom"), (200, "Pain for Wisdom")]  # Pages still building, then gone
    done = publish_core.unpublish_target(rd, "blog")
    assert done["status"] == "unpublished" and done["result"] is None and done["error"] is None
    assert done["unpublished"] == {"id": _git(remote, "rev-parse", "main"), "url": url}
    assert _files(remote) == "README.md"
    assert _git(remote, "log", "-1", "--format=%s", "main") == "unpublish: Heat: the Teacher!"
    assert cleared == [(("page-1",), {"url_property": "Blog URL"})]
    assert not package.lock_path(rd, "blog").exists()
    pages[url] = [_LIVE]
    assert publish_core.run_target(rd, "blog")["status"] == "published"  # unpublished is republishable
    assert "src/content/posts/heat-the-teacher.md" in _files(remote)


def test_unpublish_of_a_post_recorded_on_the_old_host_polls_that_host(tmp_path, config, notion, cleared, pages):
    """url_template moved to the custom domain; a post published before keeps its pages.dev url."""
    config()
    rd = _published(tmp_path, pages)
    old = "https://painforwisdom-site.pages.dev/2026/10/30/heat-the-teacher/"
    pkg = package.read(rd, "blog")
    package.write(rd, {**pkg, "result": {**pkg["result"], "url": old}})
    del pages[_URL], pages[_HOME]  # a fetch of the template's host would raise KeyError and fail the unpublish
    pages[old] = [_LIVE, (200, "Pain for Wisdom")]
    pages["https://painforwisdom-site.pages.dev/"] = [(200, "Pain for Wisdom")]
    done = publish_core.unpublish_target(rd, "blog")
    assert done["status"] == "unpublished", done["error"]
    assert done["unpublished"]["url"] == old and len(cleared) == 1


def test_unpublish_retry_after_a_pushed_removal_adds_no_commit(tmp_path, config, remote, notion, cleared, pages):
    config()
    rd = _published(tmp_path, pages)
    package.write(rd, {**package.read(rd, "blog"), "status": "unpublishing"})  # as the console leaves it
    blog.unpublish(rd, package.read(rd, "blog"))
    count = _git(remote, "rev-list", "--count", "main")
    blog.unpublish(rd, package.read(rd, "blog"))
    assert _git(remote, "rev-list", "--count", "main") == count == "3"


def test_unpublish_404_counts_as_gone(tmp_path, config, notion, cleared, pages):
    config()
    rd = _published(tmp_path, pages)
    pages["https://blog.test/2026/10/30/heat-the-teacher/"] = [(404, "")]
    assert publish_core.unpublish_target(rd, "blog")["status"] == "unpublished"


def test_unpublish_still_live_keeps_it_published_with_the_error(tmp_path, config, remote, notion, cleared, pages, monkeypatch):
    config()
    rd = _published(tmp_path, pages)
    pages["https://blog.test/2026/10/30/heat-the-teacher/"] = [(200, "Heat: the Teacher! · Pain for Wisdom")]
    monkeypatch.setattr(blog, "LIVE_TIMEOUT_S", 0)
    done = publish_core.unpublish_target(rd, "blog")
    sha = _git(remote, "rev-parse", "main")
    assert done["status"] == "published" and done["result"]["url"] and cleared == []
    assert done["error"] == ("unpublish failed: RuntimeError: pushed " + sha + " but https://blog.test/2026/10/30/heat-the-teacher/"
                             " still serves the post after 0s (last status 200, title 'Heat: the Teacher! · Pain for Wisdom')")


def test_unpublish_failed_notion_clear_does_not_fail_it(tmp_path, config, notion, pages, monkeypatch):
    config()
    rd = _published(tmp_path, pages)

    def boom(*a, **kw):
        raise RuntimeError("notion down")

    monkeypatch.setattr("pipeline.notion_client.clear_blog_page_url", boom)
    assert publish_core.unpublish_target(rd, "blog")["status"] == "unpublished"
    assert "notion down" in (rd / "blog-publish" / "NOTION_UPDATE_FAILED.md").read_text()


@pytest.mark.parametrize("status", ["pending", "failed", "publishing"])
def test_unpublish_refuses_a_package_that_is_not_published(tmp_path, config, status):
    config()
    rd = _run(tmp_path)
    package.write(rd, {**package.read(rd, "blog"), "status": status})
    with pytest.raises(ValueError, match=f"blog is {status}, not published"):
        publish_core.unpublish_target(rd, "blog")
    assert not package.lock_path(rd, "blog").exists()


def test_unpublish_has_no_other_target(tmp_path):
    with pytest.raises(ValueError, match="wordpress has no unpublish"):
        publish_core.unpublish_target(tmp_path, "wordpress")


def _fake_urlopen(monkeypatch, final_url: str, page: bytes) -> list:
    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def geturl(self):
            return final_url

        def read(self, n):
            return page

    seen: list = []
    monkeypatch.setattr(blog.urllib.request, "urlopen", lambda req, timeout: seen.append(req) or Resp())
    return seen


def test_page_title_reads_and_unescapes_the_title(monkeypatch):
    page = b"<html><head><TITLE>\n  i wasn&#39;t racing \xc2\xb7 Pain for Wisdom\n</TITLE></head></html>"
    seen = _fake_urlopen(monkeypatch, "https://x.test/", page)
    assert _real_page_title("https://x.test/") == (200, "i wasn't racing · Pain for Wisdom")
    assert seen[0].get_header("User-agent") == "painforwisdom-pipeline"  # Cloudflare 403s urllib's default


@pytest.mark.parametrize("final_url, expected", [
    ("https://blog.painforwisdom.com/2026/04/16/a-post/", 200),  # served by the host itself
    ("https://blog.painforwisdom.com/2026/04/16/a-post", 200),  # a same-host slash redirect is fine
    ("http://blog.painforwisdom.com/2026/04/16/a-post/", 200),  # scheme is ignored
    ("https://Blog.PainForWisdom.com/2026/04/16/a-post/", 200),  # host case is ignored
    ("https://blog.painforwisdom.com:443/2026/04/16/a-post/", 200),  # an explicit port is ignored
    ("https://www.blog.painforwisdom.com/2026/04/16/a-post/", 0),  # a subdomain is another host
    ("https://painforwisdom.wordpress.com/2026/04/16/a-post/", 0),  # the pre-cutover 302 to WordPress.com
])
def test_page_title_counts_only_answers_from_the_url_own_host(monkeypatch, final_url, expected):
    _fake_urlopen(monkeypatch, final_url, b"<title>A post \xc2\xb7 Pain for Wisdom</title>")
    status, title = _real_page_title("https://blog.painforwisdom.com/2026/04/16/a-post/")
    assert (status, title) == ((200, "A post · Pain for Wisdom") if expected else (0, ""))


@pytest.mark.parametrize("path, status", [
    ("/post/", 200),
    ("/slash", 200),  # same-host relative redirect
    ("/upper", 200),  # same host, upper-case letters, explicit port
    ("/elsewhere", 0),  # another host that answers 200
    ("/elsewhere-404", 0),  # another host that answers 404 is not our 404
    ("/missing/", 404),
    ("/loop", 302),  # redirect loop: urllib gives up with a 3xx, polling goes on
    ("/no-location", 302),  # 3xx without Location
])
def test_page_title_follows_real_redirects_and_never_raises(blog_site, path, status):
    port = blog_site.url.rsplit(":", 1)[1]
    blog_site.routes.update({
        "/post/": (200, "A post", None), "/slash": (302, None, "/post/"),
        "/upper": (302, None, f"http://LocalHost:{port}/post/"), "/elsewhere": (302, None, blog_site.other + "/post/"),
        "/elsewhere-404": (302, None, blog_site.other + "/missing/"), "/loop": (302, None, "/loop"),
        "/no-location": (302, None, None)})
    assert _real_page_title(blog_site.url + path)[0] == status


@pytest.fixture
def real_http(monkeypatch):
    """Undo the autouse fakes: the blog module fetches pages for real (from a local server only)."""
    monkeypatch.setattr(blog, "_page_title", _real_page_title)
    monkeypatch.setattr(blog, "LIVE_TIMEOUT_S", 0)  # one fetch, then the verdict


@pytest.fixture
def blog_site():
    """A real local site. `routes[path]` is (status, raw <title> as the site renders it or None, Location or None).

    `url` (localhost) plays the blog host; `other` (127.0.0.1, same server) plays another host.
    """
    routes: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            status, title, location = routes.get(self.path, (404, "Not found · Pain for Wisdom", None))
            body = f"<html><head><title>{title}</title></head></html>".encode() if title is not None else b""
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    yield SimpleNamespace(url=f"http://localhost:{port}", other=f"http://127.0.0.1:{port}", routes=routes)
    server.shutdown()
    server.server_close()


_POST = "/2026/10/30/heat-the-teacher/"


@pytest.mark.parametrize("fields, path, rendered, live", [
    ({}, _POST, "Heat: the Teacher! · Pain for Wisdom", True),
    ({}, _POST, "Pain for Wisdom", False),  # a 200 from the blog host that is not this post
    ({}, _POST, "Another post · Pain for Wisdom", False),
    ({"title": "Heat"}, _POST, "Heat: the Teacher! · Pain for Wisdom", False),  # an edited title, old build still up
    ({"title": "Don't Run & Hide", "slug": "dont-run-hide"}, "/2026/10/30/dont-run-hide/",
     "Don&#39;t Run &amp; Hide · Pain for Wisdom", True),  # entities as Astro writes them
    ({"title": "The Gap Between Can’t & Won’t", "slug": "the-gap"}, "/2026/10/30/the-gap/",
     "The Gap Between Can’t &amp; Won’t · Pain for Wisdom", True),
    ({"title": "Heat  the\tTeacher"}, _POST, "Heat the Teacher · Pain for Wisdom", True),  # whitespace collapses
    ({}, _POST, "Heat: the Teacher!", True),  # the bare title
    ({}, _POST, "Heat: the Teacher! · Another site", False),  # the full rendered title, not a prefix of it
    ({}, _POST, "Heat: the Teacher! · Pain for Wisdom · Page 2", False),
])
def test_publish_is_live_only_when_the_blog_host_serves_the_post_title(
        tmp_path, config, notion, real_http, blog_site, fields, path, rendered, live):
    config(url_template=blog_site.url + "/{yyyy}/{mm}/{dd}/{slug}/")
    blog_site.routes[path] = (200, rendered, None)
    done = publish_core.run_target(_run(tmp_path, **fields), "blog")
    assert (done["status"] == "published") is live, done["error"]
    assert len(notion) == int(live)
    if not live:
        assert "not live after 0s" in done["error"]


def test_publish_is_not_live_when_the_url_redirects_to_another_host_with_the_title(
        tmp_path, config, notion, real_http, blog_site):
    config(url_template=blog_site.url + "/{yyyy}/{mm}/{dd}/{slug}/")
    blog_site.routes[_POST] = (302, None, blog_site.other + "/copy/")  # the pre-cutover 302 to WordPress.com
    blog_site.routes["/copy/"] = (200, "Heat: the Teacher! · Pain for Wisdom", None)
    done = publish_core.run_target(_run(tmp_path), "blog")
    assert done["status"] == "failed" and "not live after 0s" in done["error"] and notion == []


@pytest.mark.parametrize("post, gone", [
    ((404, None, None), True),
    ((200, "Pain for Wisdom", None), True),  # the old Pages fallback: the home page on the post's path
    ((200, "Heat: the Teacher! · Pain for Wisdom", None), False),
    ((302, None, "{other}/"), False),  # another site's home page with the same title is not our home page
    ((302, None, "{other}/missing/"), False),  # another site's 404 says nothing about ours
])
def test_wait_gone_only_believes_the_url_own_host(real_http, blog_site, post, gone):
    status, title, location = post
    blog_site.routes["/"] = (200, "Pain for Wisdom", None)
    blog_site.routes[_POST] = (status, title, location and location.format(other=blog_site.other))
    if gone:
        blog._wait_gone(blog_site.url + _POST, "abc123")
    else:
        with pytest.raises(RuntimeError, match="still serves the post after 0s"):
            blog._wait_gone(blog_site.url + _POST, "abc123")


@pytest.mark.parametrize("title", ["Pain for Wisdom", "pain  for WISDOM"])
def test_publish_refuses_a_post_titled_like_the_site_before_pushing(tmp_path, config, remote, notion, title):
    """Its page would carry the home page's <title>: neither live nor gone could be told from the page."""
    config()
    done = publish_core.run_target(_run(tmp_path, title=title, slug="pain-for-wisdom"), "blog")
    assert done["status"] == "failed" and "title:" in done["error"] and "Pain for Wisdom" in done["error"]
    assert _git(remote, "rev-list", "--count", "main") == "1" and notion == []


def _recorded_on(rd: Path, url: str) -> None:
    """The package as a publish before the switch left it: published, its url on the old host."""
    pkg = package.read(rd, "blog")
    package.write(rd, {**pkg, "status": "published", "result": {"id": "old-sha", "url": url}})


@pytest.mark.parametrize("post, gone", [
    ((404, None, None), True),  # removed on the new host
    ((200, "Pain for Wisdom", None), True),  # the home page fallback on the new host
    ((200, "Heat: the Teacher! · Pain for Wisdom", None), False),  # still served on the new host
])
def test_unpublish_of_a_pages_dev_url_follows_its_redirect_to_the_template_host(
        tmp_path, config, cleared, real_http, blog_site, post, gone):
    """After cutover pages.dev 301s to the custom domain: `url` plays pages.dev, `other` the domain.

    One server answers both hosts, so the new host's paths carry a /moved prefix.
    """
    config(url_template=blog_site.other + "/{yyyy}/{mm}/{dd}/{slug}/")
    rd = _run(tmp_path)
    _recorded_on(rd, blog_site.url + _POST)
    blog_site.routes.update({_POST: (301, None, blog_site.other + "/moved" + _POST),
                             "/": (301, None, blog_site.other + "/moved/"),
                             "/moved" + _POST: post, "/moved/": (200, "Pain for Wisdom", None)})
    done = publish_core.unpublish_target(rd, "blog")
    if gone:
        assert done["status"] == "unpublished", done["error"]
        assert len(cleared) == 1
    else:
        assert done["status"] == "published" and "still serves the post after 0s" in done["error"]
        assert cleared == []


@pytest.mark.parametrize("final_url, status", [
    ("https://painforwisdom-site.pages.dev/2026/10/30/a-post/", 200),  # the probed url's own host
    ("https://blog.painforwisdom.com/2026/10/30/a-post/", 200),  # the site's canonical host (url_template)
    ("https://painforwisdom.wordpress.com/2026/10/30/a-post/", 0),  # any third host is no answer
])
def test_page_title_accepts_the_probed_host_and_the_site_host_only(monkeypatch, final_url, status):
    _fake_urlopen(monkeypatch, final_url, b"<title>A post</title>")
    got = _real_page_title("https://painforwisdom-site.pages.dev/2026/10/30/a-post/", "blog.painforwisdom.com")
    assert got == ((200, "A post") if status else (0, ""))


def test_page_title_counts_a_third_host_404_as_no_answer(monkeypatch):
    def urlopen(req, timeout):
        raise urllib.error.HTTPError("https://painforwisdom.wordpress.com/x/", 404, "Not Found", {}, None)

    monkeypatch.setattr(blog.urllib.request, "urlopen", urlopen)
    assert _real_page_title("https://painforwisdom-site.pages.dev/x/", "blog.painforwisdom.com") == (0, "")
    monkeypatch.setattr(blog.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(
        urllib.error.HTTPError("https://blog.painforwisdom.com/x/", 404, "Not Found", {}, None)))
    assert _real_page_title("https://painforwisdom-site.pages.dev/x/", "blog.painforwisdom.com") == (404, "")


def test_unpublish_keeps_polling_through_5xx_until_the_page_is_gone(tmp_path, config, notion, cleared, pages):
    config()
    rd = _published(tmp_path, pages)
    pages[_URL] = [(503, ""), (502, ""), (404, "")]
    assert publish_core.unpublish_target(rd, "blog")["status"] == "unpublished"
    assert pages[_URL] == [(404, "")] and len(cleared) == 1


def test_unpublish_ending_on_5xx_stays_published_with_the_error(tmp_path, config, notion, cleared, pages, monkeypatch):
    config()
    rd = _published(tmp_path, pages)
    pages[_URL] = [(503, "")]
    monkeypatch.setattr(blog, "LIVE_TIMEOUT_S", 0)
    done = publish_core.unpublish_target(rd, "blog")
    assert done["status"] == "published" and done["result"]["url"] == _URL and cleared == []
    assert done["error"].endswith("still serves the post after 0s (last status 503, title '')")


def _state(tmp_path: Path) -> dict:
    rd = tmp_path / "node" / "langgraph"
    rd.mkdir(parents=True)
    return {"run_dir": str(rd), "blog_post_title": "My title", "blog_post_text": "**Title:** My title\n\nBody.",
            "video_date": "2026-10-30", "featured_image_path": "", "themes_attached": ["hard-things"],
            "notion_blog_page_id": "page-1", "youtube_url": ""}


@pytest.mark.parametrize("mode", ["off", "manual"])
def test_node_writes_blog_package_by_mode(tmp_path, config, mode):
    config(mode=mode)
    state = _state(tmp_path)
    node_wordpress_draft(state)
    pkg = package.read(Path(state["run_dir"]), "blog")
    if mode == "off":
        assert pkg is None
        return
    assert pkg["status"] == "pending" and pkg["fields"]["slug"] == "my-title" and pkg["fields"]["date"] == "2026-10-30"
    assert pkg["fields"]["tags"] == ["painforwisdom", "hard things"] and "**Title:**" not in pkg["fields"]["body"]
    assert package.validate_fields(pkg, pkg["fields"]) == []


def test_node_auto_mode_pushes_once(tmp_path, config, remote, notion, pages):
    config(mode="auto")
    pages["https://blog.test/2026/10/30/my-title/"] = [(200, "My title · Pain for Wisdom")]
    state = _state(tmp_path)
    node_wordpress_draft(state)
    node_wordpress_draft(state)  # second inbound edge
    assert package.read(Path(state["run_dir"]), "blog")["status"] == "published"
    assert _git(remote, "rev-list", "--count", "main") == "2" and len(notion) == 1
