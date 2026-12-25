import os
import json
import re
import time
import base64
import gzip
import hmac
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote, unquote, urljoin, urlparse

import boto3
from botocore.config import Config

# Load configuration dynamically from the sidecar JSON file packaged by Terraform
# This relies on the absolute path where the Lambda function executes
current_dir = os.path.dirname(os.path.abspath(__file__))
config_path = os.path.join(current_dir, "config.json")

if os.path.exists(config_path):
    with open(config_path, "r") as f:
        CONFIG = json.load(f)
else:
    # Local development and testing fallback values
    CONFIG = {"aws_region": "us-east-1", "bucket_name": "my-test-pypi-bucket"}

DATA_LAYER_REGION = CONFIG["aws_region"]
BUCKET_NAME = CONFIG["bucket_name"]

# Authentication settings (Lambda@Edge does not support environment variables)
AUTH_ENABLED = CONFIG.get("auth_enabled", False)
AUTH_SECRET_ID = CONFIG.get("auth_secret_id")
AUTH_REALM = CONFIG.get("auth_realm", "Private PyPI")
AUTH_CACHE_TTL = CONFIG.get("auth_cache_ttl", 300)
# Wait before asking again after a failed refresh
AUTH_RETRY_SECONDS = 10

# Upstream proxy settings
UPSTREAM_ENABLED = CONFIG.get("upstream_enabled", False)
UPSTREAM_INDEX_URL = CONFIG.get("upstream_index_url", "https://pypi.org/simple")

# Cooldown: upstream files uploaded less than this many days ago are hidden (0 = off)
UPSTREAM_COOLDOWN_DAYS = CONFIG.get("upstream_cooldown_days", 0)
UPSTREAM_COOLDOWN_EXCLUDE = set(CONFIG.get("upstream_cooldown_exclude", []))

# Index policy: a JSON file in S3 with blocked versions, an allowlist and cooldown
# exemptions, read at runtime so it can change without a deploy (README, "Index policy")
POLICY_BUCKET = CONFIG.get("policy_bucket")
POLICY_KEY = CONFIG.get("policy_key")
POLICY_CACHE_TTL = CONFIG.get("policy_cache_ttl", 60)
# After a failed refresh, keep serving the last policy and try again this soon
POLICY_RETRY_SECONDS = 10

# Lambda@Edge rejects generated origin-request responses over 1 MB
MAX_RESPONSE_BYTES = 1_000_000

# boto3 waits 60 s by default, the function runs for 5
CLIENT_CONFIG = Config(
    connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 2}
)

s3_client = boto3.client("s3", region_name=DATA_LAYER_REGION, config=CLIENT_CONFIG)
secrets_client = boto3.client(
    "secretsmanager", region_name=DATA_LAYER_REGION, config=CLIENT_CONFIG
)

# In-memory credentials cache, kept between invocations of a warm container
_credentials_cache = {"value": None, "expires_at": 0.0}
# In-memory policy cache: the compiled policy, its S3 ETag and when to check S3 again
_policy_cache = {"value": None, "etag": None, "expires_at": 0.0}


PROJECT_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


# Normalize package names according to PEP 503.
def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# Project name from the request path, which arrives percent-encoded (a%2Db). None if it isn't a valid name.
def requested_project(segment: str):
    name = unquote(segment)
    return name if PROJECT_NAME.fullmatch(name) else None


# Generate the root PEP 503 index page (/simple/).
def generate_root_html(packages: set) -> str:
    links = "".join(
        f'    <a href="{quote(pkg)}/">{escape(pkg)}</a><br/>\n'
        for pkg in sorted(packages)
    )

    return f"""<!DOCTYPE html>
<html>
  <head>
    <title>Simple Index</title>
  </head>
  <body>
{links}  </body>
</html>"""


