"""End-to-end tests for the dispatcher FastAPI app.

The `client` fixture provides a TestClient with fake GitHub + HF Jobs clients
already wired in, so we can exercise the full webhook path.
"""

from __future__ import annotations

import httpx
import pytest

from dispatcher.tests.helpers import encode, sign, workflow_job_payload


def _post(client, payload, secret="s3cret", event="workflow_job"):
    body = encode(payload)
    return client.post(
        "/webhook",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(body, secret),
            "X-GitHub-Event": event,
            "Content-Type": "application/json",
        },
    )


def test_root_returns_metadata(client):
    r = client.get("/")
    assert r.status_code == 200
    body = r.json()
    assert body["service"] == "jobs-actions-dispatcher"
    assert "supported_labels" in body
    assert "supported_image_labels" in body
    assert "CPU" in body["supported_image_labels"]
    assert "GPU" in body["supported_image_labels"]
    assert "hf-jobs-cpu-basic" in body["supported_labels"]
    assert body["configured"] is True


def test_unconfigured_mode_keeps_landing_page_alive(monkeypatch):
    """If env is missing, the Space should still serve / and /healthz so the
    operator can point a webhook at it during setup. Webhook POSTs 503."""
    from fastapi.testclient import TestClient

    from dispatcher import app as app_mod

    monkeypatch.delenv("GH_APP_ID", raising=False)
    monkeypatch.delenv("GH_APP_PRIVATE_KEY", raising=False)

    # Pass settings=None so the lifespan goes through the env path and fails.
    app = app_mod.make_app(None)
    with TestClient(app) as c:
        r = c.get("/")
        assert r.status_code == 200
        body = r.json()
        assert body["configured"] is False
        assert "next_steps" in body

        h = c.get("/healthz")
        assert h.status_code == 200
        assert h.json()["status"] == "needs-config"

        w = c.post("/webhook", content=b"{}")
        assert w.status_code == 503


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_webhook_rejects_bad_signature(client):
    payload = workflow_job_payload()
    body = encode(payload)
    r = client.post(
        "/webhook",
        content=body,
        headers={
            "X-Hub-Signature-256": "sha256=deadbeef",
            "X-GitHub-Event": "workflow_job",
        },
    )
    assert r.status_code == 401


def test_webhook_rejects_missing_signature(client):
    payload = workflow_job_payload()
    body = encode(payload)
    r = client.post(
        "/webhook",
        content=body,
        headers={"X-GitHub-Event": "workflow_job"},
    )
    assert r.status_code == 401


def test_webhook_pong_on_ping(client):
    body = encode({"zen": "Anything added dilutes everything else."})
    r = client.post(
        "/webhook",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(body, "s3cret"),
            "X-GitHub-Event": "ping",
        },
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True, "pong": True}


def test_webhook_ignores_unrelated_events(client):
    payload = {"action": "opened"}
    r = _post(client, payload, event="pull_request")
    assert r.status_code == 200
    assert r.json()["skipped"] == "event=pull_request"


def test_queued_with_hf_label_dispatches(client, fake_gh, fake_hf, settings):
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic"],
        repo="owner/repo",
        installation_id=1,
        run_id=11,
        job_id=22,
    )
    r = _post(client, payload)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["label"] == "hf-jobs-cpu-basic"
    assert body["flavor"] == "cpu-basic"
    assert body["hf_job_id"].startswith("hfjob-")

    # Verify the path through the fakes
    assert len(fake_hf.dispatches) == 1
    d = fake_hf.dispatches[0]
    assert d["label"] == "hf-jobs-cpu-basic"
    assert d["repo"] == "owner/repo"
    assert d["runner_token"] == "RUNNERTOKEN-XYZ"
    assert d["runner_name"] == "hfjobs-11-22"
    assert d["flavor"] == "cpu-basic"
    cpu_image = dict(settings.runner_images)["CPU"]
    assert d["image"] == cpu_image

    # GitHub side: installation token then runner token
    ops = [c["op"] for c in fake_gh.calls]
    assert ops == ["installation_token", "runner_registration_token"]


