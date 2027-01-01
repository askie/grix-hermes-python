"""Custom-skill multi-machine sync for grix-hermes (docs/architecture/38).

Mirrors grix-connector's ``src/core/skill-sync/skill-syncer.ts``: pull the owner's
skill library via the agent-api REST endpoints and land it under
``~/.grix/skills`` (shared with grix-connector). Hermes then enables selected
skills into ``~/.hermes/skills`` via soft links (skill_enable).

Only platform-synced skills (tracked in the manifest) are ever touched; skills
the user created locally are not in the manifest and are never deleted. When the
platform is unreachable the round is skipped — local skills are never wiped on
network failure.

认证 owner 各有独立的 .owners/<owner_id> 目录和台账。旧目录不自动收养。
"""

from __future__ import annotations

import asyncio
import hashlib
import unicodedata
from collections import Counter
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .skill_paths import MANIFEST_FILE, owner_library, resolve_library_skills_dir, safe_segment, safe_root, valid_path_segment
from .upgrade_checker import ws_to_http

logger = logging.getLogger(__name__)

# 技能同步以事件驱动为主：平台 skill_sync 下行触发 trigger_sync 立即补拉，
# connect 首轮 sync_once 对齐离线期变更。周期循环只是防丢事件的低频安全网
#（长连接下 Redis 广播万一丢失时的自愈手段），6h 一次、流量可忽略。
DEFAULT_INTERVAL_S = 6 * 3600
REQUEST_TIMEOUT_S = 15

# (endpoint, api_key) 凭证对；一台机器上同 owner 多个 agent 的凭证聚成列表，
# 每轮取首个可达者拉取（对齐 connector pickReachable）。
Credential = Tuple[str, str]

# fetch_json(url, api_key) -> parsed body dict, or None on any failure.
FetchJson = Callable[[str, str], Awaitable[Optional[Dict[str, Any]]]]

_RESERVED_NAMES = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.IGNORECASE)
_ILLEGAL_CHARS = re.compile(r"[<>:\"|?*\x00-\x1f]")


def safe_dir_name(name: str) -> Optional[str]:
    """技能名落盘前的目录名净化（与 connector safeDirName 逐条对齐）。"""
    cleaned = name.strip()
    cleaned = re.sub(r"[/\\]", "_", cleaned)
    cleaned = _ILLEGAL_CHARS.sub("_", cleaned)
    cleaned = re.sub(r"^\.+", "", cleaned)
    cleaned = re.sub(r"[. ]+$", "", cleaned)
    if not cleaned or ".." in cleaned:
        return None
    if _RESERVED_NAMES.match(cleaned):
        return None
    if cleaned != name:
        digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
        return f"{cleaned}-{digest}"
    return cleaned


async def _default_fetch_json(url: str, api_key: str) -> Optional[Dict[str, Any]]:
    import aiohttp

    try:
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url, headers={"Authorization": f"Bearer {api_key}"}
            ) as resp:
                if resp.status != 200:
                    logger.warning("[skill-sync] %s returned %d", url, resp.status)
                    return None
                return await resp.json()
    except Exception as exc:
        logger.warning("[skill-sync] %s error: %s", url, exc)
        return None


def _atomic_write(path: Path, content: str) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content.encode("utf-8"))
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _digest(path: Path) -> Optional[str]:
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _identity_dir(name: str, skill_id: str) -> str:
    return "skill-" + str(skill_id) + "-" + hashlib.sha256(name.encode()).hexdigest()[:16]