# Generate the file index page for a specific package from flat S3 layout.
def generate_package_html(package_name: str, objects) -> str:
    links = ""
    normalized_target = normalize_name(package_name)

    for obj in objects:
        key = obj.get("Key", "")
        if "/" in key:
            parts = key.split("/")
            if len(parts) >= 2 and parts[-1]:
                raw_package_name = parts[0]
                filename = parts[-1]

                if normalize_name(raw_package_name) == normalized_target:
                    href = escape(quote(f"/{key}"))
                    links += f'    <a href="{href}">{escape(filename)}</a><br/>\n'

    title = escape(package_name)

    return f"""<!DOCTYPE html>
<html>
  <head>
    <title>Links for {title}</title>
  </head>
  <body>
    <h1>Links for {title}</h1>
{links}
  </body>
</html>"""


# List package folders only: listing every file takes too long in a big bucket.
def list_folders() -> list:
    folders = []
    paginator = s3_client.get_paginator("list_objects_v2")

    for page in paginator.paginate(Bucket=BUCKET_NAME, Delimiter="/"):
        folders.extend(p["Prefix"][:-1] for p in page.get("CommonPrefixes", []))

    return folders


# List files of a package. Its folder may be spelled differently (Flask_SQLAlchemy).
def list_package_files(name: str) -> list:
    objects = []
    paginator = s3_client.get_paginator("list_objects_v2")

    for folder in list_folders():
        if normalize_name(folder) == name:
            for page in paginator.paginate(Bucket=BUCKET_NAME, Prefix=f"{folder}/"):
                objects.extend(page.get("Contents", []))

    # Skip folder placeholders created in the S3 console
    return [o for o in objects if not o["Key"].endswith("/")]


def html_response(status: str, description: str, body: str) -> dict:
    return {
        "status": status,
        "statusDescription": description,
        "headers": {
            "content-type": [
                {"key": "Content-Type", "value": "text/html; charset=utf-8"}
            ]
        },
        "body": body,
    }


def accepts_gzip(request) -> bool:
    values = request.get("headers", {}).get("accept-encoding", [])
    return any("gzip" in v.get("value", "") for v in values)


def index_page(request, body: str, what: str) -> dict:
    # Big projects (thousands of files) exceed the 1 MB limit as plain HTML, but compress ~10x
    if accepts_gzip(request):
        response = html_response("200", "OK", "")
        response["headers"]["content-encoding"] = [
            {"key": "Content-Encoding", "value": "gzip"}
        ]
        response["body"] = base64.b64encode(gzip.compress(body.encode())).decode()
        response["bodyEncoding"] = "base64"
    else:
        response = html_response("200", "OK", body)

    if len(response["body"].encode()) > MAX_RESPONSE_BYTES:
        print(f"Page of {what!r} exceeds the Lambda@Edge size limit")
        return html_response("502", "Bad Gateway", "Bad Gateway")
    return response


# --------------------------#
#      AUTHENTICATION      #
# --------------------------#
# Fetch the {"username": "password"} map from Secrets Manager, cached for AUTH_CACHE_TTL seconds.
def get_credentials() -> dict:
    now = time.time()
    if (
        _credentials_cache["value"] is not None
        and now < _credentials_cache["expires_at"]
    ):
        return _credentials_cache["value"]

    try:
        secret = secrets_client.get_secret_value(SecretId=AUTH_SECRET_ID)
        credentials = json.loads(secret["SecretString"])
        if not isinstance(credentials, dict):
            raise ValueError("Secret must be a JSON object of username/password pairs")
    except Exception:
        # Serve stale credentials rather than locking everyone out on a transient error
        if _credentials_cache["value"] is not None:
            _credentials_cache["expires_at"] = now + AUTH_RETRY_SECONDS
            return _credentials_cache["value"]
        raise

    _credentials_cache["value"] = credentials
    _credentials_cache["expires_at"] = now + AUTH_CACHE_TTL

    return credentials


def parse_basic_auth(request) -> tuple:
    headers = request.get("headers", {})
    values = headers.get("authorization", [])
    if not values:
        return None, None

    scheme, _, encoded = values[0]["value"].partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None, None

    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except Exception:
        return None, None

    username, sep, password = decoded.partition(":")
    if not sep:
        return None, None

    return username, password


def is_authorized(request) -> bool:
    username, password = parse_basic_auth(request)
    if username is None:
        return False

    expected = get_credentials().get(username)
    if not isinstance(expected, str) or not expected:
        return False

    return hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))


