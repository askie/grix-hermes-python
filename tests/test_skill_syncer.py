"""SkillSyncer（自定义技能多机同步，docs/architecture/38）单元测试。

与 grix-connector tests/skill-syncer.test.ts 的覆盖面逐条对齐：
首次同步落盘、digest 不变不重拉、平台删除清理、不可达不删本地、
非法名净化与碰撞哈希、缺 content 字段跳过、触发补轮、stop 清位。
owner 级改造新增：多凭证取首个可达、台账无变化不写盘不回调、
digest 命中回填后不振荡、跨 owner 台账隔离与删除保护、
owner syncer 不自动收养旧版 .grix-sync.json、台账原子写。
"""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from grix_hermes.skill_syncer import (  # noqa: E402
    DEFAULT_INTERVAL_S,
    SkillSyncer,
    safe_dir_name,
)

ENDPOINT = "ws://127.0.0.1:27189/v1/agent-api/ws?agent_id=1"


def test_default_interval_is_six_hour_safety_net():
    """事件驱动改造：周期同步只是丢事件兜底，默认 6h 而非分钟级轮询。"""
    assert DEFAULT_INTERVAL_S == 6 * 3600


def sha(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def make_fetch(list_items: List[Dict[str, Any]], contents: Dict[str, str]):
    """构造按 URL 路由的假 fetch_json：清单与单条内容各返回预置数据。"""

    calls: List[str] = []

    async def fetch(url: str, api_key: str) -> Optional[Dict[str, Any]]:
        calls.append(url)
        if url.endswith("/v1/agent-api/skills"):
            return {"code": 0, "data": {"items": [dict(item, digest=sha(contents[item["id"]])) for item in list_items]}}
        for sid, content in contents.items():
            if f"/skills/{sid}/content" in url:
                return {"code": 0, "data": {"content": content}}
        return {"code": 1}

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def new_syncer(tmp: Path, fetch, **kw) -> SkillSyncer:
    return SkillSyncer([(ENDPOINT, "k")], skills_dir=tmp, fetch_json=fetch, **kw)


def read_manifest(tmp: Path) -> Dict[str, Any]:
    return json.loads((tmp / ".grix-sync.json").read_text(encoding="utf-8"))


def test_first_sync_writes_skill_and_manifest():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [{"id": "10", "name": "报告规范", "version": "1", "digest": sha("c1")}],
            {"10": "# 报告规范\n内容"},
        )
        asyncio.run(new_syncer(tmp, fetch).sync_once())

        assert (tmp / "报告规范" / "SKILL.md").read_text(encoding="utf-8") == "# 报告规范\n内容"
        manifest = read_manifest(tmp)
        assert manifest["skills"]["报告规范"]["digest"] == sha("# 报告规范\n内容")


def test_unchanged_digest_skips_content_fetch():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1")}], {"10": "c1"}
        )
        s = new_syncer(tmp, fetch)
        asyncio.run(s.sync_once())
        calls_after_first = len(fetch.calls)
        asyncio.run(s.sync_once())
        # 第二轮只多一次清单调用，不再拉内容。
        assert len(fetch.calls) == calls_after_first + 1


def test_platform_deleted_removes_local_synced_only():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1")}], {"10": "c1"}
        )
        s = new_syncer(tmp, fetch)
        asyncio.run(s.sync_once())
        assert (tmp / "a").exists()

        # 用户本机自建技能（不在 manifest）不受影响。
        local_dir = tmp / "本地自建"
        local_dir.mkdir()
        (local_dir / "SKILL.md").write_text("mine", encoding="utf-8")

        fetch2 = make_fetch([], {})
        asyncio.run(new_syncer(tmp, fetch2).sync_once())
        assert not (tmp / "a").exists()
        assert (local_dir / "SKILL.md").read_text(encoding="utf-8") == "mine"
        assert read_manifest(tmp)["skills"] == {}


