# Verified public project inputs

Automatic project setup requests exact public HTTPS artifact URLs and stages
the verified bytes at the requested relative paths. The registered worker
policy, project execution policy and current scoped runner grant authorize
downloads. Approval for documentation consultation applies only to reading
the approved pages. The worker checks
every reference independently, including those discovered by an offline
project tool. The grant belongs to the acquisition process and ends with that
operation.

The downloader follows published directory links from the approved root.
The exact artifact and its integrity metadata must be listed in the same
published directory. Supported evidence includes an exact URL and SHA-256 in
published JSON, a named SHA checksum row with optional size, or a linked
SHA-256 or SHA-512 sidecar. A project can suggest the metadata URL. The worker
verifies the public link and the integrity evidence before streaming the
artifact. Disallowed paths, redirects, missing published links, unsupported
integrity evidence and mismatched bytes hold setup. The receipt identifies
the bytes, size and provenance for offline staging. A cached copy may replace
the artifact transfer only after the downloader checks the current grant,
published evidence and the cached bytes. Every setup starts with fresh
writable storage.

Package names, version constraints, registry metadata formats and archive
installation are decisions the agent and project tools make. The worker
stages the verified bytes read-only. Project setup, resolution helpers and
checks run in the offline sandbox. Supplemental batches share the original
deadline and cumulative transfer, storage and operation limits.

See [environment preparation](environment-preparation.md) and the
[project setup contract](project-setup-contract.md).

## Archived tool resolver

Older Automatic receipts can contain npm package identities, selected
releases, registry integrity digests and scoped installation targets. The
[archived resolver documentation](https://github.com/innateessence/viberr/blob/f981e7585af3/docs/publisher-artifact-resolution.md)
describes that format. Use the matching worker image to reconcile
in-flight legacy operations. An archived package pin or tool resolution
receipt grants no authority for a new setup.
