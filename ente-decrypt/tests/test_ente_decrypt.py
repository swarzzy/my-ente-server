"""Tests for ente_decrypt.py on a synthetic backup encrypted the way the Ente apps do it (Argon2id KEK, secretbox key chain,
secretstream files and metadata, live photos as an image+video zip). Needs PyNaCl. Run: python3 -m unittest discover -s tests
"""
import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import ente_decrypt as ed  # noqa: E402
import nacl.bindings as sodium  # noqa: E402
import nacl.pwhash.argon2id  # noqa: E402
import nacl.secret  # noqa: E402
import nacl.utils  # noqa: E402

PASSWORD = "correct horse battery staple"
OPS, MEM = 1, 8 * 1024 * 1024  # cheap Argon2id for tests; real accounts use what key_attributes says


def b64(b):
    return base64.b64encode(b).decode()


def box(data, key):
    nonce = nacl.utils.random(24)
    return b64(nacl.secret.SecretBox(key).encrypt(data, nonce).ciphertext), b64(nonce)


def stream_encrypt(data, key, chunk=ed.CHUNK):
    state = sodium.crypto_secretstream_xchacha20poly1305_state()
    header = sodium.crypto_secretstream_xchacha20poly1305_init_push(state, key)
    out, i = [], 0
    while True:
        piece = data[i:i + chunk]
        i += chunk
        final = i >= len(data)
        tag = ed.TAG_FINAL if final else sodium.crypto_secretstream_xchacha20poly1305_TAG_MESSAGE
        out.append(sodium.crypto_secretstream_xchacha20poly1305_push(state, piece, None, tag))
        if final:
            return header, b"".join(out)


def ente_hash(data):
    return b64(hashlib.blake2b(data, digest_size=64).digest())


def copy_field(v):
    if v is None:
        return "\\N"
    if isinstance(v, bool):
        return "t" if v else "f"
    return str(v).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


class FakeBackup:
    """A backup folder: objects/<key> and config/ente_tables-DATE.sql.gz, for one or more users."""

    def __init__(self, root):
        self.root = root
        self.rows = {t: [] for t in ed.TABLES}
        self.cols = {}
        self.next_file = 100
        self.next_coll = 10
        os.makedirs(os.path.join(root, "objects"))
        os.makedirs(os.path.join(root, "config"))

    def add_user(self, uid, password):
        salt = nacl.utils.random(16)
        kek = nacl.pwhash.argon2id.kdf(32, password.encode(), salt, opslimit=OPS, memlimit=MEM)
        master = nacl.utils.random(32)
        ek, ekn = box(master, kek)
        sk, skn = box(nacl.utils.random(32), master)
        self.add("key_attributes", user_id=uid, kek_salt=b64(salt), kek_hash_bytes="\\x00", encrypted_key=ek,
                 key_decryption_nonce=ekn, public_key=b64(b"p" * 32), encrypted_secret_key=sk,
                 secret_key_decryption_nonce=skn, mem_limit=MEM, ops_limit=OPS)
        return master

    def add(self, table, **row):
        self.cols.setdefault(table, list(row))
        self.rows[table].append(row)

    def album(self, uid, master, name, ctype="album", deleted=False, plain_name=False):
        cid = self.next_coll
        self.next_coll += 1
        key = nacl.utils.random(32)
        ek, ekn = box(key, master)
        en, enn = box(name.encode(), key) if not plain_name else (None, None)
        self.add("collections", collection_id=cid, owner_id=uid, encrypted_key=ek, key_decryption_nonce=ekn,
                 name=name if plain_name else "", encrypted_name=en, name_decryption_nonce=enn, type=ctype,
                 attributes="{}", updation_time=1, is_deleted=deleted)
        return cid, key

    def file(self, uid, albums, data, title, ctime=1_600_000_000_000_000, ftype=0, edited=None, md_extra=None,
             store_object=True, deleted_in=()):
        fid = self.next_file
        self.next_file += 1
        key = nacl.utils.random(32)
        header, enc = stream_encrypt(data, key)
        okey = f"{uid}/obj-{fid}"
        if store_object:
            p = os.path.join(self.root, "objects", okey)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(enc)
        md = {"title": title, "creationTime": ctime, "modificationTime": ctime, "fileType": ftype}
        if ftype != ed.FILE_TYPE_LIVE:
            md["hash"] = ente_hash(data)
        md.update(md_extra or {})
        mh, menc = stream_encrypt(json.dumps(md).encode(), key)
        pub = None
        if edited:
            ph, penc = stream_encrypt(json.dumps(edited).encode(), key)
            pub = json.dumps({"version": 1, "count": len(edited), "data": b64(penc), "header": b64(ph)})
        self.add("files", file_id=fid, owner_id=uid, file_decryption_header=b64(header),
                 thumbnail_decryption_header=b64(b"t" * 24), metadata_decryption_header=b64(mh),
                 encrypted_metadata=b64(menc), magic_metadata=None, pub_magic_metadata=pub, updation_time=1)
        self.add("object_keys", file_id=fid, o_type="file", object_key=okey, size=len(enc), is_deleted=False)
        self.add("object_keys", file_id=fid, o_type="thumbnail", object_key=okey + "_thumb", size=1, is_deleted=False)
        for cid, ckey in albums:
            fk, fkn = box(key, ckey)
            self.add("collection_files", file_id=fid, collection_id=cid, encrypted_key=fk, key_decryption_nonce=fkn,
                     is_deleted=cid in deleted_in, updation_time=1)
        return fid

    def live(self, uid, albums, image, video, title, image_ext=".HEIC", video_ext=".MOV", mangle=None):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("image" + image_ext, image)
            z.writestr("video" + video_ext, video)
        data = mangle(buf.getvalue()) if mangle else buf.getvalue()
        return self.file(uid, albums, data, title, ftype=ed.FILE_TYPE_LIVE,
                         md_extra={"imageHash": ente_hash(image), "videoHash": ente_hash(video),
                                   "hash": ente_hash(image) + ":" + ente_hash(video)})

    def sql(self):
        out = ["-- PostgreSQL database dump", "SET statement_timeout = 0;", ""]
        for t in ed.TABLES:
            if t not in self.cols:
                continue
            cols = self.cols[t]
            out.append(f"COPY public.{t} ({', '.join(cols)}) FROM stdin;")
            for r in self.rows[t]:
                out.append("\t".join(copy_field(r.get(c)) for c in cols))
            out.append("\\.")
            out.append("")
        return "\n".join(out) + "\n"

    def write(self, name="ente_tables-2026-12-01.sql.gz"):
        with gzip.open(os.path.join(self.root, "config", name), "wt") as f:
            f.write(self.sql())


