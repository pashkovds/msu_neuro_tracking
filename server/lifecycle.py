"""FastAPI startup/shutdown hooks: preflight checks, crash recovery, and
handing control of the capture thread over to capture_loop."""

import threading

import capture_loop
import config
import source
import state
import protocol_state
from recorder import Recorder, identity, layout
from recorder.encoding import EncoderUnavailable


def startup():
    # storage_protocol.md S10: an unusable encoder is a startup failure, not a
    # discovery to make on frame 900 of an experiment that cannot be re-run.
    try:
        state.provenance["encoder"] = Recorder.preflight()
        print(f"[server] recorder preflight ok: {state.provenance['encoder']}", flush=True)
    except EncoderUnavailable as e:
        state.provenance["encoder"] = {"error": str(e)}
        print(f"[server] RECORDING DISABLED - {e}", flush=True)
    except Exception as e:
        state.provenance["encoder"] = {"error": repr(e)}
        print(f"[server] RECORDING DISABLED - preflight failed: {e!r}", flush=True)

    # Same principle as the encoder check: say now where a recording would land,
    # rather than after someone presses R with an animal already in the arena.
    # The ids can still change (PUT /identity), so this is where the NEXT
    # recording would go if one started this instant - no session is claimed.
    try:
        ids = identity.current()
        session = identity.format_session_id(
            identity.next_session_number(config.RECORD_DIR, ids))
        print(f"[server] next recording -> {layout.archive_prefix(ids, session)}"
              f"/{layout.VIDEOTRACKING}/{layout.format_recording_id(1)}",
              flush=True)
        placeholders = [f for f, src in identity.document()["source"].items()
                        if src == "default"]
        if placeholders:
            print(f"[server] NOTE: {', '.join(sorted(placeholders))} are still "
                  f"test placeholders - set them from the gui before recording "
                  f"anything you intend to keep", flush=True)
    except ValueError as e:
        print(f"[server] identity is not usable: {e}", flush=True)

    # Which protocol's numbers this rig will judge with, said at startup for
    # the same reason as the encoder check above: afterwards is too late. A
    # session running on .env defaults because the bucket was unreachable
    # looks exactly like one pinned to a protocol, right up until the data is
    # analysed.
    try:
        protocol_state.refresh(log=lambda m: print(m, flush=True))
    except Exception as e:                              # noqa: BLE001
        print(f"[server] could not read the protocol: {e!r} - judging with "
              f"this rig's own defaults", flush=True)

    # Files written by a root container land on a bind mount as root:root, and
    # the person who ran the experiment then needs sudo to open their own data.
    if config.RECORD_SINK == "disk":
        own = layout.configure_ownership(config.RECORD_DIR, log=lambda m: print(m, flush=True))
        if own["uid"] is None and layout.CAN_CHOWN:
            print(f"[server] NOTE: {own['note']}", flush=True)

    if config.RECOVER_ON_START and config.RECORD_SINK == "disk":
        threading.Thread(target=_recover_orphans, daemon=True,
                         name="rec-recover").start()

    if config.RECORD_SINK == "disk":
        _start_publisher()

    # Seed the source from .env / the console prompt. None means idle:
    # the worker starts, loads the model, and waits for POST /config.
    if not state.mode_resolved:
        # __main__ resolves this first so a console prompt appears before
        # uvicorn's banner. Reaching here unresolved means a different
        # entrypoint started us, and SOURCE_MODE still has to be honoured.
        state.resolved_mode = source.resolve_source_mode()
    state.runtime["mode"] = state.resolved_mode
    if state.runtime["mode"] is None:
        print("[server] starting IDLE - choose a source with the control "
              "panel (python clients/panel.py) or set SOURCE_MODE in .env",
              flush=True)
    threading.Thread(target=capture_loop.capture_worker, daemon=True).start()


