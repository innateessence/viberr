"""Serve bounded project data over the pinned model CLI's stdio tool channel."""

import base64
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
from tempfile import NamedTemporaryFile

from .artifacts import safe_path, snapshot, unpack
from .contracts import MAX_ARCHIVE, MAX_FILES, Rejected, canonical, digest, sha256

SERVER = "project_source"
SOURCE = Path("/input/source.tar")
CANDIDATE = Path("/workspace/source")
HANDOFF = Path("/input/project-setup")
CAPTURES = (Path("/input/browser"), Path("/input/native"))
SCRATCH = Path("/workspace/scratch/build")
COMPLETION = SCRATCH / "project-model.complete"
FAILURE = SCRATCH / "project-model.failed"
VISUAL_ROLES = {"reviewer-ui", "reviewer-ux"}
MODEL_ROLES = {
    "intake",
    "specification",
    "build",
    "reviewer-code",
    "reviewer-security",
    *VISUAL_ROLES,
    "decision",
}
TOOL_PAGE = 64
READ_BYTES = 12 * 1024
EDIT_BYTES = 256 * 1024
MESSAGE_BYTES = 2 * EDIT_BYTES
MAX_CALLS = 2048
MAX_TRANSFER = 4 * MAX_ARCHIVE
PNG = b"\x89PNG\r\n\x1a\n"

PATH = {"type": "string"}
OFFSET = {"type": "integer", "minimum": 0}
TREE = {"enum": ["source", "handoff", "images"]}
TOOL_SCHEMAS = {
    "list_files": (
        "List a page of filenames, modes and byte counts. Trees are source, handoff or images.",
        {"tree": TREE, "prefix": PATH, "cursor": OFFSET},
        (),
    ),
    "read_file": (
        "Read a bounded byte range of a source or handoff file. Returns text or base64 and its full-file SHA-256.",
        {
            "tree": TREE,
            "path": PATH,
            "offset": OFFSET,
            "encoding": {"enum": ["utf8", "base64"]},
        },
        ("path",),
    ),
    "search_text": (
        "Find the first literal UTF-8 match per source or handoff file, with byte offsets. Continue using next_cursor.",
        {"tree": TREE, "prefix": PATH, "cursor": OFFSET, "text": {"type": "string"}},
        ("text",),
    ),
    "edit_file": (
        "Write, replace a byte range, copy a handoff file, or delete a candidate file. Supply its current SHA-256 "
        "or null for creation. Modes are decimal 420 or 493. Without start/end the write replaces the whole file.",
        {
            "path": PATH,
            "sha256": {"type": ["string", "null"]},
            "action": {"enum": ["write", "delete", "copy_handoff"]},
            "content": {"type": "string"},
            "encoding": {"enum": ["utf8", "base64"]},
            "mode": {"enum": [0o644, 0o755]},
            "start": OFFSET,
            "end": OFFSET,
            "handoff": PATH,
        },
        ("path", "sha256", "action"),
    ),
    "read_image": (
        "View one authenticated capture from the images tree as a PNG attachment.",
        {"path": PATH},
        ("path",),
    ),
}
PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


def tool_names(role):
    if not isinstance(role, str) or role not in MODEL_ROLES:
        raise Rejected("Project model requires a registered role.")
    names = ["list_files", "read_file", "search_text"]
    if role == "build":
        names.append("edit_file")
    if role in VISUAL_ROLES:
        names.append("read_image")
    return names


def tool_command(role):
    tool_names(role)
    return ["/usr/local/bin/python", "-I", "-m", "viberr_executor.project_model", role]


def path_name(value):
    if not isinstance(value, str) or value == ".":
        raise Rejected("Choose a repository-relative file path.")
    return safe_path(value)


