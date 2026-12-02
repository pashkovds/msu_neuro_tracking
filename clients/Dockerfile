# Shared image for the two mock clients (controller + gui).
# They only need OpenCV with a working GUI (cv2.imshow) + WebSockets (a client
# for both, and the controller's heading API server: websockets>=13 for
# websockets.asyncio.server).
# No torch, no ultralytics.
FROM python:3.11-slim

# runtime libs OpenCV's highgui (Qt/xcb) window needs on Linux + X11
RUN apt-get update && apt-get install -y --no-install-recommends \
      libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 \
      libxkbcommon-x11-0 libfontconfig1 libdbus-1-3 fonts-dejavu-core \
      libxcb1 libxcb-xinerama0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
      libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xfixes0 libxcb-util1 \
 && rm -rf /var/lib/apt/lists/*

RUN pip3 install --no-cache-dir "opencv-python" "numpy" "websockets>=13"

WORKDIR /app
# envfile.py: the scripts load the repo's .env when run natively. There is no
# .env in the image - compose reads it on the host and passes the settings in -
# so it goes unused here, and is copied only so the import need not fail to
# find that out.
COPY clients/controller.py clients/controller_api.py clients/judge.py clients/gui.py \
     shared/skeleton.py shared/envfile.py shared/experiment_config.py /app/
