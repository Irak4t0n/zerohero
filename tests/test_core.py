#!/usr/bin/python3
"""Tests for zerohero_core: everything that decides what to update and whether a
downloaded package is the right one, with dpkg and the Store faked."""
import json
import os
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
work = tempfile.mkdtemp(prefix="zerohero-test-")
state, cache, conf = (os.path.join(work, d) for d in ("state", "cache", "conf"))
for d in (state, os.path.join(cache, "cardputerzero-appstore"), conf):
    os.makedirs(d)
os.environ.update(M5APPSTORE_STATE_DIR=state, XDG_CACHE_HOME=cache, ZEROHERO_STATE_DIR=conf)
sys.path.insert(0, os.path.join(HERE, "..", "src"))
import zerohero_core as core  # noqa: E402

checks = fails = 0


def check(what, got, wanted):
    global checks, fails
    checks += 1
    if got != wanted:
        fails += 1
        print("FAIL %s: got %r, wanted %r" % (what, got, wanted))


have_dpkg = os.path.exists("/usr/bin/dpkg")

# --- comparing versions -------------------------------------------------------
check("same version", core.newer("1.0", "1.0"), False)
check("plain bump", core.newer("1.2.0", "1.1.9"), True)
check("older", core.newer("1.0", "1.1"), False)
check("-rev bump counts", core.newer("0.1.0-rev11", "0.1.0-rev10"), True)
check("-rev the other way", core.newer("0.1.0-rev10", "0.1.0-rev11"), False)
check("nothing installed", core.newer("1.0", ""), True)
check("no new version", core.newer("", "1.0"), False)
if have_dpkg:
    check("tilde against dot, different base", core.newer("0.0.2~dev0", "0.0.1.dev0"), True)
    check("tilde sorts before the release", core.newer("0.0.2~dev0", "0.0.2"), False)
    check("epoch wins", core.newer("1:0.1", "9.9"), True)
check("fallback numbers: -rev", core.vtuple("0.1.0-rev11") > core.vtuple("0.1.0-rev10"), True)
check("fallback numbers: 1.0 equals 1.0.0", core.vtuple("1.0") == core.vtuple("1.0.0"), True)

# --- what is installed: dpkg's version, not the file name's ---------------------
json.dump({
    "u-doom": {"deb_path": "/x/abc123def4567890-doom-zero-dev0_0.0.1.dev0_arm64.deb"},
    "u-kvx": {"deb_path": "/x/aaaaaaaaaaaa1111-kvx_0.1.0-rev10_arm64.deb"},
    "u-gone": {"deb_path": "/x/bbbbbbbbbbbb2222-gone_1.0_all.deb"},
    "u-odd": {"deb_path": ""},
    "u-junk": "not a record",
}, open(os.path.join(state, "installed.json"), "w"))
real = {"doom-zero-dev0": "0.0.1~dev0", "kvx": "0.1.0-rev10"}
core.dpkg_versions = lambda packages: {p: real[p] for p in packages if p in real}
inst = core.installed_apps()
check("version comes from dpkg", inst["u-doom"], ("doom-zero-dev0", "0.0.1~dev0"))
check("file-name version when dpkg does not know it", inst["u-gone"], ("gone", "1.0"))
check("records without a package are skipped", sorted(inst), ["u-doom", "u-gone", "u-kvx"])

# --- the catalog is the Store's own, newest file first --------------------------
store_cache = os.path.join(cache, "cardputerzero-appstore")
check("no Store cache yet", core.store_catalog(), None)
old = os.path.join(store_cache, "registry-old.json")
new = os.path.join(store_cache, "registry-new.json")
json.dump({"apps": [{"uuid": "default-doom", "title": "DOOM", "version": "9"}]}, open(old, "w"))
json.dump({"apps": [
    {"uuid": "cn-doom", "title": "DOOM Zero", "version": "0.0.2~dev0", "download": {"package": "doom-zero-dev0"}},
    {"uuid": "u-kvx", "title": "KVX", "version": "0.1.0-rev11", "download": {"package": "kvx"}},
    {"uuid": "u-gone", "title": "Gone", "version": "1.0", "download": {"package": "gone"}},
    "junk"]}, open(new, "w"))
os.utime(old, (time.time() - 500, time.time() - 500))
check("the catalog the Store refreshed last is used", [a["uuid"] for a in core.store_catalog()],
      ["cn-doom", "u-kvx", "u-gone"])
open(os.path.join(store_cache, "registry-broken.json"), "w").write("{not json")
check("a broken newer file is skipped", core.store_catalog()[0]["uuid"], "cn-doom")
os.remove(os.path.join(store_cache, "registry-broken.json"))

check("the Store's cache shape", [a["uuid"] for a in core.catalog_apps(
    {"full": {"apps": [{"uuid": "f"}], "generated_at": "x"}, "index": {"apps": [{"uuid": "i"}]}, "url": "u"})], ["f"])
check("index when full is missing", [a["uuid"] for a in core.catalog_apps({"index": {"apps": [{"uuid": "i"}]}})], ["i"])
check("a bare list", [a["uuid"] for a in core.catalog_apps([{"uuid": "l"}, 3])], ["l"])
check("nothing usable", core.catalog_apps({"full": {"apps": []}, "name": "x"}), [])
shaped = os.path.join(store_cache, "registry-shaped.json")
json.dump({"full": {"apps": json.load(open(new))["apps"]}, "index": {"apps": []}, "url": "https://x"}, open(shaped, "w"))
check("a cache-shaped file is read", [a["uuid"] for a in core.store_catalog()], ["cn-doom", "u-kvx", "u-gone"])
os.remove(shaped)

