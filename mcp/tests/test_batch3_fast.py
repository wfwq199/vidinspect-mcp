import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from test_p0_p1 import fixture
from video_mcp.analysis_tasks import AnalysisTasks
from video_mcp.models import VideoMetadata
from video_mcp.server import build_mcp_server
from video_mcp.tool_diagnostics import RefreshIntentConflict


def test_t35_t37_direct_and_plan(tmp_path, monkeypatch):
    model = Mock(return_value='{"segments":[{"start_sec":0,"end_sec":2,"visual":"solo"}]}')
    svc, media, _ = fixture(tmp_path, model, monkeypatch)
    for module in ("media", "engines"):
        monkeypatch.setattr(f"video_mcp.{module}.probe_video",
                            lambda *a, **kw: VideoMetadata(str(media), "local", duration_sec=2))
    monkeypatch.setattr("video_mcp.adaptive.encode_clip", lambda *_: media)
    server = build_mcp_server(svc)

    async def direct(**args):
        reply = await server.call_tool("inspect_video", args)
        data = json.loads(reply.content[0].text)
        assert not reply.is_error and "task_id" not in data and data["status"] == "completed", data
        assert not svc.analysis_tasks.root.exists()
        return data

    async def exercise():
        for hit in (False, True):
            report = await direct(source=str(media))
            assert report["cache_hit"] is hit and "solo" in report["markdown"]
            assert model.call_count == 1
        plan = await direct(source=str(media), adaptive_sampling=True, segment_duration_sec=2)
        window, = plan["windows"]
        assert [window[k] for k in ("start_sec","end_sec","segment_index","status")] == [0,2,1,"pending"]
        assert model.call_count == 1
        for hit in (False, True):
            report = await direct(analysis_key=plan["analysis_key"], segment_index=1)
            assert report["cache_hit"] is hit and report["window_status"] == "complete"
            assert model.call_count == 2
        print("T35/T37 5 direct calls, 2 generations, 0 task directories", window)

    asyncio.run(exercise())


@pytest.mark.parametrize("refresh", [False, True])
def test_t36_publish_while_first_waits(tmp_path, refresh):
    tasks = AnalysisTasks(tmp_path)
    entered, release = Event(), Event()

    full = {"markdown":"full report", "windows":[{"start_sec":0}], "summary":"summary",
            "analysis_coverage":{"complete":True}, "cache_key":"result1234"}

    def run():
        entered.set()
        assert release.wait(4)
        return full.copy()

    with ThreadPoolExecutor(1) as pool:
        original = pool.submit(tasks.submit, "key", run, force_refresh=False, wait_seconds=3)
        assert entered.wait(2)
        try:
            if refresh:
                with pytest.raises(RefreshIntentConflict) as error:
                    tasks.submit("key", pytest.fail, force_refresh=True)
                key = error.value.task_id
            else:
                key = tasks.submit("key", pytest.fail, force_refresh=False)["task_id"]
            assert AnalysisTasks(tmp_path).progress(key)["status"] == "running"
        finally:
            release.set()
        result = original.result(timeout=3)
    assert result["task_id"] == key and result["status"] == "completed"
    saved = AnalysisTasks(tmp_path).progress(key)
    print("waiting response", sorted(result), "progress", sorted(saved))
    assert all(result.get(k) == v for k, v in full.items())
    assert saved == {k: result[k] for k in ("task_id","cache_key","status","elapsed_sec")}
    assert [p.name for p in tasks.root.iterdir()] == [key]


def test_t36_completion_race(tmp_path):
    tasks = AnalysisTasks(tmp_path)
    calls, ids = [], set()

    def run():
        calls.append(1)
        return {"cache_key":"result1234"}

    for i in range(60):
        reply = tasks.submit(i, run, force_refresh=False, wait_seconds=(0,.00005,1)[i%3])
        tasks._queue.join()
        if "task_id" in reply:
            ids.add(reply["task_id"])
            reply = AnalysisTasks(tmp_path).progress(reply["task_id"])
        assert reply["status"] == "completed" and reply["cache_key"] == "result1234"
    assert len(calls) == 60 and 20 <= len(ids) <= 40
    assert {p.name for p in tasks.root.iterdir()} == ids
    print("T36 60 submissions, executions",len(calls),"persistent IDs",len(ids),"direct",60-len(ids))


