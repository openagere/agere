from __future__ import annotations

import asyncio
from collections.abc import Sequence
import copy
import errno
import os
from pathlib import Path
from stat import S_ISDIR, S_ISREG
import tomllib
from typing import Any

from agere.core.config.builder import ConfigBuilder, InvalidConfigError
from agere.core.config.fingerprint import (
    create_dict_fingerprint,
    create_stat_fingerprint,
    open_fingerprinted_file,
)
from agere.core.config.layer import ConfigLayer, ConfigStorageError, RawConfig
from agere.core.config.layers._base import _internal_toml_document
from agere.core.config.schema import ConfigSchema
from agere.core.config.types import EMPTY_CONFIG_SNAPSHOT, LayerConfigSnapshot


class UserConfigFragmentsLayer(ConfigLayer[RawConfig]):
    """Read-only ``*.toml`` fragments split out of the user config.

    Files in the directory are merged in file-name order with the schema's
    per-field strategies, so a later file wins over an earlier one exactly as a
    higher layer would. Agere never writes here: persisted settings keep landing
    in ``config.toml``, which sits above this layer and can refine anything a
    fragment defines.
    """

    NAME = "user-fragments-toml"

    # Edited by hand while sessions run: permission decisions and
    # ``reload_files`` read the files again, as they do ``config.toml``.
    shared_store = True

    def __init__(
        self, *, path: Path, schema: type[ConfigSchema], name: str = NAME
    ) -> None:
        super().__init__(name=name)
        self._dir = path
        self._schema = schema
        self._warned_fingerprint: str | None = None
        # Each file as migrated, by the fingerprint of the read: an uncached
        # read (``read_store``) must not replace the files of the snapshot
        # the layer holds.
        self._documents: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {}

    @property
    def directory(self) -> Path:
        return self._dir

    def store_stamp(self) -> str | None:
        """The fingerprint a read of the files as they are now would give,
        from ``stat`` alone; ``None`` when they cannot be listed or stat'd.
        """
        try:
            found = _fragment_stats(self._dir)
        except OSError:
            return None
        if not found:
            return EMPTY_CONFIG_SNAPSHOT.fingerprint
        return create_dict_fingerprint({
            path.name: create_stat_fingerprint(stat) for path, stat in found
        })

    async def _check_trust(self) -> bool:
        return True

    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        try:
            files = await asyncio.to_thread(list_config_fragments, self._dir)
        except OSError as e:
            raise ConfigStorageError(self.name, self._dir, "read") from e
        if not files:
            self._remember(EMPTY_CONFIG_SNAPSHOT.fingerprint, ())
            return EMPTY_CONFIG_SNAPSHOT

        documents: list[tuple[str, dict[str, Any]]] = []
        fingerprints: dict[str, str] = {}
        for file in files:
            data, fingerprint = await asyncio.to_thread(self._read_fragment, file)
            documents.append((file.name, data))
            fingerprints[file.name] = fingerprint

        fingerprint = create_dict_fingerprint(fingerprints)
        # A copy: the merge may reuse and update the files' values.
        files_read = copy.deepcopy(tuple(documents))
        try:
            merged = ConfigBuilder(self._schema).merge(documents)
        except ValueError as e:
            # Files that cannot combine are the user's to fix, as a clash
            # between config.toml and another layer is.
            raise InvalidConfigError(
                f"The config fragments in {self._dir} cannot be merged: {e}"
            ) from e
        self._remember(fingerprint, files_read)
        return LayerConfigSnapshot(data=merged, fingerprint=fingerprint)

    def _remember(
        self, fingerprint: str, documents: tuple[tuple[str, dict[str, Any]], ...]
    ) -> None:
        """Keep a read's files beside those of the snapshot the layer holds."""
        held = self.fingerprint
        self._documents = {
            key: value for key, value in self._documents.items() if key == held
        }
        self._documents[fingerprint] = documents

    def _held_documents(self) -> tuple[tuple[str, dict[str, Any]], ...] | None:
        """The files of the snapshot the layer holds, if this layer read them."""
        held = self.fingerprint
        return None if held is None else self._documents.get(held)

    def key_check_documents(
        self, data: dict[str, Any]
    ) -> Sequence[tuple[str, dict[str, Any]]]:
        """Each file on its own, so a misspelt key names its file."""
        documents = self._held_documents()
        if documents is None:
            return super().key_check_documents(data)
        return tuple((f"{self.name}:{name}", document) for name, document in documents)

    def merge_documents(self, data: dict[str, Any]) -> Sequence[dict[str, Any]]:
        """Each file on its own, in name order.

        The schema prepares each layer before the merge, and re-keys a model's
        settings set under a catalog alias onto the model's id. Merged into
        one document first, a file's alias entry and another file's id entry
        would meet in one layer, where the id entry wins whichever file is
        later.
        """
        documents = self._held_documents()
        if documents is None:
            return super().merge_documents(data)
        # A copy: the merge may reuse and update the files' values.
        return [copy.deepcopy(document) for _, document in documents]

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError(
            f"{self.name} is read-only; edit the files in {self._dir} directly"
        )

    def _read_fragment(self, path: Path) -> tuple[dict[str, object], str]:
        try:
            with open_fingerprinted_file(path) as (file, fingerprint):
                data = tomllib.load(file)
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"Invalid TOML in {path}: {e}") from e
        except OSError as e:
            raise ConfigStorageError(self.name, path, "read") from e
        return _internal_toml_document(data), fingerprint


def list_config_fragments(directory: Path) -> list[Path]:
    """List fragment files in name order; an absent directory has none.

    A ``stat`` first: every session config read signs the fragments, and most
    homes have no ``config.d``, so they list nothing. ``iterdir`` rather than
    ``glob``: glob swallows a permission error and would silently drop every
    fragment, so the user's models would vanish without a word. Here it
    propagates as ``OSError`` for the caller to report.
    """
    return [path for path, _ in _fragment_stats(directory)]


# What Python 3.12's ``Path.is_file`` and ``is_dir`` take for "not there":
# gone, or a broken link. Any other error, such as a permission error, is raised.
_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})
_MISSING_WINERRORS = frozenset({21, 123, 1921})


def _fragment_stats(directory: Path) -> list[tuple[Path, os.stat_result]]:
    """Each fragment file with its ``stat``, in name order."""
    directory_stat = _stat_or_none(directory)
    if directory_stat is None or not S_ISDIR(directory_stat.st_mode):
        return []
    try:
        entries = list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    found: list[tuple[Path, os.stat_result]] = []
    for path in sorted(entries, key=lambda path: path.name):
        if path.suffix != ".toml" or path.name.startswith("."):
            continue
        stat = _stat_or_none(path)
        if stat is not None and S_ISREG(stat.st_mode):
            found.append((path, stat))
    return found


def _stat_or_none(path: Path) -> os.stat_result | None:
    """``path``'s ``stat``, or ``None`` when it is not there.

    Rather than ``is_file`` or ``is_dir``: from Python 3.13 they also take a
    permission error for "no", which would drop the fragments silently.
    """
    try:
        return path.stat()
    except OSError as e:
        if (
            e.errno in _MISSING_ERRNOS
            or getattr(e, "winerror", None) in _MISSING_WINERRORS
        ):
            return None
        raise
