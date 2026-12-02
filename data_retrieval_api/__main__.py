"""python -m data_retrieval_api  -  serve the retrieval API on API_PORT (default 8001).

Run from the repo root natively, or as the `data_retrieval_api` compose service.
"""

import os
import sys

import uvicorn

# The repo's .env, for a native run: app.py reads RECORD_DIR / EXPORT_DIR and
# the S3 settings when uvicorn imports it below. Compose passes the same file
# in, and the image has no .env, so this does nothing in the container.
_shared = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)
try:
    import envfile
    envfile.autoload(__file__, log=lambda m: print(f"[api] {m}", flush=True))
except ImportError:                  # an image without envfile.py: env is set
    pass

if __name__ == "__main__":
    uvicorn.run("data_retrieval_api.app:app", host=os.environ.get("API_HOST", "0.0.0.0"),
                port=int(os.environ.get("API_PORT", "8001") or 8001),
                log_level=os.environ.get("API_LOG_LEVEL", "info"))
