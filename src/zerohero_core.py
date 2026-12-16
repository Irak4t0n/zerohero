#!/usr/bin/env python3
"""0Hero core: update every installed CardputerZero store app.

Reads the Store's installed list live (newly installed apps are included
automatically), compares it with the official registry, and runs each
upgrade through the Store's own transaction flow:

  1. M5CardputerZero-AppStore --prepare-package upgrade <uuid>
     (downloads and verifies the .deb, records a pending transaction)
  2. dpkg -i on the verified .deb (apt-get -f install only if a new
     dependency is needed; dpkg avoids loading the apt index, which matters
     on a 352 MB device)
  3. M5CardputerZero-AppStore --finalize-package upgrade <uuid> <tx>
     (checks the real dpkg state and updates the Store's records)

Nothing here trusts a file name. Installed versions come from dpkg, the list
of apps comes from the catalog the Store itself is using (whichever server it
is set to), versions are compared the way dpkg compares them, and a downloaded
package is checked by the name and version written inside it.

The install work runs in a systemd unit of its own: some packages restart the
launcher from their install script, and an updater running underneath the
launcher would be killed half way through.

On an account where sudo asks for a password, `zerohero --apply` asks for it in
the terminal and hands it to the worker through a named pipe; it is never put
on a command line, in a file or in the environment. sudo remembers a checked
password for the one process that asked (the worker) and is told to forget it
when the work ends.

CLI:
  zerohero            list available updates
  zerohero --apply    install all available updates
"""
import fcntl
import getpass
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request

VERSION = "1.0.3"
REGISTRY = "https://cardputerzero.github.io/generated/registry.json"
STORE_BIN = "/usr/share/APPLaunch/bin/M5CardputerZero-AppStore"
STATE = os.environ.get("M5APPSTORE_STATE_DIR",
                       os.path.expanduser("~/.local/share/cardputerzero-appstore"))
PENDING = os.path.join(STATE, "pending-package.json")
STORE_CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                           "cardputerzero-appstore")
WORK = os.environ.get("ZEROHERO_STATE_DIR") or os.path.expanduser("~/.config/zerohero")
WORKER_LOCK = os.path.join(WORK, "worker.lock")
SELF_PACKAGE = "zerohero"

NEEDS_SUDO = ("sudo asks for a password on this account. Run 'zerohero --apply' in a terminal to "
              "type it, or update from Ground0's home screen. More: github.com/Irak4t0n/zerohero#sudo")

ENV = ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive"]

# Every file and program read here speaks UTF-8, whatever language the system is
# set to. Python would otherwise go by the system's encoding, and on one set to
# EUC-JP, Big5, GB2312, EUC-KR or GB18030 the Store's catalog could not be read.
TEXT = {"encoding": "utf-8", "errors": "replace"}


class Update:
    def __init__(self, uuid, title, package, have, new):
        self.uuid, self.title, self.package, self.have, self.new = uuid, title, package, have, new
        self.status = "waiting"   # waiting | working | done | failed
        self.error = ""


def vtuple(v):
    """A version as numbers. Only the fallback for when dpkg cannot be asked."""
    parts = []
    for piece in re.split(r"[.\-+~_:]", str(v)):
        digits = re.search(r"\d+", piece)
        parts.append(int(digits.group()) if digits else 0)
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def newer(new, have):
    """True when version `new` is later than `have`, by dpkg's own rules."""
    new, have = str(new).strip(), str(have).strip()
    if not new or new == have:
        return False
    if not have:
        return True
    try:
        r = subprocess.run(["dpkg", "--compare-versions", new, "gt", have],
                           capture_output=True, timeout=20)
        if r.returncode in (0, 1) and not r.stderr.strip():
            return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    return vtuple(new) > vtuple(have)


