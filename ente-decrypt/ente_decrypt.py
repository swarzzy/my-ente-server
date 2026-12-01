#!/usr/bin/env python3
"""ente-decrypt - decrypt a whole Ente Photos library offline, from a backup made by ente-server/ente-backup.sh.

No Ente server, Docker, Postgres server or S3 credentials: it reads the backup as plain files (mount the buckets with
`rclone mount --read-only`, or copy them) and writes the photos and videos, decrypted, to OUT/<Album>/<name>.

  ente_decrypt.py run BACKUP --out OUT [--batch N] [--dry-run]   decrypt the next N files (all by default)
  ente_decrypt.py status BACKUP --out OUT                         how many are done, failed and left
  ente_decrypt.py verify --out OUT                                re-hash every decrypted file against the log

BACKUP is the backup bucket's root, as mounted: BACKUP/objects holds the encrypted photo objects (the backup's copy of the
photo bucket). The database export is read from BACKUP/config, which must show the DECRYPTED config/ folder (mount
`backup-crypt:` there, or pass --db). --objects and --db point elsewhere. The database is either the plain export the
backup writes (ente_tables-DATE.sql.gz) or a full dump (ente_db-DATE.dump, needs pg_restore); a folder means the newest one.

The Ente password comes from ENTE_PASSWORD or a prompt. It is never stored, and no key is ever written anywhere.

Each file is decrypted once, then copied into every album that holds it; files in no album go to OUT/Uncategorized. A
live photo becomes NAME.<image ext> and NAME.<video ext>. File times are set to the photo's date. Progress is an append-only
log, OUT/state.jsonl, one line per file: an interrupted run resumes where it stopped and a finished file is never redone.
Files whose object is missing or unreadable are logged as failed and retried on the next run.

Needs Python 3.8+ and PyNaCl (pip install pynacl).
"""
import argparse
import base64
import binascii
import getpass
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
import zlib
from datetime import datetime, timezone

try:
    import nacl.bindings as sodium
    import nacl.exceptions
    import nacl.pwhash.argon2id
    import nacl.secret
except ImportError:  # pragma: no cover
    sys.exit("ente-decrypt needs PyNaCl: pip install pynacl")

CHUNK = 4 * 1024 * 1024  # Ente's streamEncryptionChunkSize (plaintext bytes per secretstream chunk)
ENC_CHUNK = CHUNK + sodium.crypto_secretstream_xchacha20poly1305_ABYTES
HEADER_BYTES = sodium.crypto_secretstream_xchacha20poly1305_HEADERBYTES
TAG_FINAL = sodium.crypto_secretstream_xchacha20poly1305_TAG_FINAL
TABLES = ("key_attributes", "collections", "collection_files", "files", "object_keys")
LOG_NAME = "state.jsonl"
UNCATEGORIZED = "Uncategorized"
READ_TRIES = 5  # a flaky mount: this many tries per file, 1, 2, 4, 8 s apart
FILE_TYPE_LIVE = 2


class Failed(Exception):
    """This file cannot be decrypted (missing object, bad data); the run goes on with the next one."""


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ crypto

def b64(s):
    """Ente stores keys as standard base64 (libsodium ORIGINAL); accept URL-safe and missing padding too."""
    if s is None:
        raise ValueError("missing value")
    s = s.strip()
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s, validate=True)
    except binascii.Error:
        return base64.urlsafe_b64decode(s)


def box_open(ciphertext_b64, nonce_b64, key):
    return nacl.secret.SecretBox(key).decrypt(b64(ciphertext_b64), b64(nonce_b64))


class Stream:
    """secretstream_xchacha20poly1305 decryption, one chunk at a time."""

    def __init__(self, header, key):
        if len(header) != HEADER_BYTES:
            raise ValueError("bad decryption header")
        self.state = sodium.crypto_secretstream_xchacha20poly1305_state()
        sodium.crypto_secretstream_xchacha20poly1305_init_pull(self.state, header, key)

    def pull(self, chunk):
        msg, tag = sodium.crypto_secretstream_xchacha20poly1305_pull(self.state, chunk, None)
        return msg, tag


