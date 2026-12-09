import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from open_notebook.api import create_app
from open_notebook.config import Settings
from open_notebook.services.rag import DraftClaim, GroundedDraft
from open_notebook.storage.database import ResearchJobRow
from tests.integration.test_rag_api import QUESTION, QUOTE, _import_pdf, _notebook


def wait_job(client, notebook, ident):
    for _ in range(100):
        response = client.get(f'/api/notebooks/{notebook}/deep-research/{ident}')
        assert response.status_code == 200, response.text
        job = response.json()
        if job['status'] not in {'queued', 'running', 'cancelling'}:
            return job
        time.sleep(.02)
    pytest.fail('Research job did not finish')


def engine(calls, bad=False, entered=None, release=None):
    def generate(prompt):
        data = json.loads(prompt)
        calls.append(data)
        if entered:
            entered.set()
            assert release.wait(5)
        passage = next((e for e in data['evidence'] if QUOTE in e['text']), data['evidence'][0])
        return GroundedDraft(claims=[DraftClaim(text='К полудню.', evidence_id=passage['id'],
                                               quote='Вымышленная цитата.' if bad else QUOTE)])
    return SimpleNamespace(model='test-research-model', generate=generate)


def test_notes_edit_conflict_archive_and_restart(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        notebook, other = _notebook(client), _notebook(client, 'Other')
        prefix = f'/api/notebooks/{notebook}/notes'
        created = client.post(prefix, json={'title': 'Мысли', 'body': '<script>data</script>'})
        assert created.status_code == 201
        note = created.json()
        assert note['body'] == '<script>data</script>'
        changed = client.put(prefix+'/'+note['id'], json={'title': 'Обновлено', 'body': 'Новый текст', 'version': 1})
        assert changed.status_code == 200 and changed.json()['version'] == 2
        assert client.put(prefix+'/'+note['id'], json={'title': 'Old', 'body': 'Lost', 'version': 1}).status_code == 409
        assert client.get(f'/api/notebooks/{other}/notes/{note["id"]}').status_code == 404
        assert client.get(f'/api/notebooks/{other}/notes').json() == []
        assert client.post(prefix+'/'+note['id']+'/archive').status_code == 200
        assert client.get(prefix).json() == []
        assert len(client.get(prefix+'?archived=true').json()) == 1
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        restored = client.post(prefix+'/'+note['id']+'/archive?archived=false')
        assert restored.json()['body'] == 'Новый текст'


def test_deep_research_is_multi_pass_scoped_and_exported(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        notebook = _notebook(client)
        source = _import_pdf(client, notebook)
        other = _notebook(client, 'Private')
        foreign = _import_pdf(client, other)
        calls = []
        client.app.state.models.engine = lambda: engine(calls)
        prefix = f'/api/notebooks/{notebook}'
        assert client.post(prefix+'/deep-research', json={'topic': QUESTION, 'source_ids': [foreign]}).status_code == 404
        started = client.post(prefix+'/deep-research', json={'topic': QUESTION, 'source_ids': [source]})
        assert started.status_code == 202
        job = wait_job(client, notebook, started.json()['id'])
        assert job['status'] == 'completed', job
        assert 2 <= len(calls) <= 5
        note = client.get(prefix+'/notes/'+job['note_id']).json()
        report = note['report']
        assert report['model_calls'] == len(calls)
        assert report['reviewed_segments'] == report['total_segments'] == 2
        assert report['sections'][0]['title'] == 'Главные выводы'
        assert report['citations'][0]['marker'] == 1
        assert all(e['quote'] == QUOTE and e['citation']['page_number'] == 2 and e['citation']['source_id'] == source
                   for e in report['citations'])
        assert client.get(f'/api/notebooks/{other}/deep-research/{job["id"]}').status_code == 404
        assert client.put(prefix+'/notes/'+note['id'], json={'title': 'Edit', 'body': 'changed', 'version': 1}).status_code == 422
        client.post(prefix+'/notes', json={'title': 'Ручная заметка', 'body': 'Текст'})
        exported = client.get(prefix+'/export')
        restored = client.post('/api/notebooks/import', files={'file': ('notebook.zip', exported.content)})
        assert restored.status_code == 201, restored.text
        new_prefix = f'/api/notebooks/{restored.json()["id"]}'
        notes = client.get(new_prefix+'/notes').json()
        assert len(notes) == 2
        research = next(n for n in notes if n['kind'] == 'research')
        new_report = client.get(new_prefix+'/notes/'+research['id']).json()['report']
        for item in new_report['citations']:
            citation = item['citation']
            assert citation['source_id'] != source
            segments = client.get('/api/sources/'+citation['source_id']+'/segments').json()
            segment = next(s for s in segments if s['id'] == citation['segment_id'])
            assert item['quote'] in segment['text'] and '#page=2' in citation['href']


def test_research_rejects_unverified_quotes_and_saves_no_report(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url='http://localhost') as client:
        notebook = _notebook(client)
        source = _import_pdf(client, notebook)
        client.app.state.models.engine = lambda: engine([], bad=True)
        job = client.post(f'/api/notebooks/{notebook}/deep-research', json={'topic': QUESTION, 'source_ids': [source]}).json()
        result = wait_job(client, notebook, job['id'])
        assert result['status'] == 'failed' and result['error']['code'] == 'model_citation_invalid'
        assert client.get(f'/api/notebooks/{notebook}/notes').json() == []


def test_cancel_research_and_share_model_lock(tmp_path):
    entered, release = threading.Event(), threading.Event()
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url='http://localhost') as client:
        notebook = _notebook(client)
        source = _import_pdf(client, notebook)
        client.app.state.models.engine = lambda: engine([], entered=entered, release=release)
        prefix = f'/api/notebooks/{notebook}'
        payload = {'topic': QUESTION, 'source_ids': [source]}
        job = client.post(prefix+'/deep-research', json=payload).json()
        try:
            assert entered.wait(3)
            assert client.post(prefix+'/deep-research', json=payload).status_code == 503
            assert client.post(prefix+'/ask', json={'question': QUESTION}).status_code == 503
            assert client.post(prefix+'/deep-research/'+job['id']+'/cancel').json()['status'] == 'cancelling'
        finally:
            release.set()
        assert wait_job(client, notebook, job['id'])['status'] == 'cancelled'
        assert client.get(prefix+'/notes').json() == []


def test_restart_marks_research_interrupted_without_new_model_calls(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        notebook = _notebook(client)
        source = _import_pdf(client, notebook)
        # Simulate persisted state left by a previous interrupted process.
        stamp = '2026-12-09T12:00:00+00:00'
        from uuid import uuid4
        ident = str(uuid4())
        with client.app.state.studio.db.write() as session:
            session.add(ResearchJobRow(id=ident, notebook_id=notebook, topic=QUESTION, source_ids=[source], model='test',
                        status='running', stage='Analysis', progress=30, created_at=stamp, updated_at=stamp))
    with TestClient(create_app(settings), base_url='http://localhost') as client:
        result = client.get(f'/api/notebooks/{notebook}/deep-research/{ident}').json()
        assert result['status'] == 'interrupted' and result['note_id'] is None
