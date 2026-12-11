import csv
import hashlib
import io
import logging
import ntpath
import os
import struct
import tempfile
import unicodedata
import uuid
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from xml.etree import ElementTree

import openpyxl
import xlrd
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from xlrd.biffh import XLRDError

from .models import (
    AuditLog,
    DataValidationIssue,
    ProcessingJob,
    UploadedFile,
    WorkflowExecution,
)


_LOGGER = logging.getLogger(__name__)
_CHUNK_SIZE = 1024 * 1024
_XLS_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_XLSX_REQUIRED_PARTS = {"[Content_Types].xml", "xl/workbook.xml"}
_MAX_XLSX_ENTRIES = 20_000
_MAX_XLSX_EXPANDED_BYTES = 512 * 1024 * 1024

_SUPPORTED_TYPES = {
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
}


class UploadError(Exception):
    pass


class UnsupportedFileTypeError(UploadError):
    pass


class UploadTooLargeError(UploadError):
    pass


class DuplicateUploadError(UploadError):
    def __init__(self, upload_id: uuid.UUID):
        self.upload_id = upload_id
        super().__init__(f"This file was already uploaded as {upload_id}")


class UploadStorageError(UploadError):
    pass


class InvalidUploadedFileError(UploadError):
    def __init__(self, upload_id: uuid.UUID, message: str):
        self.upload_id = upload_id
        super().__init__(message)


class _InvalidFileStructure(ValueError):
    pass


