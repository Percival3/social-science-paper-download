"""SSRN official-source metadata and download helpers."""
import html
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..config import Config
from ..database import Database
from ..download_result import DownloadResult
from ..pdf_utils import inspect_local_pdf


SSRN_PAPER_DOI = re.compile(r"^10\.2139/ssrn\.(\d+)$", re.IGNORECASE)
SSRN_DELIVERY_PATTERN = re.compile(
    r'["\']([^"\']*Delivery\.cfm[^"\']*)["\']',
    re.IGNORECASE,
)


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


def default_selenium_download_dir(config: Config) -> Path:
    """Return the managed SSRN Selenium download directory."""
    return config.data_dir / "tmp" / "ssrn_selenium_downloads"


def default_selenium_profile_dir(config: Config) -> Path:
    """Return the managed SSRN Selenium browser profile directory."""
    return config.data_dir / "tmp" / "ssrn_selenium_profile"


def _browser_binary_candidates(browser: str) -> list[Path]:
    if browser == "edge":
        return [
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ]
    return [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]


def _find_browser_binary(browser: str, explicit: Optional[Path] = None) -> Optional[Path]:
    if explicit:
        return explicit
    for candidate in _browser_binary_candidates(browser):
        if candidate.exists():
            return candidate
    return None


def _extract_ssrn_pdf_url(html_text: str, page_url: str, abstract_id: str) -> Optional[str]:
    """Extract the dynamic SSRN Delivery.cfm PDF URL from an abstract page."""
    for match in SSRN_DELIVERY_PATTERN.finditer(html_text):
        pdf_url = html.unescape(match.group(1))
        if abstract_id in pdf_url or f"abstractid={abstract_id}" in pdf_url.lower():
            return urljoin(page_url, pdf_url)

    soup = BeautifulSoup(html_text, "html.parser")
    candidate_urls = []
    for element in soup.find_all(["a", "iframe", "embed"], href=True) + soup.find_all(["iframe", "embed"], src=True):
        raw_url = element.get("href") or element.get("src")
        if not raw_url:
            continue
        url = html.unescape(raw_url)
        if "delivery.cfm" in url.lower():
            candidate_urls.append(urljoin(page_url, url))

    for pdf_url in candidate_urls:
        if abstract_id in pdf_url or f"abstractid={abstract_id}" in pdf_url.lower():
            return pdf_url

    return candidate_urls[0] if candidate_urls else None


