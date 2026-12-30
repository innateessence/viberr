# Publisher artifact resolution

The credential-free tool resolver can acquire public packages directly from
`registry.npmjs.org` without a built-in release list. A request such as
`{"name":"npm:uglify-js","version":"^3.19.0","root":"web"}` selects the highest
matching stable release. The resolver accepts exact, caret and tilde versions
with three numeric components, and public scoped identities such as
`npm:@scope/name`. An omitted root or `.` selects the repository root. Each
root can have one version of a tool. The resolver records an exact version for
each request. Tool installation paths must be disjoint across roots.

The frozen execution policy must authorize `registry.npmjs.org`. The runner
issues a grant for the active setup operation and its requested publisher
hosts. The image-owned fetcher derives metadata and archive paths from the
requested identity and version. It sends only those paths and standard HTTP
headers to the registry. The authorization token stays with the tunnel.
Package metadata must identify the exact registry tarball and provide a
canonical SHA-512 integrity value. Trusted callers can pass a normalized
`NpmLock` with the package name, exact version, canonical URL and hexadecimal
SHA-512. If the lock also supplies a compressed byte count or SHA-256, the
fetcher verifies those values. Any disagreement blocks acquisition. Scanning
the source for npm locks and passing the matching entries to the fetcher
belongs to the JavaScript dependency resolution work in MR 06.

The fetcher rejects redirects and verifies the archive in a bounded stream.
It measures the compressed size and records a SHA-256 digest alongside the
registry SHA-512. The exact registry URL, size and both digests remain in the
package pin. The setup log records matching registry and archive evidence.
Python's HTTP client rejects truncated chunk payloads and a missing final
zero-length chunk. It can accept EOF in the ignored trailer section after the
zero-length chunk. Verification uses the full payload and ignores trailers.

The archive is staged under `npm/<package>` or `roots/<root>/npm/<package>`
and must contain a matching regular `package.json`. The resolver does not
invoke npm or run package code. Dependency trees, lifecycle hooks, executable
shims and offline smoke checks belong to the subsequent workspace preparation
and JavaScript resolution steps.
