"""Donor retirement: new install/upgrade paths target only the four receiving modules.

Historical six-module releases (hyphenated ids incl. strattester/meta_analyse) stay
readable through current/previous markers for rollback, but no new staging, fetch,
apply or fleet rollout may target or require a donor module.
"""
import asyncio
import json
import os
import pathlib
import sys
import types

import pytest

sys.path.insert(0, os.environ.get('UNIFIED_SOURCE_ROOT', str(pathlib.Path(__file__).resolve().parents[2] / 'unified-system')))

from grid import update_manager as um

RECEIVERS = ('unified_system', 'market_data', 'math', 'terminan')
HISTORICAL_SIX = ('unified-system', 'grid', 'strattester', 'math', 'meta_analyse', 'terminan')


def _modules(names):
    return {n: dict(version='1.0.0', commit='a' * 40, tree='b' * 40, api_major=1, dependencies={},
                    artifact=dict(path='modules/' + n + '.zip', sha256='c' * 64, bytes=1),
                    provenance=dict(repository='owner/' + n, run_id='1', attempt=1, workflow_sha='a' * 40)) for n in names}


def _release(root, name, modules):
    d = root / 'releases' / name
    d.mkdir(parents=True)
    (d / 'unified-release.json').write_text('{}', encoding='utf-8')
    for m in modules:
        (d / 'modules' / m).mkdir(parents=True)
    return d


def test_receiving_roster_is_the_unified_module_catalog():
    from unified_system.module_catalog import MODULE_IDS
    assert set(um.RECEIVING_MODULES) == set(MODULE_IDS) == set(RECEIVERS)
    assert not set(um.RECEIVING_MODULES) & um.DONOR_MODULE_IDS
    assert not set(um.LEGACY_RELEASE_MODULES) & um.DONOR_MODULE_IDS


@pytest.mark.parametrize('names,error', [
    (RECEIVERS, None),
    (HISTORICAL_SIX, 'retired donor'),
    (('strattester', 'meta_analyse'), 'retired donor'),
    (('unified_system', 'market_data', 'strattester', 'terminan'), 'retired donor'),
    (RECEIVERS + ('meta-analyse',), 'retired donor'),
    (('unified-system', 'grid', 'math', 'terminan'), 'four receiving'),
    (('unified_system', 'market_data', 'terminan'), 'four receiving'),
])
def test_require_receiving_roster(names, error):
    if error is None:
        assert um.require_receiving_roster(_modules(names)) is not None
    else:
        with pytest.raises(ValueError, match=error):
            um.require_receiving_roster(_modules(names))


@pytest.mark.parametrize('modules,expected', [
    (RECEIVERS, True),
    (HISTORICAL_SIX, True),
    (('unified-system', 'grid', 'math', 'terminan'), True),
    (('strattester', 'meta_analyse'), False),
    (('unified_system', 'market_data', 'terminan'), False),
    (('unified_system', 'grid', 'math', 'terminan'), False),
])
def test_release_layouts(tmp_path, modules, expected):
    assert um._release_runnable(_release(tmp_path, 'r', modules)) is expected


def test_stage_refuses_donor_roster_before_any_write(tmp_path):
    manifest = dict(release_id='r6', modules=_modules(HISTORICAL_SIX))
    with pytest.raises(ValueError, match='retired donor'):
        um.stage_unified_release({}, manifest, b'{}', tmp_path, git_executable='/nonexistent', git_sha256='0' * 64, signature_bytes=b'')
    assert not (tmp_path / 'releases').exists()


def test_legacy_markers_still_roll_back_to_historical_six_module_release(tmp_path):
    _release(tmp_path, 'old6', HISTORICAL_SIX)
    _release(tmp_path, 'new4', RECEIVERS)
    (tmp_path / 'current.version').write_text('old6', encoding='utf-8')
    um.switch_current(tmp_path, 'new4')
    assert um.previous_version(tmp_path) == 'old6'
    assert um.rollback(tmp_path) == 'old6' and um.current_version(tmp_path) == 'old6'


def _six_parser(monkeypatch):
    import unified_system.release_manifest as rm
    def parse(raw, *, expected_publisher):
        return dict(release_id='r6', sequence=1, modules=_modules(HISTORICAL_SIX))
    monkeypatch.setattr(rm, 'parse_manifest', parse)


def test_fetch_never_downloads_donor_artifacts(tmp_path, monkeypatch):
    from grid.deployment_agent import fetch_github_release
    _six_parser(monkeypatch)
    fetched = []
    def transport(url, limit):
        fetched.append(url)
        return b'x'
    agent = types.SimpleNamespace(_authorize=lambda: None, verify_signature=lambda *a: True, publisher_pin='d' * 64, root=tmp_path)
    with pytest.raises(ValueError, match='retired donor'):
        fetch_github_release(agent, repository='owner/repo', release_id='r6', transport=transport)
    assert not any(u.endswith('.zip') for u in fetched)
    assert not (tmp_path / 'downloads').exists()


def test_apply_refuses_donor_roster_before_state_change(tmp_path, monkeypatch):
    from grid.deployment_agent import DeploymentAgent
    _six_parser(monkeypatch)
    agent = DeploymentAgent.__new__(DeploymentAgent)
    agent.root = tmp_path; agent.node_id = 'lab'; agent.publisher_pin = 'd' * 64
    agent._authorize = lambda: None
    agent.verify_enrollment = lambda node, credential: True
    agent.verify_signature = lambda *a: True
    with pytest.raises(ValueError, match='retired donor'):
        agent.apply(b'{}', b'SIG', {}, credential='server-issued', permit=None)
    assert list(tmp_path.iterdir()) == []


def test_fleet_rollout_refuses_donor_roster_before_database(monkeypatch):
    from grid import update_protocol
    _six_parser(monkeypatch)
    with pytest.raises(ValueError, match='retired donor'):
        asyncio.run(update_protocol.begin_unified_rollout(None, b'{}', b'CMS', publisher_pin='d' * 64,
                                                          verify_signature=lambda *a: True, node_ids=['lab1', 'lab2'], canary_node='lab1'))
