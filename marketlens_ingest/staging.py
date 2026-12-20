"""Durably stage a non-activatable draft in a separate private directory.

This module neither downloads filings nor encodes vectors. A staged draft has
no activation path and is not a verified operational release.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .release import (_canonical, combine_drafts, draft_release, MAX_RAW_BYTES_PER_BATCH,
                      MAX_RECORDS_IN_COMBINED_DRAFT)


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
_TEMP = re.compile(r"\.stage-[0-9a-f]{32}\Z")


def _check_private_directory(descriptor: int) -> None:
    info = os.fstat(descriptor)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Staging requires a private directory owned by the current user")


@contextmanager
def _root_directory(directory: Path, *, exclusive: bool):
    root = Path(directory).resolve(strict=True)
    pilot = (Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus" / "local").resolve()
    if root == pilot or root.is_relative_to(pilot) or pilot.is_relative_to(root):
        raise ValueError("Staging must be separate from the pilot")
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        _check_private_directory(root_fd)
        flags = (os.O_RDWR | os.O_CREAT) if exclusive else os.O_RDONLY
        lock_fd = os.open(".draft.lock", flags | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=root_fd)
        with os.fdopen(lock_fd, "r+b" if exclusive else "rb") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError("Invalid staging lock")
            try:
                fcntl.flock(lock.fileno(), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Staging directory is busy") from None
            yield root_fd
    finally:
        os.close(root_fd)


def _open_private_child(parent: int, name: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
    descriptor = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        _check_private_directory(descriptor)
    except Exception:
        os.close(descriptor)
        raise
    return descriptor


def _payloads(records, encoder):
    draft = draft_release(records, encoder)
    metadata = _canonical({"manifest": draft["manifest"], "manifest_sha256": draft["manifest_sha256"]})
    top = {"manifest.json": metadata, "passages.json": _canonical(draft["passages"]),
           "windows.json": _canonical(draft["windows"])}
    raw = {observation["version_id"] + ".html": content for observation, content in records}
    return draft, top, raw


def _check_input_budget(records, max_draft_bytes: int) -> None:
    if type(max_draft_bytes) is not int or max_draft_bytes < 1:
        raise ValueError("A positive draft byte limit is required")
    if not isinstance(records, list) or any(not isinstance(item, tuple) or len(item) != 2
                                            or not isinstance(item[1], bytes) for item in records):
        raise ValueError("Invalid supplied source records")
    if sum(len(item[1]) for item in records) > max_draft_bytes:
        raise ValueError("Source bytes exceed the draft byte limit")


def _file_matches(directory: int, name: str, expected: bytes) -> bool:
    try:
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(expected):
            raise ValueError("Staged file differs from the draft")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            if handle.read(len(expected) + 1) != expected:
                raise ValueError("Staged file differs from the draft")
        return True
    finally:
        os.close(descriptor)


def _read_bounded(directory: int, name: str, limit: int) -> bytes:
    descriptor = os.open(name, _FILE_FLAGS, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Invalid or oversized staged file")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            value = handle.read(limit + 1)
        if len(value) != info.st_size:
            raise ValueError("Staged file changed while reading")
        return value
    finally:
        os.close(descriptor)


def _scan(directory: int, expected: dict[str, bytes], *, allow_raw: bool = False) -> int:
    total = 0
    names = os.listdir(directory)
    if len(names) > 1_000:
        raise ValueError("Too many staging directory entries")
    for name in names:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if allow_raw and name == "raw":
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Invalid raw-document directory")
            continue
        if not stat.S_ISREG(info.st_mode) or not (name in expected or _TEMP.fullmatch(name)):
            raise ValueError("Unexpected item in draft staging directory")
        total += info.st_size
    return total


def _write_missing(directory: int, name: str, payload: bytes) -> None:
    if _file_matches(directory, name, payload):
        return
    temporary = ".stage-" + secrets.token_hex(16)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                         0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)
    except BaseException:
        # Keep any interrupted temporary file for inspection and count it on retry.
        raise


def _check_files(stage_fd: int, raw_fd: int, top: dict[str, bytes], raw: dict[str, bytes],
                 max_draft_bytes: int, *, require_complete: bool) -> tuple[int, list[tuple[int, str, bytes]]]:
    if type(max_draft_bytes) is not int or max_draft_bytes < 1:
        raise ValueError("A positive draft byte limit is required")
    current = _scan(stage_fd, top, allow_raw=True) + _scan(raw_fd, raw)
    missing = []
    for descriptor, files in ((stage_fd, top), (raw_fd, raw)):
        for name, payload in files.items():
            if not _file_matches(descriptor, name, payload):
                missing.append((descriptor, name, payload))
    if require_complete and missing:
        raise ValueError("Staged draft is incomplete")
    if current + sum(len(payload) for _, _, payload in missing) > max_draft_bytes:
        raise ValueError("Staged draft exceeds its logical byte limit")
    return current, missing


def stage_draft(directory: Path, records: list[tuple[dict, bytes]], encoder, *, max_draft_bytes: int) -> str:
    """Store supplied sources and a draft safely; return its manifest hash.

    The caller must obtain authorization and set broader resource limits before
    using real filings. The byte limit covers logical files in this draft only,
    including retained interrupted temporary files; it is not a disk quota.
    """
    _check_input_budget(records, max_draft_bytes)
    draft, top, raw = _payloads(records, encoder)
    identity = draft["manifest_sha256"]
    with _root_directory(directory, exclusive=True) as root_fd:
        stage_fd = _open_private_child(root_fd, "draft-" + identity, create=True)
        try:
            raw_fd = _open_private_child(stage_fd, "raw", create=True)
            try:
                _, missing = _check_files(stage_fd, raw_fd, top, raw, max_draft_bytes, require_complete=False)
                for descriptor, name, payload in missing:
                    _write_missing(descriptor, name, payload)
                _check_files(stage_fd, raw_fd, top, raw, max_draft_bytes, require_complete=True)
            finally:
                os.close(raw_fd)
        finally:
            os.close(stage_fd)
    return identity


def verify_staged_draft(directory: Path, draft_hash: str, records: list[tuple[dict, bytes]], encoder,
                        *, max_draft_bytes: int) -> None:
    """Compare stored draft files with supplied source bytes and a fresh plan."""
    if not isinstance(draft_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", draft_hash):
        raise ValueError("Invalid draft hash")
    _check_input_budget(records, max_draft_bytes)
    draft, top, raw = _payloads(records, encoder)
    identity = draft["manifest_sha256"]
    if draft_hash != identity:
        raise ValueError("Draft hash does not match supplied sources")
    with _root_directory(directory, exclusive=False) as root_fd:
        stage_fd = _open_private_child(root_fd, "draft-" + identity, create=False)
        try:
            raw_fd = _open_private_child(stage_fd, "raw", create=False)
            try:
                _check_files(stage_fd, raw_fd, top, raw, max_draft_bytes, require_complete=True)
            finally:
                os.close(raw_fd)
        finally:
            os.close(stage_fd)


def load_staged_draft(directory: Path, draft_hash: str, encoder, *, max_draft_bytes: int) -> dict:
    """Rebuild a staged draft and return it with its local source records; never activate it."""
    if (not isinstance(draft_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", draft_hash)
            or type(max_draft_bytes) is not int or max_draft_bytes < 1):
        raise ValueError("Invalid draft identity or byte limit")
    with _root_directory(directory, exclusive=False) as root_fd:
        stage_fd = _open_private_child(root_fd, "draft-" + draft_hash, create=False)
        try:
            raw_fd = _open_private_child(stage_fd, "raw", create=False)
            try:
                raw_names = os.listdir(raw_fd)
                if len(raw_names) > 1_000:
                    raise ValueError("Too many staged raw-directory entries")
                possible_raw = {name: b"" for name in raw_names if re.fullmatch(r"[0-9a-f]{64}\.html", name)}
                existing = (_scan(stage_fd, {name: b"" for name in ("manifest.json", "passages.json", "windows.json")},
                                  allow_raw=True) + _scan(raw_fd, possible_raw))
                if existing > max_draft_bytes:
                    raise ValueError("Staged draft exceeds its logical byte limit")
                encoded = _read_bounded(stage_fd, "manifest.json", min(max_draft_bytes, 1_000_000))
                try:
                    wrapper = json.loads(encoded)
                    canonical = _canonical(wrapper)
                except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
                    raise ValueError("Invalid staged manifest") from None
                if (not isinstance(wrapper, dict) or set(wrapper) != {"manifest", "manifest_sha256"}
                        or encoded != canonical or wrapper["manifest_sha256"] != draft_hash
                        or not isinstance(wrapper["manifest"], dict)):
                    raise ValueError("Invalid staged manifest")
                documents = wrapper["manifest"].get("documents")
                if not isinstance(documents, list) or not 1 <= len(documents) <= 3:
                    raise ValueError("Invalid staged source list")
                records = []
                for document in documents:
                    if not isinstance(document, dict):
                        raise ValueError("Invalid staged source")
                    version_id, observations = document.get("version_id"), document.get("observations")
                    if (not isinstance(version_id, str) or not re.fullmatch(r"[0-9a-f]{64}", version_id)
                            or not isinstance(observations, list) or not observations):
                        raise ValueError("Invalid staged source identity")
                    raw = _read_bounded(raw_fd, version_id + ".html", 6_000_000)
                    for observation in observations:
                        if not isinstance(observation, dict) or observation.get("version_id") != version_id:
                            raise ValueError("Invalid staged observation")
                        records.append((observation, raw))
                        if len(records) > 3:
                            raise ValueError("Too many staged observations")
                draft, top, raw_files = _payloads(records, encoder)
                if draft["manifest_sha256"] != draft_hash:
                    raise ValueError("Staged source identity does not match")
                _check_files(stage_fd, raw_fd, top, raw_files, max_draft_bytes, require_complete=True)
                return {"draft": draft, "records": records}
            finally:
                os.close(raw_fd)
        finally:
            os.close(stage_fd)


def _combined_payloads(batches, encoder, max_draft_bytes):
    if not isinstance(batches, list) or not batches or len(batches) > MAX_RECORDS_IN_COMBINED_DRAFT:
        raise ValueError("Invalid combined draft batches")
    records = []
    for batch in batches:
        if not isinstance(batch, tuple) or len(batch) != 2 or not isinstance(batch[1], list):
            raise ValueError("Invalid combined draft batch")
        records.extend(batch[1])
        if len(records) > MAX_RECORDS_IN_COMBINED_DRAFT:
            raise ValueError("Too many combined draft observations")
    _check_input_budget(records, max_draft_bytes)
    draft = combine_drafts(batches, encoder)
    batch_manifest = [{"draft_sha256": part["manifest_sha256"],
                       "observations": [observation for observation, _ in sources]}
                      for part, sources in batches]
    top = {"manifest.json": _canonical({"manifest": draft["manifest"],
                                        "manifest_sha256": draft["manifest_sha256"]}),
           "passages.json": _canonical(draft["passages"]), "windows.json": _canonical(draft["windows"]),
           "batches.json": _canonical(batch_manifest)}
    raw = {observation["version_id"] + ".html": content for observation, content in records}
    if len(raw) > 999 or len(top["batches.json"]) > 1_000_000:
        raise ValueError("Combined source inventory exceeds staging limits")
    return draft, top, raw


def stage_combined_draft(directory: Path, batches: list[tuple[dict, list]], encoder,
                         *, max_draft_bytes: int) -> str:
    """Store a source-bound combined draft privately; never activate it."""
    draft, top, raw = _combined_payloads(batches, encoder, max_draft_bytes)
    identity = draft["manifest_sha256"]
    with _root_directory(directory, exclusive=True) as root_fd:
        stage_fd = _open_private_child(root_fd, "combined-" + identity, create=True)
        try:
            raw_fd = _open_private_child(stage_fd, "raw", create=True)
            try:
                _, missing = _check_files(stage_fd, raw_fd, top, raw, max_draft_bytes, require_complete=False)
                for descriptor, name, payload in missing:
                    _write_missing(descriptor, name, payload)
                _check_files(stage_fd, raw_fd, top, raw, max_draft_bytes, require_complete=True)
            finally:
                os.close(raw_fd)
        finally:
            os.close(stage_fd)
    return identity


def load_staged_combined_draft(directory: Path, draft_hash: str, encoder, *, max_draft_bytes: int) -> dict:
    """Reload and rederive a stored combined draft, including batch boundaries."""
    if (not isinstance(draft_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", draft_hash)
            or type(max_draft_bytes) is not int or max_draft_bytes < 1):
        raise ValueError("Invalid combined draft identity or byte limit")
    with _root_directory(directory, exclusive=False) as root_fd:
        stage_fd = _open_private_child(root_fd, "combined-" + draft_hash, create=False)
        try:
            raw_fd = _open_private_child(stage_fd, "raw", create=False)
            try:
                names = os.listdir(raw_fd)
                possible_raw = {name: b"" for name in names if re.fullmatch(r"[0-9a-f]{64}\.html", name)}
                allowed = {name: b"" for name in ("manifest.json", "passages.json", "windows.json", "batches.json")}
                if _scan(stage_fd, allowed, allow_raw=True) + _scan(raw_fd, possible_raw) > max_draft_bytes:
                    raise ValueError("Staged combined draft exceeds its byte limit")
                encoded = _read_bounded(stage_fd, "batches.json", min(max_draft_bytes, 1_000_000))
                try:
                    inventory = json.loads(encoded)
                    if encoded != _canonical(inventory):
                        raise ValueError("Noncanonical batch inventory")
                except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
                    raise ValueError("Invalid batch inventory") from None
                if not isinstance(inventory, list) or not 1 <= len(inventory) <= MAX_RECORDS_IN_COMBINED_DRAFT:
                    raise ValueError("Invalid batch inventory")
                pending, count, raw_total = [], 0, 0
                for item in inventory:
                    if (not isinstance(item, dict) or set(item) != {"draft_sha256", "observations"}
                            or not isinstance(item["observations"], list) or not 1 <= len(item["observations"]) <= 3):
                        raise ValueError("Invalid batch inventory item")
                    records = []
                    for observation in item["observations"]:
                        version = observation.get("version_id") if isinstance(observation, dict) else None
                        if not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version):
                            raise ValueError("Invalid staged observation")
                        content = _read_bounded(raw_fd, version + ".html", 6_000_000)
                        raw_total += len(content)
                        count += 1
                        if raw_total > min(max_draft_bytes, MAX_RAW_BYTES_PER_BATCH) or count > MAX_RECORDS_IN_COMBINED_DRAFT:
                            raise ValueError("Combined source inputs exceed their limit")
                        records.append((observation, content))
                    pending.append((item["draft_sha256"], records))
                batches = []
                for expected_hash, records in pending:
                    part = draft_release(records, encoder)
                    if expected_hash != part["manifest_sha256"]:
                        raise ValueError("Staged batch does not match its sources")
                    batches.append((part, records))
                draft, top, raw = _combined_payloads(batches, encoder, max_draft_bytes)
                if draft["manifest_sha256"] != draft_hash:
                    raise ValueError("Staged combined draft identity does not match")
                _check_files(stage_fd, raw_fd, top, raw, max_draft_bytes, require_complete=True)
                return {"draft": draft, "batches": batches}
            finally:
                os.close(raw_fd)
        finally:
            os.close(stage_fd)