def stream_open_blob(data_b64, header_b64, key):
    """Ente's encrypted metadata: one secretstream chunk."""
    msg, tag = Stream(b64(header_b64), key).pull(b64(data_b64))
    if tag != TAG_FINAL:
        raise ValueError("metadata is not a complete stream")
    return msg


def derive_kek(password, ka):
    return nacl.pwhash.argon2id.kdf(32, password.encode(), b64(ka["kek_salt"]),
                                    opslimit=int(ka["ops_limit"]), memlimit=int(ka["mem_limit"]))


# ------------------------------------------------------------------ database

COPY_RE = re.compile(r'^COPY (?:"?[\w]+"?\.)?"?(\w+)"? \((.*)\) FROM stdin;$')
ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\"}
ESC_RE = re.compile(r"\\(x[0-9a-fA-F]{1,2}|[0-7]{1,3}|.)")


def copy_unescape(field):
    """One field of Postgres COPY text format (None for \\N)."""
    if field == "\\N":
        return None
    if "\\" not in field:
        return field

    def sub(m):
        e = m.group(1)
        if e[0] == "x" and len(e) > 1:
            return chr(int(e[1:], 16))
        if e[0] in "01234567":
            return chr(int(e, 8))
        return ESCAPES.get(e, e)
    return ESC_RE.sub(sub, field)


# Only what decryption needs is kept, so that a big files table stays small in memory.
KEEP = {
    "key_attributes": ("user_id", "kek_salt", "encrypted_key", "key_decryption_nonce", "encrypted_secret_key",
                       "secret_key_decryption_nonce", "mem_limit", "ops_limit"),
    "collections": ("collection_id", "owner_id", "encrypted_key", "key_decryption_nonce", "name", "encrypted_name",
                    "name_decryption_nonce", "type", "is_deleted"),
    "collection_files": ("collection_id", "file_id", "encrypted_key", "key_decryption_nonce", "is_deleted"),
    "files": ("file_id", "owner_id", "file_decryption_header", "metadata_decryption_header", "encrypted_metadata",
              "pub_magic_metadata"),
    "object_keys": ("file_id", "o_type", "object_key", "size", "is_deleted"),
}


def parse_copy(lines):
    """{table: [row dict]} from pg_dump's plain output (COPY ... FROM stdin blocks), for the tables in TABLES."""
    out = {t: [] for t in TABLES}
    table = cols = None
    for line in lines:
        line = line.rstrip("\n")
        if table is None:
            m = COPY_RE.match(line)
            if m and m.group(1) in out:
                table = m.group(1)
                names = [c.strip().strip('"') for c in m.group(2).split(",")]
                cols = [(i, n) for i, n in enumerate(names) if n in KEEP[table]]
            continue
        if line == "\\.":
            table = None
            continue
        parts = line.split("\t")
        out[table].append({n: copy_unescape(parts[i]) for i, n in cols})
    return out


def find_db(path):
    """The database file to read: PATH itself, or in a folder the newest export, else the newest full dump."""
    if os.path.isfile(path):
        return path
    if not os.path.isdir(path):
        sys.exit(f"no database at {path} (mount the decrypted config/ folder, backup-crypt:, there or pass --db)")
    names = sorted(os.listdir(path))
    for pattern in (r"^ente_tables-.*\.sql\.gz$", r"^ente_db-.*\.dump$", r"^.*\.sql(\.gz)?$"):
        hits = [n for n in names if re.match(pattern, n)]
        if hits:
            return os.path.join(path, hits[-1])
    sys.exit(f"no ente_tables-*.sql.gz or ente_db-*.dump in {path} (is it the DECRYPTED config folder?)")