def unauthorized_response() -> dict:
    return {
        "status": "401",
        "statusDescription": "Unauthorized",
        "headers": {
            "www-authenticate": [
                {
                    "key": "WWW-Authenticate",
                    "value": f'Basic realm="{AUTH_REALM}", charset="UTF-8"',
                }
            ],
            "content-type": [{"key": "Content-Type", "value": "text/plain"}],
        },
        "body": "Unauthorized",
    }


# Viewer-request: runs on every request (cache hits included), so it guards everything.
def handle_viewer_request(request):
    if not AUTH_ENABLED:
        return request

    try:
        authorized = is_authorized(request)
    except Exception:
        # Fail closed when credentials cannot be loaded
        return {
            "status": "503",
            "statusDescription": "Service Unavailable",
            "headers": {
                "content-type": [{"key": "Content-Type", "value": "text/plain"}]
            },
            "body": "Authentication backend unavailable",
        }

    return request if authorized else unauthorized_response()


# --------------------------#
#      UPSTREAM PROXY      #
# --------------------------#
# Re-target the request to the upstream index, so CloudFront fetches (and caches) its page.
def route_to_upstream(request, package_name: str):
    upstream = urlparse(UPSTREAM_INDEX_URL)
    base_path = upstream.path.rstrip("/")

    request["origin"] = {
        "custom": {
            "domainName": upstream.hostname,
            "port": upstream.port or 443,
            "protocol": "https",
            "path": "",
            "sslProtocols": ["TLSv1.2"],
            "readTimeout": 30,
            "keepaliveTimeout": 5,
            "customHeaders": {},
        }
    }
    request["uri"] = f"{base_path}/{normalize_name(package_name)}/"
    request["querystring"] = ""

    headers = request.setdefault("headers", {})
    headers["host"] = [{"key": "Host", "value": upstream.hostname}]
    # Cache key ignores Accept, so always ask for the PEP 503 HTML flavour
    headers["accept"] = [{"key": "Accept", "value": "text/html"}]
    for private in ("authorization", "cookie"):
        headers.pop(private, None)

    return request


# --------------------------#
#         COOLDOWN          #
# --------------------------#
def fetch_upstream_project(package_name: str) -> dict:
    """Fetch a project's PEP 691 JSON page (with PEP 700 upload times) from the upstream index."""
    url = f"{UPSTREAM_INDEX_URL.rstrip('/')}/{normalize_name(package_name)}/"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.pypi.simple.v1+json",
            "Accept-Encoding": "gzip",
            "User-Agent": "serverless-pypi-index",
        },
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        content_type = resp.headers.get("Content-Type", "")

    if "json" not in content_type:
        raise ValueError(f"upstream doesn't serve PEP 691 JSON ({content_type})")
    return json.loads(raw)


def parse_upload_time(value):
    # PEP 700: ISO 8601 in UTC, e.g. 2024-01-02T03:04:05.678901Z
    try:
        uploaded = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return uploaded if uploaded.tzinfo else uploaded.replace(tzinfo=timezone.utc)


def filter_cooldown(
    files: list, now: datetime, project: str = "", exempt_versions=frozenset()
) -> list:
    """Drop files uploaded within the cooldown window. Files without an upload time are dropped too.
    Files of exempt versions (index policy) are kept whatever their age."""
    cutoff = now - timedelta(days=UPSTREAM_COOLDOWN_DAYS)
    kept = []
    for f in files:
        if (
            exempt_versions
            and version_id(file_version(f["filename"], project)) in exempt_versions
        ):
            kept.append(f)
            continue
        uploaded = parse_upload_time(f.get("upload-time"))
        if uploaded and uploaded <= cutoff:
            kept.append(f)
    return kept