class SSRNSeleniumSession:
    """Reusable visible Selenium browser session for SSRN PDF downloads."""

    def __init__(
        self,
        *,
        download_dir: Path,
        user_data_dir: Path,
        timeout_seconds: int = 180,
        browser: str = "edge",
        browser_binary: Optional[Path] = None,
    ):
        self.download_dir = download_dir.expanduser()
        self.user_data_dir = user_data_dir.expanduser()
        self.timeout_seconds = max(timeout_seconds, 1)
        self.browser = browser
        self.browser_binary = browser_binary
        self.driver: Optional[Any] = None

    def start(self) -> "SSRNSeleniumSession":
        """Start a persistent visible Selenium browser."""
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options as ChromeOptions
        from selenium.webdriver.chrome.service import Service as ChromeService
        from selenium.webdriver.edge.options import Options as EdgeOptions
        from selenium.webdriver.edge.service import Service as EdgeService

        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.user_data_dir.mkdir(parents=True, exist_ok=True)

        browsers = ["edge", "chrome"] if self.browser == "auto" else [self.browser]
        errors = []
        for browser in browsers:
            try:
                if browser == "edge":
                    options = EdgeOptions()
                    binary = _find_browser_binary("edge", self.browser_binary)
                    if binary:
                        options.binary_location = str(binary)
                    self._configure_options(options)
                    self.driver = webdriver.Edge(service=EdgeService(), options=options)
                else:
                    options = ChromeOptions()
                    binary = _find_browser_binary("chrome", self.browser_binary)
                    if binary:
                        options.binary_location = str(binary)
                    self._configure_options(options)
                    self.driver = webdriver.Chrome(service=ChromeService(), options=options)

                self.driver.set_page_load_timeout(min(self.timeout_seconds, 60))
                return self
            except Exception as e:
                errors.append(f"{browser}: {e}")
                self.close()

        raise RuntimeError("Could not start SSRN Selenium browser: " + "; ".join(errors))

    def close(self) -> None:
        """Close browser resources."""
        if self.driver:
            try:
                self.driver.quit()
            finally:
                self.driver = None

    def __enter__(self) -> "SSRNSeleniumSession":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _configure_options(self, options: Any) -> None:
        prefs = {
            "download.default_directory": str(self.download_dir.resolve()),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "plugins.always_open_pdf_externally": True,
            "safebrowsing.enabled": True,
        }
        options.add_experimental_option("prefs", prefs)
        options.add_argument(f"--user-data-dir={self.user_data_dir.resolve()}")
        options.add_argument("--disable-popup-blocking")
        options.add_argument("--disable-notifications")
        options.add_argument("--start-maximized")

    @staticmethod
    def _pdf_snapshot(download_dir: Path) -> Dict[Path, tuple[int, int]]:
        snapshot: Dict[Path, tuple[int, int]] = {}
        if not download_dir.exists():
            return snapshot
        for pdf_path in download_dir.glob("*.pdf"):
            try:
                stat = pdf_path.stat()
            except OSError:
                continue
            snapshot[pdf_path.resolve(strict=False)] = (stat.st_mtime_ns, stat.st_size)
        return snapshot

    @staticmethod
    def _has_active_browser_temp_file(pdf_path: Path) -> bool:
        return any(
            pdf_path.with_name(f"{pdf_path.name}{suffix}").exists()
            for suffix in (".crdownload", ".part", ".tmp")
        )

    def _stable_new_pdf_candidates(
        self,
        snapshot: Dict[Path, tuple[int, int]],
        started_at: float,
    ) -> list[Path]:
        candidates = []
        for pdf_path in self.download_dir.glob("*.pdf"):
            try:
                resolved = pdf_path.resolve(strict=False)
                stat = pdf_path.stat()
            except OSError:
                continue

            previous = snapshot.get(resolved)
            changed = previous is None or previous != (stat.st_mtime_ns, stat.st_size)
            if not changed or stat.st_mtime < started_at - 2:
                continue
            if self._has_active_browser_temp_file(pdf_path):
                continue

            try:
                first_size = pdf_path.stat().st_size
                time.sleep(0.2)
                second_size = pdf_path.stat().st_size
            except OSError:
                continue
            if first_size == second_size:
                candidates.append(pdf_path)

        return sorted(candidates, key=lambda path: path.stat().st_mtime)

    def _import_downloaded_pdf(
        self,
        candidate: Path,
        output_path: Path,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[str]]:
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if candidate.resolve(strict=False) != output_path.resolve(strict=False):
                if output_path.exists():
                    output_path.unlink()
                shutil.move(str(candidate), str(output_path))
        except Exception as e:
            return False, None, None, f"Could not import browser PDF: {str(e)}"

        return inspect_local_pdf(output_path)

    def _save_pdf_bytes(
        self,
        body: bytes,
        output_path: Path,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[str]]:
        temp_path = output_path.with_suffix(f"{output_path.suffix}.browser")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.unlink(missing_ok=True)
        temp_path.write_bytes(body)

        is_valid, file_size, sha256, error = inspect_local_pdf(temp_path)
        if not is_valid:
            temp_path.unlink(missing_ok=True)
            return False, file_size, sha256, error

        temp_path.replace(output_path)
        return True, file_size, sha256, None

    def _fetch_pdf_with_selenium_cookies(
        self,
        *,
        pdf_url: str,
        page_url: str,
        output_path: Path,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[str]]:
        if not self.driver:
            return False, None, None, "Browser session is not started"

        cookies = {
            cookie.get("name"): cookie.get("value")
            for cookie in self.driver.get_cookies()
            if cookie.get("name") and cookie.get("value") is not None
        }
        headers = {
            "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
            "Referer": page_url,
        }
        try:
            with httpx.Client(follow_redirects=True, timeout=self.timeout_seconds, cookies=cookies) as client:
                response = client.get(pdf_url, headers=headers)
            if response.status_code >= 400:
                return False, None, None, f"Browser-cookie request returned HTTP {response.status_code}"
            return self._save_pdf_bytes(response.content, output_path)
        except Exception as e:
            return False, None, None, f"Browser-cookie request failed: {str(e)}"

    def _current_page_text(self) -> str:
        if not self.driver:
            return ""
        try:
            return str(
                self.driver.execute_script(
                    "return [document.title, document.body && document.body.innerText].filter(Boolean).join('\\n');"
                )
                or ""
            ).casefold()
        except Exception:
            return ""

    def _manual_gate_active(self) -> bool:
        text = self._current_page_text()
        return (
            "verify you are human" in text
            or "checking if the site connection is secure" in text
            or "just a moment" in text
            or "security of your connection" in text
            or "sign in to download" in text
            or "login to download" in text
            or "log in to download" in text
        )

    def _find_pdf_url(self, official_source: Dict[str, str]) -> Optional[str]:
        if not self.driver:
            return None

        for handle in list(self.driver.window_handles):
            try:
                self.driver.switch_to.window(handle)
                current_url = self.driver.current_url or ""
                if "delivery.cfm" in current_url.lower():
                    return current_url

                page_source = self.driver.page_source or ""
                pdf_url = _extract_ssrn_pdf_url(
                    page_source,
                    official_source["page_url"],
                    official_source["abstract_id"],
                )
                if pdf_url:
                    return pdf_url

                js_url = self.driver.execute_script(
                    """
                    const abstractId = arguments[0];
                    const urls = Array.from(document.querySelectorAll('a[href],iframe[src],embed[src]'))
                        .map((el) => el.href || el.src || '')
                        .filter((url) => /Delivery\\.cfm/i.test(url));
                    return urls.find((url) => url.includes(abstractId) || url.toLowerCase().includes(`abstractid=${abstractId}`))
                        || urls[0]
                        || null;
                    """,
                    official_source["abstract_id"],
                )
                if js_url:
                    return str(js_url)
            except Exception:
                continue

        return None

    def _click_download_control(self) -> Optional[str]:
        if not self.driver:
            return None
        try:
            return self.driver.execute_script(
                """
                const controls = Array.from(document.querySelectorAll('a,button,input[type="button"],input[type="submit"]'));
                const labels = [
                    'download this paper',
                    'download',
                    'open pdf',
                    'view pdf'
                ];
                for (const label of labels) {
                    const target = controls.find((el) => {
                        const text = `${el.innerText || ''} ${el.value || ''} ${el.title || ''} ${el.getAttribute('aria-label') || ''}`.toLowerCase();
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0 && text.includes(label);
                    });
                    if (target) {
                        target.scrollIntoView({block: 'center'});
                        target.click();
                        return label;
                    }
                }
                return null;
                """
            )
        except Exception:
            return None

    def download_ssrn_pdf(
        self,
        *,
        output_path: Path,
        official_source: Dict[str, str],
    ) -> DownloadResult:
        """Use Selenium to open SSRN, click/download, and import the resulting PDF."""
        if not self.driver:
            return DownloadResult(
                success=False,
                mirror="ssrn-browser",
                scihub_url=official_source["page_url"],
                error_message="Selenium browser session is not started",
            )

        start_time = time.time()
        deadline = start_time + self.timeout_seconds
        snapshot = self._pdf_snapshot(self.download_dir)
        clicked = False
        hinted = False
        last_error = "Selenium timed out before a PDF was available"

        print(f"\nSSRN Selenium: opening {official_source['page_url']}", flush=True)
        try:
            self.driver.get(official_source["page_url"])
        except Exception as e:
            last_error = f"Page load did not complete: {str(e)}"

        while time.time() < deadline:
            if self._manual_gate_active() and not hinted:
                print(
                    "SSRN Selenium: complete any verification or sign-in in this browser; "
                    "the session will continue automatically.",
                    flush=True,
                )
                hinted = True

            for candidate in self._stable_new_pdf_candidates(snapshot, start_time):
                success, file_size, sha256, error = self._import_downloaded_pdf(candidate, output_path)
                if success:
                    return DownloadResult(
                        success=True,
                        file_path=output_path,
                        file_size=file_size,
                        sha256=sha256,
                        mirror="ssrn-browser",
                        scihub_url=official_source["page_url"],
                        pdf_url=None,
                        response_time_ms=int((time.time() - start_time) * 1000),
                    )
                last_error = error or f"{candidate.name} was not a valid PDF"

            pdf_url = self._find_pdf_url(official_source)
            if pdf_url:
                success, file_size, sha256, error = self._fetch_pdf_with_selenium_cookies(
                    pdf_url=pdf_url,
                    page_url=official_source["page_url"],
                    output_path=output_path,
                )
                if success:
                    return DownloadResult(
                        success=True,
                        file_path=output_path,
                        file_size=file_size,
                        sha256=sha256,
                        mirror="ssrn-browser",
                        scihub_url=official_source["page_url"],
                        pdf_url=pdf_url,
                        response_time_ms=int((time.time() - start_time) * 1000),
                    )
                last_error = error or "Selenium-resolved PDF URL was not a valid PDF"

            if not clicked:
                clicked_label = self._click_download_control()
                if clicked_label:
                    clicked = True
                    last_error = f"Clicked SSRN {clicked_label}; waiting for PDF"

            time.sleep(1)

        return DownloadResult(
            success=False,
            mirror="ssrn-browser",
            scihub_url=official_source["page_url"],
            error_message=last_error,
            response_time_ms=int((time.time() - start_time) * 1000),
        )