def load_db(path):
    path = find_db(path)
    log(f"reading the database from {path}")
    if path.endswith(".dump"):
        if not shutil.which("pg_restore"):
            sys.exit(f"{path} is a custom-format dump: it needs pg_restore (the postgresql-client package)")
        cmd = ["pg_restore", "--data-only", "-f", "-"] + [a for t in TABLES for a in ("-t", t)] + [path]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, encoding="utf-8", errors="surrogateescape") as p:
            db = parse_copy(p.stdout)
        if p.returncode:
            sys.exit(f"pg_restore failed on {path} (exit {p.returncode})")
    else:
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8", errors="surrogateescape") as f:
            db = parse_copy(f)
    if not db["key_attributes"] or not db["files"]:
        sys.exit(f"{path} has no key_attributes or files rows: not an Ente database export")
    return db


# ------------------------------------------------------------------ the library

def is_true(v):
    return v in ("t", "true", True)


WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def safe_name(name, fallback):
    """A file or folder name that is valid everywhere: no slashes or control characters, not too long."""
    name = re.sub(r'[\x00-\x1f\x7f/\\<>:"|?*]', "_", name or "").strip().rstrip(". ")
    if name in ("", ".", ".."):
        name = fallback
    if name.split(".")[0].upper() in WINDOWS_RESERVED:  # CON, NUL.jpg, ...: Windows cannot create these
        name = "_" + name
    while len(name.encode("utf-8")) > 200:
        stem, ext = os.path.splitext(name)
        name = (stem[:-1] + ext) if len(stem) > 1 else name[:-1]
    return name