def test_t35_cache_not_queued_behind_other_calls(tmp_path, monkeypatch):
    model = Mock(return_value="Solo")
    svc, _, _ = fixture(tmp_path, model, monkeypatch)
    server = build_mcp_server(svc)
    url = "https://www.youtube.com/watch?v=fixture"
    redirect = Mock(return_value=url)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", redirect)
    key = svc.inspect_video(url)["cache_key"]
    release = Event()
    tasks = svc.analysis_tasks
    entered = Barrier(3, timeout=4)
    ids = [tasks.submit(i, lambda: (entered.wait(), release.wait(5), {})[2], force_refresh=False)["task_id"]
           for i in range(2)]
    entered.wait()
    try:
        reply = asyncio.run(server.call_tool("inspect_video", {"source":url}))
        hit = json.loads(reply.content[0].text)
        assert hit["cache_hit"] and hit["cache_key"] == key and hit["status"] == "completed"
        assert "task_id" not in hit and all(tasks.progress(i)["status"] == "running" for i in ids)
        assert {p.name for p in tasks.root.iterdir()} == set(ids)
    finally:
        release.set()
        tasks._queue.join()
    assert model.call_count == redirect.call_count == 1


def test_t32_t37_direct_paid_plan_rechecks_budget(tmp_path, monkeypatch):
    from test_batch1_budget import mock_success, fail_update

    svc, media, steps = mock_success(monkeypatch, tmp_path)
    server = build_mcp_server(svc)

    async def call(**args):
        reply = await server.call_tool("inspect_video", args)
        data = json.loads(reply.content[0].text)
        assert not reply.is_error and "task_id" not in data
        return data

    async def exercise():
        plan = await call(source=str(media), api_profile="paid", paid_authorized=True,
                          adaptive_sampling=True, segment_duration_sec=2)
        assert len(plan["windows"]) == 2 and not steps
        fail_update(tmp_path)
        key = plan["analysis_key"]
        first = await call(analysis_key=key, segment_index=1)
        assert first["status"] == "completed" and first["api_requests"][0]["ledger_status"] == "pending"
        before = steps.copy()
        cached = await call(analysis_key=key, segment_index=1)
        assert cached["cache_hit"] and cached["cache_key"] == first["cache_key"]
        blocked = await call(analysis_key=key, segment_index=2)
        assert blocked["status"] == "failed" and "pending" in blocked["error"]["message"]
        assert steps == before and steps.count("generate_content") == 1
        print("T32/T37 Paid direct result saved, cached read, next blocked, steps",steps)
    asyncio.run(exercise())


def test_joining_waiters_get_same_full_result(tmp_path):
    tasks = AnalysisTasks(tmp_path)
    entered, release = Event(), Event()
    calls = []

    def run():
        calls.append(1)
        entered.set()
        assert release.wait(4)
        return {"markdown":"full", "windows":[1,2], "summary":"summary",
                "analysis_coverage":{"complete":True}, "cache_key":"report123"}

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(tasks.submit, "key", run, force_refresh=False, wait_seconds=3)
        assert entered.wait(2)
        key = tasks.submit("key", pytest.fail, force_refresh=False)["task_id"]
        waiting = Event()
        done = tasks._by_id[key].done
        wait = done.wait
        def observe(timeout):
            waiting.set()
            return wait(timeout)
        done.wait = observe
        second = pool.submit(tasks.submit, "key", pytest.fail, force_refresh=False, wait_seconds=3)
        try:
            assert waiting.wait(2)
        finally:
            release.set()
        a, b = first.result(), second.result()
    assert calls == [1] and a == b and b["markdown"] == "full" and b["windows"] == [1,2]
    assert b["analysis_coverage"]["complete"] and b["summary"] == "summary"
    assert "markdown" not in tasks.progress(key)


