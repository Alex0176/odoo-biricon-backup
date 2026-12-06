# Biricon Backup – repository format 1

This document describes everything needed to read a repository without this
software. The reference implementation is `biricon_backup/lib/` (Python
standard library plus `cryptography`); the test vectors below are checked by
`biricon_backup/tests/test_lib_format.py`.

Only standard building blocks are used: AES-256-GCM, HKDF-SHA256, scrypt,
Ed25519, HMAC-SHA256, SHA-256, zlib (optionally zstd).

## 1. Layout

```
<root>/
  BIRICON-BACKUP            marker and format version (text "BIRICON-BACKUP 1")
  config                    JSON, plain: repository id, chunker parameters, compression
  keys/<slot>               key slots (JSON); each wraps the master key
  chunks/<id[0:2]>/<id>     chunk blobs (the only place user data lives)
  snapshots/<sid>.json      signed envelope {"umschlag": {...}, "signatur": "..."}
  refs/<sid>.refs           reference list: all chunk ids of the snapshot
  werkzeug/bbackup-<v>.pyz  the restore tool itself, unencrypted
  tmp/                      temporary files of atomic writes
```

Objects are written to `tmp/` and renamed; a reader never sees half an
object. Chunks, key slots, `config` and snapshots are never changed after
they were written. The Biricon Cloud maps the same names to its HTTP API and
has no marker and no tool folder.

A snapshot id is `YYYYMMDDThhmmssZ-xxxxxxxx` (UTC instant of the database
snapshot plus four random bytes).

`config`:

```json
{"v": 1, "repo": "<uuid4>", "erstellt": "<time>", "db_kennung": "<32 hex>",
 "chunker": {"fest": 4194304, "zeilen": {"min": 262144, "d": 1048576, "max": 4194304}},
 "kompression": "zlib|zstd|keine"}
```

`db_kennung` is the first 32 hex characters of SHA-256 over the database
UUID. A run refuses to write if the database it dumps has another identity.

## 2. Keys

* Master key `MK`: 32 random bytes, created on the backed-up server.
* `k_enc`, `k_id`, `k_nonce` = HKDF-SHA256(`MK`, salt = the 16 bytes of the
  repository UUID, info = `biricon-backup/v1/enc` | `…/id` | `…/nonce`, 32 bytes).
* A key slot wraps `MK` with AES-256-GCM, AAD = `"BBK1"` + repository UUID bytes:

```json
{"v": 1, "art": "wiederherstellung|passphrase", "kdf": "hkdf-sha256|scrypt",
 "salt": "<base64url 16 bytes>", "n": 131072, "r": 8, "p": 1,
 "nonce": "<base64url 12 bytes>", "wrapped": "<base64url 48 bytes>"}
```

  The key-encryption key is HKDF-SHA256(recovery key, salt, info
  `biricon-backup/v1/slot`) or scrypt(passphrase as UTF-8, salt, n, r, p).
* Recovery key: 32 random bytes, shown as 11 groups of 5 Crockford base32
  characters (`0123456789ABCDEFGHJKMNPQRSTVWXYZ`): key + first 2 bytes of
  SHA-256(`"biricon-backup/v1/rk"` + key), the 272 bits shifted left by 3
  zero bits. Input ignores case and separators and reads `O` as `0`, `I`/`L` as `1`.
* base64url is always written without padding.

## 3. Chunk blob

```
chunk_id = HMAC-SHA256(k_id, plaintext)                       name of the object, 64 hex
payload  = plaintext (alg 0) | zlib(plaintext) (alg 1) | zstd(plaintext) (alg 2)
nonce    = HMAC-SHA256(k_nonce, alg_byte + payload)[:12]
blob     = "BBC1" + alg_byte + nonce
           + AES-256-GCM(k_enc, nonce, payload, aad = "BBC1" + alg_byte + chunk_id_raw)
           + SHA-256(everything before)                       outer checksum, 32 bytes
```

Minimum length 65 bytes. To read: check the outer checksum, decrypt with the
AAD, decompress, recompute `chunk_id`. The name is a keyed hash, so equal
data deduplicates inside one repository, yet nobody without the key can test
whether a known file is stored. The outer checksum lets any storage detect
damage without a key. A writer keeps the payload raw when compression does
not make it smaller.

## 4. Chunking

* Fixed, 4 MiB: files (filestore, addons).
* Line chunking for the database stream and for indexes. A chunk ends only
  at a line end; whether a line ends a chunk depends on that line alone:

