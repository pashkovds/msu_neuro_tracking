# Stage 5 retrieval API. Its own small image, deliberately not the server's:
# no torch, no CUDA, no OpenCV - reading Parquet and moving bytes out
# of a bucket has no business pulling a multi-gigabyte inference stack, or
# sharing a process with inference.
FROM python:3.11-slim

# fastapi + uvicorn: the HTTP service.  boto3: the bucket.  pyarrow: reading,
# trimming and merging the Parquet chunks.  sqlalchemy: the catalog, through
# the same recorder/catalog.py the server writes it with.
# certifi: botocore trusts certifi's CA list when it is installed and otherwise
# falls back to its own vendored cacert.pem, which lacks GlobalSign Root R6 -
# the root s3.regru.cloud chains to. Without it every call fails with
# CERTIFICATE_VERIFY_FAILED "self-signed certificate in certificate chain".
# (The server image gets certifi transitively, which is why it never saw this.)
# av: probes encoder timing and decodes/re-encodes single merged MP4 exports.
# Pillow: burns archived controller labels and arena geometry into MP4 frames.
RUN pip install --no-cache-dir \
      "fastapi" "uvicorn" "boto3" "certifi" "pyarrow" "sqlalchemy>=2.0" "av" "Pillow"

WORKDIR /app
COPY recorder/ /app/recorder/
COPY s3_routines/ /app/s3_routines/
# includes static/, the archive web UI it serves at /
COPY data_retrieval_api/ /app/data_retrieval_api/
# the skeleton drawn for recordings that did not store their own (Stage 6);
# envfile.py is only used by a native `python -m data_retrieval_api`, which
# loads the repo's .env - there is no .env in the image
COPY shared/skeleton.py shared/envfile.py /app/

# Both are host mounts in docker-compose.yaml. The catalog is read AND written
# here (Refresh from bucket records each sync), and exports must outlive the
# container, so neither may live in the image layer.
ENV RECORD_DIR=/app/recordings \
    EXPORT_DIR=/app/exports \
    API_PORT=8001
RUN mkdir -p /app/recordings /app/exports

EXPOSE 8001
CMD ["python", "-m", "data_retrieval_api"]
