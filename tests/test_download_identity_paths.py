"""Exercise discovery and payload checks with the exact same evidence."""

from types import SimpleNamespace

import pytest

from app.models.download_job import DownloadJob
from app.services import download_client_service as client, download_monitor_service as monitor
from app.services.media_identity import Verdict
from tests.test_media_identity import CASES


@pytest.mark.parametrize('case', [c for c in CASES if not c.folder], ids=lambda c: c.id)
def test_candidate_adoption(case, monkeypatch, tmp_path):
    dj = DownloadJob(source_file_path=case.source, release_name=case.release)
    candidate = {'name': case.candidate, 'hash': 'abc', 'nzo_id': 'NZO', 'save_path': '/dl'}
    monkeypatch.setattr(client, 'get_sab_queue_items', lambda _: [candidate])
    monkeypatch.setattr(monitor, '_release_title_matches_profile', lambda *_: True)
    expected = case.verdict is Verdict.MATCH
    assert bool(monitor._find_qbt_torrent_for_release(dj, [candidate])) is expected
    assert bool(monitor._recover_qbt_hash_for_job(dj, [candidate])) is expected
    assert bool(monitor._find_sab_queue_item_for_download_job(dj, SimpleNamespace(enabled=True))) is expected
    assert monitor._usable_sab_history_item(candidate, case.source, None) is expected
    if case.candidate:
        (tmp_path / (case.candidate + '.mkv')).touch()
        assert bool(monitor._find_completed_download_match(dj, str(tmp_path))) is expected


@pytest.mark.parametrize('case', [c for c in CASES if c.candidate], ids=lambda c: c.id)
def test_payload_identity(case, monkeypatch, tmp_path):
    for probe, value in [('height', 1080), ('width', 1920), ('duration', 90), ('codec', 'hevc')]:
        monkeypatch.setattr(monitor, 'probe_video_' + probe, lambda _, result=value: result)
    folder = tmp_path / (case.folder or 'completed')
    folder.mkdir()
    video = folder / (case.candidate.removesuffix('.mkv') + '.mkv')
    video.touch()
    dj = DownloadJob(source_file_path=case.source, release_name=case.release or case.candidate)
    selected, review = monitor._assess_download_for_import(dj, str(folder), SimpleNamespace(target_resolution=1080))
    evidence = review['candidates'][0]
    assert evidence['identity'] == case.verdict.name
    assert evidence['identity_reason'] == case.reason.name
    if case.verdict is not Verdict.MATCH:
        assert selected is None
    elif not case.folder:
        assert selected == video
