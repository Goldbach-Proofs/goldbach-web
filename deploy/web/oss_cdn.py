"""Project-scoped OSS writes and CDN reads/invalidations for Goldbach releases."""
import base64
from functools import lru_cache
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from .image_cdn import ORIGIN

BUCKET = "goldbach-web"
REGION = "cn-beijing"
ASSET_CACHE = "public, max-age=31536000, immutable"
LOGO_CACHE = "public, max-age=60, s-maxage=300"
ATLAS_ORIGINS = {"production": "https://www.goldbach.tech", "staging": "https://staging.goldbach.tech"}
ATLAS_MIME = "application/octet-stream"
ATLAS_FOLDERS = {"production": "prod", "staging": "staging"}


def credentials(purpose):
    folder = os.getenv("CREDENTIALS_DIRECTORY")
    path = Path(folder) / f"oss-{purpose}.json" if folder else None
    values = json.loads(path.read_bytes()) if path and path.is_file() else os.environ
    key, secret, token = (values.get(k) for k in ("OSS_ACCESS_KEY_ID", "OSS_ACCESS_KEY_SECRET", "OSS_SESSION_TOKEN"))
    return _identity(purpose, key, secret, token, values.get("GOLDBACH_OSS_ECS_ROLE"))


@lru_cache(maxsize=4)
def _identity(purpose, key, secret, token, role):
    from alibabacloud_credentials.client import Client
    from alibabacloud_credentials.models import Config

    if role and not (key or secret or token):
        return Client(Config(type="ecs_ram_role", role_name=role, disable_imds_v1=True))
    if key and secret and not role:
        return Client(Config(type="sts" if token else "access_key", access_key_id=key,
                             access_key_secret=secret, security_token=token))
    raise ValueError(f"Configure OSS credentials for the {purpose} publisher")


def check_target():
    endpoint = os.getenv("GOLDBACH_OSS_ENDPOINT", "oss-cn-beijing.aliyuncs.com").removeprefix("https://").rstrip("/")
    if (os.getenv("GOLDBACH_OSS_BUCKET", BUCKET) != BUCKET
            or endpoint not in ("oss-cn-beijing.aliyuncs.com", "oss-cn-beijing-internal.aliyuncs.com")
            or os.getenv("GOLDBACH_CDN_BASE_URL", ORIGIN).rstrip("/") != ORIGIN):
        raise ValueError("Expected the goldbach-web Beijing bucket and static.goldbach.tech")
    return "https://" + endpoint


def oss_client(purpose):
    return _oss_client(check_target(), credentials(purpose))


@lru_cache(maxsize=4)
def _oss_client(endpoint, identity):
    import alibabacloud_oss_v2 as oss

    def get():
        value = identity.get_credential()
        return oss.credentials.Credentials(value.access_key_id, value.access_key_secret, value.security_token)

    cfg = oss.config.load_default()
    cfg.endpoint, cfg.region = endpoint, REGION
    cfg.enabled_redirect = False
    cfg.credentials_provider = oss.credentials.CredentialsProviderFunc(get)
    cfg.connect_timeout, cfg.readwrite_timeout = 5, 15
    return oss.Client(cfg)


IMMUTABLE_ASSET_KEY_RE = re.compile(r"assets/site/[0-9a-f]{64}/[a-z0-9-]+\.(?:js|css|png|jpg|jpeg|webp|svg)")
SPONSOR_LOGO_KEY_RE = re.compile(r"uploads/sponsors/[1-9]\d*-\d+\.png")


class CloudOperationError(RuntimeError):
    """Sanitized OSS/CDN failure carrying only non-sensitive status metadata."""

    def __init__(self, operation, key, status_code=None, code=None):
        self.operation = operation
        self.key = key
        self.status_code = status_code
        self.code = code
        detail = " ".join(str(part) for part in (status_code, code) if part) or "unknown"
        super().__init__(f"{operation} failed for {key} ({detail})")


def _oss_error_info(exc):
    import alibabacloud_oss_v2 as oss

    cause = exc.unwrap() if isinstance(exc, oss.exceptions.OperationError) else exc
    status_code = getattr(cause, "status_code", None)
    code = getattr(cause, "code", None) or type(cause).__name__
    return cause, status_code, code


def put(key, body, mime, *, immutable):
    import alibabacloud_oss_v2 as oss

    pattern = IMMUTABLE_ASSET_KEY_RE if immutable else SPONSOR_LOGO_KEY_RE
    if not pattern.fullmatch(key):
        raise ValueError(f"Invalid public object key: {key}")
    try:
        oss_client("publisher" if immutable else "media").put_object(oss.PutObjectRequest(
            bucket=BUCKET, key=key, body=body, content_type=mime, forbid_overwrite=immutable,
            cache_control=ASSET_CACHE if immutable else LOGO_CACHE))
    except (oss.exceptions.OperationError, oss.exceptions.ServiceError) as exc:
        cause, status_code, code = _oss_error_info(exc)
        if immutable and status_code == 409 and getattr(cause, "code", None) == "FileAlreadyExists":
            return
        raise CloudOperationError("OSS upload", key, status_code, code) from None