def test_queued_with_gpu_label_dispatches_gpu_image(client, fake_hf, settings):
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-t4-small"],
    )
    r = _post(client, payload)
    assert r.status_code == 200
    assert r.json()["flavor"] == "t4-small"

    # Verify the path through the fakes
    assert len(fake_hf.dispatches) == 1
    d = fake_hf.dispatches[0]
    gpu_image = dict(settings.runner_images)["GPU"]
    assert d["image"] == gpu_image


def test_queued_with_gpu_image_label_dispatches_gpu_image(client, fake_hf, settings):
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic:gpu"],
    )
    r = _post(client, payload)
    assert r.status_code == 200

    # Verify the path through the fakes
    assert len(fake_hf.dispatches) == 1
    d = fake_hf.dispatches[0]
    gpu_image = dict(settings.runner_images)["GPU"]
    assert d["image"] == gpu_image


def test_queued_without_hf_label_skips(client, fake_hf):
    payload = workflow_job_payload(
        action="queued",
        labels=["ubuntu-latest"],
    )
    r = _post(client, payload)
    assert r.status_code == 200
    assert "skipped" in r.json()
    assert fake_hf.dispatches == []


def test_queued_with_bad_image_label_skips(client, fake_hf):
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic:nonexist"],
    )
    r = _post(client, payload)
    assert r.status_code == 200
    assert "skipped" in r.json()
    assert fake_hf.dispatches == []


def test_queued_from_repository_outside_allowlist_skips(
    client, fake_gh, fake_hf, settings
):
    object.__setattr__(
        settings,
        "allowed_github_repositories",
        frozenset({"gradio-app/trackio", "huggingface/trl"}),
    )
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic"],
        repo="someone-else/expensive-ci",
    )

    r = _post(client, payload)

    assert r.status_code == 200
    assert r.json() == {
        "ok": True,
        "skipped": "repository not allowed",
        "repo": "someone-else/expensive-ci",
    }
    assert fake_gh.calls == []
    assert fake_hf.dispatches == []


def test_queued_from_repository_inside_allowlist_dispatches(
    client, fake_gh, fake_hf, settings
):
    object.__setattr__(
        settings,
        "allowed_github_repositories",
        frozenset({"gradio-app/trackio", "huggingface/trl"}),
    )
    fake_gh.runner_tokens_by_repo["HuggingFace/TRL"] = "RUNNERTOKEN-XYZ"
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic"],
        repo="HuggingFace/TRL",
    )

    r = _post(client, payload)

    assert r.status_code == 200
    assert r.json()["hf_job_id"].startswith("hfjob-")
    assert len(fake_hf.dispatches) == 1


def test_queued_with_self_hosted_and_hf_label_dispatches(client, fake_hf):
    payload = workflow_job_payload(
        action="queued",
        labels=["self-hosted", "Linux", "hf-jobs-a10g-small"],
    )
    r = _post(client, payload)
    assert r.status_code == 200
    assert r.json()["flavor"] == "a10g-small"
    assert len(fake_hf.dispatches) == 1


def test_queued_missing_installation_id_400s(client):
    payload = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic"],
        installation_id=None,
    )
    r = _post(client, payload)
    assert r.status_code == 400


def test_completed_cancellation_cancels_active_hf_job(client, fake_hf):
    # First queue a job…
    payload_q = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic"],
        run_id=33,
        job_id=44,
    )
    r = _post(client, payload_q)
    hf_job_id = r.json()["hf_job_id"]

    # …then send a cancelled completion for the same (run_id, job_id).
    payload_c = workflow_job_payload(
        action="completed",
        labels=["hf-jobs-cpu-basic"],
        run_id=33,
        job_id=44,
        conclusion="cancelled",
    )
    payload_c["workflow_job"]["runner_name"] = "hfjobs-33-44"
    r2 = _post(client, payload_c)
    assert r2.status_code == 200
    assert r2.json()["cancelled_hf_job_id"] == hf_job_id
    assert fake_hf.cancels == [hf_job_id]


