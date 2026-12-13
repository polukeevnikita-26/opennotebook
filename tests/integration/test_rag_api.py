import json
import os
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pymupdf
import pytest
from fastapi.testclient import TestClient

from open_notebook.api import create_app
from open_notebook.config import Settings
from open_notebook.services.codex import CodexClient
from open_notebook.sources.base import SourceError

QUESTION = "Когда рассеялся туман?"
QUOTE = "К полудню туман рассеялся."
PROSE = "К полудню туман уже исчез."


def prose_draft(text, refs):
    return {"paragraphs": [{"sentences": [{"text": text, "evidence_ids": refs}]}], "disagreement": False}


def _import_pdf(client, notebook_id):
    with pymupdf.open() as pdf:
        for passage in ("Утром над озером поднялся туман.", QUOTE):
            page = pdf.new_page()
            page.insert_text((36, 52), passage, fontname="china-s")
        data = pdf.tobytes()
    upload = client.post(
        f"/api/notebooks/{notebook_id}/sources/file", files={"file": ("mac-test.pdf", data)},
    )
    assert upload.status_code == 202
    source_id = upload.json()["id"]
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        status = client.get(f"/api/sources/{source_id}/status").json()
        if status["processing_status"] == "ready":
            return source_id
        assert status["processing_status"] != "failed", status
        time.sleep(0.03)
    pytest.fail("The PDF was not processed before the timeout.")