class SkillSyncer:
    """Pull-based skill syncer: platform library -> ~/.grix/skills."""

    def __init__(
        self,
        credentials: List[Credential],
        skills_dir: Optional[Path] = None,
        interval_s: int = DEFAULT_INTERVAL_S,
        fetch_json: Optional[FetchJson] = None,
        on_change: Optional[Callable[[], Awaitable[None]]] = None,
        manifest_file: str = MANIFEST_FILE,
    ):
        self._credentials = list(credentials)
        self._skills_dir = skills_dir or resolve_library_skills_dir()
        self._interval_s = interval_s
        self._fetch_json = fetch_json or _default_fetch_json
        # 仅当同步台账真变化后回调（对齐 connector manifestChanged 语义）：
        # 相同清单的周期同步不得放大为每个 adapter 一次全量 skills 上报。
        self._on_change = on_change
        self._owner = None
        if manifest_file != MANIFEST_FILE:
            match = re.fullmatch(r"\.grix-sync-([1-9][0-9]*)\.json", manifest_file)
            if not match:
                raise ValueError("Invalid owner manifest")
            self._owner = match[1]
            self._skills_dir = owner_library(self._owner, self._skills_dir)
        self._manifest_file = MANIFEST_FILE
        self._running = False
        self._rerun_pending = False
        self._stopped = False
        self._task: Optional[asyncio.Task] = None

    def update_credentials(self, credentials: List[Credential]) -> None:
        """运行期更新凭证列表（manager 增删同 owner agent 时调用）。"""
        self._credentials = list(credentials)

    async def start(self) -> None:
        self._stopped = False
        try:
            await self.sync_once()
        except Exception as exc:
            logger.warning("[skill-sync] initial sync failed: %s", exc)
        if not self._stopped:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        self._stopped = True
        self._rerun_pending = False
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    def trigger_sync(self) -> None:
        """主动触发一次同步（平台 skill_sync 变更指令、WS 重连补拉两条路径调用）。"""
        if self._stopped:
            return
        if self._running:
            self._rerun_pending = True
            return
        task = asyncio.ensure_future(self.sync_once())
        task.add_done_callback(_log_task_error)

    async def _loop(self) -> None:
        try:
            while not self._stopped:
                await asyncio.sleep(self._interval_s)
                if self._stopped:
                    return
                try:
                    await self.sync_once()
                except Exception as exc:
                    logger.warning("[skill-sync] sync failed: %s", exc)
        except asyncio.CancelledError:
            pass

    async def sync_once(self) -> None:
        if self._running or self._stopped:
            return  # 防重入：一轮未完不重叠。
        self._running = True
        manifest_changed = False
        try:
            credentials = self._credentials
            picked = await self._pick_reachable()
            if picked is None:
                return  # 全部凭证不可达 → 跳过本轮，绝不据此删本地。
            endpoint, api_key, remote = picked

            def stale():
                return self._stopped or credentials is not self._credentials

            root = self._skills_dir
            if stale() or not safe_root(root):
                return
            root.mkdir(parents=True, exist_ok=True)
            manifest = self._read_manifest()
            if manifest is None:
                return
            skills = manifest["skills"]
            before = dict(skills)
            def key(name):
                return unicodedata.normalize("NFC", name).lower()

            counts = Counter(key(item["name"]) for item in remote)
            usable = [item for item in remote if counts[key(item["name"])] == 1
                      and safe_segment(item["name"])]
            downloads = {}
            for item in usable:
                local = skills.get(item["name"])
                if local and local.get("id") == item["id"] and local["digest"] == item["digest"] and (root / local["dir"] / "SKILL.md").is_file():
                    continue
                content = await self._fetch_content(endpoint, api_key, item["id"])
                if stale():
                    return
                if content and hashlib.sha256(content.encode()).hexdigest() == item["digest"]:
                    downloads[item["name"]] = content
            if not safe_root(root) or manifest != self._read_manifest():
                return
            remote_ids = {s["name"]: s["id"] for s in remote}
            for name in list(skills):
                if name in remote_ids and (root.parent.name != ".owners" or name not in downloads
                                           or remote_ids[name] == skills[name].get("id")):
                    continue
                entry = skills[name]
                path = root / entry["dir"]
                file = path / "SKILL.md"
                if (entry["dir"] in (safe_dir_name(name), _identity_dir(name, entry.get("id")))
                        and not self._dir_shared_by_others(manifest, name, entry["dir"])
                        and _digest(file) == entry["digest"] and list(path.iterdir()) == [file]):
                    file.unlink()
                    path.rmdir()
                del skills[name]
            repaired = False
            for item in usable:
                name = item["name"]
                local = skills.get(name)
                folder = safe_dir_name(name)
                if root.parent.name == ".owners" and (not local or local["dir"] != folder):
                    folder = _identity_dir(name, item["id"])
                if not folder or (local and local["dir"] != folder):
                    continue
                path = root / folder
                file = path / "SKILL.md"
                try:
                    if path.is_symlink() or file.is_symlink() or (path.exists() and not local):
                        continue
                    digest = _digest(file)
                    if digest != item["digest"]:
                        if file.exists() and (not digest or digest != local["digest"]):
                            continue
                        content = downloads.get(name)
                        if not content:
                            continue
                        path.mkdir(exist_ok=bool(local))
                        _atomic_write(file, content)
                        repaired = True
                    owner = item.get("owner_id", (local or {}).get("owner_id"))
                    entry = {"id": item["id"], "version": item["version"], "dir": folder,
                             "digest": item["digest"], "system": str(owner) == "0" or
                             (owner is None and bool((local or {}).get("system")))}
                    if owner is not None:
                        entry["owner_id"] = str(owner)
                    skills[name] = entry
                except OSError as exc:
                    logger.warning("[skill-sync] write failed %r: %s", name, exc)

            if stale() or not safe_root(root):
                return
            if before == skills and not repaired:
                return
            self._write_manifest(manifest)
            manifest_changed = True
        finally:
            # on_change 放在 running=False 之前（仍在防重入区内）：避免回调扫目录
            # 期间新触发直接起新一轮同步与之交叠。
            if manifest_changed and self._on_change is not None:
                try:
                    await self._on_change()
                except Exception as exc:
                    logger.debug("[skill-sync] on_change callback failed: %s", exc)
            self._running = False
            if self._rerun_pending:
                self._rerun_pending = False
                if not self._stopped:
                    task = asyncio.ensure_future(self.sync_once())
                    task.add_done_callback(_log_task_error)

    # ----- helpers -----

    def _dir_shared_by_others(self, manifest: Dict[str, Any], self_name: str, dir_name: str) -> bool:
        """该目录是否仍被引用（删除/迁移旧目录前的共用校验）。

        除本台账其它条目外，还要扫技能目录下所有其它 owner 的台账（含旧版
        .grix-sync.json）：任何其它台账仍有条目引用该目录就只摘条目不删目录，
        避免多 owner 共用库目录时互相误删触发全量重拉。
        """
        if any(
            n != self_name and e.get("dir") == dir_name
            for n, e in manifest["skills"].items()
        ):
            return True
        for path in self._other_manifest_paths():
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            skills = parsed.get("skills") if isinstance(parsed, dict) else None
            if not isinstance(skills, dict):
                continue
            if any(isinstance(e, dict) and e.get("dir") == dir_name for e in skills.values()):
                return True
        return False

    def _other_manifest_paths(self) -> List[Path]:
        try:
            paths = sorted(self._skills_dir.glob(".grix-sync*.json"))
        except Exception:
            return []
        return [p for p in paths if p.name != self._manifest_file]

    async def _pick_reachable(self) -> Optional[Tuple[str, str, List[Dict[str, Any]]]]:
        """依次尝试各凭证，返回首个成功拉到清单的 (endpoint, api_key, 清单)。"""
        for endpoint, api_key in self._credentials:
            if not endpoint or not api_key:
                continue
            if self._stopped or (endpoint, api_key) not in self._credentials:
                return None
            remote = await self._fetch_list(endpoint, api_key)
            if remote is not None:
                return endpoint, api_key, remote
        return None

    async def _fetch_list(self, endpoint: str, api_key: str) -> Optional[List[Dict[str, Any]]]:
        base = ws_to_http(endpoint)
        body = await self._fetch_json(f"{base}/v1/agent-api/skills", api_key)
        if not isinstance(body, dict) or body.get("code") != 0:
            return None
        data = body.get("data")
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        for item in items:
            if (not isinstance(item, dict) or not valid_path_segment(item.get("name"))
                    or not isinstance(item.get("id"), str) or not item["id"].isdigit()
                    or not isinstance(item.get("version"), str) or not item["version"]
                    or not re.fullmatch("[a-f0-9]{64}", str(item.get("digest")))
                    or (self._owner and str(item.get("owner_id")) not in ("0", self._owner))):
                return None
        return items

    async def _fetch_content(self, endpoint: str, api_key: str, skill_id: str) -> Optional[str]:
        base = ws_to_http(endpoint)
        body = await self._fetch_json(
            f"{base}/v1/agent-api/skills/{skill_id}/content", api_key
        )
        if not isinstance(body, dict) or body.get("code") != 0:
            return None
        data = body.get("data")
        content = data.get("content") if isinstance(data, dict) else None
        return content if isinstance(content, str) else None

    def _read_manifest(self) -> Optional[Dict[str, Any]]:
        path = self._skills_dir / self._manifest_file
        if path.is_symlink():
            return None
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            skills = parsed.get("skills") if isinstance(parsed, dict) else None
            if isinstance(skills, dict) and all(
                safe_segment(n) and isinstance(e, dict) and safe_segment(e.get("dir"))
                and isinstance(e.get("digest"), str) for n, e in skills.items()
            ):
                return parsed
        except FileNotFoundError:
            return {"skills": {}}
        except (OSError, ValueError):
            pass
        return None

    def _write_manifest(self, manifest: Dict[str, Any]) -> None:
        _atomic_write(self._skills_dir / self._manifest_file, json.dumps(manifest, ensure_ascii=False, indent=2))


def _log_task_error(task: "asyncio.Task[Any]") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("[skill-sync] triggered sync failed: %s", exc)
