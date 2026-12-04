"""No unresolved [[link:...]] marker can be published (review of PR #164, point B)."""
from __future__ import annotations

import pipeline.publish as publish
from pipeline.publish import package, run_target, specs


def _pkg(tmp_path, body):
    fields = {"title": "t", "slug": "t", "date": "2026-11-18", "body": body, "excerpt": "", "tags": [],
              "youtube_url": ""}
    return package.write(tmp_path, package.new_package("blog", "manual", fields, specs.BLOG))


def test_publish_validation_rejects_a_link_marker(tmp_path):
    pkg = _pkg(tmp_path, "See [[link:2026-01-01-x]].")
    errors = package.validate_fields(pkg, pkg["fields"])
    assert any("[[link:" in e for e in errors)


def test_saving_a_draft_with_a_marker_is_allowed(tmp_path):
    pkg = _pkg(tmp_path, "See [[link:2026-01-01-x]].")
    assert package.validate_fields(pkg, pkg["fields"], required=False) == []


def test_clean_body_validates(tmp_path):
    pkg = _pkg(tmp_path, "Plain body.")
    assert package.validate_fields(pkg, pkg["fields"]) == []


def test_run_target_refuses_a_marker_before_the_adapter(tmp_path, monkeypatch):
    called = []
    monkeypatch.setitem(publish.TARGETS, "blog", lambda rd, p: called.append(1) or {})
    _pkg(tmp_path, "See [[link:2026-01-01-x]].")
    done = run_target(tmp_path, "blog")
    assert done["status"] == "failed" and "[[link:" in done["error"]
    assert called == []