def generate_upstream_html(project: str, files: list) -> str:
    """Render PEP 503 HTML (with PEP 592/658 attributes) from PEP 691 file entries."""
    links = ""
    page = f"{UPSTREAM_INDEX_URL.rstrip('/')}/{normalize_name(project)}/"
    for f in files:
        # PEP 691 allows relative URLs
        href = urljoin(page, f["url"])
        sha256 = f.get("hashes", {}).get("sha256")
        if sha256:
            href += f"#sha256={sha256}"

        attrs = f' href="{escape(href)}"'
        if f.get("requires-python"):
            attrs += f' data-requires-python="{escape(f["requires-python"])}"'
        yanked = f.get("yanked")
        if yanked:
            attrs += (
                f' data-yanked="{escape(yanked)}"'
                if isinstance(yanked, str)
                else ' data-yanked=""'
            )
        metadata = f.get("core-metadata", f.get("dist-info-metadata"))
        if isinstance(metadata, dict) and metadata.get("sha256"):
            value = escape(f"sha256={metadata['sha256']}")
            attrs += f' data-core-metadata="{value}" data-dist-info-metadata="{value}"'
        elif metadata is True:
            attrs += ' data-core-metadata="true" data-dist-info-metadata="true"'

        links += f'    <a{attrs}>{escape(f["filename"])}</a><br/>\n'

    title = escape(project)
    return f"""<!DOCTYPE html>
<html>
  <head>
    <title>Links for {title}</title>
  </head>
  <body>
    <h1>Links for {title}</h1>
{links}
  </body>
</html>"""


def upstream_filtered_response(
    request, package_name: str, cooldown: bool, rule=None
) -> dict:
    """Build the upstream page from PEP 691 JSON, without files in the cooldown window
    (when cooldown is on) and without versions the index policy blocks (rule)."""
    try:
        project = fetch_upstream_project(package_name)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return html_response(
                "404", "Not Found", f"Package {escape(package_name)} not found"
            )
        print(f"Upstream returned {e.code} for {package_name!r}")
        return html_response("502", "Bad Gateway", "Bad Gateway")
    except Exception as e:
        print(f"Upstream fetch failed for {package_name!r}: {e!r}")
        return html_response("502", "Bad Gateway", "Bad Gateway")

    files = project.get("files", [])
    name = normalize_name(package_name)
    if rule is not None:
        files = [f for f in files if not is_blocked(rule, f["filename"], name)]
    if cooldown:
        exempt = rule["exempt_versions"] if rule is not None else frozenset()
        files = filter_cooldown(files, datetime.now(timezone.utc), name, exempt)
    body = generate_upstream_html(project.get("name", package_name), files)
    return index_page(request, body, package_name)


# --------------------------#
#       INDEX POLICY        #
# --------------------------#
# The policy file (version 1), all names compared after PEP 503 normalization:
#   {
#     "version": 1,
#     "blocked": {"<name>": {"versions": ["1.2.3"] | "*", "reason": "..."}},
#     "cooldown_exempt": {"<name>": ["1.2.4"] | "*"},
#     "allowed_packages": ["<name>", ...]      (optional: only these upstream projects)
#   }
# Unknown keys are ignored, so newer writers can add fields older readers skip.
WHEEL_OR_EGG = (".whl", ".egg")
SDIST_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tar", ".zip")


def normalize_version(version: str) -> str:
    return version.strip().lower().removeprefix("v")


PEP_440 = re.compile(
    r"""(?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_n>\d*))?
    (?:-(?P<post_n1>\d+)|[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n2>\d*))?
    (?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>\d*))?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?""",
    re.VERBOSE,
)
PRE_RELEASES = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}


def version_id(version: str) -> str:
    """One spelling for equal versions (PEP 440): 1.0 and 1.0.0, 1.0.0-rc1 and 1.0rc1."""
    version = normalize_version(version)
    m = PEP_440.fullmatch(version)
    if not m:
        return version

    def number(digits) -> str:
        return (digits or "").lstrip("0") or "0"

    release = [number(part) for part in m["release"].split(".")]
    while len(release) > 1 and release[-1] == "0":
        release.pop()
    result = f"{number(m['epoch'])}!{'.'.join(release)}"
    if m["pre"]:
        result += PRE_RELEASES.get(m["pre"], m["pre"]) + number(m["pre_n"])
    if m["post"] or m["post_n1"]:
        result += ".post" + number(m["post_n1"] or m["post_n2"])
    if m["dev"]:
        result += ".dev" + number(m["dev_n"])
    if m["local"]:
        result += "+" + re.sub(r"[-_.]", ".", m["local"])
    return result


