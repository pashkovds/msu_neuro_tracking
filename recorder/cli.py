"""Command line for the recorder: recover, list, inspect, verify, publish.

    python -m recorder recover [--dir DIR] [--all]
    python -m recorder list    [--dir DIR]
    python -m recorder inspect RECORDING_DIR [--rows N]
    python -m recorder verify  RECORDING_DIR
    python -m recorder preflight

Stage 4 - upload, verification, catalog:

    python -m recorder sync [--until-idle]      publish everything that is owed
    python -m recorder sync-catalog             pull the other rigs' experiments in
    python -m recorder catalog [--all]          what this machine knows about
    python -m recorder rebuild-catalog --manifest REF
    python -m recorder gc [--older-than H] [--apply]

Stage 5 - getting it back:

    python -m recorder export EXPERIMENT [--recording R] [--from hh:mm:ss]
                              [--to hh:mm:ss] [--kinds video,frames,keypoints]
                              [--format parquet|csv] [--out DIR] [--dry-run]

`sync` is the resume path: it is what turns "we recorded through an S3 outage"
into "it is published, exactly once". It is safe to run at any time, including
while the server is recording - publication takes a per-recording lock and only
touches recordings that already have a manifest.

With LOAD_RECORDS_TO_S3=0 the upload steps are skipped and the same commands
still populate the local catalog, which is the whole point of keeping local
storage a first-class destination rather than a fallback.

Bulk enumeration is an administrative recovery task, never something a GUI
asks for (storage_protocol.md S6) - which is why it lives here and not behind
an HTTP route.
"""

import argparse
import glob
import json
import os
import sys

from . import layout
from .layout import (DEFAULT_RECORD_DIR, MANIFEST_NAME, adopt_tree,
                     configure_ownership, exists, long_path, ownership)


def layout_can_chown():
    return layout.CAN_CHOWN


def _manifest_path(rec_dir):
    path = os.path.join(rec_dir, MANIFEST_NAME)
    return path if exists(path) else None


def cmd_list(args):
    from .recover import find_recordings, needs_recovery
    recordings = find_recordings(args.dir)
    if not recordings:
        print(f"no recordings under {args.dir or DEFAULT_RECORD_DIR}")
        return 0
    for rec in recordings:
        man = _manifest_path(rec)
        if man:
            with open(long_path(man), encoding="utf-8") as f:
                doc = json.load(f)
            r = doc["recording"]
            print(f"{r['capture_status']:<12} complete={str(r['complete']):<5} "
                  f"{len(doc['parts'])} parts  {r.get('started_utc')}  "
                  f"{doc['experiment'].get('name')}")
            print(f"    {rec}")
        else:
            print(f"{'NO MANIFEST':<12} needs_recovery="
                  f"{needs_recovery(rec)}")
            print(f"    {rec}")
    return 0


def cmd_recover(args):
    from .recover import find_recordings, recover_all, recover_recording
    if args.all or not args.recording:
        reports = recover_all(args.dir)
        if not reports:
            print(f"nothing to recover under {args.dir or DEFAULT_RECORD_DIR}")
        for r in reports:
            print(json.dumps(r, indent=2))
        return 0
    report = recover_recording(args.recording)
    print(json.dumps(report, indent=2))
    return 0 if not report.get("parts_failed") else 1


def cmd_inspect(args):
    man = _manifest_path(args.recording)
    if not man:
        print(f"no manifest in {args.recording} - run `recover` first", file=sys.stderr)
        return 2
    with open(long_path(man), encoding="utf-8") as f:
        doc = json.load(f)
    rec, cam = doc["recording"], doc["camera"]
    print(f"experiment  {doc['experiment']['name']}  ({doc['experiment']['experiment_id']})")
    print(f"recording    {rec['recording_id']}")
    print(f"status      capture={rec['capture_status']} archive={rec['archive_status']} "
          f"complete={rec['complete']}")
    print(f"started     {rec['started_utc']}   duration "
          f"{int(rec['duration_ns']) / 1e9:.1f}s")
    print(f"camera      {cam['camera_id']} {cam['width']}x{cam['height']} "
          f"@{cam['nominal_fps']} ts={cam['timestamp_source']}")
    print(f"model       {doc['analysis']['model_name']} "
          f"sha256={str(doc['analysis']['model_hash'])[:16]}...")
    print(f"frames      {rec['frames_journalled']} journalled, "
          f"{rec['results_journalled']} results")
    print(f"detections  {doc['analysis']['detection_status_counts']}")
    print(f"gaps        {json.dumps(doc['gaps'])}")
    print(f"\n{'part':>4}  {'state':<12} {'frames':>7} {'probe':>7} "
          f"{'start_s':>9} {'end_s':>9}  sha256")
    for p in doc["parts"]:
        print(f"{p['part_index']:>4}  {p['state']:<12} {str(p['frame_count']):>7} "
              f"{str(p['probe_frame_count']):>7} "
              f"{(p['start_rel_ns'] or 0) / 1e9:>9.2f} "
              f"{(p['end_rel_ns'] or 0) / 1e9:>9.2f}  {str(p['sha256'])[:16]}")
    print(f"\n{'part':>4}  {'kind':<10} {'rows':>8}  {'start_s':>9} {'end_s':>9}")
    for c in doc["chunks"]:
        print(f"{c['part_index']:>4}  {c['kind']:<10} {str(c['row_count']):>8}  "
              f"{(c['start_rel_ns'] or 0) / 1e9:>9.2f} "
              f"{(c['end_rel_ns'] or 0) / 1e9:>9.2f}")
    if args.rows:
        _dump_rows(doc, args.recording, args.rows)
    return 0


