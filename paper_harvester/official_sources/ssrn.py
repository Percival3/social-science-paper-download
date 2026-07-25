"""SSRN official-source metadata and ssrn-pdf-downloader bridge."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import asyncio
import contextlib
import importlib
from pathlib import Path
from typing import Dict, Optional

from ..config import Config
from ..database import Database
from ..download_result import DownloadResult
from ..pdf_utils import inspect_local_pdf


SSRN_PAPER_DOI = re.compile(r"^10\.2139/ssrn\.(\d+)$", re.IGNORECASE)
SSRN_NO_DOWNLOAD_LINK_ERROR = "No SSRN download button found"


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


def _delivery_link_timeout() -> int:
    raw = os.getenv("SSRN_DELIVERY_LINK_TIMEOUT", "8")
    try:
        return max(int(raw), 1)
    except ValueError:
        return 8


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


class SSRNBrowserSessionDownloader(SSRNOfficialDownloader):
    """Download multiple SSRN papers with one reusable nodriver browser session."""

    def __init__(self, config: Config, db: Database):
        super().__init__(config, db)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._browser = None
        self._page = None
        self._download_dir: Optional[Path] = None
        self._uc = None
        self._helpers = None

    def __enter__(self) -> "SSRNBrowserSessionDownloader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        """Close the browser session and remove temporary downloads."""
        if self._loop and not self._loop.is_closed():
            if self._browser or self._page:
                with contextlib.suppress(Exception):
                    self._run(self._close_browser())
            self._cancel_pending_tasks()

        if self._download_dir:
            shutil.rmtree(self._download_dir, ignore_errors=True)

        if self._loop and not self._loop.is_closed():
            try:
                self._loop.close()
            except Exception:
                pass

        self._loop = None
        self._browser = None
        self._page = None
        self._download_dir = None

    def download(self, doi: str, output_path: Path) -> Optional[DownloadResult]:
        """Download a supported SSRN DOI using the shared browser session."""
        source = source_for_doi(doi)
        if not source:
            return None

        start_time = time.time()
        try:
            self._ensure_started()
            downloaded_path = self._run(self._download_to_session_dir(source))
        except Exception as e:
            return self._failure(
                doi=doi,
                source=source,
                start_time=start_time,
                error=str(e),
            )

        if not downloaded_path.exists():
            return self._failure(
                doi=doi,
                source=source,
                start_time=start_time,
                error=f"SSRN browser session reported a missing PDF: {downloaded_path}",
            )

        return self._import_pdf(
            doi=doi,
            source=source,
            downloaded_path=downloaded_path,
            output_path=output_path,
            start_time=start_time,
        )

    def _run(self, coro):
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop.run_until_complete(coro)

    def _cancel_pending_tasks(self) -> None:
        if self._loop is None or self._loop.is_closed():
            return

        pending = [task for task in asyncio.all_tasks(self._loop) if not task.done()]
        if pending:
            for task in pending:
                task.cancel()
            self._loop.run_until_complete(
                asyncio.gather(*pending, return_exceptions=True)
            )

        with contextlib.suppress(Exception):
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())

    def _ensure_started(self) -> None:
        if self._browser and self._page and self._download_dir:
            return

        self._load_browser_dependencies()
        run_parent = default_downloader_run_dir(self.config).resolve(strict=False)
        run_parent.mkdir(parents=True, exist_ok=True)
        self._download_dir = Path(
            tempfile.mkdtemp(prefix="ssrn_browser_", dir=str(run_parent))
        ).resolve(strict=False)
        self._run(self._start_browser())

    def _load_browser_dependencies(self) -> None:
        if self._uc and self._helpers:
            return

        script_dir = default_downloader_root() / "scripts"
        if not script_dir.exists():
            raise RuntimeError(f"ssrn-pdf-downloader scripts directory not found: {script_dir}")

        script_dir_text = str(script_dir)
        if script_dir_text not in sys.path:
            sys.path.insert(0, script_dir_text)

        try:
            self._uc = importlib.import_module("nodriver")
            self._helpers = importlib.import_module("ssrn_browser_flow")
        except Exception as e:
            raise RuntimeError(f"Could not import SSRN browser dependencies: {e}") from e

    async def _start_browser(self) -> None:
        self._browser = await self._uc.start(headless=False)
        self._page = await self._browser.get("about:blank")

    async def _close_browser(self) -> None:
        page = self._page
        browser = self._browser

        if page:
            with contextlib.suppress(Exception):
                await page.aclose()

        if browser:
            with contextlib.suppress(Exception):
                await browser.aclose()

            process = getattr(browser, "_process", None)
            if process and process.returncode is None:
                with contextlib.suppress(Exception):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    with contextlib.suppress(Exception):
                        process.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(process.wait(), timeout=5)

            with contextlib.suppress(Exception):
                util_module = importlib.import_module("nodriver.core.util")
                util_module.get_registered_instances().discard(browser)

    async def _download_to_session_dir(self, source: Dict[str, str]) -> Path:
        if self._page is None or self._download_dir is None:
            raise RuntimeError("SSRN browser session is not started")

        page = self._page
        helpers = self._helpers
        download_dir = self._download_dir

        await page.send(self._uc.cdp.page.navigate(source["page_url"]))
        await helpers.wait_for_page_ready(page, timeout_seconds=_downloader_timeout())

        delivery_timeout = _delivery_link_timeout()
        links = await helpers.wait_for_delivery_links(
            page,
            timeout_seconds=delivery_timeout,
        )
        if not links:
            raise RuntimeError(
                f"{SSRN_NO_DOWNLOAD_LINK_ERROR} after {delivery_timeout} seconds"
            )

        for child in download_dir.iterdir():
            if child.is_file():
                child.unlink(missing_ok=True)

        await page.send(self._uc.cdp.browser.set_download_behavior(
            behavior="allow",
            download_path=str(download_dir.resolve(strict=False)),
        ))
        await helpers.navigate_to_delivery(page, links[0])

        pdf_src = await helpers.wait_for_pdf_download(page, str(download_dir))
        if not pdf_src or not pdf_src.exists():
            raise RuntimeError("PDF download did not complete within 90 seconds")

        return pdf_src
