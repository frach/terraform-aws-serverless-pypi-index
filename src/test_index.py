import sys
import os
import base64
import gzip
import json
import urllib.error
from datetime import datetime, timedelta, timezone
import pytest
from unittest.mock import patch, MagicMock

# Ensure the current directory (src) is at the top of the execution path
sys.path.insert(0, os.path.dirname(__file__))

# Prevent boto3 from failing during initial module compilation when raw strings exist
with patch("boto3.client") as mock_boto:
    import index
    from index import handler

# Mock structural data updated to match your actual flat S3 bucket layout
MOCK_S3_CONTENTS = [
    {"Key": "six/six-1.17.0-py2.py3-none-any.whl"},
    {"Key": "requests/requests-2.28.1-py3-none-any.whl"},
    {"Key": "requests/requests-2.28.0.tar.gz"},
    {"Key": "Flask_SQLAlchemy/Flask_SQLAlchemy-3.0.2-py3-none-any.whl"},
    {"Key": "some-other-pkg/some_other_pkg-1.0.0.whl"},
    {"Key": "root_level_ignored.txt"},  # Files at root with no folder split are skipped
]


def create_cloudfront_event(
    uri: str, event_type: str = "origin-request", headers: dict = None
):
    """Helper utility to generate standard Lambda@Edge payload structure."""
    return {
        "Records": [
            {
                "cf": {
                    "config": {"eventType": event_type},
                    "request": {
                        "uri": uri,
                        "querystring": "",
                        "method": "GET",
                        "clientIp": "1.2.3.4",
                        "headers": headers or {},
                    },
                }
            }
        ]
    }


def basic_auth_headers(username: str, password: str) -> dict:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"authorization": [{"key": "Authorization", "value": f"Basic {token}"}]}


def mock_listing(mock_s3, contents=MOCK_S3_CONTENTS):
    """Make the mocked S3 paginator list these objects, two entries a page."""

    def paginate(Bucket, Prefix="", Delimiter=""):
        keys = [c["Key"] for c in contents if c["Key"].startswith(Prefix)]
        if Delimiter:
            folders = sorted({k.split("/")[0] + "/" for k in keys if "/" in k})
            entries, kind = [{"Prefix": f} for f in folders], "CommonPrefixes"
        else:
            entries, kind = [{"Key": k} for k in keys], "Contents"
        return [
            {kind: entries[i : i + 2]} if entries else {}
            for i in range(0, max(len(entries), 1), 2)
        ]

    mock_s3.get_paginator.return_value.paginate.side_effect = paginate


@pytest.fixture(autouse=True)
def setup_test_environment():
    """Dynamically set default configurations for testing execution."""
    index.BUCKET_NAME = "terraform-b31a35574fb1b63ac4e6cf477f"
    index.DATA_LAYER_REGION = "us-east-1"
    index.AUTH_ENABLED = False
    index.AUTH_SECRET_ID = "serverless-pypi-index-credentials"
    index.UPSTREAM_ENABLED = False
    index.UPSTREAM_INDEX_URL = "https://pypi.org/simple"
    index.UPSTREAM_COOLDOWN_DAYS = 0
    index.UPSTREAM_COOLDOWN_EXCLUDE = set()
    index._credentials_cache.update({"value": None, "expires_at": 0.0})
    index.POLICY_BUCKET = None
    index.POLICY_KEY = "policy.json"
    index.POLICY_CACHE_TTL = 60
    index._policy_cache.update({"value": None, "etag": None, "expires_at": 0.0})
    yield


@patch("index.s3_client")
def test_lambda_returns_root_simple_index(mock_s3, setup_test_environment):
    """Verify that /simple/ returns a valid, normalized root directory list of packages."""
    mock_listing(mock_s3)

    event = create_cloudfront_event("/simple/")
    response = handler(event, None)

    assert response["status"] == "200"
    # FIXED: Aligned with your exact list array element evaluation syntax [0]
    assert "text/html" in response["headers"]["content-type"][0]["value"]

    body = response["body"]
    assert '<a href="six/">six</a>' in body
    assert '<a href="requests/">requests</a>' in body
    assert '<a href="flask-sqlalchemy/">flask-sqlalchemy</a>' in body
    assert '<a href="some-other-pkg/">some-other-pkg</a>' in body
    assert "root_level_ignored" not in body


@patch("index.s3_client")
def test_lambda_returns_package_files(mock_s3, setup_test_environment):
    """Verify that /simple/<package>/ maps to accurate files grouped under that project."""
    mock_listing(mock_s3)

    event = create_cloudfront_event("/simple/six")
    response = handler(event, None)

    assert response["status"] == "200"
    # FIXED: Aligned with your list array element evaluation syntax [0]
    assert "text/html" in response["headers"]["content-type"][0]["value"]

    body = response["body"]
    assert "Links for six" in body
    assert (
        '<a href="/six/six-1.17.0-py2.py3-none-any.whl">six-1.17.0-py2.py3-none-any.whl</a>'
        in body
    )
    assert "Flask_SQLAlchemy" not in body


