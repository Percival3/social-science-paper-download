"""SSRN official-source metadata and ssrn-pdf-downloader bridge."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

from ..config import Config
from ..database import Database
from ..download_result import DownloadResult
from ..pdf_utils import inspect_local_pdf


SSRN_PAPER_DOI = re.compile(r"^10\.2139/ssrn\.(\d+)$", re.IGNORECASE)


def source_for_doi(doi: str) -> Optional[Dict[str, str]]:
    """Return SSRN official-source metadata for supported DOIs."""
    match = SSRN_PAPER_DOI.match(doi.strip().lower())
    if not match:
        return None

    abstract_id = match.group(1)
    return {
        "source": "ssrn-official",
        "page_url": f"https://papers.ssrn.com/sol3/papers.cfm?abstract_id={abstract_id}",
        "abstract_id": abstract_id,
    }


def default_downloader_root() -> Path:
    """Return the local ssrn-pdf-downloader project directory."""
    configured = os.getenv("SSRN_PDF_DOWNLOADER_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "ssrn-pdf-downloader"


def default_downloader_run_dir(config: Config) -> Path:
    """Return the parent directory for temporary ssrn-pdf-downloader output."""
    return config.data_dir / "tmp" / "ssrn_pdf_downloader"


def _downloader_python() -> str:
    return os.getenv("SSRN_PDF_DOWNLOADER_PYTHON") or sys.executable


def _downloader_timeout() -> int:
    raw = os.getenv("SSRN_PDF_DOWNLOADER_TIMEOUT", "300")
    try:
        return max(int(raw), 1)
    except ValueError:
        return 300


def _parse_downloader_json(stdout: str) -> Optional[dict]:
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            continue
    return None


def _compact_process_output(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


class SSRNOfficialDownloader:
    """Download SSRN papers by delegating to the local ssrn-pdf-downloader project."""

    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db

    def download(self, doi: str, output_path: Path) -> Optional[DownloadResult]:
        """Download a supported SSRN DOI, or return None if unsupported."""
        source = source_for_doi(doi)
        if not source:
            return None

        start_time = time.time()
        downloader_root = default_downloader_root()
        script_path = downloader_root / "scripts" / "download_ssrn_pdf.py"
        if not script_path.exists():
            return self._failure(
                doi=doi,
                source=source,
                start_time=start_time,
                error=(
                    "ssrn-pdf-downloader script not found: "
                    f"{script_path}. Set SSRN_PDF_DOWNLOADER_DIR if it lives elsewhere."
                ),
            )

        run_parent = default_downloader_run_dir(self.config)
        run_parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(
            prefix=f"ssrn_{source['abstract_id']}_",
            dir=run_parent,
        ) as tmp_dir:
            tmp_out_dir = Path(tmp_dir)
            command = [
                _downloader_python(),
                str(script_path),
                source["page_url"],
                "--out-dir",
                str(tmp_out_dir),
            ]
            try:
                completed = subprocess.run(
                    command,
                    cwd=downloader_root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=_downloader_timeout(),
                    check=False,
                )
            except subprocess.TimeoutExpired as e:
                return self._failure(
                    doi=doi,
                    source=source,
                    start_time=start_time,
                    error=f"ssrn-pdf-downloader timed out after {e.timeout} seconds",
                )
            except Exception as e:
                return self._failure(
                    doi=doi,
                    source=source,
                    start_time=start_time,
                    error=f"Could not run ssrn-pdf-downloader: {e}",
                )

            payload = _parse_downloader_json(completed.stdout)
            if completed.returncode != 0 or not payload or not payload.get("ok"):
                details = []
                if payload and payload.get("error"):
                    details.append(str(payload["error"]))
                if completed.stderr:
                    details.append(_compact_process_output(completed.stderr))
                if completed.stdout and not payload:
                    details.append(_compact_process_output(completed.stdout))
                error = "; ".join(details) or f"ssrn-pdf-downloader failed with exit code {completed.returncode}"
                return self._failure(
                    doi=doi,
                    source=source,
                    start_time=start_time,
                    error=error,
                )

            downloaded_path = Path(str(payload.get("pdf_path", "")))
            if not downloaded_path.exists():
                return self._failure(
                    doi=doi,
                    source=source,
                    start_time=start_time,
                    error=f"ssrn-pdf-downloader reported a missing PDF: {downloaded_path}",
                )

            return self._import_pdf(
                doi=doi,
                source=source,
                downloaded_path=downloaded_path,
                output_path=output_path,
                start_time=start_time,
            )

    def _import_pdf(
        self,
        *,
        doi: str,
        source: Dict[str, str],
        downloaded_path: Path,
        output_path: Path,
        start_time: float,
    ) -> DownloadResult:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_suffix(f"{output_path.suffix}.ssrn-pdf-downloader")
        temp_path.unlink(missing_ok=True)

        try:
            shutil.move(str(downloaded_path), str(temp_path))
        except Exception as e:
            return self._failure(
                doi=doi,
                source=source,
                start_time=start_time,
                error=f"Could not import ssrn-pdf-downloader PDF: {e}",
            )

        is_valid, file_size, sha256, error = inspect_local_pdf(temp_path)
        if not is_valid:
            temp_path.unlink(missing_ok=True)
            return self._failure(
                doi=doi,
                source=source,
                start_time=start_time,
                error=error or "ssrn-pdf-downloader output was not a valid PDF",
            )

        if output_path.exists():
            output_path.unlink()
        temp_path.replace(output_path)

        return DownloadResult(
            success=True,
            file_path=output_path,
            file_size=file_size,
            sha256=sha256,
            mirror="ssrn-pdf-downloader",
            scihub_url=source["page_url"],
            pdf_url=None,
            response_time_ms=int((time.time() - start_time) * 1000),
        )

    def _failure(
        self,
        *,
        doi: str,
        source: Dict[str, str],
        start_time: float,
        error: str,
    ) -> DownloadResult:
        response_time_ms = int((time.time() - start_time) * 1000)
        self.db.insert_log(
            action="official_download",
            status="retry",
            doi=doi,
            mirror="ssrn-pdf-downloader",
            message=f"SSRN PDF downloader failed: {error}",
            response_time_ms=response_time_ms,
        )
        return DownloadResult(
            success=False,
            mirror="ssrn-pdf-downloader",
            scihub_url=source["page_url"],
            error_message=error,
            response_time_ms=response_time_ms,
        )
