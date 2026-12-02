"""Host-visible ownership: the decision logic, exercised on any platform.

The real chown only happens on Linux inside the container, so the calls are
stubbed here and what is asserted is *what the recorder decides to do* - which
uid it picks, where it got it from, and which paths it applies it to. Shipping
that logic unverified because the dev machine is Windows is how recordings end
up root-owned on the rig.
"""
import os, sys, tempfile, uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from recorder import layout

ok = True
def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}" + (f"  {extra}" if extra else ""))


# ---- stub the POSIX calls so the logic runs unchanged on Windows -------------
CHOWNED = {}
CHMODED = {}
FAKE_OWNER = {}          # path -> uid, what os.stat should report

_real_chown = getattr(os, "chown", None)
_real_chmod = os.chmod
_real_stat = os.stat

WIN_LONG_PREFIX = "\\\\?\\"          # the four characters  \  \  ?  \


def key(path):
    """adopt() goes through long_path(), which on Windows returns an absolute
    path behind the long-path prefix. Strip it so assertions can name paths
    the ordinary way."""
    s = str(path)
    if s.startswith(WIN_LONG_PREFIX):
        s = s[len(WIN_LONG_PREFIX):]
    return os.path.normcase(os.path.normpath(os.path.abspath(s)))


def fake_chown(path, uid, gid):
    CHOWNED[key(path)] = (uid, gid)

def fake_chmod(path, mode):
    CHMODED[key(path)] = mode
    # don't actually chmod - Windows would reject most of these
    return None

def fake_stat(path, *args, **kwargs):
    st = _real_stat(path, *args, **kwargs)
    k = key(path)
    if k in FAKE_OWNER:
        class S:
            st_uid = FAKE_OWNER[k][0]
            st_gid = FAKE_OWNER[k][1]
            st_mode = st.st_mode
        return S()
    return st

os.chown = fake_chown
os.chmod = fake_chmod
os.stat = fake_stat
layout.CAN_CHOWN = True

def reset(**env):
    CHOWNED.clear(); CHMODED.clear(); FAKE_OWNER.clear()
    for k in ("RECORD_UID", "RECORD_GID", "RECORD_FILE_MODE", "RECORD_DIR_MODE"):
        os.environ.pop(k, None)
    os.environ.update(env)


print("\n1. explicit RECORD_UID / RECORD_GID wins")
root = tempfile.mkdtemp(prefix="own-")
reset(RECORD_UID="1000", RECORD_GID="1000")
info = layout.configure_ownership(root)
check("uid taken from the environment", info["uid"] == 1000 and info["gid"] == 1000,
      f"uid={info['uid']} gid={info['gid']}")
check("source is reported", "RECORD_UID" in info["note"], info["note"])

print("\n2. otherwise inherited from the recordings directory")
root2 = tempfile.mkdtemp(prefix="own-")
reset()
FAKE_OWNER[key(root2)] = (1234, 5678)
info = layout.configure_ownership(root2)
check("uid inherited from the mount", info["uid"] == 1234 and info["gid"] == 5678,
      f"uid={info['uid']} gid={info['gid']}")
check("source is reported", "inherited" in info["note"], info["note"])

print("\n3. a root-owned mount teaches nothing - say so instead of guessing")
root3 = tempfile.mkdtemp(prefix="own-")
reset()
FAKE_OWNER[key(root3)] = (0, 0)
info = layout.configure_ownership(root3)
check("no uid chosen", info["uid"] is None, str(info["uid"]))
check("the note names the fix", "RECORD_UID=$(id -u)" in info["note"], info["note"])

print("\n4. modes are octal, however they are written")
reset(RECORD_UID="1000", RECORD_FILE_MODE="0666", RECORD_DIR_MODE="777")
info = layout.configure_ownership(root)
check("0666 parsed as octal", info["file_mode"] == 0o666, oct(info["file_mode"]))
check("777 parsed as octal too", info["dir_mode"] == 0o777, oct(info["dir_mode"]))
reset(RECORD_UID="1000", RECORD_FILE_MODE="not-a-mode")
info = layout.configure_ownership(root)
check("garbage falls back to the default", info["file_mode"] == 0o664,
      oct(info["file_mode"]))

print("\n5. every directory the tree creates is adopted")
root4 = tempfile.mkdtemp(prefix="own-")
reset(RECORD_UID="1000", RECORD_GID="1000")
layout.configure_ownership(root4)
ids = {"arena_id": "ownfield", "protocol_id": "p1", "rat_id": "KK3",
       "operator_id": "ab", "experiment_id": "2026_09_15_session_1"}
rid = layout.allocate_recording_id(layout.recordings_dir(root4, ids))
rec = layout.local_path(root4, ids, rid)
dirs = layout.make_tree(rec, "cam0")
for name, d in dirs.items():
    check(f"{name} dir adopted", CHOWNED.get(key(d)) == (1000, 1000), d[-60:])
check("the claimed recording dir was adopted",
      CHOWNED.get(key(rec)) == (1000, 1000))
check("directories got the directory mode",
      all(CHMODED.get(key(d)) == 0o775 for d in dirs.values()))

print("\n6. a published file is adopted BEFORE it appears at its final name")
tmp = os.path.join(dirs["video"], "vid_00000.faststart.tmp")
final = os.path.join(dirs["video"], "vid_00000.mp4")
with open(tmp, "wb") as f:
    f.write(b"x" * 16)
CHOWNED.clear(); CHMODED.clear()
layout.atomic_publish(tmp, final)
check("the temp file was chowned, not the final name",
      key(tmp) in CHOWNED and key(final) not in CHOWNED,
      f"chowned: {[os.path.basename(k) for k in CHOWNED]}")
check("it carries the file mode",
      CHMODED.get(key(tmp)) == 0o664)
check("the file is where it should be", os.path.exists(final))

print("\n7. a refused chown never fails the recording")
def refusing_chown(path, uid, gid):
    raise PermissionError(1, "Operation not permitted")
os.chown = refusing_chown
reset(RECORD_UID="1000")
layout.configure_ownership(root4)
tmp2 = os.path.join(dirs["video"], "00001.tmp")
final2 = os.path.join(dirs["video"], "vid_00001.mp4")
with open(tmp2, "wb") as f:
    f.write(b"y" * 16)
try:
    layout.atomic_publish(tmp2, final2)
    published = os.path.exists(final2)
except Exception as e:
    published = False
    print("   raised:", repr(e))
check("the object is still published", published)
os.chown = fake_chown

print("\n8. fix-permissions walks an existing tree")
reset(RECORD_UID="4242", RECORD_GID="4242")
layout.configure_ownership(root4)
n = layout.adopt_tree(root4)
check("every path visited", n > 5, f"{n} paths")
check("the deep parquet dir was included",
      CHOWNED.get(key(dirs["analysis"])) == (4242, 4242))
check("the published mp4 was included",
      CHOWNED.get(key(final)) == (4242, 4242))

print("\n9. on a platform without chown it is a silent no-op")
layout.CAN_CHOWN = False
CHOWNED.clear()
info = layout.configure_ownership(root4)
check("no uid, no calls, no error",
      info["uid"] is None and not CHOWNED and layout.adopt(final) is False,
      info["note"])

os.chown = _real_chown if _real_chown else fake_chown
os.chmod = _real_chmod
os.stat = _real_stat
print("\n" + ("ALL PASS" if ok else "SOME CHECKS FAILED"))
sys.exit(0 if ok else 1)
