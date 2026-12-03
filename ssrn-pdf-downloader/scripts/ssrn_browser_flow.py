import asyncio
import json
import os
from pathlib import Path


CHALLENGE_TITLE_PREFIXES = (
    "just a moment",
    "one moment",
    "请稍候",
    "attention required! | cloudflare",
    "正在进行安全验证",
)
CHALLENGE_BODY_MARKERS = (
    "enable javascript and cookies to continue",
    "正在进行安全验证",
)


def _loads_eval_json(raw, default):
    if isinstance(raw, dict) and "value" in raw:
        raw = raw["value"]
    if not raw:
        return default
    return json.loads(raw)


async def accept_cookie_banner(page) -> None:
    await page.evaluate(
        """
        (() => {
            const direct = document.querySelector('#onetrust-accept-btn-handler');
            if (direct) {
                direct.click();
                return;
            }

            const buttons = Array.from(document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"]'));
            const accept = buttons.find((button) => {
                const text = (button.innerText || button.value || button.textContent || '').toLowerCase();
                return text.includes('accept all') || text.includes('accept cookies') || text.includes('接受');
            });
            if (accept) accept.click();
        })()
        """
    )


async def wait_for_page_ready(page, timeout_seconds: int = 90) -> None:
    saw_challenge = False
    for _ in range(max(1, timeout_seconds // 2)):
        await asyncio.sleep(2)
        title = await page.evaluate("document.title") or ""
        body = await page.evaluate('(document.body && document.body.innerText) || ""') or ""
        if not title.strip() and not body.strip():
            continue
        challenge_title = title.strip().lower().startswith(CHALLENGE_TITLE_PREFIXES)
        challenge_body = any(marker in body.lower() for marker in CHALLENGE_BODY_MARKERS)
        if not (challenge_title or challenge_body):
            await accept_cookie_banner(page)
            return
        saw_challenge = True

    if saw_challenge:
        raise RuntimeError(
            f"SSRN page did not finish loading or Cloudflare challenge did not resolve within {timeout_seconds} seconds"
        )
    raise RuntimeError(f"SSRN page load timed out after {timeout_seconds} seconds")


async def get_delivery_links(page) -> list[str]:
    raw = await page.evaluate(
        """
        JSON.stringify(Array.from(document.querySelectorAll("a[href*='Delivery.cfm']"))
            .map((a) => a.href || a.getAttribute('href') || '')
            .filter(Boolean))
        """
    )
    links = _loads_eval_json(raw, [])

    seen = set()
    unique = []
    for link in links:
        if link not in seen:
            seen.add(link)
            unique.append(link)

    unique.sort(key=lambda link: ("type=2" in link, link))
    return unique


async def wait_for_delivery_links(page, timeout_seconds: int = 45) -> list[str]:
    for _ in range(max(1, timeout_seconds // 2)):
        await accept_cookie_banner(page)
        links = await get_delivery_links(page)
        if links:
            return links
        await asyncio.sleep(2)
    return []


async def navigate_to_delivery(page, pdf_url: str) -> None:
    await page.evaluate(f"window.location.href = {json.dumps(pdf_url)}")


async def click_download_gate(page) -> dict:
    raw = await page.evaluate(
        """
        JSON.stringify((() => {
            const body = document.body?.innerText.toLowerCase() || '';
            if (document.title.trim().toLowerCase() === 'page cannot be found' &&
                body.includes('the page you are looking for cannot be found')) {
                return { clicked: false, text: '', notFound: true };
            }

            const elements = Array.from(document.querySelectorAll(
                'button, a, [role="button"], input[type="button"], input[type="submit"]'
            ));

            const visible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                return rect.width > 0 && rect.height > 0 &&
                    style.visibility !== 'hidden' &&
                    style.display !== 'none';
            };

            const label = (element) => (
                element.innerText ||
                element.value ||
                element.getAttribute('aria-label') ||
                element.textContent ||
                ''
            ).replace(/\\s+/g, ' ').trim();

            const bad = /sign\\s*in|log\\s*in|login|register|create account|subscribe|library|cookie|feedback/i;
            const noAccount = /without\\s+(registering|registration|signing|account)|continue\\s+without|download\\s+without|no\\s+thanks|not\\s+now|skip|不登录|无需登录|不注册|继续/i;
            const download = /download|下载/i;

            const candidates = elements
                .filter(visible)
                .map((element) => ({ element, text: label(element) }))
                .filter((candidate) => candidate.text && !bad.test(candidate.text));

            let target = candidates.find((candidate) => noAccount.test(candidate.text));
            if (!target) {
                target = candidates.find((candidate) => {
                    if (!download.test(candidate.text)) return false;
                    return !/download this paper|open pdf in browser/i.test(candidate.text);
                });
            }

            if (!target) return { clicked: false, text: '' };
            target.element.click();
            return { clicked: true, text: target.text };
        })())
        """
    )
    return _loads_eval_json(raw, {"clicked": False, "text": ""})


async def wait_for_pdf_download(page, download_dir: str, timeout_seconds: int = 90) -> Path | None:
    for _ in range(max(1, timeout_seconds // 2)):
        await asyncio.sleep(2)
        files = os.listdir(download_dir)
        pdf_files = [name for name in files if name.endswith(".pdf")]
        if pdf_files:
            return Path(download_dir) / pdf_files[0]

        gate = await click_download_gate(page)
        if gate.get("notFound"):
            raise RuntimeError("SSRN reports that the PDF download page cannot be found")

    return None