def test_completed_success_does_not_cancel(client, fake_hf):
    payload_q = workflow_job_payload(
        action="queued",
        labels=["hf-jobs-cpu-basic"],
        run_id=33,
        job_id=44,
    )
    _post(client, payload_q)

    payload_c = workflow_job_payload(
        action="completed",
        labels=["hf-jobs-cpu-basic"],
        run_id=33,
        job_id=44,
        conclusion="success",
    )
    r = _post(client, payload_c)
    assert r.status_code == 200
    assert fake_hf.cancels == []


def test_duplicate_queued_delivery_does_not_launch_twice(client, fake_hf):
    payload = workflow_job_payload()
    assert _post(client, payload).status_code == 200
    assert _post(client, payload).json()["skipped"] == "runner already provisioned"
    assert len(fake_hf.dispatches) == 1


def test_stale_queued_delivery_does_not_launch(client, fake_gh, fake_hf):
    fake_gh.job_status = "in_progress"
    assert _post(client, workflow_job_payload()).json()["skipped"] == "job no longer queued"
    assert not fake_hf.dispatches


def test_actual_runner_is_retained_and_cancelled_not_original(client, fake_hf):
    # Runner A accepts job B while runner B is still booting.
    _post(client, workflow_job_payload(run_id=1, job_id=1))
    _post(client, workflow_job_payload(run_id=2, job_id=2))
    progress = workflow_job_payload(action="in_progress", run_id=2, job_id=2)
    progress["workflow_job"]["runner_name"] = "hfjobs-1-1"
    _post(client, progress)
    tracker = client.app.state.deps["tracker"]
    assert tracker.runners[("owner/repo", "hfjobs-1-1")].claimed
    assert len(tracker.runners) == 2
    progress["action"] = "completed"
    progress["workflow_job"]["conclusion"] = "cancelled"
    _post(client, progress)
    assert fake_hf.cancels == [fake_hf.dispatches[0]["job_id"]]
    assert ("owner/repo", "hfjobs-2-2") in tracker.runners


def test_unassigned_cancellation_never_kills_runner_that_may_be_busy(client, fake_hf):
    _post(client, workflow_job_payload())
    _post(client, workflow_job_payload(action="completed", conclusion="cancelled"))
    assert not fake_hf.cancels
    assert len(client.app.state.deps["tracker"].runners) == 1


def test_success_removes_actual_runner_only(client):
    _post(client, workflow_job_payload(run_id=1, job_id=1))
    _post(client, workflow_job_payload(run_id=2, job_id=2))
    payload = workflow_job_payload(action="completed", run_id=2, job_id=2, conclusion="success")
    payload["workflow_job"]["runner_name"] = "hfjobs-1-1"
    _post(client, payload)
    assert list(client.app.state.deps["tracker"].runners) == [("owner/repo", "hfjobs-2-2")]


def test_concurrent_duplicate_deliveries_launch_once(client, fake_gh, fake_hf, monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    original = fake_gh.installation_token

    async def delayed_token(installation_id):
        await asyncio.sleep(0.02)
        return await original(installation_id)

    monkeypatch.setattr(fake_gh, "installation_token", delayed_token)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: _post(client, workflow_job_payload()), range(2)))
    assert all(r.status_code == 200 for r in responses)
    assert len(fake_hf.dispatches) == 1


def test_trackio_job_gets_replacement_without_new_webhook(client, fake_gh, fake_hf):
    _post(client, workflow_job_payload(run_id=2, job_id=2))
    # The runner hired for job B completes job A, just as in Trackio #703.
    completed = workflow_job_payload(action="completed", run_id=1, job_id=1, conclusion="success")
    completed["workflow_job"]["runner_name"] = "hfjobs-2-2"
    _post(client, completed)
    tracker = client.app.state.deps["tracker"]
    assert not tracker.runners
    assert ("owner/repo", 2) in tracker.queued
    client.portal.call(tracker.recover, fake_gh, fake_hf)
    assert len(fake_hf.dispatches) == 2
    replacement = fake_hf.dispatches[-1]["runner_name"]
    assert replacement.startswith("hfjobs-2-2-")
    assert replacement != "hfjobs-2-2"
    # Cold-starting replacement counts as capacity on subsequent polls.
    client.portal.call(tracker.recover, fake_gh, fake_hf)
    assert len(fake_hf.dispatches) == 2


