"""Tests for yandex_backup.py: a synthetic Ente backup (from ente-decrypt's tests), real 7z, and rclone with a local folder as
the remote. Needs PyNaCl, 7z and rclone. Run: python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "ente-decrypt", "tests"))
import yandex_backup as yb  # noqa: E402
from test_ente_decrypt import FakeBackup, PASSWORD, read  # noqa: E402
import ente_decrypt as ed  # noqa: E402

ARCHIVE_PW = "archive pw with spaces & $ymbols"


def run(*argv):
    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        try:
            rc = yb.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 2
            err.write(str(e.code))
    return rc, out.getvalue(), err.getvalue()


@unittest.skipUnless(shutil.which("7z") and shutil.which("rclone"), "needs 7z and rclone")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bk = FakeBackup(os.path.join(self.tmp, "backup"))
        self.master = self.bk.add_user(1, PASSWORD)
        self.work = os.path.join(self.tmp, "work")
        self.remote = os.path.join(self.tmp, "remote")
        os.makedirs(self.remote)
        self.env = dict(os.environ)
        os.environ["ENTE_PASSWORD"] = PASSWORD
        os.environ["ARCHIVE_PASSWORD"] = ARCHIVE_PW
        os.environ["RCLONE_CONFIG"] = os.path.join(self.tmp, "rclone.conf")  # empty: only local paths

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp)

    def backup(self, *extra, rc=0):
        self.bk.write()
        code, out, err = run("run", self.bk.root, "--remote", self.remote, "--work", self.work, *extra)
        self.assertEqual(code, rc, err)
        return out, err

    def archives(self):
        return sorted(n for n in os.listdir(self.remote) if n.endswith(".7z"))

    def stamps(self):
        return {n: os.stat(os.path.join(self.remote, n)).st_mtime_ns for n in self.archives()}

    def restore(self, pw=ARCHIVE_PW):
        """Extract every archive into one folder, as a restore would; {relative path: bytes}."""
        dst = tempfile.mkdtemp(dir=self.tmp)
        for n in self.archives():
            subprocess.run(["7z", "x", f"-p{pw}", f"-o{dst}", "-y", "-bso0", "-bsp0", os.path.join(self.remote, n)],
                           check=True, capture_output=True)
        out = {}
        for d, _, files in os.walk(dst):
            for f in files:
                p = os.path.join(d, f)
                out[os.path.relpath(p, dst)] = read(p)
        return out, dst

    def manifest(self):
        with open(os.path.join(self.work, yb.MANIFEST)) as f:
            return json.load(f)

    def fake_tool(self, name, script):
        """A wrapper earlier in PATH: SCRIPT (sh) runs first, then the real tool unless it exits."""
        fake = os.path.join(self.tmp, "bin")
        os.makedirs(fake, exist_ok=True)
        real = shutil.which(name)
        with open(os.path.join(fake, name), "w") as f:
            f.write(f'#!/bin/sh\n{script}\nexec {real} "$@"\n')
        os.chmod(os.path.join(fake, name), 0o755)
        os.environ["PATH"] = fake + os.pathsep + self.env["PATH"]

    def replace_file(self, fid, album, data, title, **kw):
        """Rewrite file FID's rows (same ID), e.g. to edit its name or drop its object."""
        for t in ("files", "object_keys", "collection_files"):
            self.bk.rows[t] = [r for r in self.bk.rows[t] if r["file_id"] != fid]
        nxt, self.bk.next_file = self.bk.next_file, fid
        self.bk.file(1, [album], data, title, **kw)
        self.bk.next_file = nxt
        obj = os.path.join(self.bk.root, "objects", f"1/obj-{fid}")
        if kw.get("store_object") is False and os.path.exists(obj):
            os.unlink(obj)

    def drop(self, fid):
        """The file leaves every album (deleted in Ente)."""
        for r in self.bk.rows["collection_files"]:
            if r["file_id"] == fid:
                r["is_deleted"] = True


