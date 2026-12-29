"""Verify the bounded Git pack carried by a retained private candidate."""

from hashlib import sha1, sha256
import re
import zlib

from .private_fix import safe_diff


MAX_PACK_OBJECTS = 12_000
MAX_EXPANDED_BYTES = 24 * 1024 * 1024
MAX_TREE_ENTRIES = 50_000
MAX_EXPANDED_PATHS = 50_000
MAX_EXPANDED_PATH_BYTES = 16 * 1024 * 1024
MAX_PATH_BYTES = 512
MAX_PATH_DEPTH = 64
CHUNK_BYTES = 8192
OBJECT_TYPES = {1: b"commit", 2: b"tree", 3: b"blob"}
INVALID = "The retained Git pack is malformed or incomplete."
SENSITIVE = "The private candidate contains sensitive material."


class RetainedPackError(ValueError):
    pass


def read_object(pack, offset, remaining):
    if offset >= len(pack):
        raise RetainedPackError(INVALID)
    first = pack[offset]
    offset += 1
    kind = OBJECT_TYPES.get((first >> 4) & 7)
    if kind is None:
        raise RetainedPackError(INVALID)
    size = first & 15
    shift = 4
    while first & 128:
        if offset >= len(pack) or shift > 25:
            raise RetainedPackError(INVALID)
        first = pack[offset]
        offset += 1
        size |= (first & 127) << shift
        shift += 7
    if size > remaining:
        raise RetainedPackError(
            "The retained Git pack exceeds its expanded size limit."
        )

    reader = zlib.decompressobj()
    content = bytearray()
    try:
        while not reader.eof and offset < len(pack):
            end = min(offset + CHUNK_BYTES, len(pack))
            content.extend(reader.decompress(pack[offset:end], size - len(content) + 1))
            if len(content) > size or reader.unconsumed_tail:
                raise RetainedPackError(INVALID)
            offset = end - len(reader.unused_data)
    except zlib.error:
        raise RetainedPackError(INVALID) from None
    if not reader.eof or len(content) != size:
        raise RetainedPackError(INVALID)
    return kind, bytes(content), offset


def read_objects(pack, checksum):
    trailer = checksum().digest_size
    if (
        len(pack) <= 12 + trailer
        or pack[:4] != b"PACK"
        or int.from_bytes(pack[4:8], "big") not in {2, 3}
        or checksum(pack[:-trailer]).digest() != pack[-trailer:]
    ):
        raise RetainedPackError(INVALID)
    count = int.from_bytes(pack[8:12], "big")
    if not 0 < count <= MAX_PACK_OBJECTS:
        raise RetainedPackError("The retained Git pack has an invalid object count.")
    content = memoryview(pack)[:-trailer]
    objects = {}
    offset = 12
    remaining = MAX_EXPANDED_BYTES
    for _ in range(count):
        kind, raw, offset = read_object(content, offset, remaining)
        remaining -= len(raw)
        identity = checksum(kind + b" " + str(len(raw)).encode("ascii") + b"\0")
        identity.update(raw)
        key = identity.digest()
        if key in objects:
            raise RetainedPackError(INVALID)
        objects[key] = (kind, raw)
    if offset != len(content):
        raise RetainedPackError(INVALID)
    return objects


def commit_trees(objects, base, head, tree):
    commits = set()
    trees = []
    while head != base:
        if len(commits) == 3 or head in commits or head not in objects:
            raise RetainedPackError(INVALID)
        kind, raw = objects[head]
        headers, separator, _ = raw.partition(b"\n\n")
        lines = headers.split(b"\n")
        if (
            kind != b"commit"
            or not separator
            or len(lines) != 4
            or any(
                not line.startswith(prefix)
                for line, prefix in zip(
                    lines,
                    (b"tree ", b"parent ", b"author ", b"committer "),
                    strict=True,
                )
            )
        ):
            raise RetainedPackError(INVALID)
        tree_text, parent_text = lines[0][5:], lines[1][7:]
        if any(
            len(entry) != 2 * len(base) or not re.fullmatch(b"[0-9a-f]+", entry)
            for entry in (tree_text, parent_text)
        ):
            raise RetainedPackError(INVALID)
        commit_tree = bytes.fromhex(tree_text.decode("ascii"))
        if not trees and commit_tree != tree:
            raise RetainedPackError(INVALID)
        commits.add(head)
        trees.append(commit_tree)
        head = bytes.fromhex(parent_text.decode("ascii"))
    if not commits:
        raise RetainedPackError(INVALID)
    return commits, trees