def bounded_integer(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise Rejected("Invalid project model range.")
    return value


def regular_bytes(path, limit):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise Rejected("Project model input is not a bounded regular file.")
        content = stream.read(limit + 1)
    if len(content) != info.st_size:
        raise Rejected("Project model input changed during reading.")
    return content


def mounted_files(root, *, images=False):
    if not root.exists() and not root.is_symlink():
        return {}
    files = {}
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise Rejected("Project model attachment root must be a directory.")
    total = 0
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise Rejected(
                "Project model attachments cannot contain links or special files."
            )
        if images and path.suffix != ".png":
            continue
        name = path_name(path.relative_to(root).as_posix())
        content = regular_bytes(path, MAX_ARCHIVE - total)
        if images and not content.startswith(PNG):
            raise Rejected("Verified visual input is not a PNG.")
        files[name] = (0o644, content)
        total += len(content)
        if len(files) > MAX_FILES:
            raise Rejected("Too many project model attachments.")
    return files


class ProjectFiles:
    def __init__(self, role, source, handoff=None, images=None, candidate=None):
        self.names = tool_names(role)
        self.trees = {
            "source": source,
            "handoff": handoff or {},
            "images": images or {},
        }
        self.candidate = candidate if role == "build" else None
        self.calls = 0
        self.transferred = 0
        self.images_read = set()

    def schema(self):
        tools = []
        for name in self.names:
            description, properties, required = TOOL_SCHEMAS[name]
            tools.append(
                {
                    "name": name,
                    "description": description,
                    "inputSchema": {
                        "type": "object",
                        "properties": properties,
                        "required": list(required),
                        "additionalProperties": False,
                    },
                }
            )
        return tools

    def call(self, name, arguments):
        self.calls += 1
        if self.calls > MAX_CALLS or self.transferred >= MAX_TRANSFER:
            raise Rejected("Project model exceeded its cumulative tool allowance.")
        if (
            not isinstance(name, str)
            or name not in self.names
            or not isinstance(arguments, dict)
        ):
            raise Rejected("Project model tool is unavailable in this role.")
        _, properties, required = TOOL_SCHEMAS[name]
        if arguments.keys() - properties.keys() or set(required) - arguments.keys():
            raise Rejected("Invalid project model tool arguments.")
        self.transferred += len(canonical(arguments))
        if self.transferred >= MAX_TRANSFER:
            raise Rejected("Project model exceeded its cumulative tool transfer.")
        if name == "edit_file":
            if self.transferred + READ_BYTES > MAX_TRANSFER:
                raise Rejected("Project model exceeded its cumulative tool transfer.")
            result = self.edit(arguments)
        elif name == "read_image":
            path = path_name(arguments["path"])
            content = self.trees["images"][path][1]
            self.transferred += len(content)
            if self.transferred > MAX_TRANSFER:
                raise Rejected("Project model exceeded its cumulative tool transfer.")
            self.images_read.add(path)
            return [
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": base64.b64encode(content).decode(),
                }
            ]
        else:
            tree = arguments.get("tree", "source")
            if (
                not isinstance(tree, str)
                or tree not in self.trees
                or tree == "images"
                and name != "list_files"
            ):
                raise Rejected("Choose a supported project data tree.")
            files = self.trees[tree]
            if name == "read_file":
                result = self.read(files, arguments)
            else:
                result = self.list_files(files, arguments, search=name == "search_text")
        content = canonical(result)
        self.transferred += len(content)
        if self.transferred > MAX_TRANSFER:
            raise Rejected("Project model exceeded its cumulative tool transfer.")
        return [{"type": "text", "text": content.decode()}]

    @staticmethod
    def list_files(files, arguments, *, search):
        prefix = arguments.get("prefix", "")
        if prefix != "":
            prefix = path_name(prefix)
        paths = sorted(
            name
            for name in files
            if name == prefix or name.startswith(prefix + "/") or not prefix
        )
        cursor = bounded_integer(arguments.get("cursor", 0), len(paths))
        end = min(cursor + TOOL_PAGE, len(paths))
        text = arguments.get("text", "")
        if search and (not isinstance(text, str) or not 0 < len(text.encode()) <= 256):
            raise Rejected("Search requires bounded literal text.")
        needle = text.encode()
        rows = []
        for name in paths[cursor:end]:
            mode, content = files[name]
            if not search:
                rows.append({"path": name, "mode": mode, "bytes": len(content)})
                continue
            offset = content.find(needle)
            if offset != -1:
                rows.append({"path": name, "offset": offset})
        return {"files": rows, "next_cursor": end if end < len(paths) else None}

    @staticmethod
    def read(files, arguments):
        mode, content = files[path_name(arguments["path"])]
        offset = bounded_integer(arguments.get("offset", 0), len(content))
        end = min(offset + READ_BYTES, len(content))
        page = content[offset:end]
        encoding = arguments.get("encoding", "utf8")
        if encoding == "utf8":
            rendered = page.decode("utf-8", errors="replace")
        elif encoding == "base64":
            rendered = base64.b64encode(page).decode()
        else:
            raise Rejected("Choose UTF-8 text or base64.")
        return {
            "mode": mode,
            "sha256": digest(content),
            "bytes": len(content),
            "content": rendered,
            "offset": offset,
            "next_offset": end if end < len(content) else None,
        }

    def edit(self, arguments):
        if self.candidate is None:
            raise Rejected("This role has no candidate write access.")
        path = path_name(arguments["path"])
        checksum = arguments["sha256"]
        if checksum is not None:
            sha256(checksum)
        files = self.trees["source"]
        previous = files.get(path)
        if checksum != (digest(previous[1]) if previous else None):
            raise Rejected(
                "Candidate file preimage changed. Read it again before editing."
            )
        action = arguments["action"]
        parents = PurePosixPath(path).parents
        if any(str(parent) in files for parent in parents) or any(
            name.startswith(path + "/") for name in files
        ):
            raise Rejected("Candidate file path conflicts with a directory.")
        target = self.candidate / path
        if action == "delete":
            if previous is None or set(arguments) != {"path", "sha256", "action"}:
                raise Rejected("Delete requires an exact existing file preimage.")
            self.check_target(target, previous)
            target.unlink()
            del files[path]
            return {"path": path, "sha256": None}

        mode, prior = previous or (0o644, b"")
        mode = arguments.get("mode", mode)
        if mode not in {0o644, 0o755}:
            raise Rejected("Use a regular or executable file mode.")
        if action == "copy_handoff":
            if arguments.keys() - {"path", "sha256", "action", "mode", "handoff"}:
                raise Rejected("Copy takes one verified handoff file.")
            content = self.trees["handoff"][path_name(arguments["handoff"])][1]
        elif action == "write" and "handoff" not in arguments:
            content = self.replacement(arguments, prior)
        else:
            raise Rejected("Choose write, delete or copy_handoff.")
        if (
            previous is None
            and len(files) >= MAX_FILES
            or sum(len(data) for _, data in files.values()) - len(prior) + len(content)
            > MAX_ARCHIVE
        ):
            raise Rejected("Candidate edit exceeds the source archive allowance.")
        self.check_target(target, previous, create=previous is None)
        temporary = None
        try:
            with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                os.fchmod(stream.fileno(), mode)
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        files[path] = (mode, content)
        return {"path": path, "sha256": digest(content)}

    def check_target(self, target, previous, *, create=False):
        assert self.candidate is not None
        for parent in reversed(target.parents):
            if not parent.is_relative_to(self.candidate):
                continue
            if create and parent != self.candidate:
                parent.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(parent.lstat().st_mode):
                raise Rejected("Candidate edit encountered a linked directory.")
        if previous is None:
            if target.exists() or target.is_symlink():
                raise Rejected("Candidate file appeared after inspection.")
        else:
            mode = 0o755 if target.lstat().st_mode & 0o111 else 0o644
            if (mode, regular_bytes(target, MAX_ARCHIVE)) != previous:
                raise Rejected("Candidate file changed after inspection.")

    @staticmethod
    def replacement(arguments, prior):
        data = arguments["content"]
        if not isinstance(data, str):
            raise Rejected("Supply literal replacement content.")
        encoding = arguments.get("encoding", "utf8")
        if encoding == "utf8":
            content = data.encode()
        elif encoding == "base64":
            content = base64.b64decode(data, validate=True)
        else:
            raise Rejected("Choose UTF-8 text or base64.")
        if len(content) > EDIT_BYTES or ("start" in arguments) != ("end" in arguments):
            raise Rejected("Candidate replacement exceeds its bounds.")
        start = bounded_integer(arguments.get("start", 0), len(prior))
        end = bounded_integer(arguments.get("end", len(prior)), len(prior))
        if end < start:
            raise Rejected("Candidate replacement has an invalid byte range.")
        return prior[:start] + content + prior[end:]