class Library:
    """One user's albums and files, keys unlocked. Nothing here touches the disk."""

    def __init__(self, db, password, user_id=None):
        self.db = db
        self.user_id, master = self.unlock(password, user_id)
        self.albums = {}        # collection_id -> folder name
        coll_keys = {}
        for c in sorted(db["collections"], key=lambda c: int(c["collection_id"])):
            if int(c["owner_id"]) != self.user_id or is_true(c["is_deleted"]):
                continue
            cid = int(c["collection_id"])
            try:
                coll_keys[cid] = box_open(c["encrypted_key"], c["key_decryption_nonce"], master)
            except Exception:
                log(f"WARNING: cannot open the key of album {cid}; skipping it")
                continue
            self.albums[cid] = self.album_name(c, coll_keys[cid])
        self.dedupe_albums()
        self.file_keys = {}     # file_id -> key
        self.file_albums = {}   # file_id -> [collection_id]
        self.bad_keys = set()   # file IDs whose key opened in none of their albums
        for cf in db["collection_files"]:
            cid = int(cf["collection_id"])
            if cid not in coll_keys or is_true(cf["is_deleted"]):
                continue
            fid = int(cf["file_id"])
            self.file_albums.setdefault(fid, []).append(cid)
            if fid not in self.file_keys:
                try:
                    self.file_keys[fid] = box_open(cf["encrypted_key"], cf["key_decryption_nonce"], coll_keys[cid])
                    self.bad_keys.discard(fid)
                except Exception:
                    self.bad_keys.add(fid)  # another album's copy of the key may still open
        if self.bad_keys:
            ids = sorted(self.bad_keys)
            log(f"WARNING: {len(ids)} file keys did not open (these files fail): "
                + ", ".join(map(str, ids[:20])) + (" ..." if len(ids) > 20 else ""))
        self.objects = {int(o["file_id"]): o["object_key"] for o in db["object_keys"]
                        if o["o_type"] == "file" and not is_true(o["is_deleted"])}
        self.files = {int(f["file_id"]): f for f in db["files"]
                      if int(f["file_id"]) in self.file_albums and f.get("file_decryption_header")}
        for fid in self.file_albums:
            self.file_albums[fid] = sorted(set(self.file_albums[fid]))

    def unlock(self, password, user_id):
        rows = [ka for ka in self.db["key_attributes"] if user_id is None or int(ka["user_id"]) == user_id]
        if not rows:
            sys.exit(f"no user {user_id} in key_attributes")
        for ka in rows:
            if not ka.get("mem_limit") or not ka.get("ops_limit"):
                continue
            log(f"deriving the key for user {ka['user_id']} (Argon2id, {int(ka['mem_limit']) >> 20} MiB)...")
            kek = derive_kek(password, ka)
            try:
                master = box_open(ka["encrypted_key"], ka["key_decryption_nonce"], kek)
            except nacl.exceptions.CryptoError:
                continue
            # the private key is not needed for owned albums, but opening it proves the master key is right
            box_open(ka["encrypted_secret_key"], ka["secret_key_decryption_nonce"], master)
            return int(ka["user_id"]), master
        sys.exit("wrong password (it opens no account in this backup)")

    @staticmethod
    def album_name(c, key):
        cid = int(c["collection_id"])
        if c.get("type") == "uncategorized":
            return UNCATEGORIZED
        name = None
        if c.get("encrypted_name"):
            try:
                name = box_open(c["encrypted_name"], c["name_decryption_nonce"], key).decode("utf-8", "replace")
            except Exception:
                log(f"WARNING: cannot decrypt the name of album {cid}")
        name = name or c.get("name")
        return safe_name(name, f"Album {cid}")

    def dedupe_albums(self):
        """Two albums with the same name get separate folders; the older album (lower ID) keeps the plain name, so a new
        album never takes an existing folder's name (renaming an album in Ente does send its later files to a new folder).
        A name starting with a dot or equal to the log's gets a leading "_": OUT/.partial and OUT/state.jsonl are ours."""
        seen = set()
        for cid in sorted(self.albums):
            name = self.albums[cid]
            if name.startswith(".") or name.lower() == LOG_NAME:
                name = "_" + name
            if name.lower() in seen:
                name = f"{name} ({cid})"
            seen.add(name.lower())
            self.albums[cid] = name

    def folders(self, fid):
        return [self.albums[c] for c in self.file_albums[fid]]

    def metadata(self, fid):
        """title, date (Unix seconds or None), file type, hash: Ente's metadata with the user's edits applied."""
        f, key = self.files[fid], self.file_keys[fid]
        md = json.loads(stream_open_blob(f["encrypted_metadata"], f["metadata_decryption_header"], key))
        pub, warnings = {}, []
        if f.get("pub_magic_metadata"):
            try:
                mm = json.loads(f["pub_magic_metadata"])
                if mm and mm.get("data"):
                    pub = json.loads(stream_open_blob(mm["data"], mm["header"], key))
            except Exception:
                warnings.append("edited name and date unreadable; used the original ones")
                log(f"WARNING: file {fid}: cannot read its edited name and date; using the original ones")
        title = pub.get("editedName") or md.get("title") or ""
        when = pub.get("editedTime") or md.get("creationTime") or md.get("modificationTime")
        return {
            "title": safe_name(title, f"file_{fid}"),
            "time": when / 1e6 if isinstance(when, (int, float)) and when > 0 else None,
            "type": md.get("fileType", 0),
            "hash": md.get("hash"),
            "image_hash": md.get("imageHash"),
            "video_hash": md.get("videoHash"),
            "warnings": warnings,
        }


# ------------------------------------------------------------------ output

