"""Index policy: the fake-policy-* projects are ruled by the policy file that tests/e2e/main.tf writes to S3,
so this checks that the edge function really reads it (IAM, config) and that a changed file takes effect.
"""

import json

import requests

from conftest import run, wait_until
from test_clients import installed_version, installer, venv


def page(http, cfg, project):
    resp = http.get(f"{cfg.index_url}{project}/", timeout=30)
    return resp.status_code, resp.text


def test_blocked_version_is_hidden(http, policy):
    status, html = page(http, policy, "fake-policy-version")
    assert status == 200
    assert "fake_policy_version-1.0.0" in html
    assert "fake_policy_version-1.1.0" not in html


def test_blocked_project_is_forbidden_with_the_reason(http, policy):
    status, html = page(http, policy, "fake-policy-blocked")
    assert status == 403
    assert "Malicious &lt;test&gt; package" in html


def test_an_encoded_name_is_blocked_too(http, policy):
    request = http.prepare_request(requests.Request("GET", policy.index_url))
    request.url = f"{policy.index_url}fake%2Dpolicy%2Dblocked/"  # requests decodes %2D
    assert http.send(request, timeout=30).status_code == 403


def test_cooldown_exemption_shows_fresh_releases(http, policy):
    status, html = page(http, policy, "fake-policy-exempt")
    assert status == 200
    assert "fake_policy_exempt-2.0.0" in html


def test_project_without_rules_is_unchanged(http, policy):
    status, html = page(http, policy, "fake-cooldown")
    assert status == 200
    assert "fake_cooldown-1.0.0" in html and "fake_cooldown-2.0.0" not in html


def test_install_skips_the_blocked_version(policy, tmp_path):
    python = venv(tmp_path)
    result = run(*installer("pip", python, policy), "fake-policy-version")
    assert result.returncode == 0, result.stdout + result.stderr
    assert installed_version(python, "fake_policy_version") == "1.0.0"
    pinned = run(*installer("pip", python, policy), "fake-policy-version==1.1.0")
    assert pinned.returncode != 0


def s3_policy(cfg, body=None) -> dict:
    url = f"s3://{cfg.policy_bucket}/{cfg.policy_key}"
    if body is None:
        result = run("aws", "s3", "cp", url, "-")
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    result = run(
        "aws",
        "s3",
        "cp",
        "-",
        url,
        "--content-type",
        "application/json",
        input=json.dumps(body),
    )
    assert result.returncode == 0, result.stderr
    return body


def test_changed_policy_takes_effect(http, policy):
    # Cached first, so the change has to get past the policy cache and CloudFront
    assert page(http, policy, "fake-policy-change")[0] == 200
    original = s3_policy(policy)
    changed = json.loads(json.dumps(original))
    changed.setdefault("blocked", {})["fake-policy-change"] = {"versions": "*"}
    s3_policy(policy, changed)
    try:
        assert wait_until(
            lambda: page(http, policy, "fake-policy-change")[0] == 403, timeout=120
        ), "the new policy wasn't applied within 2 minutes"
    finally:
        s3_policy(policy, original)
    assert wait_until(
        lambda: page(http, policy, "fake-policy-change")[0] == 200, timeout=120
    ), "the restored policy wasn't applied within 2 minutes"