def file_version(filename: str, project: str) -> str:
    """The version in a distribution's file name (wheel, egg or sdist), normalized; "" if unknown."""
    for suffix in WHEEL_OR_EGG:
        if filename.endswith(suffix):
            parts = filename[: -len(suffix)].split("-")
            # Old wheels have 1.0_1 for version 1.0-1
            version = parts[1].replace("_", "-") if len(parts) > 1 else ""
            return normalize_version(version)
    for suffix in SDIST_SUFFIXES:
        if filename.endswith(suffix):
            parts = filename[: -len(suffix)].split("-")
            # Old sdist names may keep the project's dashes: find where the name ends
            for i in range(1, len(parts)):
                if normalize_name("-".join(parts[:i])) == project:
                    return normalize_version("-".join(parts[i:]))
            return normalize_version(parts[-1]) if len(parts) > 1 else ""
    return ""


def _versions(value, what: str):
    """'*' means every version (None here); otherwise a set of version ids."""
    if value == "*":
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f'{what} must be "*" or a list of version strings')
    return frozenset(version_id(v) for v in value)


def compile_policy(raw) -> dict:
    """Turn the policy file into per-package rules; raise ValueError on anything malformed."""
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ValueError('policy must be a JSON object with "version": 1')

    rules = {}

    def rule(name: str) -> dict:
        return rules.setdefault(
            normalize_name(name),
            {
                "blocked_all": False,
                "blocked_versions": frozenset(),
                "reason": "",
                "exempt_all": False,
                "exempt_versions": frozenset(),
            },
        )

    for name, entry in (raw.get("blocked") or {}).items():
        if not isinstance(entry, dict):
            raise ValueError(f"blocked.{name} must be an object")
        versions = _versions(entry.get("versions"), f"blocked.{name}.versions")
        r = rule(name)
        r["blocked_all"] |= versions is None
        r["blocked_versions"] |= versions or frozenset()
        r["reason"] = str(entry.get("reason", ""))[:200]

    for name, value in (raw.get("cooldown_exempt") or {}).items():
        versions = _versions(value, f"cooldown_exempt.{name}")
        r = rule(name)
        r["exempt_all"] |= versions is None
        r["exempt_versions"] |= versions or frozenset()

    allowed = raw.get("allowed_packages")
    if allowed is not None and (
        not isinstance(allowed, list) or not all(isinstance(n, str) for n in allowed)
    ):
        raise ValueError("allowed_packages must be a list of names")

    return {
        "rules": rules,
        "allowed": None if allowed is None else {normalize_name(n) for n in allowed},
    }