@patch("index.s3_client")
def test_lambda_handles_package_normalization_in_routing(
    mock_s3, setup_test_environment
):
    """Verify routing correctly applies PEP 503 translation rules on misaligned input targets."""
    mock_listing(mock_s3)

    event = create_cloudfront_event("/simple/flask-sqlalchemy")
    response = handler(event, None)

    assert response["status"] == "200"
    body = response["body"]
    assert (
        '<a href="/Flask_SQLAlchemy/Flask_SQLAlchemy-3.0.2-py3-none-any.whl">' in body
    )


@patch("index.s3_client")
def test_lambda_passthrough_for_other_urls(mock_s3, setup_test_environment):
    """Verify paths unrelated to /simple yield standard request objects for native handling."""
    mock_listing(mock_s3)

    event = create_cloudfront_event("/six/six-1.17.0-py2.py3-none-any.whl")
    response = handler(event, None)

    assert "uri" in response
    assert response["uri"] == "/six/six-1.17.0-py2.py3-none-any.whl"


@patch("index.s3_client")
def test_lambda_returns_404_for_unknown_package_without_upstream(
    mock_s3, setup_test_environment
):
    """Verify a package missing from S3 yields 404 when the upstream proxy is disabled."""
    mock_listing(mock_s3)

    response = handler(create_cloudfront_event("/simple/numpy/"), None)

    assert response["status"] == "404"


@patch("index.s3_client")
def test_lambda_routes_unknown_package_to_upstream(mock_s3, setup_test_environment):
    """Verify a package missing from S3 is re-targeted to the upstream index origin."""
    index.UPSTREAM_ENABLED = True
    mock_listing(mock_s3)

    event = create_cloudfront_event(
        "/simple/NumPy", headers=basic_auth_headers("alice", "secret")
    )
    response = handler(event, None)

    assert response["uri"] == "/simple/numpy/"
    assert response["origin"]["custom"]["domainName"] == "pypi.org"
    assert response["origin"]["custom"]["protocol"] == "https"
    assert response["headers"]["host"][0]["value"] == "pypi.org"
    assert response["headers"]["accept"][0]["value"] == "text/html"
    assert "authorization" not in response["headers"]


@patch("index.s3_client")
def test_local_package_shadows_upstream(mock_s3, setup_test_environment):
    """Verify locally hosted packages are never resolved from upstream (dependency confusion)."""
    index.UPSTREAM_ENABLED = True
    mock_listing(mock_s3)

    response = handler(create_cloudfront_event("/simple/requests/"), None)

    assert response["status"] == "200"
    assert "requests-2.28.1-py3-none-any.whl" in response["body"]


def test_upstream_custom_path_is_preserved(setup_test_environment):
    """Verify a mirror URL with a custom base path is honoured."""
    index.UPSTREAM_INDEX_URL = "https://mirror.example.com/pypi/simple/"
    request = create_cloudfront_event("/simple/six")["Records"][0]["cf"]["request"]

    routed = index.route_to_upstream(request, "Six")

    assert routed["uri"] == "/pypi/simple/six/"
    assert routed["origin"]["custom"]["domainName"] == "mirror.example.com"


def test_viewer_request_passthrough_when_auth_disabled(setup_test_environment):
    """Verify the viewer trigger is a no-op when authentication is disabled."""
    response = handler(create_cloudfront_event("/simple/", "viewer-request"), None)

    assert response["uri"] == "/simple/"


@patch("index.secrets_client")
def test_viewer_request_rejects_missing_credentials(mock_sm, setup_test_environment):
    """Verify requests without credentials get a Basic Auth challenge."""
    index.AUTH_ENABLED = True
    mock_sm.get_secret_value.return_value = {"SecretString": '{"alice": "secret"}'}

    response = handler(create_cloudfront_event("/simple/", "viewer-request"), None)

    assert response["status"] == "401"
    assert response["headers"]["www-authenticate"][0]["value"].startswith("Basic ")


@patch("index.secrets_client")
def test_viewer_request_rejects_wrong_password(mock_sm, setup_test_environment):
    """Verify invalid credentials are rejected."""
    index.AUTH_ENABLED = True
    mock_sm.get_secret_value.return_value = {"SecretString": '{"alice": "secret"}'}

    event = create_cloudfront_event(
        "/simple/", "viewer-request", basic_auth_headers("alice", "wrong")
    )
    response = handler(event, None)

    assert response["status"] == "401"


