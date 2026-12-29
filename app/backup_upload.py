"""Receive an uploaded backup straight into a file on the data drive.

The framework's form parser first collects an upload in the system temp folder.
A full backup is as large as the whole recordings library, and that folder is
often small or held in memory, so the upload failed there before a restore even
began. This writes it once, where the restore needs it.
"""
from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from fastapi.concurrency import run_in_threadpool
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header

UPLOAD_PREFIX = '.restore-'
UPLOAD_SUFFIX = '.sqlite3'


class InvalidUpload(ValueError):
    """The request is not a form with exactly one file."""


async def receive_backup_upload(
    content_type: str, stream: AsyncIterator[bytes], directory: Path, *, on_created: Callable[[Path], None],
) -> str:
    """Write the form's single file into ``directory``; return its file name.

    ``on_created`` is given the new file's path at once, so the caller can
    remove it whatever happens next. A form without a file returns ``''``.
    """
    _type, options = parse_options_header(content_type)
    boundary = options.get(b'boundary')
    if not boundary:
        raise InvalidUpload('Missing boundary in multipart.')
    header_name = b''
    header_value = b''
    disposition = b''
    filename = ''
    files = 0
    pending: list[bytes] = []

    def part_begin() -> None:
        nonlocal header_name, header_value, disposition
        header_name = header_value = disposition = b''

    def header_field(data: bytes, start: int, end: int) -> None:
        nonlocal header_name
        header_name += data[start:end]

    def header_data(data: bytes, start: int, end: int) -> None:
        nonlocal header_value
        header_value += data[start:end]

    def header_end() -> None:
        nonlocal header_name, header_value, disposition
        if header_name.lower() == b'content-disposition':
            disposition = header_value
        header_name = header_value = b''

    def headers_finished() -> None:
        nonlocal files, filename
        _disposition, fields = parse_options_header(disposition)
        if fields.get(b'name') != b'file' or b'filename' not in fields:
            raise InvalidUpload('Only a backup file is accepted.')
        files += 1
        if files > 1:
            raise InvalidUpload('Too many files.')
        filename = fields[b'filename'].decode('utf-8', errors='replace')

    def part_data(data: bytes, start: int, end: int) -> None:
        pending.append(data[start:end])

    parser = MultipartParser(boundary, {
        'on_part_begin': part_begin, 'on_header_field': header_field, 'on_header_value': header_data,
        'on_header_end': header_end, 'on_headers_finished': headers_finished, 'on_part_data': part_data,
    })
    fd, name = tempfile.mkstemp(prefix=UPLOAD_PREFIX, suffix=UPLOAD_SUFFIX, dir=directory)
    on_created(Path(name))
    with os.fdopen(fd, 'wb') as handle:
        try:
            async for chunk in stream:
                parser.write(chunk)
                if pending:
                    # Off the event loop: a large upload must not stall the live view.
                    await run_in_threadpool(handle.write, b''.join(pending))
                    pending.clear()
            parser.finalize()
        except FormParserError as exc:
            raise InvalidUpload('Invalid multipart data.') from exc
    with contextlib.suppress(ValueError):
        return Path(filename.replace('\\', '/')).name
    return ''
