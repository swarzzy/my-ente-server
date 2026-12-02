#!/usr/bin/env python3
"""yandex-backup - a decrypted copy of the Ente library on Yandex Disk (or any rclone remote), in 7z archives encrypted with
AES-256, uploaded chunk by chunk.

  yandex_backup.py run BACKUP --remote REMOTE:PATH --work WORK [--chunk-files N] [--chunk-mb MB] [--max-chunks N] [--dry-run]
  yandex_backup.py status --work WORK

BACKUP is the backup bucket's root, as ente-decrypt reads it (BACKUP/objects and the decrypted BACKUP/config). Each run:

  1. reads the newest database export and unlocks the library (ENTE_PASSWORD), as ente-decrypt does;
  2. puts files that are in no chunk yet into chunks: the last chunk is topped up while it has room, then new ones are
     opened. A chunk's members never change after that, so old chunks stay as they are;
  3. for each chunk whose content changed since its last upload (or that was never uploaded): decrypts its files into
     WORK/build/chunk-NNNNNN/<name> (flat: each file once, no album folders), packs them into chunk-NNNNNN.7z
     (AES-256, file names encrypted too), checks the archive, deletes the decrypted files, uploads the archive, deletes it locally and records the upload;
  4. stops when every chunk is up to date.

"Changed" is decided from the database alone, so nothing is downloaded to find out: a chunk's fingerprint covers, for each
file still in Ente, its object, its name and date (not its albums: moving a photo between albums uploads nothing). A
file deleted in Ente drops out of its chunk at the next upload of that chunk; a chunk whose files are all gone is deleted from the remote.

Only WORK/chunks.json (file IDs and fingerprints, no names) is kept between runs; a copy goes to REMOTE/chunks.json after
every chunk, and a run with no local copy starts from the remote one. Disk use is one chunk at a time: the decrypted files
plus the archive (about twice --chunk-mb), freed before the next chunk. A chunk already on the remote is never replaced
while one of its files fails to decrypt.

The archive password comes from ARCHIVE_PASSWORD or --key-file (its first line); it goes to 7z on stdin, never on a command
line or in a log. Needs Python 3.8+, PyNaCl, 7z (7zip or p7zip-full) and rclone, and ente-decrypt/ next to this folder.
"""
import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "ente-decrypt"))
import ente_decrypt as ed  # noqa: E402

WINDOWS = os.name == "nt"
MANIFEST = "chunks.json"
VERSION = 1
MB = 1024 * 1024


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def chunk_name(n):
    return f"chunk-{n:06d}"


# ------------------------------------------------------------------ the plan: names and fingerprints

def plan_files(lib):
    """{file_id: entry} for every file in the library: its output names, decided from the database alone so that they do
    not depend on which chunk is built first. Flat: each file once, no album folders. The file with the lower ID keeps a
    name; a later file with the same name gets 'NAME (FILE_ID).ext' (an ID, not a counter: deleting one photo never
    renames another, which would upload its chunk again). A live photo claims its stem (it becomes STEM.<image ext> and STEM.<video ext>)."""
    plan = {}
    t = {"names": set(), "stems": set(), "live": set()}  # every name handed out, lower-case (Windows, macOS)
    for fid in sorted(lib.files):
        if fid not in lib.file_keys:
            plan[fid] = {"error": "file key did not open"}
            continue
        try:
            md = lib.metadata(fid)
        except Exception as e:
            plan[fid] = {"error": f"metadata: {e.__class__.__name__}"}
            continue
        live = md["type"] == ed.FILE_TYPE_LIVE
        stem, ext = os.path.splitext(md["title"])
        if live:
            clash = stem.lower() in t["stems"]
        else:
            clash = (stem + ext).lower() in t["names"] or stem.lower() in t["live"]
        s = f"{stem} ({fid})" if clash else stem
        t["names"].add((s + ext).lower())
        t["stems"].add(s.lower())
        if live:
            t["live"].add(s.lower())
        # flat: one name per file, whatever albums hold it. A live photo's extensions come from its zip, so its entry
        # names the stem only
        name = s if live else s + ext
        f = lib.files[fid]
        plan[fid] = {"name": name, "live": live, "time": md["time"], "md": md,
                     "object": lib.objects.get(fid), "header": f["file_decryption_header"]}
    return plan