def test_cleanup_only_old_terminal_receipts(tmp_path):
    import os
    from time import time

    tasks = AnalysisTasks(tmp_path)
    def save(i, status, days):
        folder = tasks.root / f"{i:032x}"
        folder.mkdir(parents=True)
        (folder / ".operation.lock").touch()
        receipt = folder / "status.json"
        receipt.write_text(json.dumps({"task_id":folder.name,"status":status}))
        then = time() - days * 86400
        os.utime(receipt,(then,then))
        return folder

    recent = save(1,"completed",6)
    failed = save(2,"failed",8)
    old = save(3,"completed",8)
    queued = save(4,"queued",30)
    running = save(5,"running",30)
    video = tmp_path / "cache-key" / "video.mp4"
    video.parent.mkdir()
    video.write_bytes(b"video")
    report = old / "report.json"
    report.write_bytes(b"keep")
    assert tasks.progress(recent.name)["status"] == "completed"
    tasks.submit("trigger", lambda: {}, force_refresh=False)
    tasks._queue.join()
    assert not failed.exists() and not (old/"status.json").exists()
    assert report.read_bytes() == b"keep" and video.read_bytes() == b"video"
    assert all((f / "status.json").exists() for f in [queued,running,recent])
    reader = AnalysisTasks(tmp_path)
    assert reader.progress(recent.name)["status"] == "completed"
    with pytest.raises(ValueError, match="No analysis task"):
        reader.progress(failed.name)


def test_active_leases_survive_expired_timestamps(tmp_path):
    import os
    tasks = AnalysisTasks(tmp_path)
    other = AnalysisTasks(tmp_path)
    ready, release = Barrier(3,timeout=5), Event()
    def stall():
        ready.wait()
        assert release.wait(5)
        return {}
    ids = [tasks.submit(i, stall, force_refresh=False)["task_id"] for i in range(2)]
    ready.wait()
    ids.append(tasks.submit(3, lambda: {}, force_refresh=False)["task_id"])
    try:
        for key in ids:
            os.utime(tasks.root/key/"status.json", (1,1))
        other._cleanup()
        assert [other.progress(k)["status"] for k in ids] == ["running","running","queued"]
    finally:
        release.set()
        tasks._queue.join()
    assert all(other.progress(k)["status"] == "completed" for k in ids)


def test_busy_receipts_never_repeat_analysis(tmp_path, monkeypatch):
    from pathlib import Path

    original = Path.replace
    blocked = []
    def replace(temp, target):
        if target.name == "status.json":
            status = json.loads(temp.read_bytes())["status"]
            if status in ("running", "completed") and status not in blocked:
                blocked.append(status)
                exc = PermissionError("busy receipt")
                exc.winerror = 5
                exc.filename2 = str(target)
                raise exc
        return original(temp, target)

    monkeypatch.setattr(Path, "replace", replace)
    execute = Mock(return_value={"cache_key": "original"})
    tasks = AnalysisTasks(tmp_path)
    task_id = tasks.submit("example", execute, force_refresh=False)["task_id"]
    tasks._queue.join()
    result = AnalysisTasks(tmp_path).progress(task_id)
    assert blocked == ["running", "completed"]
    assert result["status"] == "completed" and result["cache_key"] == "original"
    execute.assert_called_once_with()


@pytest.mark.parametrize("code,replace_error,attempts", [(5, True, 4), (32, True, 4), (33, True, 4),
                                                         (5, False, 1), (1314, True, 1), (None, True, 1)])
def test_receipt_retry_is_bounded_and_specific(tmp_path, monkeypatch, code, replace_error, attempts):
    from video_mcp import analysis_tasks

    path = tmp_path / "status.json"
    error = PermissionError("fixture")
    if code is not None:
        error.winerror = code
    if replace_error:
        error.filename2 = str(path)
    writer = Mock(side_effect=error)
    pause = Mock()
    monkeypatch.setattr(analysis_tasks, "atomic_json", writer)
    monkeypatch.setattr(analysis_tasks, "sleep", pause)
    with pytest.raises(PermissionError) as caught:
        analysis_tasks._write_status(path, {"status": "running"})
    assert caught.value is error and writer.call_count == attempts
    assert pause.call_count == attempts - 1