class UploadManager:
    def __init__(
        self,
        storage_dir: str | Path | None = None,
        max_upload_size_mb: int | None = None,
    ):
        self.storage_dir = Path(
            storage_dir or os.getenv("UPLOAD_DIR", "/app/uploads")
        ).expanduser()
        if max_upload_size_mb is None:
            raw_limit = os.getenv("MAX_UPLOAD_SIZE_MB", "25")
            try:
                max_upload_size_mb = int(raw_limit)
            except ValueError as error:
                raise RuntimeError("MAX_UPLOAD_SIZE_MB must be a positive integer") from error
        if not 1 <= max_upload_size_mb <= 1024:
            raise RuntimeError("MAX_UPLOAD_SIZE_MB must be between 1 and 1024")
        self.max_upload_size_mb = max_upload_size_mb
        self.max_upload_size_bytes = max_upload_size_mb * 1024 * 1024

    def save_upload(
        self,
        source: BinaryIO,
        original_filename: str | None,
        owner_user_id: uuid.UUID,
        db: Session,
    ) -> UploadedFile:
        safe_name = self.safe_filename(original_filename)
        suffix = Path(safe_name).suffix.casefold()
        if suffix not in _SUPPORTED_TYPES:
            raise UnsupportedFileTypeError("Only CSV, XLSX, and XLS files are supported")

        staging_path: Path | None = None
        try:
            staging_path, file_size, sha256 = self._write_staging_file(source, suffix)

            existing = db.scalar(
                select(UploadedFile).where(
                    UploadedFile.owner_user_id == owner_user_id,
                    UploadedFile.sha256 == sha256,
                )
            )
            db.rollback()
            if existing is not None:
                raise DuplicateUploadError(existing.id)

            try:
                self._validate_file(staging_path, suffix)
            except _InvalidFileStructure as error:
                record = self._persist_upload(
                    staging_path=staging_path,
                    safe_name=safe_name,
                    suffix=suffix,
                    file_size=file_size,
                    sha256=sha256,
                    owner_user_id=owner_user_id,
                    status="failed",
                    error_message=str(error),
                    job_type=None,
                    issue_code="invalid_file_structure",
                    issue_message=str(error),
                    db=db,
                )
                staging_path = None
                raise InvalidUploadedFileError(record.id, str(error)) from error

            record = self._persist_upload(
                staging_path=staging_path,
                safe_name=safe_name,
                suffix=suffix,
                file_size=file_size,
                sha256=sha256,
                owner_user_id=owner_user_id,
                status="queued",
                error_message=None,
                job_type="process_upload",
                issue_code=None,
                issue_message=None,
                db=db,
            )
            staging_path = None
            return record
        except OSError as error:
            raise UploadStorageError("Upload storage is unavailable") from error
        finally:
            if staging_path is not None:
                self._remove_file(staging_path)

    @staticmethod
    def safe_filename(filename: str | None) -> str:
        candidate = ntpath.basename((filename or "").replace("/", "\\"))
        candidate = unicodedata.normalize("NFC", candidate)
        candidate = "".join(
            character
            for character in candidate
            if unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
        ).strip().strip(".")
        if not candidate or candidate in {".", ".."}:
            raise UnsupportedFileTypeError("A valid filename is required")
        suffix = Path(candidate).suffix
        if len(candidate) > 255:
            candidate = candidate[: 255 - len(suffix)] + suffix
        return candidate

    def _write_staging_file(
        self, source: BinaryIO, suffix: str
    ) -> tuple[Path, int, str]:
        staging_dir = self.storage_dir / ".staging"
        staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging_dir.chmod(0o700)
        descriptor, name = tempfile.mkstemp(
            prefix="upload-", suffix=f".part{suffix}", dir=staging_dir
        )
        staging_path = Path(name)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(descriptor, "wb") as destination:
                while True:
                    chunk = source.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_upload_size_bytes:
                        raise UploadTooLargeError(
                            f"File exceeds the {self.max_upload_size_mb} MiB upload limit"
                        )
                    digest.update(chunk)
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
        except (OSError, UploadTooLargeError):
            self._remove_file(staging_path)
            raise
        return staging_path, size, digest.hexdigest()

    def _validate_file(self, path: Path, suffix: str) -> None:
        if suffix == ".csv":
            self._validate_csv(path)
        elif suffix == ".xlsx":
            self._validate_xlsx(path)
        elif suffix == ".xls":
            self._validate_xls(path)

    @staticmethod
    def _validate_csv(path: Path) -> None:
        with path.open("rb") as source:
            sample = source.read(64 * 1024)
        if not sample or b"\x00" in sample or sample.startswith((_XLS_SIGNATURE, b"PK\x03\x04")):
            raise _InvalidFileStructure("The CSV file is empty or does not contain CSV text")
        try:
            decoded = sample.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                decoded = sample.decode("cp1252")
            except UnicodeDecodeError as error:
                raise _InvalidFileStructure("The CSV encoding is not supported") from error
        try:
            dialect = csv.Sniffer().sniff(decoded, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        try:
            header = next(csv.reader(io.StringIO(decoded), dialect=dialect), None)
        except csv.Error as error:
            raise _InvalidFileStructure("The CSV header could not be read") from error
        if header is None or not any(value.strip() for value in header):
            raise _InvalidFileStructure("The CSV file must contain a non-empty header row")

    @staticmethod
    def _validate_xlsx(path: Path) -> None:
        try:
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                names = {info.filename for info in infos}
                if not _XLSX_REQUIRED_PARTS.issubset(names):
                    raise _InvalidFileStructure("The XLSX workbook is missing required workbook data")
                if len(infos) > _MAX_XLSX_ENTRIES:
                    raise _InvalidFileStructure("The XLSX workbook contains too many internal files")
                expanded_size = sum(info.file_size for info in infos)
                if expanded_size > _MAX_XLSX_EXPANDED_BYTES:
                    raise _InvalidFileStructure("The XLSX workbook expands beyond the supported size")
                if any(
                    info.flag_bits & 1
                    or PurePosixPath(info.filename).is_absolute()
                    or ".." in PurePosixPath(info.filename).parts
                    for info in infos
                ):
                    raise _InvalidFileStructure("The XLSX workbook contains unsafe archive entries")
                bad_entry = archive.testzip()
                if bad_entry is not None:
                    raise _InvalidFileStructure("The XLSX workbook contains a corrupted archive entry")

            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                if not workbook.worksheets:
                    raise _InvalidFileStructure("The XLSX workbook does not contain a worksheet")
                for worksheet in workbook.worksheets:
                    next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True), None)
            finally:
                workbook.close()
        except _InvalidFileStructure:
            raise
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            InvalidFileException,
            OSError,
            ValueError,
            KeyError,
            RuntimeError,
            EOFError,
            struct.error,
            zlib.error,
            ElementTree.ParseError,
        ) as error:
            raise _InvalidFileStructure("The XLSX workbook is corrupted or invalid") from error

    @staticmethod
    def _validate_xls(path: Path) -> None:
        with path.open("rb") as source:
            contents = source.read()
        if not contents.startswith(_XLS_SIGNATURE):
            raise _InvalidFileStructure("The XLS file does not have a valid Excel binary signature")
        try:
            workbook = xlrd.open_workbook(file_contents=contents, on_demand=True)
            if workbook.nsheets == 0:
                raise _InvalidFileStructure("The XLS workbook does not contain a worksheet")
            workbook.release_resources()
        except _InvalidFileStructure:
            raise
        except (XLRDError, OSError, ValueError, IndexError) as error:
            raise _InvalidFileStructure("The XLS workbook is corrupted or invalid") from error

    def _persist_upload(
        self,
        *,
        staging_path: Path,
        safe_name: str,
        suffix: str,
        file_size: int,
        sha256: str,
        owner_user_id: uuid.UUID,
        status: str,
        error_message: str | None,
        job_type: str | None,
        issue_code: str | None,
        issue_message: str | None,
        db: Session,
    ) -> UploadedFile:
        upload_id = uuid.uuid4()
        storage_key = f"originals/{upload_id.hex[:2]}/{upload_id.hex}{suffix}"
        destination = self.storage_dir / storage_key
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination.parent.chmod(0o700)
        os.replace(staging_path, destination)

        upload = UploadedFile(
            id=upload_id,
            owner_user_id=owner_user_id,
            original_filename=safe_name,
            storage_key=storage_key,
            sha256=sha256,
            content_type=_SUPPORTED_TYPES[suffix],
            size_bytes=file_size,
            status=status,
            error_message=error_message,
        )
        try:
            db.add(upload)
            db.flush()
            db.add(
                AuditLog(
                    actor_user_id=owner_user_id,
                    action="upload.created",
                    entity_type="uploaded_file",
                    entity_id=upload.id,
                    details={"status": status},
                )
            )
            if job_type is not None:
                workflow = WorkflowExecution(
                    workflow_name="placement_dataset_ingestion",
                    idempotency_key=f"upload:{upload.id.hex}",
                    uploaded_file_id=upload.id,
                    status="queued",
                    current_stage="queued",
                    input_data={},
                    triggered_by_user_id=owner_user_id,
                )
                db.add(workflow)
                db.flush()
                db.add(
                    ProcessingJob(
                        uploaded_file_id=upload.id,
                        job_type=job_type,
                        status="queued",
                        payload={
                            "storage_key": storage_key,
                            "workflow_id": str(workflow.id),
                        },
                    )
                )
            if issue_code is not None and issue_message is not None:
                db.add(
                    DataValidationIssue(
                        uploaded_file_id=upload.id,
                        issue_code=issue_code,
                        message=issue_message,
                        severity="error",
                        details={},
                    )
                )
            db.commit()
        except IntegrityError as error:
            db.rollback()
            self._remove_file(destination)
            duplicate = db.scalar(
                select(UploadedFile).where(
                    UploadedFile.owner_user_id == owner_user_id,
                    UploadedFile.sha256 == sha256,
                )
            )
            if duplicate is not None:
                raise DuplicateUploadError(duplicate.id) from error
            raise
        except SQLAlchemyError:
            db.rollback()
            self._remove_file(destination)
            raise
        db.refresh(upload)
        return upload

    @staticmethod
    def _remove_file(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            _LOGGER.exception("Unable to remove temporary or failed upload file")
