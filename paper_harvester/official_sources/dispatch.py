"""Dispatch supported special DOI families to official-source downloaders."""
from pathlib import Path
from typing import Any, Dict, Optional

from ..config import Config
from ..database import Database
from ..download_result import DownloadResult
from . import nber, ssrn


def official_source_for_doi(doi: str) -> Optional[Dict[str, str]]:
    """Return official-source metadata for a supported special DOI."""
    return nber.source_for_doi(doi) or ssrn.source_for_doi(doi)


def try_official_source(
    *,
    config: Config,
    db: Database,
    doi: str,
    output_path: Path,
    browser_assist: bool = False,
    browser_download_dir: Optional[Path] = None,
    browser_timeout: int = 180,
    browser_session: Optional[Any] = None,
    browser: str = "edge",
    browser_profile_dir: Optional[Path] = None,
) -> Optional[DownloadResult]:
    """Try official downloaders that are fully split out of scihub.py."""
    nber_result = NBEROfficialDownloader(config, db).download(doi, output_path)
    if nber_result is not None:
        return nber_result

    return SSRNOfficialDownloader(config, db).download(
        doi,
        output_path,
        browser_assist=browser_assist,
        browser_download_dir=browser_download_dir,
        browser_timeout=browser_timeout,
        browser_session=browser_session,
        browser=browser,
        browser_profile_dir=browser_profile_dir,
    )


NBEROfficialDownloader = nber.NBEROfficialDownloader
SSRNOfficialDownloader = ssrn.SSRNOfficialDownloader
SSRNSeleniumSession = ssrn.SSRNSeleniumSession