def test_unreachable_platform_never_deletes_local():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1")}], {"10": "c1"}
        )
        asyncio.run(new_syncer(tmp, fetch).sync_once())

        async def unreachable(url: str, api_key: str):
            return None

        asyncio.run(new_syncer(tmp, unreachable).sync_once())
        assert (tmp / "a" / "SKILL.md").exists()
        assert read_manifest(tmp)["skills"]["a"]["digest"] == sha("c1")


def test_missing_content_field_skipped_no_empty_file():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)

        async def fetch(url: str, api_key: str):
            if url.endswith("/v1/agent-api/skills"):
                return {"code": 0, "data": {"items": [
                    {"id": "15", "name": "broken", "version": "1", "digest": sha("c1")},
                    {"id": "16", "name": "fine", "version": "1", "digest": sha("ok")},
                ]}}
            if "/skills/15/" in url:
                return {"code": 0, "data": {}}
            return {"code": 0, "data": {"content": "ok"}}

        asyncio.run(new_syncer(tmp, fetch).sync_once())
        assert not (tmp / "broken").exists()
        assert (tmp / "fine" / "SKILL.md").read_text(encoding="utf-8") == "ok"
        manifest = read_manifest(tmp)
        assert "broken" not in manifest["skills"]
        assert manifest["skills"]["fine"]["digest"] == sha("ok")


def test_safe_dir_name_rules():
    # 与 connector safeDirName 对齐：非法一律拒绝或净化+碰撞哈希。
    assert safe_dir_name("..") is None
    assert safe_dir_name(".hidden") is None or not safe_dir_name(".hidden").startswith(".")
    assert safe_dir_name("con") is None
    assert safe_dir_name("COM1") is None
    assert safe_dir_name("正常名") == "正常名"
    # 净化改名后附加原名 sha1 前 8 位，不同原名不会撞同一目录。
    a = safe_dir_name("a:b")
    b = safe_dir_name("a?b")
    assert a and a.startswith("a_b-") and len(a) == len("a_b-") + 8
    assert b and b.startswith("a_b-") and a != b
    expected = "a_b-" + hashlib.sha1("a:b".encode()).hexdigest()[:8]
    assert a == expected
    # 路径分隔符替换后同样带哈希。
    assert safe_dir_name("x/y") and "/" not in safe_dir_name("x/y")


def test_unsafe_name_skipped_in_sync():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [
                {"id": "20", "name": "..", "version": "1", "digest": sha("c1")},
                {"id": "21", "name": "好技能", "version": "1", "digest": "d2"},
            ],
            {"20": "evil", "21": "good"},
        )
        asyncio.run(new_syncer(tmp, fetch).sync_once())
        assert not (tmp / "好技能" / "SKILL.md").exists()  # reject incomplete snapshots
        assert not (tmp / ".grix-sync.json").exists()


def test_trigger_during_sync_reruns_after():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        state = {"round": 0}
        gate: asyncio.Event

        async def fetch(url: str, api_key: str):
            if url.endswith("/v1/agent-api/skills"):
                state["round"] += 1
                if state["round"] == 1:
                    await gate.wait()  # 卡住第一轮，让 trigger 在 running 期间到达
                digest = sha(f"content-r{state['round']}")
                return {"code": 0, "data": {"items": [
                    {"id": "10", "name": "a", "version": str(state["round"]), "digest": digest},
                ]}}
            return {"code": 0, "data": {"content": f"content-r{state['round']}"}}

        async def scenario():
            nonlocal gate
            gate = asyncio.Event()
            s = new_syncer(tmp, fetch)
            first = asyncio.ensure_future(s.sync_once())
            await asyncio.sleep(0.05)  # 让第一轮跑到清单调用并卡在 gate
            s.trigger_sync()  # running 期间的触发 → 记待补轮
            gate.set()
            await first
            # 等补跑那轮完成（异步派发）。
            for _ in range(100):
                await asyncio.sleep(0.02)
                manifest = read_manifest(tmp)
                if manifest["skills"].get("a", {}).get("digest") == sha("content-r2"):
                    return manifest
            raise AssertionError("rerun round did not converge")

        manifest = asyncio.run(scenario())
        assert manifest["skills"]["a"]["digest"] == sha("content-r2")
        assert (tmp / "a" / "SKILL.md").read_text(encoding="utf-8") == "content-r2"


