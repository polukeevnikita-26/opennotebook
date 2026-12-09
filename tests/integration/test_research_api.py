import io
import json
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from open_notebook.api import create_app
from open_notebook.config import Settings
from open_notebook.models.research import ProcessingStatus
from open_notebook.sources.base import SourceError
from open_notebook.sources.network import WebResponse
from open_notebook.sources.registry import build_registry
from open_notebook.sources.text import TextExtractor
from open_notebook.sources.web import WebExtractor
from open_notebook.storage.database import Database, SourceRow


def _client(settings, registry=None):
    return TestClient(create_app(settings, registry), base_url="http://localhost")


def _notebook(client, title="Field work"):
    response = client.post("/api/notebooks", json={"title": title, "metadata": {"project": "coast"}})
    assert response.status_code == 201, response.text
    return response.json()


def _upload(client, notebook_id, filename, content):
    return client.post(f"/api/notebooks/{notebook_id}/sources/file", files={"file": (filename, content)})


def _status(client, source_id, status):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        response = client.get(f"/api/sources/{source_id}/status")
        assert response.status_code == 200
        data = response.json()
        if data["processing_status"] == status:
            return data
        if status == "ready" and data["processing_status"] == "failed":
            pytest.fail(str(data))
        time.sleep(0.03)
    pytest.fail(f"Expected {status}, got {data}")


def test_web_interface_and_local_assets_are_served(tmp_path):
    with _client(Settings(data_dir=tmp_path)) as client:
        response = client.get("/")
        assert response.status_code == 200 and 'lang="ru"' in response.text
        assert client.get("/assets/app.js").status_code == 200
        assert client.get("/assets/app.css").status_code == 200
        assert client.get("/docs").status_code == 200


def test_api_creates_notebook_imports_multiple_sources_and_deduplicates(tmp_path):
    with _client(Settings(data_dir=tmp_path)) as client:
        assert client.get("/api/health").json() == {"status": "ok", "worker_running": True}
        assert client.get("/docs-assets/swagger-ui-bundle.js").status_code == 200
        schema = client.get("/openapi.json").json()["paths"]
        assert "/api/notebooks/{id}/sources/file" in schema and "/api/sources/{id}/segments" in schema
        notebook = _notebook(client)
        note_id = notebook["id"]
        assert client.patch(f"/api/notebooks/{note_id}", json={"title": "Измерения"}).json()["title"] == "Измерения"
        assert client.get("/api/notebooks").json()[0]["metadata"] == {"project": "coast"}

        document = "# Полевые заметки\n\nДва наблюдения.\n".encode()
        response = _upload(client, note_id, "observation.md", document)
        assert response.status_code == 202
        first = response.json()
        source_id = first["id"]
        dupe = _upload(client, note_id, "new-name.md", document)
        assert dupe.status_code == 200 and dupe.json()["id"] == source_id
        response = _upload(client, note_id, "counts.csv", b"Species,Count\nHeron,2\n")
        assert response.status_code == 202
        csv_id = response.json()["id"]
        _status(client, source_id, "ready")
        _status(client, csv_id, "ready")

        summary = client.get(f"/api/sources/{source_id}").json()
        assert summary["original_file_path"].startswith("originals/")
        assert (tmp_path / summary["original_file_path"]).read_bytes() == document
        assert client.get(f"/api/sources/{source_id}/original").content == document
        assert client.get(f"/api/sources/{source_id}/segments").json()[0]["section_title"] == "Полевые заметки"
        assert client.get(f"/api/sources/{csv_id}/segments", params={"limit": 1, "offset": 1}).json()[0]["cell_range"] == "A2:B2"
        csv_data = client.get(f"/api/sources/{csv_id}/content").json()
        assert csv_data["normalized_content"]["tables"][0]["rows"][0]["cells"][1]["value"] == 2

        values = client.get(f"/api/notebooks/{note_id}/sources", params={"q": "ЗАМЕТКИ"}).json()
        assert [value["id"] for value in values] == [source_id]
        other = _notebook(client, "Second")
        duplicate_blob = _upload(client, other["id"], "same.md", document).json()
        assert duplicate_blob["id"] != source_id and duplicate_blob["original_file_path"] == summary["original_file_path"]
        assert client.delete(f"/api/sources/{source_id}").status_code == 204
        assert client.get(f"/api/sources/{duplicate_blob['id']}/original").content == document
        assert client.delete(f"/api/notebooks/{note_id}").status_code == 409
        assert client.delete(f"/api/notebooks/{note_id}", params={"confirm": "true"}).status_code == 204
        assert client.get(f"/api/sources/{csv_id}").status_code == 404


