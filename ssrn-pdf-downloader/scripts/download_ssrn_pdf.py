#!/usr/bin/env python3
import argparse
import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path

import nodriver as uc

from ssrn_browser_flow import (
    navigate_to_delivery,
    wait_for_delivery_links,
    wait_for_page_ready,
    wait_for_pdf_download,
)


def abstract_url_from_input(url: str) -> str:
    if 'abstract_id=' in url:
        m = re.search(r'abstract_id=(\d+)', url)
        if m:
            return f'https://papers.ssrn.com/sol3/papers.cfm?abstract_id={m.group(1)}'
    if 'abstractid=' in url:
        m = re.search(r'abstractid=(\d+)', url)
        if m:
            return f'https://papers.ssrn.com/sol3/papers.cfm?abstract_id={m.group(1)}'
    m = re.search(r'/Delivery\.cfm/(\d+)\.pdf', url)
    if m:
        return f'https://papers.ssrn.com/sol3/papers.cfm?abstract_id={m.group(1)}'
    return url


def safe_filename(title: str, abstract_url: str) -> str:
    m = re.search(r'abstract_id=(\d+)', abstract_url)
    abstract_id = m.group(1) if m else 'ssrn-paper'
    base = re.sub(r'[^a-zA-Z0-9]+', '-', (title or '').strip()).strip('-').lower()
    if not base:
        base = f'ssrn-{abstract_id}'
    base = base[:80].strip('-')
    return f'{base or f"ssrn-{abstract_id}"}.pdf'


async def download_paper(paper_url: str, out_dir: Path) -> dict:
    browser = await uc.start(headless=False)
    download_dir = tempfile.mkdtemp()
    try:
        page = await browser.get(paper_url)

        await wait_for_page_ready(page)

        title = await page.evaluate('document.title') or 'SSRN Paper'

        # Find the primary download link
        links = await wait_for_delivery_links(page)
        if not links:
            raise RuntimeError('Could not find SSRN download link on page')

        pdf_url = links[0]

        # Set up CDP download to a temp directory
        await page.send(uc.cdp.browser.set_download_behavior(
            behavior='allow',
            download_path=download_dir,
        ))

        # Navigate to the PDF URL (browser has CF clearance cookies)
        await navigate_to_delivery(page, pdf_url)

        # Wait for the PDF, clicking SSRN's optional no-account download gate if it appears.
        pdf_src = await wait_for_pdf_download(page, download_dir)
        if not pdf_src or not pdf_src.exists():
            raise RuntimeError('PDF download did not complete within 90 seconds')

        filename = safe_filename(title, paper_url)
        pdf_path = out_dir / filename
        shutil.move(str(pdf_src), str(pdf_path))

        return {
            'ok': True,
            'paper_url': paper_url,
            'pdf_path': str(pdf_path.resolve()),
            'title': title,
            'filename': filename,
        }
    finally:
        shutil.rmtree(download_dir, ignore_errors=True)
        browser.stop()


def main():
    parser = argparse.ArgumentParser(description="Download one SSRN paper PDF")
    parser.add_argument("url", help="SSRN abstract page or Delivery.cfm URL")
    parser.add_argument(
        "--out-dir",
        default="papers",
        help="Directory where the downloaded PDF is saved (default: papers)",
    )
    args = parser.parse_args()

    input_url = args.url
    paper_url = abstract_url_from_input(input_url)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        result = asyncio.run(download_paper(paper_url, out_dir))
        print(json.dumps(result, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({
            'ok': False,
            'paper_url': paper_url,
            'error': str(e),
        }, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
