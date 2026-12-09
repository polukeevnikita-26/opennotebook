import os
import time

import pytest
from fastapi.testclient import TestClient

from open_notebook.api import create_app
from open_notebook.config import Settings

pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(os.environ.get("OPEN_NOTEBOOK_NETWORK_TESTS") != "1", reason="Public Internet test opt-in"),
]


@pytest.mark.parametrize(("kind", "url"), [
    ("web", os.environ.get("OPEN_NOTEBOOK_TEST_WEB_URL", "https://example.com/")),
    ("youtube", os.environ.get("OPEN_NOTEBOOK_TEST_YOUTUBE_URL", "https://youtu.be/aJCten0pe9A?is=3Zdm0wTwMSqaojZH")),
])
def test_public_source_import(tmp_path, kind, url):
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://localhost") as client:
        notebook = client.post("/api/notebooks", json={"title": "Public live test"}).json()
        response = client.post(f"/api/notebooks/{notebook['id']}/sources/url", json={"url": url})
        assert response.status_code == 202, response.text
        source = response.json()
        assert source["source_type"] == kind
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            status = client.get(f"/api/sources/{source['id']}/status").json()
            if status["processing_status"] in {"ready", "failed"}:
                break
            time.sleep(0.1)
        assert status["processing_status"] == "ready", status["error_details"]
        segments = client.get(f"/api/sources/{source['id']}/segments").json()
        assert segments and segments[0]["text"].strip()
        if kind == "youtube":
            assert all(0 <= segment["timestamp_start"] <= segment["timestamp_end"] for segment in segments)
