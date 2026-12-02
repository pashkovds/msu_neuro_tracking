"""camera.json / .env permissions, on a real POSIX filesystem.

Run inside Linux, in the panel image (it has the Tk libraries the panel
import needs; python:3.11-slim does not):
    docker compose build panel
    docker run --rm -v "$PWD:/repo" -w /repo videoserver-mwe-panel python tests/test_perms.py
"""
import os, shutil, stat, sys, tempfile, types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "shared"), REPO]

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def mode(p):
    return os.stat(p).st_mode & 0o777


TMP = tempfile.mkdtemp(prefix="perm-")

print("\n0. the bug, reproduced: mkstemp + os.replace leaks 0600")
fd, t = tempfile.mkstemp(dir=TMP, suffix=".tmp")
os.close(fd)
victim = os.path.join(TMP, "naive.json")
os.replace(t, victim)
check("a naive atomic write lands 0600", mode(victim) == 0o600, oct(mode(victim)))

print("\n1. panel_store.save_camera lands readable")
cfgdir = os.path.join(TMP, "config")
os.makedirs(cfgdir)
os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(cfgdir, "camera.json")
os.environ["PANEL_ENV_FILE"] = os.path.join(TMP, ".env")
os.environ["PANEL_ENV_TEMPLATE"] = os.path.join(REPO, ".env.example")
sys.path.insert(0, os.path.join(REPO, "clients"))
import panel_settings
import panel_store

panel_store.save_camera(focus=128, autofocus=False)
p = panel_settings.CAMERA_CONFIG
check("camera.json is 0644", mode(p) == 0o644, oct(mode(p)))
check("it is world-readable", bool(os.stat(p).st_mode & stat.S_IROTH))
check("the content is right", panel_store.load_camera()["focus"] == 128)

print("\n2. a second save keeps the mode (no drift back to 0600)")
panel_store.save_camera(brightness=40)
check("still 0644 after re-save", mode(p) == 0o644, oct(mode(p)))

print("\n3. an already-broken 0600 file is healed by the next save")
os.chmod(p, 0o600)
panel_store.save_camera(focus=64)
check("0600 -> 0644 on the next write", mode(p) == 0o644, oct(mode(p)))

print("\n4. CAMERA_CONFIG_MODE overrides")
os.environ["CAMERA_CONFIG_MODE"] = "640"
import importlib
importlib.reload(panel_settings)
panel_store.save_camera(focus=1)
check("honoured as octal", mode(panel_settings.CAMERA_CONFIG) == 0o640,
      oct(mode(panel_settings.CAMERA_CONFIG)))
del os.environ["CAMERA_CONFIG_MODE"]
importlib.reload(panel_settings)

print("\n5. shared/camera.py agrees (the panel's own writer)")
# It imports cv2 for the capture helpers, which the panel image deliberately
# does not carry. The write path never touches cv2, so a stub is enough - and
# stubbing beats skipping, since this writer is the one the panel uses.
if "cv2" not in sys.modules:
    try:
        import cv2                                          # noqa: F401
    except ImportError:
        stub = types.ModuleType("cv2")
        for _n in ("CAP_PROP_FOCUS", "CAP_PROP_AUTOFOCUS", "CAP_PROP_BRIGHTNESS",
                   "CAP_V4L2", "CAP_PROP_FOURCC", "CAP_PROP_FRAME_WIDTH",
                   "CAP_PROP_FRAME_HEIGHT", "CAP_PROP_FPS", "CAP_PROP_BUFFERSIZE"):
            setattr(stub, _n, hash(_n) % 100)
        stub.VideoCapture = lambda *a, **k: None
        stub.VideoWriter_fourcc = lambda *a: 0
        sys.modules["cv2"] = stub
        print("  (cv2 not installed - stubbed, the write path does not use it)")

import camera

q = os.path.join(cfgdir, "camera2.json")
camera.save_camera_config(q, focus=7)
check("save_camera_config is 0644", mode(q) == 0o644, oct(mode(q)))
os.chmod(q, 0o600)
camera.save_camera_config(q, focus=8)
check("it heals an existing 0600 file too", mode(q) == 0o644, oct(mode(q)))
check("content intact", camera.load_camera_config(q)["focus"] == 8)