class StateLog:
    """OUT/state.jsonl: a header line, then one line per file event (pending, ok, failed). The last line for a file wins."""

    def __init__(self, out):
        self.path = os.path.join(out, LOG_NAME)
        self.header = None
        self.last = {}
        self.torn = False  # the log ends mid-line (a crash during a write): the next append starts a new line first
        if os.path.exists(self.path):
            with open(self.path, "rb") as f:
                f.seek(0, os.SEEK_END)
                if f.tell():
                    f.seek(-1, os.SEEK_END)
                    self.torn = f.read(1) != b"\n"
            with open(self.path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        # only the last line can be torn (a crash mid-write); anything else is damage
                        log(f"WARNING: {self.path}:{n} is not valid JSON; ignored")
                        continue
                    if e.get("type") == "header":
                        self.header = e
                    elif "file_id" in e:
                        self.last[int(e["file_id"])] = e

    def done(self):
        return {fid for fid, e in self.last.items() if e["status"] == "ok"}

    def append(self, entry):
        data = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
        if self.torn:
            data = "\n" + data
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        self.torn = False

    def start(self, user_id):
        if self.header is None:
            self.header = {"type": "header", "version": 1, "user_id": user_id,
                           "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            self.append(self.header)
        elif self.header.get("user_id") != user_id:
            sys.exit(f"{self.path} belongs to user {self.header.get('user_id')}, this password opens user {user_id}: "
                     "use another --out")


class Names:
    """Free names in each folder (case-insensitive: the output may land on macOS or Windows), counting what is on disk and
    every name the log has handed out."""

    def __init__(self, out, state):
        self.out = out
        self.taken = {}
        for e in state.last.values():
            for p in e.get("paths", []):
                self._folder(os.path.dirname(p)).add(os.path.basename(p).lower())

    def _folder(self, folder):
        if folder not in self.taken:
            d = os.path.join(self.out, folder)
            self.taken[folder] = {n.lower() for n in os.listdir(d)} if os.path.isdir(d) else set()
        return self.taken[folder]

    def claim(self, folder, stem, exts):
        """One stem for all EXTS (a live photo's image and video share it): NAME.ext, else NAME (1).ext, ..."""
        taken = self._folder(folder)
        n = 0
        while True:
            s = stem if n == 0 else f"{stem} ({n})"
            names = [s + e for e in exts]
            if not any(x.lower() in taken for x in names):
                taken.update(x.lower() for x in names)
                return [os.path.join(folder, x) for x in names]
            n += 1


def fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def copy_synced(src, dst):
    """Copy SRC to DST and flush it to disk through the writing handle (Windows refuses fsync on a read-only one)."""
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        shutil.copyfileobj(fin, fout, CHUNK)
        fout.flush()
        os.fsync(fout.fileno())


def tmp_of(path):
    return os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".tmp")


def decrypt_object(src, header, key, dst):
    """Stream-decrypt SRC into DST. Returns (sha256, blake2b-512) of the plaintext. OSError: retry; Failed: give up."""
    sha, blake = hashlib.sha256(), hashlib.blake2b(digest_size=64)
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        try:
            stream = Stream(header, key)
        except Exception as e:
            raise Failed(f"bad file decryption header: {e}") from None
        tag = None
        while True:
            chunk = fin.read(ENC_CHUNK)
            if not chunk:
                break
            if tag == TAG_FINAL:
                raise Failed("data after the end of the stream")
            try:
                msg, tag = stream.pull(chunk)
            except Exception as e:
                raise Failed(f"decryption failed (damaged object?): {e.__class__.__name__}") from None
            sha.update(msg)
            blake.update(msg)
            fout.write(msg)
        if tag != TAG_FINAL:
            raise Failed("the object is cut short (no final chunk)")
        fout.flush()
        os.fsync(fout.fileno())
    return sha.hexdigest(), blake.digest()


def hash_check(expected_b64, blake):
    """'match', 'mismatch' or 'absent': the plaintext against the hash the uploading app stored in the metadata."""
    if not expected_b64:
        return "absent"
    try:
        return "match" if b64(expected_b64) == blake else "mismatch"
    except Exception:
        return "absent"


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


class Decryptor:
    """One file at a time: decrypt into OUT/.partial, check it, claim its names, log 'pending', move it into place
    (copies for the other albums), and hand back the 'ok' entry. A crash leaves at worst a pending entry, whose names
    the retry reuses, and leftovers in .partial, which the next run clears."""

    def __init__(self, lib, objects, out, state, names):
        self.lib, self.objects, self.out, self.state, self.names = lib, objects, out, state, names
        self.partial = os.path.join(out, ".partial")

    def clear_partial(self):
        shutil.rmtree(self.partial, ignore_errors=True)

    def run_one(self, fid, dry_run=False):
        lib = self.lib
        if fid not in lib.file_keys:
            return {"file_id": fid, "status": "failed", "error": "file key did not open"}
        try:
            md = lib.metadata(fid)
        except Exception as e:
            return {"file_id": fid, "status": "failed", "error": f"metadata: {e.__class__.__name__}: {e}"}
        live = md["type"] == FILE_TYPE_LIVE
        if dry_run:
            exts = [".<image>", ".<video>"] if live else [os.path.splitext(md["title"])[1]]
            stem = os.path.splitext(md["title"])[0]
            return {"file_id": fid, "status": "dry-run", "live": live,
                    "paths": [os.path.join(f, stem + e) for f in lib.folders(fid) for e in exts]}
        if fid not in lib.objects:
            return {"file_id": fid, "status": "failed", "error": "no object key in the database"}
        os.makedirs(self.partial, exist_ok=True)
        tmps = []
        try:
            parts, checks = self._decrypt_with_retries(fid, md, tmps)
            return self._place(fid, md, parts, checks, tmps)
        except Failed as e:
            return {"file_id": fid, "status": "failed", "error": str(e)}
        finally:
            for t in tmps:
                if os.path.exists(t):
                    os.unlink(t)

    def _decrypt_with_retries(self, fid, md, tmps):
        src = os.path.join(self.objects, self.lib.objects[fid])
        try:
            header = b64(self.lib.files[fid]["file_decryption_header"])
        except (ValueError, binascii.Error):
            raise Failed("bad file decryption header in the database") from None
        main = os.path.join(self.partial, str(fid))
        for attempt in range(READ_TRIES):
            try:
                tmps.append(main)
                sha, blake = decrypt_object(src, header, self.lib.file_keys[fid], main)
                break
            except FileNotFoundError:
                raise Failed(f"object missing from the backup: {self.lib.objects[fid]}") from None
            except OSError as e:
                if attempt == READ_TRIES - 1:
                    raise Failed(f"read failed {READ_TRIES} times: {e}") from None
                log(f"  file {fid}: {e}; retrying in {2 ** attempt} s")
                time.sleep(2 ** attempt)
        if md["type"] == FILE_TYPE_LIVE:
            parts, checks = self._unzip_live(main, md, tmps)
        else:
            parts = [(main, sha, os.path.splitext(md["title"])[1])]
            checks = {"ente_hash": hash_check(md["hash"], blake)}
        if "mismatch" in checks.values():
            raise Failed(f"content does not match the hash the app stored at upload ({checks})")
        return parts, checks

    def _unzip_live(self, zip_tmp, md, tmps):
        """A live photo object is a zip of image.EXT and video.EXT. Returns [(tmp, sha256, ext)], image first."""
        try:
            z = zipfile.ZipFile(zip_tmp)
        except zipfile.BadZipFile:
            raise Failed("live photo is not a zip") from None
        parts, blakes = [], []
        with z:
            found = {}
            for info in z.infolist():
                m = re.match(r"^(image|video)(\.[A-Za-z0-9]{1,16})?$", info.filename)
                if m and not info.is_dir():
                    found[m.group(1)] = (info, m.group(2) or "")
            if set(found) != {"image", "video"}:
                raise Failed("live photo zip without one image and one video")
            for kind in ("image", "video"):
                info, ext = found[kind]
                t = zip_tmp + "." + kind
                tmps.append(t)
                sha, blake = hashlib.sha256(), hashlib.blake2b(digest_size=64)
                try:
                    with z.open(info) as fin, open(t, "wb") as fout:
                        for b in iter(lambda: fin.read(CHUNK), b""):
                            sha.update(b)
                            blake.update(b)
                            fout.write(b)
                        fout.flush()
                        os.fsync(fout.fileno())
                except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError) as e:
                    raise Failed(f"live photo zip unreadable ({kind}): {e.__class__.__name__}: {e}") from None
                parts.append((t, sha.hexdigest(), ext))
                blakes.append(blake.digest())
        # Ente stores imageHash and videoHash, and hash = imageHash:videoHash
        ih, vh = md["image_hash"], md["video_hash"]
        if (not ih or not vh) and md["hash"] and ":" in md["hash"]:
            ih, vh = md["hash"].split(":", 1)
        return parts, {"ente_hash_image": hash_check(ih, blakes[0]), "ente_hash_video": hash_check(vh, blakes[1])}

    def _plan(self, fid, md, exts):
        """Relative output paths: the names the log handed out before (a file resumed after a crash keeps them), else new
        ones. One path per album and part; a live photo's image and video share a stem."""
        prev = self.state.last.get(fid)
        folders = self.lib.folders(fid)
        if prev and prev.get("status") == "pending" and len(prev.get("paths", [])) == len(folders) * len(exts):
            return prev["paths"]
        stem = os.path.splitext(md["title"])[0]
        return [p for f in folders for p in self.names.claim(f, stem, exts)]

    def _place(self, fid, md, parts, checks, tmps):
        paths = self._plan(fid, md, [p[2] for p in parts])
        live = md["type"] == FILE_TYPE_LIVE
        self.state.append({"file_id": fid, "status": "pending", "paths": paths, "live": live})
        n = len(parts)
        for rel in paths:
            os.makedirs(os.path.join(self.out, os.path.dirname(rel)), exist_ok=True)
        # the copies for the other albums first, from the decrypted parts; then the parts themselves move into place
        moves = []
        for i, rel in enumerate(paths[n:]):
            src = parts[i % n][0]
            dst = os.path.join(self.out, rel)
            t = tmp_of(dst)
            tmps.append(t)
            copy_synced(src, t)
            moves.append((t, dst))
        moves += [(parts[i][0], os.path.join(self.out, paths[i])) for i in range(n)]
        for t, dst in moves:
            if md["time"]:
                os.utime(t, (md["time"], md["time"]))
            os.replace(t, dst)
        for d in {os.path.dirname(dst) for _, dst in moves}:
            fsync_dir(d)
        sha = {rel: parts[i % n][1] for i, rel in enumerate(paths)}
        entry = {"file_id": fid, "status": "ok", "paths": paths, "live": live, "sha256": sha, **checks}
        if md["warnings"]:
            entry["warnings"] = md["warnings"]
        return entry


