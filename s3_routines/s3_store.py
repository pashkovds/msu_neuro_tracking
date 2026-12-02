"""Bytes to the object store, and proof they arrived (storage_plan.md Stage 4).

This module is deliberately small and deliberately suspicious. Everything it
does falls into three jobs:

  * **Put** an immutable finalized object at a key derived from the recording
    and, for video, its content hash.
  * **Prove** the bytes on the far end are ours. Stage 0 measured that
    s3.regru.cloud supports no native SHA-256 checksum, so the only honest
    proof available is to stream the object back and hash it once. A HEAD
    length match is an *identity* check; a multipart ETag is not an MD5 and
    is never treated as one.
  * **Refuse** to write over a key that already holds different bytes.

That last one is not defensive decoration. Stage 3 traded UUID recording ids
for readable ones (`recording_00001_2026.09.14_12.05`), so two rigs recording
the same rat in the same session in the same minute produce the same key - and unlike a
video part, `frames_00000.parquet` carries no hash in its name to keep them
apart. The plan flagged this the moment the names changed: publication must
verify the key is free rather than trust that it is. `put_verified` is where
that promise is kept.

Error taxonomy, because the two kinds want opposite handling (S5):

  S3TransientError   timeouts, 5xx, connection resets -> bounded retry with
                     backoff. The bytes are still on disk; trying again later
                     costs nothing.
  S3ConfigError      bad key, signature mismatch, access denied, no such
                     bucket, unresolvable endpoint -> STOP. Retrying a wrong
                     password faster does not make it righter, and a hot
                     retry loop buries the one message that would fix it.

Nothing here knows what a manifest is, and nothing here writes to a database.
That is publish.py's job; this module only moves bytes.
"""

import hashlib
import os
import threading

DEFAULT_MULTIPART_THRESHOLD = 64 * 1024 * 1024
DEFAULT_PART_SIZE = 16 * 1024 * 1024
DEFAULT_CONCURRENCY = 2
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 60.0

# Content types by object kind. S6 is explicit that these must be correct:
# a video/mp4 served as application/octet-stream will not play in a browser,
# and that is not discoverable until Stage 6.
CONTENT_TYPES = {
    "video": "video/mp4",
    "frames": "application/vnd.apache.parquet",
    "keypoints": "application/vnd.apache.parquet",
    "manifest": "application/json",
    "pointer": "application/json",
}

# Provider error codes that mean "your configuration is wrong", not "try again".
_CONFIG_CODES = {
    "InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied",
    "NoSuchBucket", "AllAccessDisabled", "AccountProblem", "InvalidToken",
    "TokenRefreshRequired", "UnrecognizedClientException", "AuthorizationHeaderMalformed",
    "PermanentRedirect", "InvalidBucketName", "KeyTooLongError",
}


class S3Error(RuntimeError):
    """Base: something went wrong talking to the object store."""


class S3TransientError(S3Error):
    """Worth retrying. The local bytes are untouched."""


class S3ConfigError(S3Error):
    """Not worth retrying until a human changes something."""


class KeyCollision(S3Error):
    """The key exists and holds different bytes.

    Never resolved by overwriting. An archive in which publishing can
    silently replace a published object is not usable as provenance, and the
    most likely cause - two rigs recording one rat in one session - is a
    configuration mistake the operator needs to be told about by name.
    """


class ObjectMissing(S3Error):
    """Stage 5: the catalog says an object exists and the bucket says it does
    not. Not transient - retrying will not bring it back - and not "no data"
    either. A reader must be told the archive is inconsistent, never handed an
    empty result that looks like a quiet interval."""


class IntegrityError(S3Error):
    """Downloaded bytes do not hash to what the manifest recorded."""


def _flag(name, default="0"):
    return os.environ.get(name, default).strip().lower() not in \
        ("0", "false", "no", "off", "")


def _num(name, default, cast=float):
    raw = os.environ.get(name, "").strip()
    try:
        return cast(raw) if raw else default
    except ValueError:
        return default