def test_stop_clears_pending_rerun():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        state = {"round": 0}
        gate: asyncio.Event

        async def fetch(url: str, api_key: str):
            if url.endswith("/v1/agent-api/skills"):
                state["round"] += 1
                if state["round"] == 1:
                    await gate.wait()
                return {"code": 0, "data": {"items": []}}
            return {"code": 0, "data": {"content": "x"}}

        async def scenario():
            nonlocal gate
            gate = asyncio.Event()
            s = new_syncer(tmp, fetch)
            first = asyncio.ensure_future(s.sync_once())
            await asyncio.sleep(0.05)
            s.trigger_sync()
            s.stop()  # 关停清掉待补轮
            gate.set()
            await first
            await asyncio.sleep(0.1)

        asyncio.run(scenario())
        assert state["round"] == 1


def test_digest_change_refetches_and_overwrites():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch1 = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1")}], {"10": "v1"}
        )
        asyncio.run(new_syncer(tmp, fetch1).sync_once())
        assert (tmp / "a" / "SKILL.md").read_text(encoding="utf-8") == "v1"

        fetch2 = make_fetch(
            [{"id": "10", "name": "a", "version": "2", "digest": "d2"}], {"10": "v2"}
        )
        asyncio.run(new_syncer(tmp, fetch2).sync_once())
        assert (tmp / "a" / "SKILL.md").read_text(encoding="utf-8") == "v2"
        m = read_manifest(tmp)
        assert m["skills"]["a"]["digest"] == sha("v2")
        assert m["skills"]["a"]["version"] == "2"


def test_collision_names_land_distinct_dirs_and_delete_one_keeps_other():
    # a:b 与 a?b 净化后同为 a_b，靠原名哈希分目录；平台删其一不得伤及另一个。
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [
                {"id": "30", "name": "a:b", "version": "1", "digest": sha("c1")},
                {"id": "31", "name": "a?b", "version": "1", "digest": "d2"},
            ],
            {"30": "colon", "31": "question"},
        )
        asyncio.run(new_syncer(tmp, fetch).sync_once())
        m = read_manifest(tmp)
        dir_colon, dir_question = m["skills"]["a:b"]["dir"], m["skills"]["a?b"]["dir"]
        assert dir_colon != dir_question
        assert (tmp / dir_colon / "SKILL.md").read_text(encoding="utf-8") == "colon"
        assert (tmp / dir_question / "SKILL.md").read_text(encoding="utf-8") == "question"

        # 平台删掉 a:b → 只清它的目录，a?b 完好。
        fetch2 = make_fetch(
            [{"id": "31", "name": "a?b", "version": "1", "digest": "d2"}], {"31": "question"}
        )
        asyncio.run(new_syncer(tmp, fetch2).sync_once())
        assert not (tmp / dir_colon).exists()
        assert (tmp / dir_question / "SKILL.md").read_text(encoding="utf-8") == "question"
        assert "a:b" not in read_manifest(tmp)["skills"]


def test_dir_rule_migration_preserves_unverified_dir():
    # 历史 manifest 记的旧目录名与新净化规则产出不同：迁到新目录并清掉旧目录。
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        old_dir = tmp / "a_b"
        old_dir.mkdir(parents=True)
        (old_dir / "SKILL.md").write_text("old", encoding="utf-8")
        (tmp / ".grix-sync.json").write_text(
            json.dumps({"skills": {"a:b": {"id": "30", "version": "1", "digest": "stale", "dir": "a_b"}}}),
            encoding="utf-8",
        )
        fetch = make_fetch(
            [{"id": "30", "name": "a:b", "version": "2", "digest": "d2"}], {"30": "new"}
        )
        asyncio.run(new_syncer(tmp, fetch).sync_once())
        m = read_manifest(tmp)
        new_dir = m["skills"]["a:b"]["dir"]
        assert new_dir == "a_b"
        assert (old_dir / "SKILL.md").read_text() == "old"  # cannot prove ownership


