# Pose server: needs Ultralytics (YOLO) + a WebSocket stack + boto3 for the S3 pull.
# The Ultralytics image already carries torch / OpenCV / numpy.
FROM ultralytics/ultralytics:latest

# The base image's bundled torch may predate Blackwell / RTX 50-series (compute
# capability sm_120). If you see "sm_120 is not compatible with the current
# PyTorch installation", reinstall torch + torchvision from the CUDA 12.8 wheel
# index, which ships sm_120 kernels. Harmless (a no-op upgrade) on older GPUs.
RUN pip3 install --no-cache-dir --upgrade \
      --index-url https://download.pytorch.org/whl/cu128 \
      torch torchvision

RUN pip3 install --no-cache-dir \
      "fastapi" "uvicorn[standard]" "websockets" "boto3" "python-dotenv"

# Stage 3 recorder: PyAV wraps ffmpeg (H.264 encode, remux, decode-validation),
# pyarrow writes the frames / keypoints Parquet chunks. The PyAV wheels bundle
# their own ffmpeg with libx264, so no apt-get is needed - and if you ever swap
# to a build without it, the server refuses to start recordings at boot rather
# than discovering it mid-experiment.
RUN pip3 install --no-cache-dir "av" "pyarrow"

# Stage 4 archive: the catalog is SQLite behind SQLAlchemy, so the move to
# PostgreSQL that storage_plan.md describes stays a connection-string change.
# boto3 is already installed above for the weights pull; the uploader reuses it.
RUN pip3 install --no-cache-dir "sqlalchemy>=2.0"

WORKDIR /app
COPY shared/model_loader.py shared/camera.py shared/skeleton.py \
     shared/ownership.py shared/arena.py shared/envfile.py shared/experiment_config.py \
     server/static_points.py server/protocol_state.py server/experiment_state.py \
     server/experiment_config_request.py \
     server/server.py server/config.py server/store.py server/state.py \
     server/source.py server/detection.py server/capture_loop.py \
     server/lifecycle.py server/routes_http.py server/routes_ws.py \
     server/session.py server/metrics.py server/infer_device.py /app/

# Adding a module to server/ is NOT enough - it has to be named above or the
# image does not contain it, and the container dies at import. The host run
# cannot show this (the file is simply there); tests/test_infer_device.py §6
# checks every Dockerfile against what its own code imports.
COPY shared/experiment_config.py /app/shared/experiment_config.py
COPY recorder/ /app/recorder/
COPY s3_routines/ /app/s3_routines/

# Recordings land here. docker-compose mounts a host directory over it so they
# outlive the container - without that mount, `docker compose down` deletes the
# experiment.
RUN mkdir -p /app/recordings

EXPOSE 8000
CMD ["python", "/app/server.py"]