def uploads_enabled():
    """LOAD_RECORDS_TO_S3 - the master switch for this whole stage.

    Off by default, and off is a complete, supported configuration: the
    recorder still writes and validates everything locally and the catalog
    still indexes it. What you lose is only distribution.
    """
    return _flag("LOAD_RECORDS_TO_S3", "0")


def recorder_id():
    """Which machine this is. Blank is allowed locally, never when publishing.

    Three rigs share one bucket, so an experiment that reaches S3 without a
    machine on it is an experiment nobody can attribute later. Locally the
    question does not arise - there is only this machine - so an unset value
    degrades to a note at startup instead of a refusal to record.
    """
    return os.environ.get("RECORDER_ID", "").strip()


def redact(text):
    """Strip anything that looks like a credential out of a log line."""
    s = str(text)
    for var in ("S3_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY",
                "S3_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID"):
        val = os.environ.get(var, "").strip()
        if val and len(val) > 4:
            s = s.replace(val, f"<{var}>")
    # presigned URLs carry the signature in the query string
    for marker in ("X-Amz-Signature=", "X-Amz-Credential="):
        idx = s.find(marker)
        if idx >= 0:
            end = s.find("&", idx)
            s = s[:idx + len(marker)] + "<redacted>" + (s[end:] if end > 0 else "")
    return s


def classify(exc):
    """Map a botocore exception onto our two-way split."""
    from botocore.exceptions import (ClientError, EndpointConnectionError,
                                     NoCredentialsError, ParamValidationError)
    if isinstance(exc, (NoCredentialsError, ParamValidationError)):
        return S3ConfigError(redact(exc))
    if isinstance(exc, EndpointConnectionError):
        # A bad endpoint and a down network look identical from here. Treat it
        # as transient - retries are bounded, and the last error is reported
        # verbatim, so a typo still surfaces rather than looping forever.
        return S3TransientError(redact(exc))
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {}) or {}
        code = err.get("Code", "")
        status = (exc.response.get("ResponseMetadata", {}) or {}).get(
            "HTTPStatusCode", 0)
        if code in _CONFIG_CODES or status in (401, 403):
            return S3ConfigError(f"{code or status}: {redact(err.get('Message', exc))}")
        return S3TransientError(f"{code or status}: {redact(err.get('Message', exc))}")
    return S3TransientError(redact(exc))


_MISSING = object()


def _is_missing(exc):
    try:
        from botocore.exceptions import ClientError
    except ImportError:                                  # pragma: no cover
        return False
    if not isinstance(exc, ClientError):
        return False
    code = str((exc.response.get("Error", {}) or {}).get("Code", ""))
    status = (exc.response.get("ResponseMetadata", {}) or {}).get("HTTPStatusCode", 0)
    return code in ("NoSuchKey", "404", "NotFound") or status == 404


def sha256_stream(fileobj, chunk=1 << 20):
    """Hash a stream without holding it in memory. Returns (hexdigest, bytes)."""
    h = hashlib.sha256()
    total = 0
    while True:
        block = fileobj.read(chunk)
        if not block:
            break
        h.update(block)
        total += len(block)
    return h.hexdigest(), total


def make_client(**overrides):
    """boto3 client with bounded timeouts, using the project's S3_* names.

    Same resolution order as shared/model_loader.py - one convention for the
    weights pull and the archive push, so there is one place to put the
    endpoint and one set of keys to rotate.
    """
    import boto3
    from botocore.config import Config

    kw = {}
    if os.environ.get("S3_ENDPOINT_URL"):
        kw["endpoint_url"] = os.environ["S3_ENDPOINT_URL"]
    ak = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
    sk = (os.environ.get("S3_SECRET_ACCESS_KEY")
          or os.environ.get("AWS_SECRET_ACCESS_KEY"))
    if ak and sk:
        kw["aws_access_key_id"] = ak
        kw["aws_secret_access_key"] = sk
    kw["region_name"] = os.environ.get("S3_REGION", "us-east-1")

    cfg = {
        "connect_timeout": _num("S3_CONNECT_TIMEOUT_S", DEFAULT_CONNECT_TIMEOUT),
        "read_timeout": _num("S3_READ_TIMEOUT_S", DEFAULT_READ_TIMEOUT),
        # botocore's own retry layer handles the socket-level stutters; our
        # outer loop handles whole-operation retries with visible attempts.
        "retries": {"max_attempts": 3, "mode": "standard"},
    }
    style = os.environ.get("S3_ADDRESSING_STYLE", "").strip()
    if style:
        cfg["s3"] = {"addressing_style": style}
    kw["config"] = Config(**cfg)
    kw.update(overrides)
    return boto3.client("s3", **kw)