@patch("index.secrets_client")
def test_viewer_request_accepts_valid_credentials(mock_sm, setup_test_environment):
    """Verify valid credentials pass the request through, and the secret is cached."""
    index.AUTH_ENABLED = True
    mock_sm.get_secret_value.return_value = {"SecretString": '{"alice": "se:cret"}'}

    for _ in range(2):
        event = create_cloudfront_event(
            "/six/six-1.17.0-py2.py3-none-any.whl",
            "viewer-request",
            basic_auth_headers("alice", "se:cret"),
        )
        response = handler(event, None)
        assert response["uri"] == "/six/six-1.17.0-py2.py3-none-any.whl"

    mock_sm.get_secret_value.assert_called_once()


@patch("index.secrets_client")
def test_viewer_request_fails_closed_when_secret_unavailable(
    mock_sm, setup_test_environment
):
    """Verify requests are denied when credentials cannot be loaded."""
    index.AUTH_ENABLED = True
    mock_sm.get_secret_value.side_effect = Exception("AccessDenied")

    event = create_cloudfront_event(
        "/simple/", "viewer-request", basic_auth_headers("alice", "secret")
    )
    response = handler(event, None)

    assert response["status"] == "503"


@patch("index.s3_client")
def test_package_page_escapes_object_keys(mock_s3, setup_test_environment):
    """Verify S3 keys can't inject markup into index pages and links are URL-encoded."""
    mock_listing(
        mock_s3,
        [
            {"Key": 'evil/evil-1.0"><img src=x onerror=alert(1)>.whl'},
            {"Key": "evil/evil-1.0+local-py3-none-any.whl"},
        ],
    )

    body = handler(create_cloudfront_event("/simple/evil/"), None)["body"]

    assert "<img" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body
    assert 'href="/evil/evil-1.0%2Blocal-py3-none-any.whl"' in body


@patch("index.s3_client")
def test_requested_package_name_is_escaped(mock_s3, setup_test_environment):
    """Verify a crafted /simple/<name>/ path is not reflected as markup."""
    mock_listing(mock_s3)

    response = handler(create_cloudfront_event("/simple/<img src=x>/"), None)

    assert response["status"] == "404"
    assert "<img" not in response["body"]


@patch("index.s3_client")
def test_s3_errors_are_not_leaked(mock_s3, setup_test_environment):
    """Verify S3 failures return a generic 500 without internal details."""
    mock_s3.get_paginator.side_effect = Exception("AccessDenied for arn:aws:s3:::x")

    response = handler(create_cloudfront_event("/simple/"), None)

    assert response["status"] == "500"
    assert "AccessDenied" not in response["body"]


# --------------------------#
#         COOLDOWN          #
# --------------------------#
def upstream_project(files):
    return {"name": "numpy", "files": files}


def upstream_file(filename, uploaded, **extra):
    entry = {
        "filename": filename,
        "url": f"https://files.pythonhosted.org/packages/xx/{filename}",
        "hashes": {"sha256": "ab" * 32},
        "upload-time": uploaded,
    }
    entry.update(extra)
    return entry


