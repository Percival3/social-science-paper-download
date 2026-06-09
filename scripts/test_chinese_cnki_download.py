"""
Browser-assisted CNKI PDF-only download probe for selected Chinese journals.

This is a feasibility script only. It uses an interactive browser session so the
user can log in and pass CNKI verification manually. It never attempts to bypass
captcha, paywalls, or access controls; it only clicks visible PDF download links
after the page is accessible.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlencode

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import WebDriverWait

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_OUTPUT_DIR = Path("data/tmp/chinese_cnki_download_test")
DEFAULT_ADVANCED_URL = "https://kns.cnki.net/kns8s/AdvSearch"
RESULT_FIELDS = [
    "journal",
    "year",
    "issue",
    "source_journal",
    "title",
    "download_url",
    "status",
    "file_size",
    "error",
]

JOURNAL_ISSNS = {
    "经济研究": "0577-9154",
    "中国社会科学": "1002-4921",
    "金融研究": "1002-7246",
    "世界经济": "1002-9621",
    "管理世界": "1002-5502",
    "中国经济史研究": "1002-8005",
}
TARGET_JOURNALS = list(JOURNAL_ISSNS)

CNKI_BLOCKED_TERMS = (
    "请登录",
    "未登录",
    "登录后",
    "验证码",
    "安全验证",
    "滑块",
    "captcha",
    "verify/home",
    "blockPuzzle",
)

ARTICLE_HREF_HINTS = (
    "kcms",
    "detail/detail",
    "article/abstract",
    "kns/detail",
    "kcms2/article",
    "wktextcontent.aspx",
    "contentid=",
)

NON_ARTICLE_TEXT = (
    "pdf",
    "caj",
    "下载",
    "在线阅读",
    "html阅读",
    "查看摘要",
    "收藏",
    "导出",
    "引用",
    "首页",
    "下一页",
    "上一页",
)


@dataclass
class DownloadResult:
    journal: str
    year: str = ""
    issue: str = ""
    source_journal: str = ""
    title: str = ""
    download_url: str = ""
    status: str = ""
    file_size: int = 0
    error: str = ""

    def to_row(self) -> dict[str, object]:
        return {field: getattr(self, field) for field in RESULT_FIELDS}


@dataclass
class ArticleLink:
    title: str
    href: str
    row_text: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Use a logged-in browser to test CNKI PDF-only downloads for Chinese journals."
    )
    parser.add_argument(
        "--journal",
        action="append",
        help="Journal name to test. Can be supplied multiple times. Defaults to all targets.",
    )
    parser.add_argument("--limit-per-journal", type=int, default=2)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    parser.add_argument("--browser-binary", type=Path, help="Optional browser executable path.")
    parser.add_argument("--driver-path", type=Path, help="Optional chromedriver/msedgedriver path.")
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "browser_profile",
        help="Dedicated browser profile for CNKI login persistence.",
    )
    parser.add_argument("--page-timeout", type=int, default=45)
    parser.add_argument("--download-timeout", type=int, default=90)
    parser.add_argument(
        "--sleep",
        type=float,
        default=20.0,
        help="Delay between article downloads. Default is intentionally conservative for CNKI.",
    )
    parser.add_argument(
        "--max-total-downloads",
        type=int,
        default=20,
        help="Stop after this many successful PDF downloads in one run.",
    )
    parser.add_argument(
        "--allow-unverified-source",
        action="store_true",
        help="Download even when the detail page source journal cannot be verified. Not recommended.",
    )
    parser.add_argument(
        "--search-mode",
        choices=["advanced", "source", "keyword"],
        default="advanced",
        help="Use CNKI advanced source search by default; source/keyword are fallbacks.",
    )
    parser.add_argument(
        "--advanced-source-key",
        choices=["issn", "name"],
        default="issn",
        help="Value entered in advanced-search source field. ISSN is the default for exactness.",
    )
    parser.add_argument(
        "--advanced-url",
        default=DEFAULT_ADVANCED_URL,
        help=(
            "CNKI advanced-search URL. Defaults to the modern kns8s page; pass a "
            "captchaId URL here if CNKI generated one in your browser."
        ),
    )
    parser.add_argument(
        "--no-manual-login",
        action="store_true",
        help="Do not pause after opening the first CNKI page for manual login/verification.",
    )
    parser.add_argument(
        "--manual-if-needed",
        action="store_true",
        default=True,
        help="Pause if no article candidates are found so the user can navigate manually.",
    )
    parser.add_argument(
        "--no-manual-if-needed",
        dest="manual_if_needed",
        action="store_false",
        help="Do not pause when the generated CNKI search page yields no article links.",
    )
    parser.add_argument(
        "--start-url",
        help=(
            "Optional URL to test instead of generated CNKI search URLs. Useful after you "
            "manually open a specific journal issue page."
        ),
    )
    return parser.parse_args()


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", "", value or "")


def normalize_journal_name(value: str) -> str:
    cleaned = normalize_text(value)
    cleaned = re.sub(r"^[《<【\[]+", "", cleaned)
    cleaned = re.sub(r"[》>】\]]+$", "", cleaned)
    cleaned = re.sub(r"^(来源|文献来源|刊名|期刊|Source|Journal)[:：]?", "", cleaned, flags=re.IGNORECASE)
    return cleaned


def journal_names_match(source: str, target: str) -> bool:
    source_norm = normalize_journal_name(source)
    target_norm = normalize_journal_name(target)
    if not source_norm or not target_norm:
        return False
    if source_norm == target_norm:
        return True
    exact_markers = (
        f"《{target_norm}》",
        f"来源：{target_norm}",
        f"来源:{target_norm}",
        f"刊名：{target_norm}",
        f"刊名:{target_norm}",
        f"文献来源：{target_norm}",
        f"文献来源:{target_norm}",
    )
    compact_source = normalize_text(source)
    return any(marker in compact_source for marker in exact_markers)


def sanitize_filename(value: str, max_length: int = 140) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned or "untitled")[:max_length]


def browser_binary_candidates(browser: str) -> list[Path]:
    if browser == "edge":
        return [
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ]
    return [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]


def find_browser_binary(browser: str, explicit: Optional[Path]) -> Optional[Path]:
    if explicit:
        return explicit
    for candidate in browser_binary_candidates(browser):
        if candidate.exists():
            return candidate
    return None


def configure_download_options(options: ChromeOptions | EdgeOptions, output_dir: Path) -> None:
    prefs = {
        "download.default_directory": str(output_dir.resolve()),
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True,
        "safebrowsing.enabled": True,
    }
    options.add_experimental_option("prefs", prefs)
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--disable-notifications")
    options.add_argument("--start-maximized")


def build_driver(args: argparse.Namespace, output_dir: Path) -> WebDriver:
    args.profile_dir.mkdir(parents=True, exist_ok=True)
    binary = find_browser_binary(args.browser, args.browser_binary)

    if args.browser == "edge":
        options = EdgeOptions()
        if binary:
            options.binary_location = str(binary)
        options.add_argument(f"--user-data-dir={args.profile_dir.resolve()}")
        configure_download_options(options, output_dir)
        service = EdgeService(executable_path=str(args.driver_path)) if args.driver_path else EdgeService()
        return webdriver.Edge(service=service, options=options)

    options = ChromeOptions()
    if binary:
        options.binary_location = str(binary)
    options.add_argument(f"--user-data-dir={args.profile_dir.resolve()}")
    configure_download_options(options, output_dir)
    service = ChromeService(executable_path=str(args.driver_path)) if args.driver_path else ChromeService()
    return webdriver.Chrome(service=service, options=options)


def cnki_search_url(journal: str, search_mode: str) -> str:
    korder = "LY" if search_mode == "source" else "SU"
    params = {
        "crossids": "YSTT4HG0,LSTPFY1C,JUP3MUPD,MPMFIG1A,WQ0UVIAA,BLZOG7CK,EMRPGLPA,PWFIRAGL,NLBO1Z6R,NN3FJMUV",
        "korder": korder,
        "kw": journal,
    }
    return f"https://kns.cnki.net/kns8s/defaultresult/index?{urlencode(params)}"


def advanced_source_query(journal: str, source_key: str) -> str:
    if source_key == "issn":
        return JOURNAL_ISSNS.get(journal, journal)
    return journal


def cnki_advanced_search_url(args: argparse.Namespace) -> str:
    return args.advanced_url


def set_native_select_by_option_text(driver: WebDriver, option_patterns: tuple[str, ...]) -> bool:
    script = """
        const patterns = arguments[0];
        const selects = Array.from(document.querySelectorAll('select'));
        for (const select of selects) {
            const options = Array.from(select.options || []);
            const match = options.find((option) => {
                const text = (option.textContent || '').replace(/\\s+/g, '');
                return patterns.some((pattern) => text.includes(pattern));
            });
            if (match) {
                select.value = match.value;
                select.dispatchEvent(new Event('change', {bubbles: true}));
                select.dispatchEvent(new Event('input', {bubbles: true}));
                return true;
            }
        }
        return false;
    """
    try:
        return bool(driver.execute_script(script, list(option_patterns)))
    except WebDriverException:
        return False


def click_custom_dropdown_option(
    driver: WebDriver,
    trigger_patterns: tuple[str, ...],
    option_patterns: tuple[str, ...],
) -> bool:
    trigger_xpath = " | ".join(
        f"//*[contains(normalize-space(.), '{pattern}') and not(self::script) and not(self::style)]"
        for pattern in trigger_patterns
    )
    try:
        triggers = driver.find_elements(By.XPATH, trigger_xpath)
    except WebDriverException:
        return False

    for trigger in triggers[:20]:
        try:
            if not trigger.is_displayed() or not trigger.is_enabled():
                continue
            text = normalize_text(trigger.text or trigger.get_attribute("title") or "")
            if not text or len(text) > 20:
                continue
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", trigger)
            trigger.click()
            time.sleep(0.5)
        except WebDriverException:
            continue

        for pattern in option_patterns:
            try:
                options = driver.find_elements(
                    By.XPATH,
                    f"//*[normalize-space(.)='{pattern}' or contains(normalize-space(.), '{pattern}')]",
                )
            except WebDriverException:
                continue
            for option in options[:20]:
                try:
                    if not option.is_displayed() or not option.is_enabled():
                        continue
                    option_text = normalize_text(option.text or option.get_attribute("title") or "")
                    if pattern not in option_text or len(option_text) > 30:
                        continue
                    option.click()
                    time.sleep(0.5)
                    return True
                except WebDriverException:
                    continue
    return False


def configure_advanced_source_exact_controls(driver: WebDriver) -> tuple[bool, bool]:
    source_ok = set_native_select_by_option_text(driver, ("文献来源", "来源", "刊名", "期刊名称"))
    exact_ok = set_native_select_by_option_text(driver, ("精确",))

    if not source_ok:
        source_ok = click_custom_dropdown_option(
            driver,
            ("主题", "篇名", "关键词", "作者", "摘要"),
            ("文献来源", "来源", "刊名", "期刊名称"),
        )
    if not exact_ok:
        exact_ok = click_custom_dropdown_option(
            driver,
            ("模糊", "包含", "精确"),
            ("精确",),
        )
    return source_ok, exact_ok


def fill_advanced_query_input(driver: WebDriver, query: str) -> bool:
    selectors = (
        "#magazine_value1",
        "input[placeholder*='请输入']",
        "input[type='text']",
        "input:not([type])",
        "input[type='search']",
    )
    for selector in selectors:
        try:
            inputs = driver.find_elements(By.CSS_SELECTOR, selector)
        except WebDriverException:
            continue

        for input_element in inputs:
            try:
                if not input_element.is_displayed() or not input_element.is_enabled():
                    continue
                attrs = " ".join(
                    input_element.get_attribute(name) or ""
                    for name in ("id", "name", "class", "placeholder", "type")
                ).lower()
                if any(skip in attrs for skip in ("captcha", "verify", "page", "date", "year")):
                    continue
                driver.execute_script(
                    """
                    const input = arguments[0];
                    const value = arguments[1];
                    input.focus();
                    input.value = value;
                    input.dispatchEvent(new Event('input', {bubbles: true}));
                    input.dispatchEvent(new Event('change', {bubbles: true}));
                    """,
                    input_element,
                    query,
                )
                time.sleep(0.3)
                return True
            except WebDriverException:
                continue
    return False


def click_first_search_button(driver: WebDriver) -> bool:
    script = """
        const elements = Array.from(document.querySelectorAll('a,button,input'));
        const candidates = elements.filter((el) => {
            const text = (el.innerText || el.value || el.title || '').replace(/\\s+/g, '');
            if (!text || /二次检索|在结果中检索/.test(text)) return false;
            return text === '检索' || text === '搜索' || text === '开始检索';
        });
        const target = candidates.find((el) => {
            const rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
        });
        if (!target) return false;
        target.click();
        return true;
    """
    try:
        return bool(driver.execute_script(script))
    except WebDriverException:
        return False


def run_advanced_source_search(driver: WebDriver, journal: str, args: argparse.Namespace) -> bool:
    query = advanced_source_query(journal, args.advanced_source_key)
    url = cnki_advanced_search_url(args)
    print(f"  advanced_url: {url}")
    print(f"  source_query: {query} ({args.advanced_source_key})")
    driver.get(url)
    wait_for_page_ready(driver, args.page_timeout)

    if page_looks_blocked(driver):
        return False

    source_ok, exact_ok = configure_advanced_source_exact_controls(driver)
    input_ok = fill_advanced_query_input(driver, query)
    print(f"  advanced_controls: source={source_ok} exact={exact_ok} input={input_ok}")
    if not input_ok or not source_ok:
        return False

    time.sleep(0.5)
    if not click_first_search_button(driver):
        return False
    time.sleep(2.0)
    wait_for_page_ready(driver, args.page_timeout)
    return True


def selected_journals(names: Optional[list[str]]) -> list[str]:
    if not names:
        return TARGET_JOURNALS
    requested = {normalize_text(name) for name in names}
    journals = [journal for journal in TARGET_JOURNALS if normalize_text(journal) in requested]
    missing = requested - {normalize_text(journal) for journal in journals}
    if missing:
        known = "、".join(TARGET_JOURNALS)
        raise SystemExit(f"Unknown journal(s): {', '.join(sorted(missing))}. Known: {known}")
    return journals


def page_looks_blocked(driver: WebDriver) -> bool:
    url = driver.current_url
    source = driver.page_source[:8000]
    text = f"{url}\n{source}".lower()
    return any(term.lower() in text for term in CNKI_BLOCKED_TERMS)


def current_page_is_journal_context(driver: WebDriver, journal: str) -> bool:
    url = driver.current_url.lower()
    if "defaultresult" in url or "brief/result" in url:
        return False
    if "cbpt.cnki.net" not in url and "/knavi/journals/" not in url:
        return False
    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text[:5000]
    except WebDriverException:
        body_text = ""
    return journal_names_match(body_text, journal)


def wait_for_page_ready(driver: WebDriver, timeout: int) -> None:
    WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return document.readyState") in {"interactive", "complete"}
    )


def pause_for_manual_login(driver: WebDriver, journal: str) -> None:
    print(
        f"\n[{journal}] Browser is open. Log in to CNKI, pass any verification, "
        "and navigate if needed; press Enter here when the page is ready."
    )
    input()
    try:
        wait_for_page_ready(driver, 15)
    except TimeoutException:
        pass


def sort_by_latest_if_possible(driver: WebDriver) -> None:
    patterns = (
        "发表时间",
        "出版时间",
        "更新时间",
        "最新",
    )
    for pattern in patterns:
        try:
            element = driver.find_element(By.XPATH, f"//*[contains(normalize-space(.), '{pattern}')]")
            if element.is_displayed() and element.is_enabled():
                element.click()
                time.sleep(1.5)
                return
        except (NoSuchElementException, WebDriverException):
            continue


def ancestor_text(anchor: WebElement) -> str:
    xpaths = (
        "./ancestor::tr[1]",
        "./ancestor::li[1]",
        "./ancestor::div[contains(@class, 'result') or contains(@class, 'item')][1]",
        "./ancestor::div[1]",
    )
    for xpath in xpaths:
        try:
            text = anchor.find_element(By.XPATH, xpath).text
            if text:
                return text
        except (NoSuchElementException, StaleElementReferenceException):
            continue
    try:
        return anchor.text
    except StaleElementReferenceException:
        return ""


def looks_like_article_anchor(text: str, href: str) -> bool:
    normalized = normalize_text(text).lower()
    href_lower = (href or "").lower()
    if not normalized or len(normalized) < 4:
        return False
    if any(word in normalized for word in NON_ARTICLE_TEXT):
        return False
    return any(hint in href_lower for hint in ARTICLE_HREF_HINTS)


def collect_article_links(driver: WebDriver, journal: str, limit: int) -> list[ArticleLink]:
    links: list[ArticleLink] = []
    seen: set[str] = set()
    anchors = driver.find_elements(By.TAG_NAME, "a")
    expected = normalize_text(journal)
    page_has_journal = current_page_is_journal_context(driver, journal)

    for anchor in anchors:
        try:
            title = anchor.get_attribute("title") or anchor.text
            href = anchor.get_attribute("href") or ""
        except StaleElementReferenceException:
            continue

        title = re.sub(r"\s+", " ", title or "").strip()
        if not looks_like_article_anchor(title, href):
            continue

        row_text = ancestor_text(anchor)
        if expected and not page_has_journal and expected not in normalize_text(row_text + title):
            continue

        key = href or title
        if key in seen:
            continue
        links.append(ArticleLink(title=title, href=href, row_text=row_text))
        seen.add(key)
        if len(links) >= limit:
            break

    return links


def extract_year_issue(text: str) -> tuple[str, str]:
    year = ""
    issue = ""
    year_match = re.search(r"(19|20)\d{2}", text)
    if year_match:
        year = year_match.group(0)

    issue_patterns = (
        r"((?:19|20)\d{2}年\s*第?\s*\d+\s*期)",
        r"((?:19|20)\d{2}年\s*\d+\s*期)",
        r"((?:19|20)\d{2}\s*年?\s*No\.\s*\d+)",
    )
    for pattern in issue_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            issue = re.sub(r"\s+", " ", match.group(1)).strip()
            break
    return year, issue


def clean_source_candidate(value: str) -> str:
    value = re.sub(r"\s+", " ", value or "").strip()
    value = re.sub(r"^(来源|文献来源|刊名|期刊|Source|Journal)\s*[:：]\s*", "", value, flags=re.IGNORECASE)
    value = value.strip(" 《》<>【】[]()（）")
    value = re.split(r"\s{2,}|[|｜,，;；]", value, maxsplit=1)[0].strip()
    return value


def extract_source_journal(driver: WebDriver, page_text: str, target: str) -> str:
    try:
        metas = driver.execute_script(
            """
            return Array.from(document.querySelectorAll('meta')).map((m) => ({
                name: m.getAttribute('name') || m.getAttribute('property') || '',
                content: m.getAttribute('content') || ''
            }));
            """
        )
    except WebDriverException:
        metas = []

    meta_names = {
        "citation_journal_title",
        "citation_publication_title",
        "journal_title",
        "dc.source",
        "source",
    }
    candidates: list[str] = []
    for meta in metas or []:
        name = str(meta.get("name", "")).lower()
        content = clean_source_candidate(str(meta.get("content", "")))
        if content and (name in meta_names or "journal" in name or "source" in name):
            candidates.append(content)

    patterns = (
        r"(?:来源|文献来源|刊名|期刊)\s*[:：]\s*《?([^\n《》<>|｜;；,，]{2,60})》?",
        r"《([^《》]{2,40})》\s*(?:\d{4}年|来源|期刊)",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, page_text):
            candidates.append(clean_source_candidate(match.group(1)))

    try:
        journalish_links = driver.find_elements(
            By.XPATH,
            "//a[contains(@href, 'journal') or contains(@href, 'Journal') or "
            "contains(@href, 'navi') or contains(@href, 'CJFD')]",
        )
    except WebDriverException:
        journalish_links = []

    for link in journalish_links:
        try:
            text = clean_source_candidate(link.text or link.get_attribute("title") or "")
        except StaleElementReferenceException:
            continue
        if text:
            candidates.append(text)

    for candidate in candidates:
        if journal_names_match(candidate, target):
            return target
    for candidate in candidates:
        if candidate:
            return candidate
    return ""


def find_pdf_download_element(driver: WebDriver) -> Optional[WebElement]:
    candidates: list[WebElement] = []
    xpaths = (
        "//a[contains(translate(normalize-space(.), 'pdf', 'PDF'), 'PDF')]",
        "//a[contains(translate(@href, 'pdf', 'PDF'), 'PDF')]",
        "//*[self::button or self::span or self::div][contains(translate(normalize-space(.), 'pdf', 'PDF'), 'PDF')]",
    )
    for xpath in xpaths:
        try:
            candidates.extend(driver.find_elements(By.XPATH, xpath))
        except WebDriverException:
            continue

    for element in candidates:
        try:
            text = (element.text or element.get_attribute("title") or "").strip()
            href = element.get_attribute("href") or ""
            combined = f"{text} {href}".lower()
            if "caj" in combined:
                continue
            if "pdf" not in combined:
                continue
            if element.is_displayed() and element.is_enabled():
                return element
        except StaleElementReferenceException:
            continue
    return None


def current_files(download_dir: Path) -> set[Path]:
    return {path.resolve(strict=False) for path in download_dir.glob("*") if path.is_file()}


def has_active_temp_file(pdf_path: Path) -> bool:
    temp_suffixes = (".crdownload", ".tmp", ".download")
    return any(pdf_path.with_name(f"{pdf_path.name}{suffix}").exists() for suffix in temp_suffixes)


def valid_pdf(path: Path) -> tuple[bool, int, str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            header = fh.read(4)
    except OSError as exc:
        return False, 0, str(exc)

    if size <= 1024:
        return False, size, "PDF is smaller than 1KB"
    if header != b"%PDF":
        return False, size, "file does not start with %PDF"
    return True, size, ""


def wait_for_new_pdf(
    download_dir: Path,
    before: set[Path],
    timeout: int,
) -> tuple[Optional[Path], int, Optional[Path], str]:
    deadline = time.time() + timeout
    newest_caj: Optional[Path] = None

    while time.time() < deadline:
        files = current_files(download_dir) - before
        for path in sorted(files, key=lambda p: p.stat().st_mtime if p.exists() else 0):
            suffix = path.suffix.lower()
            if suffix == ".caj":
                newest_caj = path
                continue
            if suffix != ".pdf":
                continue
            if has_active_temp_file(path):
                continue

            first_size = path.stat().st_size
            time.sleep(0.8)
            if not path.exists() or path.stat().st_size != first_size:
                continue

            ok, size, error = valid_pdf(path)
            if ok:
                return path, size, newest_caj, ""
            return path, size, newest_caj, error
        time.sleep(0.5)

    if newest_caj:
        return None, newest_caj.stat().st_size, newest_caj, "CAJ downloaded; PDF-only mode rejected it"
    return None, 0, None, "timed out waiting for a new PDF download"


def move_pdf(path: Path, output_dir: Path, journal: str, title: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"{sanitize_filename(journal + '_' + title)}.pdf"
    suffix = 2
    while target.exists():
        target = output_dir / f"{sanitize_filename(journal + '_' + title)}_{suffix:02d}.pdf"
        suffix += 1
    if path.resolve(strict=False) != target.resolve(strict=False):
        shutil.move(str(path), str(target))
    return target


def remove_rejected_caj(path: Optional[Path], download_dir: Path) -> None:
    if not path:
        return
    try:
        resolved = path.resolve(strict=False)
        root = download_dir.resolve(strict=False)
        if root in resolved.parents and path.suffix.lower() == ".caj":
            path.unlink(missing_ok=True)
    except OSError:
        return


def click_pdf_download(
    driver: WebDriver,
    journal: str,
    article: ArticleLink,
    download_dir: Path,
    timeout: int,
) -> DownloadResult:
    result = DownloadResult(journal=journal, title=article.title, download_url=article.href)
    before = current_files(download_dir)

    pdf_element = find_pdf_download_element(driver)
    if not pdf_element:
        result.status = "no_download_link"
        result.error = "no visible PDF download link found; CAJ links are intentionally ignored"
        return result

    try:
        result.download_url = pdf_element.get_attribute("href") or driver.current_url
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", pdf_element)
        time.sleep(0.3)
        pdf_element.click()
    except ElementClickInterceptedException:
        driver.execute_script("arguments[0].click();", pdf_element)
    except WebDriverException as exc:
        result.status = "http_error"
        result.error = f"failed to click PDF download element: {exc}"
        return result

    pdf_path, size, caj_path, error = wait_for_new_pdf(download_dir, before, timeout)
    result.file_size = size
    if error:
        result.status = "not_pdf" if caj_path else "timeout"
        result.error = error
        remove_rejected_caj(caj_path, download_dir)
        return result

    if not pdf_path:
        result.status = "timeout"
        result.error = "no PDF path returned"
        return result

    final_path = move_pdf(pdf_path, download_dir, journal, article.title)
    result.status = "success"
    result.file_size = final_path.stat().st_size
    return result


def probe_article(
    driver: WebDriver,
    journal: str,
    article: ArticleLink,
    download_dir: Path,
    page_timeout: int,
    download_timeout: int,
    allow_unverified_source: bool,
) -> DownloadResult:
    result = DownloadResult(journal=journal, title=article.title, download_url=article.href)
    try:
        driver.execute_script("window.open(arguments[0], '_blank');", article.href)
        driver.switch_to.window(driver.window_handles[-1])
        wait_for_page_ready(driver, page_timeout)
        time.sleep(1.5)

        page_text = driver.find_element(By.TAG_NAME, "body").text
        year, issue = extract_year_issue(article.row_text + "\n" + page_text)
        result.year = year
        result.issue = issue
        source_journal = extract_source_journal(driver, page_text, journal)
        result.source_journal = source_journal

        if page_looks_blocked(driver):
            result.status = "blocked_or_captcha"
            result.error = "CNKI detail page appears to require login or verification"
            return result

        if source_journal and not journal_names_match(source_journal, journal):
            result.status = "wrong_journal"
            result.error = f"detail page source journal is {source_journal!r}, expected {journal!r}"
            return result

        if not source_journal and not allow_unverified_source:
            result.status = "source_unverified"
            result.error = "could not verify the detail page source journal; pass --allow-unverified-source to override"
            return result

        download_result = click_pdf_download(driver, journal, article, download_dir, download_timeout)
        download_result.year = year
        download_result.issue = issue
        download_result.source_journal = source_journal
        return download_result
    except Exception as exc:  # noqa: BLE001 - keep probing other articles
        result.status = "http_error"
        result.error = str(exc)
        return result
    finally:
        if len(driver.window_handles) > 1:
            try:
                driver.close()
                driver.switch_to.window(driver.window_handles[0])
            except WebDriverException:
                pass


def probe_journal(
    driver: WebDriver,
    journal: str,
    args: argparse.Namespace,
    download_dir: Path,
    first_journal: bool,
    remaining_success_slots: int,
) -> list[DownloadResult]:
    if remaining_success_slots <= 0:
        return []

    used_advanced_search = args.search_mode == "advanced" and not args.start_url
    if used_advanced_search:
        if not run_advanced_source_search(driver, journal, args):
            if args.no_manual_login:
                return [
                    DownloadResult(
                        journal=journal,
                        status="blocked_or_captcha" if page_looks_blocked(driver) else "no_article_list",
                        error="CNKI advanced source search could not be automated",
                    )
                ]
            print(
                f"\n[{journal}] Advanced source search could not be automated. "
                "Please run advanced search manually: set field to 文献来源, match to 精确, "
                f"enter {advanced_source_query(journal, args.advanced_source_key)}, then press Enter."
            )
            input()
            wait_for_page_ready(driver, args.page_timeout)
    else:
        url = args.start_url or cnki_search_url(journal, args.search_mode)
        print(f"  search_url: {url}")
        driver.get(url)
        wait_for_page_ready(driver, args.page_timeout)
    time.sleep(args.sleep)

    if first_journal and not args.no_manual_login:
        pause_for_manual_login(driver, journal)

    if page_looks_blocked(driver):
        if args.no_manual_login:
            return [
                DownloadResult(
                    journal=journal,
                    status="blocked_or_captcha",
                    error="CNKI page requires login or verification",
                )
            ]
        pause_for_manual_login(driver, journal)

    sort_by_latest_if_possible(driver)
    article_limit = min(args.limit_per_journal, remaining_success_slots)
    links = collect_article_links(driver, journal, article_limit)

    if not links and args.manual_if_needed:
        print(
            f"\n[{journal}] No article links were parsed. Navigate the browser to a CNKI "
            "search result or journal issue page for this journal, then press Enter."
        )
        input()
        wait_for_page_ready(driver, args.page_timeout)
        links = collect_article_links(driver, journal, article_limit)

    if not links:
        return [
            DownloadResult(
                journal=journal,
                status="no_article_list",
                error="no article detail links parsed from current CNKI page",
            )
        ]

    results: list[DownloadResult] = []
    for article in links[:article_limit]:
        results.append(
            probe_article(
                driver,
                journal,
                article,
                download_dir,
                args.page_timeout,
                args.download_timeout,
                args.allow_unverified_source,
            )
        )
        time.sleep(args.sleep)
    return results


def write_results(results: Iterable[DownloadResult], output_dir: Path) -> tuple[Path, Path]:
    rows = [result.to_row() for result in results]
    csv_path = output_dir / "results.csv"
    json_path = output_dir / "results.json"

    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    with json_path.open("w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2)

    return csv_path, json_path


def main() -> int:
    args = parse_args()
    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    driver = build_driver(args, output_dir)
    all_results: list[DownloadResult] = []
    try:
        for index, journal in enumerate(selected_journals(args.journal)):
            successful_downloads = sum(1 for result in all_results if result.status == "success")
            remaining_success_slots = args.max_total_downloads - successful_downloads
            if remaining_success_slots <= 0:
                print(f"Reached --max-total-downloads={args.max_total_downloads}; stopping.")
                break
            print(f"[{journal}] probing CNKI PDF downloads...")
            results = probe_journal(
                driver,
                journal,
                args,
                output_dir,
                first_journal=index == 0,
                remaining_success_slots=remaining_success_slots,
            )
            all_results.extend(results)
            for result in results:
                title = result.title[:60] if result.title else "(no title)"
                print(f"  {result.status:18} {result.file_size:>8} {title}")
    finally:
        driver.quit()

    csv_path, json_path = write_results(all_results, output_dir)
    counts: dict[str, int] = {}
    for result in all_results:
        counts[result.status] = counts.get(result.status, 0) + 1

    print("\nStatus counts:")
    for status, count in sorted(counts.items()):
        print(f"  {status}: {count}")
    print(f"\nWrote {csv_path}")
    print(f"Wrote {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