def file_print(fid, e):
    if "error" in e:
        return [fid, e["error"]]
    return [fid, e["object"], e["header"], e["time"], e["live"], e["name"]]


def fingerprint(fids, plan):
    """What a chunk holds right now: the members still in the library, with everything that shapes their output."""
    present = [fid for fid in fids if fid in plan]
    data = json.dumps([file_print(fid, plan[fid]) for fid in present], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest(), len(present)


def chunk_bytes(chunk, plan, sizes):
    """About how big the chunk's archive gets."""
    return sum(sizes.get(fid, 0) for fid in chunk["files"] if fid in plan)


def object_sizes(lib, objects):
    """Encrypted object size per file (about the decrypted size), from object_keys, else from the mounted object."""
    sizes = {}
    for o in lib.db["object_keys"]:
        if o.get("o_type") == "file" and o.get("size") and not ed.is_true(o.get("is_deleted")):
            sizes[int(o["file_id"])] = int(o["size"])
    for fid in lib.files:
        if fid not in sizes and fid in lib.objects and objects:
            try:
                sizes[fid] = os.path.getsize(os.path.join(objects, lib.objects[fid]))
            except OSError:
                sizes[fid] = 0
    return sizes


# ------------------------------------------------------------------ the manifest

class Manifest:
    """WORK/chunks.json: {"version", "user_id", "chunks": [{"n", "files", "uploaded", "failed", "bytes", "at"}]}.
    'files' is fixed once written; 'uploaded' is the fingerprint of what the remote holds (None: nothing yet)."""

    def __init__(self, work):
        self.path = os.path.join(work, MANIFEST)
        self.data = None
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)

    @property
    def chunks(self):
        return self.data["chunks"]

    def assigned(self):
        return {fid for c in self.chunks for fid in c["files"]}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        ed.fsync_dir(os.path.dirname(self.path))


def assign(manifest, plan, sizes, chunk_files, max_bytes):
    """Put files that are in no chunk yet into chunks, by file ID: top up the last chunk while it has room, then open new
    ones. Returns the numbers of the chunks that got files. A file bigger than a whole chunk gets a chunk of its own."""
    new = sorted(set(plan) - manifest.assigned())
    touched = []
    if not new:
        return touched
    chunks = manifest.chunks

    def weight(fid):
        return sizes.get(fid, 0)

    cur = chunks[-1] if chunks else None
    cur_bytes = chunk_bytes(cur, plan, sizes) if cur else 0
    for fid in new:
        w = weight(fid)
        if cur is None or (chunk_files and len(cur["files"]) >= chunk_files) or (cur["files"] and cur_bytes + w > max_bytes):
            cur = {"n": (chunks[-1]["n"] + 1) if chunks else 1, "files": [], "uploaded": None, "failed": [],
                   "bytes": 0, "at": None}
            chunks.append(cur)
            cur_bytes = 0
        cur["files"].append(fid)
        cur_bytes += w
        if cur["n"] not in touched:
            touched.append(cur["n"])
    return touched


# ------------------------------------------------------------------ tools