class ObjectStore:
    """One bucket, one prefix, bounded concurrency.

    `client` is injectable so the whole publication path can be exercised
    against an in-memory double - including the failure modes that matter
    (a truncated object, a key already taken, an expired key) which are
    exactly the ones a live bucket will not reproduce on demand.
    """

    def __init__(self, bucket, client=None, prefix="", multipart_threshold=None,
                 part_size=None, max_attempts=None, verify_download=None,
                 log=print):
        if not bucket:
            raise S3ConfigError(
                "S3_BUCKET is not set. Uploads are enabled "
                "(LOAD_RECORDS_TO_S3=1) but there is no bucket to upload to.")
        self.bucket = bucket
        self.prefix = (prefix or "").strip("/")
        self._client = client
        self._client_lock = threading.Lock()
        self.multipart_threshold = int(
            multipart_threshold if multipart_threshold is not None
            else _num("S3_MULTIPART_THRESHOLD_MB", 64, float) * 1024 * 1024)
        self.part_size = int(
            part_size if part_size is not None
            else _num("S3_MULTIPART_PART_MB", 16, float) * 1024 * 1024)
        self.max_attempts = int(max_attempts if max_attempts is not None
                                else _num("S3_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS, int))
        self.verify_download = (_flag("S3_VERIFY_DOWNLOAD", "1")
                                if verify_download is None else bool(verify_download))
        self._log = log

    @classmethod
    def from_env(cls, client=None, log=print):
        return cls(os.environ.get("S3_BUCKET", "").strip(), client=client,
                   prefix=os.environ.get("S3_PREFIX", ""), log=log)

    @property
    def client(self):
        with self._client_lock:
            if self._client is None:
                self._client = make_client()
            return self._client

    # ------------------------------------------------------------------ keys
    def key_for(self, relative_key):
        """Manifest keys are relative; the bucket prefix is deployment config.

        Keeping them separate means the local tree, the manifest and the
        bucket all agree on one relative path, and a deployment can still
        park the whole archive under `rigs/` without rewriting manifests.
        """
        rel = str(relative_key).lstrip("/")
        return f"{self.prefix}/{rel}" if self.prefix else rel

    # ------------------------------------------------------------- primitives
    def _call(self, what, fn, *a, **kw):
        """One bounded retry loop, used by every operation below."""
        import time as _time
        last = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return fn(*a, **kw)
            except Exception as e:                       # noqa: BLE001
                err = classify(e)
                if isinstance(err, S3ConfigError):
                    # Prominent and actionable, per S5. Never retried: the
                    # answer is a person changing a setting, and a retry storm
                    # only makes the message harder to find.
                    raise err
                last = err
                if attempt >= self.max_attempts:
                    break
                delay = min(30.0, 0.5 * (2 ** (attempt - 1)))
                self._log(f"[archive] {what} failed (attempt {attempt}/"
                          f"{self.max_attempts}): {err} - retrying in {delay:.1f}s")
                _time.sleep(delay)
        raise S3TransientError(f"{what}: {last}")

    def head(self, relative_key):
        """{'size_bytes', 'etag', 'sha256_meta', 'version_id'} or None."""
        key = self.key_for(relative_key)

        def _do():
            from botocore.exceptions import ClientError
            try:
                return self.client.head_object(Bucket=self.bucket, Key=key)
            except ClientError as e:
                code = str((e.response.get("Error", {}) or {}).get("Code", ""))
                status = (e.response.get("ResponseMetadata", {}) or {}).get(
                    "HTTPStatusCode", 0)
                if code in ("404", "NoSuchKey", "NotFound") or status == 404:
                    return None
                raise

        resp = self._call(f"HEAD {key}", _do)
        if resp is None:
            return None
        meta = {k.lower(): v for k, v in (resp.get("Metadata") or {}).items()}
        return {
            "size_bytes": int(resp.get("ContentLength", 0)),
            # kept for diagnostics only. A multipart ETag ends in "-N" and is
            # NOT an MD5 of the object; nothing here ever treats it as one.
            "etag": str(resp.get("ETag", "")).strip('"'),
            "sha256_meta": meta.get("sha256"),
            "version_id": resp.get("VersionId"),
            "content_type": resp.get("ContentType"),
        }

    def put_file(self, relative_key, path, content_type, sha256=None):
        """Upload one finalized local file. Multipart only above the threshold."""
        from boto3.s3.transfer import TransferConfig
        from recorder.layout import getsize, long_path

        key = self.key_for(relative_key)
        size = getsize(path)
        extra = {"ContentType": content_type}
        if sha256:
            # An identity marker, not integrity: it says "whoever wrote this
            # claimed this hash". Real verification is verify() below. It earns
            # its place by making a re-run able to recognise its own work
            # without downloading the object first.
            extra["Metadata"] = {"sha256": sha256}
        cfg = TransferConfig(multipart_threshold=self.multipart_threshold,
                             multipart_chunksize=self.part_size,
                             max_concurrency=2, use_threads=True)

        def _do():
            self.client.upload_file(long_path(path), self.bucket, key,
                                    ExtraArgs=extra, Config=cfg)

        self._call(f"PUT {key}", _do)
        return {"key": key, "size_bytes": size,
                "multipart": size >= self.multipart_threshold}

    def put_bytes(self, relative_key, data, content_type, sha256=None):
        key = self.key_for(relative_key)
        kw = {"Bucket": self.bucket, "Key": key, "Body": data,
              "ContentType": content_type}
        if sha256:
            kw["Metadata"] = {"sha256": sha256}
        self._call(f"PUT {key}", lambda: self.client.put_object(**kw))
        return {"key": key, "size_bytes": len(data)}

    def get_bytes(self, relative_key, missing_ok=False):
        key = self.key_for(relative_key)

        def _do():
            try:
                resp = self.client.get_object(Bucket=self.bucket, Key=key)
            except Exception as e:                       # noqa: BLE001
                if _is_missing(e):
                    return _MISSING
                raise
            return resp["Body"].read()

        data = self._call(f"GET {key}", _do)
        if data is _MISSING:
            if missing_ok:
                return None
            raise ObjectMissing(f"{key} is not in s3://{self.bucket}")
        return data

    def get_verified(self, relative_key, sha256=None, size_bytes=None):
        """get_bytes, refusing bytes that are not the ones the manifest named."""
        data = self.get_bytes(relative_key)
        if size_bytes is not None and len(data) != int(size_bytes):
            raise IntegrityError(f"{self.key_for(relative_key)}: {len(data)} bytes, "
                                 f"manifest says {size_bytes}")
        if sha256 and hashlib.sha256(data).hexdigest() != sha256:
            raise IntegrityError(f"{self.key_for(relative_key)} does not hash to "
                                 f"{sha256[:16]}...")
        return data

    def download_to(self, relative_key, dest, sha256=None, size_bytes=None,
                    progress=None):
        """Stream one object to `dest`, hashing as it goes. Stage 5 export.

        Written to `dest.part` and renamed only after the hash matches, so an
        interrupted or corrupted download never leaves a file at the final name
        that a resumed export would take for finished work. `progress(n)` is
        called with each block's size.
        """
        from recorder.layout import long_path
        key = self.key_for(relative_key)
        tmp = dest + ".part"

        def _do():
            try:
                resp = self.client.get_object(Bucket=self.bucket, Key=key)
            except Exception as e:                       # noqa: BLE001
                if _is_missing(e):
                    return _MISSING
                raise
            h = hashlib.sha256()
            total = 0
            body = resp["Body"]
            with open(long_path(tmp), "wb") as f:
                while True:
                    block = body.read(1 << 20)
                    if not block:
                        break
                    f.write(block)
                    h.update(block)
                    total += len(block)
                    if progress:
                        progress(len(block))
            return h.hexdigest(), total

        result = self._call(f"GET {key}", _do)
        if result is _MISSING:
            raise ObjectMissing(f"{key} is not in s3://{self.bucket}")
        digest, total = result
        if (size_bytes is not None and total != int(size_bytes)) or \
                (sha256 and digest != sha256):
            try:
                os.unlink(long_path(tmp))
            except OSError:
                pass
            raise IntegrityError(f"{key}: downloaded {total} bytes hashing to "
                                 f"{digest[:16]}..., manifest says {size_bytes} "
                                 f"bytes / {str(sha256)[:16]}...")
        os.replace(long_path(tmp), long_path(dest))
        return {"sha256": digest, "size_bytes": total}

    def presign_get(self, relative_key, ttl_s=900, client=None):
        """A time-limited GET URL for one object (S8 playback).

        Signed with `client`, which the API builds against the endpoint a
        *browser* can reach - a container-only hostname signs a URL nobody
        outside the container can open. Signing is local arithmetic, no
        request is made; credentials never appear in the URL, only a
        signature over them.
        """
        signer = client or self.client
        return signer.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket,
                                  "Key": self.key_for(relative_key)},
            ExpiresIn=int(ttl_s))

    def verify(self, relative_key, sha256, size_bytes):
        """Stream the object back and hash it. The only real proof we have.

        Stage 0 found this provider supports no native checksum on PutObject,
        so there is no way to have the far end confirm the bytes for us. The
        cost is that every archived object is downloaded once - roughly double
        the upload-path bandwidth - which is why it runs on the bounded
        publisher worker and never alongside the encoder.

        Returns a dict; raises S3Error if the object is absent, the wrong
        length, or the wrong bytes.
        """
        key = self.key_for(relative_key)
        head = self.head(relative_key)
        if head is None:
            raise S3TransientError(f"{key} is not there after upload")
        if size_bytes is not None and head["size_bytes"] != size_bytes:
            raise S3Error(f"{key} is {head['size_bytes']} bytes remotely, "
                          f"{size_bytes} locally - truncated or replaced")
        if not self.verify_download:
            # Explicitly opted out. Say what this is worth so nobody reads
            # REMOTE_VERIFIED as more than it now means.
            return {"verified": "length_and_metadata_only",
                    "size_bytes": head["size_bytes"], "sha256": head["sha256_meta"]}

        def _do():
            resp = self.client.get_object(Bucket=self.bucket, Key=key)
            return sha256_stream(resp["Body"])

        digest, total = self._call(f"GET {key} (verify)", _do)
        if size_bytes is not None and total != size_bytes:
            raise S3Error(f"{key} streamed {total} bytes, expected {size_bytes}")
        if sha256 and digest != sha256:
            raise S3Error(f"{key} hashes to {digest[:16]}..., expected "
                          f"{sha256[:16]}... - the remote copy is not our object")
        return {"verified": "downloaded_and_hashed", "size_bytes": total,
                "sha256": digest}

    def put_verified(self, relative_key, path, content_type, sha256, size_bytes):
        """Upload if absent, adopt if already ours, refuse if it is someone
        else's. The whole collision guard lives here.

        Four cases, and each one has to be distinguished or the archive stops
        being trustworthy:

          absent                    -> upload
          present, our hash         -> a previous attempt got there; verify
                                       and move on. This is what makes a
                                       crashed publish safe to re-run.
          present, different hash   -> KeyCollision. Never an overwrite.
          present, no hash metadata -> ambiguous, so ask the bytes: download
                                       and hash. Match adopts it, mismatch is
                                       a collision.
        """
        head = self.head(relative_key)
        if head is not None:
            claimed = head.get("sha256_meta")
            if claimed and claimed == sha256:
                return {**self.verify(relative_key, sha256, size_bytes),
                        "action": "already_present"}
            if claimed and claimed != sha256:
                raise KeyCollision(
                    f"{self.key_for(relative_key)} already exists and claims "
                    f"sha256 {claimed[:16]}..., but we are publishing "
                    f"{sha256[:16]}.... Refusing to overwrite a published "
                    f"object. The usual cause is two machines recording one "
                    f"rat in one session and reaching the same recording number "
                    f"in the same minute - give each rig its own RECORDER_ID "
                    f"and its own S3_PREFIX.")
            # no metadata to compare: settle it with the bytes themselves
            if head["size_bytes"] != size_bytes:
                raise KeyCollision(
                    f"{self.key_for(relative_key)} already exists with "
                    f"{head['size_bytes']} bytes; ours is {size_bytes}. "
                    f"Refusing to overwrite.")
            probe = self.verify(relative_key, None, size_bytes)
            if probe.get("sha256") and probe["sha256"] != sha256:
                raise KeyCollision(
                    f"{self.key_for(relative_key)} already exists with "
                    f"different content (remote {probe['sha256'][:16]}..., "
                    f"ours {sha256[:16]}...). Refusing to overwrite.")
            return {**probe, "action": "already_present"}

        info = self.put_file(relative_key, path, content_type, sha256=sha256)
        return {**self.verify(relative_key, sha256, size_bytes),
                "action": "uploaded", "multipart": info["multipart"]}

    # -------------------------------------------------------------- listings
    def list_keys(self, relative_prefix, limit=None):
        """Full listing of a prefix. Deliberately not incremental.

        The publication pointers are named with the recording machine's wall
        clock, and machine clocks drift. Resuming from the last key seen
        (StartAfter) would permanently skip a pointer written by a rig whose
        clock runs slow, and skip it silently. At a few hundred experiments a
        full listing is milliseconds - take the robust option.
        """
        prefix = self.key_for(relative_prefix)
        out = []
        token = None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if token:
                kw["ContinuationToken"] = token
            resp = self._call(f"LIST {prefix}",
                              lambda kw=kw: self.client.list_objects_v2(**kw))
            for item in resp.get("Contents", []) or []:
                key = item["Key"]
                rel = key[len(self.prefix) + 1:] if self.prefix else key
                out.append({"key": rel, "size_bytes": item.get("Size", 0),
                            "last_modified": item.get("LastModified")})
                if limit and len(out) >= limit:
                    return out
            token = resp.get("NextContinuationToken")
            if not resp.get("IsTruncated") or not token:
                return out

    def list_names(self, relative_prefix):
        """The immediate child "folders" of a prefix, by name. One LIST level.

        S3 has no directories; `Delimiter="/"` is what makes it answer as
        though it did, collapsing everything below the next slash into a
        CommonPrefix and returning those instead of the keys. That is the
        difference between asking "which arenas exist" and downloading a
        listing of every object the archive has ever held - `list_keys` above
        has no delimiter, so over `experiment_data/` it would walk the whole
        bucket to answer a question about a dropdown.

        Names, not prefixes: the caller asked about one level and wants the
        segment, not the path it came from. Sorted, because a dropdown that
        reorders itself between two visits is a dropdown people mis-click.
        """
        prefix = self.key_for(relative_prefix)
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        out = []
        token = None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/",
                  "MaxKeys": 1000}
            if token:
                kw["ContinuationToken"] = token
            resp = self._call(f"LIST {prefix} /",
                              lambda kw=kw: self.client.list_objects_v2(**kw))
            for item in resp.get("CommonPrefixes", []) or []:
                full = item.get("Prefix") or ""
                name = full[len(prefix):].strip("/")
                if name:
                    out.append(name)
            token = resp.get("NextContinuationToken")
            if not resp.get("IsTruncated") or not token:
                return sorted(set(out))

    def delete(self, relative_key):
        key = self.key_for(relative_key)
        self._call(f"DELETE {key}",
                   lambda: self.client.delete_object(Bucket=self.bucket, Key=key))