# ------------------------------------------------------------------ commands

def get_password():
    pw = os.environ.get("ENTE_PASSWORD")
    if pw:
        return pw
    if not sys.stdin.isatty():
        sys.exit("no password: set ENTE_PASSWORD or run it in a terminal")
    return getpass.getpass("Ente password: ")


def paths_from(args):
    objects = args.objects or os.path.join(args.backup, "objects")
    db = args.db or os.path.join(args.backup, "config")
    if not os.path.isdir(objects):
        sys.exit(f"no objects folder at {objects} (BACKUP is the backup bucket's root, or pass --objects)")
    return objects, db


def pending_order(lib, state):
    """Files still to do: never tried first, by file ID, then the ones that failed before (so a bad object does not
    block every batch). A file left 'pending' by a crash counts as never tried."""
    done, todo, retry = state.done(), [], []
    for fid in sorted(lib.files):
        if fid in done:
            continue
        (retry if state.last.get(fid, {}).get("status") == "failed" else todo).append(fid)
    return todo + retry


def cmd_run(args):
    objects, db_path = paths_from(args)
    db = load_db(db_path)
    lib = Library(db, get_password(), args.user_id)
    os.makedirs(args.out, exist_ok=True)
    state = StateLog(args.out)
    if not args.dry_run:
        state.start(lib.user_id)
    elif state.header and state.header.get("user_id") != lib.user_id:
        sys.exit(f"{state.path} belongs to another user")
    order = pending_order(lib, state)
    batch = order[:args.batch] if args.batch else order
    log(f"user {lib.user_id}: {len(lib.albums)} albums, {len(lib.files)} files; {len(state.done())} done, "
        f"{len(order)} to do; this run: {len(batch)}")
    names = Names(args.out, state)
    dec = Decryptor(lib, objects, args.out, state, names)
    if not args.dry_run:
        dec.clear_partial()
    ok = failed = warned = 0
    for n, fid in enumerate(batch, 1):
        r = dec.run_one(fid, dry_run=args.dry_run)
        if args.dry_run:
            print(f"{fid}\t" + "\t".join(r.get("paths", [r.get("error", "")])))
            continue
        state.append(r)
        if r["status"] == "ok":
            ok += 1
            warned += bool(r.get("warnings"))
            log(f"[{n}/{len(batch)}] {fid} -> {r['paths'][0]}" + (f" (+{len(r['paths']) - 1})" if len(r["paths"]) > 1 else ""))
        else:
            failed += 1
            log(f"[{n}/{len(batch)}] {fid} FAILED: {r['error']}")
    if args.dry_run:
        return 0
    try:
        os.rmdir(dec.partial)  # empty after a clean run; a crash's leftovers are cleared by the next run
    except OSError:
        pass
    left = len(order) - ok
    log(f"this run: {ok} decrypted ({warned} with warnings, see status), {failed} failed; {left} left"
        + (" (run again)" if left else ""))
    return 1 if failed else 0