def verify(key, body, mime):
    url = f"{ORIGIN}/{key}"
    with urlopen(Request(url, headers={"Accept-Encoding": "identity", "Accept": mime}), timeout=15) as response:
        if (response.status != 200 or response.geturl() != url or response.headers.get_content_type() != mime
                or response.read(len(body) + 1) != body):
            raise ValueError(f"Unexpected CDN response for {key}")


class _NoAtlasRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def atlas_key(environment, digest):
    return f"assets/site/{ATLAS_FOLDERS[environment]}/atlas/v1/{digest}.gz"


def publish_atlas(key, body, origin):
    """Publish one content-addressed gzip file and confirm the browser will get its exact bytes."""
    import alibabacloud_oss_v2 as oss

    environment = next((env for env, site in ATLAS_ORIGINS.items() if site == origin), None)
    if (environment is None
            or not isinstance(body, bytes) or not body.startswith(b"\x1f\x8b\x08")
            or key != atlas_key(environment, hashlib.sha256(body).hexdigest())):
        raise ValueError("Invalid atlas object")
    try:
        oss_client("atlas").put_object(oss.PutObjectRequest(
            bucket=BUCKET, key=key, body=body, content_type=ATLAS_MIME, forbid_overwrite=True,
            content_md5=base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode("ascii"),
            cache_control=ASSET_CACHE))
    except Exception as exc:
        # SDK and credential errors can contain request metadata. Only a duplicate may proceed.
        cause = exc.unwrap() if isinstance(exc, oss.exceptions.OperationError) else exc
        if not (isinstance(cause, oss.exceptions.ServiceError)
                and cause.status_code == 409 and cause.code == "FileAlreadyExists"):
            raise RuntimeError("Atlas OSS upload failed") from None

    try:
        _verify_atlas(f"{ORIGIN}/{key}", body, origin)
    except (OSError, HTTPException):
        raise RuntimeError("Atlas CDN read failed") from None


def _verify_atlas(url, body, origin):
    req = Request(url, headers={"Origin": origin, "Accept-Encoding": "identity", "Accept": ATLAS_MIME})
    with build_opener(_NoAtlasRedirect).open(req, timeout=15) as response:
        headers = response.headers
        cache = {rule.strip().lower() for line in headers.get_all("Cache-Control", []) for rule in line.split(",")}
        if (response.status != 200 or response.geturl() != url
                or headers.get_content_type() != ATLAS_MIME or headers.get_all("Content-Encoding")
                or headers.get_all("Access-Control-Allow-Origin") not in ([origin], ["*"])
                or not {"public", "immutable", "max-age=31536000"} <= cache
                or cache.intersection({"private", "no-store", "no-cache"})
                or response.read(len(body) + 1) != body):
            raise ValueError("Atlas CDN verification failed")


def delete_logo(key):
    import alibabacloud_oss_v2 as oss

    if not re.fullmatch(r"uploads/sponsors/[1-9]\d*-\d+\.png", key):
        raise ValueError("Invalid logo key")
    try:
        oss_client("media").delete_object(oss.DeleteObjectRequest(bucket=BUCKET, key=key))
    except (oss.exceptions.OperationError, oss.exceptions.ServiceError) as exc:
        cause, status_code, code = _oss_error_info(exc)
        if status_code == 404 or getattr(cause, "code", None) == "NoSuchKey":
            return
        raise CloudOperationError("OSS delete", key, status_code, code) from None


def refresh_logo(key):
    from alibabacloud_cdn20180510.client import Client
    from alibabacloud_cdn20180510.models import RefreshObjectCachesRequest
    from alibabacloud_tea_openapi.utils_models import Config

    if not re.fullmatch(r"uploads/sponsors/[1-9]\d*-\d+\.png", key):
        raise ValueError("Invalid logo key")
    check_target()
    client = Client(Config(credential=credentials("media"), protocol="HTTPS", endpoint="cdn.aliyuncs.com",
                           connect_timeout=5000, read_timeout=15000))
    try:
        response = client.refresh_object_caches(RefreshObjectCachesRequest(object_path=f"{ORIGIN}/{key}", object_type="File"))
    except Exception as exc:
        status_code = getattr(exc, "status_code", None) or getattr(exc, "statusCode", None)
        code = getattr(exc, "code", None) or type(exc).__name__
        raise CloudOperationError("CDN refresh", key, status_code, code) from None
    if not response.body.refresh_task_id:
        raise RuntimeError("CDN did not accept the refresh task")