def test_unchanged_manifest_skips_write_and_on_change():
    """台账无变化：不写盘、不触发 on_change（防周期同步扇出全量上报）。"""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        hits = []
        writes = []

        async def on_change():
            hits.append(1)

        fetch = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1")}], {"10": "c1"}
        )
        s = new_syncer(tmp, fetch, on_change=on_change)
        orig_write = s._write_manifest

        def spy_write(manifest):
            writes.append(1)
            orig_write(manifest)

        s._write_manifest = spy_write
        asyncio.run(s.sync_once())
        assert hits == [1] and writes == [1]
        # 第二轮清单完全相同：不写盘、不回调。
        asyncio.run(s.sync_once())
        assert hits == [1] and writes == [1]
        # 第三轮元数据真变化（version 升、digest 不变）：写盘 + 回调。
        fetch2 = make_fetch(
            [{"id": "10", "name": "a", "version": "2", "digest": sha("c1")}], {"10": "c1"}
        )
        s2 = new_syncer(tmp, fetch2, on_change=on_change)
        s2._write_manifest = spy_write
        asyncio.run(s2.sync_once())
        assert hits == [1, 1] and writes == [1, 1]
        assert read_manifest(tmp)["skills"]["a"]["version"] == "2"


def test_digest_hit_backfills_owner_id_and_system():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch1 = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1")}], {"10": "c1"}
        )
        asyncio.run(new_syncer(tmp, fetch1).sync_once())
        m = read_manifest(tmp)
        assert "owner_id" not in m["skills"]["a"] or m["skills"]["a"].get("owner_id") is None

        fetch2 = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1"), "owner_id": "0"}],
            {"10": "c1"},
        )
        asyncio.run(new_syncer(tmp, fetch2).sync_once())
        m2 = read_manifest(tmp)
        assert m2["skills"]["a"]["owner_id"] == "0"
        assert m2["skills"]["a"]["system"] is True
        # digest 命中不再拉 content
        assert all("/content" not in u for u in fetch2.calls[1:])


def test_numeric_owner_id_zero_marks_system():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1"), "owner_id": 0}],
            {"10": "c1"},
        )
        asyncio.run(new_syncer(tmp, fetch).sync_once())
        m = read_manifest(tmp)
        assert m["skills"]["a"]["owner_id"] == "0"
        assert m["skills"]["a"]["system"] is True


def test_digest_hit_backfill_then_stable_no_oscillation():
    """存量台账缺 owner_id/system：首轮回填一次，下轮不再判变化（不振荡）。"""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "a").mkdir()
        (tmp / "a" / "SKILL.md").write_text("c1", encoding="utf-8")
        (tmp / ".grix-sync.json").write_text(
            json.dumps({"skills": {"a": {"id": "10", "version": "1", "digest": sha("c1"), "dir": "a"}}}),
            encoding="utf-8",
        )
        hits = []
        writes = []

        async def on_change():
            hits.append(1)

        fetch = make_fetch(
            [{"id": "10", "name": "a", "version": "1", "digest": sha("c1"), "owner_id": "0"}],
            {"10": "c1"},
        )
        s = new_syncer(tmp, fetch, on_change=on_change)
        orig_write = s._write_manifest

        def spy_write(manifest):
            writes.append(1)
            orig_write(manifest)

        s._write_manifest = spy_write
        asyncio.run(s.sync_once())
        m = read_manifest(tmp)
        assert m["skills"]["a"]["owner_id"] == "0"
        assert m["skills"]["a"]["system"] is True
        assert writes == [1] and hits == [1]
        # 第二轮字段已齐：不再写盘、不再回调；digest 命中不拉 content。
        asyncio.run(s.sync_once())
        assert writes == [1] and hits == [1]
        assert all("/content" not in u for u in fetch.calls)


