"""PaperSearch institutional downloads using the shared Paper Harvester archive."""
import csv
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import click

from .config import Config
from .database import Database, Download, Paper
from .paths import build_pdf_path, is_non_downloadable_paper
from .pdf_utils import inspect_local_pdf
from .scihub import _choose_collision_safe_output_path


SOURCE = "papersearch-school"


def _batch_command():
    cli = Path(__file__).resolve().parents[1] / "integrations/papersearch/node_modules/papersearch/dist/cli.js"
    node = shutil.which("node")
    if not cli.is_file() or not node:
        raise click.ClickException("Install Node.js 22+ and run npm ci --prefix integrations/papersearch.")
    return [node, str(cli)]


def _publish_file(source: Path, target: Path) -> None:
    """Publish exclusively, including on filesystems without hard links."""
    try:
        os.link(source, target)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    output = target.open("xb")
    try:
        with output, source.open("rb") as input_pdf:
            shutil.copyfileobj(input_pdf, output)
    except BaseException:
        target.unlink()
        raise


def _archive(db: Database, config: Config, paper: Paper, source: Path, started: datetime):
    valid, size, digest, error = inspect_local_pdf(source)
    if not valid:
        raise ValueError(error)
    published = None
    try:
        with db.write_transaction() as archive:
            existing = archive.get_download_by_doi(paper.doi)
            if existing and existing.status == "success" and (existing.file_path or existing.sha256):
                location = existing.file_path or "already acquired"
            else:
                target, error = _choose_collision_safe_output_path(
                    db=archive, data_dir=config.data_dir, base_path=build_pdf_path(archive, config.pdf_dir, paper),
                    doi=paper.doi, success_path_owners={}, force=False,
                )
                if target is None:
                    raise ValueError(error)
                target.parent.mkdir(parents=True, exist_ok=True)
                _publish_file(source, target)
                published = target
                archive.insert_download(Download(
                    doi=paper.doi, file_path=str(target.relative_to(config.data_dir)),
                    file_size=size, sha256=digest, mirror=SOURCE, status="success",
                    attempts=1, started_at=started, completed_at=datetime.now(),
                ))
                location = str(target)
    except BaseException:
        if published is not None:
            published.unlink()
        raise
    try:
        source.unlink()
    except OSError as exc:
        click.echo(f"Archived PDF; unable to remove staging file {source}: {exc}", err=True)
    return location


def _record_failure(db, doi, reason, started):
    with db.write_transaction() as archive:
        previous = archive.get_download_by_doi(doi)
        if not previous or previous.status != "success":
            archive.insert_download(Download(
                doi=doi, mirror=SOURCE, status="failed", error_message=reason,
                attempts=1, started_at=started, completed_at=datetime.now(),
            ))
        archive.insert_log(action="download", status="fail", doi=doi, mirror=SOURCE, message=reason)
    click.echo(f"{doi}: {reason}", err=True)


def download_subscriptions(db: Database, config: Config, dois: list[str], school: str | None):
    papers = {}
    journals = db.list_journals()
    for doi in dois:
        paper = db.get_paper(doi)
        if paper is None:
            paper = Paper(doi=doi)
            db.insert_paper(paper)
        if is_non_downloadable_paper(paper):
            click.echo(f"{doi}: skipped non-paper")
            continue
        # Direct DOI lookups carry Crossref metadata but may lack a catalog ID.
        if not paper.journal_id and paper.crossref_raw:
            raw = json.loads(paper.crossref_raw)
            issns = set(raw.get("ISSN") or [])
            names = {s.casefold() for s in raw.get("container-title", [])}
            journal = next((j for j in journals if issns.intersection((j.issn, j.eissn))), None)
            journal = journal or next((j for j in journals if j.title.casefold() in names), None)
            if journal:
                paper.journal_id = journal.journal_id
                db.insert_paper(paper)
        papers[doi] = paper
    if not papers:
        return

    command = _batch_command()
    started = datetime.now()
    runs = (config.manifests_dir / "papersearch").resolve()
    batch = runs / uuid4().hex
    batch.mkdir(parents=True)
    request = {
        "items": [{"doi": p.doi, "title": p.title or ""} for p in papers.values()],
        "savePath": str(runs), "folderName": batch.name, "mode": "entitled_only",
        "content": "pdf", "useEntitledAccess": True, "useSciHub": False,
    }
    if school:
        request["school"] = school
    args = batch / "request.json"
    args.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    click.echo(f"PaperSearch batch: {batch}")
    # PaperSearch builds its per-DOI CSV from the run ledger.
    env = {**os.environ, "PAPER_SEARCH_RUNLOG": "1", "PAPER_SEARCH_RUNLOG_DIR": str(runs / "ledger")}
    result = subprocess.run([*command, "run", "download_batch", "--json-args", f"@{args}"], env=env)
    _archive_batch(db, config, papers, batch, started, result.returncode)


def _batch_rows(batch: Path):
    index = batch / "_run/article_index.csv"
    rows = {}
    if index.is_file():
        with index.open(encoding="utf-8-sig", newline="") as stream:
            rows = {row["doi"].lower(): row for row in csv.DictReader(stream)}

    # On Windows the runner can exit after verifying the PDFs, before its final
    # CSV flush. The batch-local ledger already contains each completed result.
    for ledger in sorted((batch / "_run").glob("*/items.jsonl")):
        with ledger.open(encoding="utf-8-sig") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue  # An interrupted append may leave an incomplete line.
                doi = (item.get("doi") or "").lower()
                pdf = item.get("path")
                if not doi or doi in rows or item.get("status") != "ok" or not pdf:
                    continue
                if any(stage.get("stage") == "entitled_access" and stage.get("status") == "ok"
                       and stage.get("path") == pdf and stage.get("trace", {}).get("identity") == "verified"
                       for stage in item.get("stages", [])):
                    rows[doi] = {"status": "成功", "source": "机构下载", "pdf": pdf,
                                 "title": item.get("title") or "", "reason": ""}
    return rows


def _archive_batch(db, config, papers, batch, started, returncode):
    rows = _batch_rows(batch)
    failed = 0
    for doi, paper in papers.items():
        try:
            row = rows.get(doi)
            if not row:
                raise ValueError("PaperSearch produced no article index entry")
            if row["status"] != "成功" or row["source"] != "机构下载" or not row["pdf"]:
                raise ValueError(row["reason"] or "No institutional PDF")
            source = (batch / row["pdf"]).resolve()
            if not source.is_relative_to(batch) or source.suffix.lower() != ".pdf":
                raise ValueError("Invalid PDF path in article index")
            if not paper.title:
                paper.title = row["title"] or doi
                db.insert_paper(paper)
            target = _archive(db, config, paper, source, started)
            click.echo(f"{doi}  {target}")
        except (OSError, ValueError) as exc:
            failed += 1
            _record_failure(db, doi, str(exc), started)
    if failed:
        raise click.ClickException(f"PaperSearch failed for {failed}/{len(papers)} (exit {returncode}). Batch records: {batch}")
    if returncode:
        click.echo(f"All {len(papers)} PDFs accounted for despite PaperSearch exit {returncode}.", err=True)
