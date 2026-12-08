"""独立研判台「可验证版本发布契约」后端与契约场景测试。

与 test_backend.py 的基线业务测试互补：这里验证版本清单/摘要/兼容矩阵、
稳定地址字节身份、会话版本追溯、幂等签回、唯一名额仲裁、待接续与义务核对。
每个测试使用独立的临时 sqlite，不污染 runtime/ 下的演示数据。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_DB", str(tmp_path / "desk_contract.sqlite3"))
    monkeypatch.setenv("TRIAGE_DB", str(tmp_path / "triage.sqlite3"))
    return TestClient(app)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_contract_versions_digests_and_matrix(client):
    r = client.get("/api/desk/contract")
    assert r.status_code == 200
    c = r.json()
    assert c["contract"] == "desk-release-contract/v1"
    versions = [rel["version"] for rel in c["releases"]]
    assert versions == ["1.0.0", "2.0.0", "2.1.0"]
    for rel in c["releases"]:
        for role in ("entry", "client"):
            res = rel["resources"][role]
            assert res["sha256"] and res["size"] > 0
            asset = Path(c["desk_root"]) / res["file"]
            assert sha256(asset) == res["sha256"]
    bad = next(m for m in c["matrix"] if m["entry"] == "2.0.0" and m["client"] == "1.0.0")
    assert bad["compatible"] is False
    patch = next(m for m in c["matrix"] if m["entry"] == "2.0.0" and m["client"] == "2.1.0")
    assert patch["compatible"] is True


def test_stable_address_identity_changes_with_release(client):
    c = client.get("/api/desk/contract").json()
    root = Path(c["desk_root"])
    # 默认激活 2.1.0：稳定 /desk/client.js 与 v2.1.0 制品同摘要
    r = client.get("/desk/client.js")
    assert r.status_code == 200
    assert r.headers["x-desk-release"] == "2.1.0"
    assert r.headers["x-desk-module-version"] == "2.1.0"
    assert r.headers["x-content-sha256"] == sha256(root / "releases/v2.1.0/client.js")
    # 版本化 v1 副本不可变且摘要不同：文件名同为 client.js，资源并非同一字节
    r1 = client.get("/desk/releases/v1.0.0/client.js")
    assert r1.headers["x-desk-release"] == "1.0.0"
    assert "immutable" in r1.headers["cache-control"]
    assert r1.headers["x-content-sha256"] != r.headers["x-content-sha256"]
    # 回滚激活 1.0.0 后，同一稳定地址返回 v1 字节
    ra = client.post("/api/desk/admin/activate", json={"version": "1.0.0"})
    assert ra.status_code == 200 and ra.json()["active_version"] == "1.0.0"
    rb = client.get("/desk/client.js")
    assert rb.headers["x-desk-release"] == "1.0.0"
    assert rb.headers["x-content-sha256"] == sha256(root / "releases/v1.0.0/client.js")
    ident = client.get("/api/desk/resource-identity", params={"url": "/desk/main.js"}).json()
    assert ident["release_version"] == "1.0.0" and ident["module_version"] == "1.0.0"


def test_full_arbitration_slot_pending_reconcile_and_idempotency(client):
    text = "登录页面收不到验证码多次反馈仍未解决客服处理缓慢"
    # --- 旧版 v1：走旧 triage 端点 + 登记契约凭证（progress=accepted, 旧字典） ---
    p1 = client.post("/api/triage/predict", json={"text": text}).json()
    assert client.post(f"/api/triage/{p1['id']}/review", json={"label": "负面"}).status_code == 200
    reg_key = f"register:s1:{p1['id']}:负面"
    reg = client.post("/api/desk/credentials/register", json={
        "item_id": p1["id"], "label": "负面", "session_id": "s1",
        "release_version": "1.0.0", "entry_version": "1.0.0", "client_version": "1.0.0",
        "dict_version": "dict-2025.12", "idempotency_key": reg_key,
    }).json()
    c1, ck = reg["sign_no"], reg["case_key"]
    assert c1.startswith("SB-") and reg["progress"] == "accepted" and reg["dict_compat"] == "mapped"
    # 旧会话重试登记：同一幂等键返回同一签回号，不产生第二份凭证
    reg_again = client.post("/api/desk/credentials/register", json={
        "item_id": p1["id"], "label": "负面", "session_id": "s1",
        "release_version": "1.0.0", "entry_version": "1.0.0", "client_version": "1.0.0",
        "dict_version": "dict-2025.12", "idempotency_key": reg_key,
    }).json()
    assert reg_again["duplicate"] is True and reg_again["sign_no"] == c1

    # --- 新版 v2.1.0：契约预测 + 契约签回，同一案件 ---
    p2 = client.post("/api/desk/predict", json={
        "text": text, "session_id": "s2", "release_version": "2.1.0",
        "entry_version": "2.0.0", "client_version": "2.1.0",
        "dict_version": "dict-2026.12", "idempotency_key": "pred:s2:1",
    }).json()
    assert p2["case_key"] == ck
    rev_key = f"review:s2:{p2['id']}:负面"
    rev = client.post("/api/desk/review", json={
        "item_id": p2["id"], "label": "负面", "session_id": "s2",
        "release_version": "2.1.0", "entry_version": "2.0.0", "client_version": "2.1.0",
        "dict_version": "dict-2026.12", "idempotency_key": rev_key,
    }).json()
    c2 = rev["sign_no"]
    assert c2 != c1 and rev["case_key"] == ck and rev["reviewed"] == "负面"

    # --- 仲裁：受理进度优先，v1(accepted rank3) 先于 v2(signed rank2) ---
    arb = client.post("/api/desk/arbitrate", json={"case_key": ck}).json()
    assert arb["winner"]["sign_no"] == c1
    assert [c["sign_no"] for c in arb["candidates"]] == [c1, c2]

    # --- 一体化续办：唯一名额交付 v1，v2 登记待接续，案件只结清一次 ---
    res = client.post("/api/desk/continuation/resolve",
                      json={"case_key": ck, "session_id": "arb", "idempotency_key": "resolve:1"}).json()
    assert res["outcome"] == "resolved"
    assert res["settlement"]["winner_sign_no"] == c1
    assert [p["sign_no"] for p in res["pending"]] == [c2]
    # 重复 resolve（同幂等键）：返回首次结果的重放，不重复结清
    res_replay = client.post("/api/desk/continuation/resolve",
                             json={"case_key": ck, "idempotency_key": "resolve:1"}).json()
    assert res_replay["duplicate"] is True
    assert res_replay["outcome"] == "resolved"
    assert res_replay["settlement"]["winner_sign_no"] == c1
    # 换一个幂等键再次请求已结案件：走 already_resolved 分支，仍只有一份结清
    res_again = client.post("/api/desk/continuation/resolve",
                            json={"case_key": ck, "idempotency_key": "resolve:new-key"}).json()
    assert res_again["outcome"] == "already_resolved"
    assert res_again["settlement"]["winner_sign_no"] == c1
    # 案件与注册表状态
    case = client.get(f"/api/desk/cases/{ck}").json()
    assert case["slot_status"] == "consumed" and case["winner_sign_no"] == c1
    pend = client.get("/api/desk/pending", params={"case_key": ck}).json()
    assert pend["total"] == 1 and pend["items"][0]["sign_no"] == c2
    # 落败凭证直接恢复：名额已占用 → 转为 pending，不二次结清
    recov = client.post("/api/desk/recovery",
                         json={"case_key": ck, "sign_no": c2, "idempotency_key": "rec:c2"}).json()
    assert recov["outcome"] == "pending" and recov["slot_winner"] == c1
    # --- 核对剩余义务：依据实际请求字段与签回号 ---
    rec = client.post("/api/desk/reconcile", json={"sign_no": c2}).json()
    codes = {o["code"]: o["status"] for o in rec["obligations"]}
    assert rec["remaining_count"] == 1 and codes["continuation_slot"] == "open"
    assert "label" in rec["actual_request_fields"] and rec["can_settle"] is True
    # 凭证总数仍为两份（重试没有产生重复标签）
    creds = client.get("/api/desk/credentials", params={"case_key": ck}).json()
    assert len(creds["items"]) == 2


def test_mismatch_observation_and_diagnostic_checklist(client):
    client.post("/api/desk/sessions", json={"session_id": "sx"})
    obs = client.post("/api/desk/sessions/sx/observe", json={
        "entry_version": "2.0.0", "client_version": "1.0.0", "mix_blocked": True}).json()
    assert obs["compatible"] is False
    diag = client.get("/api/desk/diagnostic", params={"session_id": "sx"}).json()
    trace = next(i for i in diag["checklist"] if i["id"] == "session_version_trace")
    assert trace["status"] in ("warn", "pass") and "2.0.0" in trace["detail"]
    mix = next(i for i in diag["checklist"] if i["id"] == "no_silent_mix")
    assert mix["status"] == "warn" and "拦截" in mix["detail"]
    # 别名端点可用
    assert client.get("/api/desk/health").json()["ok"] is True
    assert client.get("/api/desk/checklist").json()["checklist"]
    assert client.get("/api/desk/signbacks").json()["items"] == []
    assert client.get("/api/desk/pending-continuations").json()["items"] == []
    dl = client.get("/api/desk/download-records").json()
    assert "items" in dl and isinstance(dl["items"], list)
    # 上报一条下载记录后别名端点可查到并区分版本
    rep = client.post("/api/desk/downloads", json={
        "session_id": "sx", "url": "/desk/client.js", "role": "client",
        "release_version": "1.0.0", "client_version": "1.0.0", "compatible": False}).json()
    assert rep["ok"] is True
    dl2 = client.get("/api/desk/download-records", params={"session_id": "sx"}).json()
    assert any(r["client_version"] == "1.0.0" for r in dl2["items"])


def test_alias_arbitration_endpoint(client):
    text = "别名仲裁端点测试文本内容足够长"
    p = client.post("/api/triage/predict", json={"text": text}).json()
    client.post(f"/api/triage/{p['id']}/review", json={"label": "中性"})
    reg = client.post("/api/desk/credentials/register", json={
        "item_id": p["id"], "label": "中性", "session_id": "a1",
        "release_version": "1.0.0", "idempotency_key": "k-alias-1"}).json()
    r = client.post("/api/desk/arbitration", json={"case_key": reg["case_key"]})
    assert r.status_code == 200 and r.json()["winner"]["sign_no"] == reg["sign_no"]
