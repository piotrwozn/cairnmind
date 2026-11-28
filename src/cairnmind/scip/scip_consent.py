"""What a person allowed SCIP indexing in the background to do, per project. Nothing is allowed by default.

``<data_dir>/scip-background.json`` maps a project id to the indexers (id and exact version) the person was shown
and agreed to by ``cairnmind scip enable``. The background worker runs only those, and never installs anything.
"""
from __future__ import annotations

import json
from typing import Any

from cairnmind.config import Settings
from cairnmind.pal.private_files import write_durable_private
from cairnmind.scip.scip_registry import INDEXERS, host_platform


def _file(settings: Settings):
    return settings.data_dir / "scip-background.json"


def _read(settings: Settings) -> dict[str, Any]:
    try:
        data = json.loads(_file(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def allowed(settings: Settings, project_id: str) -> dict[str, str]:
    """The indexers (id -> version) this project was enabled for; empty when it was not."""
    entry = _read(settings).get(project_id)
    if not isinstance(entry, dict):
        return {}
    return {key: value for key, value in entry.items() if isinstance(key, str) and isinstance(value, str)}


def covers(settings: Settings, project_id: str, indexer_id: str) -> bool:
    """True only for the exact version the person was shown: a newer pin needs `scip enable` again."""
    spec = INDEXERS.get(indexer_id)
    return spec is not None and allowed(settings, project_id).get(indexer_id) == spec.version


def set_allowed(settings: Settings, project_id: str, indexer_ids: list[str]) -> None:
    data = _read(settings)
    if indexer_ids:
        data[project_id] = {indexer_id: INDEXERS[indexer_id].version for indexer_id in indexer_ids}
    else:
        data.pop(project_id, None)
    write_durable_private(_file(settings), json.dumps(data, indent=2, sort_keys=True) + "\n", prefix=".scip-bg-")


def describe(indexer_id: str) -> dict[str, Any]:
    """What running this indexer means, before anything runs: which one, which version, from where, and the build."""
    spec = INDEXERS[indexer_id]
    asset = spec.assets.get(host_platform())
    if asset is not None:
        source = f"downloaded once from {asset.url}, checked against SHA-256 {asset.sha256} kept in Cairnmind"
    elif spec.ecosystem_installer:
        source = f"never downloaded: the {indexer_id} on your PATH is used as it is ({spec.ecosystem_package})"
    elif spec.docker_image:
        source = f"Docker image {spec.docker_image}, never pulled by Cairnmind: used only when it is already present"
    else:
        source = "not available on this platform"
    # A PATH indexer is never probed for a version: the registry label would only pretend to name what runs.
    version = "whatever version is on your PATH" if asset is None and spec.ecosystem_installer else spec.version
    return {"indexer": indexer_id, "version": version, "from": source,
            "may_run_project_build": bool(spec.required_tools)}
