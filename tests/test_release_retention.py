"""Release cleanup is planned offline and guarded before each destructive call."""
import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location('release_retention', Path(__file__).parents[1] / 'scripts/releases/retain.py')
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)


def release(number, **overrides):
    return {'id': number, 'tag_name': f'v0.2.{number}', 'draft': False, 'prerelease': False,
            'published_at': f'2026-12-{number:02d}T00:00:00Z', **overrides}


def test_plan_keeps_three_by_publication_and_ignores_unpublished_versions():
    versions = [release(n) for n in (2, 4, 1, 3)] + [
        release(5, draft=True), release(6, prerelease=True),
        release(7, tag_name='nightly'), release(8, published_at=None)]
    kept, removed = retention.plan(versions, 3, 'v0.2.4')
    assert [r['id'] for r in kept] == [4, 3, 2]
    assert [r['id'] for r in removed] == [1]


def test_plan_keeps_pinned_bridge_release():
    versions = [release(n) for n in range(1, 7)]
    kept, removed = retention.plan(versions, 3, 'v0.2.6', ('v0.2.2',))
    assert [r['id'] for r in kept] == [6, 5, 4, 2]
    assert [r['id'] for r in removed] == [3, 1]


@pytest.mark.parametrize('versions,keep,latest', [
    ([release(1)], 0, 'v0.2.1'),
    ([release(1)], 3, 'v0.2.1-rc1'),
    ([], 3, 'v0.2.1'),
    ([release(1), release(2)], 3, 'v0.2.1'),
    ([release(1), release(1)], 3, 'v0.2.1'),
    ([release(1), release(2, tag_name='v0.2.1')], 3, 'v0.2.1'),
])
def test_plan_refuses_invalid_or_stale_state(versions, keep, latest):
    with pytest.raises(ValueError):
        retention.plan(versions, keep, latest)


def fixture_api(monkeypatch, *, changed=None):
    calls = []
    versions = [release(n) for n in (4, 3, 2, 1)]
    def api(repository, suffix, **kwargs):
        assert repository == 'owner/repo'
        calls.append((suffix, kwargs))
        if suffix == 'releases?per_page=100':
            assert kwargs == {'paginate': True}
            return [versions[:2], versions[2:]]
        if suffix == 'releases/latest':
            return release(5) if changed == 'latest' and len(calls) > 3 else release(4)
        assert suffix == 'releases/1', 'cleanup must never touch tags or retained releases'
        return release(1, draft=True) if changed == 'candidate' else release(1)
    monkeypatch.setattr(retention, 'api', api)
    return calls


def test_dry_run_is_read_only_and_combines_pages(monkeypatch):
    calls = fixture_api(monkeypatch)
    result = retention.run('owner/repo', 3, 'v0.2.4')
    assert result == {'apply': False, 'retained': ['v0.2.4', 'v0.2.3', 'v0.2.2'],
                      'candidates': ['v0.2.1'], 'deleted': []}
    assert len(calls) == 1


def test_apply_checks_state_and_only_deletes_old_release_objects(monkeypatch):
    calls = fixture_api(monkeypatch)
    result = retention.run('owner/repo', 3, 'v0.2.4', apply=True)
    assert result['deleted'] == ['v0.2.1']
    assert calls == [('releases?per_page=100', {'paginate': True}),
                     ('releases/latest', {}), ('releases/1', {}),
                     ('releases/latest', {}), ('releases/1', {'method': 'DELETE'})]


@pytest.mark.parametrize('changed', ['latest', 'candidate'])
def test_apply_refuses_changed_release_state_without_deleting(monkeypatch, changed):
    calls = fixture_api(monkeypatch, changed=changed)
    with pytest.raises(ValueError, match='state changed'):
        retention.run('owner/repo', 3, 'v0.2.4', apply=True)
    assert not any(kwargs.get('method') == 'DELETE' for _, kwargs in calls)
