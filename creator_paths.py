"""Shared runtime-data locations and one-time migration helpers."""

import json
import os
import shutil
from pathlib import Path


APP_SUPPORT_NAME = "IndexTTS2 Voice Clone"


def support_root():
    override = os.environ.get("INDEXTTS2_VOICE_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / "Library" / "Application Support" / APP_SUPPORT_NAME


def _copy_if_missing(source, target):
    source = Path(source)
    target = Path(target)
    if target.exists() or not source.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, target)
    else:
        shutil.copy2(source, target)
    return True


def _rewrite_tree(value, old_prefix, new_prefix):
    if isinstance(value, dict):
        return {key: _rewrite_tree(item, old_prefix, new_prefix) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_tree(item, old_prefix, new_prefix) for item in value]
    if isinstance(value, str) and value.startswith(old_prefix):
        return new_prefix + value[len(old_prefix):]
    return value


def _rewrite_json_paths(folder, old_prefix, new_prefix):
    folder = Path(folder)
    if not folder.exists():
        return
    for path in folder.rglob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            rewritten = _rewrite_tree(data, str(old_prefix), str(new_prefix))
            if rewritten != data:
                path.write_text(json.dumps(rewritten, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, TypeError):
            continue


def _legacy_project_roots(source_root):
    home = Path.home()
    roots = [
        Path(source_root),
        home / "indextts2_batch_tool",
        home / "Applications" / "Indextts2Batch",
        home / "Applications" / "indextts2_batch_tool",
    ]
    unique = []
    for root in roots:
        resolved = root.expanduser().resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


def prepare_voice_data(source_root):
    data_dir = support_root() / "voice-clone"
    data_dir.mkdir(parents=True, exist_ok=True)
    roots = [] if os.environ.get("INDEXTTS2_SKIP_LEGACY_MIGRATION") == "1" else _legacy_project_roots(source_root)
    for root in roots:
        _copy_if_missing(root / "config.json", data_dir / "config.json")
        _copy_if_missing(root / "latest_project.txt", data_dir / "latest_project.txt")
        copied_runs = _copy_if_missing(root / "mac_runs", data_dir / "mac_runs")
        if copied_runs:
            _rewrite_json_paths(data_dir / "mac_runs", root / "mac_runs", data_dir / "mac_runs")
    (data_dir / "mac_runs").mkdir(parents=True, exist_ok=True)
    return data_dir