def _dump_rows(doc, rec_dir, n):
    from . import parquet_io as pqio
    kp = [c for c in doc["chunks"] if c["kind"] == "keypoints"]
    if not kp:
        return
    names = doc["analysis"]["keypoint_names"] or []
    obj = next(o for o in doc["objects"] if o["sha256"] == kp[0]["sha256"])
    path = os.path.join(rec_dir, obj["local_path"])
    table = pqio.read_chunk(path).slice(0, n).to_pylist()
    print(f"\nfirst {len(table)} keypoint rows of part {kp[0]['part_index']} "
          f"({', '.join(names)}):")
    for row in table:
        head = (f"  f{row['frame_id']:<7} t={row['video_time_ns']} "
                f"{row['detection_status']:<16}")
        if row["detection_status"] in ("detected",):
            xs = row["x"] or []
            ys = row["y"] or []
            pts = ", ".join("null" if xs[i] is None else f"{xs[i]:.0f},{ys[i]:.0f}"
                            for i in range(len(xs)))
            print(head + pts)
        else:
            print(head + "(no coordinates - stored as null, never 0)")


def cmd_verify(args):
    """Re-hash every object the manifest lists. The offline integrity check."""
    from .encoding import sha256_file
    man = _manifest_path(args.recording)
    if not man:
        print(f"no manifest in {args.recording}", file=sys.stderr)
        return 2
    with open(long_path(man), encoding="utf-8") as f:
        doc = json.load(f)
    bad = 0
    for obj in doc["objects"]:
        path = os.path.join(args.recording, obj["local_path"])
        if not exists(path):
            print(f"MISSING  {obj['local_path']}")
            bad += 1
            continue
        actual = sha256_file(path)
        ok = actual == obj["sha256"]
        bad += 0 if ok else 1
        print(f"{'ok      ' if ok else 'MISMATCH'} {obj['kind']:<10} "
              f"{obj['size_bytes']:>12} bytes  {obj['local_path']}")
    print(f"\n{len(doc['objects'])} objects, {bad} problem(s)")
    return 0 if bad == 0 else 1


def cmd_fix_permissions(args):
    """Hand an existing recording tree back to the host user.

    New recordings do this as they are written; this is for anything created
    before that, or after a RECORD_UID change.
    """
    root = args.dir or DEFAULT_RECORD_DIR
    target = args.recording or root
    info = configure_ownership(root, uid=args.uid, gid=args.gid, log=print)
    if info["uid"] is None and layout_can_chown():
        print("no target user: pass --uid/--gid, or set RECORD_UID/RECORD_GID",
              file=sys.stderr)
        return 2
    n = adopt_tree(target)
    print(f"{n} path(s) under {target} -> uid={info['uid']} gid={info['gid']}, "
          f"files {oct(info['file_mode'])}, dirs {oct(info['dir_mode'])}")
    return 0


def cmd_preflight(args):
    from .recorder import Recorder
    try:
        info = Recorder.preflight()
    except Exception as e:
        print(f"NOT READY: {e}", file=sys.stderr)
        return 1
    print(f"ready: {json.dumps(info)}")
    own = configure_ownership(args.dir or DEFAULT_RECORD_DIR)
    print(f"output ownership: uid={own['uid']} gid={own['gid']} ({own['note']}), "
          f"files {oct(own['file_mode'])}, dirs {oct(own['dir_mode'])}")
    return 0


# ------------------------------------------------------------------ Stage 4