def cmd_status(args):
    state = StateLog(args.out)
    last = state.last.values()
    ok = sum(1 for e in last if e["status"] == "ok")
    failed = [e for e in last if e["status"] == "failed"]
    print(f"done: {ok}  failed: {len(failed)}  outputs: {sum(len(e.get('paths', [])) for e in last if e['status'] == 'ok')}")
    if args.backup and state.header:
        _, db_path = paths_from(args)
        db = load_db(db_path)
        uid = state.header["user_id"]
        mine = {int(c["collection_id"]) for c in db["collections"]
                if int(c["owner_id"]) == uid and not is_true(c["is_deleted"])}
        fids = {int(cf["file_id"]) for cf in db["collection_files"]
                if int(cf["collection_id"]) in mine and not is_true(cf["is_deleted"])}
        fids &= {int(f["file_id"]) for f in db["files"] if f.get("file_decryption_header")}
        print(f"in the backup: {len(fids)} files; left: {len(fids - state.done())}")
    for e in failed[:20]:
        print(f"  failed {e['file_id']}: {e.get('error')}")
    if len(failed) > 20:
        print(f"  ... and {len(failed) - 20} more")
    warned = [e for e in last if e["status"] == "ok" and e.get("warnings")]
    if warned:
        print(f"done with warnings: {len(warned)}")
        for e in warned[:20]:
            print(f"  {e['file_id']} {e['paths'][0]}: {'; '.join(e['warnings'])}")
        if len(warned) > 20:
            print(f"  ... and {len(warned) - 20} more")
    return 0