class SSRNOfficialDownloader:
    """Download SSRN papers from papers.ssrn.com before Sci-Hub fallback."""

    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db

    def download(
        self,
        doi: str,
        output_path: Path,
        *,
        browser_assist: bool = False,
        browser_download_dir: Optional[Path] = None,
        browser_timeout: int = 180,
        browser_session: Optional[Any] = None,
        browser: str = "edge",
        browser_profile_dir: Optional[Path] = None,
    ) -> Optional[DownloadResult]:
        """Download a supported SSRN DOI, or return None if unsupported."""
        source = source_for_doi(doi)
        if not source:
            return None

        if browser_assist:
            if browser_session:
                result = browser_session.download_ssrn_pdf(
                    output_path=output_path,
                    official_source=source,
                )
            else:
                session = SSRNSeleniumSession(
                    download_dir=browser_download_dir or default_selenium_download_dir(self.config),
                    user_data_dir=browser_profile_dir or default_selenium_profile_dir(self.config),
                    timeout_seconds=browser_timeout,
                    browser=browser,
                ).start()
                try:
                    result = session.download_ssrn_pdf(
                        output_path=output_path,
                        official_source=source,
                    )
                finally:
                    session.close()

            if not result.success:
                self.db.insert_log(
                    action="official_download",
                    status="retry",
                    doi=doi,
                    mirror="ssrn-browser",
                    message=(
                        "SSRN Selenium download failed: "
                        f"{result.error_message or 'unknown error'}"
                    ),
                    response_time_ms=result.response_time_ms,
                )
            return result

        return self._download_direct(doi, output_path, source)

    def _download_direct(
        self,
        doi: str,
        output_path: Path,
        source: Dict[str, str],
    ) -> DownloadResult:
        attempt_errors = []
        attempts = [False]
        if self.config.ssrn_cookie:
            attempts.append(True)

        last_pdf_url = source.get("pdf_url")
        last_response_time: Optional[int] = None

        for use_cookie in attempts:
            label = "cookie" if use_cookie else "public"
            pdf_url, page_response_time, resolve_error = self._resolve_pdf_url(source, use_cookie=use_cookie)
            if page_response_time:
                last_response_time = (last_response_time or 0) + page_response_time
            if resolve_error or not pdf_url:
                attempt_errors.append(f"{label}: {resolve_error or 'Could not resolve SSRN PDF URL'}")
                continue

            last_pdf_url = pdf_url
            success, file_size, sha256, response_time, error = self._download_pdf_with_curl(
                pdf_url,
                output_path,
                source,
                use_cookie=use_cookie,
            )
            if not success:
                success, file_size, sha256, response_time, error = self._download_pdf_httpx(
                    pdf_url,
                    output_path,
                    source,
                    use_cookie=use_cookie,
                )
            if response_time is not None:
                last_response_time = (last_response_time or 0) + response_time
            if success:
                return DownloadResult(
                    success=True,
                    file_path=output_path,
                    file_size=file_size,
                    sha256=sha256,
                    mirror=source["source"],
                    scihub_url=source["page_url"],
                    pdf_url=pdf_url,
                    response_time_ms=last_response_time,
                )

            attempt_errors.append(f"{label}: {error or 'SSRN PDF download failed'}")

        error = "; ".join(attempt_errors) if attempt_errors else "SSRN PDF download failed"
        self.db.insert_log(
            action="official_download",
            status="retry",
            doi=doi,
            mirror=source["source"],
            message=f"Official PDF download failed: {error}",
            response_time_ms=last_response_time,
        )
        return DownloadResult(
            success=False,
            mirror=source["source"],
            scihub_url=source["page_url"],
            pdf_url=last_pdf_url,
            error_message=error,
            response_time_ms=last_response_time,
        )

    def _headers(self, source: Dict[str, str], *, use_cookie: bool = True) -> Dict[str, str]:
        headers = {
            "User-Agent": self.config.official_user_agent or self.config.user_agent,
            "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": source["page_url"],
            "Connection": "keep-alive",
        }
        if use_cookie and self.config.ssrn_cookie:
            headers["Cookie"] = self.config.ssrn_cookie
        return headers

    def _page_headers(self, source: Dict[str, str], *, use_cookie: bool = False) -> Dict[str, str]:
        headers = self._headers(source, use_cookie=use_cookie)
        headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        return headers

    def _resolve_pdf_url(
        self,
        source: Dict[str, str],
        *,
        use_cookie: bool = False,
    ) -> Tuple[Optional[str], Optional[int], Optional[str]]:
        html_text, response_time, error = self._fetch_page_html(source, use_cookie=use_cookie)
        if error or not html_text:
            return None, response_time, error or "SSRN page was empty"

        pdf_url = _extract_ssrn_pdf_url(html_text, source["page_url"], source["abstract_id"])
        if not pdf_url:
            return None, response_time, "Could not find SSRN PDF delivery URL on abstract page"

        return pdf_url, response_time, None

    def _fetch_page_html(
        self,
        source: Dict[str, str],
        *,
        use_cookie: bool = False,
    ) -> Tuple[Optional[str], Optional[int], Optional[str]]:
        html_text, response_time, error = self._fetch_page_html_with_curl(source, use_cookie=use_cookie)
        if html_text or not error:
            return html_text, response_time, error

        start_time = time.time()
        try:
            with httpx.Client(
                timeout=self.config.scihub_timeout,
                proxy=self.config.https_proxy or self.config.http_proxy,
                follow_redirects=True,
            ) as client:
                response = client.get(source["page_url"], headers=self._page_headers(source, use_cookie=use_cookie))

            response_time = int((time.time() - start_time) * 1000)
            if response.status_code >= 400:
                return None, response_time, f"SSRN page returned HTTP {response.status_code}"
            if self._looks_blocked(response.text):
                return None, response_time, "Captcha or browser verification detected on SSRN page"
            return response.text, response_time, None
        except Exception as e:
            return None, int((time.time() - start_time) * 1000), f"SSRN page request failed: {str(e)}"

    def _fetch_page_html_with_curl(
        self,
        source: Dict[str, str],
        *,
        use_cookie: bool = False,
    ) -> Tuple[Optional[str], Optional[int], Optional[str]]:
        curl_path = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_path:
            return None, None, "curl executable not found"

        args = [
            curl_path,
            "-L",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            str(max(int(self.config.scihub_timeout), 1)),
            "-A",
            self.config.official_user_agent or self.config.user_agent,
            "-H",
            "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "-H",
            "Accept-Language: en-US,en;q=0.9",
        ]
        if use_cookie and self.config.ssrn_cookie:
            args.extend(["-H", f"Cookie: {self.config.ssrn_cookie}"])
        proxy = self.config.https_proxy or self.config.http_proxy
        if proxy:
            args.extend(["--proxy", proxy])
        args.append(source["page_url"])

        start_time = time.time()
        try:
            completed = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(int(self.config.scihub_timeout), 1) + 10,
                check=False,
            )
            response_time = int((time.time() - start_time) * 1000)
            if completed.returncode != 0:
                stderr = (completed.stderr or completed.stdout or "").strip()
                return None, response_time, f"curl SSRN page failed ({completed.returncode}): {stderr}"

            html_text = completed.stdout
            if self._looks_blocked(html_text):
                return None, response_time, "Captcha or browser verification detected on SSRN page"
            if not html_text.strip():
                return None, response_time, "SSRN page was empty"
            return html_text, response_time, None
        except Exception as e:
            return None, int((time.time() - start_time) * 1000), f"curl SSRN page request failed: {str(e)}"

    def _download_pdf_httpx(
        self,
        pdf_url: str,
        output_path: Path,
        source: Dict[str, str],
        *,
        use_cookie: bool = True,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[int], Optional[str]]:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_suffix(f"{output_path.suffix}.part")
        temp_path.unlink(missing_ok=True)

        start_time = time.time()
        try:
            with httpx.Client(
                headers=self._headers(source, use_cookie=use_cookie),
                timeout=self.config.scihub_timeout,
                proxy=self.config.https_proxy or self.config.http_proxy,
                follow_redirects=True,
            ) as client:
                with client.stream("GET", pdf_url) as response:
                    response_time = int((time.time() - start_time) * 1000)
                    if response.status_code >= 400:
                        return False, None, None, response_time, f"SSRN PDF returned HTTP {response.status_code}"
                    with open(temp_path, "wb") as f:
                        for chunk in response.iter_bytes(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

            is_valid, file_size, sha256, error = inspect_local_pdf(temp_path)
            if not is_valid:
                temp_path.unlink(missing_ok=True)
                return False, file_size, sha256, response_time, error

            temp_path.replace(output_path)
            return True, file_size, sha256, response_time, None
        except Exception as e:
            temp_path.unlink(missing_ok=True)
            return False, None, None, int((time.time() - start_time) * 1000), str(e)

    def _download_pdf_with_curl(
        self,
        pdf_url: str,
        output_path: Path,
        source: Dict[str, str],
        *,
        use_cookie: bool = True,
    ) -> Tuple[bool, Optional[int], Optional[str], Optional[int], Optional[str]]:
        curl_path = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_path:
            return False, None, None, None, "curl executable not found"

        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_suffix(f"{output_path.suffix}.part")
        temp_path.unlink(missing_ok=True)

        args = [
            curl_path,
            "-L",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            str(max(int(self.config.scihub_timeout), 1)),
            "-A",
            self.config.official_user_agent or self.config.user_agent,
            "-e",
            source["page_url"],
            "-H",
            "Accept: application/pdf,application/octet-stream,*/*;q=0.8",
            "-H",
            f"Referer: {source['page_url']}",
            "-H",
            "Accept-Language: en-US,en;q=0.9",
            "-o",
            str(temp_path),
        ]
        if use_cookie and self.config.ssrn_cookie:
            args.extend(["-H", f"Cookie: {self.config.ssrn_cookie}"])
        proxy = self.config.https_proxy or self.config.http_proxy
        if proxy:
            args.extend(["--proxy", proxy])
        args.append(pdf_url)

        start_time = time.time()
        try:
            completed = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=max(int(self.config.scihub_timeout), 1) + 10,
                check=False,
            )
            response_time = int((time.time() - start_time) * 1000)
            if completed.returncode != 0:
                temp_path.unlink(missing_ok=True)
                stderr = (completed.stderr or completed.stdout or "").strip()
                return False, None, None, response_time, f"curl failed ({completed.returncode}): {stderr}"

            is_valid, file_size, sha256, error = inspect_local_pdf(temp_path)
            if not is_valid:
                temp_path.unlink(missing_ok=True)
                return False, file_size, sha256, response_time, error

            temp_path.replace(output_path)
            return True, file_size, sha256, response_time, None
        except Exception as e:
            temp_path.unlink(missing_ok=True)
            return False, None, None, int((time.time() - start_time) * 1000), str(e)

    @staticmethod
    def _looks_blocked(html_text: str) -> bool:
        text = html_text.casefold()
        return (
            "captcha" in text
            or "recaptcha" in text
            or "verify you are human" in text
            or "checking if the site connection is secure" in text
            or "just a moment" in text
            or "are you a robot" in text
        )
