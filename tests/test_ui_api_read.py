"""C3 read routes and C5 settings of pipeline/ui over the C6 fixtures."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pipeline.ui import artifacts
from pipeline.ui.app import ReleaseGap, create_app, read_version
from pipeline.ui.settings import Settings

pytestmark = pytest.mark.integration

FIX = Path(__file__).parent / "fixtures" / "ui"


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    monkeypatch.setenv("CHECKPOINT_DB_PATH", str(tmp_path / "ck.db"))
    from pipeline import graph

    monkeypatch.setattr(graph, "CHECKPOINT_DB", tmp_path / "ck.db")
    shutil.copytree(FIX / "processed", tmp_path / "processed")
    return Settings(processed_root=tmp_path / "processed", inbox=FIX / "inbox")


@pytest.fixture
def client(settings) -> TestClient:
    return TestClient(create_app(settings), base_url="http://127.0.0.1")


def test_health_index_and_static(client):
    assert client.get("/health").json() == {"ok": True}
    r = client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert client.get("/static/index.html").status_code == 200


def test_version_is_nearest_tag_and_unknown_outside_git(client, tmp_path):
    body = client.get("/api/version").json()
    assert body["version"] == read_version() and set(body) == {"version", "pipeline_tag", "unreleased"}
    plain = tmp_path / "plain"
    plain.mkdir()
    assert read_version(plain) == "unknown"
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    subprocess.run([*git, "tag", "pipeline-v9.9.9"], cwd=repo, check=True)
    assert read_version(repo) == "pipeline-v9.9.9"


def test_release_gap_counts_unreleased_pipeline_commits_after_fetch(tmp_path):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
    origin, live, dev = tmp_path / "origin.git", tmp_path / "live", tmp_path / "dev"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=dev, check=True)

    def commit(path: str) -> None:
        (dev / path).parent.mkdir(parents=True, exist_ok=True)
        (dev / path).write_text(path)
        subprocess.run([*git, "add", "-A"], cwd=dev, check=True)
        subprocess.run([*git, "commit", "-q", "-m", path], cwd=dev, check=True)

    commit("pipeline/a.py")
    subprocess.run([*git, "tag", "pipeline-v1.0.0"], cwd=dev, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main", "--tags"], cwd=dev, check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(live)], check=True)
    subprocess.run(["git", "checkout", "-q", "pipeline-v1.0.0"], cwd=live, check=True)
    gap = ReleaseGap(live / "pipeline")  # the console runs from a subdirectory
    assert gap() == {"pipeline_tag": "pipeline-v1.0.0", "unreleased": 0}

    for path in ("pipeline/b.py", "services/coach/c.py", "docs/d.md", "config/e.json"):
        commit(path)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=dev, check=True)
    assert gap()["unreleased"] == 0  # fetch throttled
    gap.fetched_at = None
    assert gap() == {"pipeline_tag": "pipeline-v1.0.0", "unreleased": 2}

    shutil.rmtree(origin)
    gap.fetched_at = None
    assert gap() == {"pipeline_tag": "pipeline-v1.0.0", "unreleased": None}
    assert ReleaseGap(tmp_path)() == {"pipeline_tag": None, "unreleased": None}


def test_graph(client):
    g = client.get("/api/graph").json()
    ids = [n["id"] for n in g["nodes"]]
    assert len(ids) == 16 and "__start__" not in ids and "__end__" not in ids
    assert all(set(n) == {"id", "label", "icon"} and n["label"] and n["icon"] for n in g["nodes"])
    edges = {(e["from"], e["to"]) for e in g["edges"]}
    assert ("transcribe", "extract") in edges and ("extract", "kb_curator") in edges
    assert ("bv_youtube", "summarizer") in edges
    assert {("writer", "youtube_metadata"), ("youtube_metadata", "youtube_upload"), ("youtube_upload", "bv_youtube")} <= edges
    assert ("extract", "youtube_upload") not in edges
    assert not any("__" in a or "__" in b for a, b in edges)


def test_runs_list(client):
    body = client.get("/api/runs").json()
    assert body["runs"][0]["run_id"] == "fx-running"
    assert {r["run_id"] for r in body["runs"]} >= {"fx-done", "fx-legacy"}


def test_run_detail(client):
    r = client.get("/api/runs/fx-done").json()
    assert set(r) == {"run_id", "status", "verdict", "profile", "language", "input", "started_at", "ended_at",
                      "hitl_wait_s", "error", "nodes", "telemetry", "pending", "failure", "dry_run", "waiting_packages", "packages", "actions", "action_blockers", "manage",
                      "dismissed", "billing_mode", "engine", "activity"}
    assert r["status"] == "done" and r["profile"] == "sandbox"
    assert len(r["nodes"]) == 16
    assert set(r["telemetry"]) == {"total_s", "work_s", "tokens", "cost_usd", "cost_estimated", "calls", "in_flight",
                                   "per_node"}


def test_unknown_run_is_404(client):
    assert client.get("/api/runs/nope").status_code == 404
    assert client.get("/api/runs/nope/artifacts").status_code == 404
    assert client.get("/api/runs/nope/artifacts/abc").status_code == 404


def test_artifacts_list_and_fetch(client):  # [DT-R2] [DT-D3]
    arts = client.get("/api/runs/fx-done/artifacts").json()["artifacts"]
    assert all(set(a) == {"id", "node", "name", "kind", "bytes"} for a in arts)
    by_kind = {a["kind"]: a for a in arts}
    md = client.get(f"/api/runs/fx-done/artifacts/{by_kind['markdown']['id']}")
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
    png = client.get(f"/api/runs/fx-done/artifacts/{by_kind['image']['id']}")
    assert png.headers["content-type"] == "image/png" and png.content.startswith(b"\x89PNG")
    csv = client.get(f"/api/runs/fx-done/artifacts/{by_kind['csv']['id']}")
    assert csv.headers["content-type"].startswith("text/csv")
    js = client.get(f"/api/runs/fx-done/artifacts/{by_kind['json']['id']}")
    assert js.headers["content-type"].startswith("application/json")
    other = client.get(f"/api/runs/fx-done/artifacts/{by_kind['other']['id']}")
    assert other.headers["content-type"] == "application/octet-stream"


@pytest.mark.parametrize("bad", ["..%2Frun.json", "run.json", "deadbeef", "%2Fetc%2Fpasswd"])
def test_artifact_rejects_anything_not_listed(client, bad):
    assert client.get(f"/api/runs/fx-done/artifacts/{bad}").status_code == 404


def test_artifact_other_run_id_is_404(client):
    arts = client.get("/api/runs/fx-done/artifacts").json()["artifacts"]
    assert client.get(f"/api/runs/fx-legacy/artifacts/{arts[0]['id']}").status_code == 404


def test_text_artifact_capped_at_2mb(client, settings):
    big = settings.processed_root / "fx-done" / "langgraph" / "validator" / "big.txt"
    big.write_bytes(b"a" * (artifacts.TEXT_CAP + 10))
    art = next(a for a in client.get("/api/runs/fx-done/artifacts").json()["artifacts"] if a["name"] == "big.txt")
    r = client.get(f"/api/runs/fx-done/artifacts/{art['id']}")
    assert len(r.content) == artifacts.TEXT_CAP


# ---------- settings (C5) ----------

def test_settings_defaults(monkeypatch):
    for k in ("PIPELINE_UI_PORT", "PIPELINE_UI_PROCESSED_ROOT", "PIPELINE_UI_INBOX", "PIPELINE_UI_PROFILE",
              "PIPELINE_UI_RUNNER", "PIPELINE_UI_NOTION_FIXTURES"):
        monkeypatch.delenv(k, raising=False)
    from pipeline import runtime

    s = Settings.from_env_and_args([])
    assert s == Settings(processed_root=runtime.PROCESSED_ROOT, inbox=runtime.STATE_ROOT / "inbox",
                         runner="real", notion_fixtures=None, profile="sandbox", host="127.0.0.1", port=8820)


def test_settings_env_then_cli_override(tmp_path):
    env = {"PIPELINE_UI_PORT": "9000", "PIPELINE_UI_PROCESSED_ROOT": str(tmp_path / "p"),
           "PIPELINE_UI_INBOX": str(tmp_path / "i"), "PIPELINE_UI_PROFILE": "prod",
           "PIPELINE_UI_RUNNER": "fake", "PIPELINE_UI_NOTION_FIXTURES": str(tmp_path / "n")}
    s = Settings.from_env_and_args([], env)
    assert (s.port, s.profile, s.runner, s.notion_fixtures) == (9000, "prod", "fake", tmp_path / "n")
    s = Settings.from_env_and_args(["--port", "9100", "--profile", "sandbox", "--processed-root", "/x",
                                    "--inbox", "/y"], env)
    assert (s.port, s.profile, s.processed_root, s.inbox) == (9100, "sandbox", Path("/x"), Path("/y"))
    assert s.host == "127.0.0.1"


@pytest.mark.parametrize("env", [{"PIPELINE_UI_PROFILE": "live"}, {"PIPELINE_UI_RUNNER": "mock"}])
def test_settings_reject_bad_values(env):
    with pytest.raises(ValueError):
        Settings.from_env_and_args([], env)


def test_main_runs_uvicorn_on_localhost(monkeypatch, settings):
    import uvicorn

    from pipeline.ui import __main__ as entry

    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port: seen.update(host=host, port=port))
    entry.main(["--port", "8899", "--processed-root", str(settings.processed_root)])
    assert seen == {"host": "127.0.0.1", "port": 8899}