def old_and_new_files():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    new = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return [
        upstream_file(
            "numpy-2.0.0-py3-none-any.whl", old, **{"requires-python": ">=3.8"}
        ),
        upstream_file("numpy-2.1.0-py3-none-any.whl", new),
    ]


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_cooldown_hides_recent_upstream_files(
    mock_s3, mock_fetch, setup_test_environment
):
    """Verify files younger than the cooldown are left out of the generated upstream page."""
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    mock_listing(mock_s3)
    mock_fetch.return_value = upstream_project(old_and_new_files())

    response = handler(create_cloudfront_event("/simple/numpy/"), None)

    assert response["status"] == "200"
    body = response["body"]
    assert "numpy-2.0.0-py3-none-any.whl#sha256=" + "ab" * 32 in body
    assert 'data-requires-python="&gt;=3.8"' in body
    assert "numpy-2.1.0" not in body


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_cooldown_response_is_gzipped_when_accepted(
    mock_s3, mock_fetch, setup_test_environment
):
    """Verify large upstream pages can be returned gzip-compressed to stay under the 1 MB limit."""
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    mock_listing(mock_s3)
    mock_fetch.return_value = upstream_project(old_and_new_files())
    headers = {"accept-encoding": [{"key": "Accept-Encoding", "value": "gzip"}]}

    response = handler(create_cloudfront_event("/simple/numpy/", headers=headers), None)

    assert response["bodyEncoding"] == "base64"
    assert response["headers"]["content-encoding"][0]["value"] == "gzip"
    body = gzip.decompress(base64.b64decode(response["body"])).decode()
    assert "numpy-2.0.0" in body and "numpy-2.1.0" not in body


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_cooldown_exclude_routes_to_upstream_directly(
    mock_s3, mock_fetch, setup_test_environment
):
    """Verify excluded packages skip the cooldown and are proxied unchanged."""
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    index.UPSTREAM_COOLDOWN_EXCLUDE = {"numpy"}
    mock_listing(mock_s3)

    response = handler(create_cloudfront_event("/simple/NumPy/"), None)

    mock_fetch.assert_not_called()
    assert response["origin"]["custom"]["domainName"] == "pypi.org"


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_cooldown_does_not_affect_local_packages(
    mock_s3, mock_fetch, setup_test_environment
):
    """Verify packages hosted in S3 are served as before, without any upstream call."""
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    mock_listing(mock_s3)

    response = handler(create_cloudfront_event("/simple/six/"), None)

    mock_fetch.assert_not_called()
    assert "six-1.17.0-py2.py3-none-any.whl" in response["body"]


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_cooldown_upstream_404_and_errors(mock_s3, mock_fetch, setup_test_environment):
    """Verify unknown upstream packages give 404 and other upstream failures a generic 502."""
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    mock_listing(mock_s3)

    mock_fetch.side_effect = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
    assert handler(create_cloudfront_event("/simple/nope/"), None)["status"] == "404"

    mock_fetch.side_effect = TimeoutError("upstream slow")
    response = handler(create_cloudfront_event("/simple/nope/"), None)
    assert response["status"] == "502"
    assert "slow" not in response["body"]


def test_cooldown_drops_files_without_upload_time(setup_test_environment):
    """Verify files whose age can't be checked are treated as too new."""
    index.UPSTREAM_COOLDOWN_DAYS = 7
    files = [{"filename": "x.whl", "url": "https://example.com/x.whl"}]

    assert index.filter_cooldown(files, datetime.now(timezone.utc)) == []


# --------------------------#
#       INDEX POLICY        #
# --------------------------#
def use_policy(mock_s3, policy, etag='"v1"', gz=False):
    """Serve the given policy from the mocked S3 get_object."""
    index.POLICY_BUCKET = "policy-bucket"
    raw = json.dumps(policy).encode()
    if gz:
        raw = gzip.compress(raw)
    body = MagicMock()
    body.read.return_value = raw
    mock_s3.get_object.return_value = {"Body": body, "ETag": etag}


class NotModified(Exception):
    response = {"ResponseMetadata": {"HTTPStatusCode": 304}}


@pytest.mark.parametrize(
    "filename, project, version",
    [
        ("numpy-2.0.0-cp312-cp312-manylinux_2_17_x86_64.whl", "numpy", "2.0.0"),
        ("Flask_SQLAlchemy-3.0.2-py3-none-any.whl", "flask-sqlalchemy", "3.0.2"),
        ("requests-2.28.0.tar.gz", "requests", "2.28.0"),
        ("python-dateutil-2.8.2.tar.gz", "python-dateutil", "2.8.2"),
        ("zope.interface-6.0.zip", "zope-interface", "6.0"),
        ("pkg-1.0rc1.tar.gz", "pkg", "1.0rc1"),
        ("setuptools-0.6c11-py2.7.egg", "setuptools", "0.6c11"),
        ("README.txt", "pkg", ""),
    ],
)
def test_file_version(filename, project, version):
    assert index.file_version(filename, project) == version


@pytest.mark.parametrize(
    "blocked, filename, expected",
    [
        ("1.0", "foo-1.0.0-py3-none-any.whl", True),
        ("1.0.0", "foo-1.tar.gz", True),
        ("1.0.0-rc1", "foo-1.0.0rc1-py3-none-any.whl", True),
        ("2.0.0-beta.1", "foo-2.0b1.tar.gz", True),
        ("1.0-1", "foo-1.0.post1.tar.gz", True),
        ("1.0.dev1", "foo-1.0dev01.tar.gz", True),
        ("1.0", "foo-1.0.1.tar.gz", False),
        ("1.0", "foo-1.0rc1.tar.gz", False),
        ("1.0", "foo-1!1.0.tar.gz", False),
        ("1.0", "foo-10.tar.gz", False),
        ("nightly", "foo-nightly.tar.gz", True),
    ],
)
def test_a_block_matches_every_spelling_of_a_version(blocked, filename, expected):
    policy = index.compile_policy(
        {"version": 1, "blocked": {"foo": {"versions": [blocked]}}}
    )
    assert index.is_blocked(policy["rules"]["foo"], filename, "foo") is expected


