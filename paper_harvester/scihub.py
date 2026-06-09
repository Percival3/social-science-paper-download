"""
Sci-Hub download functionality for Paper Harvester.
"""
import hashlib
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple, List, Dict, Any
from urllib.parse import urljoin, urlparse
import httpx
from bs4 import BeautifulSoup

from .config import Config
from .database import Database, Mirror, Download, Paper
from .download_result import DownloadResult
from .official_sources import official_source_for_doi as _official_source_for_doi
from .official_sources import SSRNSeleniumSession, try_official_source
from .official_sources.ssrn import default_selenium_download_dir, default_selenium_profile_dir
from .pdf_utils import calculate_sha256, inspect_local_pdf
from .paths import (
    build_pdf_path,
    is_non_downloadable_paper,
    path_identity_key,
    suffixed_pdf_path,
)


# Sci-Hub PDF extraction patterns
PDF_PATTERNS = [
    # iframe src
    re.compile(r'<iframe[^>]+src=["\']([^"\']+\.pdf[^"\']*)["\']', re.IGNORECASE),
    # embed src
    re.compile(r'<embed[^>]+src=["\']([^"\']+\.pdf[^"\']*)["\']', re.IGNORECASE),
    # location.href JS redirect
    re.compile(r'location\.href\s*=\s*["\']([^"\']+\.pdf[^"\']*)["\']', re.IGNORECASE),
    # window.location
    re.compile(r'window\.location\s*=\s*["\']([^"\']+\.pdf[^"\']*)["\']', re.IGNORECASE),
    # href link
    re.compile(r'href=["\']([^"\']+\.pdf[^"\']*)["\']', re.IGNORECASE),
]

NON_PAPER_SKIP_ERROR = "Skipped non-paper title"
DUPLICATE_TARGET_SKIP_ERROR = "Skipped duplicate target path"


SciHubResult = DownloadResult


def _calculate_sha256(file_path: Path) -> str:
    """Calculate SHA256 for a local file."""
    return calculate_sha256(file_path)


def _inspect_local_pdf(
    file_path: Path,
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
) -> Tuple[bool, Optional[int], Optional[str], Optional[str]]:
    """Check whether a local PDF exists and matches known metadata."""
    return inspect_local_pdf(file_path, expected_size, expected_sha256)


def _resolve_download_path(data_dir: Path, file_path: Optional[str]) -> Optional[Path]:
    """Resolve downloads.file_path against DATA_DIR when it is relative."""
    if not file_path:
        return None

    path = Path(file_path)
    return path if path.is_absolute() else data_dir / path


def _download_record_matches_local_file(download: Download, data_dir: Path) -> Tuple[bool, str]:
    """Return whether a successful download record still matches local disk."""
    file_path = _resolve_download_path(data_dir, download.file_path)
    if not file_path:
        return False, "Download record has no file path"

    is_valid, _, _, error = _inspect_local_pdf(
        file_path,
        expected_size=download.file_size,
        expected_sha256=download.sha256,
    )
    return is_valid, error or "OK"


def official_pdf_source_for_doi(doi: str) -> Optional[Dict[str, str]]:
    """Return official PDF source metadata for supported working-paper DOIs."""
    return _official_source_for_doi(doi)


def _allows_numbered_collision_for_doi(doi: str) -> bool:
    """Return whether a DOI family should keep _02/_03 collision variants."""
    source = official_pdf_source_for_doi(doi) or {}
    return source.get("source") == "nber-official"


def _stored_path_candidates(data_dir: Path, file_path: Path) -> set[str]:
    """Return likely DB spellings for a PDF path."""
    candidates = {str(file_path)}
    try:
        candidates.add(str(file_path.resolve(strict=False)))
    except OSError:
        pass

    try:
        relative_path = file_path.relative_to(data_dir)
        candidates.add(str(relative_path))
        candidates.add(relative_path.as_posix())
    except ValueError:
        pass

    return candidates


def _success_path_owners_for_candidate(
    *,
    db: Database,
    data_dir: Path,
    file_path: Path,
    owner_cache: Dict[str, set[str]],
) -> set[str]:
    """Return current successful DOI owners for one candidate PDF path."""
    key = path_identity_key(data_dir, file_path)
    if key in owner_cache:
        return owner_cache[key]

    owners: set[str] = set()
    seen_download_ids: set[int] = set()
    for stored_path in _stored_path_candidates(data_dir, file_path):
        for download in db.list_downloads_by_file_path(stored_path, status="success"):
            if download.download_id in seen_download_ids:
                continue
            seen_download_ids.add(download.download_id)

            if not download.doi:
                continue

            latest = db.get_download_by_doi(download.doi)
            if (
                latest
                and latest.status == "success"
                and latest.file_path
                and path_identity_key(data_dir, latest.file_path) == key
            ):
                owners.add(download.doi.lower())

    owner_cache[key] = owners
    return owners


