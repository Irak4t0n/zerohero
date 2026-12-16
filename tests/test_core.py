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

# --- an update check is not an install ------------------------------------------
# An update checker's `apt-get -s upgrade` ran for a quarter of an hour after a start
# on a Cardputer Zero. It was taken for an install, so a package that had been cut
# short was not finished and every update was refused.
check("a simulated upgrade changes nothing", core.apt_changes(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"]), False)
check("nor one spelled out, or folded into other switches",
      [core.apt_changes(["apt-get"] + a) for a in (["--simulate", "dist-upgrade"], ["-qsy", "install", "x"], ["--dry-run", "remove", "x"])],
      [False, False, False])
check("a listing and a refresh of the lists install nothing",
      [core.apt_changes(a) for a in (["apt", "list", "--upgradable"], ["apt-get", "update"], ["apt-get"])], [False, False, False])
check("an install, an upgrade and a removal do",
      [core.apt_changes(a) for a in (["apt-get", "-y", "install", "/tmp/x.deb"], ["apt", "full-upgrade"], ["apt-get", "-y", "purge", "x"])],
      [True, True, True])
import subprocess  # noqa: E402
stand_ins = os.path.join(work, "stand-ins")
os.makedirs(stand_ins)
with open(os.path.join(stand_ins, "apt-get"), "w") as out:
    out.write("#!/bin/sh\nsleep 60\n")
os.chmod(os.path.join(stand_ins, "apt-get"), 0o755)


def running_apt(*arguments):
    process = subprocess.Popen([os.path.join(stand_ins, "apt-get")] + list(arguments), stderr=subprocess.DEVNULL)
    for _ in range(100):
        if subprocess.run(["pgrep", "-x", "apt-get"], capture_output=True).returncode == 0:
            break
        time.sleep(0.05)
    return process


def stop(process):
    subprocess.run(["pkill", "-P", str(process.pid)], capture_output=True)
    process.kill()
    process.wait()


check("with no apt or dpkg about, no package work is seen", core.package_work_running(), False)
simulation = running_apt("-s", "-o", "Debug::NoLocking=1", "upgrade")
check("a running update check is not package work", core.package_work_running(), False)
# With the checker running and a package cut short, the repair goes ahead.
asked = []
real_names, real_sudo, real_worker = core.cut_short, core.can_sudo, core.worker_running
core.cut_short = lambda listing=None: ["flintpkg"]
core.can_sudo = lambda: True
core.worker_running = lambda: False
real_run_again = core.subprocess.run
core.subprocess.run = lambda argv, **kw: (asked.append(argv) if "--configure" in argv else None) or real_run_again(
    ["true"] if "--configure" in argv else argv, **kw)
core.heal()
check("the repair runs while the checker runs", [a[-2:] for a in asked], [["--configure", "flintpkg"]])
core.subprocess.run = real_run_again
stop(simulation)
installing = running_apt("-y", "install", "/tmp/other.deb")
check("a real install by somebody else is package work", core.package_work_running(), True)
del asked[:]
core.subprocess.run = lambda argv, **kw: (asked.append(argv) if "--configure" in argv else None) or real_run_again(
    ["true"] if "--configure" in argv else argv, **kw)
core.heal()
check("and the repair keeps out of its way", asked, [])
core.subprocess.run = real_run_again
stop(installing)
core.cut_short, core.can_sudo, core.worker_running = real_names, real_sudo, real_worker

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

# --- an account where sudo asks for a password ---------------------------------
# A stand-in sudo that behaves as the real one does with no terminal: it checks a
# password given on standard input, then remembers it for the process that started
# it (and for no other) until told to forget.
import subprocess  # noqa: E402
fake_bin, sudo_state, runtime = (os.path.join(work, d) for d in ("fake-bin", "sudo-state", "runtime"))
for d in (fake_bin, sudo_state, runtime):
    os.makedirs(d)
with open(os.path.join(fake_bin, "sudo"), "w") as out:
    out.write("""#!%s
import os, sys
state = os.environ["FAKE_SUDO_DIR"]
ticket = os.path.join(state, "ticket-%%d" %% os.getppid())
args = sys.argv[1:]
with open(os.path.join(state, "calls"), "a") as calls:
    calls.write(" ".join(args) + "\\n")
mode = open(os.path.join(state, "mode")).read().strip()
if args[:1] == ["-k"]:
    if os.path.exists(ticket): os.unlink(ticket)
    sys.exit(0)
if "-S" in args and "-v" in args:
    if mode == "refused":
        sys.exit("Sorry, user tester may not run sudo on this host.")
    if sys.stdin.readline().rstrip("\\n") != open(os.path.join(state, "password")).read():
        sys.exit("sudo: 1 incorrect password attempt")
    if mode != "every time": open(ticket, "w").close()
    sys.exit(0)
if args[:1] == ["-n"]:
    if not os.path.exists(ticket):
        sys.exit("sudo: a password is required")
    if args[1:] in (["-v"], ["true"]): sys.exit(0)
    os.execvp(args[1], args[1:])
sys.exit(2)
""" % sys.executable)
os.chmod(os.path.join(fake_bin, "sudo"), 0o755)


def sudo_is(mode, password="s3cret pass"):
    for name, value in (("mode", mode), ("password", password)):
        with open(os.path.join(sudo_state, name), "w") as out:
            out.write(value)
    for name in os.listdir(sudo_state):
        if name.startswith("ticket-") or name == "calls":
            os.remove(os.path.join(sudo_state, name))


def sudo_calls():
    try:
        return open(os.path.join(sudo_state, "calls")).read().splitlines()
    except OSError:
        return []


real_path = os.environ["PATH"]
os.environ.update(PATH=fake_bin + os.pathsep + real_path, FAKE_SUDO_DIR=sudo_state, XDG_RUNTIME_DIR=runtime)
sudo_is("password")
check("sudo asks: it will not run a command as it is", core.can_sudo(), False)
check("a wrong password is said to be wrong", (core.authenticate("nope"), core.can_sudo()), ("wrong", False))
check("the right one is taken, and sudo then runs commands for this process", (core.authenticate("s3cret pass"), core.can_sudo()), ("", True))
check("where sudo is not asking, a password is not checked again", (core.authenticate("anything"), len([c for c in sudo_calls() if "-S" in c])), ("", 2))
core.forget_sudo()
check("and it is forgotten when told to", core.can_sudo(), False)
sudo_is("refused")
check("an account that may not use sudo at all", core.authenticate("s3cret pass"), "refused")
sudo_is("every time")
check("a sudo set to ask every single time", core.authenticate("s3cret pass"), "again")

# The password reaches the worker through a named pipe, and nothing else.
pipe = os.path.join(runtime, "zerohero-auth-test")
os.mkfifo(pipe, 0o600)
os.environ["ZEROHERO_AUTH"] = pipe
sender = threading.Thread(target=core.send_secret, args=(pipe, "p\u00e4ss w\u00f6rd"))
sender.start()
check("a password handed over arrives whole", core.receive_secret(), "p\u00e4ss w\u00f6rd")
sender.join()
check("and the pipe is gone afterwards", (os.path.exists(pipe), "ZEROHERO_AUTH" in os.environ), (False, False))
plain = os.path.join(runtime, "zerohero-auth-file")
with open(plain, "w") as out:
    out.write("from a file\n")
os.environ["ZEROHERO_AUTH"] = plain
check("only a pipe is read, never a file somebody left there", core.receive_secret(), None)
os.remove(plain)
elsewhere = os.path.join(work, "zerohero-auth-elsewhere")
os.mkfifo(elsewhere, 0o600)
os.environ["ZEROHERO_AUTH"] = elsewhere
check("and only in the user's runtime folder", core.receive_secret(), None)
os.remove(elsewhere)


def run_worker(password):
    """The worker as started for an account that asks; its exit code and last status line."""
    pipe = os.path.join(runtime, "zerohero-auth-worker")
    os.mkfifo(pipe, 0o600)
    os.environ["ZEROHERO_AUTH"] = pipe
    open(status, "w").close()
    sender = threading.Thread(target=core.send_secret, args=(pipe, password))
    sender.start()
    code = core.worker(job, status)
    sender.join()
    return code, [json.loads(line) for line in open(status)][-1], core.can_sudo(), os.listdir(runtime)


ran = []
core.upgrade_one = lambda u, note=lambda m: None: ran.append((u.uuid, core.can_sudo())) and None
sudo_is("password")
check("the worker with a wrong password installs nothing and says why",
      (run_worker("nope"), ran), ((4, {"end": True, "error": "Wrong password"}, False, []), []))
check("with the right one it installs, with sudo answering, and forgets it afterwards",
      (run_worker("s3cret pass"), ran), ((0, {"end": True}, False, []), [("a", True), ("b", True)]))
check("the password was on no command line", [c for c in sudo_calls() if "s3cret" in c], [])
check("sudo was told to forget last", [c for c in sudo_calls() if c != "-n true"][-1], "-k")
core.SECRET_WAIT = 0.3
pipe = os.path.join(runtime, "zerohero-auth-none")
os.mkfifo(pipe, 0o600)
os.environ["ZEROHERO_AUTH"] = pipe
open(status, "w").close()
check("a password that never arrives is reported, not waited for for ever",
      (core.worker(job, status), [json.loads(line) for line in open(status)][-1]),
      (4, {"end": True, "error": "The password did not reach the updater"}))
core.SECRET_WAIT = 30
os.environ["PATH"] = real_path

# --- the system's language setting does not change what is read ----------------
with open(os.path.join(cache, "cardputerzero-appstore", "registry-utf8.json"), "w", encoding="utf-8") as out:
    json.dump({"full": {"apps": [{"uuid": "u-kana", "title": "\u304b\u306a Reader", "version": "1.0",
                                  "description": "\u6f22\u5b57\u3068\u304b\u306a caf\u00e9",
                                  "download": {"package": "kana"}}]}}, out, ensure_ascii=False)
os.utime(os.path.join(cache, "cardputerzero-appstore", "registry-utf8.json"))


def titles_under(charmap, language):
    """The catalog's titles as read on a system set to that encoding; None when this
    machine cannot make such a setting to test with."""
    locales = os.path.join(work, "locales")
    os.makedirs(locales, exist_ok=True)
    name = "%s.%s" % (language, charmap)
    try:
        subprocess.run(["localedef", "-i", language, "-f", charmap, os.path.join(locales, name)],
                       capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if not os.path.isdir(os.path.join(locales, name)):
        return None
    environment = dict(os.environ, LOCPATH=locales, LC_ALL=name, LANG=name, PYTHONIOENCODING="utf-8")
    environment.pop("PYTHONUTF8", None)
    code = ("import locale, sys; sys.path.insert(0, %r); import zerohero_core as c; "
            "print(locale.getpreferredencoding(False)); print(repr([a.get('title') for a in (c.store_catalog() or [])]))"
            % os.path.join(HERE, "..", "src"))
    run = subprocess.run([sys.executable, "-c", code], env=environment, capture_output=True, timeout=60)
    lines = run.stdout.decode("utf-8", "replace").splitlines()
    if len(lines) < 2 or lines[0].lower().replace("-", "") == "utf8":
        return None
    return lines[1]


tried = 0
for charmap, language in (("EUC-JP", "ja_JP"), ("BIG5", "zh_TW"), ("GB2312", "zh_CN"), ("EUC-KR", "ko_KR"),
                          ("GB18030", "zh_CN")):
    got = titles_under(charmap, language)
    if got is None:
        continue
    tried += 1
    check("the Store's catalog is read on a system set to %s" % charmap, got, repr(["\u304b\u306a Reader"]))
if not tried:
    print("core: note: no other system encoding could be set up here, so that part was not tested")

if fails:
    print("core: %d of %d checks FAILED" % (fails, checks))
    sys.exit(1)
print("core: %d checks passed" % checks)