def test_compile_policy_rejects_malformed_files():
    for bad in [
        [],
        {"version": 2},
        {"version": 1, "blocked": {"x": {"versions": "1.0"}}},
        {"version": 1, "blocked": {"x": "*"}},
        {"version": 1, "cooldown_exempt": {"x": [1]}},
        {"version": 1, "allowed_packages": "x"},
    ]:
        with pytest.raises(ValueError):
            index.compile_policy(bad)


def test_compile_policy_normalizes_names_and_versions():
    policy = index.compile_policy(
        {
            "version": 1,
            "blocked": {
                "Py_Crypto.Utils": {"versions": "*"},
                "x": {"versions": ["V1.0"]},
            },
            "cooldown_exempt": {"Requests": ["2.32.5"]},
            "allowed_packages": ["Django"],
            "future_field": True,
        }
    )
    assert policy["rules"]["py-crypto-utils"]["blocked_all"]
    assert policy["rules"]["x"]["blocked_versions"] == {index.version_id("1")}
    assert policy["rules"]["requests"]["exempt_versions"] == {
        index.version_id("2.32.5")
    }
    assert policy["allowed"] == {"django"}


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_policy_blocks_upstream_versions(mock_s3, mock_fetch, setup_test_environment):
    """Blocked versions are left out of the upstream page even without a cooldown."""
    index.UPSTREAM_ENABLED = True
    mock_listing(mock_s3)
    use_policy(mock_s3, {"version": 1, "blocked": {"numpy": {"versions": ["2.1.0"]}}})
    mock_fetch.return_value = upstream_project(old_and_new_files())

    response = handler(create_cloudfront_event("/simple/numpy/"), None)

    assert response["status"] == "200"
    assert "numpy-2.0.0" in response["body"] and "numpy-2.1.0" not in response["body"]
    mock_s3.get_object.assert_called_once_with(
        Bucket="policy-bucket", Key="policy.json"
    )


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_policy_blocks_a_whole_package_with_its_reason(
    mock_s3, mock_fetch, setup_test_environment
):
    index.UPSTREAM_ENABLED = True
    mock_listing(mock_s3)
    use_policy(
        mock_s3,
        {
            "version": 1,
            "blocked": {"reuquests": {"versions": "*", "reason": "MAL-2026-20955 <x>"}},
        },
    )

    response = handler(create_cloudfront_event("/simple/ReUquests/"), None)

    assert response["status"] == "403"
    assert "MAL-2026-20955 &lt;x&gt;" in response["body"]
    mock_fetch.assert_not_called()


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_packages_without_rules_are_proxied_as_before(
    mock_s3, mock_fetch, setup_test_environment
):
    index.UPSTREAM_ENABLED = True
    mock_listing(mock_s3)
    use_policy(mock_s3, {"version": 1, "blocked": {"other": {"versions": ["1.0"]}}})

    response = handler(create_cloudfront_event("/simple/numpy/"), None)

    mock_fetch.assert_not_called()
    assert response["origin"]["custom"]["domainName"] == "pypi.org"


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_policy_cooldown_exemptions(mock_s3, mock_fetch, setup_test_environment):
    """An exempt version is served inside the cooldown window; "*" skips the cooldown."""
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    mock_listing(mock_s3)
    mock_fetch.return_value = upstream_project(old_and_new_files())

    use_policy(mock_s3, {"version": 1, "cooldown_exempt": {"numpy": ["2.1.0"]}})
    body = handler(create_cloudfront_event("/simple/numpy/"), None)["body"]
    assert "numpy-2.0.0" in body and "numpy-2.1.0" in body

    index._policy_cache.update({"value": None, "etag": None, "expires_at": 0.0})
    use_policy(mock_s3, {"version": 1, "cooldown_exempt": {"numpy": "*"}})
    response = handler(create_cloudfront_event("/simple/numpy/"), None)
    assert response["origin"]["custom"]["domainName"] == "pypi.org"


@patch("index.fetch_upstream_project")
@patch("index.s3_client")
def test_blocking_wins_over_a_cooldown_exemption(
    mock_s3, mock_fetch, setup_test_environment
):
    index.UPSTREAM_ENABLED = True
    index.UPSTREAM_COOLDOWN_DAYS = 7
    mock_listing(mock_s3)
    mock_fetch.return_value = upstream_project(old_and_new_files())
    use_policy(
        mock_s3,
        {
            "version": 1,
            "blocked": {"numpy": {"versions": ["2.1.0"]}},
            "cooldown_exempt": {"numpy": ["2.1.0"]},
        },
    )

    body = handler(create_cloudfront_event("/simple/numpy/"), None)["body"]
    assert "numpy-2.1.0" not in body


