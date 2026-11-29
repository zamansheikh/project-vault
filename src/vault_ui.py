#!/usr/bin/env python3
"""Project Vault UI: a local web page for browsing and managing _ProjectVault.

Started by `vault ui` (or the Project Vault app). It listens on 127.0.0.1 only.
Every request must carry the random token made at launch: it arrives in the
opening URL and is then kept in a same-site, HttpOnly cookie. The Host header
must name this server too, so other websites cannot read the vault. The server
stops by itself after 15 minutes without requests.

Backups and restores run the same `vault` script the background job uses.
"""

import difflib
import filecmp
import fnmatch
import http.cookies
import http.server
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime

HOME = os.path.expanduser("~")
ROOT = os.path.abspath(os.environ.get("VAULT_ROOT") or os.path.join(HOME, "Documents"))
VAULT = os.path.abspath(os.environ.get("VAULT_DIR") or os.path.join(ROOT, "_ProjectVault"))
CUR = os.path.join(VAULT, "current")
HIST = os.path.join(VAULT, "history")
STATE = os.path.join(VAULT, ".state")
EXTRAS = os.path.join(VAULT, "extras.txt")
SECRETS = os.path.abspath(os.environ.get("VAULT_SECRETS") or os.path.join(ROOT, "_Secrets"))
PAIRS = os.path.join(SECRETS, "pairs.txt")
HERE = os.path.dirname(os.path.realpath(__file__))
SCRIPT = os.path.join(HERE, "vault")
PAGE = os.path.join(HERE, "vault_ui.html")
UI_STATE = os.path.join(STATE, "ui.json")
AGENT_LABEL = "com.projectvault.sync"

IDLE_SECONDS = 15 * 60
MAX_PREVIEW = 256 * 1024
MAX_CANDIDATES = 400
MAX_CANDIDATE_BYTES = 20 * 1024 * 1024
MAX_FOLDER_FILES = 300
ROOT_GROUP = "(top level)"

# Same rules as bin/vault.
MATCH_NAMES = [
    ".env", ".env.*", "*.env", ".dev.vars", ".npmrc", "*.tfvars",
    "google-services.json", "GoogleService-Info.plist", "firebase_options.dart",
    "*firebase-adminsdk*.json", "serviceAccount*.json", "service-account*.json",
    ".runtimeconfig.json", "credentials*.json", "secrets*",
    "key.properties", "keystore.properties", "*.jks", "*.keystore",
    "*.p8", "*.p12", "*.pem", "*.mobileprovision",
]
SKIP_NAMES = ["*.example", "*.sample", "*.template", "*.dist", "local.properties"]
PRUNE_NAMES = {
    "node_modules", ".git", "build", "Pods", ".dart_tool", ".gradle", ".next", "dist",
    ".venv", "venv", "Library", "Temp", ".expo", "DerivedData", ".pub-cache", "ephemeral",
    ".symlinks", ".cxx", ".turbo", ".cache", ".wrangler", ".svelte-kit", "__pycache__",
    ".claude", ".worktrees", ".idea", ".vscode", ".fvm", ".firebase", "coverage",
}
# KEY=VALUE files: the page can show their keys while hiding the values.
KV_NAMES = [".env", ".env.*", "*.env", ".dev.vars", ".npmrc", "*.tfvars", "*.properties"]
NOISE = re.compile(
    r"(^|/)(\.DS_Store|xcuserdata|Generated\.xcconfig|GeneratedPluginRegistrant\.\w+|"
    r"flutter_export_environment\.sh|\.flutter-plugins(-dependencies)?|\.packages)(/|$)"
    r"|\.(log|iml|lock|tsbuildinfo|pyc|apk|aab|ipa|mp4|zip|o|d|swiftdeps|map)$"
)

TOKEN = secrets.token_urlsafe(32)
PORT = 0
COOKIE = "pv"
LAST_REQUEST = [time.time()]
SERVER = [None]


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------- paths ----------

def clean_rel(rel):
    """A path relative to the projects folder, with no way to climb out of it."""
    if not isinstance(rel, str) or "\x00" in rel:
        raise ApiError(400, "Bad path")
    rel = rel.strip().strip("/")
    if rel.startswith(ROOT + "/"):
        rel = rel[len(ROOT) + 1:]
    if not rel:
        return ""
    if any(p in ("", ".", "..") for p in rel.split("/")):
        raise ApiError(400, "Bad path")
    return rel


def inside(base, rel):
    full = os.path.normpath(os.path.join(base, rel)) if rel else base
    if full != base and not full.startswith(base + os.sep):
        raise ApiError(400, "Bad path")
    return full


def q_get(q, key, default=None):
    v = q.get(key)
    return v[0] if v else default


def fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def matches(name, patterns):
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def is_auto(name):
    return matches(name, MATCH_NAMES) and not matches(name, SKIP_NAMES)


def is_text(path):
    try:
        with open(path, "rb") as f:
            chunk = f.read(8192)
        if b"\0" in chunk:
            return False
        chunk.decode("utf-8")
        return True
    except (OSError, UnicodeDecodeError):
        return False


def git_top(d):
    try:
        r = subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    top = r.stdout.strip()
    return top if r.returncode == 0 and top else None


# ---------- vault data ----------

def guess_project(rel):
    d = os.path.dirname(rel)
    if not d:
        return ROOT_GROUP
    return "/".join(d.split("/")[:2])