def _start_publisher():
    """Bring up the Stage 4 publisher and hand it whatever is already owed.

    Runs whether or not uploads are enabled: with LOAD_RECORDS_TO_S3=0 it
    still walks finished recordings into the local catalog, which is what
    makes `python -m recorder catalog` answer on a machine that never uploads.

    The backlog scan at startup is the other half of "recording never depends
    on S3": a recording made while the bucket was unreachable publishes itself
    at the next boot without anyone remembering to type `sync`.
    """
    try:
        from s3_routines.publish import BackgroundPublisher
        from s3_routines.s3_store import ObjectStore
    except Exception as e:                              # noqa: BLE001
        print(f"[server] archive publisher unavailable: {e!r}", flush=True)
        return

    # The S3 client is built whenever this machine is CONFIGURED for uploads -
    # a bucket, credentials and a recorder id - and not according to whether
    # uploads are wanted. Whether they are wanted is the operator's switch
    # (state.runtime["upload_to_s3"]), which they can change while the server
    # runs; building the client needs credentials and can only happen here, so
    # the two questions are answered in different places on purpose.
    #
    # Building it costs nothing until something is uploaded: ObjectStore.from_env
    # validates configuration and creates a client, it does not call S3.
    store = None
    if not config.S3_BUCKET:
        print("[server] archive: local only - no S3_BUCKET, so recordings are "
              "catalogued but cannot be uploaded from here", flush=True)
    elif not config.RECORDER_ID:
        # Loud, unlike the no-bucket case above: that one is a machine that was
        # never meant to upload, this one is a machine that was - the bucket is
        # right there - and cannot. Said at boot rather than at the first
        # upload, so the operator finds out before an experiment they cannot
        # re-run rather than after it.
        print("[server] UPLOADS DISABLED - S3_BUCKET is set but RECORDER_ID "
              "is unset. Three rigs share one bucket, so an uploaded "
              "experiment has to say which machine made it. Set "
              "RECORDER_ID=rig-a in .env. Recording continues; recordings stay "
              "local and publish later with `python -m recorder sync`.",
              flush=True)
    else:
        try:
            store = ObjectStore.from_env(log=lambda m: print(m, flush=True))
            print(f"[server] archive: s3://{store.bucket}/{store.prefix} as "
                  f"recorder_id={config.RECORDER_ID}, uploads "
                  f"{'ON' if state.runtime['upload_to_s3'] else 'OFF'} "
                  f"(the gui switches this per run)", flush=True)
        except Exception as e:                          # noqa: BLE001
            print(f"[server] archive: local only - {e}", flush=True)

    try:
        state.publisher = BackgroundPublisher(
            root=config.RECORD_DIR, store=store,
            # Asked immediately before each recording is published, so a
            # backlog queued while the switch was on stays local if it has
            # since gone off - and vice versa.
            gate=lambda: bool(state.runtime["upload_to_s3"]),
            log=lambda m: print(m, flush=True)).start()
        state.publisher.submit_backlog()
    except Exception as e:                              # noqa: BLE001
        state.publisher = None
        print(f"[server] archive publisher failed to start: {e!r}", flush=True)


def _recover_orphans():
    """Salvage anything a previous run left unfinished (S5).

    Runs on its own thread: recovery decodes and re-hashes files, which can
    take a while, and it must not delay the camera opening.
    """
    try:
        from recorder.recover import find_recordings, needs_recovery, recover_recording
    except Exception as e:
        print(f"[server] recovery unavailable: {e!r}", flush=True)
        return
    pending = [d for d in find_recordings(config.RECORD_DIR) if needs_recovery(d)]
    if not pending:
        return
    print(f"[server] {len(pending)} unfinished recording(s) found - recovering",
          flush=True)
    for rec_dir in pending:
        try:
            report = recover_recording(
                rec_dir, log=lambda m: print(f"[server] {m}", flush=True))
            print(f"[server] recovered {rec_dir}: "
                  f"{report['parts_verified']} verified, "
                  f"{report['parts_salvaged']} salvaged, "
                  f"{report['parts_failed']} failed, "
                  f"{report['lost_tail_frames']} tail frames lost", flush=True)
            # A salvaged recording has a manifest now, so it is publishable.
            # The startup backlog scan may well have run before this finished,
            # which is why recovery hands it over itself.
            if state.publisher is not None and report.get("manifest"):
                state.publisher.submit(rec_dir)
        except Exception as e:
            print(f"[server] recovery FAILED for {rec_dir}: {e!r}", flush=True)


def shutdown():
    """SIGTERM/SIGINT: stop accepting, drain, finalize, within the deadline.

    Without this a `docker compose down` during an experiment would leave the
    last part fragmented and unindexed - recoverable, but only by running
    recovery, and only after losing whatever was still in the queues.
    """
    state.shutting_down.set()
    state.mode_change.set()          # wake the capture worker out of its idle wait
    if not state.recorder.running:
        _stop_publisher()
        return
    print("[server] shutting down with a recording active - finalizing", flush=True)
    ended = state.sessions.interrupt("server shutdown")
    summary = state.recorder.stop(capture_status="INTERRUPTED",
                            status_detail="server shutdown")
    if ended:
        print(f"[server] recording {ended['experiment_id']} marked INTERRUPTED; "
              f"{summary.get('parts_ready')} part(s) published", flush=True)
    _stop_publisher()


def _stop_publisher():
    """Let an in-flight upload finish if it is nearly done, then let go.

    An interrupted upload costs nothing: the local bytes are still there, the
    keys are content-addressed, and the next `sync` picks up exactly where
    this left off. So shutdown waits a few seconds out of politeness and never
    blocks on the network - S5 is explicit that a network outage must not
    prevent shutdown.
    """
    pub = state.publisher
    if pub is None:
        return
    st = pub.status()
    if st.get("queued"):
        print(f"[server] {st['queued']} recording(s) still to publish - they "
              f"will resume on the next start, or run "
              f"`python -m recorder sync`", flush=True)
    try:
        pub.stop(timeout=5.0)
    except Exception:                                   # noqa: BLE001
        pass