def _open_catalog(args):
    from .catalog import Catalog
    return Catalog(record_dir=args.dir or DEFAULT_RECORD_DIR)


def _store_or_none(args, log=print):
    """The object store, or None when uploads are switched off.

    None is not an error path - it is the local-only configuration, and every
    caller below is written to work with it.
    """
    from s3_routines import s3_store
    if getattr(args, "local", False) or not s3_store.uploads_enabled():
        return None
    return s3_store.ObjectStore.from_env(log=log)


def cmd_sync(args):
    from s3_routines import s3_store
    from s3_routines.publish import sync
    root = args.dir or DEFAULT_RECORD_DIR
    store = _store_or_none(args)
    if store is None and s3_store.uploads_enabled():
        print("--local: skipping uploads for this run even though "
              "LOAD_RECORDS_TO_S3 is on. Recordings are catalogued locally and "
              "stay publishable later.")
    elif store is None:
        print("LOAD_RECORDS_TO_S3 is off - nothing will be uploaded. Local "
              "recordings are still indexed in the catalog below.")
    else:
        print(f"publishing to s3://{store.bucket}/"
              f"{store.prefix + '/' if store.prefix else ''} "
              f"as recorder_id={s3_store.recorder_id() or '(unset)'}")
    reports = sync(root, store=store, until_idle=args.until_idle,
                   local_only=store is None)
    if not reports:
        print("nothing to publish - every local recording is already in the "
              "catalog")
        return 0
    bad = 0
    for r in reports:
        ok = r.get("published")
        bad += 0 if ok else 1
        print(f"{'published' if ok else 'PENDING  '} "
              f"{r.get('archive_status') or '-':<10} "
              f"up={r.get('uploaded', 0)} present={r.get('already_present', 0)} "
              f"verified={r.get('verified', 0)} "
              f"{(r.get('bytes', 0) / 1e6):.1f} MB  {r['dir']}")
        for e in r.get("errors", [])[:3]:
            print(f"    {e}")
    return 0 if bad == 0 else 1


def cmd_sync_catalog(args):
    from s3_routines.publish import recorded_sync_catalog
    # Recorded, so the panel's "last checked" also moves for a sync run here.
    res = recorded_sync_catalog(root=args.dir or DEFAULT_RECORD_DIR, trigger="cli")
    if res["state"] == "failed":
        print(res["error"], file=sys.stderr)
        return 2
    print(f"{res['pointers']} pointer(s): {res['added']} new, "
          f"{res['known']} already known")
    for e in res["errors"]:
        print(f"  SKIPPED {e}")
    # A skipped manifest is reported and never fatal: one unreadable object
    # must not stop a machine learning about all the others.
    return 0


def cmd_export(args):
    """Stage 5 bulk export. Same code path as the archive web UI's exports."""
    from . import retrieval as rt
    from s3_routines import s3_store
    from .export import default_export_dir, run_export
    try:
        frm = None if args.start is None else rt.parse_hms(args.start)
        to = None if args.end is None else rt.parse_hms(args.end)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    selection = {"experiment_id": args.experiment, "recording_id": args.recording,
                 "recorder_id": args.rig, "camera_id": args.camera,
                 "analysis_run_id": args.analysis_run, "from_ns": frm, "to_ns": to,
                 "kinds": args.kinds, "format": args.format}
    catalog = _open_catalog(args)
    store = None
    if os.environ.get("S3_BUCKET", "").strip():
        store = s3_store.ObjectStore.from_env()
    try:
        p = rt.plan(catalog, selection)
        print(f"{p['recording']['experiment_id']} / {p['selection']['recording_id']} "
              f"(rig {p['selection']['recorder_id'] or '-'}), camera "
              f"{p['camera']['camera_id']}, {rt.fmt_hms(p['window']['from_ns'])} - "
              f"{rt.fmt_hms(p['window']['to_ns'])}")
        print(rt.describe_estimate(p))
        if args.dry_run:
            return 0
        last = {"pct": -1}

        def progress(st):
            pct = int(100 * st["bytes_done"] / st["bytes_total"]) \
                if st["bytes_total"] else 100
            if pct // 10 != last["pct"] // 10 or st["phase"] != "fetching":
                last["pct"] = pct
                print(f"  {st['phase']:<8} {st['objects_done']}/{st['objects_total']} "
                      f"objects, {rt.human_bytes(st['bytes_done'])} of "
                      f"{rt.human_bytes(st['bytes_total'])}")

        res = run_export(catalog, selection, out_root=args.out or default_export_dir(),
                         store=store, progress=progress, p=p)
        for f in res["files"]:
            print(f"  {f['path']:<32} {rt.human_bytes(f['size_bytes']):>10}"
                  + (f"  {f['rows']} rows" if "rows" in f else ""))
        if res["missing"]:
            print(f"  note: {len(res['missing'])} part(s) in the window have no "
                  f"data - see parts_without_data in export.json")
        print(f"-> {res['path']}")
        return 0
    except rt.RetrievalError as e:
        print(f"{e.status}: {e.detail}", file=sys.stderr)
        return 1 if e.status == 503 else 2
    finally:
        catalog.dispose()


