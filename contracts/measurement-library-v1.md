# Measurement library V1

The owner CLI imports a validated, finalized Field V1 package or a stopped session from a verified recovery snapshot. No changes to the core HTTP API, archive schema, original measurements or Field ZIP contract are required. Session discovery and payload download are distinct operations. Each version is immutable. There is no last-writer-wins merge by session ID.

| Google Drive binary | Private app property `ori_library_v1` | Content |
| --- | --- | --- |
| `d-<random UUID hex>.age` | `data` | age X25519 encryption of one gzip member containing the canonical projected Field V1 ZIP |
| `i-<independent UUID hex>.age` | `index` | age X25519 encryption of one UTF-8 JSON object |

Object type, size and Drive timestamps remain visible to the service. Session identifiers, flags and source hashes belong inside the encrypted objects. The separate owner recovery queue does not issue library uploads. The sender stores a local deduplication fingerprint of the recipient and canonical summary. A persisted generated Drive ID is reused after an interrupted upload. Before sending any index, check the associated verified payload receipt in the original account. No remote delete or sharing operation is part of this protocol.

## Encrypted index

- `format` is `ori-field-library-v1`. `session_id` is a nonempty string. `sweeps` and `observations` are nonnegative JSON integers.
- `gps` and `notes` are independent boolean permissions. `audio` must be false.
- `bytes` and `sha256` describe the projected ZIP, bounded to 2,000,000,000 bytes. Hashes are lowercase SHA-256 hex. `data` contains `remote_id`, `bytes`, and `sha256` for the encrypted payload. The encrypted data limit adds 16 MiB for framing. The encrypted index limit is 512 KiB.
- The reader takes the index ID and optional trusted index hash from the operator. It accepts only an opaque Drive ID for payload lookup. It never follows links in downloaded data. The hash provided by the same transport is an integrity check. Sender authentication requires a separately trusted digest or an additional signature.

## Field projection

[Reference writer](../radioinspector/field_projection.py) and [test vectors](../tests/test_measurement_library.py) are normative for this revision. Use the [Field fixture](fixtures/field-archive-v1.orifield) to test all four consent combinations. Preserve measurement IDs, UTC intervals, integer Hz, original units, binary64 including signed zero, gaps and order. Only the allowlisted fields survive. Free-form gap reasons become `gap`. Omit audio URIs by setting them to null. Remove disallowed events and references, regenerate the GeoJSON solely from retained fixes, and recompute every member receipt.

Use uncompressed classic ZIP entries in Field order, a fixed 1980-01-01 timestamp, Unix creator, no extras, and the manifest last. Serialize compact UTF-8 JSON with sorted keys, finite numbers, Python-compatible round-trip float representation and LF terminators. Verify authenticated decryption, bounded decompression, checksums, Field validation and byte identity of a second projection under the claimed permissions before publishing a new file. An unsupported representation must fail closed. Third-party writers must reproduce canonical bytes before claiming compatibility.

## Desktop input

The snapshot reader requires an existing stopped session with a recorded end time and at least one measurement. Select by exact session ID. Read through the common SQLite snapshot decoder and keep the original timestamp strings, level bits and native units. Use the stream role for the profile label. Do not convert the node journal into Field events. Desktop V1 uses an empty event stream and track, with all three sensitive categories disabled. The result must pass the ordinary Field projection verifier on download. The source bundle must still match its digest after reading.

## Transport

The transport uses [Drive file discovery](https://developers.google.com/workspace/drive/api/guides/search-files), [pagination](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/list), [owner information](https://developers.google.com/workspace/drive/api/reference/rest/v3/about/get) and [resumable uploads](https://developers.google.com/workspace/drive/api/guides/manage-uploads). Keep the existing `drive.file` grant. Empty pages with a continuation token are valid. Reject incomplete search results and repeated page tokens. Count unreadable individual indexes separately. Listing must never request payload bytes.