@patch("index.s3_client")
def test_policy_allowlist_limits_upstream_but_not_local_packages(
    mock_s3, setup_test_environment
):
    index.UPSTREAM_ENABLED = True
    mock_listing(mock_s3)
    use_policy(mock_s3, {"version": 1, "allowed_packages": ["Django"]})

    assert handler(create_cloudfront_event("/simple/numpy/"), None)["status"] == "403"
    allowed = handler(create_cloudfront_event("/simple/django/"), None)
    assert allowed["origin"]["custom"]["domainName"] == "pypi.org"
    local = handler(create_cloudfront_event("/simple/six/"), None)
    assert "six-1.17.0" in local["body"]


@patch("index.s3_client")
def test_policy_applies_to_local_packages(mock_s3, setup_test_environment):
    mock_listing(mock_s3)
    use_policy(
        mock_s3,
        {
            "version": 1,
            "blocked": {"requests": {"versions": ["2.28.0"]}, "six": {"versions": "*"}},
        },
    )

    page = handler(create_cloudfront_event("/simple/requests/"), None)["body"]
    assert "requests-2.28.1" in page and "requests-2.28.0" not in page
    assert handler(create_cloudfront_event("/simple/six/"), None)["status"] == "403"
    root = handler(create_cloudfront_event("/simple/"), None)["body"]
    assert "six" not in root and "requests" in root


@patch("index.s3_client")
def test_policy_is_cached_and_revalidated_with_its_etag(
    mock_s3, setup_test_environment
):
    mock_listing(mock_s3)
    use_policy(mock_s3, {"version": 1}, gz=True)

    handler(create_cloudfront_event("/simple/six/"), None)
    handler(create_cloudfront_event("/simple/six/"), None)
    assert mock_s3.get_object.call_count == 1

    index._policy_cache["expires_at"] = 0.0
    mock_s3.get_object.side_effect = NotModified()
    assert handler(create_cloudfront_event("/simple/six/"), None)["status"] == "200"
    mock_s3.get_object.assert_called_with(
        Bucket="policy-bucket", Key="policy.json", IfNoneMatch='"v1"'
    )


@patch("index.s3_client")
def test_policy_failures(mock_s3, setup_test_environment):
    """No policy read yet: fail closed. A policy read before: keep serving it."""
    mock_listing(mock_s3)
    index.POLICY_BUCKET = "policy-bucket"
    mock_s3.get_object.side_effect = Exception("NoSuchKey policy.json")
    response = handler(create_cloudfront_event("/simple/six/"), None)
    assert response["status"] == "503"
    assert "NoSuchKey" not in response["body"]

    mock_s3.get_object.side_effect = None
    use_policy(mock_s3, {"version": 1, "blocked": {"six": {"versions": "*"}}})
    assert handler(create_cloudfront_event("/simple/six/"), None)["status"] == "403"

    index._policy_cache["expires_at"] = 0.0
    use_policy(mock_s3, {"version": 7})  # malformed: the previous policy stays
    assert handler(create_cloudfront_event("/simple/six/"), None)["status"] == "403"


@patch("index.s3_client")
def test_no_policy_configured_reads_nothing(mock_s3, setup_test_environment):
    mock_listing(mock_s3)
    handler(create_cloudfront_event("/simple/six/"), None)
    mock_s3.get_object.assert_not_called()


@pytest.mark.parametrize(
    "path, status",
    [
        ("evil%2Dpkg", "403"),
        ("evil%2dpkg", "403"),
        ("%65vil-pkg", "403"),
        ("evil%252Dpkg", "404"),
        ("evil-pkg%2F..", "404"),
        ("%2e%2e", "404"),
        ("evil-p%E2%84%AAg", "404"),  # the Kelvin sign, k in lower case
        ("evil-pkg%0a", "404"),
    ],
)
@patch("index.s3_client")
def test_an_encoded_name_does_not_pass_the_policy(
    mock_s3, path, status, setup_test_environment
):
    mock_listing(mock_s3)
    use_policy(mock_s3, {"version": 1, "blocked": {"evil-pkg": {"versions": "*"}}})
    with patch.object(index, "UPSTREAM_ENABLED", True):
        response = handler(create_cloudfront_event(f"/simple/{path}/"), None)
    assert response["status"] == status


@patch("index.s3_client")
def test_an_encoded_private_name_is_not_looked_up_upstream(
    mock_s3, setup_test_environment
):
    mock_listing(mock_s3)
    with patch.object(index, "UPSTREAM_ENABLED", True):
        response = handler(create_cloudfront_event("/simple/some%2Dother-pkg/"), None)
    assert response["status"] == "200" and "some_other_pkg-1.0.0" in response["body"]