print("\n6. running as root, the file is handed to the directory's owner")
if os.geteuid() == 0:
    owned = os.path.join(TMP, "owned")
    os.makedirs(owned)
    os.chown(owned, 1234, 5678)          # pretend this is the host bind mount
    os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(owned, "camera.json")
    importlib.reload(panel_settings)
    panel_store.save_camera(focus=9)
    st = os.stat(panel_settings.CAMERA_CONFIG)
    check("uid inherited from the directory", st.st_uid == 1234, str(st.st_uid))
    check("gid inherited from the directory", st.st_gid == 5678, str(st.st_gid))

    print("\n7. RECORD_UID/GID win over the directory")
    os.environ["RECORD_UID"], os.environ["RECORD_GID"] = "4321", "8765"
    panel_store.save_camera(focus=10)
    st = os.stat(panel_settings.CAMERA_CONFIG)
    check("uid from RECORD_UID", st.st_uid == 4321, str(st.st_uid))
    check("gid from RECORD_GID", st.st_gid == 8765, str(st.st_gid))
    del os.environ["RECORD_UID"], os.environ["RECORD_GID"]

    print("\n8. a root-owned directory teaches nothing, and must not crash")
    rootdir = os.path.join(TMP, "rootdir")
    os.makedirs(rootdir)
    os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(rootdir, "camera.json")
    importlib.reload(panel_settings)
    panel_store.save_camera(focus=11)
    check("still written, still 0644",
          mode(panel_settings.CAMERA_CONFIG) == 0o644, oct(mode(panel_settings.CAMERA_CONFIG)))
    check("left as root", os.stat(panel_settings.CAMERA_CONFIG).st_uid == 0)
else:
    print("  (skipped - not root)")

print("\n8b. the feeder file (shared/arena.py) is never left root-owned")
if os.geteuid() == 0:
    import subprocess
    import arena
    os.chmod(TMP, 0o755)                 # mkdtemp's 0700 would lock the user out
    base = os.path.join(TMP, "arena_case")
    cfgd = os.path.join(base, "config")
    os.makedirs(cfgd)
    os.chmod(base, 0o755)
    os.chown(cfgd, 1234, 5678)           # the checkout: the user's
    ad = os.path.join(cfgd, "arena")
    os.makedirs(ad)                      # root-owned, as Docker creates a missing mount
    f = os.path.join(ad, "static_keypoints.json")
    warn = arena.save(f, arena.empty_doc())
    st, sd = os.stat(f), os.stat(ad)
    check("no warning", warn is None, str(warn))
    check("file handed to config/'s owner", (st.st_uid, st.st_gid) == (1234, 5678),
          "%s:%s" % (st.st_uid, st.st_gid))
    check("file 0644", mode(f) == 0o644, oct(mode(f)))
    check("root-owned arena/ handed over too", (sd.st_uid, sd.st_gid) == (1234, 5678))
    check("arena/ 0755", mode(ad) == 0o755, oct(mode(ad)))
    check("no temp file left", [n for n in os.listdir(ad) if n.endswith(".tmp")] == [])
    as_user = subprocess.run(
        [sys.executable, "-c",
         "import os,sys; p=sys.argv[1]; open(p,'w').write('{}'); os.remove(p)", f],
        preexec_fn=lambda: (os.setgid(5678), os.setuid(1234)))
    check("the user can rewrite and delete it without sudo", as_user.returncode == 0)

    os.environ["RECORD_UID"], os.environ["RECORD_GID"] = "4321", "8765"
    arena.save(f, arena.empty_doc())
    check("RECORD_UID/GID win", os.stat(f).st_uid == 4321 and os.stat(f).st_gid == 8765)
    del os.environ["RECORD_UID"], os.environ["RECORD_GID"]

    allroot = os.path.join(TMP, "allroot", "config", "arena")
    os.makedirs(allroot)
    g = os.path.join(allroot, "static_keypoints.json")
    warn = arena.save(g, arena.empty_doc())
    check("everything root: still saved", os.path.exists(g))
    check("...but reported, not silent", warn is not None and "RECORD_UID" in warn, str(warn))

    print("\n8c. camera.json gets the same parent fallback")
    c2 = os.path.join(cfgd, "rootsub")
    os.makedirs(c2)                      # root-owned, under the user's config/
    camera.save_camera_config(os.path.join(c2, "camera.json"), focus=3)
    check("camera.json handed to config/'s owner",
          os.stat(os.path.join(c2, "camera.json")).st_uid == 1234)
else:
    print("  (skipped - not root)")

print("\n9. .env keeps whatever mode it had")
import envfile
for m in (0o600, 0o644):
    e = os.path.join(TMP, "m%o.env" % m)
    shutil.copyfile(os.path.join(REPO, ".env.example"), e)
    os.chmod(e, m)
    envfile.update(e, {"SOURCE_MODE": "camera"})
    check("%s survives the write" % oct(m), mode(e) == m, oct(mode(e)))

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILED else 0)