def _choose_collision_safe_output_path(
    *,
    db: Database,
    data_dir: Path,
    base_path: Path,
    doi: str,
    success_path_owners: Dict[str, set[str]],
    force: bool,
    allow_numbered_collision: bool = False,
    max_suffix: int = 999,
) -> tuple[Optional[Path], Optional[str]]:
    """Choose a PDF path without overwriting a different DOI's successful file."""
    doi_key = doi.lower()
    base_key = path_identity_key(data_dir, base_path)
    base_owners = _success_path_owners_for_candidate(
        db=db,
        data_dir=data_dir,
        file_path=base_path,
        owner_cache=success_path_owners,
    )

    other_base_owners = sorted(owner for owner in base_owners if owner != doi_key)
    if other_base_owners and not allow_numbered_collision:
        return (
            None,
            "Target path already belongs to DOI(s) "
            f"{', '.join(other_base_owners)}: {base_path.relative_to(data_dir)}",
        )

    if not base_owners and base_path.exists() and not force:
        return None, f"Untracked target path already exists: {base_path.relative_to(data_dir)}"

    for suffix in range(1, max_suffix + 1):
        candidate = suffixed_pdf_path(base_path, suffix)
        key = path_identity_key(data_dir, candidate)
        owners = _success_path_owners_for_candidate(
            db=db,
            data_dir=data_dir,
            file_path=candidate,
            owner_cache=success_path_owners,
        )
        if any(owner != doi_key for owner in owners):
            continue

        if candidate.exists() and not owners and not force:
            continue

        return candidate, None

    return None, f"No available numbered PDF path after _{max_suffix:02d}: {base_path.relative_to(data_dir)}"


