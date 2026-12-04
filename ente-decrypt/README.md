# ente-decrypt

Decrypts a whole Ente Photos library from the backup that `ente-server/ente-backup.sh` makes, offline: no Ente server,
no Docker, no Postgres server and no S3 keys of its own. It reads the backup as plain files and writes the photos and videos,
decrypted, into one folder: every photo once, no album folders.

One file, `ente_decrypt.py`, for Linux, macOS and Windows. Needs Python 3.8+ and PyNaCl (`pip install pynacl`, or
`apt install python3-nacl`).
`pg_restore` (the `postgresql-client` package) is needed only to read a full dump instead of the table export.

## What it reads

The backup bucket, mounted or copied, read-only:

```
BACKUP/objects/<user id>/<object>     the encrypted photo objects (the backup's copy of the photo bucket)
BACKUP/config/                        the database: ente_tables-DATE.sql.gz (or ente_db-DATE.dump)
```

`config/` is encrypted by rclone in the bucket, so mount the `backup-crypt:` remote (it decrypts) where the script can see it,
and the plain bucket for `objects/`:

```
rclone mount backup:BUCKET/objects /mnt/ente/objects --read-only --daemon
rclone mount backup-crypt: /mnt/ente/config --read-only --daemon
```

Any machine with that rclone config (from the server, or rebuilt from the bucket keys and `BACKUP_PASSPHRASE`) works.
`--objects` and `--db` point elsewhere, for example `--db ente_tables-2026-12-01.sql.gz` copied out with `rclone copy`.
With a folder, the newest `ente_tables-*.sql.gz` is used, else the newest `ente_db-*.dump`.

## Running it

```
python3 ente_decrypt.py run /mnt/ente --out /data/photos --batch 500   # the next 500 files; run again for more
python3 ente_decrypt.py run /mnt/ente --out /data/photos              # everything that is left
python3 ente_decrypt.py run /mnt/ente --out /data/photos --dry-run    # list what the next batch would write
python3 ente_decrypt.py status /mnt/ente --out /data/photos           # done, failed, left
python3 ente_decrypt.py verify --out /data/photos                     # re-hash every output against the log
```

The Ente account password comes from `ENTE_PASSWORD` or a prompt; the email is not needed (the password finds its own
account; `--user-id` picks one). Nothing secret is ever written: no keys, no password.

## What it writes

```
OUT/<name>         every file of the library, once (a photo in several albums is not duplicated)
OUT/state.jsonl    the log: one line per file
```

- Names and dates are the ones shown in Ente, edits included. Each file's modification time is the photo's date.
- Two files with one name (in any albums): `name.jpg`, `name (1).jpg`, in file ID order. `state.jsonl` and `.partial` are
  never handed out (they are the tool's). A name Windows reserves (`CON`, `NUL.jpg`, `COM1`, ...) gets a leading `_`.
- Albums are not kept: which album a photo was in is not written anywhere. Trashed files are left out.
- A folder written by the older version, with album folders, is refused: decrypt into a new, empty `--out`.
- A live photo becomes `NAME.<image ext>` and `NAME.<video ext>` side by side (tested with one the web app paired at upload:
  the app pairs an image and a video only when both carry creation dates within 24 h).
- Videos stream in 4 MB chunks like photos: their size does not matter.
- Every file is checked against the hash the uploading app stored; a file that does not match fails.
- A file whose edited name or date can't be read is still decrypted, under its original name, and logged `ok` with a
  `warnings` field; `status` lists those files.

Each file is decrypted into `OUT/.partial`, checked, then moved into place, and only then logged `ok`. An interrupted run
resumes where it stopped, and a file logged `ok` is never done again. A missing or damaged object, a damaged database row
or a file key that does not open fails only that file: it is logged `failed` and retried after the new files on the next
run. Exit status 1 if any file failed.

Not covered: albums other users shared with you, refreshing files whose name or date was edited after they were decrypted
(decrypt into a new folder for that), and anything that writes back to Ente.

## Tests

`python3 -m unittest discover -s tests` (from this folder): a synthetic backup encrypted the way the Ente apps do it.
`ente-server/tests/run_all.sh` runs it too when PyNaCl is installed.
