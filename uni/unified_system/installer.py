"""Read-only dry-run installation planner; never installs or executes anything."""
from .lockfile import validate_lock
from .module_catalog import MODULE_IDS

def plan(lock, installed=(), *, require_complete=False):
    wanted=validate_lock(lock, require_complete=require_complete)
    installed=frozenset(installed)
    if not installed <= MODULE_IDS:
        raise ValueError("unknown installed module")
    return {"mode":"DRY_RUN_ONLY","would_install":sorted(set(wanted)-installed),"already_present":sorted(set(wanted)&installed),"would_remove":[],"mutations_performed":False,"physical_acceptance":"NOT_RUN"}


def validate_v5_metadata(manifest_raw, lock_raw, *, expected_publisher):
    """Cross-check unsigned metadata only; not CMS, source or runtime admission."""
    from .release_manifest import parse_manifest
    from .lockfile import parse_lock
    manifest = parse_manifest(manifest_raw, expected_publisher=expected_publisher)
    if manifest['schema'] != 'unified.release.v5':
        raise ValueError('V5_INSTALL_METADATA_REQUIRED')
    lock = parse_lock(lock_raw, require_complete=True)
    for item in lock['modules']:
        descriptor = item['descriptor']
        module = manifest['modules'][descriptor['module_id']]
        if (item['artifact_sha256'] != module['artifact']['sha256']
                or descriptor['api_major'] != module['api_major']):
            raise ValueError('INSTALL_METADATA_BINDING_MISMATCH')
    return {'mode':'METADATA_ONLY','signature':'EXTERNAL_CMS_REQUIRED',
            'execution_authority':False,'physical_deployment_allowed':False}