def cmd_probe_offsets(args):
    """Stage 6: measure the encoder timestamp shift of parts recorded before
    the recorder measured it itself, so the archive web UI's overlay lines up.
    Reads the start of each file (local, else the bucket); writes the catalog."""
    from . import retrieval as rt
    from s3_routines import s3_store
    catalog = _open_catalog(args)
    store = s3_store.ObjectStore.from_env(log=print) \
        if os.environ.get("S3_BUCKET", "").strip() else None
    res = rt.probe_offsets(catalog, store=store, force=args.force)
    print(f"measured {res['measured']}, taken from the manifest "
          f"{res['from_manifest']}, already known {res['skipped']}, "
          f"failed {len(res['failed'])}")
    for what, why in res["failed"][:20]:
        print(f"  {what}: {why}")
    return 0 if not res["failed"] else 1


def cmd_catalog(args):
    from .catalog import list_recordings
    catalog = _open_catalog(args)
    try:
        rows = list_recordings(catalog, experiment=args.experiment,
                              origin=args.origin,
                              published_only=not args.all)
        if not rows:
            print("the catalog is empty - run `python -m recorder sync` to "
                  "index this machine's recordings")
            return 0
        print(f"{'started':<20} {'experiment':<24} {'recording':<26} "
              f"{'rig':<8} {'origin':<7} {'archive':<11} {'dur':>7}")
        for r in rows:
            print(f"{(r['started_at'] or '')[:19]:<20} {r['experiment_id']:<24} "
                  f"{r['recording_id']:<26} {(r['recorder_id'] or '-'):<8} "
                  f"{r['origin']:<7} {r['archive_status']:<11} "
                  f"{r['duration_s']:>6.1f}s")
            if r["last_error"]:
                print(f"    last error: {r['last_error'][:150]}")
        return 0
    finally:
        catalog.dispose()


def cmd_rebuild_catalog(args):
    from s3_routines.publish import PublishError, rebuild_catalog
    try:
        res = rebuild_catalog(args.manifest, root=args.dir or DEFAULT_RECORD_DIR)
    except PublishError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2))
    return 0


def cmd_gc(args):
    """Delete local bytes for published recordings. Dry run unless --apply."""
    from s3_routines.publish import gc
    catalog = _open_catalog(args)
    try:
        res = gc(catalog, retention_hours=args.older_than, apply=args.apply)
        if not res["recordings"]:
            print("nothing is eligible. Local data is kept until a recording is "
                  "published to S3 AND RECORD_RETENTION_HOURS (or --older-than) "
                  "has passed; the default is to keep it forever.")
            print("A LOCAL_ONLY recording is never eligible: there is no second "
                  "copy, so collecting it would delete the experiment.")
            return 0
        for r in res["recordings"]:
            print(f"{r['recording_id']}  published {r['age_hours']}h ago  "
                  f"{r['objects']} object(s)  {r['local_dir']}")
        print(f"\n{res['bytes'] / 1e6:.1f} MB "
              + ("freed" if res["applied"] else "would be freed - re-run with "
                                                "--apply"))
        print("the journal and manifest are kept either way: they are what "
              "`verify` and `rebuild-catalog` read.")
        return 0
    finally:
        catalog.dispose()