def test_busy_runner_replaced_without_missing_webhook(client, fake_gh, fake_hf):
    _post(client, workflow_job_payload(run_id=2, job_id=2))
    fake_gh.registered_runners = [{"name": "hfjobs-2-2", "id": 5, "status": "online", "busy": True}]
    tracker = client.app.state.deps["tracker"]
    client.portal.call(tracker.recover, fake_gh, fake_hf)
    assert tracker.runners[("owner/repo", "hfjobs-2-2")].claimed
    assert len(fake_hf.dispatches) == 2
    assert not fake_hf.cancels


def test_surplus_matching_runner_covers_waiting_job(client, fake_gh, fake_hf, monkeypatch):
    _post(client, workflow_job_payload(run_id=1, job_id=1))
    _post(client, workflow_job_payload(run_id=2, job_id=2))
    # Runner B completed job A; runner A is still available for B.
    completed = workflow_job_payload(action="completed", run_id=1, job_id=1, conclusion="success")
    completed["workflow_job"]["runner_name"] = "hfjobs-2-2"
    _post(client, completed)
    tracker = client.app.state.deps["tracker"]
    client.portal.call(tracker.recover, fake_gh, fake_hf)
    assert len(fake_hf.dispatches) == 2


def test_recovery_stops_when_job_has_started_elsewhere(client, fake_gh, fake_hf):
    _post(client, workflow_job_payload())
    tracker = client.app.state.deps["tracker"]
    tracker.runners.clear()
    fake_gh.job_status = "in_progress"
    client.portal.call(tracker.recover, fake_gh, fake_hf)
    assert not tracker.queued
    assert len(fake_hf.dispatches) == 1


def test_requeued_job_retains_demand_while_original_runner_is_busy(client, fake_gh, fake_hf):
    _post(client, workflow_job_payload())
    progress = workflow_job_payload(action="in_progress")
    progress["workflow_job"]["runner_name"] = "hfjobs-100-200"
    _post(client, progress)
    tracker = client.app.state.deps["tracker"]
    assert not tracker.queued
    _post(client, workflow_job_payload())
    client.portal.call(tracker.recover, fake_gh, fake_hf)
    assert len(fake_hf.dispatches) == 2
    assert fake_hf.dispatches[-1]["runner_name"] != "hfjobs-100-200"


def test_queued_job_404_is_retried_then_dispatched(client, fake_gh, fake_hf, monkeypatch):
    # GitHub can 404 a job for a few seconds after its queued webhook
    monkeypatch.setattr("dispatcher.app.JOB_LOOKUP_RETRY_DELAYS", (0, 0, 0))
    fake_gh.job_lookup_errors = [404, 404]
    r = _post(client, workflow_job_payload())
    assert r.status_code == 200, r.text
    assert fake_gh.job_lookups == 3
    assert len(fake_hf.dispatches) == 1


def test_queued_job_still_404_trusts_the_webhook(client, fake_gh, fake_hf, monkeypatch):
    # a 500 here is never redelivered, so the job would wait forever
    monkeypatch.setattr("dispatcher.app.JOB_LOOKUP_RETRY_DELAYS", (0, 0, 0))
    fake_gh.job_lookup_errors = [404] * 10
    r = _post(client, workflow_job_payload())
    assert r.status_code == 200, r.text
    assert fake_gh.job_lookups == 4
    assert len(fake_hf.dispatches) == 1


def test_queued_job_lookup_other_errors_are_not_retried(client, fake_gh, fake_hf, monkeypatch):
    monkeypatch.setattr("dispatcher.app.JOB_LOOKUP_RETRY_DELAYS", (0, 0, 0))
    fake_gh.job_lookup_errors = [500]
    with pytest.raises(httpx.HTTPStatusError):
        _post(client, workflow_job_payload())
    assert fake_gh.job_lookups == 1
    assert not fake_hf.dispatches