def test_api_checks_filename_document_type_size_and_local_access(tmp_path):
    with _client(Settings(data_dir=tmp_path, max_upload_bytes=100)) as client:
        notebook_id = _notebook(client)["id"]
        assert client.get("/api/health", headers={"Host": "not-local.example"}).status_code == 400
        assert client.post("/api/notebooks", json={"title": "Bad"}, headers={"Origin": "https://elsewhere.test"}).status_code == 403
        assert _upload(client, notebook_id, "bad.pdf", b"not a PDF").status_code == 415
        assert _upload(client, notebook_id, "bad.docx", b"not a document").status_code == 415
        assert _upload(client, notebook_id, "bad.exe", b"binary").status_code == 415
        assert _upload(client, notebook_id, "../unsafe.txt", b"not a path").status_code == 422
        assert _upload(client, notebook_id, "too-big.txt", b"x" * 101).status_code == 413
        bound = "notebook-test-boundary"
        chunks = iter([
            f'--{bound}\r\nContent-Disposition: form-data; name="file"; filename="many.txt"\r\n\r\n'.encode(),
            b"x" * 80_000, f"\r\n--{bound}--\r\n".encode(),
        ])
        streamed = client.post(
            f"/api/notebooks/{notebook_id}/sources/file", content=chunks,
            headers={"Content-Type": f"multipart/form-data; boundary={bound}"},
        )
        assert streamed.status_code == 413, streamed.text
        failure = client.post(f"/api/notebooks/{notebook_id}/sources/url", json={"url": "http://127.0.0.1/"})
        assert failure.status_code == 422 and failure.json()["detail"]["code"] == "unsafe_url"
        assert client.get(f"/api/notebooks/{notebook_id}/sources").json() == []
        assert not list((tmp_path / "temp").iterdir())


def test_failed_processing_keeps_original_and_supports_retry(tmp_path):
    with _client(Settings(data_dir=tmp_path)) as client:
        notebook_id = _notebook(client)["id"]
        broken_pdf = b"%PDF-1.6\nMalformed file with a valid header."
        response = _upload(client, notebook_id, "broken.pdf", broken_pdf)
        assert response.status_code == 202
        source_id = response.json()["id"]
        failed = _status(client, source_id, "failed")
        assert failed["error_details"]["code"] == "processing_error"
        assert client.get(f"/api/sources/{source_id}/original").content == broken_pdf
        assert client.post(f"/api/sources/{source_id}/reprocess").status_code == 202
        assert _status(client, source_id, "failed")["attempts"] == 2
        assert not list((tmp_path / "temp").iterdir())