```python
def line_chunks(lines, MIN=262144, D=1048576, MAX=4194304):   # lines include "\n"
    buf, size = [], 0
    for z in lines:
        while len(z) > MAX:                 # overlong line: cut fixed pieces
            if buf:
                yield b"".join(buf); buf, size = [], 0
            yield z[:MAX]; z = z[MAX:]
        if size + len(z) > MAX:
            yield b"".join(buf); buf, size = [], 0
        buf.append(z); size += len(z)
        if size >= MIN and zlib.crc32(z) < (2**32 // D) * len(z):
            yield b"".join(buf); buf, size = [], 0
    if buf:
        yield b"".join(buf)
```

A reader does not need the chunker at all: it concatenates chunks in the
order given by the lists.

## 5. Snapshot

**Envelope** (canonical JSON; signed with the Ed25519 instance key over
`"BBS1\n"` + canonical bytes):

```json
{"v": 1, "repo": "…", "snapshot": "…", "stand": "<time>", "art": "voll|differenz",
 "vorgaenger": "<snapshot>|null", "manifest": "<chunk_id>", "refs_sha256": "<hex>",
 "refs_anzahl": 0, "bytes_logisch": 0, "instanz": "<uuid>", "key_id": "<16 hex>"}
```

Canonical JSON = `json.dumps(obj, sort_keys=True, separators=(",", ":"),
ensure_ascii=False).encode("utf-8")`, integers only.

**Reference list**: every chunk id the snapshot needs (data, indexes, lists,
manifest) as raw 32 bytes, strictly ascending, no separators, in the clear.
It reveals counts and pseudonyms only and allows completeness checks and
garbage collection without a key.

**Manifest** (JSON, stored as one chunk):

```json
{"v": 1, "repo": "…", "snapshot": "…", "stand": "…", "art": "…", "vorgaenger": "…",
 "quelle": {"odoo_version": "19.0", "db_name": "…", "db_uuid": "…", "pg_version": "…",
            "pg_dump_version": "…", "encoding": "UTF8", "collate": "…", "ctype": "…",
            "hostname": "…", "os": "…", "python": "…"},
 "module": {"<name>": "<version>"},
 "python_pakete": {"<name>": "<version>"},
 "teile": {
   "db":        {"format": "strom", "liste": ["<chunk_id>"], "chunks": 0, "bytes": 0,
                 "sha256": "<hex of the whole stream>", "pg_dump_exit": 0, "tabellen": 0,
                 "stichprobe": [{"t": "<table>", "n": 0}]},
   "filestore": {"index": ["<chunk_id>"], "dateien": 0, "bytes": 0,
                 "fehlend": ["<name>"], "fehlend_anzahl": 0, "beschaedigt": 0},
   "addons":    [{"pfad": "…", "name": "…", "commit": "…", "remote": "…", "dirty": false,
                  "index": ["<chunk_id>"], "dateien": 0, "bytes": 0}],
   "konfig":    {"index": ["<chunk_id>"], "geschwaerzt": 0, "klartext": false}},
 "chunker": {…}, "statistik": {…}, "werkzeug": "bbackup <version>"}
```

* A **list** (`teile.db.liste`) names chunks whose plaintext is a sequence of
  raw 32-byte chunk ids: the chunks of the database stream in order. The
  stream is exactly the output of `pg_dump --format=custom --compress=0
  --no-owner` and is fed to `pg_restore` unchanged.
* An **index** names chunks whose concatenated plaintext is JSON lines, one
  per file, sorted by path: `{"p": path, "s": size, "m": mtime, "x": mode,
  "c": [chunk ids]}`; a symlink is `{"p": path, "l": target}`. Filestore
  entries carry `p`, `s`, `c` (the name is the SHA-1 of the content).
* The configuration is an index with the single entry `odoo.conf`; values of
  keys that look like secrets are replaced by `********` unless the plan
  says otherwise.

* `teile.db.stichprobe` (since 19.0.2): row counts of up to 12 small tables,
  taken inside the snapshot transaction of the dump. The final check of a
  restore compares them with the restored database. Optional; older snapshots have none.

**Point-in-time snapshots** (since 19.0.2) carry `teile.pitr` instead of the
parts above:

```json
"pitr": {"basis": {"liste": ["<chunk_id>"], "chunks": 0, "bytes": 0, "sha256": "<hex of the tar stream>",
                   "format": "tar", "beginn": "<time>", "ende": "<time>", "snapshot": "<snapshot of the base run>",
                   "ab_segment": "<first WAL segment kept>", "pg_version": 180001},
         "wal":   {"index": ["<chunk_id>"], "dateien": 0, "segmente": 0, "neu": 0, "bytes": 0,
                   "erstes": "<segment>", "letztes": "<segment>", "bis": "<time>"},
         "slot": "<replication slot>"}
```

* `basis.liste` is a list (as above) of the chunks of the tar stream written
  by `pg_basebackup -D - -Ft -X fetch`. The stream is cut along the tar
  members: a member of 1 MiB or more starts a new chunk and is cut every
  4 MiB from its own start, smaller members are collected. Concatenating the
  chunks gives the tar stream byte for byte.
* `wal.index` is an index (as above) of the WAL files since `ab_segment`:
  finished segments under their 24-character name, the unfinished last
  segment as `<name>.partial`, timeline files as `<8 hex>.history`. Entries
  carry `p`, `s`, `c`.
* The envelope of a base run says `art: "voll"`, that of a WAL run
  `"differenz"`. A WAL snapshot repeats `basis` of its base run, so every
  snapshot holds everything needed to recover to any time between
  `basis.ende` and `wal.bis`.

"Full" and "difference" only describe how a snapshot was produced. Every
snapshot refers to all chunks it needs; there is no chain. Deleting any
other snapshot never damages it.

## 6. Test vectors

Repository `0f8fad5b-d9cb-469f-a165-70867728950e`, `MK` = bytes `20…3f`:

```
k_enc    42576b6bd89e7381741870f4687e31fd250d0c4e2f6f37191f04369aebb63ad3
k_id     be00778cc54e905b7600afb55fa6212894d2d14d7162df4e81ec9db1aaafa214
k_nonce  4433d96a6f08a8915f05ea8474ad97359e3de283efd38f3de7adb1ff9f5a36fd
```

Plaintext `b"Biricon Backup Testvektor 1\n" * 3`, alg 0:
`chunk_id` `4dc65af3d36cc1eb5c5c0fb12079d0797d67ae5514e462e5ab3a23c96a0d02d8`,
nonce `8c7aa2a63dbac45494dee97f`, blob (149 bytes):

```
42424331008c7aa2a63dbac45494dee97f4e5aec512b7cf0c07622a5681d30db5ee7ed41b296de7738f62c0cc4f8c277
f8f5a5dc738ab1f62d26a395273658e86f7af5cb3868aebe70988143ba911444f3825c3689fd146a2d925632ae5a6539
7d48e725c9480d0946edbbb0b82edef7e299c46a3fbc6cbe6c16b76ae7262ee43eeca5ad974d44e03556995d05397ab7
7855340e62
```

Empty plaintext: `chunk_id`
`4adb639fb7ec6591d8c31fd4834381b0982a72ff4dbe660e1e43b6a7d47d7363`, blob (65 bytes)
`424243310080d07718c8fa425b902bed08c0511041bf7d6884402625c613ce84a9ad303fc7cc5dbd310a504350275be1f0a20f647846ce83eab73d3405315a5dee`.

Recovery key from bytes `40…5f`:
`810M4-GT48N-34EJ2-9995M-RKAE9-X852M-JKAHA-NCNTR-B5D5P-Q2XBS-FTPHG`.
Slot with salt = bytes `00…0f`, nonce = bytes 100…111: `wrapped`
`DpXGAeHFLILRFx6OtTCuvCCL_nqv-SVC-iIQuLmnS0aglqD268dcCFNpXA0pfynB`.
Passphrase `Korrekt Pferd Batterie Heftklammer`, same salt and nonce, scrypt
n=131072, r=8, p=1: `wrapped`
`dRuXE-9lsQK5fQxAFMu9Ow-7GdrdBH1vRI8ijQEQml1M-60Rh2utf0RTcHdBY8gY`.

Line chunking: the 30 000 lines `b"%d\t%s\n" % (i, sha256(str(i)).hexdigest()
* (1 + i % 7))` (7 878 570 bytes) give 7 chunks of 494070, 806506, 1712622,
376687, 320334, 1199664 and 2968687 bytes. Inserting one line before line
15000 leaves 6 of 7 chunks unchanged.

Instance key seed = bytes `00…1f`: public key (base64url)
`A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg`, `key_id` `56475aa75463474c`
(first 16 hex of SHA-256 over the raw public key).