def fetch_policy(etag):
    """The policy object from S3 (gzip allowed), or None when its ETag is still etag."""
    kwargs = {"Bucket": POLICY_BUCKET, "Key": POLICY_KEY}
    if etag:
        kwargs["IfNoneMatch"] = etag
    try:
        obj = s3_client.get_object(**kwargs)
    except Exception as e:
        status = (
            getattr(e, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
        )
        if status == 304:
            return None
        raise
    raw = obj["Body"].read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return compile_policy(json.loads(raw)), obj.get("ETag")


def get_policy():
    """The compiled policy, or None when no policy is configured. Raises when it can't be read
    and nothing was read before: an index with a policy fails closed rather than serve unchecked.
    """
    if not POLICY_BUCKET:
        return None
    now = time.time()
    if _policy_cache["value"] is not None and now < _policy_cache["expires_at"]:
        return _policy_cache["value"]

    try:
        fetched = fetch_policy(_policy_cache["etag"])
    except Exception as e:
        if _policy_cache["value"] is not None:
            print(f"Policy refresh failed, serving the previous one: {e!r}")
            _policy_cache["expires_at"] = now + POLICY_RETRY_SECONDS
            return _policy_cache["value"]
        raise

    if fetched is not None:
        _policy_cache["value"], _policy_cache["etag"] = fetched
    _policy_cache["expires_at"] = now + POLICY_CACHE_TTL
    return _policy_cache["value"]


def is_blocked(rule: dict, filename: str, project: str) -> bool:
    if rule["blocked_all"] or not rule["blocked_versions"]:
        return rule["blocked_all"]
    version = file_version(filename, project)
    # Unknown version (.exe, .rpm): hide the file, pip doesn't install these anyway
    return not version or version_id(version) in rule["blocked_versions"]


def blocked_response(package_name: str, reason: str) -> dict:
    detail = f": {escape(reason)}" if reason else ""
    return html_response(
        "403",
        "Forbidden",
        f"Package {escape(package_name)} is blocked by the index policy{detail}",
    )


def policy_unavailable_response() -> dict:
    return html_response("503", "Service Unavailable", "Index policy unavailable")


def listing_failed(e: Exception) -> dict:
    # Details go to CloudWatch only, so clients learn nothing about the infrastructure
    print(f"S3 listing failed: {e!r}")
    return html_response("500", "Internal Server Error", "Internal Server Error")


# Origin-request: runs on cache misses only; generated responses are cached by CloudFront.
def handle_origin_request(request):
    uri = request["uri"].strip("/")

    if not BUCKET_NAME or BUCKET_NAME.startswith("${"):
        return html_response(
            "500",
            "Internal Server Error",
            "Missing BUCKET_NAME template configuration.",
        )

    # Clean empty strings from split lists to handle trailing slashes robustly
    parts = [p for p in uri.split("/") if p]

    if not parts or parts[0] != "simple" or len(parts) > 2:
        return request

    try:
        policy = get_policy()
    except Exception as e:
        print(f"Policy unavailable: {e!r}")
        return policy_unavailable_response()

    rules = policy["rules"] if policy else {}

    # Case 1: Root simple index page (/simple or /simple/)
    if len(parts) == 1:
        try:
            packages = {normalize_name(folder) for folder in list_folders()}
        except Exception as e:
            return listing_failed(e)
        packages = {p for p in packages if not rules.get(p, {}).get("blocked_all")}
        return index_page(request, generate_root_html(packages), "/simple/")

    # Case 2: Specific package file index page (/simple/package-name or /simple/package-name/)
    package_name = requested_project(parts[1])
    if package_name is None:
        return html_response(
            "404", "Not Found", f"Package {escape(parts[1])} not found"
        )
    name = normalize_name(package_name)
    rule = rules.get(name)
    if rule and rule["blocked_all"]:
        return blocked_response(package_name, rule["reason"])

    try:
        objects = list_package_files(name)
    except Exception as e:
        return listing_failed(e)

    if objects:
        # Local packages always win, so a private name can never be shadowed by upstream
        if rule and rule["blocked_versions"]:
            objects = [
                o
                for o in objects
                if not is_blocked(rule, o["Key"].split("/")[-1], name)
            ]
        page = generate_package_html(package_name, objects)
        return index_page(request, page, package_name)

    if UPSTREAM_ENABLED:
        if policy and policy["allowed"] is not None and name not in policy["allowed"]:
            return html_response(
                "403",
                "Forbidden",
                f"Package {escape(package_name)} is not on the index's list of allowed packages",
            )
        cooldown = (
            UPSTREAM_COOLDOWN_DAYS > 0
            and name not in UPSTREAM_COOLDOWN_EXCLUDE
            and not (rule and rule["exempt_all"])
        )
        if cooldown or (rule and rule["blocked_versions"]):
            return upstream_filtered_response(request, package_name, cooldown, rule)
        return route_to_upstream(request, package_name)

    return html_response(
        "404", "Not Found", f"Package {escape(package_name)} not found"
    )


# MAIN HANDLER
def handler(event, context):
    cf = event["Records"][0]["cf"]
    request = cf["request"]
    event_type = cf.get("config", {}).get("eventType", "origin-request")

    if event_type == "viewer-request":
        return handle_viewer_request(request)

    return handle_origin_request(request)
