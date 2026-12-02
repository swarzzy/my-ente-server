# yandex-backup

A second, decrypted copy of the Ente library on Yandex Disk (or any rclone remote): the photos and videos in one
flat folder (every file once, no album folders, like ente-decrypt), packed into 7z archives encrypted with AES-256 (file names too), uploaded one chunk at a time. Built on
`../ente-decrypt/` and reads the same backup, so it needs no Ente server either.

One file, `yandex_backup.py`, for Linux and Windows. Needs Python 3.8+, PyNaCl, `7z` (`apt install 7zip`, or `p7zip-full`) and `rclone`, and
`ente-decrypt/` next to this folder (copy the repository whole).

## Running it

Mount the backup as for ente-decrypt (`objects/` from the plain bucket, `config/` through `backup-crypt:`), set up an rclone
remote for Yandex Disk (`rclone config`, type `yandex`), then:

```
export ENTE_PASSWORD=...         # the Ente account password (or a prompt)
export ARCHIVE_PASSWORD=...      # the 7z password; or --key-file FILE (its first line)
python3 yandex_backup.py run /mnt/ente --remote yandex:ente-photos --work /var/lib/ente-yandex
python3 yandex_backup.py run /mnt/ente --remote yandex:ente-photos --work /var/lib/ente-yandex --dry-run   # what would go up
python3 yandex_backup.py run ... --max-chunks 5     # at most 5 uploads this run; run again for more
python3 yandex_backup.py status --work /var/lib/ente-yandex
```

### Faster: download objects instead of reading the mount

Through a mount, the photos are read one by one, and each one waits for its own request: slow for a library of small
files. With `--objects-remote`, each chunk's objects are downloaded first with `rclone copy`, 16 at a time
(`--transfers N`), then decrypted from the local disk. Only `config/` then needs a mount (or `--db FILE`):

```
python3 yandex_backup.py run /mnt/ente --objects-remote backup:BUCKET/objects --remote yandex:ente-photos --work /var/lib/ente-yandex
```

`WORK` then needs room for three copies of a chunk instead of two (the download, the decrypted files, the archive), each
freed before the next chunk. An object that does not arrive fails its own file, as a missing one does through the mount.

If you keep the mount, mount it for one pass of reading: no cache, a long directory cache, read-ahead:

```
rclone mount backup:BUCKET/objects /mnt/ente/objects --read-only --vfs-cache-mode off --dir-cache-time 1000h \
  --attr-timeout 1000h --vfs-read-chunk-size 32M --buffer-size 32M --no-modtime --no-checksum
```

Run it after an Ente backup has finished, so the database export and the objects match (a file whose object is not in the
backup yet fails for this run and is retried by the next). Exit status 0: all up to date; 1: some files failed (the rest is
uploaded); 2: 7z or rclone failed, not enough disk, or the run refused to start (the message says why).

A file that fails never costs a good copy: a chunk already on the remote is not replaced while any of its files fails (the
old archive stays, and the next run tries again); only a chunk's first upload goes up without its failed files.
7z errors are reported by exit code only, since its own messages name the photos.

## On Windows

The same script and the same archives: a backup started on Linux can carry on from Windows (and back) with the same
`--remote`, and nothing is uploaded again. Install:

- Python 3.8+ from python.org, then `py -m pip install pynacl`;
- 7-Zip from 7-zip.org (found in `C:\Program Files\7-Zip` even when it is not in PATH; else `--7z "D:\x\7z.exe"`);
- rclone (put `rclone.exe` in PATH) and WinFsp from winfsp.dev, which `rclone mount` needs;
- the rclone config: `rclone config` for `yandex:` (or copy `rclone.conf` from the Linux machine), plus the backup's
  `backup:` and `backup-crypt:` remotes.

Mount the database folder to a drive letter (or to a folder that does not exist yet: rclone creates it), in a separate
window, or with `--no-console --log-file ...` to run it in the background. The objects are downloaded per chunk
(`--objects-remote`, see above), so they need no mount:

```
rclone mount backup-crypt: P: --read-only
```