class TestBackup(Base):
    def test_full_library_restores_exactly(self):
        trip = self.bk.album(1, self.master, "Trip")
        fam = self.bk.album(1, self.master, "Family")
        unc = self.bk.album(1, self.master, "", ctype="uncategorized")
        photo, video = os.urandom(1000), os.urandom(5 * 1024 * 1024 + 7)
        img, mov = os.urandom(300), os.urandom(2000)
        self.bk.file(1, [trip, fam], photo, "IMG_1.JPG", ctime=1_500_000_000_000_000)
        self.bk.file(1, [trip], video, "VID.mp4", ftype=1)
        self.bk.file(1, [unc], b"lonely", "a.png")
        self.bk.live(1, [fam], img, mov, "IMG_9.HEIC")
        self.bk.file(1, [fam], b"renamed", "orig.jpg", edited={"editedName": "better.jpg"})
        self.backup("--chunk-files", "2")
        self.assertEqual(self.archives(), ["chunk-000001.7z", "chunk-000002.7z", "chunk-000003.7z"])
        files, dst = self.restore()
        self.assertEqual(files, {
            "IMG_1.JPG": photo, "VID.mp4": video, "a.png": b"lonely",  # flat: a photo in two albums is there once
            "IMG_9.HEIC": img, "IMG_9.MOV": mov, "better.jpg": b"renamed"})
        self.assertEqual(os.path.getmtime(os.path.join(dst, "IMG_1.JPG")), 1_500_000_000)
        # nothing left behind locally; the manifest is on the remote too and holds no names
        self.assertEqual(sorted(os.listdir(self.work)), [".lock", yb.MANIFEST])
        self.assertEqual(read(os.path.join(self.remote, yb.MANIFEST)), read(os.path.join(self.work, yb.MANIFEST)))
        self.assertNotIn(b"IMG", read(os.path.join(self.work, yb.MANIFEST)))
        self.assertFalse([n for n in os.listdir(self.remote) if n.endswith(".partial")])

    def test_archive_is_encrypted_names_included(self):
        a = self.bk.album(1, self.master, "Secret album")
        self.bk.file(1, [a], b"x" * 100, "private-name.jpg")
        self.backup()
        arc = os.path.join(self.remote, "chunk-000001.7z")
        self.assertNotIn(b"private-name", read(arc))
        p = subprocess.run(["7z", "l", "-pwrong", arc], capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("private-name", p.stdout)
        with self.assertRaises(subprocess.CalledProcessError):
            self.restore(pw="wrong")

    def test_unchanged_chunks_are_never_uploaded_again(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(6):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        self.backup("--chunk-files", "2")
        before = self.stamps()
        out, err = self.backup("--chunk-files", "2")
        self.assertIn("0 to upload", err)
        self.assertEqual(self.stamps(), before)
        out, _ = self.backup("--chunk-files", "2", "--dry-run")
        self.assertEqual(out, "")

    def test_new_files_top_up_the_last_chunk_only(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(5):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        self.backup("--chunk-files", "2")
        before = self.stamps()  # chunks 1, 2 full; 3 holds one file
        for i in range(5, 8):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        out, _ = self.backup("--chunk-files", "2", "--dry-run")
        self.assertEqual(out, "chunk-000003\tchanged\t2 files\nchunk-000004\tnew\t2 files\n")
        self.backup("--chunk-files", "2")
        after = self.stamps()
        self.assertEqual(after["chunk-000001.7z"], before["chunk-000001.7z"])
        self.assertEqual(after["chunk-000002.7z"], before["chunk-000002.7z"])
        self.assertNotEqual(after["chunk-000003.7z"], before["chunk-000003.7z"])
        self.assertEqual(sorted(self.restore()[0]), sorted(f"p{i}.jpg" for i in range(8)))

    def test_default_chunks_close_by_size_not_by_count(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(1100):  # more than the old 1000-file limit, far under 5 GB
            self.bk.file(1, [a], b"p", f"p{i}.jpg")
        self.bk.write()
        out, _ = self.backup("--dry-run")
        self.assertEqual(out, "chunk-000001\tnew\t1100 files\n")

    def test_flat_names_across_albums(self):
        a = self.bk.album(1, self.master, "A")
        b = self.bk.album(1, self.master, "B")
        self.bk.file(1, [a], b"one", "IMG_1.jpg")
        f2 = self.bk.file(1, [b], b"two", "img_1.JPG")  # same name, other album: one folder now, so it gets the ID
        self.bk.file(1, [a, b], b"both", "both.jpg")
        self.backup()
        self.assertEqual(self.restore()[0], {"IMG_1.jpg": b"one", f"img_1 ({f2}).JPG": b"two", "both.jpg": b"both"})

    def test_moving_between_albums_uploads_nothing(self):
        a = self.bk.album(1, self.master, "A")
        b = self.bk.album(1, self.master, "B")
        fid = self.bk.file(1, [a], b"x", "x.jpg")
        self.backup()
        before = self.stamps()
        key = [r for r in self.bk.rows["collection_files"] if r["file_id"] == fid][0]
        self.bk.add("collection_files", file_id=fid, collection_id=b[0], encrypted_key=key["encrypted_key"],
                    key_decryption_nonce=key["key_decryption_nonce"], is_deleted=False, updation_time=2)
        _, err = self.backup()
        self.assertIn("0 to upload", err)
        self.assertEqual(self.stamps(), before)

    def test_size_limit_closes_chunks(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(3):
            self.bk.file(1, [a], os.urandom(700 * 1024), f"big{i}.jpg")
        self.bk.file(1, [a], os.urandom(2500 * 1024), "huge.mp4")  # bigger than a chunk: a chunk of its own
        self.bk.file(1, [a], b"small", "after.jpg")
        self.backup("--chunk-mb", "1")
        self.assertEqual([len(c["files"]) for c in self.manifest()["chunks"]], [1, 1, 1, 1, 1])
        self.assertEqual(len(self.archives()), 5)
        self.assertEqual(len(self.restore()[0]), 5)

    def test_deleted_and_renamed_files_rebuild_only_their_chunk(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(6)]
        self.backup("--chunk-files", "2")
        before = self.stamps()
        self.drop(ids[0])
        # an edited name: the file's pub magic metadata changes
        self.bk.rows["files"] = [r for r in self.bk.rows["files"] if r["file_id"] != ids[5]]
        self.bk.rows["object_keys"] = [r for r in self.bk.rows["object_keys"] if r["file_id"] != ids[5]]
        self.bk.rows["collection_files"] = [r for r in self.bk.rows["collection_files"] if r["file_id"] != ids[5]]
        self.bk.next_file = ids[5]
        self.bk.file(1, [a], b"photo 5", "p5.jpg", edited={"editedName": "five.jpg"})
        self.backup("--chunk-files", "2")
        after = self.stamps()
        self.assertNotEqual(after["chunk-000001.7z"], before["chunk-000001.7z"])
        self.assertEqual(after["chunk-000002.7z"], before["chunk-000002.7z"])
        self.assertNotEqual(after["chunk-000003.7z"], before["chunk-000003.7z"])
        files = self.restore()[0]
        self.assertEqual(sorted(files), ["five.jpg", "p1.jpg", "p2.jpg", "p3.jpg", "p4.jpg"])
        # the deleted file's chunk keeps its members: a new file never lands in an old chunk
        self.assertEqual(self.manifest()["chunks"][0]["files"], ids[:2])

    def test_a_chunk_whose_files_are_all_gone_is_deleted(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(4)]
        self.backup("--chunk-files", "2")
        self.drop(ids[0])
        self.drop(ids[1])
        self.backup("--chunk-files", "2")
        self.assertEqual(self.archives(), ["chunk-000002.7z"])
        out, _ = self.backup("--chunk-files", "2", "--dry-run")
        self.assertEqual(out, "")

    def test_deleting_an_archive_that_is_already_gone(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(4)]
        self.backup("--chunk-files", "2")
        os.unlink(os.path.join(self.remote, "chunk-000001.7z"))  # a run deleted it, then stopped before recording that
        self.drop(ids[0])
        self.drop(ids[1])
        self.backup("--chunk-files", "2")
        self.assertEqual(self.archives(), ["chunk-000002.7z"])

    def test_names_are_stable_across_chunks(self):
        a = self.bk.album(1, self.master, "A")
        f1 = self.bk.file(1, [a], b"first", "same.jpg")
        self.bk.file(1, [a], b"filler", "other.jpg")
        f3 = self.bk.file(1, [a], b"second", "SAME.jpg")
        f4 = self.bk.live(1, [a], b"img", b"vid", "same.HEIC")
        self.backup("--chunk-files", "2")
        files = self.restore()[0]
        self.assertEqual(files["same.jpg"], b"first")
        self.assertEqual(files[f"SAME ({f3}).jpg"], b"second")  # a later file never takes an earlier one's name
        self.assertEqual(files[f"same ({f4}).HEIC"], b"img")
        self.assertEqual(files[f"same ({f4}).MOV"], b"vid")
        self.assertEqual(len(files), 5)
        self.assertTrue(f1)

    def test_missing_object_uploads_the_rest_and_retries(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"ok", "ok.jpg")
        bad = self.bk.file(1, [a], b"late", "late.jpg", store_object=False)
        _, err = self.backup(rc=1)
        self.assertIn(f"file {bad} FAILED", err)
        self.assertEqual(sorted(self.restore()[0]), ["ok.jpg"])
        self.assertEqual(self.manifest()["chunks"][0]["failed"], [bad])
        out, _ = self.backup("--dry-run")
        self.assertEqual(out, "chunk-000001\tchanged\t2 files\n")  # due again
        # the object arrives in the backup: the next run fixes the chunk
        self.bk.rows["object_keys"] = [r for r in self.bk.rows["object_keys"] if r["file_id"] != bad]
        self.bk.rows["files"] = [r for r in self.bk.rows["files"] if r["file_id"] != bad]
        self.bk.rows["collection_files"] = [r for r in self.bk.rows["collection_files"] if r["file_id"] != bad]
        self.bk.next_file = bad
        self.bk.file(1, [a], b"late", "late.jpg")
        self.backup()
        self.assertEqual(self.restore()[0], {"ok.jpg": b"ok", "late.jpg": b"late"})
        self.assertEqual(self.manifest()["chunks"][0]["failed"], [])

    def test_lost_work_folder_continues_from_the_remote_manifest(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(4):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        self.backup("--chunk-files", "2")
        before = self.stamps()
        shutil.rmtree(self.work)
        _, err = self.backup("--chunk-files", "2")
        self.assertIn("continuing from the remote copy", err)
        self.assertEqual(self.stamps(), before)

    def test_max_chunks_and_resume_after_a_failed_upload(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(6):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        self.backup("--chunk-files", "2", "--max-chunks", "1")
        self.assertEqual(self.archives(), ["chunk-000001.7z"])
        # an rclone that fails on the rename: nothing replaces a good archive, nothing is recorded
        fake = os.path.join(self.tmp, "bin")
        os.makedirs(fake)
        real = shutil.which("rclone")
        with open(os.path.join(fake, "rclone"), "w") as f:
            f.write(f'#!/bin/sh\n[ "$1" = moveto ] && exit 3\nexec {real} "$@"\n')
        os.chmod(os.path.join(fake, "rclone"), 0o755)
        os.environ["PATH"] = fake + os.pathsep + os.environ["PATH"]
        rc, _, err = run("run", self.bk.root, "--remote", self.remote, "--work", self.work, "--chunk-files", "2")
        self.assertEqual(rc, 2)
        self.assertIn("ERROR: rclone moveto failed", err)
        self.assertNotIn(ARCHIVE_PW, err)
        os.environ["PATH"] = self.env["PATH"]
        self.assertEqual(self.archives(), ["chunk-000001.7z"])
        self.assertFalse(os.path.exists(os.path.join(self.work, "build", "chunk-000002")))
        self.backup("--chunk-files", "2")
        self.assertEqual(self.archives(), [f"chunk-00000{i}.7z" for i in (1, 2, 3)])
        self.assertEqual(len(self.restore()[0]), 6)

    def test_password_from_key_file_never_in_output(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"x", "x.jpg")
        key = os.path.join(self.tmp, "key")
        with open(key, "w") as f:
            f.write("from the file\n")
        del os.environ["ARCHIVE_PASSWORD"]
        out, err = self.backup("--key-file", key)
        self.assertNotIn("from the file", out + err)
        self.assertEqual(self.restore(pw="from the file")[0], {"x.jpg": b"x"})
        status = run("status", "--work", self.work)[1]
        self.assertIn("1 chunks, 1 files assigned; 1 uploaded", status)

    def test_no_archive_password(self):
        del os.environ["ARCHIVE_PASSWORD"]
        self.bk.album(1, self.master, "A")
        self.backup(rc=2)


class TestSafety(Base):
    def test_failures_never_replace_a_good_archive(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(3)]
        self.backup()
        before = self.stamps()
        # the chunk changes (a rename) while another file's object cannot be read this time
        self.replace_file(ids[0], a, b"photo 0", "p0.jpg", edited={"editedName": "zero.jpg"})
        self.replace_file(ids[1], a, b"photo 1", "p1.jpg", store_object=False)
        _, err = self.backup(rc=1)
        self.assertIn("the archive on the remote is kept as it was", err)
        self.assertEqual(self.stamps(), before)
        self.assertEqual(sorted(self.restore()[0]), ["p0.jpg", "p1.jpg", "p2.jpg"])
        # the object is back: now the chunk is rebuilt, rename included
        self.replace_file(ids[1], a, b"photo 1", "p1.jpg")
        self.backup()
        self.assertEqual(sorted(self.restore()[0]), ["p1.jpg", "p2.jpg", "zero.jpg"])
        self.assertEqual(self.manifest()["chunks"][0]["failed"], [])

    def test_an_unreachable_remote_is_not_an_empty_one(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(4):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        self.backup("--chunk-files", "2")
        before = self.stamps()
        manifest = read(os.path.join(self.remote, yb.MANIFEST))
        shutil.rmtree(self.work)
        self.fake_tool("rclone", '[ "$1" = lsf ] && { echo "couldn\'t connect" >&2; exit 1; }')
        _, err = self.backup("--chunk-files", "2", rc=2)
        self.assertIn("rclone lsf", err)
        self.assertEqual(self.stamps(), before)
        self.assertEqual(read(os.path.join(self.remote, yb.MANIFEST)), manifest)

    def test_archives_without_a_manifest_are_not_overwritten(self):
        a = self.bk.album(1, self.master, "A")
        for i in range(5):
            self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg")
        self.backup("--chunk-files", "2")
        before = self.stamps()
        shutil.rmtree(self.work)
        os.unlink(os.path.join(self.remote, yb.MANIFEST))
        _, err = self.backup("--chunk-files", "2", rc=2)
        self.assertIn("--force-new", err)
        self.assertEqual(self.stamps(), before)
        # the new numbering has fewer chunks: the old chunk-000003 must not survive to be restored
        _, err = self.backup("--chunk-files", "3", "--force-new")
        self.assertIn("done: 2 chunks uploaded, 1 deleted", err)
        self.assertEqual(self.archives(), ["chunk-000001.7z", "chunk-000002.7z"])
        self.assertEqual(len(self.restore()[0]), 5)

    def test_membership_reaches_the_remote_before_any_archive(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(4)]
        self.fake_tool("rclone", 'case "$3" in *.7z.partial) exit 5;; esac')
        self.backup("--chunk-files", "2", rc=2)
        self.assertEqual(self.archives(), [])
        with open(os.path.join(self.remote, yb.MANIFEST)) as f:
            self.assertEqual([c["files"] for c in json.load(f)["chunks"]], [ids[:2], ids[2:]])

    def test_7z_errors_do_not_name_files(self):
        a = self.bk.album(1, self.master, "Secret album")
        self.bk.file(1, [a], b"x", "private-name.jpg")
        fake = os.path.join(self.tmp, "fake7z")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "ERROR: ./Secret album/private-name.jpg: No space left on device" >&2\nexit 2\n')
        os.chmod(fake, 0o755)
        _, err = self.backup("--7z", fake, rc=2)
        self.assertIn("7z a failed (exit 2: disk full)", err)
        self.assertNotIn("private-name", err)
        self.assertNotIn("Secret", err)
        self.assertEqual(os.listdir(os.path.join(self.work, "build")) if os.path.exists(os.path.join(self.work, "build"))
                         else [], [])

    def test_not_enough_disk_stops_before_decrypting(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"x" * 1000, "x.jpg")
        real = shutil.disk_usage
        yb.shutil.disk_usage = lambda p: real(p)._replace(free=10 * yb.MB)
        try:
            _, err = self.backup(rc=2)
        finally:
            yb.shutil.disk_usage = real
        self.assertIn("MB free", err)
        self.assertEqual(self.archives(), [])

    def test_refusals_exit_2_from_the_command_line(self):
        self.bk.album(1, self.master, "A")
        self.bk.write()
        env = dict(os.environ)
        del env["ARCHIVE_PASSWORD"]
        p = subprocess.run([sys.executable, os.path.join(os.path.dirname(HERE), "yandex_backup.py"), "run",
                            self.bk.root, "--remote", self.remote, "--work", self.work],
                           env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("no archive password", p.stderr)

    def test_summary_counts_what_happened(self):
        a = self.bk.album(1, self.master, "A")
        ids = [self.bk.file(1, [a], f"photo {i}".encode(), f"p{i}.jpg") for i in range(2)]
        self.backup()
        self.replace_file(ids[0], a, b"photo 0", "p0.jpg", edited={"editedName": "zero.jpg"})
        self.replace_file(ids[1], a, b"photo 1", "p1.jpg", store_object=False)
        _, err = self.backup(rc=1)
        self.assertIn("done: 0 chunks uploaded, 0 deleted, 1 kept as they were because files failed", err)
        self.assertNotIn("all up to date", err)

    def test_work_folder_is_private(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"x", "x.jpg")
        self.backup()
        self.assertEqual(os.stat(self.work).st_mode & 0o777, 0o700)

    def test_damaged_row_fails_only_its_file(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], b"good", "good.jpg")
        bad = self.bk.file(1, [a], b"bad", "bad.jpg")
        for r in self.bk.rows["files"]:
            if r["file_id"] == bad:
                r["file_decryption_header"] = "!!not base64!!"
        _, err = self.backup(rc=1)
        self.assertIn(f"file {bad} FAILED", err)
        self.assertEqual(self.restore()[0], {"good.jpg": b"good"})


class TestObjectsRemote(Base):
    def test_objects_downloaded_per_chunk_without_a_mount(self):
        a = self.bk.album(1, self.master, "A")
        data = {f"p{i}.jpg": os.urandom(5000 + i) for i in range(5)}
        for n, d in data.items():
            self.bk.file(1, [a], d, n)
        live = self.bk.live(1, [a], b"img", b"vid", "L.HEIC")
        missing = self.bk.file(1, [a], b"gone", "gone.jpg", store_object=False)
        self.bk.write()
        # no objects/ folder where the mount would be: everything has to come through rclone
        remote_objects = os.path.join(self.tmp, "bucket-objects")
        os.rename(os.path.join(self.bk.root, "objects"), remote_objects)
        _, err = self.backup("--chunk-files", "3", "--objects-remote", remote_objects, "--transfers", "4", rc=1)
        self.assertIn("objects downloaded", err)
        self.assertIn(f"file {missing} FAILED: object missing", err)
        expected = dict(data, **{"L.HEIC": b"img", "L.MOV": b"vid"})
        self.assertEqual(self.restore()[0], expected)
        self.assertFalse(os.path.exists(os.path.join(self.work, "build")))
        self.assertTrue(live)

    def test_disk_check_counts_the_downloads(self):
        a = self.bk.album(1, self.master, "A")
        self.bk.file(1, [a], os.urandom(4 * 1024 * 1024), "big.jpg")
        real = shutil.disk_usage
        # room for the decrypted file and the archive (2 x), not for the download as well (3 x)
        yb.shutil.disk_usage = lambda p: real(p)._replace(free=100 * yb.MB + int(2.5 * 4 * 1024 * 1024))
        try:
            _, err = self.backup("--objects-remote", os.path.join(self.bk.root, "objects"), rc=2)
        finally:
            yb.shutil.disk_usage = real
        self.assertIn("MB free", err)


class TestWindows(Base):
    """Windows cannot be run here: its differences are simulated."""

    def test_plan_paths_are_the_same_on_every_os(self):
        a = self.bk.album(1, self.master, "Trip")
        self.bk.file(1, [a], b"x", "x.jpg")
        self.bk.live(1, [a], b"i", b"v", "live.HEIC")
        self.bk.write()
        lib = ed.Library(ed.load_db(os.path.join(self.bk.root, "config")), PASSWORD)
        plan = yb.plan_files(lib)
        self.assertEqual(sorted(e["name"] for e in plan.values()), ["live", "x.jpg"])
        self.assertEqual(yb.native("/w", "x.jpg"), os.path.join("/w", "x.jpg"))

    def test_long_paths(self):
        self.assertEqual(yb.long_path("C:\\w\\build", windows=True), "\\\\?\\C:\\w\\build")
        self.assertEqual(yb.long_path("\\\\nas\\share\\w", windows=True), "\\\\?\\UNC\\nas\\share\\w")
        self.assertEqual(yb.long_path("\\\\?\\C:\\w", windows=True), "\\\\?\\C:\\w")
        self.assertEqual(yb.long_path("/w/build", windows=False), "/w/build")

    def test_lock_with_msvcrt(self):
        held = set()

        def locking(fd, mode, n):
            key = os.fstat(fd).st_ino
            if key in held:
                raise OSError("locked")
            held.add(key)
        fake = types.SimpleNamespace(LK_NBLCK=2, locking=locking)
        os.makedirs(self.work)
        with mock.patch.dict(sys.modules, {"msvcrt": fake}):
            first = yb.lock(self.work, windows=True)
            with self.assertRaises(SystemExit) as e:
                yb.lock(self.work, windows=True)
            self.assertIn("another run", str(e.exception.code))
            first.close()

    def test_signals_without_sighup(self):
        got = []
        fake = types.SimpleNamespace(SIGTERM=15, SIGBREAK=21, signal=lambda s, h: got.append(s))
        with mock.patch.object(yb, "signal", fake):
            yb.catch_signals()
        self.assertEqual(got, [15, 21])

    def test_7zip_found_where_its_installer_puts_it(self):
        pf = os.path.join(self.tmp, "Program Files")
        os.makedirs(os.path.join(pf, "7-Zip"))
        exe = os.path.join(pf, "7-Zip", "7z.exe")
        open(exe, "w").close()
        with mock.patch.object(yb.shutil, "which", lambda n: None), mock.patch.dict(os.environ, {"ProgramFiles": pf}):
            self.assertEqual(yb.find_7z("7z", windows=True), exe)
            self.assertIsNone(yb.find_7z("7z", windows=False))

    def test_non_ascii_password_refused_on_windows(self):
        args = types.SimpleNamespace(key_file=None)
        os.environ["ARCHIVE_PASSWORD"] = "пароль"
        with mock.patch.object(yb, "WINDOWS", True), self.assertRaises(SystemExit):
            yb.get_archive_password(args)
        self.assertEqual(yb.get_archive_password(args), "пароль")  # fine elsewhere

    def test_windows_reserved_names_are_renamed(self):
        a = self.bk.album(1, self.master, "CON")
        self.bk.file(1, [a], b"x", "nul.jpg")
        self.backup()
        self.assertEqual(self.restore()[0], {"_nul.jpg": b"x"})


if __name__ == "__main__":
    unittest.main()
