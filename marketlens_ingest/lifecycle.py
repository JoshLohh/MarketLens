"""Local release publication and selection; never grants answer permission.

Only a single staged draft (one to three source records) is supported here.
Every usable read/selection/rollback needs the caller's source records, encoder,
cache and complete collection snapshot again. No service or vector encoding is invoked.
Content hashes detect inconsistent bytes, not an owner rewriting the whole store.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .collection import _missing_windows, _prepare_verified_collection, collection_name
from .embeddings import _vector_bytes, _window_description
from .release import _canonical, MAX_DOCUMENTS_PER_BATCH, MAX_RAW_BYTES_PER_BATCH
from .staging import _check_input_budget, _payloads


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_MAX_RECORD_BYTES = 8_000_000
_MAX_RELEASES = 128
_TEMP = re.compile(r"\.release-[0-9a-f]{32}\Z")


class SelectionUncertainError(OSError):
    """The pointer was replaced but directory durability was not confirmed.

    Reread with read_selected_release and inputs for the visible active release
    before deciding whether to retry. Never assume the old selection survived.
    """


def _hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _identity(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("A full lowercase release or draft hash is required")
    return value


def _private(info, *, directory: bool = False) -> None:
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not kind or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private owned directory or single-link regular file")


@contextmanager
def _safe_directory(directory):
    """Pin an absolute directory without following any symlink component."""
    raw = os.fspath(directory)
    if (not isinstance(raw, str) or not raw.startswith("/") or raw.startswith("//") or "\0" in raw
            or any(part in (".", "..") for part in raw.split("/"))):
        raise ValueError("Use an absolute directory without dot or parent components")
    root = Path(raw)
    pilot = (Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local").resolve()
    if root == pilot or root.is_relative_to(pilot) or pilot.is_relative_to(root):
        raise ValueError("Release paths must be separate from the fixed pilot")
    # Inode checks also cover alternate case spellings on macOS filesystems.
    protected = {(info.st_dev, info.st_ino) for path in (pilot, *pilot.parents)
                 if path.exists() for info in (path.stat(),)}
    pilot_info = pilot.stat() if pilot.exists() else None
    pilot_key = (pilot_info.st_dev, pilot_info.st_ino) if pilot_info is not None else None
    descriptor = os.open("/", _DIR)
    try:
        for component in root.parts[1:]:
            child = os.open(component, _DIR, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) == pilot_key:
                raise ValueError("Release paths must be separate from the fixed pilot")
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) in protected:
            raise ValueError("Release paths must be separate from the fixed pilot")
        _private(info, directory=True)
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _child(parent: int, name: str):
    descriptor = os.open(name, _DIR, dir_fd=parent)
    try:
        _private(os.fstat(descriptor), directory=True)
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _locked(directory):
    with _safe_directory(directory) as root:
        # Staging and publication share the same lock. Read operations create
        # nothing; an absent staging lock is an invalid/incomplete input.
        lock = os.open(".draft.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        try:
            _private(os.fstat(lock))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Library already has a reader or writer") from None
            yield root
        finally:
            os.close(lock)


def _read(root: int, name: str, limit: int) -> bytes:
    descriptor = os.open(name, _READ, dir_fd=root)
    try:
        before = os.fstat(descriptor)
        _private(before)
        if before.st_size > limit:
            raise ValueError("Release input exceeds its byte limit")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            payload = handle.read(limit + 1)
        after = os.fstat(descriptor)
        if (len(payload) != before.st_size or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
            raise ValueError("Release input changed while reading")
        _private(after)
        return payload
    finally:
        os.close(descriptor)


def _json(payload: bytes):
    try:
        value = json.loads(payload)
        if _canonical(value) != payload:
            raise ValueError("Noncanonical JSON")
        return value
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        raise ValueError("Invalid canonical release JSON") from None


def _exact_files(root: int, expected: dict[str, bytes]) -> None:
    if set(os.listdir(root)) != set(expected):
        raise ValueError("Staged draft is incomplete or contains unexpected files")
    for name, payload in expected.items():
        if _read(root, name, len(payload)) != payload:
            raise ValueError("Staged draft differs from supplied sources")


def _verified_metadata(root, draft_hash, records, encoder, cache_directory, schema, observed,
                       max_draft_bytes):
    """Return metadata, draft and the exact privately verified vector plan."""
    _identity(draft_hash)
    _check_input_budget(records, max_draft_bytes)
    draft, top, raw = _payloads(records, encoder)
    if draft["manifest_sha256"] != draft_hash:
        raise ValueError("Draft identity differs from supplied sources")
    if sum(map(len, top.values())) + sum(map(len, raw.values())) > max_draft_bytes:
        raise ValueError("Staged draft exceeds its logical byte limit")
    with _child(root, "draft-" + draft_hash) as stage:
        if set(os.listdir(stage)) != set(top) | {"raw"}:
            raise ValueError("Staged draft is incomplete or contains unexpected files")
        for name, payload in top.items():
            if _read(stage, name, len(payload)) != payload:
                raise ValueError("Staged draft differs from supplied sources")
        with _child(stage, "raw") as sources:
            _exact_files(sources, raw)
    if any(doc["metadata_conflict"] for doc in draft["manifest"]["documents"]):
        raise ValueError("Conflicting source metadata needs review")
    vectors = []
    with _safe_directory(cache_directory) as cache:
        for window in draft["windows"]:
            entry = _json(_read(cache, window["window_id"] + ".json", 50_000))
            if (not isinstance(entry, dict)
                    or set(entry) != {"window_id", "description", "vector", "vector_sha256"}
                    or entry["window_id"] != window["window_id"]
                    or _canonical(entry["description"]) != _canonical(_window_description(window))
                    or _hash(_vector_bytes(entry["vector"])) != entry["vector_sha256"]):
                raise ValueError("Cached window identity or vector mismatch")
            vectors.append(entry["vector"])
    plan = _prepare_verified_collection(draft, vectors)
    if (not isinstance(observed, list) or len(observed) != len(plan["objects"])
            or any(not isinstance(item, dict) or set(item) != {"id", "properties", "vector"}
                   for item in observed)):
        raise ValueError("A complete exact collection snapshot is required")
    if _missing_windows(plan, schema, observed):
        raise ValueError("Collection snapshot is incomplete")
    metadata = {"schema": "marketlens-local-release-v1", "draft_sha256": draft_hash,
            "draft_manifest": draft["manifest"], "encoder_identity": encoder.identity,
            "collection_sha256": plan["collection_sha256"], "collection_name": plan["collection_name"],
            "collection_schema_sha256": _hash(_canonical(schema)),
            "collection_windows": [{key: item[key] for key in ("id", "properties", "vector_sha256")}
                                   for item in plan["objects"]],
            "snapshot_verification": "supplied_complete_snapshot_only", "answer_permitted": False}
    return metadata, draft, plan


def _read_release(releases: int, release_hash: str) -> dict:
    _identity(release_hash)
    payload = _read(releases, release_hash + ".json", _MAX_RECORD_BYTES)
    record = _json(payload)
    if (not isinstance(record, dict) or _hash(payload) != release_hash
            or record.get("schema") != "marketlens-local-release-v1"
            or record.get("answer_permitted") is not False
            or record.get("collection_name") != collection_name(record.get("collection_sha256"))):
        raise ValueError("Release metadata identity mismatch")
    return record


def _read_selection(root: int, releases: int) -> dict:
    wrapper = _json(_read(root, "active.json", 2_000))
    if not isinstance(wrapper, dict) or set(wrapper) != {"selection", "selection_sha256"}:
        raise ValueError("Invalid selection record")
    selection = wrapper["selection"]
    if (not isinstance(selection, dict)
            or set(selection) != {"schema", "active", "previous", "generation", "answer_permitted"}
            or selection["schema"] != "marketlens-local-selection-v1"
            or selection["answer_permitted"] is not False
            or type(selection["generation"]) is not int or selection["generation"] < 0
            or wrapper["selection_sha256"] != _hash(_canonical(selection))):
        raise ValueError("Invalid selection integrity or schema")
    active, previous = selection["active"], selection["previous"]
    if active is None:
        if previous is not None or selection["generation"] != 0:
            raise ValueError("Invalid empty selection")
    else:
        if selection["generation"] == 0 or previous == active:
            raise ValueError("Invalid active/previous selection")
        _read_release(releases, active)
        if previous is not None:
            _read_release(releases, previous)
    return selection


def _temporary(root: int, payload: bytes) -> str:
    name = ".release-" + secrets.token_hex(16)
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        os.unlink(name, dir_fd=root)
        raise
    return name


def _write_selection(root: int, selection: dict) -> None:
    payload = _canonical({"selection": selection, "selection_sha256": _hash(_canonical(selection))})
    temporary = _temporary(root, payload)
    try:
        os.replace(temporary, "active.json", src_dir_fd=root, dst_dir_fd=root)
        try:
            os.fsync(root)
        except OSError as error:
            raise SelectionUncertainError("Selection replaced; reread and reverify before retrying") from error
    finally:
        # The temporary name is gone after a successful replacement.
        try:
            os.unlink(temporary, dir_fd=root)
        except FileNotFoundError:
            pass


@contextmanager
def _store(root: int, *, initialize: bool = False):
    names = set(os.listdir(root))
    if "releases" not in names:
        if not initialize or "active.json" in names:
            raise ValueError("Missing or incomplete release store")
        os.mkdir("releases", 0o700, dir_fd=root)
        os.fsync(root)
        _write_selection(root, {"schema": "marketlens-local-selection-v1", "active": None,
                                "previous": None, "generation": 0, "answer_permitted": False})
    with _child(root, "releases") as releases:
        names = os.listdir(releases)
        if len(names) > _MAX_RELEASES:
            raise ValueError("Retained release metadata limit reached")
        for name in names:
            if not (re.fullmatch(r"[0-9a-f]{64}\.json", name) or _TEMP.fullmatch(name)):
                raise ValueError("Unexpected release store entry")
            # Uncommitted regular temporary files are never release candidates.
            info = os.stat(name, dir_fd=releases, follow_symlinks=False)
            _private(info)
            if info.st_size > _MAX_RECORD_BYTES:
                raise ValueError("Retained release metadata exceeds its byte limit")
        selection = _read_selection(root, releases)
        yield releases, selection


def _verify_release(root, releases, release_hash, records, encoder, cache_directory, schema,
                    observed, max_draft_bytes):
    record = _read_release(releases, release_hash)
    expected, draft, plan = _verified_metadata(root, record.get("draft_sha256"), records, encoder,
                                               cache_directory, schema, observed, max_draft_bytes)
    if _canonical(record) != _canonical(expected):
        raise ValueError("Release no longer matches its source, embedding or collection inputs")
    return record, draft, plan


def publish_release(directory, draft_hash: str, records, encoder, cache_directory,
                    schema: dict, observed: list[dict], *, max_draft_bytes: int) -> str:
    """Seal a reverified staged single draft locally; do not select it or permit answers."""
    with _locked(directory) as root:
        record, _, _ = _verified_metadata(root, draft_hash, records, encoder, cache_directory,
                                          schema, observed, max_draft_bytes)
        payload = _canonical(record)
        if len(payload) > _MAX_RECORD_BYTES:
            raise ValueError("Release metadata exceeds its byte limit")
        identity = _hash(payload)
        with _store(root, initialize=True) as (releases, _):
            name = identity + ".json"
            if name in os.listdir(releases):
                if _read(releases, name, _MAX_RECORD_BYTES) != payload:
                    raise ValueError("Immutable release metadata differs")
            else:
                if len(os.listdir(releases)) >= _MAX_RELEASES:
                    raise ValueError("Retained release metadata limit reached")
                temporary = _temporary(releases, payload)
                try:
                    os.link(temporary, name, src_dir_fd=releases, dst_dir_fd=releases, follow_symlinks=False)
                finally:
                    os.unlink(temporary, dir_fd=releases)
            os.fsync(releases)
        return identity


def verify_release(directory, release_hash: str, records, encoder, cache_directory,
                   schema: dict, observed: list[dict], *, max_draft_bytes: int) -> dict:
    """Return a freshly reverified retained record; selection is unchanged."""
    with _locked(directory) as root, _store(root) as (releases, _):
        record, _, _ = _verify_release(root, releases, release_hash, records, encoder, cache_directory,
                                       schema, observed, max_draft_bytes)
        return record


def _select(directory, release_hash, records, encoder, cache_directory, schema, observed,
            max_draft_bytes, *, rollback=False, read=False):
    with _locked(directory) as root, _store(root) as (releases, selection):
        target = selection["active"] if read else selection["previous"] if rollback else release_hash
        if target is None:
            raise ValueError("No retained previous release" if rollback else "No active release")
        record, _, _ = _verify_release(root, releases, target, records, encoder, cache_directory,
                                       schema, observed, max_draft_bytes)
        if not read:
            # Also make a fully written record recovered after an interrupted
            # publication durable before allowing the pointer to reference it.
            os.fsync(releases)
        if not read and target != selection["active"]:
            selection = {**selection, "active": target, "previous": selection["active"],
                         "generation": selection["generation"] + 1}
            _write_selection(root, selection)
        elif not read:
            try:
                os.fsync(root)
            except OSError as error:
                raise SelectionUncertainError("Selection visible; durability is unconfirmed") from error
        return {"selection": selection, "release": record, "answer_permitted": False}


def select_release(directory, release_hash: str, records, encoder, cache_directory,
                   schema: dict, observed: list[dict], *, max_draft_bytes: int) -> dict:
    """Explicitly select a retained reverified release, atomically retaining the old ID."""
    _identity(release_hash)
    return _select(directory, release_hash, records, encoder, cache_directory, schema, observed,
                   max_draft_bytes)


def read_selected_release(directory, records, encoder, cache_directory,
                          schema: dict, observed: list[dict], *, max_draft_bytes: int) -> dict:
    """Read one pinned selection only after fresh source/cache/snapshot verification."""
    return _select(directory, None, records, encoder, cache_directory, schema, observed,
                   max_draft_bytes, read=True)


def _private_records(records, max_draft_bytes):
    """Bound flat source observations before copying them for a search session."""
    _check_input_budget(records, max_draft_bytes)
    if (not 1 <= len(records) <= MAX_DOCUMENTS_PER_BATCH
            or sum(len(raw) for _, raw in records) > MAX_RAW_BYTES_PER_BATCH):
        raise ValueError("A search session needs one to three bounded source records")
    copied = []
    for observation, raw in records:
        if not isinstance(observation, dict) or len(observation) > 32:
            raise ValueError("Invalid or oversized source metadata")
        for key, value in observation.items():
            if (not isinstance(key, str) or len(key) > 64
                    or type(value) not in (str, int, type(None))
                    or isinstance(value, str) and len(value) > 100_000
                    or type(value) is int and value.bit_length() > 64):
                raise ValueError("Source metadata must contain bounded primitive values")
        private = dict(observation)
        if len(_canonical(private)) > 100_000:
            raise ValueError("Source metadata exceeds the session byte limit")
        # Strings/integers/None and raw bytes are immutable; the new dictionary
        # and list sever all mutable aliases before source verification begins.
        copied.append((private, raw))
    return copied


def _load_selected_release(directory, records, encoder, cache_directory,
                           schema, observed, *, max_draft_bytes, include_vectors=False):
    """Privately load exactly one verified selection and its contents under one lock.

    This internal search seam never initializes or writes state. Its returned
    copy stays pinned even if selection or on-disk inputs later change. Opening
    another session repeats all verification against the then-current pointer.
    """
    if type(include_vectors) is not bool:
        raise ValueError("Invalid vector snapshot option")
    with _locked(directory) as root, _store(root) as (releases, selection):
        if selection["active"] is None:
            raise ValueError("No active release")
        private = _private_records(records, max_draft_bytes)
        record, draft, plan = _verify_release(root, releases, selection["active"], private, encoder,
                                              cache_directory, schema, observed, max_draft_bytes)
        result = {"selection": selection, "release": record, "draft": draft,
                  "records": private, "answer_permitted": False}
        if include_vectors:
            result["collection_plan"] = plan
        return result


def rollback_release(directory, records, encoder, cache_directory,
                     schema: dict, observed: list[dict], *, max_draft_bytes: int) -> dict:
    """Select only the pointer's retained previous release after full revalidation."""
    return _select(directory, None, records, encoder, cache_directory, schema, observed,
                   max_draft_bytes, rollback=True)