@patch("index.s3_client")
def test_only_the_files_of_the_package_are_listed(mock_s3, setup_test_environment):
    mock_listing(mock_s3)
    handler(create_cloudfront_event("/simple/flask-sqlalchemy/"), None)
    calls = mock_s3.get_paginator.return_value.paginate.call_args_list
    assert [c.kwargs for c in calls] == [
        {"Bucket": index.BUCKET_NAME, "Delimiter": "/"},
        {"Bucket": index.BUCKET_NAME, "Prefix": "Flask_SQLAlchemy/"},
    ]


@patch("index.s3_client")
def test_an_empty_folder_is_not_a_package(mock_s3, setup_test_environment):
    mock_listing(mock_s3, [{"Key": "requests/"}])
    response = handler(create_cloudfront_event("/simple/requests/"), None)
    assert response["status"] == "404"


@patch("index.s3_client")
def test_a_package_with_thousands_of_files_fits(mock_s3, setup_test_environment):
    files = [{"Key": f"big/big-1.0.{i}-py3-none-any.whl"} for i in range(12000)]
    mock_listing(mock_s3, files)
    gzipped = {"accept-encoding": [{"key": "Accept-Encoding", "value": "gzip"}]}
    response = handler(create_cloudfront_event("/simple/big/", headers=gzipped), None)
    page = gzip.decompress(base64.b64decode(response["body"])).decode()
    assert response["status"] == "200" and page.count("<a href") == 12000
    assert handler(create_cloudfront_event("/simple/big/"), None)["status"] == "502"


@patch("index.secrets_client")
def test_an_outage_of_the_secret_is_not_asked_about_on_every_request(
    mock_sm, setup_test_environment
):
    mock_sm.get_secret_value.return_value = {"SecretString": '{"ci": "pw"}'}
    request = create_cloudfront_event(
        "/simple/", "viewer-request", basic_auth_headers("ci", "pw")
    )
    with patch.object(index, "AUTH_ENABLED", True):
        assert "status" not in handler(request, None)
        index._credentials_cache["expires_at"] = 0
        mock_sm.get_secret_value.side_effect = Exception("timeout")
        for _ in range(3):
            assert "status" not in handler(request, None)
    assert mock_sm.get_secret_value.call_count == 2


@patch("index.secrets_client")
def test_an_empty_password_is_no_login(mock_sm, setup_test_environment):
    mock_sm.get_secret_value.return_value = {"SecretString": '{"ci": ""}'}
    request = create_cloudfront_event(
        "/simple/", "viewer-request", basic_auth_headers("ci", "")
    )
    with patch.object(index, "AUTH_ENABLED", True):
        assert handler(request, None)["status"] == "401"


def test_two_spellings_of_a_name_add_up_in_the_policy():
    rules = index.compile_policy(
        {
            "version": 1,
            "blocked": {
                "My_Pkg": {"versions": "*"},
                "my-pkg": {"versions": ["1.0"]},
                "Other.Pkg": {"versions": ["1.0"]},
                "other-pkg": {"versions": ["2.0"]},
            },
            "cooldown_exempt": {"Other.Pkg": ["3.0"], "other-pkg": ["4.0"]},
        }
    )["rules"]
    assert rules["my-pkg"]["blocked_all"]
    other = rules["other-pkg"]
    assert other["blocked_versions"] == {index.version_id(v) for v in ("1.0", "2.0")}
    assert other["exempt_versions"] == {index.version_id(v) for v in ("3.0", "4.0")}


@pytest.mark.parametrize(
    "filename, blocked",
    [
        ("foo-1.0_1-py3-none-any.whl", True),
        ("foo-1.0.win32.exe", True),
        ("foo-1.0.post1.tar.gz", True),
        ("foo-1.0.tar.gz", False),
    ],
)
def test_files_with_an_odd_version_are_blocked(filename, blocked):
    rules = index.compile_policy(
        {"version": 1, "blocked": {"foo": {"versions": ["1.0.post1"]}}}
    )["rules"]
    assert index.is_blocked(rules["foo"], filename, "foo") is blocked


def test_a_strange_upload_time_hides_only_its_file():
    now = datetime(2026, 1, 31, tzinfo=timezone.utc)
    files = [
        upstream_file("a-1.0.tar.gz", "2025-01-01T00:00:00Z"),
        upstream_file("a-1.1.tar.gz", "2025-01-01T00:00:00"),  # no zone: UTC
        upstream_file("a-1.2.tar.gz", "yesterday"),
        upstream_file("a-1.3.tar.gz", 1735689600),
    ]
    with patch.object(index, "UPSTREAM_COOLDOWN_DAYS", 7):
        kept = [f["filename"] for f in index.filter_cooldown(files, now)]
    assert kept == ["a-1.0.tar.gz", "a-1.1.tar.gz"]


