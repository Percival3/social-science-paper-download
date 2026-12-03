"""Exercise the third route against the same archive used by existing downloads."""
import csv
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from click.testing import CliRunner

from paper_harvester.cli import cli
from paper_harvester.config import Config
from paper_harvester.database import Database, Download, Journal, Paper
from paper_harvester.paths import build_pdf_path, suffixed_pdf_path
from paper_harvester.papersearch import _archive_batch
from paper_harvester.pdf_utils import calculate_sha256
from paper_harvester.reports import retry_failed_downloads


class SubscriptionArchiveTest(unittest.TestCase):
    def test_runner_exit_after_verified_pdf_before_csv(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Config(data_dir=Path(temp))
            db = Database(config.db_path)
            paper = Paper("10.1234/ledger", "Verified paper")
            db.insert_paper(paper)
            batch = config.manifests_dir / "papersearch" / "batch"
            run = batch / "_run" / "run"
            run.mkdir(parents=True)
            pdf = batch / "one.pdf"
            pdf.write_bytes(b"%PDF" + b"0" * 1100)
            item = {"doi": paper.doi, "path": str(pdf), "status": "ok", "stages": [
                {"stage": "entitled_access", "status": "ok", "path": str(pdf), "trace": {"identity": "verified"}}
            ]}
            (run / "items.jsonl").write_text(json.dumps(item) + '\n{"doi":', encoding="utf-8")
            _archive_batch(db, config, {paper.doi: paper}, batch, datetime.now(), 3221226505)
            record = db.get_download_by_doi(paper.doi)
            self.assertEqual(record.status, "success")
            self.assertEqual(calculate_sha256(config.data_dir / record.file_path), record.sha256)

    def test_mixed_batch_and_cross_route_deduplication(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Config(data_dir=Path(temp) / "data")
            db = Database(config.db_path)
            journal = Journal("test", "Test Journal", source_id=17)
            db.insert_journal(journal)
            dois = [f"10.1234/{i}" for i in range(4)]
            for doi in dois:
                paper = Paper(doi, "Shared title: Subtitle", "test", 2024, volume="7", issue="1")
                db.insert_paper(paper)
            base = build_pdf_path(db, config.pdf_dir, paper)
            base.parent.mkdir(parents=True)
            base.write_bytes(b"%PDF original" + b"0" * 1100)
            original = base.read_bytes()
            db.insert_download(Download(doi=dois[0], file_path=str(base.relative_to(config.data_dir)),
                                        sha256=calculate_sha256(base), status="success", mirror="old-mirror",
                                        completed_at=datetime.now()))
            pdf = b"%PDF subscription" + b"1" * 1100

            def run_upstream(command, *, env):
                self.assertEqual(env["PAPER_SEARCH_RUNLOG"], "1")
                request = json.loads(Path(command[-1][1:]).read_text(encoding="utf-8"))
                self.assertEqual([command[-3], command[-2]], ["download_batch", "--json-args"])
                self.assertEqual(request["mode"], "entitled_only")
                self.assertFalse(request["useSciHub"])
                self.assertEqual(request["school"], "Test University")
                self.assertEqual([item["doi"] for item in request["items"]], dois[1:])
                batch = Path(request["savePath"]) / request["folderName"]
                (batch / "download.pdf").write_bytes(pdf)
                (batch / "_run").mkdir()
                with (batch / "_run/article_index.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["doi", "status", "source", "pdf", "reason", "title"])
                    writer.writerow([dois[1], "成功", "机构下载", "download.pdf", "", "Shared title"])
                    writer.writerow([dois[2], "失败", "", "", "无权限", "Other"])
                    writer.writerow([dois[3], "成功", "开放下载", "../other.pdf", "", "Other"])
                return CompletedProcess(command, 0)

            doi_file = Path(temp) / "dois.txt"
            doi_file.write_text("\n".join(dois + [dois[1].upper()]), encoding="utf-8-sig")
            with patch("paper_harvester.cli.load_config", return_value=config), \
                 patch("paper_harvester.papersearch._batch_command", return_value=["paper-search"]), \
                 patch("paper_harvester.papersearch.subprocess.run", side_effect=run_upstream) as upstream:
                runner = CliRunner()
                result = runner.invoke(cli, ["download-papersearch", "--file", str(doi_file),
                                             "--school", "Test University"])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("2/3", result.output)
                target = suffixed_pdf_path(base, 2)
                self.assertEqual(base.read_bytes(), original)
                self.assertEqual(target.read_bytes(), pdf)
                self.assertEqual(db.get_download_by_doi(dois[0]).mirror, "old-mirror")
                record = db.get_download_by_doi(dois[1])
                self.assertEqual(record.mirror, "papersearch-school")
                self.assertEqual(record.sha256, calculate_sha256(target))
                self.assertEqual(config.data_dir / record.file_path, target)
                self.assertEqual(db.get_download_by_doi(dois[2]).status, "failed")
                self.assertEqual(db.get_download_by_doi(dois[3]).status, "failed")
                self.assertEqual(list(config.manifests_dir.rglob("*.pdf")), [])
                for existing in dois[:2]:
                    result = runner.invoke(cli, ["download-papersearch", "--doi", existing])
                    self.assertEqual(result.exit_code, 0, result.output)
                upstream.assert_called_once()
                # The original retry queue keeps its own failures, even when
                # subscription failures are newer and a limit is requested.
                old_failure = "10.1234/legacy"
                db.insert_download(Download(doi=old_failure, status="failed", started_at=datetime(2020, 1, 1)))
                with patch("paper_harvester.reports.download_papers",
                           return_value={"success": 0, "failed": 1, "skipped": 0}) as old_route:
                    retry_failed_downloads(db, None, config.pdf_dir, limit=1)
                    self.assertEqual(old_route.call_args.args[2], [old_failure])


if __name__ == "__main__":
    unittest.main()