class SciHubClient:
    """Client for Sci-Hub downloads."""
    
    def __init__(self, config: Config, db: Database):
        """
        Initialize Sci-Hub client.
        
        Args:
            config: Application configuration
            db: Database instance
        """
        self.config = config
        self.db = db
        
        # HTTP client configuration
        self.timeout = httpx.Timeout(config.scihub_timeout)
        self.headers = {
            'User-Agent': config.user_agent,
            'Accept': 'text/html,application/pdf,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
        }
        
        # Proxy configuration
        self.proxy = config.https_proxy or config.http_proxy
        
        # Rate limiting
        self.min_request_interval = 60.0 / config.requests_per_minute
        self._last_request_time = 0.0
        
        # Mirror management
        self.mirrors = self._load_mirrors()
    
    def _rate_limit(self) -> None:
        """Apply rate limiting between requests."""
        elapsed = time.time() - self._last_request_time
        if elapsed < self.min_request_interval:
            time.sleep(self.min_request_interval - elapsed)
        self._last_request_time = time.time()
    
    def _load_mirrors(self) -> List[str]:
        """Load mirrors in config order while respecting database cooldowns."""
        active_mirrors = {mirror.mirror_url for mirror in self.db.list_mirrors(active_only=True)}
        known_mirrors = {mirror.mirror_url for mirror in self.db.list_mirrors(active_only=False)}
        ordered_mirrors = []

        for mirror_url in self.config.scihub_mirrors:
            if mirror_url not in known_mirrors or mirror_url in active_mirrors:
                ordered_mirrors.append(mirror_url)

        for mirror_url in active_mirrors:
            if mirror_url not in ordered_mirrors:
                ordered_mirrors.append(mirror_url)

        return ordered_mirrors or self.config.scihub_mirrors.copy()

    def _make_request_with_curl(
        self,
        url: str,
        method: str,
        follow_redirects: bool,
    ) -> Tuple[Optional[httpx.Response], Optional[str]]:
        """Fetch an HTML page with system curl when Python networking is blocked."""
        if method != 'GET':
            return None, "curl fallback only supports GET requests"

        curl_path = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_path:
            return None, "curl executable not found"

        status_marker = "__PAPER_HARVESTER_CURL_STATUS__:"
        url_marker = "__PAPER_HARVESTER_CURL_URL__:"
        args = [
            curl_path,
            "--silent",
            "--show-error",
            "--max-time",
            str(self.config.scihub_timeout),
            "-A",
            self.headers.get("User-Agent", self.config.user_agent),
            "-H",
            f"Accept: {self.headers.get('Accept', 'text/html,application/pdf,*/*;q=0.8')}",
            "-H",
            f"Accept-Language: {self.headers.get('Accept-Language', 'en-US,en;q=0.5')}",
            "-w",
            f"\n{status_marker}%{{http_code}}\n{url_marker}%{{url_effective}}\n",
        ]
        if follow_redirects:
            args.append("-L")

        if self.proxy:
            args.extend(["--proxy", self.proxy])

        args.append(url)

        try:
            completed = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.config.scihub_timeout + 10,
                check=False,
            )
        except Exception as e:
            return None, f"curl fallback failed: {str(e)}"

        if completed.returncode != 0:
            stderr = (completed.stderr or completed.stdout or "").strip()
            return None, f"curl fallback failed ({completed.returncode}): {stderr}"

        output = completed.stdout or ""
        status_index = output.rfind(status_marker)
        if status_index < 0:
            return None, "curl fallback did not report HTTP status"

        body = output[:status_index].rstrip("\r\n")
        metadata = output[status_index:].splitlines()
        status_code = 0
        effective_url = url
        for line in metadata:
            if line.startswith(status_marker):
                try:
                    status_code = int(line.removeprefix(status_marker).strip())
                except ValueError:
                    status_code = 0
            elif line.startswith(url_marker):
                effective_url = line.removeprefix(url_marker).strip() or url

        if status_code <= 0:
            return None, "curl fallback returned no HTTP status"

        request = httpx.Request(method, effective_url)
        return httpx.Response(
            status_code=status_code,
            content=body.encode("utf-8", errors="replace"),
            request=request,
        ), None
    
    def _make_request(
        self,
        url: str,
        method: str = 'GET',
        follow_redirects: bool = True,
    ) -> Tuple[Optional[httpx.Response], Optional[str]]:
        """
        Make an HTTP request with error handling.
        
        Args:
            url: URL to request
            method: HTTP method
            follow_redirects: Whether to follow redirects
            
        Returns:
            Tuple of (response, error_message)
        """
        self._rate_limit()
        
        try:
            with httpx.Client(
                timeout=self.timeout,
                proxy=self.proxy,
                follow_redirects=follow_redirects,
            ) as client:
                if method == 'GET':
                    response = client.get(url, headers=self.headers)
                else:
                    response = client.request(method, url, headers=self.headers)
                
                return response, None
                
        except httpx.TimeoutException:
            response, curl_error = self._make_request_with_curl(url, method, follow_redirects)
            if response is not None:
                return response, None
            return None, f"Request timeout; {curl_error}"
        except httpx.NetworkError as e:
            response, curl_error = self._make_request_with_curl(url, method, follow_redirects)
            if response is not None:
                return response, None
            return None, f"Network error: {str(e)}; {curl_error}"
        except httpx.HTTPStatusError as e:
            return None, f"HTTP error: {e.response.status_code}"
        except Exception as e:
            response, curl_error = self._make_request_with_curl(url, method, follow_redirects)
            if response is not None:
                return response, None
            return None, f"Request failed: {str(e)}; {curl_error}"
    
    def _extract_pdf_url(self, html: str, base_url: str) -> Optional[str]:
        """
        Extract PDF URL from Sci-Hub HTML page.
        
        Args:
            html: HTML content
            base_url: Base URL for resolving relative URLs
            
        Returns:
            PDF URL or None if not found
        """
        # Try regex patterns first (fastest)
        for pattern in PDF_PATTERNS:
            match = pattern.search(html)
            if match:
                pdf_url = match.group(1)
                # Resolve relative URLs
                if pdf_url.startswith('//'):
                    parsed = urlparse(base_url)
                    pdf_url = f"{parsed.scheme}:{pdf_url}"
                elif pdf_url.startswith('/'):
                    pdf_url = urljoin(base_url, pdf_url)
                elif not pdf_url.startswith('http'):
                    pdf_url = urljoin(base_url, pdf_url)
                return pdf_url
        
        # Try BeautifulSoup parsing (more robust)
        soup = BeautifulSoup(html, 'html.parser')
        
        # Look for iframe
        iframe = soup.find('iframe', id='pdf')
        if iframe and iframe.get('src'):
            return urljoin(base_url, iframe['src'])
        
        # Look for embed
        embed = soup.find('embed', {'type': 'application/pdf'})
        if embed and embed.get('src'):
            return urljoin(base_url, embed['src'])
        
        # Look for any link to PDF
        for link in soup.find_all('a', href=re.compile(r'\.pdf', re.IGNORECASE)):
            return urljoin(base_url, link['href'])
        
        # Look for button onclick
        button = soup.find('button', onclick=re.compile(r'location\.href'))
        if button:
            match = re.search(r'location\.href\s*=\s*["\']([^"\']+)["\']', button.get('onclick', ''))
            if match:
                return urljoin(base_url, match.group(1))
        
        return None
    
    def _check_captcha(self, html: str) -> bool:
        """
        Check if response contains captcha challenge.
        
        Args:
            html: HTML content
            
        Returns:
            True if captcha detected
        """
        captcha_indicators = [
            'captcha',
            'CAPTCHA',
            'recaptcha',
            'g-recaptcha',
            'verify you are human',
            'are you a robot',
        ]
        html_lower = html.lower()
        return any(indicator in html_lower for indicator in captcha_indicators)
    
    def _download_pdf(
        self,
        pdf_url: str,
        output_path: Path,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[int], Optional[str]]:
        """
        Download PDF from URL to file.
        
        Args:
            pdf_url: PDF URL
            output_path: Output file path
            
        Returns:
            Tuple of (success, file_size, sha256_hash, response_time_ms, error_message)
        """
        self._rate_limit()
        start_time = time.time()
        temp_path = output_path.with_suffix(f"{output_path.suffix}.part")
        
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.unlink(missing_ok=True)
            
            with httpx.Client(
                timeout=self.timeout,
                proxy=self.proxy,
                follow_redirects=True,
            ) as client:
                with client.stream('GET', pdf_url, headers=headers or self.headers) as response:
                    response.raise_for_status()
                    
                    # Check content type
                    content_type = response.headers.get('content-type', '')
                    if 'pdf' not in content_type.lower() and 'octet-stream' not in content_type.lower():
                        # Might still be valid, continue anyway
                        pass
                    
                    # Download to file
                    sha256_hash = hashlib.sha256()
                    file_size = 0
                    
                    with open(temp_path, 'wb') as f:
                        for chunk in response.iter_bytes(chunk_size=8192):
                            f.write(chunk)
                            sha256_hash.update(chunk)
                            file_size += len(chunk)
                    
                    response_time = int((time.time() - start_time) * 1000)
                    
                    # Verify file is valid PDF
                    if file_size < 1024:  # Less than 1KB is suspicious
                        temp_path.unlink(missing_ok=True)
                        return False, None, None, response_time, "Downloaded file is smaller than 1KB"
                    
                    # Check PDF header
                    with open(temp_path, 'rb') as f:
                        header = f.read(4)
                        if header != b'%PDF':
                            temp_path.unlink(missing_ok=True)
                            return False, None, None, response_time, "Downloaded file does not have a PDF header"
                    
                    temp_path.replace(output_path)
                    return True, file_size, sha256_hash.hexdigest(), response_time, None
                    
        except Exception as e:
            temp_path.unlink(missing_ok=True)
            curl_success, file_size, sha256, response_time, curl_error = self._download_pdf_with_curl_headers(
                pdf_url,
                output_path,
                headers=headers or self.headers,
            )
            if curl_success:
                return True, file_size, sha256, response_time, None
            return False, file_size, sha256, response_time, f"{str(e)}; curl fallback failed: {curl_error}"

    def _download_pdf_with_curl_headers(
        self,
        pdf_url: str,
        output_path: Path,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[int], Optional[str]]:
        """Download a PDF with system curl using caller-supplied headers."""
        curl_path = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_path:
            return False, None, None, None, "curl executable not found"

        self._rate_limit()
        start_time = time.time()
        temp_path = output_path.with_suffix(f"{output_path.suffix}.part")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.unlink(missing_ok=True)

        request_headers = headers or self.headers
        user_agent = request_headers.get("User-Agent", self.config.user_agent)
        args = [
            curl_path,
            "-L",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            str(self.config.scihub_timeout),
            "-A",
            user_agent,
            "-o",
            str(temp_path),
        ]

        for key, value in request_headers.items():
            if key.lower() == "user-agent":
                continue
            args.extend(["-H", f"{key}: {value}"])

        if self.proxy:
            args.extend(["--proxy", self.proxy])

        args.append(pdf_url)

        try:
            completed = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.config.scihub_timeout + 10,
                check=False,
            )
            response_time = int((time.time() - start_time) * 1000)
            if completed.returncode != 0:
                temp_path.unlink(missing_ok=True)
                stderr = (completed.stderr or completed.stdout or "").strip()
                return False, None, None, response_time, f"curl failed ({completed.returncode}): {stderr}"

            is_valid, file_size, sha256, error = _inspect_local_pdf(temp_path)
            if not is_valid:
                temp_path.unlink(missing_ok=True)
                return False, file_size, sha256, response_time, error

            temp_path.replace(output_path)
            return True, file_size, sha256, response_time, None
        except Exception as e:
            temp_path.unlink(missing_ok=True)
            return False, None, None, None, str(e)

    def _download_official_pdf(
        self,
        doi: str,
        output_path: Path,
        browser_assist: bool = False,
        browser_download_dir: Optional[Path] = None,
        browser_timeout: int = 180,
        browser_session: Optional[Any] = None,
        browser: str = "edge",
        browser_profile_dir: Optional[Path] = None,
    ) -> Optional[SciHubResult]:
        """Try a supported official PDF source before falling back to Sci-Hub."""
        return try_official_source(
            config=self.config,
            db=self.db,
            doi=doi,
            output_path=output_path,
            browser_assist=browser_assist,
            browser_download_dir=browser_download_dir,
            browser_timeout=browser_timeout,
            browser_session=browser_session,
            browser=browser,
            browser_profile_dir=browser_profile_dir,
        )

    def check_mirror(self, mirror_url: str) -> Tuple[bool, Optional[int], Optional[str]]:
        """
        Check if a mirror is available.
        
        Args:
            mirror_url: Mirror URL to check
            
        Returns:
            Tuple of (is_available, response_time_ms, error_message)
        """
        # Use a well-known DOI for testing
        test_url = f"{mirror_url}/10.1038/nature12373"
        
        start_time = time.time()
        response, error = self._make_request(test_url)
        response_time = int((time.time() - start_time) * 1000)
        
        if error:
            return False, response_time, error
        
        if response.status_code == 404:
            # 404 is expected (test DOI might not exist), but server responded
            return True, response_time, None
        
        if response.status_code >= 500:
            return False, response_time, f"Server error: {response.status_code}"
        
        if response.status_code == 403:
            return False, response_time, "Access forbidden"
        
        return True, response_time, None
    
    def check_all_mirrors(self) -> List[Tuple[str, bool, Optional[int], Optional[str]]]:
        """
        Check all configured mirrors and update database.
        
        Returns:
            List of (mirror_url, is_available, response_time_ms, error_message)
        """
        results = []
        
        for mirror_url in self.config.scihub_mirrors:
            is_available, response_time, error = self.check_mirror(mirror_url)
            
            # Update database
            existing = self.db.get_mirror(mirror_url)
            if existing:
                mirror = existing
            else:
                mirror = Mirror(mirror_url=mirror_url)
            
            mirror.last_checked = datetime.now()
            mirror.response_time_ms = response_time
            
            if is_available:
                mirror.status = 'active'
                mirror.fail_count = 0
                mirror.success_count += 1
                mirror.cooldown_until = None
            else:
                mirror.fail_count += 1
                if mirror.fail_count >= self.config.scihub_retry:
                    mirror.status = 'cooldown'
                    mirror.cooldown_until = datetime.now()
            
            self.db.upsert_mirror(mirror)
            
            results.append((mirror_url, is_available, response_time, error))
        
        # Reload mirrors list
        self.mirrors = self._load_mirrors()
        
        return results
    
    def download(
        self,
        doi: str,
        output_path: Path,
        force: bool = False,
        preferred_mirror: Optional[str] = None,
        official_only: bool = False,
        skip_existing_file: bool = True,
        browser_assist: bool = False,
        browser_download_dir: Optional[Path] = None,
        browser_timeout: int = 180,
        browser_session: Optional[Any] = None,
        browser: str = "edge",
        browser_profile_dir: Optional[Path] = None,
    ) -> SciHubResult:
        """
        Download a paper from Sci-Hub.
        
        Args:
            doi: DOI of paper to download
            output_path: Output file path
            force: If True, re-download even if file exists
            preferred_mirror: Specific mirror to use (optional)
            official_only: If True, do not fall back to Sci-Hub when an
                official source is unavailable or fails.
            skip_existing_file: If True, trust any valid existing output_path
                as already downloaded. Normal batch downloads pass False and
                only skip after a DOI-specific database match.
            browser_assist: If True, use Selenium for SSRN downloads before
                falling back to Sci-Hub.
            browser_download_dir: Directory where Selenium saves SSRN PDFs.
            browser_timeout: Seconds to wait for a Selenium-downloaded PDF.
            
        Returns:
            SciHubResult object
        """
        # Batch callers should skip only after verifying the current DOI's
        # database record. A shared target path alone is not proof of ownership.
        if skip_existing_file and not force and output_path.exists():
            is_valid, file_size, sha256, error = _inspect_local_pdf(output_path)
            if is_valid:
                return SciHubResult(
                    success=True,
                    file_path=output_path,
                    file_size=file_size,
                    sha256=sha256,
                    error_message="File already exists (skipped)",
                )

            self.db.insert_log(
                action='scihub_download',
                status='retry',
                doi=doi,
                message=f"Existing local PDF is invalid; redownloading: {error}",
            )

        official_result = self._download_official_pdf(
            doi,
            output_path,
            browser_assist=browser_assist,
            browser_download_dir=browser_download_dir,
            browser_timeout=browser_timeout,
            browser_session=browser_session,
            browser=browser,
            browser_profile_dir=browser_profile_dir,
        )
        if official_result and official_result.success:
            return official_result
        if official_result and official_only:
            return official_result
        if official_only:
            return SciHubResult(
                success=False,
                error_message="No official source rule is configured for this DOI",
            )
        
        # Prepare mirrors list
        mirrors = [preferred_mirror] if preferred_mirror else self.mirrors.copy()
        if not mirrors:
            return SciHubResult(
                success=False,
                error_message="No Sci-Hub mirrors configured",
            )

        # Try every configured mirror at least once. The old mirror-major loop
        # could spend the whole DOI attempt budget on the first two mirrors.
        effective_max_attempts = max(self.config.max_retries_per_doi, len(mirrors))
        total_attempts = 0
        exhausted_mirrors: set[str] = set()
        mirror_errors: Dict[str, str] = {}

        for attempt_round in range(self.config.scihub_retry):
            made_attempt = False

            for mirror_url in mirrors:
                if total_attempts >= effective_max_attempts:
                    break
                if mirror_url in exhausted_mirrors:
                    continue

                made_attempt = True
                total_attempts += 1
                scihub_url = f"{mirror_url}/{doi}"

                response, error = self._make_request(scihub_url)

                if error:
                    message = f"Page request failed: {error}"
                    mirror_errors[mirror_url] = message
                    self.db.insert_log(
                        action='scihub_download',
                        status='retry',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                    )
                    continue

                if response.status_code == 404:
                    message = "DOI not found (404)"
                    mirror_errors[mirror_url] = message
                    exhausted_mirrors.add(mirror_url)
                    self.db.insert_log(
                        action='scihub_download',
                        status='fail',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                        http_status=404,
                    )
                    continue

                if response.status_code == 403:
                    message = "Access forbidden (403)"
                    mirror_errors[mirror_url] = message
                    exhausted_mirrors.add(mirror_url)
                    self.db.insert_log(
                        action='scihub_download',
                        status='retry',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                        http_status=403,
                    )
                    continue

                if response.status_code == 429:
                    message = "Rate limited (429)"
                    mirror_errors[mirror_url] = message
                    self.db.insert_log(
                        action='scihub_download',
                        status='retry',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                        http_status=429,
                    )
                    time.sleep(5)
                    continue

                if response.status_code >= 500:
                    message = f"Server error: {response.status_code}"
                    mirror_errors[mirror_url] = message
                    self.db.insert_log(
                        action='scihub_download',
                        status='retry',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                        http_status=response.status_code,
                    )
                    time.sleep(2 ** attempt_round)
                    continue

                html = response.text

                if self._check_captcha(html):
                    message = "Captcha detected"
                    mirror_errors[mirror_url] = message
                    exhausted_mirrors.add(mirror_url)
                    self.db.insert_log(
                        action='scihub_download',
                        status='retry',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                    )
                    continue

                pdf_url = self._extract_pdf_url(html, scihub_url)

                if not pdf_url:
                    message = "Could not extract PDF URL from page"
                    mirror_errors[mirror_url] = message
                    self.db.insert_log(
                        action='scihub_download',
                        status='retry',
                        doi=doi,
                        mirror=mirror_url,
                        message=message,
                    )
                    continue

                success, file_size, sha256, response_time, download_error = self._download_pdf(
                    pdf_url,
                    output_path,
                    headers={**self.headers, "Referer": scihub_url},
                )

                if success:
                    return SciHubResult(
                        success=True,
                        file_path=output_path,
                        file_size=file_size,
                        sha256=sha256,
                        mirror=mirror_url,
                        scihub_url=scihub_url,
                        pdf_url=pdf_url,
                        response_time_ms=response_time,
                    )

                message = f"PDF download failed: {download_error or 'unknown error'}"
                mirror_errors[mirror_url] = message
                self.db.insert_log(
                    action='scihub_download',
                    status='retry',
                    doi=doi,
                    mirror=mirror_url,
                    message=message,
                )

            if not made_attempt:
                break

        details = "; ".join(
            f"{mirror}: {mirror_errors.get(mirror, 'not attempted')}"
            for mirror in mirrors
            if mirror in mirror_errors
        )
        error_message = (
            f"All mirrors failed or DOI not found after {total_attempts} attempt(s)"
            + (f": {details}" if details else "")
        )
        return SciHubResult(
            success=False,
            error_message=error_message,
        )