def cmd_archive(args):
    """Publish one recording directory. The manual form of what `sync` loops."""
    from s3_routines.publish import publish_recording
    catalog = _open_catalog(args)
    try:
        report = publish_recording(args.recording, catalog=catalog,
                                  store=_store_or_none(args))
        print(json.dumps({k: v for k, v in report.items()}, indent=2,
                         default=str))
        return 0 if report.get("published") else 1
    finally:
        catalog.dispose()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m recorder")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="list local recordings")
    p.add_argument("--dir", default=None, help="record root (default $RECORD_DIR)")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("recover", help="salvage recordings after an unclean exit")
    p.add_argument("recording", nargs="?", help="one recording directory")
    p.add_argument("--dir", default=None)
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_recover)

    p = sub.add_parser("inspect", help="summarize a recording from its manifest")
    p.add_argument("recording")
    p.add_argument("--rows", type=int, default=0, help="also dump N keypoint rows")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("verify", help="re-hash every object in the manifest")
    p.add_argument("recording")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("preflight", help="check the encoder and Parquet stack")
    p.add_argument("--dir", default=None)
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("sync", help="upload and publish everything that is owed")
    p.add_argument("--dir", default=None, help="record root (default $RECORD_DIR)")
    p.add_argument("--until-idle", action="store_true", default=True,
                   help="keep going until nothing is left (the default)")
    p.add_argument("--once", dest="until_idle", action="store_false",
                   help="one pass only")
    p.add_argument("--local", action="store_true",
                   help="catalog locally without uploading, whatever "
                        "LOAD_RECORDS_TO_S3 says")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("sync-catalog",
                       help="pull the other machines' experiments into this "
                            "machine's catalog")
    p.add_argument("--dir", default=None)
    p.set_defaults(func=cmd_sync_catalog)

    p = sub.add_parser("catalog", help="list what the catalog knows")
    p.add_argument("--dir", default=None)
    p.add_argument("--experiment", default=None, help="one experiment id")
    p.add_argument("--origin", default=None, choices=["local", "synced"])
    p.add_argument("--all", action="store_true",
                   help="include recordings that are not published yet")
    p.set_defaults(func=cmd_catalog)

    p = sub.add_parser("export",
                       help="write a recording (or a window of one) to a folder")
    p.add_argument("experiment", help="experiment id, e.g. experiment_openfield-7")
    p.add_argument("--recording", default=None,
                   help="recording id (default: the newest published one)")
    p.add_argument("--rig", default=None,
                   help="recorder id, when two rigs share a recording id")
    p.add_argument("--camera", default=None)
    p.add_argument("--analysis-run", default=None)
    p.add_argument("--from", dest="start", default=None,
                   help="window start, hh:mm:ss from capture start (default: 0)")
    p.add_argument("--to", dest="end", default=None,
                   help="window end, hh:mm:ss (default: end of recording)")
    p.add_argument("--kinds", default="keypoints",
                   help="comma list of video,frames,keypoints (default keypoints)")
    p.add_argument("--format", default="parquet", choices=["parquet", "csv"])
    p.add_argument("--out", default=None, help="export root (default $EXPORT_DIR "
                                               "or ./exports)")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be transferred, and stop")
    p.add_argument("--dir", default=None)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("probe-offsets",
                       help="measure the video timing shift of older parts "
                            "(for the archive web UI's overlay)")
    p.add_argument("--dir", default=None)
    p.add_argument("--force", action="store_true", help="re-measure known parts")
    p.set_defaults(func=cmd_probe_offsets)

    p = sub.add_parser("rebuild-catalog",
                       help="re-ingest one recording from its manifest")
    p.add_argument("--manifest", required=True,
                   help="a manifest.json, a recording directory, or an s3:// URI")
    p.add_argument("--dir", default=None)
    p.set_defaults(func=cmd_rebuild_catalog)

    p = sub.add_parser("archive", help="publish one recording directory")
    p.add_argument("recording")
    p.add_argument("--dir", default=None)
    p.add_argument("--local", action="store_true", help="catalog without uploading")
    p.set_defaults(func=cmd_archive)

    p = sub.add_parser("gc", help="delete local bytes for published recordings")
    p.add_argument("--dir", default=None)
    p.add_argument("--older-than", type=float, default=None,
                   help="hours since publication (default RECORD_RETENTION_HOURS)")
    p.add_argument("--apply", action="store_true",
                   help="actually delete; without it this is a dry run")
    p.set_defaults(func=cmd_gc)

    p = sub.add_parser("fix-permissions",
                       help="hand existing recordings back to the host user")
    p.add_argument("recording", nargs="?", help="one directory (default: all)")
    p.add_argument("--dir", default=None, help="record root")
    p.add_argument("--uid", type=int, default=None)
    p.add_argument("--gid", type=int, default=None)
    p.set_defaults(func=cmd_fix_permissions)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except ImportError as e:
        # Stage 4 is the first thing in this package to need SQLAlchemy. Say
        # that plainly instead of showing a traceback: recording, recovery,
        # `verify` and `inspect` all work perfectly well without it, and the
        # person reading this needs one pip command, not a stack.
        if "sqlalchemy" not in str(e).lower():
            raise
        print(f"`{args.cmd}` needs SQLAlchemy, which is not installed ({e}).\n"
              f"    pip install 'sqlalchemy>=2.0'\n"
              f"Recording, recover, verify and inspect do not need it.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