def test_api_remains_responsive_and_has_one_worker_while_processing(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class SlowText(TextExtractor):
        def extract(self, source):
            entered.set()
            assert release.wait(5)
            return super().extract(source)

    registry = build_registry()
    registry.register(SlowText("txt", (".txt",)))
    with _client(Settings(data_dir=tmp_path), registry) as client:
        note_id = _notebook(client)["id"]
        try:
            first = _upload(client, note_id, "first.txt", b"First observation.")
            assert first.status_code == 202 and entered.wait(3)
            second = _upload(client, note_id, "second.txt", b"A different observation.")
            assert second.status_code == 202
            assert client.get("/api/health").status_code == 200
            assert client.get(f"/api/sources/{first.json()['id']}/status").json()["processing_status"] == "processing"
            assert client.get(f"/api/sources/{second.json()['id']}/status").json()["processing_status"] == "queued"
            assert client.delete(f"/api/sources/{first.json()['id']}").status_code == 204
        finally:
            release.set()
        _status(client, second.json()["id"], "ready")
        assert client.get(f"/api/sources/{first.json()['id']}").status_code == 404


def test_restart_recovers_inflight_job_and_saved_content(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with _client(settings) as first:
        note_id = _notebook(first)["id"]
        source_id = _upload(first, note_id, "log.txt", b"Stable findings").json()["id"]
        assert _status(first, source_id, "ready")["attempts"] == 1
        segment_id = first.get(f"/api/sources/{source_id}/segments").json()[0]["id"]
    database = Database(tmp_path / "notebooks.sqlite3")
    with database.write() as session:
        session.get(SourceRow, source_id).processing_status = ProcessingStatus.PROCESSING
    database.engine.dispose()
    with _client(settings) as second:
        assert second.get(f"/api/notebooks/{note_id}").status_code == 200
        assert _status(second, source_id, "ready")["attempts"] == 2
        assert second.get(f"/api/sources/{source_id}/segments").json()[0]["id"] == segment_id
        assert second.get(f"/api/sources/{source_id}/content").json()["normalized_content"]["text"] == "Stable findings"


def test_api_web_refresh_keeps_last_success_on_error(tmp_path):
    class PublicFixture:
        mode = "Initial"

        def fetch(self, url):
            if self.mode == "Fail":
                raise SourceError("network_error", "Temporary failure.")
            html = f"<html><head><title>{self.mode} report</title></head><body><article><h1>{self.mode} report</h1><p>" \
                   f"{self.mode} material recorded during the wetland study with sufficiently detailed observations.</p></article></body></html>"
            return WebResponse(url, 200, {"content-type": "text/html"}, html.encode())

    registry = build_registry()
    fixture = PublicFixture()
    registry.register(WebExtractor(fetcher=fixture))
    with _client(Settings(data_dir=tmp_path), registry) as client:
        note_id = _notebook(client)["id"]
        url = f"/api/notebooks/{note_id}/sources/url"
        response = client.post(url, json={"url": "https://example.org/article#first"})
        assert response.status_code == 202
        source_id = response.json()["id"]
        assert _status(client, source_id, "ready")["attempts"] == 1
        assert client.post(url, json={"url": "https://EXAMPLE.org/article"}).status_code == 200
        fixture.mode = "Updated"
        assert client.post(f"/api/sources/{source_id}/refresh").status_code == 202
        assert _status(client, source_id, "ready")["attempts"] == 2
        fixture.mode = "Fail"
        assert client.post(f"/api/sources/{source_id}/refresh").status_code == 202
        assert _status(client, source_id, "failed")["error_details"]["code"] == "network_error"
        assert "Updated material" in client.get(f"/api/sources/{source_id}/content").json()["normalized_content"]["text"]


def test_api_backup_is_portable_to_a_fresh_data_directory(tmp_path):
    with _client(Settings(data_dir=tmp_path / "first")) as first:
        notebook = _notebook(first)
        note_id = notebook["id"]
        original = b"# Citations\n\nWith clear evidence."
        source = _upload(first, note_id, "findings.md", original).json()
        _status(first, source["id"], "ready")
        response = first.get(f"/api/notebooks/{note_id}/export")
        assert response.status_code == 200
        bundle = response.content
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            assert json.loads(archive.read("manifest.json"))["format"] == "open-notebook/1"
            assert archive.read(source["original_file_path"]) == original
        assert not list((tmp_path / "first" / "temp").iterdir())

    with _client(Settings(data_dir=tmp_path / "second")) as second:
        response = second.post("/api/notebooks/import", files={"file": ("notebook.zip", bundle)})
        assert response.status_code == 201, response.text
        restored = response.json()
        assert restored["id"] != note_id and restored["metadata"] == notebook["metadata"]
        summary, = second.get(f"/api/notebooks/{restored['id']}/sources").json()
        assert summary["id"] != source["id"] and summary["content_hash"] == source["content_hash"]
        assert second.get(f"/api/sources/{summary['id']}/original").content == original
        segment, = second.get(f"/api/sources/{summary['id']}/segments").json()
        assert segment["source_id"] == summary["id"] and segment["section_title"] == "Citations"

        corrupt = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(bundle)) as existing, zipfile.ZipFile(corrupt, "w") as archive:
            for name in existing.namelist():
                archive.writestr(name, b"tampered" if name == source["original_file_path"] else existing.read(name))
        bad = second.post("/api/notebooks/import", files={"file": ("bad.zip", corrupt.getvalue())})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_backup"
        assert len(second.get("/api/notebooks").json()) == 1


def test_csv_multiline_import_and_ambiguous_delimiter_diagnostic(tmp_path):
    with _client(Settings(data_dir=tmp_path)) as client:
        notebook_id = _notebook(client)["id"]
        text = 'code;qty;price;day;note\r\n001;12;10,250;2026-10-25;"Line 1\r\nLine 2"\r\n'
        upload = _upload(client, notebook_id, "multiline.csv", text.encode("utf-8-sig"))
        assert upload.status_code == 202
        source_id = upload.json()["id"]
        _status(client, source_id, "ready")
        summary = client.get(f"/api/sources/{source_id}").json()
        assert summary["metadata"]["delimiter"] == ";"
        content = client.get(f"/api/sources/{source_id}/content").json()
        table, = content["normalized_content"]["tables"]
        assert table["headers"] == ["code", "qty", "price", "day", "note"]
        row, = table["rows"]
        assert [cell["value"] for cell in row["cells"]] == ["001", 12, "10.250", "2026-10-25", "Line 1\r\nLine 2"]
        assert row["cell_range"] == "A2:E2"
        assert (row["line_start"], row["line_end"]) == (2, 3)

        upload = _upload(client, notebook_id, "ambiguous.csv", b"a;b,c\n1;2,3\n")
        assert upload.status_code == 202
        failed = _status(client, upload.json()["id"], "failed")
        assert failed["error_details"]["code"] == "csv_dialect_undetermined"
