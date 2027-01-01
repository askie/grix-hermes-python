"""扫描技能库与启用状态（对齐 grix-connector library-skills.ts）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .exec_command import _parse_skill_frontmatter
from .skill_enable import compute_enable_scope, is_system_skill_entry
from .skill_enable_roots import resolve_enable_roots
from .skill_paths import read_merged_manifest_skills, resolve_library_skills_dir


def _read_manifest(skills_dir: Path) -> Dict[str, dict]:
    # 生产调用传入认证账号的专属目录，只读取这一份台账。
    return read_merged_manifest_skills(skills_dir)


def _read_header(skills_dir: Path, dir_name: str) -> dict:
    try:
        file = skills_dir / dir_name / "SKILL.md"
        if file.parent.is_symlink() or file.is_symlink() or not file.is_file():
            return {}
        content = file.read_text(encoding="utf-8")
        return _parse_skill_frontmatter(content)
    except Exception:
        return {}


def list_library_skills(
    *,
    skills_dir: Optional[Path] = None,
    home: Optional[Path] = None,
    cwd: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """组装上报用的 library_skills（含 global/project enable_scopes）。"""
    lib_dir = skills_dir or resolve_library_skills_dir()
    roots = resolve_enable_roots(home=home, cwd=cwd)
    manifest = _read_manifest(lib_dir)
    out: List[Dict[str, Any]] = []

    for name, entry in sorted(manifest.items()):
        if not name or not isinstance(entry, dict):
            continue
        system = is_system_skill_entry(entry)
        digest = str(entry.get("digest") or "")
        dir_name = str(entry.get("dir") or "")
        header = _read_header(lib_dir, dir_name)
        item: Dict[str, Any] = {
            "name": name,
            "description": str(header.get("description") or ""),
            "digest": digest,
            "dir": dir_name,
            "system": system,
            "enable_scopes": {
                "global": compute_enable_scope(
                    name=name,
                    target_root=roots.global_root,
                    system=system,
                    source_digest=digest,
                    source_dir=lib_dir / dir_name,
                ),
                "project": compute_enable_scope(
                    name=name,
                    target_root=roots.project_root,
                    system=system,
                    source_digest=digest,
                    source_dir=lib_dir / dir_name,
                ),
            },
        }
        if header.get("name") != name:
            for scope, state in item["enable_scopes"].items():
                if state not in ("link", "unavailable"):
                    item["enable_scopes"][scope] = "blocked"
        owner_id = entry.get("owner_id")
        if owner_id is not None and str(owner_id) != "":
            item["owner_id"] = str(owner_id)
        out.append(item)
    return out