class Tools:
    """7z and rclone. The archive password goes to 7z on stdin only."""

    def __init__(self, remote, password, sevenzip):
        self.remote = remote.rstrip("/")
        self.password = password
        self.sevenzip = sevenzip

    def remote_path(self, name):
        return f"{self.remote}/{name}"

    def _run(self, cmd, stdin=None, cwd=None, check=True):
        p = subprocess.run(cmd, input=stdin, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        if check and p.returncode:
            raise RuntimeError(f"{os.path.basename(cmd[0])} {cmd[1]} failed (exit {p.returncode}): "
                               + (p.stderr.strip() or p.stdout.strip())[-2000:])
        return p

    def _7z(self, cmd, cwd=None):
        """7z's own output can name the decrypted files (photo titles): only its exit code is reported."""
        p = subprocess.run(cmd, input=self.password + "\n", cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        if p.returncode:
            out = (p.stdout + p.stderr).lower()
            why = {1: "warning", 2: "fatal error", 7: "command line error", 8: "not enough memory",
                   255: "stopped"}.get(p.returncode, "error")
            if "no space left" in out:
                why = "disk full"
            elif "wrong password" in out:
                why = "wrong password"
            raise RuntimeError(f"7z {cmd[1]} failed (exit {p.returncode}: {why})")

    def pack(self, src_dir, archive):
        # -mx=0: photos and videos do not compress; -mhe=on: names are encrypted too
        self._7z([self.sevenzip, "a", "-t7z", "-mx=0", "-mhe=on", "-p", "-bso0", "-bsp0", "-y", archive, "."], cwd=src_dir)
        # 'a -p' asks for the password; 't' asks without -p (there, a bare -p would mean an empty password)
        self._7z([self.sevenzip, "t", "-bso0", "-bsp0", archive])

    def upload(self, local, name):
        """Upload under a temporary name, then rename it into place, so an interrupted upload never replaces a good one."""
        tmp = self.remote_path(name + ".partial")
        self._run(["rclone", "copyto", local, tmp])
        self._run(["rclone", "moveto", tmp, self.remote_path(name)])

    def listing(self):
        """The file names in the remote folder; an empty set if the folder does not exist (rclone exit 3). Any other
        failure (network, token) stops the run: it must never look like an empty remote."""
        p = self._run(["rclone", "lsf", "--files-only", self.remote], check=False)
        if p.returncode == 3:
            return set()
        if p.returncode:
            raise RuntimeError(f"rclone lsf {self.remote} failed (exit {p.returncode}): {p.stderr.strip()[-2000:]}")
        return {n for n in p.stdout.splitlines() if n}

    def exists(self, name):
        return name in self.listing()

    def delete_now(self, name):
        self._run(["rclone", "deletefile", self.remote_path(name)])

    def delete(self, name):
        """Delete NAME if the remote has it (a run that stopped after deleting it, before recording that, comes back)."""
        if self.exists(name):
            self._run(["rclone", "deletefile", self.remote_path(name)])

    def fetch(self, name, local):
        self._run(["rclone", "copyto", self.remote_path(name), local])

    def fetch_objects(self, source, keys, dest, transfers):
        """Copy the objects KEYS (paths under SOURCE, an rclone path) into DEST, TRANSFERS at a time: far faster than
        reading them one by one through a mount. A key the source does not have is skipped here, and fails its file."""
        listing = dest + ".list"
        with open(listing, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(k + "\n" for k in sorted(keys))
        try:
            p = self._run(["rclone", "copy", source, dest, "--files-from-raw", listing, "--no-traverse",
                           "--transfers", str(transfers), "--checkers", str(transfers)], check=False)
        finally:
            os.unlink(listing)
        if p.returncode:
            # not fatal: what did not arrive fails its own file (and a chunk already uploaded is then kept as it was)
            log(f"  WARNING: rclone copy from {source} exit {p.returncode}: {p.stderr.strip()[-500:]}")


# ------------------------------------------------------------------ building a chunk

def long_path(path, windows=WINDOWS):
    """On Windows, an absolute path with the \\\\?\\ prefix, so that names under WORK may pass 260 characters."""
    if not windows:
        return path
    import ntpath
    path = ntpath.abspath(path) if os.name == "nt" else path
    if path.startswith("\\\\"):
        return path if path.startswith("\\\\?\\") else "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def native(root, rel):
    """ROOT joined with a "/"-separated relative path from the plan."""
    return os.path.join(root, *rel.split("/"))


def build_chunk(lib, objects, plan, chunk, root):
    """Decrypt the chunk's files into ROOT/<name>. Returns (files written, [(file_id, error)])."""
    dec = ed.Decryptor(lib, objects, os.path.dirname(root), None, None)
    dec.partial = root + ".partial"
    os.makedirs(dec.partial, exist_ok=True)
    os.makedirs(root, exist_ok=True)
    written, failed = 0, []
    lroot = long_path(root)
    for fid in chunk["files"]:
        e = plan.get(fid)
        if e is None:
            continue  # gone from Ente
        if "error" in e:
            failed.append((fid, e["error"]))
            continue
        if not e["object"]:
            failed.append((fid, "no object key in the database"))
            continue
        tmps = []
        try:
            parts, _ = dec._decrypt_with_retries(fid, e["md"], tmps)
            for path, _sha, ext in parts:  # a live photo: image and video, sharing the stem
                dst = native(lroot, e["name"] + ext if e["live"] else e["name"])
                os.replace(path, dst)
                if e["time"]:
                    os.utime(dst, (e["time"], e["time"]))
                written += 1
        except ed.Failed as err:
            failed.append((fid, str(err)))
        except Exception as err:  # anything else about one file (a damaged row) fails that file only
            failed.append((fid, f"{err.__class__.__name__}: {err}"))
        finally:
            for t in tmps:
                if os.path.exists(t):
                    os.unlink(t)
    shutil.rmtree(dec.partial, ignore_errors=True)
    return written, failed


# ------------------------------------------------------------------ commands

def get_archive_password(args):
    if args.key_file:
        with open(args.key_file, encoding="utf-8") as f:
            pw = f.readline().rstrip("\r\n")
    else:
        pw = os.environ.get("ARCHIVE_PASSWORD", "")
    if not pw:
        sys.exit("no archive password: set ARCHIVE_PASSWORD or pass --key-file")
    if "\n" in pw or "\r" in pw:
        sys.exit("the archive password must be one line")
    if WINDOWS and not pw.isascii():
        # 7-Zip on Windows reads a piped password in the console code page: a non-ASCII one would not match on Linux
        sys.exit("on Windows the archive password must be plain ASCII (letters, digits, punctuation)")
    return pw


def on_sigterm(signum, frame):
    raise SystemExit(f"stopped by signal {signum}")  # so that the cleanup in 'finally' runs: no plaintext stays behind


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def lock(work, windows=WINDOWS):
    """One run per WORK at a time; the lock goes when the process ends, however it ends."""
    f = open(os.path.join(work, ".lock"), "a+")
    try:
        if windows:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        sys.exit(f"another run is using {work}")
    return f


def catch_signals():
    """SIGTERM everywhere, SIGHUP on Unix, Ctrl+Break on Windows: stop through 'finally' (Ctrl+C already does)."""
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, on_sigterm)


def find_7z(name, windows=WINDOWS):
    """The 7z to run: NAME from PATH, else (Windows) 7z.exe where the 7-Zip installer puts it."""
    found = shutil.which(name)
    if found or not windows or name != "7z":
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles(x86)")):
        if base and os.path.isfile(os.path.join(base, "7-Zip", "7z.exe")):
            return os.path.join(base, "7-Zip", "7z.exe")
    return None


def cmd_run(args):
    sevenzip = find_7z(args.sevenzip)
    if not sevenzip:
        sys.exit(f"{args.sevenzip} is not installed" + (" (install 7-Zip, or pass --7z PATH\\7z.exe)" if WINDOWS else ""))
    args.sevenzip = sevenzip
    if not shutil.which("rclone"):
        sys.exit("rclone is not installed")
    archive_pw = None if args.dry_run else get_archive_password(args)
    if args.objects_remote:
        objects, db_path = None, args.db or os.path.join(args.backup, "config")  # objects come per chunk, by rclone
    else:
        objects, db_path = ed.paths_from(args)
    private_dir(args.work)
    args.lock = lock(args.work)  # held until the process exits
    catch_signals()
    tools = Tools(args.remote, archive_pw, args.sevenzip)

    manifest = Manifest(args.work)
    if manifest.data is None:
        remote = tools.listing()
        if MANIFEST in remote:
            tmp = manifest.path + ".remote"
            tools.fetch(MANIFEST, tmp)
            log(f"no local {MANIFEST}: continuing from the remote copy")
            os.replace(tmp, manifest.path)
            manifest = Manifest(args.work)
        elif any(n.startswith("chunk-") for n in remote) and not args.force_new:
            sys.exit(f"{args.remote} holds chunk archives but no {MANIFEST}: starting afresh would overwrite them with "
                     "other files. Use an empty folder, or --force-new to start over there anyway")

    lib = ed.Library(ed.load_db(db_path), ed.get_password(), args.user_id)
    if manifest.data is None:
        manifest.data = {"version": VERSION, "user_id": lib.user_id, "created": now(), "chunks": []}
    elif manifest.data.get("user_id") != lib.user_id:
        sys.exit(f"{manifest.path} belongs to user {manifest.data.get('user_id')}, this password opens user "
                 f"{lib.user_id}: use another --work and --remote")

    log("planning names...")
    plan = plan_files(lib)
    sizes = object_sizes(lib, objects)
    touched = assign(manifest, plan, sizes, args.chunk_files, args.chunk_mb * MB)
    stale = []
    for c in manifest.chunks:
        fp, present = fingerprint(c["files"], plan)
        if c["uploaded"] != fp or c.get("failed"):
            stale.append((c, fp, present))
    log(f"user {lib.user_id}: {len(plan)} files in {len(manifest.chunks)} chunks"
        + (f" ({len(touched)} new or topped up)" if touched else "")
        + f"; {len(stale)} to upload")
    if args.dry_run:
        for c, fp, present in stale:
            what = "new" if c["uploaded"] is None else ("delete" if not present else "changed")
            print(f"{chunk_name(c['n'])}\t{what}\t{present} files")
        return 0
    if touched:
        # membership is fixed from here on, even if this run stops; the remote copy first gets it too, so a lost WORK
        # never re-assigns files that an archive already holds
        manifest.save()
        tools.upload(manifest.path, MANIFEST)

    build = os.path.join(args.work, "build")
    shutil.rmtree(long_path(build), ignore_errors=True)  # leftovers of an interrupted run
    private_dir(build)
    todo = stale[:args.max_chunks] if args.max_chunks else stale
    had_failures = False
    uploaded = deleted = kept = 0
    for i, (c, fp, present) in enumerate(todo, 1):
        name = chunk_name(c["n"])
        archive = name + ".7z"
        t0 = time.time()
        if not present:
            tools.delete(archive)
            c.update(uploaded=fp, failed=[], bytes=0, at=now())
            deleted += 1
            log(f"[{i}/{len(todo)}] {name}: all its files are gone from Ente; deleted from the remote")
        else:
            # the decrypted files and the archive, and with --objects-remote the downloaded objects too
            need = (3 if args.objects_remote else 2) * chunk_bytes(c, plan, sizes) + 100 * MB
            free = shutil.disk_usage(build).free
            if free < need:
                raise RuntimeError(f"{name} needs about {need // MB} MB in {build}, {free // MB} MB free")
            root = os.path.join(build, name)
            local = os.path.join(build, archive)
            fetched = os.path.join(build, name + ".objects")
            try:
                src = objects
                if args.objects_remote:
                    keys = [plan[f]["object"] for f in c["files"] if f in plan and plan[f].get("object")]
                    t1 = time.time()
                    tools.fetch_objects(args.objects_remote, keys, fetched, args.transfers)
                    log(f"[{i}/{len(todo)}] {name}: {len(keys)} objects downloaded in {time.time() - t1:.0f} s")
                    src = fetched
                written, failed = build_chunk(lib, src, plan, c, root)
                shutil.rmtree(long_path(fetched), ignore_errors=True)
                for fid, err in failed:
                    log(f"  file {fid} FAILED: {err}")
                if failed and (c["uploaded"] is not None or not written):
                    # never replace a good archive with one that lacks files only because they failed this time
                    c["failed"] = [fid for fid, _ in failed]
                    manifest.save()
                    had_failures = True
                    kept += 1
                    log(f"[{i}/{len(todo)}] {name}: {len(failed)} files failed; "
                        + ("the archive on the remote is kept as it was" if c["uploaded"] is not None
                           else "nothing uploaded") + " (retried next run)")
                    continue
                tools.pack(root, local)
                shutil.rmtree(long_path(root))
                size = os.path.getsize(local)
                tools.upload(local, archive)
            finally:
                shutil.rmtree(long_path(root), ignore_errors=True)
                shutil.rmtree(root + ".partial", ignore_errors=True)
                shutil.rmtree(long_path(fetched), ignore_errors=True)
                if os.path.exists(local):
                    os.unlink(local)
            # a first upload with failures still goes up (the rest is safe) but stays due, so the next run retries it
            c.update(uploaded=fp, failed=[fid for fid, _ in failed], bytes=size, at=now())
            had_failures = had_failures or bool(failed)
            uploaded += 1
            log(f"[{i}/{len(todo)}] {name}: {written} files, {size / MB:.1f} MB, uploaded in {time.time() - t0:.0f} s"
                + (f"; {len(failed)} failed" if failed else ""))
        manifest.save()
        tools.upload(manifest.path, MANIFEST)
    shutil.rmtree(long_path(build), ignore_errors=True)
    left = len(stale) - len(todo)
    if not left:
        # archives that no chunk of the manifest names (left by a --force-new restart, or an upload's .partial):
        # a restore would bring back what they hold, so they go
        known = {chunk_name(c["n"]) + ".7z" for c in manifest.chunks}
        for n in sorted(tools.listing()):
            if n.startswith("chunk-") and (n.endswith(".partial") or n.endswith(".7z")) and n not in known:
                tools.delete_now(n)
                deleted += 1
                log(f"deleted {n} from the remote: no chunk of {MANIFEST} holds it")
    log(f"done: {uploaded} chunks uploaded, {deleted} deleted"
        + (f", {kept} kept as they were because files failed" if kept else "")
        + (f"; {left} left (run again)" if left else "")
        + ("" if left or kept else "; all up to date"))
    return 1 if had_failures else 0


def cmd_status(args):
    m = Manifest(args.work)
    if m.data is None:
        print(f"no {MANIFEST} in {args.work}: nothing uploaded yet")
        return 0
    chunks = m.chunks
    up = [c for c in chunks if c["uploaded"]]
    failed = [c for c in chunks if c.get("failed")]
    print(f"user {m.data['user_id']}: {len(chunks)} chunks, {sum(len(c['files']) for c in chunks)} files assigned; "
          f"{len(up)} uploaded, {sum(c.get('bytes', 0) for c in up) / MB / 1024:.2f} GB on the remote")
    last = max((c["at"] for c in up if c.get("at")), default=None)
    if last:
        print(f"last upload: {last}")
    for c in failed:
        print(f"  {chunk_name(c['n'])}: {len(c['failed'])} files failed (retried next run): {c['failed'][:10]}")
    print("(run with --dry-run to see what changed in Ente since)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="yandex_backup.py", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="upload every new or changed chunk")
    p.add_argument("backup", help="the backup bucket's root (holds objects/ and the decrypted config/)")
    p.add_argument("--remote", required=True, help="rclone destination, e.g. yandex:ente-photos")
    p.add_argument("--work", required=True, help="local folder: chunks.json and one chunk being built")
    p.add_argument("--objects", help="the encrypted objects folder (default BACKUP/objects)")
    p.add_argument("--objects-remote", metavar="REMOTE:PATH",
                   help="download each chunk's objects from this rclone path (e.g. backup:BUCKET/objects) in parallel, "
                        "instead of reading them one by one from a mounted --objects (much faster)")
    p.add_argument("--transfers", type=int, default=16, help="parallel downloads with --objects-remote (default 16)")
    p.add_argument("--db", help="the database export or dump, or a folder of them (default BACKUP/config)")
    p.add_argument("--user-id", type=int, help="only try this account (default: the one the password opens)")
    p.add_argument("--chunk-files", type=int, default=0,
                   help="also close a chunk at this many files (default 0: no limit, chunks close by size only)")
    p.add_argument("--chunk-mb", type=int, default=5120,
                   help="close a chunk at about this size (default 5120 MB = 5 GB); a bigger file gets a chunk of its own")
    p.add_argument("--max-chunks", type=int, default=0, help="upload at most this many chunks this run (default: all)")
    p.add_argument("--key-file", help="file whose first line is the archive password (default: $ARCHIVE_PASSWORD)")
    p.add_argument("--7z", dest="sevenzip", default="7z", help="the 7z binary (default 7z, and on Windows "
                   "C:\\Program Files\\7-Zip\\7z.exe when it is not in PATH; 7zz works too)")
    p.add_argument("--dry-run", action="store_true", help="list the chunks that would be uploaded; change nothing")
    p.add_argument("--force-new", action="store_true",
                   help="start a new chunks.json although the remote holds chunk archives (they get overwritten)")
    p = sub.add_parser("status", help="what the manifest says is on the remote")
    p.add_argument("--work", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "run" and (args.chunk_files < 0 or args.chunk_mb < 1 or args.max_chunks < 0 or args.transfers < 1):
        ap.error("--chunk-mb and --transfers must be positive, --chunk-files and --max-chunks not negative")
    try:
        return {"run": cmd_run, "status": cmd_status}[args.cmd](args)
    except RuntimeError as e:  # 7z or rclone failed: what is recorded stays right, the next run carries on
        log(f"ERROR: {e}")
        return 2
    except SystemExit as e:  # a refusal (sys.exit with a message): exit 2, since 1 means "some files failed"
        if isinstance(e.code, str):
            log(e.code)
            return 2
        raise
    finally:
        if getattr(args, "lock", None):
            args.lock.close()


if __name__ == "__main__":
    sys.exit(main())