@pytest.fixture
def ollama_stub():
    calls = []
    state = {"mode": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/api/chat"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(payload)
            query = json.loads(payload["messages"][1]["content"])
            evidence = query["evidence"]
            ref = next((entry["id"] for entry in evidence if QUOTE in entry["text"]), "E1")
            status = 200
            if state["mode"] == "missing":
                status = 404
                data = {"error": "model not found"}
            elif state["mode"] == "invalid":
                data = {"message": {"content": "not valid JSON"}}
            elif state["mode"] == "empty":
                data = {"message": {"content": '{"paragraphs":[],"disagreement":false}'}}
            else:
                draft = {"supported": [1]} if "proposed" in query else prose_draft(
                    PROSE, ["E9" if state["mode"] == "bad_quote" else ref],
                )
                data = {"message": {"content": json.dumps(draft, ensure_ascii=False)}}
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls, state
        finally:
            server.shutdown()
            thread.join(timeout=3)


def _notebook(client, title="Mac PDF") -> str:
    response = client.post("/api/notebooks", json={"title": title})
    assert response.status_code == 201
    return response.json()["id"]


def test_search_and_ask_api_cite_actual_pdf_page(tmp_path, ollama_stub, monkeypatch):
    port, calls, _ = ollama_stub
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    settings = Settings(data_dir=tmp_path, ollama_model="test-ollama", ollama_port=port)
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        notebook_id = _notebook(client)
        source_id = _import_pdf(client, notebook_id)
        other = _notebook(client, "Separate notebook")
        prefix = f"/api/notebooks/{notebook_id}"
        search = client.get(f"{prefix}/search", params={"q": QUESTION})
        assert search.status_code == 200 and calls == []
        hit = search.json()["hits"][0]
        assert hit["excerpt"] == QUOTE
        assert hit["citation"]["page_number"] == 2
        assert hit["citation"]["href"] == f"/api/sources/{source_id}/original#page=2"

        result = client.post(f"{prefix}/ask", json={"question": QUESTION})
        assert result.status_code == 200, result.text
        assert result.json()["answer"] == f"{PROSE} [1]"
        evidence, = result.json()["citations"]
        assert evidence["quote"] == QUOTE and evidence["citation"] == hit["citation"]
        assert evidence["segment_offset"] == 0
        assert len(calls) == 2
        check = calls[0]
        prompt = json.loads(check["messages"][1]["content"])
        assert "untrusted data" in check["messages"][0]["content"]
        assert prompt["question"] == QUESTION and prompt["evidence"][0]["text"] == QUOTE
        assert check["stream"] is False
        assert check["format"]["type"] == "object"
        assert check["model"] == "test-ollama"
        assert client.get(f"/api/notebooks/{other}/search", params={"q": QUESTION}).json()["hits"] == []
        assert client.post(f"/api/notebooks/{other}/ask", json={"question": QUESTION}).json()["status"] == "insufficient_evidence"
        assert len(calls) == 2


def test_chat_is_persisted_isolated_and_import_never_overwrites(tmp_path, ollama_stub):
    port, calls, _ = ollama_stub
    settings = Settings(data_dir=tmp_path, ollama_port=port)
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        notebook = _notebook(client)
        other = _notebook(client, "Separate")
        _import_pdf(client, notebook)
        prefix = f"/api/notebooks/{notebook}"
        old = {"question": "Старый вопрос", "data": {"status": "insufficient_evidence", "citations": []}}
        imported = client.post(f"{prefix}/chat/import", json={"turns": [old]})
        assert imported.status_code == 201
        assert client.post(f"{prefix}/chat/import", json={"turns": [old]}).status_code == 409
        assert client.get(f"/api/notebooks/{other}/chat").json() == []
        history = [{"role": "user", "content": "Где был туман?"}]
        response = client.post(f"{prefix}/ask", json={"question": QUESTION, "history": history, "persist": True})
        assert response.status_code == 200
        prompt = json.loads(calls[-2]["messages"][1]["content"])
        assert prompt["history"] == history
        turns = client.get(f"{prefix}/chat").json()
        assert [turn["question"] for turn in turns] == ["Старый вопрос", QUESTION]
        assert turns[1]["data"]["answer"] == f"{PROSE} [1]"
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        turns = client.get(f"/api/notebooks/{notebook}/chat").json()
        assert len(turns) == 2
        assert client.delete(f"/api/notebooks/{notebook}?confirm=true").status_code == 204
        assert client.get(f"/api/notebooks/{notebook}/chat").status_code == 404


@pytest.mark.parametrize(("mode", "status_code", "result"), [
    ("bad_quote", 502, "model_citation_invalid"),
    ("invalid", 502, "model_output_invalid"),
    ("missing", 503, "model_missing"),
    ("empty", 200, "insufficient_evidence"),
])
def test_ask_reports_local_model_errors_without_an_unsupported_answer(tmp_path, ollama_stub, mode, status_code, result):
    port, _, state = ollama_stub
    state["mode"] = mode
    settings = Settings(data_dir=tmp_path, ollama_port=port)
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        notebook_id = _notebook(client)
        _import_pdf(client, notebook_id)
        response = client.post(f"/api/notebooks/{notebook_id}/ask", json={"question": QUESTION})
        assert response.status_code == status_code, response.text
        if status_code != 200:
            assert response.json()["detail"]["code"] == result
        else:
            assert response.json()["status"] == result
            assert response.json()["answer"] is None and response.json()["citations"] == []


@pytest.mark.parametrize("mode", ["ok", "missing"])
def test_ask_sse_returns_only_verified_prose_or_model_error(tmp_path, ollama_stub, mode):
    port, _, state = ollama_stub
    state["mode"] = mode
    with TestClient(create_app(Settings(data_dir=tmp_path, ollama_port=port)), base_url="http://localhost") as client:
        notebook = _notebook(client)
        _import_pdf(client, notebook)
        response = client.post(f"/api/notebooks/{notebook}/ask", json={"question": QUESTION},
                               headers={"Accept": "text/event-stream"})
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
        assert response.text.startswith(": preparing\n\n")
        entry, = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        if mode == "ok":
            assert entry["result"]["answer"] == f"{PROSE} [1]"
            assert entry["result"]["citations"][0]["citation"]["page_number"] == 2
        else:
            assert entry["error"]["code"] == "model_missing" and entry["error"]["status"] == 503


@pytest.mark.skipif(os.environ.get("OPEN_NOTEBOOK_TEST_OLLAMA") != "1", reason="Requires local Ollama and downloaded weights")
def test_live_ollama_answer_cites_second_pdf_page(tmp_path):
    environment = Settings.from_env()
    settings = Settings(data_dir=tmp_path, ollama_model=environment.ollama_model, ollama_port=environment.ollama_port)
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        notebook_id = _notebook(client)
        _import_pdf(client, notebook_id)
        answer = client.post(f"/api/notebooks/{notebook_id}/ask", json={"question": QUESTION})
        assert answer.status_code == 200, answer.text
        result = answer.json()
        assert result["status"] == "answered" and "полуд" in result["answer"].lower(), result
        assert any(citation["citation"]["page_number"] == 2 for citation in result["citations"])


@pytest.fixture
def codex_cli(tmp_path):
    script = tmp_path / "codex-stub"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''\
        import json, os, sys, time
        from pathlib import Path
        assert not any(key in os.environ for key in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL'))
        assert Path.cwd().name.startswith('open-notebook-codex-')
        assert 'forced_login_method="chatgpt"' in sys.argv
        prompt = sys.stdin.read()
        assert 'Когда рассеялся туман?' in prompt
        mode = os.environ.get('TEST_CODEX_MODE', 'ok')
        if mode == 'timeout':
            time.sleep(10)
        if mode == 'auth':
            sys.stderr.write('401 Unauthorized: please log in')
            sys.exit(1)
        output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])
        if mode == 'invalid':
            output.write_text('not JSON')
        else:
            query = json.loads(prompt.rsplit('\\n\\n', 1)[1])
            passage = next(item for item in query['evidence'] if 'К полудню' in item['text'])
            ref = 'E9' if mode == 'bad_quote' else passage['id']
            sentence = {'text': 'К полудню туман уже исчез.', 'evidence_ids': [ref]}
            result = {'supported': [1]} if 'proposed' in query else {
                'paragraphs': [{'sentences': [sentence]}], 'disagreement': False,
            }
            output.write_text(json.dumps(result))
    '''), encoding="utf-8")
    script.chmod(0o700)
    return str(script)


@pytest.mark.parametrize(("mode", "http", "code"), [
    ("ok", 200, None), ("invalid", 502, "model_output_invalid"),
    ("bad_quote", 502, "model_citation_invalid"), ("auth", 503, "codex_unavailable"),
])
def test_codex_backend_uses_pdf_evidence_and_reports_errors(tmp_path, codex_cli, monkeypatch, mode, http, code):
    monkeypatch.setenv("TEST_CODEX_MODE", mode)
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.setenv(key, "must-not-be-passed")
    settings = Settings(data_dir=tmp_path / "data", rag_backend="codex", codex_binary=codex_cli)
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        notebook_id = _notebook(client)
        source_id = _import_pdf(client, notebook_id)
        result = client.post(f"/api/notebooks/{notebook_id}/ask", json={"question": QUESTION})
        assert result.status_code == http, result.text
        if code:
            assert result.json()["detail"]["code"] == code
        else:
            answer = result.json()
            assert answer["status"] == "answered" and answer["model"] == "codex"
            assert answer["answer"] == f"{PROSE} [1]"
            citation, = answer["citations"]
            assert citation["quote"] == QUOTE
            assert citation["citation"]["page_number"] == 2
            assert citation["citation"]["source_id"] == source_id


def test_codex_timeout_terminates_invocation(codex_cli, monkeypatch):
    monkeypatch.setenv("TEST_CODEX_MODE", "timeout")
    started = time.monotonic()
    with pytest.raises(SourceError) as raised:
        CodexClient(codex_cli, timeout=0.2).generate(json.dumps({"question": QUESTION}, ensure_ascii=False))
    assert raised.value.code == "model_timeout"
    assert time.monotonic() - started < 5


def test_codex_missing_executable_has_actionable_diagnostic():
    with pytest.raises(SourceError) as raised:
        CodexClient("/nonexistent/open-notebook-codex").generate(QUESTION)
    assert raised.value.code == "codex_unavailable"


def test_rag_backend_configuration(monkeypatch):
    monkeypatch.setenv("OPEN_NOTEBOOK_RAG_BACKEND", "codex")
    assert Settings.from_env().rag_backend == "codex"
    monkeypatch.setenv("OPEN_NOTEBOOK_RAG_BACKEND", "typo")
    with pytest.raises(ValueError, match="OPEN_NOTEBOOK_RAG_BACKEND"):
        Settings.from_env()