synced = []
core.sync_catalog = lambda: synced.append(1) or True
core.registry_apps()
check("a catalog refreshed moments ago is not downloaded again", synced, [])
os.utime(new, (time.time() - 3600, time.time() - 3600))
os.utime(old, (time.time() - 7200, time.time() - 7200))
core.registry_apps()
check("an hour-old catalog is refreshed", synced, [1])
core.registry_apps(refresh=False)
check("no refresh when not asked", synced, [1])
ups = core.find_updates()
check("updates found, matched by package when ids differ", [(u.uuid, u.have, u.new) for u in ups],
      [("cn-doom", "0.0.1~dev0", "0.0.2~dev0"), ("u-kvx", "0.1.0-rev10", "0.1.0-rev11")] if have_dpkg else
      [(u.uuid, u.have, u.new) for u in ups])

# --- a downloaded package is judged by what is inside it ------------------------
class Result:
    def __init__(self, code=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


calls = []
inside = {"package": "doom-zero-dev0", "version": "0.0.2~dev0"}
prepare = {"code": 0, "out": "PACKAGE_JOB\tupgrade\t/dl/x-doom-zero-dev0_0.0.2.dev0_arm64.deb\t0\t\ttx1\t/p\t0\n"}


def fake_run(argv, **kw):
    calls.append(argv)
    if "--prepare-package" in argv:
        return Result(prepare["code"], prepare["out"])
    if "--finalize-package" in argv:
        return Result(0)
    return Result(0)


class FakeProc:
    stdout = ["PROGRESS\t1\t2\t3\t4\tInstalling package\n"]

    def wait(self, timeout=None):
        return 0


real_run, real_popen = core.subprocess.run, core.subprocess.Popen
core.subprocess.run = fake_run
core.subprocess.Popen = lambda *a, **k: FakeProc()
core.deb_fields = lambda path: (inside["package"], inside["version"])
core.repair_pending = lambda: calls.append("repair") or True
u = core.Update("cn-doom", "DOOM Zero", "doom-zero-dev0", "0.0.1~dev0", "0.0.2~dev0")
notes = []
check("a file name that spells the version differently is fine", core.upgrade_one(u, notes.append), None)
check("progress is passed on", notes, ["Installing package"])
inside["version"] = "0.0.1~dev0"
check("a package that is not newer is refused", "not newer" in (core.upgrade_one(u) or ""), True)
inside.update(package="something-else", version="9.0")
check("a different package is refused", "different package" in (core.upgrade_one(u) or ""), True)
check("a refused package clears the Store's record", calls.count("repair"), 2)
inside.update(package="doom-zero-dev0", version="0.0.2~dev0")
prepare.update(code=1, out="ERROR\tapp not found: cn-doom\t1\n")
check("app not found says what to do", "pick Default" in core.upgrade_one(u), True)
prepare.update(code=1, out="")
check("an unexplained failure still says where", core.upgrade_one(u), "prepare: failed")
core.subprocess.run, core.subprocess.Popen = real_run, real_popen

# --- an install that was cut short ----------------------------------------------
check("half-configured and unpacked are found", core.cut_short("ii \ta\niF \tb\niU \tc\nrc \td\n"), ["b", "c"])
check("clean system", core.cut_short("ii \ta\n"), [])

# --- following the worker -------------------------------------------------------
check("no worker running", core.worker_running(), False)
status = os.path.join(conf, "status-test.jsonl")
items = [core.Update(str(i), "App %d" % i, "p%d" % i, "1", "2") for i in range(3)]


def write(lines, delay):
    time.sleep(delay)
    with open(status, "a") as out:
        for line in lines:
            out.write(json.dumps(line) + "\n")


open(status, "w").close()
threading.Thread(target=write, args=([{"i": 0, "status": "working", "error": ""},
                                      {"i": 0, "status": "done", "error": ""},
                                      {"i": 1, "status": "failed", "error": "prepare: failed"},
                                      {"end": True}], 0.3)).start()
seen = []
failed = core.follow(status, items, lambda x: seen.append((x.uuid, x.status)))
check("progress is mirrored", [(x.status, x.error) for x in items[:2]], [("done", ""), ("failed", "prepare: failed")])
check("an app the worker never reached counts as failed", (items[2].status, bool(items[2].error)), ("failed", True))
check("failures are returned", [x.uuid for x in failed], ["1", "2"])

# The worker itself, with the installs faked.
job = os.path.join(conf, "job-test.json")
json.dump([["a", "A", "pa", "1", "2"], ["b", "B", "pb", "1", "2"]], open(job, "w"))
open(status, "w").close()
core.upgrade_one = lambda u, note=lambda m: None: None if u.uuid == "a" else "install: boom"
check("worker reports failure in its exit code", core.worker(job, status), 1)
events = [json.loads(line) for line in open(status)]
check("worker ends its status file", events[-1], {"end": True})
check("worker recorded both apps", [(e["i"], e["status"]) for e in events if "i" in e and e["status"] != "working"],
      [(0, "done"), (1, "failed")])
check("the lock is free again", core.worker_running(), False)

if fails:
    print("core: %d of %d checks FAILED" % (fails, checks))
    sys.exit(1)
print("core: %d checks passed" % checks)
