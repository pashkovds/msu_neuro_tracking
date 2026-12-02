"""Turning one ultralytics pose result into wire (normalized) and archive
(pixel) objects, and deciding which detected animal is the rat."""

import hashlib

import config


def rank_candidates(boxes_px, confs, margin=None):
    """Detection indices, the one to treat as the rat first.

    Confidence and size are combined rather than ranked one after the
    other, because neither alone survives contact with a real arena.
    Highest-confidence-wins loses to a crisp little false positive;
    largest-box-wins loses to the shadow the rat casts along a wall. So:
    everything within `margin` of the best score counts as tied, and the
    tie is broken by box area.

    Returns a full ordering, not just the winner. Nothing is discarded
    here - the losers keep their place in the archive as track 1, 2, ...
    so a later reader can still ask how often the model was torn between
    two animals, which is a question a silently filtered archive can
    never answer.
    """
    margin = config.PRIMARY_CONF_MARGIN if margin is None else margin
    n = len(confs)
    if n < 2:
        return list(range(n))
    conf = [float(c) for c in confs]
    area = [max(0.0, float(b[2]) - float(b[0])) *
            max(0.0, float(b[3]) - float(b[1])) for b in boxes_px]
    cutoff = max(conf) - margin
    # contenders first, largest box first within that group; everything
    # else after, by confidence. Total and deterministic either way.
    return sorted(range(n),
                  key=lambda i: (0, -area[i], -conf[i]) if conf[i] >= cutoff
                  else (1, 0.0, -conf[i]))


def extract_objects(res, w, h):
    """Return (wire_objects, archive_objects) from one ultralytics result.

    The wire wants normalized [0, 1] coordinates so a client can draw on a
    resized frame. The archive wants original-image pixels, because that is the
    only convention that still means something once the server that produced it
    is gone (storage_protocol.md S6). Both come from the same single
    .cpu().numpy() transfer - doing it twice would double the sync cost on the
    capture thread for no benefit.

    Ultralytics already maps keypoints back to original-image coordinates, so
    there is no letterbox correction to undo here.

    When the model reports several animals, `rank_candidates` decides
    which one is the rat. It becomes track 0, and it is the only object
    the live view is sent. The archive keeps the rest behind it: a
    judgement recorded on top of the evidence can be revisited later, one
    recorded instead of it cannot.
    """
    if res is None or res.boxes is None or res.keypoints is None             or len(res.boxes) == 0:
        return [], []
    boxes_n = res.boxes.xyxyn.cpu().numpy()
    boxes_px = res.boxes.xyxy.cpu().numpy()
    confs = res.boxes.conf.cpu().numpy()
    kdata = res.keypoints.data.cpu().numpy()   # (N, K, 3) -> x_px, y_px, conf
    wire, archive = [], []
    for track_id, i in enumerate(rank_candidates(boxes_px, confs)):
        b, bp, c, kp = boxes_n[i], boxes_px[i], confs[i], kdata[i]
        if track_id == 0 or not config.GUI_PRIMARY_ONLY:
            wire.append({
                "id": None,
                "score": float(c),
                "primary": track_id == 0,
                "bbox": [float(b[0]), float(b[1]), float(b[2]), float(b[3])],
                "keypoints": [[float(x) / w, float(y) / h, float(v)]
                              for (x, y, v) in kp],
            })
        archive.append({
            "track_id": track_id,
            "score": float(c),
            "bbox_px": [float(bp[0]), float(bp[1]), float(bp[2]), float(bp[3])],
            "keypoints_px": [[float(x), float(y), float(v)] for (x, y, v) in kp],
        })
    return wire, archive


def model_hash(path):
    """sha256 of the weights file. Without it a Parquet chunk cannot say which
    model produced its coordinates, and the numbers stop being reproducible."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest()
    except OSError as e:
        print(f"[server] could not hash the model at {path}: {e!r}", flush=True)
        return None