def run(*argv, password=PASSWORD):
    os.environ["ENTE_PASSWORD"] = password
    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        try:
            rc = ed.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 2
            err.write(str(e.code))
    return rc, out.getvalue(), err.getvalue()


def read(p):
    with open(p, "rb") as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bk = FakeBackup(os.path.join(self.tmp, "backup"))
        self.out = os.path.join(self.tmp, "out")
        self.master = self.bk.add_user(1, PASSWORD)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_ok(self, *extra):
        rc, out, err = run("run", self.bk.root, "--out", self.out, *extra)
        self.assertEqual(rc, 0, err)
        return err

    def outputs(self):
        """What the run wrote into OUT: everything but the log."""
        return sorted(n for n in os.listdir(self.out) if n != ed.LOG_NAME)

    def log(self):
        with open(os.path.join(self.out, ed.LOG_NAME)) as f:
            return [json.loads(x) for x in f if x.strip()]


class TestDecrypt(Base):
    def test_full_library(self):
        trip = self.bk.album(1, self.master, "Trip: Rome/2024")
        fam = self.bk.album(1, self.master, "Family")
        unc = self.bk.album(1, self.master, "", ctype="uncategorized")
        photo = os.urandom(1000)
        video = os.urandom(9 * 1024 * 1024 + 123)  # three secretstream chunks
        f1 = self.bk.file(1, [trip, fam], photo, "IMG_1.JPG", ctime=1_500_000_000_000_000)
        f2 = self.bk.file(1, [trip], video, "VID.mp4", ftype=1)
        f3 = self.bk.file(1, [unc], b"lonely", "a.png")
        img, mov = os.urandom(500), os.urandom(5 * 1024 * 1024)
        f4 = self.bk.live(1, [fam], img, mov, "IMG_9.HEIC")
        f5 = self.bk.file(1, [fam], b"renamed", "orig.jpg", edited={"editedName": "better.jpg",
                                                                     "editedTime": 1_400_000_000_000_000})
        self.bk.write()
        self.run_ok()
        o = self.out
        # flat: each file once, whatever albums hold it
        self.assertEqual(self.outputs(), ["IMG_1.JPG", "IMG_9.HEIC", "IMG_9.MOV", "VID.mp4", "a.png", "better.jpg"])
        self.assertEqual(read(f"{o}/IMG_1.JPG"), photo)
        self.assertEqual(os.path.getmtime(f"{o}/IMG_1.JPG"), 1_500_000_000)
        self.assertEqual(read(f"{o}/VID.mp4"), video)
        self.assertEqual(read(f"{o}/a.png"), b"lonely")
        self.assertEqual(read(f"{o}/IMG_9.HEIC"), img)
        self.assertEqual(read(f"{o}/IMG_9.MOV"), mov)
        self.assertEqual(read(f"{o}/better.jpg"), b"renamed")
        self.assertEqual(os.path.getmtime(f"{o}/better.jpg"), 1_400_000_000)
        entries = {e["file_id"]: e for e in self.log() if e.get("status") == "ok"}
        self.assertEqual(set(entries), {f1, f2, f3, f4, f5})
        self.assertEqual(entries[f1]["ente_hash"], "match")
        self.assertEqual(entries[f4]["ente_hash_image"], "match")
        self.assertEqual(entries[f4]["ente_hash_video"], "match")
        self.assertEqual(entries[f2]["sha256"]["VID.mp4"], hashlib.sha256(video).hexdigest())
        rc, out, _ = run("verify", "--out", o)
        self.assertEqual(rc, 0, out)
        log_text = read(os.path.join(o, ed.LOG_NAME)).decode()
        self.assertNotIn(b64(self.master), log_text)

    def test_batches_resume_and_never_redo(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(5)]
        self.bk.write()
        self.run_ok("--batch", "2")
        self.assertEqual(self.outputs(), ["p0.jpg", "p1.jpg"])
        os.utime(f"{self.out}/p0.jpg", (1, 1))  # marks it: a redo would reset the time
        self.run_ok("--batch", "2")
        self.run_ok("--batch", "2")
        self.assertEqual(self.outputs(), [f"p{i}.jpg" for i in range(5)])
        self.assertEqual(os.path.getmtime(f"{self.out}/p0.jpg"), 1)
        ok = [e["file_id"] for e in self.log() if e.get("status") == "ok"]
        self.assertEqual(ok, ids)  # in file ID order, each once
        err = self.run_ok()
        self.assertIn("this run: 0", err)
        rc, out, _ = run("status", self.bk.root, "--out", self.out)
        self.assertIn("done: 5  failed: 0", out)
        self.assertIn("left: 0", out)

    def test_duplicate_names(self):
        a = self.bk.album(1, self.master, "A")
        b = self.bk.album(1, self.master, "B")
        self.bk.file(1, [a], b"one", "x.jpg")
        self.bk.file(1, [a], b"two", "X.JPG")  # the same name on a case-insensitive disk
        self.bk.file(1, [b], b"three", "x.jpg")
        self.bk.live(1, [b], b"i", b"v", "x.HEIC", image_ext=".jpg")  # its image would be x.jpg too
        self.bk.write()
        self.run_ok("--batch", "1")
        self.run_ok()
        self.assertEqual(read(f"{self.out}/x.jpg"), b"one")
        self.assertEqual(read(f"{self.out}/X (1).JPG"), b"two")
        self.assertEqual(read(f"{self.out}/x (2).jpg"), b"three")
        self.assertEqual(read(f"{self.out}/x (3).jpg"), b"i")
        self.assertEqual(read(f"{self.out}/x (3).MOV"), b"v")

    def test_missing_object_fails_only_that_file_and_is_retried(self):
        a = self.bk.album(1, self.master, "A")
        bad = self.bk.file(1, [a], b"gone", "gone.jpg", store_object=False)
        self.bk.file(1, [a], b"fine", "fine.jpg")
        self.bk.write()
        rc, _, err = run("run", self.bk.root, "--out", self.out)
        self.assertEqual(rc, 1)
        self.assertIn("object missing", err)
        self.assertEqual(read(f"{self.out}/fine.jpg"), b"fine")
        rc, out, _ = run("status", "--out", self.out)
        self.assertIn("failed: 1", out)
        # the object turns up (a re-mounted backup): the next run gets it. Encrypted afresh with the file key the DB holds
        row = next(r for r in self.bk.rows["object_keys"] if r["file_id"] == bad and r["o_type"] == "file")
        ckey = a[1]
        cf = next(r for r in self.bk.rows["collection_files"] if r["file_id"] == bad)
        key = ed.box_open(cf["encrypted_key"], cf["key_decryption_nonce"], ckey)
        header, enc = stream_encrypt(b"gone", key)
        frow = next(r for r in self.bk.rows["files"] if r["file_id"] == bad)
        frow["file_decryption_header"] = b64(header)
        self.bk.write()
        with open(os.path.join(self.bk.root, "objects", row["object_key"]), "wb") as f:
            f.write(enc)
        self.run_ok()
        self.assertEqual(read(f"{self.out}/gone.jpg"), b"gone")

    def test_corrupt_object_fails(self):
        a = self.bk.album(1, self.master, "A")
        fid = self.bk.file(1, [a], os.urandom(100), "c.jpg")
        self.bk.write()
        okey = next(r["object_key"] for r in self.bk.rows["object_keys"] if r["file_id"] == fid)
        p = os.path.join(self.bk.root, "objects", okey)
        data = bytearray(read(p))
        data[10] ^= 1
        with open(p, "wb") as f:
            f.write(data)
        rc, _, err = run("run", self.bk.root, "--out", self.out)
        self.assertEqual(rc, 1)
        self.assertIn("decryption failed", err)
        self.assertFalse(os.path.exists(f"{self.out}/c.jpg"))

    def test_truncated_object_fails(self):
        a = self.bk.album(1, self.master, "A")
        fid = self.bk.file(1, [a], os.urandom(5 * 1024 * 1024), "big.jpg")
        self.bk.write()
        okey = next(r["object_key"] for r in self.bk.rows["object_keys"] if r["file_id"] == fid)
        p = os.path.join(self.bk.root, "objects", okey)
        with open(p, "r+b") as f:
            f.truncate(ed.ENC_CHUNK)  # the first chunk only
        rc, _, err = run("run", self.bk.root, "--out", self.out)
        self.assertEqual(rc, 1)
        self.assertIn("cut short", err)

    def test_crash_after_pending_reuses_names(self):
        a = self.bk.album(1, self.master, "A")
        fid = self.bk.file(1, [a], b"data", "p.jpg")
        self.bk.write()
        os.makedirs(self.out)
        st = ed.StateLog(self.out)
        st.start(1)
        st.append({"file_id": fid, "status": "pending", "paths": ["p.jpg"], "live": False})
        with open(f"{self.out}/p.jpg", "wb") as f:  # renamed into place, then the crash, before the "ok" line
            f.write(b"data")
        os.makedirs(f"{self.out}/.partial")
        with open(f"{self.out}/.partial/{fid}", "wb") as f:
            f.write(b"leftover")
        self.run_ok()
        self.assertEqual(self.outputs(), ["p.jpg"])  # no "p (1).jpg"
        self.assertFalse(os.path.exists(f"{self.out}/.partial"))  # leftovers cleared, the empty folder removed

    def test_deleted_things_are_skipped(self):
        a = self.bk.album(1, self.master, "A")
        gone = self.bk.album(1, self.master, "Deleted album", deleted=True)
        self.bk.file(1, [a], b"trashed", "t.jpg", deleted_in=(a[0],))
        self.bk.file(1, [gone], b"in deleted album", "d.jpg")
        self.bk.file(1, [a], b"kept", "k.jpg")
        self.bk.write()
        self.run_ok()
        self.assertEqual(self.outputs(), ["k.jpg"])

    def test_second_user_and_wrong_password(self):
        other = self.bk.add_user(2, "other password")
        mine = self.bk.album(1, self.master, "Mine")
        theirs = self.bk.album(2, other, "Theirs")
        self.bk.file(1, [mine], b"m", "m.jpg")
        self.bk.file(2, [theirs], b"t", "t.jpg")
        self.bk.write()
        rc, _, err = run("run", self.bk.root, "--out", self.out, password="nope")
        self.assertNotEqual(rc, 0)
        self.assertIn("wrong password", err)
        self.assertFalse(os.path.exists(os.path.join(self.out, ed.LOG_NAME)))
        rc, _, err = run("run", self.bk.root, "--out", self.out, password="other password")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.outputs(), ["t.jpg"])
        rc, _, err = run("run", self.bk.root, "--out", self.out)  # user 1 into user 2's folder: refused
        self.assertNotEqual(rc, 0)
        self.assertIn("belongs to user 2", err)

    def test_dry_run_writes_nothing(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"x", "x.jpg")
        self.bk.live(1, [a], b"i", b"v", "L.HEIC")
        self.bk.write()
        rc, out, err = run("run", self.bk.root, "--out", self.out, "--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("\tx.jpg", out)
        self.assertIn("\tL.<video>", out)
        self.assertEqual(os.listdir(self.out), [])

    def test_verify_catches_changes(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"x", "x.jpg")
        self.bk.file(1, [a], b"y", "y.jpg")
        self.bk.write()
        self.run_ok()
        with open(self.out + "/x.jpg", "ab") as f:
            f.write(b"!")
        os.unlink(self.out + "/y.jpg")
        rc, out, _ = run("verify", "--out", self.out)
        self.assertEqual(rc, 1)
        self.assertIn("CHANGED  x.jpg", out)
        self.assertIn("MISSING  y.jpg", out)

    def test_hash_mismatch_fails(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"real", "x.jpg", md_extra={"hash": ente_hash(b"something else")})
        self.bk.write()
        rc, _, err = run("run", self.bk.root, "--out", self.out)
        self.assertEqual(rc, 1)
        self.assertIn("does not match", err)

    def test_db_folder_picks_newest_export(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.write("ente_tables-2026-01-01.sql.gz")  # older export: no files
        self.bk.file(1, [a], b"x", "x.jpg")
        self.bk.write("ente_tables-2026-12-01.sql.gz")
        self.run_ok()
        self.assertTrue(os.path.exists(self.out + "/x.jpg"))

    def test_damaged_rows_fail_only_their_file(self):
        a = self.bk.album(1, self.master, "A")
        bad_b64 = self.bk.file(1, [a], b"one", "one.jpg")
        short = self.bk.file(1, [a], b"two", "two.jpg")
        bad_zip = self.bk.live(1, [a], b"I" * 300, b"V" * 300, "L.HEIC",
                               mangle=lambda z: z.replace(b"I" * 300, b"I" * 299 + b"X"))  # CRC error in the image
        good = self.bk.file(1, [a], b"three", "three.jpg")
        for r in self.bk.rows["files"]:
            if r["file_id"] == bad_b64:
                r["file_decryption_header"] = "!!not base64!!"
            if r["file_id"] == short:
                r["file_decryption_header"] = b64(b"short")
        self.bk.write()
        for _ in range(2):  # the next run gets past them too
            rc, _, err = run("run", self.bk.root, "--out", self.out)
            self.assertEqual(rc, 1, err)
        last = {e["file_id"]: e for e in self.log() if "file_id" in e}
        self.assertEqual(last[good]["status"], "ok")
        self.assertIn("bad file decryption header", last[bad_b64]["error"])
        self.assertIn("bad file decryption header", last[short]["error"])
        self.assertIn("live photo zip unreadable (image)", last[bad_zip]["error"])
        self.assertEqual(self.outputs(), ["three.jpg"])

    def test_torn_last_line_does_not_swallow_the_next(self):
        a = self.bk.album(1, self.master, "A")
        f1 = self.bk.file(1, [a], b"x", "x.jpg")
        f2 = self.bk.file(1, [a], b"y", "y.jpg")
        self.bk.write()
        self.run_ok("--batch", "1")
        with open(os.path.join(self.out, ed.LOG_NAME), "a") as f:
            f.write('{"file_id": 999, "status": "pen')  # a crash mid-write
        self.run_ok()
        ok = {e["file_id"] for e in ed.StateLog(self.out).last.values() if e["status"] == "ok"}
        self.assertEqual(ok, {f1, f2})
        self.assertEqual(self.outputs(), ["x.jpg", "y.jpg"])
        lines = read(os.path.join(self.out, ed.LOG_NAME)).decode().splitlines()
        self.assertEqual(lines[-3], '{"file_id": 999, "status": "pen')  # the torn line stays on its own
        self.assertEqual(json.loads(lines[-2])["status"], "pending")  # ... and the next entry is intact

    def test_file_names_that_clash_with_ours(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"p", ".partial")
        self.bk.file(1, [a], b"s", "state.jsonl")
        self.bk.write()
        self.run_ok("--batch", "1")
        self.run_ok()  # the second run clears OUT/.partial: no photo may be there
        self.assertEqual(read(self.out + "/.partial (1)"), b"p")
        self.assertEqual(read(self.out + "/state (1).jsonl"), b"s")
        self.assertEqual(len(ed.StateLog(self.out).last), 2)  # the log itself was not overwritten

    def test_output_from_the_album_layout_is_refused(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"x", "x.jpg")
        self.bk.write()
        os.makedirs(self.out)
        with open(os.path.join(self.out, ed.LOG_NAME), "w") as f:
            f.write(json.dumps({"type": "header", "version": 1, "user_id": 1}) + "\n")
        rc, _, err = run("run", self.bk.root, "--out", self.out)
        self.assertNotEqual(rc, 0)
        self.assertIn("decrypt into a new, empty --out", err)

    def test_file_key_that_does_not_open(self):
        a = self.bk.album(1, self.master, "A")
        bad = self.bk.file(1, [a], b"x", "x.jpg")
        self.bk.file(1, [a], b"y", "y.jpg")
        for r in self.bk.rows["collection_files"]:
            if r["file_id"] == bad:
                r["encrypted_key"] = b64(os.urandom(48))
        self.bk.write()
        rc, _, err = run("run", self.bk.root, "--out", self.out)
        self.assertEqual(rc, 1)
        self.assertIn(f"1 file keys did not open (these files fail): {bad}", err)
        last = ed.StateLog(self.out).last
        self.assertEqual(last[bad]["error"], "file key did not open")

    def test_unreadable_edit_is_a_recorded_warning(self):
        a = self.bk.album(1, self.master, "A")
        fid = self.bk.file(1, [a], b"x", "orig.jpg", edited={"editedName": "new.jpg"})
        for r in self.bk.rows["files"]:
            if r["file_id"] == fid:
                mm = json.loads(r["pub_magic_metadata"])
                mm["data"] = b64(os.urandom(40))
                r["pub_magic_metadata"] = json.dumps(mm)
        self.bk.write()
        self.run_ok()
        self.assertTrue(os.path.exists(self.out + "/orig.jpg"))
        e = ed.StateLog(self.out).last[fid]
        self.assertEqual(e["status"], "ok")
        self.assertIn("edited name and date unreadable", e["warnings"][0])
        rc, out, _ = run("status", "--out", self.out)
        self.assertIn("done with warnings: 1", out)
        self.assertIn(f"{fid} orig.jpg: edited name", out)

    def test_windows_fsync_rules(self):
        """Windows' fsync fails with EBADF on a handle opened read-only; every fsync must use a writing handle."""
        import errno
        import fcntl
        import stat
        real = os.fsync

        def windows_fsync(fd):  # directories: fsync_dir already tolerates any OSError
            if not stat.S_ISDIR(os.fstat(fd).st_mode) and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                raise OSError(errno.EBADF, "Bad file descriptor")
            return real(fd)
        a = self.bk.album(1, self.master, "A")
        b = self.bk.album(1, self.master, "B")
        self.bk.file(1, [a, b], b"in two albums", "x.jpg")  # a second album's copy is what crashed (album layout)
        self.bk.live(1, [a, b], b"i", b"v", "L.HEIC")
        self.bk.write()
        os.fsync = windows_fsync
        try:
            self.run_ok()
        finally:
            os.fsync = real
        self.assertEqual(self.outputs(), ["L.HEIC", "L.MOV", "x.jpg"])
        self.assertEqual(read(self.out + "/x.jpg"), b"in two albums")

    def test_windows_reserved_names(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"c", "CON.jpg")
        self.bk.file(1, [a], b"k", "console.jpg")  # only the exact device names are reserved
        self.bk.write()
        self.run_ok()
        self.assertEqual(read(self.out + "/_CON.jpg"), b"c")
        self.assertEqual(read(self.out + "/console.jpg"), b"k")

    def test_copy_escapes(self):
        rows = ed.parse_copy(["COPY public.collections (collection_id, name, is_deleted) FROM stdin;\n",
                              "1\ta\\tb\\\\c\\nd\t\\N\n", "\\.\n"])
        self.assertEqual(rows["collections"], [{"collection_id": "1", "name": "a\tb\\c\nd", "is_deleted": None}])


if __name__ == "__main__":
    unittest.main()