def test_pick_first_reachable_credential():
    """多凭证：首个不可达时取下一个；全部不可达则跳过本轮、不动本地。"""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        tried = []

        async def fetch(url: str, api_key: str):
            tried.append(api_key)
            if api_key == "bad":
                return None
            if url.endswith("/v1/agent-api/skills"):
                return {"code": 0, "data": {"items": [
                    {"id": "10", "name": "a", "version": "1", "digest": sha("c1")},
                ]}}
            return {"code": 0, "data": {"content": "c1"}}

        s = SkillSyncer(
            [(ENDPOINT, "bad"), (ENDPOINT, "good")], skills_dir=tmp, fetch_json=fetch
        )
        asyncio.run(s.sync_once())
        assert tried[:2] == ["bad", "good"]
        assert (tmp / "a" / "SKILL.md").read_text(encoding="utf-8") == "c1"

        async def unreachable(url: str, api_key: str):
            return None

        s2 = SkillSyncer(
            [(ENDPOINT, "bad"), (ENDPOINT, "also-bad")], skills_dir=tmp, fetch_json=unreachable
        )
        asyncio.run(s2.sync_once())
        assert (tmp / "a" / "SKILL.md").exists()
        assert read_manifest(tmp)["skills"]["a"]["digest"] == sha("c1")


def test_update_credentials_takes_effect_next_round():
    """运行期更新凭证（manager 增删 agent）：下一轮用新凭证拉取。"""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)

        async def unreachable(url: str, api_key: str):
            return None

        s = SkillSyncer([(ENDPOINT, "bad")], skills_dir=tmp, fetch_json=unreachable)
        asyncio.run(s.sync_once())
        assert not (tmp / "a").exists()

        tried = []

        async def fetch(url: str, api_key: str):
            tried.append(api_key)
            if url.endswith("/v1/agent-api/skills"):
                return {"code": 0, "data": {"items": [
                    {"id": "10", "name": "a", "version": "1", "digest": sha("c1")},
                ]}}
            return {"code": 0, "data": {"content": "c1"}}

        s._fetch_json = fetch
        s.update_credentials([(ENDPOINT, "good")])
        asyncio.run(s.sync_once())
        assert (tmp / "a" / "SKILL.md").exists()
        assert tried and all(k == "good" for k in tried)
        assert read_manifest(tmp)["skills"]["a"]["digest"] == sha("c1")


def test_cross_owner_manifests_isolated_no_mutual_delete():
    """多 owner 共用库目录：各自独立台账；删目录前校验其它 owner 台账引用。

    复现线上互删场景的防护：owner B 的台账仍引用某目录时，owner A 摘条目不删目录。
    """
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fetch_a = make_fetch(
            [{"id": "10", "name": "shared", "version": "1", "digest": sha("c1"), "owner_id": "1"}],
            {"10": "from-a"},
        )
        fetch_b = make_fetch(
            [{"id": "20", "name": "shared", "version": "1", "digest": "d2", "owner_id": "2"}],
            {"20": "from-b"},
        )
        sa = SkillSyncer(
            [(ENDPOINT, "ka")], skills_dir=tmp, fetch_json=fetch_a,
            manifest_file=".grix-sync-1.json",
        )
        sb = SkillSyncer(
            [(ENDPOINT, "kb")], skills_dir=tmp, fetch_json=fetch_b,
            manifest_file=".grix-sync-2.json",
        )
        asyncio.run(sa.sync_once())
        asyncio.run(sb.sync_once())
        a = tmp / ".owners" / "1"
        b = tmp / ".owners" / "2"
        assert read_manifest(a)["skills"]["shared"]["owner_id"] == "1"
        assert read_manifest(b)["skills"]["shared"]["owner_id"] == "2"
        path_a = a / read_manifest(a)["skills"]["shared"]["dir"]
        assert (path_a / "SKILL.md").read_text() == "from-a"
        path_b = b / read_manifest(b)["skills"]["shared"]["dir"]
        assert (path_b / "SKILL.md").read_text() == "from-b"
        sa._fetch_json = make_fetch([], {})
        asyncio.run(sa.sync_once())
        assert not path_a.exists()
        assert (path_b / "SKILL.md").read_text() == "from-b"


