"""Minimal, self-contained YOLO-weights loader for the MWE.

Resolution order:
  1. MODEL_S3_URI set  -> download it from the S3-compatible store (env S3_* / AWS_*)
  2. else MODEL_PATH   -> use that local file
  3. else              -> "yolo11n-pose.pt" (ultralytics auto-downloads on first use)

No caching: the S3 object is fetched fresh to a temp file on every start.
"""

import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse


def _split_s3_uri(uri: str):
    p = urlparse(uri)
    if p.scheme != "s3" or not p.netloc:
        raise ValueError(f"not an s3:// URI: {uri!r}")
    return p.netloc, p.path.lstrip("/")


def get_model_path() -> str:
    uri = os.environ.get("MODEL_S3_URI", "").strip()
    if not uri:
        return os.environ.get("MODEL_PATH", "").strip() or "yolo11n-pose.pt"

    import boto3
    from botocore.config import Config

    bucket, key = _split_s3_uri(uri)

    kw = {}
    if os.environ.get("S3_ENDPOINT_URL"):
        kw["endpoint_url"] = os.environ["S3_ENDPOINT_URL"]
    ak = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
    sk = os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY")
    if ak and sk:
        kw["aws_access_key_id"] = ak
        kw["aws_secret_access_key"] = sk
    if os.environ.get("S3_REGION"):
        kw["region_name"] = os.environ["S3_REGION"]
    style = os.environ.get("S3_ADDRESSING_STYLE")
    if style:
        kw["config"] = Config(s3={"addressing_style": style})

    client = boto3.client("s3", **kw)
    dest = Path(tempfile.gettempdir()) / Path(key).name
    print(f"[model] downloading {uri}\n[model]   -> {dest}", flush=True)
    client.download_file(bucket, key, str(dest))
    print(f"[model] done ({dest.stat().st_size / 1e6:.1f} MB)", flush=True)
    return str(dest)