def load_index():
    idx = {}
    p = os.path.join(STATE, "index.tsv")
    if os.path.exists(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 3:
                    idx[parts[0]] = (parts[1], parts[2])
    return idx


def vault_files():
    out = []
    for dp, _dns, fns in os.walk(CUR):
        for fn in fns:
            if fn != ".DS_Store":
                out.append(os.path.relpath(os.path.join(dp, fn), CUR))
    out.sort(key=str.lower)
    return out


def project_of(rel, idx):
    if rel in idx and idx[rel][0]:
        return idx[rel][0]
    return guess_project(rel)


def file_status(rel, idx):
    src = os.path.join(ROOT, rel)
    if not os.path.exists(src):
        return "missing"
    if rel in idx and idx[rel][1] == "no longer watched":
        return "unwatched"
    try:
        if not filecmp.cmp(src, os.path.join(CUR, rel), shallow=False):
            return "changed"
    except OSError:
        return "unknown"
    return "ok"


def versions(rel):
    """All versions of a file, oldest first, plus copies saved before restores."""
    d, base = os.path.split(rel)
    hd = os.path.join(HIST, d)
    pat = re.compile(r"^" + re.escape(base) + r"\.v(\d+)_(.+)$")
    found, pre = [], []
    try:
        names = os.listdir(hd)
    except OSError:
        names = []
    for n in names:
        m = pat.match(n)
        if m:
            found.append((int(m.group(1)), os.path.join(hd, n)))
        elif n.startswith(base + ".pre-restore_"):
            pre.append(os.path.join(hd, n))
    found.sort()
    cur_v = (found[-1][0] if found else 0) + 1
    out = []
    for v, path in found:
        st = os.stat(path)
        out.append({"v": v, "edited": fmt_time(st.st_mtime), "size": st.st_size, "current": False})
    curp = os.path.join(CUR, rel)
    if os.path.isfile(curp):
        st = os.stat(curp)
        out.append({"v": cur_v, "edited": fmt_time(st.st_mtime), "size": st.st_size, "current": True})
    pre.sort()
    return out, cur_v, pre


def version_file(rel, v):
    vs, cur_v, _ = versions(rel)
    if v is None or int(v) == cur_v:
        return os.path.join(CUR, rel), cur_v, True
    d, base = os.path.split(rel)
    hd = os.path.join(HIST, d)
    prefix = "%s.v%d_" % (base, int(v))
    for n in sorted(os.listdir(hd)) if os.path.isdir(hd) else []:
        if n.startswith(prefix):
            return os.path.join(hd, n), int(v), False
    raise ApiError(404, "No version v%s of %s" % (v, rel))


def last_sync():
    try:
        with open(os.path.join(STATE, "last-sync"), encoding="utf-8") as f:
            line = f.read().strip()
    except OSError:
        return None
    return {"at": line[:19], "summary": line[19:].strip()}


def agent_status():
    try:
        r = subprocess.run(["launchctl", "print", "gui/%d/%s" % (os.getuid(), AGENT_LABEL)],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {"loaded": False}
    if r.returncode != 0:
        return {"loaded": False}
    m = re.search(r"last exit code = (.+)", r.stdout)
    return {"loaded": True, "running": "state = running" in r.stdout,
            "lastExit": m.group(1).strip() if m else None}


def _last_copy(name):
    try:
        with open(os.path.join(STATE, name), encoding="utf-8") as f:
            line = f.read().strip()
        return {"at": line[:19], "name": (line[19:].split() or [""])[0]}
    except OSError:
        return None


def _usb_plugged(uuid):
    try:
        out = subprocess.run(["diskutil", "info", "-plist", uuid], capture_output=True, timeout=10).stdout
        import plistlib
        mp = plistlib.loads(out).get("MountPoint") if out else None
        return bool(mp and os.path.isdir(mp))
    except Exception:
        return False


def offsite_status():
    conf = os.path.join(VAULT, "offsite.conf")
    settings = {}
    if os.path.exists(conf):
        with open(conf, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    settings[k] = v
    dest = settings.get("DEST", "").strip()
    out = {"configured": bool(dest), "usb": {"configured": bool(settings.get("USB_UUID"))}}
    if dest:
        out.update({"where": "iCloud Drive" if "com~apple~CloudDocs" in dest else dest,
                    "last": _last_copy("last-offsite"),
                    "failing": os.path.exists(os.path.join(STATE, "attempt-cloud"))})
    if settings.get("USB_UUID"):
        out["usb"].update({"name": settings.get("USB_NAME") or "USB drive",
                           "plugged": _usb_plugged(settings["USB_UUID"]),
                           "last": _last_copy("last-usb"),
                           "failing": os.path.exists(os.path.join(STATE, "attempt-usb"))})
    return out


def extras_entries():
    out = []
    if os.path.exists(EXTRAS):
        with open(EXTRAS, encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                s = s.rstrip("/")
                if s.startswith(ROOT + "/"):
                    s = s[len(ROOT) + 1:]
                out.append(s)
    return out


def run_script(args, timeout=900):
    try:
        r = subprocess.run(["/bin/zsh", SCRIPT] + args, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "Timed out."}
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()}


def project_files(name, idx=None):
    idx = idx if idx is not None else load_index()
    return [rel for rel in vault_files() if project_of(rel, idx) == name]


def short_name(rel, project):
    if project != ROOT_GROUP and rel.startswith(project + "/"):
        return rel[len(project) + 1:]
    return rel


# ---------- GET handlers ----------

def api_summary(q):
    idx = load_index()
    filecmp.clear_cache()
    projects, files = {}, []
    totals = {"files": 0, "missing": 0, "changed": 0}
    for rel in vault_files():
        name = project_of(rel, idx)
        st = file_status(rel, idx)
        p = projects.setdefault(name, {"name": name, "files": 0, "missing": 0, "changed": 0, "unwatched": 0})
        p["files"] += 1
        totals["files"] += 1
        if st in ("missing", "changed", "unwatched"):
            p[st] += 1
        if st in ("missing", "changed"):
            totals[st] += 1
        files.append({"path": rel, "project": name, "status": st})
    return {
        "projects": sorted(projects.values(), key=lambda p: p["name"].lower()),
        "files": files, "totals": totals, "projectCount": len(projects),
        "lastSync": last_sync(), "agent": agent_status(), "offsite": offsite_status(),
        "vault": VAULT, "root": ROOT, "home": HOME,
    }


def api_project(q):
    name = q_get(q, "name", "")
    idx = load_index()
    filecmp.clear_cache()
    out = []
    roles = pair_roles()
    for rel in project_files(name, idx):
        _vs, cur_v, _ = versions(rel)
        st = os.stat(os.path.join(CUR, rel))
        out.append({"path": rel, "name": short_name(rel, name), "version": cur_v,
                    "edited": fmt_time(st.st_mtime), "size": st.st_size,
                    "status": file_status(rel, idx), "pair": roles.get(rel)})
    if not out:
        raise ApiError(404, "No project called %s in the vault" % name)
    real = name != ROOT_GROUP
    src = os.path.join(ROOT, name) if real else ROOT
    return {"name": name, "files": out, "restorable": True, "source": src,
            "sourceExists": os.path.isdir(src), "isGroup": not real}


def api_file(q):
    rel = clean_rel(q_get(q, "path", ""))
    curp = inside(CUR, rel)
    if not os.path.isfile(curp):
        raise ApiError(404, "Not in the vault: %s" % rel)
    idx = load_index()
    filecmp.clear_cache()
    vs, cur_v, pre = versions(rel)
    return {
        "path": rel, "name": os.path.basename(rel), "project": project_of(rel, idx),
        "status": file_status(rel, idx), "source": os.path.join(ROOT, rel),
        "version": cur_v, "versions": vs,
        "preRestore": [{"name": os.path.basename(p), "edited": fmt_time(os.path.getmtime(p))} for p in pre],
        "text": is_text(curp), "kv": matches(os.path.basename(rel), KV_NAMES),
        "pair": pair_info(rel),
    }


def read_version_text(rel, v):
    path, _v, _cur = version_file(rel, v)
    if os.path.getsize(path) > MAX_PREVIEW:
        raise ApiError(400, "Too big to show here; download it instead.")
    if not is_text(path):
        raise ApiError(400, "Binary file; download it to use it.")
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def api_preview(q):
    rel = clean_rel(q_get(q, "path", ""))
    return {"text": read_version_text(rel, q_get(q, "v"))}


def api_diff(q):
    rel = clean_rel(q_get(q, "path", ""))
    a, b = int(q_get(q, "a")), int(q_get(q, "b"))
    ta, tb = read_version_text(rel, a), read_version_text(rel, b)
    lines = list(difflib.unified_diff(ta.splitlines(), tb.splitlines(), "v%d" % a, "v%d" % b, lineterm=""))
    return {"lines": lines}


def api_browse(q):
    rel = clean_rel(q_get(q, "path", ""))
    absd = inside(ROOT, rel)
    if not os.path.isdir(absd):
        raise ApiError(404, "Folder not found: %s" % rel)
    dirs = []
    try:
        entries = sorted(os.scandir(absd), key=lambda e: e.name.lower())
    except OSError as e:
        raise ApiError(403, "Cannot open %s: %s" % (rel or os.path.basename(ROOT), e.strerror))
    for e in entries:
        try:
            if not e.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if e.name.startswith(".") or e.name in PRUNE_NAMES or os.path.abspath(e.path) == VAULT:
            continue
        dirs.append({"name": e.name, "path": (rel + "/" if rel else "") + e.name,
                     "git": os.path.exists(os.path.join(e.path, ".git"))})
    top = git_top(absd) if rel else None
    repo = os.path.relpath(top, ROOT) if top and top.startswith(ROOT + "/") else None
    return {"path": rel, "dirs": dirs, "repo": repo}


def expand_small_dir(absd, p, limit=50):
    """git lists a fully ignored folder as one entry; list its files instead when there are few."""
    if any(part in PRUNE_NAMES for part in p.rstrip("/").split("/")):
        return [p]
    files = []
    for dp, dns, fns in os.walk(os.path.join(absd, p)):
        dns[:] = [d for d in dns if d not in PRUNE_NAMES]
        for fn in fns:
            files.append(os.path.relpath(os.path.join(dp, fn), absd))
            if len(files) > limit:
                return [p]
    return files or [p]


def api_candidates(q):
    rel = clean_rel(q_get(q, "path", ""))
    if not rel:
        raise ApiError(400, "Open a project folder first.")
    absd = inside(ROOT, rel)
    if not os.path.isdir(absd):
        raise ApiError(404, "Folder not found: %s" % rel)
    top = git_top(absd)
    entries = []
    if top:
        seen = set()
        for extra in (["--ignored"], []):
            r = subprocess.run(["git", "-C", absd, "ls-files", "-z", "--others", "--exclude-standard",
                                "--directory", "--no-empty-directory"] + extra + ["--", "."],
                               capture_output=True, timeout=60)
            for p in r.stdout.decode("utf-8", "replace").split("\0"):
                if not p or p in seen:
                    continue
                seen.add(p)
                entries.extend(expand_small_dir(absd, p) if p.endswith("/") else [p])
    else:
        for dp, dns, fns in os.walk(absd):
            dns[:] = sorted(d for d in dns if d not in PRUNE_NAMES
                            and os.path.abspath(os.path.join(dp, d)) != VAULT)
            for fn in sorted(fns):
                entries.append(os.path.relpath(os.path.join(dp, fn), absd))
            if len(entries) > MAX_CANDIDATES * 3:
                break
    in_extras = set(extras_entries())
    items, truncated = [], False
    for p in sorted(entries, key=str.lower):
        is_dir = p.endswith("/")
        p = p.rstrip("/")
        if any(part in PRUNE_NAMES for part in p.split("/")) or NOISE.search(p):
            continue
        full = os.path.join(absd, p)
        if os.path.islink(full):
            continue
        r2 = rel + "/" + p
        if is_dir:
            item = {"path": r2, "name": p + "/", "dir": True, "size": None,
                    "inVault": os.path.isdir(os.path.join(CUR, r2)), "auto": False}
        else:
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size > MAX_CANDIDATE_BYTES:
                continue
            item = {"path": r2, "name": p, "dir": False, "size": size,
                    "inVault": os.path.isfile(os.path.join(CUR, r2)),
                    "auto": is_auto(os.path.basename(p))}
        item["inExtras"] = r2 in in_extras
        items.append(item)
        if len(items) >= MAX_CANDIDATES:
            truncated = True
            break
    repo = os.path.relpath(top, ROOT) if top and top.startswith(ROOT + "/") else None
    return {"path": rel, "repo": repo, "items": items, "truncated": truncated,
            "canAddFolder": top is None, "folderInExtras": rel in in_extras}


def api_extras(q):
    return {"entries": [{"path": e, "exists": os.path.exists(os.path.join(ROOT, e)),
                         "dir": os.path.isdir(os.path.join(ROOT, e))} for e in extras_entries()]}


def api_ping(q):
    return {"ok": True}


# ---------- secrets folder: master copies and their project copies ----------
# Same rules as `vault sync` (see docs/design-2.0.md). The page only reads here;
# every change goes through the vault script.

def sha256(path):
    import hashlib
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def secrets_rel():
    return SECRETS[len(ROOT) + 1:] if SECRETS.startswith(ROOT + "/") else ""


def read_pairs():
    """[(master, copy)] from pairs.txt (or links.txt, its name before 1.3.0)."""
    path = PAIRS if os.path.exists(PAIRS) else os.path.join(SECRETS, "links.txt")
    out, seen = [], set()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or " -> " not in s:
            continue
        m, c = (x.strip() for x in s.split(" -> ", 1))
        if m.startswith(SECRETS + "/"):
            m = m[len(SECRETS) + 1:]
        if c.startswith(ROOT + "/"):
            c = c[len(ROOT) + 1:]
        if not m or not c or c in seen or ".." in m.split("/") or ".." in c.split("/"):
            continue
        seen.add(c)
        out.append((m, c))
    return out


def read_pair_state():
    path = os.path.join(STATE, "pairs.tsv")
    if not os.path.exists(path):
        path = os.path.join(STATE, "links.tsv")
    st = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) >= 3:
                    st[p[0]] = (p[1], p[2])
    except OSError:
        pass
    return st


PAIR_STATES = {
    "in sync": ("In sync", "ok", "Both files have the same content."),
    "copy out": ("Copy missing", "warn", "The project copy is missing. The next sync writes it from the master."),
    "project not here": ("Project not here", "gray", "The project's folder is not on this Mac, so there is nothing to sync."),
    "both missing": ("Both missing", "bad", "Neither the master nor the project copy exists. Their old versions are in the vault history."),
    "master back": ("Master missing", "warn", "The master is missing. The next sync puts it back from the project copy."),
    "master changed": ("Master changed", "warn", "The master was edited. The next sync copies it into the project."),
    "copy changed": ("Copy changed", "warn", "The project copy was edited. The next sync copies it into the master."),
    "conflict": ("Conflict", "bad", "Both files changed since the last sync, so nothing was written. Choose which content to keep; the other is saved in history."),
}


def pair_state(master, copy, last):
    mf, cf = os.path.join(SECRETS, master), os.path.join(ROOT, copy)
    hm = sha256(mf) if os.path.isfile(mf) else None
    hc = sha256(cf) if os.path.isfile(cf) else None
    if not hm and not hc:
        return "both missing"
    if not hc:
        return "copy out" if os.path.isdir(os.path.dirname(cf)) else "project not here"
    if not hm:
        return "master back"
    if hm == hc:
        return "in sync"
    if last and last == hc:
        return "master changed"
    if last and last == hm:
        return "copy changed"
    return "conflict"


def server_kind(status):
    s = status.upper()
    if s.startswith("IN SYNC"):
        return "ok", "Matches"
    if status.startswith("dev/production settings only"):
        return "ok", "Expected differences"
    if s.startswith("LOCAL IS BEHIND"):
        return "warn", "Local is behind"
    if s.startswith("VALUES DIFFER"):
        return "warn", "Values differ"
    if s.startswith("NO LOCAL COPY"):
        return "gray", "Server only"
    return "gray", "Note"


def server_snapshots():
    idx = os.path.join(SECRETS, "servers", "env", "INDEX.yaml")
    out, cur = [], None
    try:
        with open(idx, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in lines:
        s = line.strip()
        if s.startswith("- server:"):
            cur = {}
            out.append(cur)
            s = s[2:]
        if cur is None or ":" not in s:
            continue
        k, v = s.split(":", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] == "'":
            v = v[1:-1].replace("''", "'")
        cur[k.strip()] = v
    for e in out:
        e["kind"], e["label"] = server_kind(e.get("status", ""))
        if e.get("local_counterpart") in (None, "", "none"):
            e["local_counterpart"] = None
    return out


def secrets_index():
    """sha256 -> path inside SECRETS, for files a project file may be a copy of
    (same exclusions as `vault check`)."""
    shas = {}
    for dp, dns, fns in os.walk(SECRETS):
        r = os.path.relpath(dp, SECRETS)
        top = r.split("/")[0]
        if top in ("projects", "backups", ".vault") or r.startswith("servers/env"):
            dns[:] = []
            continue
        for fn in fns:
            if fn == ".DS_Store" or (r == "." and fn in ("pairs.txt", "links.txt", "README.md")):
                continue
            p = os.path.join(dp, fn)
            h = sha256(p)
            if h and h not in shas:
                shas[h] = os.path.relpath(p, SECRETS)
    return shas


def pair_roles():
    """Path in the projects folder -> "copy" or "master", for every paired file."""
    srel, roles = secrets_rel(), {}
    if not srel:
        return roles
    for m, c in read_pairs():
        roles[c] = "copy"
        roles[srel + "/" + m] = "master"
    return roles


def pair_info(rel):
    """How a file (path in the projects folder) is paired: its master, or its copies."""
    srel = secrets_rel()
    if not srel:
        return None
    pairs, state = read_pairs(), read_pair_state()
    def st(m, c):
        last = state.get(c, (None, None))
        return pair_state(m, c, last[1] if last[0] == m else None)
    for m, c in pairs:
        if c == rel:
            return {"role": "copy", "master": srel + "/" + m, "copy": c, "state": st(m, c)}
    if rel.startswith(srel + "/"):
        m = rel[len(srel) + 1:]
        copies = [{"copy": c, "state": st(mm, c)} for mm, c in pairs if mm == m]
        if copies:
            return {"role": "master", "master": rel, "copies": copies}
    return None


def api_secrets(q):
    srel = secrets_rel()
    state = read_pair_state()
    idx = load_index()
    pairs = []
    for m, c in read_pairs():
        last = state.get(c, (None, None))
        st = pair_state(m, c, last[1] if last[0] == m else None)
        pairs.append({"master": m, "copy": c, "state": st, "project": project_of(c, idx)})
    paired = {p["copy"] for p in pairs}
    shas = secrets_index() if os.path.isdir(SECRETS) else {}
    not_adopted = []
    for rel, (proj, srcstat) in sorted(idx.items(), key=lambda kv: kv[0].lower()):
        if srcstat != "ok" or rel in paired or (srel and (rel == srel or rel.startswith(srel + "/"))):
            continue
        full = os.path.join(ROOT, rel)
        if not os.path.isfile(full):
            continue
        h = sha256(full)
        not_adopted.append({"path": rel, "project": proj or guess_project(rel),
                            "same": shas.get(h), "key": bool(re.search(r"\.(jks|keystore|p12|p8)$", rel))})
    servers = server_snapshots()
    counts = {"pairs": len(pairs), "inSync": sum(p["state"] == "in sync" for p in pairs),
              "conflicts": sum(p["state"] == "conflict" for p in pairs),
              "pending": sum(p["state"] not in ("in sync", "conflict", "project not here") for p in pairs),
              "notAdopted": len(not_adopted), "notAdoptedProjects": len({n["project"] for n in not_adopted}),
              "keys": sum(n["key"] for n in not_adopted),
              "servers": len(servers or []), "serversLook": sum(s["kind"] != "ok" for s in servers or [])}
    return {"secrets": SECRETS, "srel": srel, "exists": os.path.isdir(SECRETS), "inside": bool(srel),
            "pairs": pairs, "notAdopted": not_adopted, "servers": servers, "counts": counts,
            "states": {k: list(v) for k, v in PAIR_STATES.items()}, "home": HOME}


def file_info(path):
    try:
        st = os.stat(path)
    except OSError:
        return {"exists": False}
    return {"exists": True, "size": st.st_size, "edited": fmt_time(st.st_mtime), "sha": sha256(path)}


def api_secrets_pair(q):
    copy = clean_rel(q_get(q, "copy", ""))
    match = [(m, c) for m, c in read_pairs() if c == copy]
    if not match:
        raise ApiError(404, "%s is not paired" % copy)
    m = match[0][0]
    mf, cf = inside(SECRETS, m), inside(ROOT, copy)
    last = read_pair_state().get(copy, (None, None))
    st = pair_state(m, copy, last[1] if last[0] == m else None)
    others = [c for mm, c in read_pairs() if mm == m and c != copy]
    out = {"master": m, "copy": copy, "state": st, "masterPath": mf, "copyPath": cf,
           "masterInfo": file_info(mf), "copyInfo": file_info(cf), "otherCopies": others,
           "kv": matches(os.path.basename(copy), KV_NAMES) or matches(os.path.basename(m), KV_NAMES),
           "text": False, "lines": []}
    texts = [p for p in (mf, cf) if os.path.isfile(p)]
    if texts and all(is_text(p) and os.path.getsize(p) <= MAX_PREVIEW for p in texts):
        out["text"] = True
        if len(texts) == 2 and out["masterInfo"]["sha"] != out["copyInfo"]["sha"]:
            with open(mf, encoding="utf-8", errors="replace") as f:
                a = f.read().splitlines()
            with open(cf, encoding="utf-8", errors="replace") as f:
                b = f.read().splitlines()
            out["lines"] = list(difflib.unified_diff(a, b, "master", "project copy", lineterm=""))
    return out


ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.\-]*)\s*=\s?(.*)$")


def read_env(path):
    """KEY -> value of a KEY=value file, in file order (the last one wins), or None."""
    try:
        if os.path.getsize(path) > MAX_PREVIEW:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    out = {}
    for line in lines:
        m = ENV_LINE.match(line)
        if m:
            out.pop(m.group(1), None)
            out[m.group(1)] = m.group(2).rstrip()
    return out


def api_secrets_server(q):
    mirror = clean_rel(q_get(q, "mirror", ""))
    envdir = os.path.join(SECRETS, "servers", "env")
    entry = next((e for e in server_snapshots() or [] if e.get("mirror") == mirror), None)
    if not entry:
        raise ApiError(404, "No server snapshot %s" % mirror)
    taken = None
    try:
        with open(os.path.join(envdir, "INDEX.yaml"), encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("mirrored_at:"):
                    taken = line.split(":", 1)[1].strip().strip("'")
                    break
    except OSError:
        pass
    srv = read_env(inside(envdir, mirror))
    local_rel = entry.get("local_counterpart")
    loc = read_env(inside(ROOT, clean_rel(local_rel))) if local_rel else None
    rows = []
    if srv is not None:
        for k, v in srv.items():
            if loc is None:
                rows.append({"key": k, "server": v, "local": None, "state": "server"})
            elif k not in loc:
                rows.append({"key": k, "server": v, "local": None, "state": "server"})
            else:
                rows.append({"key": k, "server": v, "local": loc[k], "state": "same" if v == loc[k] else "differs"})
        for k, v in (loc or {}).items():
            if k not in srv:
                rows.append({"key": k, "server": None, "local": v, "state": "local"})
    return {"mirror": mirror, "taken": taken, "rows": rows, "readable": srv is not None,
            "local": local_rel, "localExists": loc is not None}


# ---------- editor: change a project file or a master in place ----------

MAX_EDIT = 256 * 1024


def editable(rel):
    """The real file for a path the editor may open: one the vault backs up, or
    one side of a pair. Never the vault itself, never outside the projects folder."""
    rel = clean_rel(rel)
    if not rel:
        raise ApiError(400, "No file given.")
    full = inside(ROOT, rel)
    if full == VAULT or full.startswith(VAULT + os.sep):
        raise ApiError(403, "Files inside the vault cannot be edited.")
    if not os.path.isfile(full) or os.path.islink(full):
        raise ApiError(404, "%s does not exist (any more)." % rel)
    if not (os.path.isfile(os.path.join(CUR, rel)) or rel in pair_roles()):
        raise ApiError(403, "Only files Project Vault backs up can be edited here.")
    if os.path.getsize(full) > MAX_EDIT:
        raise ApiError(400, "Too big to edit here (over 256 KB).")
    if not is_text(full):
        raise ApiError(400, "This is a binary file (for example a keystore); it cannot be edited as text.")
    return rel, full


def edit_kind(name):
    if matches(name, KV_NAMES):
        return "kv"
    if name.endswith((".json", ".jsonc")):
        return "json"
    if name.endswith((".yaml", ".yml")):
        return "yaml"
    return "plain"


def api_edit_load(q):
    rel, full = editable(q_get(q, "path", ""))
    with open(full, "rb") as f:
        raw = f.read()
    return {"path": rel, "name": os.path.basename(rel), "full": full, "text": raw.decode("utf-8").replace("\r\n", "\n"),
            "crlf": b"\r\n" in raw, "sha": sha256(full), "kind": edit_kind(os.path.basename(rel)),
            "pair": pair_info(rel), "inSecrets": bool(secrets_rel()) and rel.startswith(secrets_rel() + "/")}


def snapshots_for(rel):
    """Server snapshots whose local file is rel (or, for a master, one of its copies)."""
    targets = {rel}
    info = pair_info(rel)
    if info and info["role"] == "master":
        targets |= {c["copy"] for c in info["copies"]}
    if info and info["role"] == "copy":
        targets.add(info["copy"])
    return [e for e in server_snapshots() or [] if e.get("local_counterpart") in targets]


def api_edit_sources(q):
    """What the editor can compare a file with: server snapshots and older versions."""
    rel, _full = editable(q_get(q, "path", ""))
    out = []
    for e in snapshots_for(rel):
        out.append({"kind": "server", "id": e["mirror"],
                    "label": "Server %s: %s" % (e["server"], e["server_file"]), "status": e.get("label")})
    if os.path.isfile(os.path.join(CUR, rel)):
        vs, cur_v, _ = versions(rel)
        for v in reversed(vs):
            out.append({"kind": "version", "id": str(v["v"]),
                        "label": "Version v%d, %s%s" % (v["v"], v["edited"], " (latest backup)" if v["current"] else "")})
    return {"sources": out}


def api_edit_source(q):
    rel, _full = editable(q_get(q, "path", ""))
    kind, sid = q_get(q, "kind", ""), q_get(q, "id", "")
    if kind == "server":
        if not any(e["mirror"] == sid for e in snapshots_for(rel)):
            raise ApiError(404, "That snapshot does not belong to this file.")
        path = inside(os.path.join(SECRETS, "servers", "env"), clean_rel(sid))
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_EDIT or not is_text(path):
            raise ApiError(400, "The snapshot cannot be read as text.")
        with open(path, encoding="utf-8", errors="replace") as f:
            return {"text": f.read().replace("\r\n", "\n")}
    if kind == "version":
        return {"text": read_version_text(rel, int(sid)).replace("\r\n", "\n")}
    raise ApiError(400, "Unknown source.")


GET_ROUTES = {
    "/api/summary": api_summary, "/api/project": api_project, "/api/file": api_file,
    "/api/preview": api_preview, "/api/diff": api_diff, "/api/browse": api_browse,
    "/api/candidates": api_candidates, "/api/extras": api_extras, "/api/ping": api_ping,
    "/api/edit/load": api_edit_load, "/api/edit/sources": api_edit_sources, "/api/edit/source": api_edit_source,
    "/api/secrets": api_secrets, "/api/secrets/pair": api_secrets_pair, "/api/secrets/server": api_secrets_server,
}


# ---------- downloads ----------

def download_name(rel, v, is_current):
    base = os.path.basename(rel)
    if is_current:
        return base
    stem, ext = os.path.splitext(base)
    if stem and ext and not base.startswith("."):
        return "%s.v%d%s" % (stem, v, ext)
    return "%s.v%d" % (base, v)


def get_download(q):
    rel = clean_rel(q_get(q, "path", ""))
    if not os.path.isfile(inside(CUR, rel)):
        raise ApiError(404, "Not in the vault: %s" % rel)
    path, v, is_current = version_file(rel, q_get(q, "v"))
    with open(path, "rb") as f:
        return f.read(), download_name(rel, v, is_current)


def get_project_zip(q):
    name = q_get(q, "name", "")
    files = project_files(name)
    if not files:
        raise ApiError(404, "No project called %s in the vault" % name)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files:
            z.write(os.path.join(CUR, rel), short_name(rel, name))
    label = os.path.basename(name) if name != ROOT_GROUP else "top-level"
    return buf.getvalue(), "%s-vault-%s.zip" % (label, datetime.now().strftime("%Y-%m-%d"))


# ---------- POST handlers ----------

def api_sync(body):
    return run_script(["sync"])


def api_offsite(body):
    return run_script(["offsite"])


def api_restore(body):
    version = body.get("version")
    project = body.get("project")
    if body.get("paths") is not None:
        targets = []
        for p in body.get("paths") or []:
            rel = clean_rel(p)
            if not rel or not os.path.isfile(inside(CUR, rel)):
                raise ApiError(404, "Not in the vault: %s" % rel)
            targets.append(rel)
        if not targets:
            raise ApiError(400, "Nothing selected.")
    elif project is not None:
        files = project_files(project)
        if not files:
            raise ApiError(404, "No project called %s in the vault" % project)
        targets = files if project == ROOT_GROUP else [clean_rel(project)]
    else:
        rel = clean_rel(body.get("path", ""))
        if not rel or not os.path.isfile(inside(CUR, rel)):
            raise ApiError(404, "Not in the vault: %s" % rel)
        targets = [rel]
    outputs, ok = [], True
    for t in targets:
        args = ["restore", t, "--force"]
        if version is not None:
            args += ["--version", str(int(version))]
        r = run_script(args)
        ok = ok and r["ok"]
        if r["output"]:
            outputs.append(r["output"])
    return {"ok": ok, "output": "\n".join(outputs)}


def count_files(d, limit):
    n = 0
    for _dp, dns, fns in os.walk(d):
        dns[:] = [x for x in dns if x != ".git"]
        n += len(fns)
        if n > limit:
            break
    return n


def api_extras_add(body):
    paths = body.get("paths") or []
    if not isinstance(paths, list) or not paths:
        raise ApiError(400, "Nothing selected.")
    existing = set(extras_entries())
    added = []
    for p in paths:
        r = clean_rel(p)
        if not r:
            raise ApiError(400, "Pick a folder or file inside the projects folder, not the whole folder.")
        full = inside(ROOT, r)
        if not os.path.exists(full):
            raise ApiError(400, "Not found: %s" % r)
        if full == VAULT or full.startswith(VAULT + os.sep):
            raise ApiError(400, "That is the vault itself.")
        if os.path.isdir(full):
            if os.path.exists(os.path.join(full, ".git")):
                raise ApiError(400, "%s is a git repo. Pick the specific files it needs instead." % r)
            if count_files(full, MAX_FOLDER_FILES) > MAX_FOLDER_FILES:
                raise ApiError(400, "%s has more than %d files. Pick specific files instead." % (r, MAX_FOLDER_FILES))
        if r not in existing:
            added.append(r)
            existing.add(r)
    if added:
        text = ""
        if os.path.exists(EXTRAS):
            with open(EXTRAS, encoding="utf-8", errors="replace") as f:
                text = f.read()
        with open(EXTRAS, "a", encoding="utf-8") as f:
            if text and not text.endswith("\n"):
                f.write("\n")
            f.write("\n# Added from the Project Vault app on %s\n" % datetime.now().strftime("%Y-%m-%d %H:%M"))
            f.write("\n".join(added) + "\n")
    r = run_script(["sync"])
    return {"ok": r["ok"], "added": added, "output": r["output"]}


def api_extras_remove(body):
    target = clean_rel(body.get("path", ""))
    if not target or not os.path.exists(EXTRAS):
        raise ApiError(400, "Nothing to remove.")
    kept, removed = [], False
    with open(EXTRAS, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip().rstrip("/")
            if s.startswith(ROOT + "/"):
                s = s[len(ROOT) + 1:]
            if s == target and not line.lstrip().startswith("#"):
                removed = True
                continue
            kept.append(line)
    if not removed:
        raise ApiError(404, "%s is not on the manual list." % target)
    with open(EXTRAS, "w", encoding="utf-8") as f:
        f.writelines(kept)
    return {"ok": True}


def api_open(body):
    what = body.get("what")
    if what == "vault":
        subprocess.Popen(["open", VAULT])
    elif what in ("source", "vaultfile"):
        rel = clean_rel(body.get("path", ""))
        base = ROOT if what == "source" else CUR
        full = inside(base, rel)
        while not os.path.exists(full) and full != base:
            full = os.path.dirname(full)
        subprocess.Popen(["open", "-R", full] if os.path.isfile(full) else ["open", full])
    elif what in ("cloud", "usb"):
        b = backups_state(with_copies=False)
        d = b["cloud"].get("dir") if what == "cloud" else b["usb"].get("dir")
        if not d or not os.path.isdir(d):
            raise ApiError(404, "That folder is not available right now.")
        subprocess.Popen(["open", d])
    elif what == "log":
        log = os.path.join(HOME, "Library", "Logs", "ProjectVault", "agent.log")
        subprocess.Popen(["open", "-R", log] if os.path.exists(log) else ["open", os.path.dirname(log)])
    else:
        raise ApiError(400, "Unknown target")
    return {"ok": True}


def api_quit(body):
    threading.Timer(0.3, lambda: SERVER[0].shutdown()).start()
    return {"ok": True}


# ---------- backups: background job, password, cloud folder, USB drive ----------

KC_SERVICE = os.environ.get("VAULT_KC_SERVICE") or "Project Vault backup"
TEST_KEYCHAIN = os.environ.get("VAULT_KEYCHAIN")   # used by tests instead of the login keychain
ICLOUD = os.path.join(HOME, "Library", "Mobile Documents", "com~apple~CloudDocs")
USB_DIR = "ProjectVault Backups"
COPY_RE = re.compile(r"^ProjectVault-(\d{4}-\d\d-\d\d)_(\d\d)(\d\d)(\d\d)?\.(dmg|tar\.gz\.enc)$")


def offsite_settings():
    conf, out = os.path.join(VAULT, "offsite.conf"), {}
    if os.path.exists(conf):
        with open(conf, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    out[k] = v
    return out


def have_password():
    try:
        return subprocess.run(["security", "find-generic-password", "-s", KC_SERVICE, "-a", os.environ.get("USER", "")]
                              + ([TEST_KEYCHAIN] if TEST_KEYCHAIN else []), capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def agent_disabled():
    try:
        out = subprocess.run(["launchctl", "print-disabled", "gui/%d" % os.getuid()],
                             capture_output=True, text=True, timeout=5).stdout
        return '"%s" => disabled' % AGENT_LABEL in out
    except Exception:
        return False


def list_copies(d, limit=12):
    """Copies in a destination folder, newest first: one entry per date with its formats."""
    if not os.path.isdir(d):
        return []
    try:
        names = os.listdir(d)
    except OSError:
        return None
    groups = {}
    for n in names:
        m = COPY_RE.match(n)
        if not m:
            continue
        base = n[: -len(m.group(5)) - 1]
        g = groups.setdefault(base, {"name": base, "at": "%s %s:%s" % (m.group(1), m.group(2), m.group(3)),
                                     "formats": [], "files": [], "size": 0, "dir": d})
        g["files"].append(n)
        g["formats"].append("Mac" if m.group(5) == "dmg" else "Windows/Linux")
        try:
            g["size"] += os.path.getsize(os.path.join(d, n))
        except OSError:
            pass
    for g in groups.values():
        g["formats"].sort()
    return sorted(groups.values(), key=lambda g: g["name"], reverse=True)[:limit]


def drive_info(target):
    import plistlib
    try:
        out = subprocess.run(["diskutil", "info", "-plist", target], capture_output=True, timeout=20).stdout
        return plistlib.loads(out) if out else {}
    except Exception:
        return {}


FS_NOTES = {
    "exfat": ("ExFAT", "Opens on Mac and Windows", "ok"),
    "msdos": ("FAT32", "Opens on Mac and Windows", "ok"),
    "apfs": ("APFS", "Mac only: Windows cannot read this drive", "warn"),
    "hfs": ("Mac OS Extended", "Mac only: Windows cannot read this drive", "warn"),
    "ntfs": ("NTFS", "macOS cannot write to NTFS drives", "bad"),
}


def describe_drive(info, mp):
    fs = (info.get("FilesystemType") or "").lower()
    label, note, level = FS_NOTES.get(fs, (fs.upper() or "Unknown format", "Mac only", "warn"))
    return {"mount": mp, "name": info.get("VolumeName") or os.path.basename(mp), "uuid": info.get("VolumeUUID", ""),
            "format": label, "note": note, "level": level,
            "free": info.get("FreeSpace") or info.get("APFSContainerFree") or 0,
            "total": info.get("TotalSize") or info.get("Size") or 0,
            "writable": bool(info.get("WritableVolume")) and os.access(mp, os.W_OK)}


def list_drives():
    drives = []
    for name in sorted(os.listdir("/Volumes")):
        mp = os.path.join("/Volumes", name)
        if not os.path.ismount(mp):
            continue
        info = drive_info(mp)
        if info.get("Internal", True) or info.get("BusProtocol") == "Disk Image" or not info.get("VolumeUUID"):
            continue
        drives.append(describe_drive(info, mp))
    return drives


def backups_state(with_copies=True):
    s = offsite_settings()
    agent = agent_status()
    agent["disabled"] = agent_disabled()
    out = {"agent": agent, "password": have_password(), "icloudAvailable": os.path.isdir(ICLOUD),
           "lastSync": last_sync(), "cloud": {"configured": False}, "usb": {"configured": False}}
    dest = (s.get("DEST") or "").strip()
    if dest:
        d = os.path.expanduser(dest)
        out["cloud"] = {"configured": True, "dir": d,
                        "where": ("iCloud Drive › " + os.path.basename(d)) if d.startswith(ICLOUD) else d.replace(HOME, "~", 1),
                        "last": _last_copy("last-offsite"),
                        "failing": os.path.exists(os.path.join(STATE, "attempt-cloud"))}
        if with_copies:
            out["cloud"]["copies"] = list_copies(d)
    if s.get("USB_UUID"):
        info = drive_info(s["USB_UUID"])
        mp = info.get("MountPoint")
        plugged = bool(mp and os.path.isdir(mp))
        u = {"configured": True, "name": s.get("USB_NAME") or "USB drive", "plugged": plugged,
             "last": _last_copy("last-usb"), "failing": os.path.exists(os.path.join(STATE, "attempt-usb"))}
        if plugged:
            u.update(describe_drive(info, mp))
            u["name"] = s.get("USB_NAME") or u["name"]
            u["dir"] = os.path.join(mp, USB_DIR)
            if with_copies:
                u["copies"] = list_copies(u["dir"])
        out["usb"] = u
    return out


def api_backups(q):
    return backups_state()


def api_drives(q):
    return {"drives": list_drives()}


def api_missing(q):
    idx = load_index()
    out = []
    for rel in vault_files():
        if os.path.exists(os.path.join(ROOT, rel)):
            continue
        proj = project_of(rel, idx)
        folder = os.path.join(ROOT, proj) if proj != ROOT_GROUP else ROOT
        _vs, cur_v, _ = versions(rel)
        out.append({"path": rel, "project": proj, "name": short_name(rel, proj), "version": cur_v,
                    "projectExists": os.path.isdir(folder)})
    return {"files": out}


def api_usb_setup(body):
    mount = body.get("mount") or ""
    if not any(d["mount"] == mount for d in list_drives()):
        raise ApiError(400, "That drive is not plugged in any more.")
    return run_script(["usb", "setup", mount])


def api_usb_now(body):
    return run_script(["usb", "now"])


def api_usb_remove(body):
    return run_script(["usb", "remove"])


def api_cloud_setup(body):
    folder = body.get("folder") or ""
    if folder != "icloud":
        folder = os.path.abspath(os.path.expanduser(folder))
        if not os.path.isdir(folder):
            raise ApiError(400, "Folder not found: %s" % folder)
        if folder == VAULT or folder.startswith(VAULT + os.sep):
            raise ApiError(400, "Copies cannot go inside the vault itself.")
    return run_script(["offsite", "setup", folder])


def api_cloud_remove(body):
    return run_script(["offsite", "remove"])


def _choose(script):
    try:
        r = subprocess.run(["osascript", "-e", "activate", "-e", script], capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return {"cancelled": True}
    path = r.stdout.strip()
    return {"path": path} if r.returncode == 0 and path else {"cancelled": True}


def api_choose_folder(body):
    return _choose('POSIX path of (choose folder with prompt "Choose the folder for encrypted Project Vault copies")')


def api_choose_copy(body):
    return _choose('POSIX path of (choose file with prompt "Choose a Project Vault copy (.tar.gz.enc or .dmg)")')


def api_service(body):
    action = body.get("action")
    if action not in ("start", "stop"):
        raise ApiError(400, "Unknown action")
    return run_script([action], timeout=300)


def api_password(body):
    pw, confirm = body.get("password") or "", body.get("confirm") or ""
    if pw != confirm:
        raise ApiError(400, "The two passwords are not the same.")
    if len(pw) < 8:
        raise ApiError(400, "Use at least 8 characters.")
    if not all(32 <= ord(c) < 127 for c in pw):
        raise ApiError(400, "Use only standard keyboard characters (A-Z, a-z, 0-9, spaces and symbols), so the "
                            "password also works on Windows.")
    def q(v):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    user = os.environ.get("USER", "")
    # The command goes to `security -i` on stdin, so the password is never on a command line.
    cmd = "add-generic-password -U -a %s -s %s -l %s -j %s -w %s%s\n" % (
        q(user), q(KC_SERVICE), q(KC_SERVICE), q("Password for the encrypted Project Vault copies"), q(pw),
        (" " + q(TEST_KEYCHAIN)) if TEST_KEYCHAIN else "")
    r = subprocess.run(["security", "-i"], input=cmd.encode(), capture_output=True, timeout=20)
    pw = confirm = cmd = None
    if r.returncode != 0 or not have_password():
        raise ApiError(500, "The Keychain did not accept the password.")
    return {"ok": True}


def api_recover(body):
    f = os.path.abspath(os.path.expanduser(body.get("file") or ""))
    if not os.path.isfile(f) or not (f.endswith(".tar.gz.enc") or f.endswith(".dmg")):
        raise ApiError(400, "Choose a ProjectVault-<date>.tar.gz.enc or .dmg file.")
    return run_script(["recover", f], timeout=900)



GET_ROUTES.update({"/api/backups": api_backups, "/api/drives": api_drives, "/api/missing": api_missing})


def paired_copy(body):
    copy = clean_rel(body.get("copy", ""))
    if not any(c == copy for _m, c in read_pairs()):
        raise ApiError(404, "%s is not paired" % copy)
    return copy


def api_edit_save(body):
    rel, full = editable(body.get("path", ""))
    text = body.get("text")
    if not isinstance(text, str):
        raise ApiError(400, "No content.")
    if sha256(full) != body.get("sha"):
        raise ApiError(409, "%s changed on disk after you opened it (in another app, or by a sync). "
                            "Copy your changes, reopen the file, and apply them again." % os.path.basename(rel))
    if body.get("crlf"):
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    data = text.encode("utf-8")
    if len(data) > MAX_EDIT:
        raise ApiError(400, "Too big to save here (over 256 KB).")
    os.makedirs(STATE, exist_ok=True)
    tmp = os.path.join(STATE, "edit-%s.tmp" % secrets.token_hex(8))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        for _ in range(8):   # wait for a running background sync
            r = run_script(["_write", rel, tmp])
            if "another sync is running" not in r["output"]:
                break
            time.sleep(4)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    r["sha"] = sha256(full)
    r["pair"] = pair_info(rel)
    return r


def api_forget(body):
    rel = clean_rel(body.get("path", ""))
    if not rel or not os.path.exists(inside(CUR, rel)):
        raise ApiError(404, "Not in the vault: %s" % rel)
    return run_script(["forget", rel])


def api_secrets_adopt(body):
    rel = clean_rel(body.get("path", ""))
    if not rel or not os.path.exists(inside(ROOT, rel)):
        raise ApiError(404, "Not found: %s" % rel)
    return run_script(["adopt", rel] + (["--dry-run"] if body.get("dry") else []))


def api_secrets_resolve(body):
    keep = body.get("keep")
    if keep not in ("master", "project"):
        raise ApiError(400, "Choose master or project.")
    return run_script(["resolve", paired_copy(body), "--keep", keep])


def api_secrets_unpair(body):
    return run_script(["unpair", paired_copy(body)])


def api_secrets_open(body):
    what = body.get("what")
    if what == "folder":
        subprocess.Popen(["open", SECRETS])
        return {"ok": True}
    if what == "pairs":
        full = PAIRS
    elif what == "master":
        m = [mm for mm, c in read_pairs() if c == paired_copy(body)][0]
        full = inside(SECRETS, m)
    elif what == "mirror":
        full = inside(os.path.join(SECRETS, "servers", "env"), clean_rel(body.get("path", "")))
    else:
        raise ApiError(400, "Unknown target")
    while not os.path.exists(full) and full != SECRETS:
        full = os.path.dirname(full)
    subprocess.Popen(["open", "-R", full] if os.path.isfile(full) else ["open", full])
    return {"ok": True}


POST_ROUTES = {
    "/api/edit/save": api_edit_save,
    "/api/forget": api_forget,
    "/api/secrets/adopt": api_secrets_adopt, "/api/secrets/resolve": api_secrets_resolve,
    "/api/secrets/unpair": api_secrets_unpair, "/api/secrets/open": api_secrets_open,
    "/api/sync": api_sync, "/api/offsite": api_offsite, "/api/restore": api_restore, "/api/extras/add": api_extras_add,
    "/api/extras/remove": api_extras_remove, "/api/open": api_open, "/api/quit": api_quit,
    "/api/usb/setup": api_usb_setup, "/api/usb/now": api_usb_now, "/api/usb/remove": api_usb_remove,
    "/api/cloud/setup": api_cloud_setup, "/api/cloud/remove": api_cloud_remove,
    "/api/choose/folder": api_choose_folder, "/api/choose/copy": api_choose_copy,
    "/api/service": api_service, "/api/password": api_password, "/api/recover": api_recover,
}

SECURITY_HEADERS = [
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Content-Security-Policy",
     "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
     "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'"),
]

LOCKED_PAGE = """<!doctype html><meta charset="utf-8"><title>Project Vault</title>
<body style="font:15px -apple-system,system-ui,sans-serif;max-width:520px;margin:15vh auto;padding:0 16px;color:#1d2330">
<h1 style="font-size:20px">This Project Vault link has expired</h1>
<p>Open Project Vault again: the <b>Project Vault</b> app, or <code>vault ui</code> in Terminal.</p></body>"""


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "ProjectVault"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _host_ok(self):
        return self.headers.get("Host") in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)

    def _cookie_ok(self):
        try:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        m = c.get(COOKIE)
        return m is not None and secrets.compare_digest(m.value, TOKEN)

    def _send(self, status, body, ctype, extra=()):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj), "application/json; charset=utf-8")

    def _attachment(self, data, filename):
        quoted = urllib.parse.quote(filename, safe="")
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "download"
        self._send(200, data, "application/octet-stream",
                   [("Content-Disposition", "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, quoted))])

    def do_GET(self):
        LAST_REQUEST[0] = time.time()
        if not self._host_ok():
            return self._send(403, "Forbidden", "text/plain")
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            t = q_get(q, "t", "")
            if t and secrets.compare_digest(t, TOKEN):
                self.send_response(303)
                for k, v in SECURITY_HEADERS:
                    self.send_header(k, v)
                self.send_header("Set-Cookie", "%s=%s; HttpOnly; SameSite=Strict; Path=/" % (COOKIE, TOKEN))
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self._cookie_ok():
                return self._send(403, LOCKED_PAGE, "text/html; charset=utf-8")
            with open(PAGE, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if not self._cookie_ok():
            return self._json(403, {"error": "This window has expired. Open Project Vault again."})
        try:
            if u.path == "/api/download":
                return self._attachment(*get_download(q))
            if u.path == "/api/download-project":
                return self._attachment(*get_project_zip(q))
            route = GET_ROUTES.get(u.path)
            if not route:
                raise ApiError(404, "Not found")
            self._json(200, route(q))
        except ApiError as e:
            self._json(e.status, {"error": e.message})
        except (ValueError, TypeError) as e:
            self._json(400, {"error": "Bad request: %s" % e})
        except Exception as e:  # keep the server alive; show the error on the page
            self._json(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def do_POST(self):
        LAST_REQUEST[0] = time.time()
        if not (self._host_ok() and self._cookie_ok() and self.headers.get("X-Vault-Request") == "1"):
            return self._json(403, {"error": "This window has expired. Open Project Vault again."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1000000:
                raise ApiError(413, "Request too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ApiError(400, "Bad request")
            route = POST_ROUTES.get(urllib.parse.urlsplit(self.path).path)
            if not route:
                raise ApiError(404, "Not found")
            self._json(200, route(body))
        except ApiError as e:
            self._json(e.status, {"error": e.message})
        except (ValueError, TypeError) as e:
            self._json(400, {"error": "Bad request: %s" % e})
        except Exception as e:
            self._json(500, {"error": "%s: %s" % (type(e).__name__, e)})


# ---------- launch ----------

def running_instance():
    """URL of a Project Vault UI that is already running, if any."""
    try:
        with open(UI_STATE, encoding="utf-8") as f:
            s = json.load(f)
        port, token = int(s["port"]), s["token"]
        req = urllib.request.Request("http://127.0.0.1:%d/api/ping" % port,
                                     headers={"Cookie": "%s=%s" % (COOKIE, token)})
        with urllib.request.urlopen(req, timeout=2) as r:
            if r.status == 200:
                return "http://127.0.0.1:%d/?t=%s" % (port, token)
    except Exception:
        pass
    return None


def watchdog():
    while True:
        time.sleep(20)
        if time.time() - LAST_REQUEST[0] > IDLE_SECONDS:
            SERVER[0].shutdown()
            return


def main():
    global PORT
    no_open = "--no-open" in sys.argv[1:]
    url = running_instance()
    if url:
        print("Project Vault is already open: %s" % url, flush=True)
        if not no_open:
            subprocess.run(["open", url])
        return
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    SERVER[0] = server
    PORT = server.server_address[1]
    os.makedirs(STATE, exist_ok=True)
    fd = os.open(UI_STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"port": PORT, "token": TOKEN, "pid": os.getpid()}, f)
    url = "http://127.0.0.1:%d/?t=%s" % (PORT, TOKEN)
    print("Project Vault is open at %s\nIt stops after 15 idle minutes, or press Ctrl+C." % url, flush=True)
    if not no_open:
        subprocess.Popen(["open", url])
    threading.Thread(target=watchdog, daemon=True).start()
    # Stop cleanly when the installer (or anyone) sends SIGTERM, so ui.json is removed.
    import signal
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            with open(UI_STATE, encoding="utf-8") as f:
                if json.load(f).get("pid") == os.getpid():
                    os.remove(UI_STATE)
        except (OSError, ValueError):
            pass
        print("Project Vault stopped.", flush=True)


if __name__ == "__main__":
    main()