def download_papers(
    db: Database,
    client: SciHubClient,
    dois: List[str],
    output_dir: Path,
    force: bool = False,
    preferred_mirror: Optional[str] = None,
    skip_year_after_failed_volume: bool = False,
    official_only: bool = False,
    browser_assist: bool = False,
    browser_download_dir: Optional[Path] = None,
    browser_timeout: int = 180,
    browser: str = "edge",
    browser_profile_dir: Optional[Path] = None,
    progress_callback=None,
) -> Dict[str, Any]:
    """
    Download multiple papers.
    
    Args:
        db: Database instance
        client: SciHub client
        dois: List of DOIs to download
        output_dir: Base output directory
        force: If True, re-download existing files
        preferred_mirror: Specific mirror URL to use for Sci-Hub fallback.
        skip_year_after_failed_volume: If True, skip remaining papers in a
            journal-year once one full volume in that year has no successful
            downloads.
        official_only: If True, do not fall back to Sci-Hub.
        browser_assist: If True, use Selenium for SSRN downloads before
            Sci-Hub fallback.
        browser_download_dir: Directory where Selenium saves SSRN PDFs.
        browser_timeout: Seconds to wait for a Selenium-downloaded PDF.
        progress_callback: Optional callback function(current, total, doi, success)
        
    Returns:
        Statistics dict
    """
    stats = {
        'total': len(dois),
        'success': 0,
        'failed': 0,
        'skipped': 0,
        'skipped_unavailable_year': 0,
        'years_skipped_after_failed_volume': 0,
    }

    entries = []
    for doi in dois:
        paper = db.get_paper(doi)
        if not paper:
            paper = Paper(doi=doi)
        entries.append((doi, paper))

    if skip_year_after_failed_volume:
        entries.sort(
            key=lambda item: (
                item[1].journal_id or "",
                -(item[1].published_year or 0),
                str(item[1].volume or ""),
                str(item[1].issue or ""),
                item[0],
            )
        )

    def year_key(paper: Paper) -> Tuple[Optional[str], Optional[int]]:
        return (paper.journal_id, paper.published_year)

    def volume_key(paper: Paper) -> Tuple[Optional[str], Optional[int], str]:
        return (paper.journal_id, paper.published_year, str(paper.volume or ""))

    volume_totals = Counter(volume_key(paper) for _, paper in entries)
    volume_attempts: Counter = Counter()
    volume_successes: Counter = Counter()
    skipped_years = set()
    success_path_owners: Dict[str, set[str]] = {}
    browser_session: Optional[Any] = None

    try:
        if browser_assist and any(
            (official_pdf_source_for_doi(doi) or {}).get("source") == "ssrn-official"
            for doi, _ in entries
        ):
            session_download_dir = browser_download_dir or default_selenium_download_dir(client.config)
            session_profile_dir = browser_profile_dir or default_selenium_profile_dir(client.config)
            browser_session = SSRNSeleniumSession(
                download_dir=session_download_dir,
                user_data_dir=session_profile_dir,
                timeout_seconds=browser_timeout,
                browser=browser,
            )
            browser_session.start()

        for i, (doi, paper) in enumerate(entries):
            current_year_key = year_key(paper)
            current_volume_key = volume_key(paper)

            if skip_year_after_failed_volume and current_year_key in skipped_years:
                stats['skipped'] += 1
                stats['skipped_unavailable_year'] += 1
                db.insert_log(
                    action='download',
                    status='fail',
                    doi=doi,
                    message=(
                        "Skipped because an earlier full volume in "
                        f"{paper.journal_id or 'unknown journal'} {paper.published_year or 'unknown year'} "
                        "had zero successful downloads"
                    ),
                )
                if progress_callback:
                    progress_callback(i + 1, len(entries), doi, False, "skipped unavailable year")
                continue

            if is_non_downloadable_paper(paper):
                now = datetime.now()
                stats['skipped'] += 1
                db.insert_download(
                    Download(
                        doi=doi,
                        status='skipped',
                        error_message=NON_PAPER_SKIP_ERROR,
                        started_at=now,
                        completed_at=now,
                    )
                )
                db.insert_log(
                    action='download',
                    status='skip',
                    doi=doi,
                    message=f"{NON_PAPER_SKIP_ERROR}: {paper.title or ''}",
                )
                if progress_callback:
                    progress_callback(i + 1, len(entries), doi, True, "skipped non-paper")
                continue

            # Current-state success means the DOI has already been acquired. File
            # presence is verified separately by the verify command so offline
            # archives/removable drives do not trigger accidental re-downloads.
            if not force:
                existing = db.get_download_by_doi(doi)
                if existing and existing.status == 'success' and (existing.sha256 or existing.file_path):
                    stats['skipped'] += 1
                    volume_attempts[current_volume_key] += 1
                    volume_successes[current_volume_key] += 1
                    if progress_callback:
                        progress_callback(i + 1, len(entries), doi, True, "skipped existing success")
                    continue

            base_output_path = build_pdf_path(db, output_dir, paper)
            output_path, path_error = _choose_collision_safe_output_path(
                db=db,
                data_dir=client.config.data_dir,
                base_path=base_output_path,
                doi=doi,
                success_path_owners=success_path_owners,
                force=force,
                allow_numbered_collision=_allows_numbered_collision_for_doi(doi),
            )
            if output_path is None:
                now = datetime.now()
                stats['skipped'] += 1
                db.insert_download(
                    Download(
                        doi=doi,
                        status='skipped',
                        error_message=DUPLICATE_TARGET_SKIP_ERROR,
                        started_at=now,
                        completed_at=now,
                    )
                )
                db.insert_log(
                    action='download',
                    status='skip',
                    doi=doi,
                    message=f"{DUPLICATE_TARGET_SKIP_ERROR}: {path_error}",
                )
                if progress_callback:
                    progress_callback(i + 1, len(entries), doi, True, "skipped duplicate path")
                continue

            # Download
            started_at = datetime.now()
            result = client.download(
                doi,
                output_path,
                force=force,
                preferred_mirror=preferred_mirror,
                official_only=official_only,
                skip_existing_file=False,
                browser_assist=browser_assist,
                browser_download_dir=browser_download_dir,
                browser_timeout=browser_timeout,
                browser_session=browser_session,
                browser=browser,
                browser_profile_dir=browser_profile_dir,
            )

            # Record in database
            download = Download(
                doi=doi,
                file_path=str(output_path.relative_to(client.config.data_dir)) if output_path.exists() else None,
                file_size=result.file_size,
                sha256=result.sha256,
                mirror=result.mirror,
                scihub_url=result.scihub_url,
                pdf_url=result.pdf_url,
                status='success' if result.success else 'failed',
                http_status=result.http_status,
                error_message=result.error_message,
                started_at=started_at,
                completed_at=datetime.now() if result.success else None,
                response_time_ms=result.response_time_ms,
            )

            db.insert_download(download)
            if result.success and output_path.exists():
                success_path_owners[path_identity_key(client.config.data_dir, output_path)].add(doi.lower())

            if result.success and result.error_message == "File already exists (skipped)":
                stats['skipped'] += 1
            elif result.success:
                stats['success'] += 1
            else:
                stats['failed'] += 1

            volume_attempts[current_volume_key] += 1
            if result.success:
                volume_successes[current_volume_key] += 1

            if (
                skip_year_after_failed_volume
                and current_year_key not in skipped_years
                and volume_attempts[current_volume_key] >= volume_totals[current_volume_key]
                and volume_successes[current_volume_key] == 0
            ):
                skipped_years.add(current_year_key)
                stats['years_skipped_after_failed_volume'] += 1
                db.insert_log(
                    action='download',
                    status='fail',
                    doi=doi,
                    message=(
                        "All attempted papers failed in "
                        f"{paper.journal_id or 'unknown journal'} {paper.published_year or 'unknown year'} "
                        f"volume {paper.volume or 'unknown'}; skipping remaining papers in this year"
                    ),
                )

            if progress_callback:
                progress_callback(i + 1, len(entries), doi, result.success, result.error_message)
    finally:
        if browser_session:
            browser_session.close()

    return stats
