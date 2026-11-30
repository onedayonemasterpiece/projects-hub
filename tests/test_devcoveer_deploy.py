import fcntl
import os
from pathlib import Path
import threading


import pytest

from deploy import devcoveer_install as deploy
from deploy.devcoveer_install import (
    DeployError,
    deployment_lock,
    require_main_history,
    prune_old_releases,
    render_env,
    select_provider_environment,
)


def test_provider_environment_is_minimal_and_uses_only_projects_hub_fallback():
    selected = select_provider_environment(
        {
            "AI_SUPABASE_URL": "https://authority.example",
            "AI_SUPABASE_SECRET_KEY": "authority-secret",
            "GOOGLE_API_KEY": "wrong-one",
            "GOOGLE_API_KEY2": "wrong-two",
            "GOOGLE_API_KEY3": "wrong-three",
            "GOOGLE_API_KEY4": "projects-hub-fallback",
            "GOOGLE_API_KEY5": "wrong-five",
            "SUPABASE_URL": "unrelated-product-db",
            "SUPABASE_KEY": "unrelated-product-key",
        }
    )
    assert selected == {
        "AI_SUPABASE_URL": "https://authority.example",
        "AI_SUPABASE_SECRET_KEY": "authority-secret",
        "GOOGLE_API_KEY4": "projects-hub-fallback",
    }


def test_provider_environment_requires_shared_authority_pair():
    with pytest.raises(DeployError):
        select_provider_environment({"GOOGLE_API_KEY4": "fallback-only"})


def test_render_env_rejects_multiline_values():
    with pytest.raises(DeployError):
        render_env({"AI_RESOURCE_CONTROL_URL": "one\ntwo"})


def test_deploy_no_longer_depends_on_supabase_or_yandex_auth_mode():
    source = Path("deploy/devcoveer_install.py").read_text(encoding="utf-8")
    assert '"first_party_invite+loopback_dev"' in source
    assert '"public_yandex+loopback_dev"' not in source
    assert "AUTH_SUPABASE_URL" not in source
    assert "AUTH_PUBLISHABLE_ALIASES" not in source


