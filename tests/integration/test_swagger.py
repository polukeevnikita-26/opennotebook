import os
import socket
import threading
import time

import pytest
import uvicorn

from open_notebook.api import create_app
from open_notebook.config import Settings

CHROMIUM = os.environ.get("OPEN_NOTEBOOK_CHROMIUM_BIN")


@pytest.mark.skipif(not CHROMIUM, reason="Set OPEN_NOTEBOOK_CHROMIUM_BIN to exercise Swagger in Chromium")
def test_swagger_renders_openapi_and_creates_notebook(tmp_path):
    from playwright.sync_api import expect, sync_playwright

    app = create_app(Settings(data_dir=tmp_path))
    operation_id = app.openapi()["paths"]["/api/notebooks"]["post"]["operationId"]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started

            with sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path=CHROMIUM, chromium_sandbox=True)
                try:
                    page = browser.new_page()
                    requests = []
                    page.on("request", lambda request: requests.append(request.url))
                    page.goto(f"{url}/docs")
                    operation = page.locator(f"#operations-Notebooks-{operation_id}")
                    render_error = page.get_by_text("Unable to render this definition")
                    expect(operation.or_(render_error)).to_be_visible(timeout=5000)
                    assert not render_error.is_visible(), page.locator("body").inner_text()
                    operation.locator(".opblock-summary-control").click()
                    operation.get_by_role("button", name="Try it out").click()
                    operation.locator("textarea").fill('{"title":"Tested via Swagger"}')
                    with page.expect_response(
                        lambda response: response.url == f"{url}/api/notebooks" and response.request.method == "POST"
                    ) as response:
                        operation.get_by_role("button", name="Execute").click()
                    assert response.value.status == 201
                    assert response.value.json()["title"] == "Tested via Swagger"
                    assert all(request.startswith(url) for request in requests)
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=8)
        assert not thread.is_alive()
