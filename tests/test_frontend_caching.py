"""The app page must not be served from the browser's cache after an update."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import FrontendFiles


def _client(tmp_path):
    (tmp_path / 'assets').mkdir()
    (tmp_path / 'index.html').write_text('<html>app</html>', encoding='utf-8')
    (tmp_path / 'assets' / 'index-abc123.js').write_text('console.log(1)', encoding='utf-8')
    app = FastAPI()
    app.mount('/', FrontendFiles(directory=str(tmp_path), html=True), name='frontend')
    return TestClient(app)


def test_page_is_revalidated_on_every_load(tmp_path):
    response = _client(tmp_path).get('/')

    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-cache'


def test_unchanged_page_still_answers_not_modified(tmp_path):
    client = _client(tmp_path)
    etag = client.get('/').headers['etag']

    response = client.get('/', headers={'If-None-Match': etag})

    assert response.status_code == 304
    assert response.headers['cache-control'] == 'no-cache'


def test_hashed_assets_keep_default_caching(tmp_path):
    response = _client(tmp_path).get('/assets/index-abc123.js')

    assert response.status_code == 200
    assert 'cache-control' not in response.headers