def _release_dir(root: Path, sha: str, *, mtime_ns: int) -> Path:
    path = root / sha
    path.mkdir()
    marker = path / ".release.json"
    marker.write_text('{"status":"ready"}\n', encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def test_release_retention_preserves_current_and_previous(tmp_path, monkeypatch):
    releases = tmp_path / "releases"
    releases.mkdir()
    current = "1" * 40
    previous = "2" * 40
    old_a = "3" * 40
    old_b = "4" * 40
    for index, sha in enumerate((current, previous, old_a, old_b), 1):
        _release_dir(releases, sha, mtime_ns=index * 1_000_000)

    monkeypatch.setattr(deploy, "RELEASES_ROOT", releases)
    monkeypatch.setattr(deploy, "CURRENT_LINK", tmp_path / "current")

    result = prune_old_releases(current, str(releases / previous))

    assert result["preserved"] == sorted([current, previous])
    assert result["removed"] == sorted([old_a, old_b])
    assert result["skipped"] == []
    assert sorted(path.name for path in releases.iterdir()) == sorted(
        [current, previous]
    )


def test_release_retention_keeps_newest_rollback_when_previous_missing(
    tmp_path, monkeypatch
):
    releases = tmp_path / "releases"
    releases.mkdir()
    current = "a" * 40
    older = "b" * 40
    newest = "c" * 40
    _release_dir(releases, current, mtime_ns=1_000_000)
    _release_dir(releases, older, mtime_ns=2_000_000)
    _release_dir(releases, newest, mtime_ns=3_000_000)

    monkeypatch.setattr(deploy, "RELEASES_ROOT", releases)
    monkeypatch.setattr(deploy, "CURRENT_LINK", tmp_path / "current")

    result = prune_old_releases(current, None)

    assert result["preserved"] == sorted([current, newest])
    assert result["removed"] == [older]
    assert sorted(path.name for path in releases.iterdir()) == sorted([current, newest])


def test_production_devcoveer_escapes_backend_mount_namespace_without_weakening_it():
    installer = Path("deploy/devcoveer_install.py").read_text(encoding="utf-8")
    bridge = Path("scripts/run_devcoveer_mcp.sh").read_text(encoding="utf-8")

    assert '"PrivateTmp=true"' in installer
    assert '"ProtectSystem=strict"' in installer
    assert '"ProtectHome=read-only"' in installer
    assert '"NoNewPrivileges=true"' in installer
    assert '"PROJECTS_HUB_DEVCOVEER_COMMAND"' in installer
    assert 'source/scripts/run_devcoveer_mcp.sh' in installer
    assert '"PROJECTS_HUB_SELF_REPOSITORY": REPOSITORY' in installer
    assert '"PROJECTS_HUB_SELF_DEVCOVEER_PROJECT": "projects-hub-owner"' in installer

    assert "/usr/bin/systemd-run --user --pipe --wait --collect --quiet" in bridge
    assert "/home/dev/.local/bin/codex-mcp-server" in bridge
    assert "ProtectSystem" not in bridge
    assert "ProtectHome" not in bridge

def test_deployment_lock_serializes_independent_file_descriptors(
    tmp_path, monkeypatch
):
    state_root = tmp_path / "state"
    lock_path = state_root / "deploy.lock"
    monkeypatch.setattr(deploy, "STATE_ROOT", state_root)
    monkeypatch.setattr(deploy, "DEPLOY_LOCK", lock_path)

    state_root.mkdir()
    first = lock_path.open("a+")
    fcntl.flock(first.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    entered = threading.Event()
    finished = threading.Event()
    errors: list[BaseException] = []

    def contender():
        try:
            with deployment_lock(timeout_seconds=2):
                entered.set()
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=contender, daemon=True)
    thread.start()
    try:
        assert not entered.wait(0.15)
        fcntl.flock(first.fileno(), fcntl.LOCK_UN)
        assert entered.wait(1.5)
        assert finished.wait(1.5)
        assert errors == []
    finally:
        first.close()
        thread.join(timeout=1)


def test_deploy_wraps_entire_transaction_in_process_lock(monkeypatch):
    events: list[str] = []

    class FakeLock:
        def __enter__(self):
            events.append("lock-enter")

        def __exit__(self, exc_type, exc, tb):
            events.append("lock-exit")

    monkeypatch.setattr(deploy, "deployment_lock", lambda: FakeLock())
    monkeypatch.setattr(
        deploy,
        "_deploy_serialized",
        lambda sha, **kwargs: events.append(f"deploy:{sha}") or {"release_sha": sha},
    )

    result = deploy.deploy("1" * 40)

    assert result["release_sha"] == "1" * 40
    assert events == ["lock-enter", "deploy:" + "1" * 40, "lock-exit"]

def test_require_main_history_rejects_non_main_sha(monkeypatch):
    sha = "1" * 40
    main_sha = "2" * 40
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[:2] == ["git", "fetch"]:
            return ""
        if argv[:2] == ["git", "rev-parse"]:
            return main_sha + "\n"
        raise AssertionError(argv)

    class Result:
        returncode = 1

    monkeypatch.setattr(deploy, "run", fake_run)
    monkeypatch.setattr(deploy.subprocess, "run", lambda *a, **k: Result())

    with pytest.raises(DeployError, match="not in fresh origin/main history"):
        require_main_history(sha)

    assert calls[0][:3] == ["git", "fetch", "--quiet"]
    assert calls[1] == ["git", "rev-parse", deploy.MAIN_REF]


def test_require_main_history_accepts_main_ancestor(monkeypatch):
    sha = "1" * 40
    main_sha = "2" * 40

    def fake_run(argv, **kwargs):
        if argv[:2] == ["git", "fetch"]:
            return ""
        if argv[:2] == ["git", "rev-parse"]:
            return main_sha + "\n"
        raise AssertionError(argv)

    class Result:
        returncode = 0

    monkeypatch.setattr(deploy, "run", fake_run)
    monkeypatch.setattr(deploy.subprocess, "run", lambda *a, **k: Result())

    assert require_main_history(sha) == main_sha


def test_runtime_paths_are_release_specific_not_current_symlink():
    source = Path("deploy/devcoveer_install.py").read_text(encoding="utf-8")

    assert '"PROJECTS_HUB_STATIC_DIR": str(release / "source/web/dist")' in source
    assert 'release / "source/scripts/run_devcoveer_mcp.sh"' in source
    assert 'f"WorkingDirectory={release}/source"' in source
    assert (
        'f"ExecStart={release}/venv/bin/python {release}/source/scripts/run_server.py"'
        in source
    )
    assert 'CURRENT_LINK / "source/web/dist"' not in source
    assert 'f"WorkingDirectory={CURRENT_LINK}/source"' not in source



def test_incident_retention_preserves_all_release_history(tmp_path, monkeypatch):
    releases = tmp_path / "releases"
    releases.mkdir()
    shas = [str(i) * 40 for i in range(1, 5)]
    for i, sha in enumerate(shas):
        _release_dir(releases, sha, mtime_ns=(i + 1) * 1000)
    monkeypatch.setattr(deploy, "RELEASES_ROOT", releases)
    result = prune_old_releases(shas[0], str(releases / shas[1]), preserve_all=True)
    assert result == {"removed": [], "skipped": [], "preserved": shas}
    assert sorted(p.name for p in releases.iterdir()) == shas


def test_deploy_preserves_explicit_activated_bindings_only(tmp_path, monkeypatch):
    for name in ('STATE_ROOT','DATA_ROOT','LOG_ROOT'):
        monkeypatch.setattr(deploy,name,tmp_path/name)
    host=tmp_path/'host.env'
    host.write_text('UNRELATED_SECRET=not-imported\n')
    service=tmp_path/'service.env'
    existing = {
        "PROJECTS_HUB_VOICE_ANALYSIS_CONFIG_FILE": "/private/voice-analysis.json",
        "PROJECTS_HUB_GITHUB_APP_ID": "42",
        "PROJECTS_HUB_GITHUB_APP_SLUG": "fixture",
        "PROJECTS_HUB_GITHUB_APP_PRIVATE_KEY_FILE": "/private/github.pem",
        "PROJECTS_HUB_GITHUB_APP_WEBHOOK_SECRET_FILE": "/private/webhook",
        "PROJECTS_HUB_RKB_CONFIG": "/private/rkb-reader.json",
        "PROJECTS_HUB_RKB_EXPERT_PROJECT_ID": "project-fixture",
        "PROJECTS_HUB_LIVE_MODEL": "gemini-3.8-live-extended-thinking",
    }
    service.write_text(deploy.render_env({**existing, "UNRELATED_SECRET": "not-preserved"}))
    monkeypatch.setattr(deploy,'HOST_ENV',host)
    monkeypatch.setattr(deploy,'SERVICE_ENV',service)
    monkeypatch.setattr(deploy,'PROVIDER_ENV',tmp_path/'provider.env')
    monkeypatch.setattr(deploy,'select_provider_environment',lambda values:{})
    monkeypatch.setattr(deploy,'ensure_session_secret',lambda:None)
    deploy.write_runtime_environment('a'*40,tmp_path/'release')
    assert {key: deploy._parse_env(service).get(key) for key in existing} == existing
    assert 'UNRELATED_SECRET' not in service.read_text()
    deploy.write_runtime_environment('b'*40,tmp_path/'release2')
    assert {key: deploy._parse_env(service).get(key) for key in existing} == existing


@pytest.mark.parametrize("changed_inputs", ["", "web/package-lock.json\n"])
def test_source_only_release_reuses_only_unchanged_build_inputs(
    tmp_path, monkeypatch, changed_inputs
):
    releases = tmp_path / "releases"
    old_sha, new_sha = "a" * 40, "b" * 40
    old = releases / old_sha
    old_venv = old / "venv"
    old_python = old_venv / "bin/python"
    old_python.parent.mkdir(parents=True)
    old_python.symlink_to("/usr/bin/python3")
    relative_site = Path("lib/python3.14/site-packages")
    old_site = old_venv / relative_site
    (old_site / "pip").mkdir(parents=True)
    (old_site / "dependency.py").write_text("installed dependency")
    old_dist = old / "source/web/dist"
    old_dist.mkdir(parents=True)
    (old_dist / "index.html").write_text("accepted PWA")
    (old / ".release.json").write_text(deploy.json.dumps({
        "sha": old_sha, "status": "ready",
        "ai_resource_control_sha": deploy.AI_RESOURCE_CONTROL_SHA,
    }))
    current = tmp_path / "current"
    current.symlink_to(old)
    monkeypatch.setattr(deploy, "RELEASES_ROOT", releases)
    monkeypatch.setattr(deploy, "CURRENT_LINK", current)

    def archive(sha, source):
        (source / "web").mkdir(parents=True)
    monkeypatch.setattr(deploy, "_archive_source", archive)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["git", "diff"]:
            return changed_inputs
        if argv[0] == str(old_python):
            return str(old_site) + "\n"
        if argv[:3] == ["/usr/bin/python3", "-m", "venv"]:
            (Path(argv[-1]) / relative_site).mkdir(parents=True)
        if argv[:3] == ["/usr/local/bin/npm", "run", "build"]:
            dist = kwargs["cwd"] / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("fresh PWA")
        return ""

    monkeypatch.setattr(deploy, "run", fake_run)
    release = deploy._build_release(new_sha)
    new_dist = release / "source/web/dist/index.html"
    new_site = release / "venv" / relative_site
    marker = deploy.json.loads((release / ".release.json").read_text())
    npm_calls = [args for args in calls if args[0] == "/usr/local/bin/npm"]
    pip_calls = [args for args in calls if args[1:4] == ["-m", "pip", "install"]]
    if changed_inputs:
        assert new_dist.read_text() == "fresh PWA"
        assert len(npm_calls) == 2
        assert len(pip_calls) == 2
        assert "source_only_reused_dependency_release" not in marker
    else:
        assert new_dist.read_text() == "accepted PWA"
        assert (new_site / "dependency.py").read_text() == "installed dependency"
        assert not npm_calls
        assert len(pip_calls) == 1 and "--no-deps" in pip_calls[0]
        assert marker["source_only_reused_dependency_release"] == old_sha
        (new_site / "dependency.py").write_text("new release")
        assert (old_site / "dependency.py").read_text() == "installed dependency"