def read_tree(raw, hash_size, remaining, secrets):
    entries = []
    seen = set()
    offset = 0
    last = b""
    while offset < len(raw):
        end = raw.find(b"\0", offset)
        if remaining == 0 or end < 0 or end + 1 + hash_size > len(raw):
            raise RetainedPackError(INVALID)
        mode, _, name = raw[offset:end].partition(b" ")
        if mode not in {b"40000", b"100644", b"100755"}:
            raise RetainedPackError(INVALID)
        directory = mode == b"40000"
        ordered = name + b"/" if directory else name
        if (
            not name
            or len(name) > MAX_PATH_BYTES
            or b"/" in name
            or name.lower() in {b".", b"..", b".git"}
            or name in seen
            or ordered <= last
        ):
            raise RetainedPackError(INVALID)
        try:
            text = name.decode("utf-8")
        except UnicodeError:
            raise RetainedPackError(INVALID) from None
        if not safe_diff(text, secrets):
            raise RetainedPackError(SENSITIVE)
        last = ordered
        seen.add(name)
        offset = end + 1 + hash_size
        entries.append((name, raw[end + 1 : offset], directory))
        remaining -= 1
    return entries, remaining


def inspect_paths(roots, trees, secrets, remaining_paths, remaining_bytes):
    pending = [(root, b"", 0) for root in set(roots)]
    visited = set()
    files = set()
    while pending:
        tree, prefix, depth = pending.pop()
        if tree not in trees:
            raise RetainedPackError(INVALID)
        visited.add(tree)
        # Shared trees must be inspected again under each distinct parent path.
        for name, identity, directory in trees[tree]:
            path = prefix + b"/" + name if prefix else name
            remaining_paths -= 1
            remaining_bytes -= len(path)
            if (
                remaining_paths < 0
                or remaining_bytes < 0
                or len(path) > MAX_PATH_BYTES
                or depth >= MAX_PATH_DEPTH
            ):
                raise RetainedPackError(
                    "The retained Git pack exceeds its path limits."
                )
            if prefix and not safe_diff(path.decode("utf-8"), secrets):
                raise RetainedPackError(SENSITIVE)
            if directory:
                pending.append((identity, path, depth + 1))
            else:
                files.add(identity)
    return visited, files, remaining_paths, remaining_bytes


def verify_pack(pack, *, base_sha, base_tree_sha, head_sha, tree_sha, secrets=()):
    """Verify complete tree metadata, with pre-existing blobs proved by the base tree."""
    base, base_tree, head, tree = map(
        bytes.fromhex, (base_sha, base_tree_sha, head_sha, tree_sha)
    )
    checksum = sha1 if len(base) == 20 else sha256
    objects = read_objects(pack, checksum)
    commits, roots = commit_trees(objects, base, head, tree)
    trees = {}
    remaining = MAX_TREE_ENTRIES
    for identity, (kind, raw) in objects.items():
        if kind == b"tree":
            trees[identity], remaining = read_tree(raw, len(base), remaining, secrets)
        elif not safe_diff(raw.decode("utf-8", errors="surrogateescape"), secrets):
            raise RetainedPackError(SENSITIVE)
    base_trees, base_blobs, paths_left, bytes_left = inspect_paths(
        [base_tree], trees, secrets, MAX_EXPANDED_PATHS, MAX_EXPANDED_PATH_BYTES
    )
    candidate_trees, candidate_blobs, _, _ = inspect_paths(
        roots, trees, secrets, paths_left, bytes_left
    )
    packed_blobs = {
        identity for identity, (kind, _) in objects.items() if kind == b"blob"
    }
    new_blobs = candidate_blobs - base_blobs
    expected = commits | base_trees | candidate_trees | new_blobs
    if objects.keys() != expected or packed_blobs != new_blobs:
        raise RetainedPackError(INVALID)