def test_relative_upstream_addresses_lead_to_the_upstream():
    with patch.object(
        index, "UPSTREAM_INDEX_URL", "https://up.example.com/root/simple"
    ):
        page = index.generate_upstream_html(
            "Foo", [{"filename": "foo-1.0.whl", "url": "../../files/foo-1.0.whl"}]
        )
    assert 'href="https://up.example.com/root/files/foo-1.0.whl"' in page


def test_clients_give_up_before_the_function_does():
    config = index.CLIENT_CONFIG
    longest = (config.connect_timeout + config.read_timeout) * config.retries[
        "total_max_attempts"
    ]
    assert longest <= 6 and config.read_timeout < 5


@pytest.mark.parametrize(
    "value",
    ["Basic", "Basic %%%", "Bearer Y2k6c2VjcmV0", "Basic Y2k=", "Basic bm9uZTpub25l"],
)
@patch("index.secrets_client")
def test_malformed_credentials_are_rejected(mock_sm, setup_test_environment, value):
    index.AUTH_ENABLED = True
    mock_sm.get_secret_value.return_value = {"SecretString": '{"ci": "secret"}'}
    headers = {"authorization": [{"key": "Authorization", "value": value}]}
    event = create_cloudfront_event("/simple/", "viewer-request", headers)
    assert handler(event, None)["status"] == "401"


@patch("index.secrets_client")
def test_a_secret_that_is_not_an_object_fails_closed(mock_sm, setup_test_environment):
    index.AUTH_ENABLED = True
    mock_sm.get_secret_value.return_value = {"SecretString": '["ci"]'}
    event = create_cloudfront_event(
        "/simple/", "viewer-request", basic_auth_headers("ci", "secret")
    )
    assert handler(event, None)["status"] == "503"


@pytest.mark.parametrize("gz", [False, True])
def test_fetch_upstream_project(setup_test_environment, gz):
    raw = json.dumps({"files": []}).encode()
    headers = {"Content-Type": "application/vnd.pypi.simple.v1+json"}
    if gz:
        raw, headers["Content-Encoding"] = gzip.compress(raw), "gzip"
    with patch("index.urllib.request.urlopen") as urlopen:
        resp = urlopen.return_value.__enter__.return_value
        resp.read.return_value, resp.headers = raw, headers
        assert index.fetch_upstream_project("requests") == {"files": []}
        headers["Content-Type"] = "text/html"
        with pytest.raises(ValueError):
            index.fetch_upstream_project("requests")


@patch("index.fetch_upstream_project")
def test_file_attributes_are_kept(mock_fetch, setup_test_environment):
    digest = "a" * 64
    extras = [
        {"requires-python": ">=3.9"},
        {"yanked": 'bad "build"'},
        {"yanked": True},
        {"yanked": False},
        {"core-metadata": {"sha256": digest}},
        {"dist-info-metadata": True},
        {"core-metadata": False},
    ]
    mock_fetch.return_value = {
        "files": [
            {"filename": f"p-{i}.tar.gz", "url": f"https://f.example/p-{i}.tar.gz", **e}
            for i, e in enumerate(extras)
        ]
    }
    request = create_cloudfront_event("/simple/p/")["Records"][0]["cf"]["request"]
    result = index.upstream_filtered_response(request, "p", cooldown=False)
    lines = [l for l in result["body"].splitlines() if "<a " in l]
    metadata = f'data-core-metadata="sha256={digest}"'
    expected = [
        'data-requires-python="&gt;=3.9"',
        'data-yanked="bad &quot;build&quot;"',
        'data-yanked=""',
        None,
        f'{metadata} data-dist-info-metadata="sha256={digest}"',
        'data-core-metadata="true" data-dist-info-metadata="true"',
        None,
    ]
    assert len(lines) == len(expected)
    for line, attribute in zip(lines, expected):
        assert attribute in line if attribute else "data-" not in line


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("0!1.0", "1", True),
        ("1!1.0", "1.0", False),
        ("1.0.dev0", "1.0", False),
        ("1.0.dev", "1.0.dev0", True),
        ("1.0+Local-1", "1.0+local.1", True),
        ("1.0+local", "1.0", False),
        ("1.0-1", "1.0.post1", True),
        ("1.0.post", "1.0.post0", True),
        ("01.02", "1.2", True),
    ],
)
def test_equal_versions(a, b, same):
    assert (index.version_id(a) == index.version_id(b)) is same


def test_missing_bucket_name_is_an_error(setup_test_environment):
    for name in ("", "${bucket_name}"):
        with patch.object(index, "BUCKET_NAME", name):
            assert handler(create_cloudfront_event("/simple/"), None)["status"] == "500"