def serve(project, incoming, outgoing, *, complete=None):
    initialized = False
    listed = False
    while line := incoming.readline(MESSAGE_BYTES + 1):
        if len(line) > MESSAGE_BYTES or not line.endswith(b"\n"):
            raise Rejected("Project model tool message exceeds its bound.")
        message = json.loads(line)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise Rejected("Invalid project model tool message.")
        if "id" not in message:
            continue
        request_id = message["id"]
        if (
            type(request_id) not in (int, str)
            or isinstance(request_id, str)
            and len(request_id) > 256
        ):
            raise Rejected("Invalid project model tool message identity.")
        method = message.get("method")
        params = message.get("params", {})
        if method == "initialize" and not initialized and isinstance(params, dict):
            requested = params.get("protocolVersion")
            version = (
                requested
                if isinstance(requested, str) and requested in PROTOCOLS
                else "2025-06-18"
            )
            reply = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER, "version": "1"},
            }
            initialized = True
        elif initialized and method == "tools/list":
            reply = {"tools": project.schema()}
            listed = True
        elif initialized and method == "tools/call" and isinstance(params, dict):
            try:
                reply = {
                    "content": project.call(
                        params.get("name"), params.get("arguments", {})
                    )
                }
            except (ValueError, OSError, KeyError, RecursionError, TypeError):
                reply = {
                    "isError": True,
                    "content": [
                        {
                            "type": "text",
                            "text": "Project tool rejected this path, range, change or allowance. Read the current file before editing.",
                        }
                    ],
                }
        elif method == "ping":
            reply = {}
        else:
            outgoing.write(
                canonical(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": "Method unavailable."},
                    }
                )
                + b"\n"
            )
            outgoing.flush()
            continue
        outgoing.write(
            canonical({"jsonrpc": "2.0", "id": request_id, "result": reply}) + b"\n"
        )
        outgoing.flush()
        if (
            complete is not None
            and listed
            and set(project.trees["images"]) == project.images_read
        ):
            complete.touch(exist_ok=False)
            complete = None


def visual_files():
    return {
        f"{root.name}/{name}": entry
        for root in CAPTURES
        for name, entry in mounted_files(root, images=True).items()
    }


def main():
    (role,) = sys.argv[1:]
    tool_names(role)
    os.environ.clear()
    source = unpack(regular_bytes(SOURCE, MAX_ARCHIVE))
    with (SCRATCH / "project-model.started").open("xb"):
        pass
    candidate = CANDIDATE if role == "build" else None
    if candidate is not None and unpack(snapshot(candidate)) != source:
        raise Rejected("Initial candidate differs from the protected source.")
    handoff = mounted_files(HANDOFF) if candidate is not None else {}
    images = visual_files() if role in VISUAL_ROLES else {}
    project = ProjectFiles(role, source, handoff, images, candidate)
    serve(project, sys.stdin.buffer, sys.stdout.buffer, complete=COMPLETION)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, RecursionError):
        try:
            FAILURE.touch(exist_ok=False)
        except OSError:
            pass
        raise SystemExit("The protected project model tool session failed.") from None