def cmd_verify(args):
    state = StateLog(args.out)
    checked = bad = 0
    for e in state.last.values():
        if e["status"] != "ok":
            continue
        for rel, want in e.get("sha256", {}).items():
            p = os.path.join(args.out, rel)
            checked += 1
            if not os.path.exists(p):
                bad += 1
                print(f"MISSING  {rel}")
            elif file_sha256(p) != want:
                bad += 1
                print(f"CHANGED  {rel}")
    print(f"verified {checked} files: {bad} problem(s)")
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ente_decrypt.py", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, backup_required=True):
        if backup_required:
            p.add_argument("backup", help="the backup bucket's root (holds objects/ and the decrypted config/)")
        else:
            p.add_argument("backup", nargs="?", help="the backup, to also count the files left")
        p.add_argument("--out", required=True, help="output folder (holds state.jsonl)")
        p.add_argument("--objects", help="the encrypted objects folder (default BACKUP/objects)")
        p.add_argument("--db", help="the database export or dump, or a folder of them (default BACKUP/config)")

    p = sub.add_parser("run", help="decrypt the next batch")
    common(p)
    p.add_argument("--batch", type=int, default=0, help="at most this many files (default: all)")
    p.add_argument("--user-id", type=int, help="only try this account (default: the one the password opens)")
    p.add_argument("--dry-run", action="store_true", help="list what the batch would write; write nothing")
    p = sub.add_parser("status", help="progress from the log")
    common(p, backup_required=False)
    p = sub.add_parser("verify", help="re-hash every decrypted file against the log")
    p.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "run" and args.batch < 0:
        ap.error("--batch must be positive")
    return {"run": cmd_run, "status": cmd_status, "verify": cmd_verify}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