def test_owner_does_not_adopt_or_delete_legacy_files(tmp_path):
    legacy = tmp_path / ".grix-sync.json"
    legacy.write_text(json.dumps({"skills": {"old": {"dir": "old", "digest": sha("old")}}}))
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "SKILL.md").write_text("old")

    async def scenario():
        syncer = new_syncer(tmp_path, make_fetch([], {}), manifest_file=".grix-sync-9.json")
        await syncer.start()
        syncer.stop()

    asyncio.run(scenario())
    assert legacy.exists()
    assert (tmp_path / "old" / "SKILL.md").read_text() == "old"


def test_write_manifest_atomic_via_tmp_and_rename():
    """台账原子写：临时文件 + os.replace，无 tmp 残留、glob 只命中正式台账。"""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        s = new_syncer(tmp, make_fetch([], {}))
        with mock.patch(
            "grix_hermes.skill_syncer.os.replace", wraps=os.replace
        ) as replace_spy:
            s._write_manifest({"skills": {"a": {"id": "1", "digest": "d", "dir": "a"}}})
        assert replace_spy.called
        src, dst = replace_spy.call_args[0]
        # 临时文件与正式台账同目录；临时名不以 .json 结尾，不会被扫描命中。
        assert Path(src).parent == tmp and str(src).endswith(".tmp")
        assert str(dst).endswith(".grix-sync.json")
        assert [p.name for p in tmp.glob(".grix-sync*")] == [".grix-sync.json"]
        written = json.loads((tmp / ".grix-sync.json").read_text(encoding="utf-8"))
        assert written["skills"]["a"]["digest"] == "d"


def test_incomplete_snapshot_does_not_remove_and_repairs_missing_file(tmp_path):
    item = {"id": "1", "name": "demo", "version": "1", "digest": sha("remote")}
    syncer = new_syncer(tmp_path, make_fetch([item], {"1": "remote"}))
    asyncio.run(syncer.sync_once())
    file = tmp_path / "demo" / "SKILL.md"

    async def incomplete(url, key):
        return {"code": 0, "data": {}}

    asyncio.run(new_syncer(tmp_path, incomplete).sync_once())
    assert file.read_text() == "remote"
    file.unlink()
    asyncio.run(syncer.sync_once())
    assert file.read_text() == "remote"
    file.write_text("changed")
    asyncio.run(new_syncer(tmp_path, make_fetch([], {})).sync_once())
    assert file.read_text() == "changed"


def test_download_must_match_digest_and_preserve_untracked_copy(tmp_path):
    item = {"id": "1", "name": "demo", "version": "1", "digest": sha("remote")}

    async def changed(url, key):
        data = {"content": "wrong"} if url.endswith("/content") else {"items": [item]}
        return {"code": 0, "data": data}

    asyncio.run(new_syncer(tmp_path, changed).sync_once())
    file = tmp_path / "demo" / "SKILL.md"
    assert not file.exists()
    file.parent.mkdir()
    file.write_text("mine")
    asyncio.run(new_syncer(tmp_path, make_fetch([item], {"1": "remote"})).sync_once())
    assert file.read_text() == "mine"


def test_collisions_and_reserved_names_do_not_block_unrelated_skills(tmp_path):
    items = [{"id": str(i), "name": name, "version": "1", "digest": sha("remote")}
             for i, name in enumerate(["demo", "constructor", "Review", "review"], 1)]
    fetch = make_fetch(items, {item["id"]: "remote" for item in items})
    asyncio.run(new_syncer(tmp_path, fetch).sync_once())
    assert [p.parent.name for p in tmp_path.glob("*/SKILL.md")] == ["demo"]