Then in PowerShell (a short `--work` path keeps Windows' path limits away; long ones are handled too):

```
$env:ENTE_PASSWORD = Read-Host -MaskInput "Ente password"
py yandex-backup\yandex_backup.py run P:\ --db P:\ --objects-remote backup:BUCKET/objects --remote yandex:ente-photos --work C:\ente-yb --key-file C:\ente-yb-key.txt
```

(`BACKUP` is required but unused when `--objects-remote` and `--db` are given.) Keep the archive password plain ASCII: 7-Zip on
Windows reads it in the console's code page, so the script refuses any other on Windows. Names Windows cannot create
(`CON`, `NUL.jpg`, `COM1`, ...) get a leading `_`, on every OS, so that archives extract anywhere. Ctrl+C and Ctrl+Break
stop a run cleanly, as SIGTERM does on Linux. Restore as below, with `7z.exe x` from 7-Zip's folder or 7-Zip's window.

## How chunks stay put

- Files are put into chunks by file ID, `--chunk-mb` (5120 MB = 5 GB) at most (and `--chunk-files N` files, if given;
  no limit by default). Once a file is in a
  chunk it stays in it. New files top up the last chunk while it has room, then open new ones, so a run after a few new
  photos uploads one small-ish archive, not everything.
- A chunk is uploaded again only when what it should hold changed: a file was deleted in Ente or left all its albums, or
  its name or date was edited. Albums are not kept, so adding a photo to an album, moving it or renaming an album uploads
  nothing. This is decided from the database, without downloading anything.
- A deleted file drops out of its chunk at the next upload; a chunk whose files are all gone is deleted from the remote. The
  copy follows Ente, it does not keep what Ente deleted.
- Names are fixed by file ID: the older file keeps `name.jpg`, a newer one with the same name (from any album) gets
  `name (FILE_ID).jpg`, so archives never overwrite each other when extracted into one folder. (ente-decrypt numbers them
  `name (1).jpg` instead; here an ID keeps names stable, so deleting one photo never renames, and re-uploads, another.)

## What it keeps, and disk use

`WORK/chunks.json` holds each chunk's file IDs and a fingerprint of what was uploaded, no names. A copy goes to
`REMOTE/chunks.json` after every chunk; a run that finds no local copy (a new machine, a lost disk) starts from the remote
one instead of uploading everything again. New chunk memberships reach the remote copy before any archive does. If the
remote cannot be listed (network, token), the run stops; if it holds `chunk-*.7z` but no `chunks.json`, the run refuses to
start over there unless given `--force-new`. After a complete run, any `chunk-*` file on the remote that no chunk of
`chunks.json` names (an old archive from before `--force-new`, a stray `.partial`) is deleted, so a restore never brings
back what Ente no longer has.

Each chunk is decrypted into `WORK/build/`, packed, tested with `7z t`, uploaded as `chunk-NNNNNN.7z.partial` and renamed
into place (an interrupted upload never replaces a good archive), then deleted locally. So `WORK` needs room for about two
chunks (`2 × --chunk-mb`). An interrupted run is safe to
start again: what was recorded was uploaded. Before each chunk the run checks there is room for it, `WORK` is private (0700),
and a SIGTERM or SIGHUP still deletes the decrypted files before it exits.

The archive password goes to 7z on stdin, never on a command line, in a log or in `chunks.json`. Lose it and the archives
cannot be opened: keep it with the other recovery secrets.

Yandex Disk keeps deleted and replaced files in its Trash, which counts against the quota: empty it now and then, or set
`hard_delete = true` on the rclone remote. A single file bigger than `--chunk-mb` (a long video) gets a chunk of its own, as big as
it is; check that your Yandex plan accepts files that large.

## From the album-folder version

Archives made before the flat layout hold `<Album>/<name>`. The first run of this version sees every chunk as changed and
uploads each one again, once, flat (same chunk numbers, so each replaces its old archive; `--max-chunks` spreads that over
several runs). Nothing else is needed. Until it finishes, a restore gets a mix of both layouts.

## Restoring

```
rclone copy yandex:ente-photos ./archives --include 'chunk-*.7z'
for f in archives/chunk-*.7z; do 7z x -o./photos "$f"; done     # asks for the password each time; or -p'...'
```

Every archive extracts into the same flat `photos/` folder, with the photos' dates as file times. Live photos are
`NAME.<image ext>` next to `NAME.<video ext>`.

## Tests

`python3 -m unittest discover -s tests` (from this folder): ente-decrypt's synthetic backup, real 7z, and rclone with a local
folder as the remote. `ente-server/tests/run_all.sh` runs it too when PyNaCl, 7z and rclone are installed.
