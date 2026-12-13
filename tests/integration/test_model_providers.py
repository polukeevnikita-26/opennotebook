import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from open_notebook.api import create_app
from open_notebook.config import Settings
from open_notebook.services.providers import ConnectionInput, HTTPModel, ModelConnections
from open_notebook.sources.base import SourceError
from tests.integration.test_rag_api import PROSE, QUESTION, QUOTE, _import_pdf, _notebook, prose_draft


@pytest.fixture
def provider_server():
    state = {"status": 200, "bad_quote": False, "calls": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state['calls'].append((self.path, dict(self.headers), payload))
            query = json.loads(payload.get('input') or (
                payload['contents'][0]['parts'][0]['text'] if 'contents' in payload else payload['messages'][-1]['content']
            ))
            if 'proposed' in query:
                draft = json.dumps({"supported": [1]})
            elif any('маяк' in evidence['text'] for evidence in query['evidence']):
                draft = json.dumps({"claims": [{"text": "Маяк.", "evidence_id": "E1", "quote": "В заметке записано слово: маяк."}]})
            else:
                draft = json.dumps(prose_draft(PROSE, ["E9" if state['bad_quote'] else "E1"]))
            if self.path.endswith('/chat/completions'):
                result = {"choices": [{"message": {"content": draft}}]}
            elif self.path.endswith('/responses'):
                result = {"output": [{"type": "message", "content": [{"type": "output_text", "text": draft}]}]}
            elif self.path.endswith('/messages'):
                result = {"content": [{"type": "text", "text": draft}]}
            else:
                result = {"candidates": [{"content": {"parts": [{"text": draft}]}}]}
            if state['status'] != 200:
                result = {"error": "echoed-secret-key " + QUOTE}
            body = json.dumps(result).encode()
            self.send_response(state['status'])
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', state
        finally:
            server.shutdown()
            thread.join(3)


def profile(endpoint, protocol='openai-chat'):
    return {'name': 'Test provider', 'provider_id': 'deepseek', 'protocol': protocol,
            'base_url': endpoint, 'model': 'test-model', 'api_key': 'test-secret-key', 'json_mode': True}


@pytest.mark.parametrize(('protocol', 'suffix', 'header'), [
    ('openai-chat', '/chat/completions', 'Authorization'),
    ('openai-responses', '/responses', 'Authorization'),
    ('anthropic', '/messages', 'x-api-key'),
    ('gemini', '/models/test-model:generateContent', 'x-goog-api-key'),
])
def test_provider_protocols_use_real_http_and_verified_pdf_citations(tmp_path, provider_server, protocol, suffix, header):
    endpoint, state = provider_server
    with TestClient(create_app(Settings(data_dir=tmp_path, rag_backend='codex')), base_url='http://localhost') as client:
        saved = client.post('/api/model-connections', json=profile(endpoint, protocol))
        assert saved.status_code == 201, saved.text
        ident = saved.json()['id']
        assert client.get('/api/model-connections').json()['active_connection_id'] == 'chatgpt'
        assert client.post(f'/api/model-connections/{ident}/activate').status_code == 200
        notebook = _notebook(client)
        _import_pdf(client, notebook)
        answer = client.post(f'/api/notebooks/{notebook}/ask', json={'question': QUESTION})
        assert answer.status_code == 200, answer.text
        assert answer.json()['answer'] == f'{PROSE} [1]'
        assert answer.json()['model'] == 'deepseek/test-model'
        evidence, = answer.json()['citations']
        assert evidence['quote'] == QUOTE and evidence['citation']['page_number'] == 2
        path, headers, payload = state['calls'][0]
        assert path == '/v1' + suffix
        assert 'test-secret-key' in headers[header]
        assert 'test-secret-key' not in json.dumps(payload)
        checked = client.post(f'/api/model-connections/{ident}/test')
        assert checked.status_code == 200 and checked.json()['status'] == 'ok'
        state['bad_quote'] = True
        invalid = client.post(f'/api/notebooks/{notebook}/ask', json={'question': QUESTION})
        assert invalid.status_code == 502 and invalid.json()['detail']['code'] == 'model_citation_invalid'
        # A third-party diagnostic must not reflect the key or notebook excerpt.
        state['status'] = 401
        failed = client.post(f'/api/notebooks/{notebook}/ask', json={'question': QUESTION})
        assert failed.status_code == 502 and failed.json()['detail']['details']['http_status'] == 401
        assert 'echoed-secret-key' not in failed.text and QUOTE not in failed.text


def test_llamacpp_uses_local_schema_and_synthesizes(tmp_path, provider_server):
    endpoint, state = provider_server
    settings = Settings(data_dir=tmp_path, rag_backend="llamacpp", llamacpp_model="qwen3-test",
                        llamacpp_port=int(endpoint.split(":")[-1].split("/")[0]))
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        notebook = _notebook(client)
        _import_pdf(client, notebook)
        response = client.post(f"/api/notebooks/{notebook}/ask", json={"question": QUESTION})
        assert response.status_code == 200 and response.json()["answer"] == f"{PROSE} [1]"
        assert response.json()["model"] == "llamacpp/qwen3-test"
        assert [call[2]["response_format"]["schema"]["title"] for call in state["calls"]] == [
            "SynthesisDraft", "SupportReview",
        ]


def test_connections_persist_redact_secrets_and_protect_endpoint_changes(tmp_path):
    settings = Settings(data_dir=tmp_path, rag_backend='codex')
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        saved = client.post('/api/model-connections', json=profile('https://api.example.com/v1')).json()
        ident = saved['id']
        assert saved['has_api_key'] and 'api_key' not in saved
        view = client.get('/api/model-connections')
        assert 'test-secret-key' not in view.text
        assert view.headers['cache-control'] == 'no-store'
        changed = profile('https://other.example.com/v1')
        changed.pop('api_key')
        assert client.put('/api/model-connections/' + ident, json=changed).status_code == 422
        changed['api_key'] = 'new-secret-key'
        assert client.put('/api/model-connections/' + ident, json=changed).status_code == 200
        assert client.post(f'/api/model-connections/{ident}/activate').status_code == 200
        assert client.delete('/api/model-connections/' + ident).status_code == 422
        assert (tmp_path / 'model-connections.json').stat().st_mode & 0o777 == 0o600
        invalid = profile('http://public.example.com/?key=test-secret-key')
        invalid['api_key'] = 'invalid\nsecret'
        response = client.post('/api/model-connections', json=invalid)
        assert response.status_code == 422 and 'test-secret-key' not in response.text and 'invalid\\nsecret' not in response.text
    # Saved selection overrides the startup default after restart.
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        assert client.get('/api/model-connections').json()['active_connection_id'] == ident
        assert client.post('/api/model-connections/chatgpt/activate').status_code == 200
        assert client.delete('/api/model-connections/' + ident).status_code == 204
        assert client.post(f'/api/model-connections/{ident}/activate').status_code == 404
        catalog = client.get('/api/model-providers').json()
        assert len(catalog['providers']) >= 300
        for provider in ('deepseek', 'openai', 'anthropic', 'google'):
            assert next(p for p in catalog['providers'] if p['id'] == provider)['supported']
        personal = next(p for p in catalog['providers'] if p['id'] == 'cloudflare-workers-ai')
        assert personal['requires_endpoint'] and personal['base_url'] == ''
        # Cross-site writes may not change active provider or credentials.
        assert client.post('/api/model-connections/ollama/activate', headers={'Origin': 'https://other.example'}).status_code == 403


def test_model_connection_snapshot_and_clear_key(tmp_path):
    manager = ModelConnections(Settings(data_dir=tmp_path))
    saved = manager.save(ConnectionInput(**profile('https://api.example.com/v1')))
    engine = manager.engine(saved.id)
    update = profile('https://api.example.com/v1')
    update.update(api_key='', model='changed-model')
    manager.save(ConnectionInput(**update), saved.id)
    assert engine.model == 'deepseek/test-model' and engine.connection['api_key'] == 'test-secret-key'
    assert not manager.view().connections[-1].has_api_key


def test_corrupt_provider_settings_are_not_overwritten(tmp_path):
    path = tmp_path / 'model-connections.json'
    path.write_text('{broken')
    with pytest.raises(SourceError, match='не перезаписаны'):
        ModelConnections(Settings(data_dir=tmp_path))
    assert path.read_text() == '{broken'
