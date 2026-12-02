"""Archive recorder (storage_plan.md Stages 2-3).

Stage 2 built the fan-out: the capture loop hands every frame and every
inference result to a bounded queue that is INDEPENDENT of the live-preview
slot, so a slow viewer cannot punch a hole in a recording.

Stage 3 puts a real sink behind those queues:

    frame  -> H.264 encoder -> ~60 s MP4 part -> remux, decode-validate,
              sha256, fsync, atomic rename                        (encoding.py)
    both   -> SQLite journal, WAL, synchronous=FULL, batched ~1 s  (journal.py)
    close  -> join results to frames BY frame_id, write the frames and
              keypoints Parquet chunks                  (chunks.py, parquet_io.py)
    stop   -> immutable manifest listing every object, hash and gap (manifest.py)

Stage 4 adds distribution on top, and only on top:

    publish -> upload every object, stream each one back and hash it,
               upload the manifest LAST, then write the publication
               pointer that makes the recording visible to the other rigs
                            (s3_routines/s3_store.py, s3_routines/publish.py)
    catalog -> a per-machine SQLite index, derived from manifests and
               rebuildable at any time                      (catalog.py)

Stage 5 gets it back out:

    retrieval -> catalog queries shared by the API, the CLI and the panel:
                 which objects overlap a window, what they cost, where the
                 bytes are                                  (retrieval.py)
    export    -> whole-session keypoints / frames / video parts to a folder,
                 resumable, with an export.json of hashes      (export.py)

All of the upload side is switched off by LOAD_RECORDS_TO_S3=0, and off is a complete
configuration: recordings are still written, validated and catalogued
locally. Nothing in Stages 2-3 asks whether an upload succeeded, and a
recording never fails because a bucket was unreachable.

The three facts this package refuses to blur:
  * 'no rat in frame', 'inference crashed' and 'no result ever arrived' are
    different statuses, never one empty row.
  * A missing coordinate is null, never 0.0 - a zero is a real point in the
    corner of the arena.
  * A recording that lost frames says so. It is never promoted to 'complete'
    because it happened to stop cleanly.
"""

__all__ = ["Recorder", "FramePacket", "ResultPacket", "DETECTION_STATUSES"]


def __getattr__(name):
    """Resolved on first use rather than at import.

    Stage 5 made this package something more than the server imports: the
    control panel reads the catalog through `recorder.catalog`, and the panel's
    image has no numpy, PyAV or pyarrow. Importing the recorder eagerly here
    would make `import recorder.retrieval` fail on a missing numpy it never
    uses. `from recorder import Recorder` still works exactly as before.
    """
    if name == "Recorder":
        from .recorder import Recorder
        return Recorder
    if name in ("FramePacket", "ResultPacket", "DETECTION_STATUSES"):
        from . import packets
        return getattr(packets, name)
    raise AttributeError(f"module 'recorder' has no attribute {name!r}")