def dpkg_versions(packages):
    """{package: installed version} for the packages dpkg has fully installed."""
    packages = sorted({p for p in packages if p})
    if not packages:
        return {}
    try:
        r = subprocess.run(["dpkg-query", "-W", "-f=${Package}\\t${Version}\\t${db:Status-Abbrev}\\n"] + packages,
                           capture_output=True, **TEXT, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for line in r.stdout.splitlines():
        name, _, rest = line.partition("\t")
        version, _, state = rest.partition("\t")
        if name and version and state.startswith("ii"):
            found[name] = version
    return found


def installed_apps():
    """{store id: (package, installed version)} for every app the Store installed.

    The Store's record names the package; the version is whatever dpkg says is
    installed now. The version in the recorded file name is only used when dpkg
    does not know the package.
    """
    with open(os.path.join(STATE, "installed.json"), **TEXT) as f:
        inst = json.load(f)
    named = {}
    for uuid, meta in inst.items():
        if not isinstance(meta, dict):
            continue
        base = re.sub(r"^[0-9a-f]{12,}-", "", os.path.basename(meta.get("deb_path", "") or ""))
        m = re.match(r"(.+)_([^_]+)_[^_]+\.deb$", base)
        package = meta.get("package") or (m.group(1) if m else "")
        if package:
            named[uuid] = (package, m.group(2) if m else "")
    real = dpkg_versions(p for p, _ in named.values())
    return {uuid: (package, real.get(package) or guess) for uuid, (package, guess) in named.items()
            if real.get(package) or guess}


def _fetch_registry():
    """Download the registry. curl copes better than urllib with slow Wi-Fi
    on this device, so use it when present and fall back to urllib."""
    last = None
    for attempt in range(3):
        try:
            if os.path.exists("/usr/bin/curl"):
                r = subprocess.run(["curl", "-fsSL", "--retry", "2", "--connect-timeout", "20",
                                    "-m", "180", "-A", "zerohero/" + VERSION, REGISTRY],
                                   capture_output=True, timeout=200)
                if r.returncode == 0:
                    return json.loads(r.stdout)
                last = RuntimeError("curl exit %d" % r.returncode)
            else:
                req = urllib.request.Request(REGISTRY, headers={"User-Agent": "zerohero/" + VERSION})
                with urllib.request.urlopen(req, timeout=180) as resp:
                    return json.load(resp)
        except Exception as e:  # network hiccup: try again
            last = e
    raise last or RuntimeError("registry download failed")


def sync_catalog():
    """Ask the Store to refresh its catalog. True when it says it did."""
    try:
        r = subprocess.run([STORE_BIN, "--sync"], capture_output=True, **TEXT, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.startswith("SYNC\t1") for line in r.stdout.splitlines())


def store_catalog():
    """The catalog the Store is using right now, or None.

    The Store can be set to different servers (Auto, Default, CN) and keeps one
    cached catalog per server. The one it has just refreshed is the one it will
    look apps up in, so that is the one to read: ids always match.
    """
    files = glob.glob(os.path.join(STORE_CACHE, "registry-*.json"))
    for path in sorted(files, key=os.path.getmtime, reverse=True):
        try:
            with open(path, **TEXT) as f:
                reg = json.load(f)
        except (OSError, ValueError):
            continue
        apps = catalog_apps(reg)
        if apps:
            return apps
    return None


def catalog_apps(reg):
    """The app list out of a catalog file, in any of the shapes it comes in: the
    Store's cache ({"full": {"apps": [...]}, "index": {...}}), the public registry
    ({"apps": [...]}), or a bare list."""
    candidates = [reg]
    if isinstance(reg, dict):
        candidates = [reg.get("full"), reg.get("index"), reg]
    for part in candidates:
        apps = part.get("apps") if isinstance(part, dict) else part
        if isinstance(apps, list):
            apps = [a for a in apps if isinstance(a, dict)]
            if apps:
                return apps
    return []


CATALOG_FRESH = 600     # seconds: a catalog this recent is not downloaded again


def catalog_age():
    """Seconds since the Store last refreshed a catalog, or None when it has none."""
    files = glob.glob(os.path.join(STORE_CACHE, "registry-*.json"))
    try:
        return time.time() - max(os.path.getmtime(f) for f in files) if files else None
    except OSError:
        return None


def registry_apps(refresh=True):
    # The refresh can take half a minute on slow Wi-Fi, so it is skipped when the
    # Store has only just done one. Nothing depends on it for safety: a package
    # that is not newer than the installed one is refused when it is prepared.
    age = catalog_age()
    if refresh and (age is None or age > CATALOG_FRESH):
        sync_catalog()
    apps = store_catalog()
    if apps is not None:
        return apps
    return catalog_apps(_fetch_registry())   # no Store cache at all: read the public registry


def store_busy():
    """True if the Store has an unfinished transaction it still needs to reconcile."""
    return os.path.exists(PENDING)


def can_sudo():
    """True when sudo runs a command for this process without asking for a password."""
    try:
        return subprocess.run(["sudo", "-n", "true"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def authenticate(password):
    """Have sudo check `password`. "" when it now runs commands for this process without
    asking; else "wrong", "refused" (this account may not use sudo) or "again" (sudo
    is set to ask every single time).

    With no terminal, sudo remembers a checked password for the process that started
    it, for a few minutes. The installs are started by this same process, so their
    "sudo -n" is covered, and no other program's is."""
    if can_sudo():
        return ""
    try:
        check = subprocess.run(["sudo", "-S", "-p", "", "-v"], input=password + "\n", capture_output=True,
                               timeout=60, env=dict(os.environ, LC_ALL="C"), **TEXT)
    except (OSError, subprocess.SubprocessError):
        return "refused"
    if check.returncode != 0:
        said = (check.stderr or "").lower()
        refused = "may not run sudo" in said or "not in the sudoers" in said or "not allowed" in said
        return "refused" if refused else "wrong"
    return "" if can_sudo() else "again"


AUTH_PROBLEM = {"wrong": "Wrong password", "refused": "This account may not use sudo",
                "again": "sudo here asks for the password every time; updates cannot run that way",
                "none": "The password did not reach the updater"}


def forget_sudo():
    """Drop what sudo remembers for this process."""
    try:
        subprocess.run(["sudo", "-k"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def keep_sudo(stop, every=120):
    """Until `stop` is set, keep sudo's memory of the password from running out during
    one long install (each use counts as fresh for a few more minutes)."""
    while not stop.wait(every):
        try:
            subprocess.run(["sudo", "-n", "-v"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass


SECRET_WAIT = 30          # seconds the two ends of a hand-over wait for each other


def secret_folder():
    """Where the pipe for a password is made: the user's own runtime folder."""
    return (os.environ.get("XDG_RUNTIME_DIR") or WORK).rstrip("/")


def send_secret(path, secret):
    """Write `secret` into the named pipe at `path` once the other end is reading."""
    end = time.time() + SECRET_WAIT
    while time.time() < end:
        try:
            pipe = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:             # nobody is reading yet
            time.sleep(0.05)
            continue
        try:
            os.write(pipe, (secret + "\n").encode("utf-8"))
        except OSError:
            return False
        finally:
            os.close(pipe)
        return True
    return False


def receive_secret():
    """The password handed to this worker, when one is on its way; else None.

    It comes through a named pipe that only this user can open. A pipe keeps
    nothing, so the password is never stored anywhere."""
    path = os.environ.pop("ZEROHERO_AUTH", "")
    if not path or os.path.dirname(path) != secret_folder():
        return None
    try:
        found = os.lstat(path)
        if not stat.S_ISFIFO(found.st_mode) or found.st_uid != os.getuid():
            return None
        pipe = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    data = b""
    end = time.time() + SECRET_WAIT
    try:
        while time.time() < end and len(data) < 1024:
            try:
                chunk = os.read(pipe, 1024)
            except BlockingIOError:
                chunk = None
            if chunk:
                data += chunk
                if data.endswith(b"\n"):
                    break
            elif chunk == b"" and data:
                break
            else:
                time.sleep(0.05)
    finally:
        os.close(pipe)
        try:
            os.unlink(path)
        except OSError:
            pass
    return data.decode("utf-8", "replace").rstrip("\n") if data else None


def find_updates(refresh=True):
    inst = installed_apps()
    apps = registry_apps(refresh)
    by_uuid = {a["uuid"]: a for a in apps if a.get("uuid")}
    by_pkg = {(a.get("download") or {}).get("package"): a for a in apps}
    ups = []
    for uuid, (pkg, have) in inst.items():
        a = by_uuid.get(uuid) or by_pkg.get(pkg)
        if a and a.get("uuid") and a.get("version") and newer(a["version"], have):
            ups.append(Update(a["uuid"], a.get("title") or pkg, pkg, have, a["version"]))
    # update 0Hero itself last so a self-update never cuts the run short
    ups.sort(key=lambda u: (u.package == SELF_PACKAGE, u.title.lower()))
    return ups


def _last_line(text):
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    return lines[-1][:120] if lines else ""


def repair_pending():
    """Let the Store reconcile a leftover transaction against real dpkg state."""
    try:
        with open(PENDING, **TEXT) as f:
            app_id = json.load(f).get("app_id", "")
    except (OSError, ValueError):
        app_id = ""
    subprocess.run([STORE_BIN, "--repair-package-transaction", app_id],
                   capture_output=True, **TEXT, timeout=600)
    return not store_busy()


def helper_argv(job):
    """Build the Store's root helper command from a PACKAGE_JOB line.

    PACKAGE_JOB <action> <deb> <force_overwrite> <desktop> <transaction>
                <pending_path> <reinstall> <exec>...
    """
    action, deb, force, desktop, tx, pending, reinstall = (job + [""] * 7)[:7]
    argv = [STORE_BIN, "--package-helper", action, "--package-value", deb]
    if reinstall not in ("", "0"):
        argv.append("--package-reinstall")
    if force not in ("", "0"):
        argv.append("--package-force-overwrite")
    if desktop:
        argv += ["--package-desktop", desktop]
    argv += ["--package-transaction", tx, "--package-pending-path", pending]
    for e in job[7:]:
        if e:
            argv += ["--package-exec", e]
    return ENV + argv


def deb_fields(path):
    """(package, version) as written inside a .deb, or ("", "")."""
    try:
        r = subprocess.run(["dpkg-deb", "-f", path, "Package", "Version"],
                           capture_output=True, **TEXT, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return "", ""
    got = {}
    for line in r.stdout.splitlines():
        key, _, value = line.partition(":")
        got[key.strip().lower()] = value.strip()
    return got.get("package", ""), got.get("version", "")


def explain(reason):
    """A Store or dpkg message, with what to do about it when that is known."""
    low = reason.lower()
    if "app not found" in low:
        return ("Not on the Store's current server. In the Store's settings "
                "pick Default, sync, then retry.")
    if "catalog is still loading" in low or "registry offline" in low:
        return "The Store could not load its catalog. Check Wi-Fi, open the Store once, retry."
    if "a password is required" in low or "sudo:" in low:
        return NEEDS_SUDO
    return reason


def upgrade_one(u, note=lambda msg: None):
    """Upgrade one app through the Store's own transaction. None on success, else an error."""
    r = subprocess.run([STORE_BIN, "--prepare-package", "upgrade", u.uuid],
                       capture_output=True, **TEXT, timeout=900)
    job = None
    for line in r.stdout.splitlines():
        if line.startswith("PACKAGE_JOB\t"):
            job = line.split("\t")[1:]
    if r.returncode != 0 or not job:
        return explain("prepare: " + (_last_line(r.stdout + r.stderr) or "failed"))
    tx = job[4] if len(job) > 4 else ""
    # Check the package the Store handed over by what is written inside it, not by
    # its file name: it must be this app, and newer than what is installed. (The
    # Store's helper verifies the download's checksum itself, next.)
    deb = job[1] if len(job) > 1 else ""
    package, version = deb_fields(deb)
    have = dpkg_versions([u.package]).get(u.package, u.have)
    if package and package != u.package:
        repair_pending()
        return "The Store offered a different package (%s); nothing was changed" % package
    if version and not newer(version, have):
        repair_pending()
        return ("The Store offered version %s, which is not newer than the installed %s; "
                "try again shortly" % (version, have))
    # The helper runs as root: verifies the .deb, resolves dependencies,
    # installs it and records completion in the pending transaction.
    proc = subprocess.Popen(helper_argv(job), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            **TEXT)
    tail = ""
    for line in proc.stdout:
        if line.startswith("PROGRESS\t"):
            parts = line.rstrip("\n").split("\t")
            if len(parts) > 5 and parts[5]:
                note(parts[5])
        elif line.strip():
            tail = line.strip()
    rc = proc.wait(timeout=1800)
    fin = subprocess.run([STORE_BIN, "--finalize-package", "upgrade", u.uuid, tx],
                         capture_output=True, **TEXT, timeout=300)
    if fin.returncode == 0:
        return None
    if store_busy():
        repair_pending()
    if rc != 0:
        return explain("install: " + (tail[:100] or "failed"))
    return explain("finalize: " + (_last_line(fin.stdout + fin.stderr) or "failed"))


def run_updates(ups, on_change=lambda u: None):
    """Upgrade each item in order, reporting status changes. Returns failures."""
    failed = []
    for u in ups:
        u.status, u.error = "working", ""
        on_change(u)
        try:
            u.error = upgrade_one(u, note=lambda m, u=u: (setattr(u, "error", m), on_change(u))) or ""
        except subprocess.TimeoutExpired:
            u.error = "timed out"
        except Exception as e:  # keep going; one bad package must not stop the rest
            u.error = str(e)[:160]
        u.status = "failed" if u.error else "done"
        on_change(u)
        if u.error:
            failed.append(u)
    return failed


# ---- an install that was cut short --------------------------------------------

APT_CHANGES = {"install", "reinstall", "upgrade", "full-upgrade", "dist-upgrade", "remove", "purge",
               "autoremove", "auto-remove", "autopurge", "build-dep", "satisfy", "source", "dselect-upgrade"}
APT_PRETENDS = {"-s", "--simulate", "--just-print", "--dry-run", "--recon", "--no-act"}


def apt_changes(arguments):
    """True when this apt command line installs or removes something. A simulation
    (`apt-get -s upgrade`, which an update checker may run for minutes after every
    start and after every install) and a listing change nothing and hold no lock."""
    words = arguments[1:]
    if APT_PRETENDS.intersection(words) or any(re.fullmatch(r"-[A-Za-z]*s[A-Za-z]*", w) for w in words):
        return False
    return bool(APT_CHANGES.intersection(w for w in words if not w.startswith("-")))


def command_line(pid):
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as source:
            return [part.decode("utf-8", "replace") for part in source.read().split(b"\0") if part]
    except OSError:
        return []           # it has ended


def package_work_running():
    """True while dpkg or apt is installing: somebody else's install is not ours to finish.

    Up to 1.0.2 any process called apt-get counted. On a Cardputer Zero with an update
    checker installed, its simulated upgrade ran for a quarter of an hour after a start;
    for all that time an install that had been cut short was not finished, and every
    update ended with "The Store has an unfinished transaction"."""
    for name in ("dpkg", "apt", "apt-get"):
        try:
            found = subprocess.run(["pgrep", "-x", name], capture_output=True, **TEXT, timeout=10).stdout.split()
        except (OSError, subprocess.SubprocessError):
            continue
        for pid in found:
            if name == "dpkg":
                return True
            arguments = command_line(pid)
            if arguments and apt_changes(arguments):
                return True
    return False


def cut_short(listing=None):
    """Packages dpkg left unpacked or half configured (an install that was interrupted)."""
    if listing is None:
        try:
            listing = subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}\\t${Package}\\n"],
                                     capture_output=True, **TEXT, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            return []
    names = []
    for line in listing.splitlines():
        state, _, name = line.partition("\t")
        if len(state) >= 2 and state[1] in ("U", "F") and name.strip():
            names.append(name.strip())
    return names


def heal():
    """Finish a package an interrupted install left half set up, then let the Store
    reconcile its record. True when nothing is left unfinished."""
    if worker_running() or package_work_running():
        return not store_busy()
    names = cut_short()
    if names and can_sudo():
        try:
            subprocess.run(ENV + ["dpkg", "--configure"] + names, capture_output=True, timeout=900)
        except (OSError, subprocess.SubprocessError):
            pass
    if store_busy():
        repair_pending()
    return not store_busy()


# ---- the worker: installs, in a unit of its own --------------------------------

def worker_running():
    """True while a 0Hero worker holds its lock."""
    try:
        with open(WORKER_LOCK, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def start_worker(ups, password=None):
    """Start the installs for `ups` and return the path of the status file to follow.

    The worker is handed to systemd so that it does not die with the launcher (or
    the terminal) it was started from. Without systemd it runs as a plain
    detached process. `password` (for an account where sudo asks) goes to it
    through a named pipe.
    """
    os.makedirs(WORK, exist_ok=True)
    stamp = "%d-%d" % (time.time(), os.getpid())
    job, status = os.path.join(WORK, "job-%s.json" % stamp), os.path.join(WORK, "status-%s.jsonl" % stamp)
    for old in glob.glob(os.path.join(WORK, "job-*.json")) + glob.glob(os.path.join(WORK, "status-*.jsonl")):
        try:
            os.remove(old)
        except OSError:
            pass
    with open(job, "w", **TEXT) as f:
        json.dump([[u.uuid, u.title, u.package, u.have, u.new] for u in ups], f)
    open(status, "w").close()
    command = [sys.executable or "python3", os.path.abspath(__file__), "--worker", job, status]
    pipe, environment = None, dict(os.environ)
    if password is not None:
        pipe = os.path.join(secret_folder(), "zerohero-auth-%s" % stamp)
        try:
            if os.path.lexists(pipe):
                os.unlink(pipe)
            os.mkfifo(pipe, 0o600)
            environment["ZEROHERO_AUTH"] = pipe
        except OSError:
            pipe = None             # the worker then reports that it got no password
    try:
        started = False
        runner = shutil.which("systemd-run")
        if runner and os.environ.get("XDG_RUNTIME_DIR"):
            extra = ["--setenv=%s=%s" % (k, environment[k]) for k in
                     ("M5APPSTORE_STATE_DIR", "ZEROHERO_STATE_DIR", "XDG_CACHE_HOME", "ZEROHERO_AUTH")
                     if environment.get(k)]
            try:
                started = subprocess.run([runner, "--user", "--quiet", "--collect"] + extra + command,
                                         capture_output=True, timeout=20).returncode == 0
            except (OSError, subprocess.SubprocessError):
                pass
        if not started:
            subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        if pipe:
            send_secret(pipe, password)
    finally:
        if pipe:
            try:
                os.unlink(pipe)
            except OSError:
                pass
    return status


def worker(job, status):
    """Run the installs listed in `job`, writing one JSON line per change to `status`."""
    os.makedirs(WORK, exist_ok=True)
    lock = open(WORKER_LOCK, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        with open(status, "a", **TEXT) as out:
            out.write(json.dumps({"end": True, "error": "Another 0Hero update is still running"}) + "\n")
        return 5
    with open(job, **TEXT) as f:
        ups = [Update(*row[:5]) for row in json.load(f)]

    def tell(u):
        with open(status, "a", **TEXT) as out:
            out.write(json.dumps({"i": ups.index(u), "status": u.status, "error": u.error}) + "\n")

    expected = "ZEROHERO_AUTH" in os.environ
    password = receive_secret()
    stop = threading.Event()
    end = {"end": True}
    try:
        if expected:
            problem = authenticate(password) if password is not None else "none"
            if problem:
                end["error"] = AUTH_PROBLEM[problem]
                return 4
            threading.Thread(target=keep_sudo, args=(stop,), daemon=True).start()
        failed = run_updates(ups, tell)
    finally:
        stop.set()
        if expected:
            forget_sudo()
        with open(status, "a", **TEXT) as out:
            out.write(json.dumps(end) + "\n")
    return 1 if failed else 0


def follow(status, ups, on_change=lambda u: None, quiet_limit=2400):
    """Mirror the worker's progress onto `ups` until it finishes. Returns failures."""
    seen, quiet, finished = 0, 0.0, False
    while not finished:
        try:
            with open(status, **TEXT) as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        for line in lines[seen:]:
            try:
                event = json.loads(line)
            except ValueError:
                break               # a line still being written; read it next time round
            seen += 1
            quiet = 0.0
            if event.get("end"):
                finished = True
                if event.get("error"):
                    for u in ups:
                        if u.status in ("waiting", "working"):
                            u.status, u.error = "failed", event["error"]
                            on_change(u)
                break
            i = event.get("i", -1)
            if 0 <= i < len(ups):
                ups[i].status, ups[i].error = event.get("status", "working"), event.get("error", "")
                on_change(ups[i])
        if finished:
            break
        time.sleep(0.4)
        quiet += 0.4
        if quiet > 15 and not worker_running():      # the worker is gone and said nothing more
            break
        if quiet > quiet_limit:
            break
    for u in ups:
        if u.status in ("waiting", "working"):
            u.status, u.error = "failed", "The update stopped before it finished"
            on_change(u)
    return [u for u in ups if u.status == "failed"]


def apply_updates(ups, on_change=lambda u: None, password=None):
    """Install `ups` in the background worker and report progress here."""
    return follow(start_worker(ups, password), ups, on_change)


def ask_password(tries=3):
    """The user's password, typed at the terminal and checked by sudo; None if there
    is no terminal, it was wrong each time, or this account may not use sudo."""
    if not sys.stdin.isatty():
        return None
    for _ in range(tries):
        try:
            password = getpass.getpass("sudo password for %s: " % getpass.getuser())
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        problem = authenticate(password)
        forget_sudo()               # the worker does its own check; nothing is kept here
        if not problem:
            return password
        print(AUTH_PROBLEM[problem] + ("." if problem != "wrong" else ". Try again."))
        if problem != "wrong":
            return None
    return None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--version" in argv:
        print("0Hero " + VERSION)
        return 0
    if "--worker" in argv:
        i = argv.index("--worker")
        return worker(argv[i + 1], argv[i + 2])
    if worker_running():
        print("0Hero is still finishing an update in the background. Try again in a minute.")
        return 5
    if not heal():
        print("The Store has an unfinished transaction it could not reconcile.")
        print("Open the Store once, then run 0Hero again.")
        return 3
    try:
        ups = find_updates()
    except Exception as e:
        print("Could not check for updates: %s" % e)
        return 2
    if not ups:
        print("Everything is up to date.")
        return 0
    print("%d update(s) available:" % len(ups))
    for u in ups:
        print("  %-28s %s -> %s" % (u.title, u.have, u.new))
    if "--apply" not in argv:
        print("\nRun 'zerohero --apply' to install them.")
        return 0
    password = None
    if not can_sudo():
        print()
        password = ask_password()
        if password is None:
            print(NEEDS_SUDO)
            return 4

    shown = {}

    def show(u):
        key = (u.status, u.error)
        if shown.get(u.uuid) == key:
            return
        first = u.uuid not in shown
        shown[u.uuid] = key
        if first:
            print("\n%s %s -> %s" % (u.title, u.have, u.new), flush=True)
        if u.status == "working" and u.error:
            print("  " + u.error, flush=True)
        elif u.status == "done":
            print("  updated", flush=True)
        elif u.status == "failed":
            print("  FAILED: " + u.error, flush=True)

    failed = apply_updates(ups, show, password)
    print("\nDone: %d updated, %d failed%s" % (
        len(ups) - len(failed), len(failed),
        (": " + ", ".join(u.title for u in failed)) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
